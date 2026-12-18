# TestCore

**Middleware for test bench orchestration.**

TestCore is a command server that sits between your test automation and your lab instruments. It provides one bench that one program at a time controls and everyone else can observe, a clear state for every instrument, and a real-time event system — all accessible through a text protocol over TCP from any language.

It is not a SCPI gateway. TestCore does not know or care what protocol your instruments speak. Drivers translate between TestCore's uniform resource model and whatever the hardware expects: SCPI, proprietary serial, REST, binary protocols. What TestCore manages is the layer above: who controls the bench, whether each instrument is answering, and what happens when something goes wrong.

```
 Client A (Python)          Client B (Dashboard)       Client C (CLI debug)
     │                           │                          │
     │  BTAKE                    │  SUBSCRIBE kv            │  BINFO
     │  IWRITE awg CH1:FREQ 1e9  │                          │  JOURNAL 20
     │                           │                          │
     ▼                           ▼                          ▼
  ┌────────────────────────────────────────────────────────────┐
  │                      TestCore Server                       │
  │                                                            │
  │  ┌─────────┐  ┌──────────┐  ┌──────────┐  ┌────────────┐   │
  │  │  Bench  │  │ KV Store │  │  Events  │  │  Journal   │   │
  │  └─────────┘  └──────────┘  └──────────┘  └────────────┘   │
  │                                                            │
  │  ┌─────────────────────────────────────────────────────┐   │
  │  │              Instrument Registry                    │   │
  │  │   bench: taken by A since 09:12:04                  │   │
  │  │   awg: OK        psu: OK                            │   │
  │  │   dmm: FAULT (no answer within 5 s)                 │   │
  │  └─────────────────────────────────────────────────────┘   │
  └──────┬──────────────┬──────────────┬───────────────────────┘
         │              │              │
    ┌────┴────┐    ┌────┴────┐    ┌────┴────┐
    │ Driver  │    │ Driver  │    │ Driver  │
    │ (SCPI)  │    │ (Serial)│    │ (REST)  │
    └────┬────┘    └────┬────┘    └────┬────┘
         │              │              │
    ┌────┴────┐    ┌────┴────┐    ┌────┴────┐
    │   AWG   │    │   PSU   │    │   DMM   │
    └─────────┘    └─────────┘    └─────────┘
```

---

## Philosophy

Five rules. No exceptions.

1. **Minimal and predictable.** Every command does one thing. The server is a thin, fast router between TCP clients and hardware drivers. It does not interpret measurement results, does not implement test logic, and does not know what an oscilloscope is.

2. **Text protocol, human-debuggable.** RESP2 over TCP. Any engineer can connect via telnet, type `PING`, get `+PONG`. No SDK required. Works out of the box.

3. **In-memory, volatile by design.** All state lives in RAM. Persistence is the client's responsibility. `KGETALL` returns the keys, `BINFO` the state of the bench. This is a live test tool, not a database.

4. **Single-threaded command dispatch.** Connections are concurrent (asyncio), but command execution is serial from a single dispatch loop. No race conditions by design. Driver calls are offloaded to a thread executor with a watchdog timeout. Transport-level concurrency (IMREAD, watch guards) is handled by a per-instrument lock inside `_call_driver()`, not the dispatch layer. Passive commands (`BINFO`, `MGET`, `KGET`, `PING` …) do not wait for an instrument command in progress.

5. **Safety as a first-class primitive.** `BRELEASE` and the disconnection of the controller trigger `safe_state()` on every instrument — sources switched off, analysis instruments reset. A watch guard switches off what you declared at the first reading out of range. The server ensures instruments are never left in an undefined state, even after a client crash.

---

## Why

### The problem

Test bench automation without a coordination layer means every script manages its own connections, its own state tracking, and its own error handling. Four instruments means four open sessions, four sets of timeout logic, and zero protection if two scripts try to drive the same hardware. When a script crashes mid-test, outputs stay on and the bench is in an unknown state.

Vendor frameworks solve some of this, but lock you into one ecosystem with proprietary licenses. Building your own coordination layer is months of work before you write your first test.

### What TestCore is

TestCore is infrastructure. It handles the problems that are the same on every bench, so your test code only deals with the problems that are unique to your test.

- **Structured hardware access.** Every instrument has a name, a resource list and one of two states: `OK`, or `FAULT` with the reason. No implicit state — `BINFO` tells anyone what is on the bench, who controls it and since when.

- **One controller, with safety guarantees.** `BTAKE` makes a connection the controller of the whole bench: only the controller commands the instruments, every other client looks and does not touch. On `BRELEASE` or disconnect, `safe_state()` is called on every instrument — outputs go off, instruments reset. The bench is always safe, even after a crash.

- **Shared state for coordination.** The KV store is a blackboard visible to all clients. A test script writes `KSET meas:freq:900 "-42.3"`, a dashboard reads it in real time via events, a post-processing script collects everything with `KGETALL meas:`. No file polling, no shared directories, no message queues.

- **Real-time events.** `SUBSCRIBE kv:meas:*` pushes every matching KSET to the subscriber instantly. Instrument state changes, the bench taken or lost, client connects — all observable without polling.

- **Protocol-agnostic drivers.** A driver is a Python class with `read()`, `write()`, and `passthrough()`. It can talk SCPI over VISA, binary commands over serial, HTTP to a REST API, or anything else. TestCore doesn't care — it routes commands by resource name.

- **Language-agnostic clients.** Any language with a TCP socket works. Python, C#, LabVIEW, MATLAB, or a bash script with `nc`. The protocol is text-based (RESP2) and human-debuggable from a terminal.

### Concrete examples

**Production test station** — A C# test executive takes the bench with its five instruments, runs a calibration sequence, and stores 200 measurements per unit in the KV store. A Python script subscribes to `kv` events and streams results to a database in real time. An engineer connects with the CLI to inspect instrument state without interrupting the test. Three clients, one bench, no conflicts.

**Automated characterization** — A Python script sweeps 100 frequency points. At each point it configures the signal generator, reads four power sensors and two oscilloscopes with a single `IMREAD` call, and batch-stores all results with `KMSET`. The entire sweep runs through one TCP connection using pipeline batching — three round-trips instead of six hundred.

**Overnight reliability test** — The script runs 1000 power cycles on a DUT. At cycle 437 the script crashes. TestCore detects the disconnect, calls `safe_state()` on every instrument — PSU and signal generator outputs go off — and frees the bench. When you arrive in the morning the bench is safe, `BINFO` says how it was lost, and the journal file shows exactly where it stopped.

**New instrument, zero code** — You just received a multimeter with no TestCore driver. `IADD dmm generic_scpi TCPIP::192.168.1.50::5025` registers it with the passthrough-only SCPI driver. `IRAW dmm "MEAS:VOLT:DC?"` reads a voltage immediately. Write a proper driver with mapped resources later, when you need structured access.

**Multi-team bench sharing** — The hardware team defines resource mappings as Python variables (`dut_voltage = "psu CH1:VOLTAGE"`). The software team writes tests using those names. When the bench is rewired, only the variable definitions change — no test code modified.

---

## Quick Start

```bash
pip install -e .
python -m testcore
```

The server listens on `127.0.0.1:6399` by default.

```bash
# Server options
python -m testcore --port 6400                # custom port
python -m testcore --bind 0.0.0.0             # listen on all interfaces
python -m testcore --driver-timeout 10        # 10s watchdog for driver calls
python -m testcore --max-clients 32           # limit connections
python -m testcore --journal-size 5000        # journal entries kept in memory
python -m testcore --journal-file run.log     # write the journal to a file too
python -m testcore --loglevel debug           # verbose logging
python -m testcore --bench bench.cfg          # load instruments at startup
```

### Interactive session

```
testcore#1 > PING
PONG

testcore#1 > BTAKE
{
  "owner": {
    "session": 1,
    "name": "",
    "since": 1796721124.52
  },
  "trip": null,
  "last_loss": null,
  "instruments": {}
}

testcore#1 > IADD awg dryrun
OK

testcore#1 > IRESOURCES awg
1) "CH1"
2) "CH2"
3) "VOUT"
4) "FREQ"

testcore#1 > IWRITE awg CH1 3.3
OK

testcore#1 > IREAD awg CH1
"3.3"

testcore#1 > KSET meas:900:power "-12.3"
OK

testcore#1 > KGET meas:900:power
"-12.3"

testcore#1 > BRELEASE
OK
```

`BTAKE` makes this connection the controller and answers with the state of the bench. `BRELEASE` puts every instrument in its safe state and frees the bench.

### Python client library

```python
from testcore_client import TestCore

tc = TestCore()
tc.ping()                                    # True
tc.kset("freq", 1000)                        # True
tc.kset("meas:ref", -42.3, ro=True)          # True (read-only for other clients)
tc.kget("freq")                              # "1000"

# Instrument workflow: take the bench, use it, release it
tc.btake()                                   # this program is the controller
tc.iadd("awg", "agilent33500", "TCPIP0::192.168.1.50::inst0::INSTR")
tc.iadd("psu", "keysight_e36xx", "TCPIP::192.168.1.20::5025")
tc.iinit("awg")                              # optional: *RST + *CLS
tc.iwrite("awg CH1:FREQ", 1000000000)
tc.iwrite("awg CH1:OUTPUT", "ON")
tc.iwait("awg")                              # wait for *OPC? (operation complete)
tc.iread("awg CH1:FREQ")                     # "1000000000.0"

# Pipeline (batch commands, single round-trip)
with tc.pipeline() as pipe:
    pipe.iwrite("awg CH1:FREQ", 900000000)
    pipe.iwrite("awg CH1:AMPL", 2.5)
    pipe.iwrite("awg CH1:OUTPUT", "ON")
    results = pipe.execute()

# Event subscription
tc.subscribe("kv:meas:*")                    # KV changes matching glob
tc.subscribe("instrument")                   # state transitions

# Server introspection
tc.binfo()                                   # who holds the bench, state of every instrument
tc.journal(20)                               # last 20 commands
tc.kgetall("meas:")                          # all KV pairs with prefix

tc.brelease()                                # every instrument safe, bench free
tc.close()
```

### Pipeline

The pipeline batches multiple commands into a single TCP round-trip. Commands are queued locally and sent together on `execute()`. This is critical for performance in measurement loops — 10 writes in one round-trip instead of 10 sequential ones.

**Allowed in pipeline** — commands that do real work:

| Category | Commands |
|----------|----------|
| KV store | `kset`, `kget`, `kmget`, `kmset`, `kdel`, `kexists`, `kkeys`, `kdbsize`, `kflush`, `kgetall` |
| Bench | `btake`, `brelease`, `bsafe`, `bclear` |
| Instruments | `iadd`, `iremove`, `ilist`, `iinit`, `ireconnect`, `iwait`, `isafe` |
| Watch guards | `iwatch`, `iunwatch`, `iwatches` |
| Resource I/O | `iread`, `iwrite`, `iraw`, `imread`, `iload`, `isave` |
| Measurements | `mget`, `mgetall`, `mkeys` |
| Server | `ping` |

**Blocked in pipeline** — introspection and streaming commands that don't belong in a batch:

| Command | Reason |
|---------|--------|
| `JOURNAL` | Large introspection snapshot |
| `MONITOR`, `SUBSCRIBE`, `UNSUBSCRIBE` | Enter streaming mode |
| `IRESOURCES` | Instrument introspection |
| `DRIVER LIST` | Driver introspection |

```python
# Typical measurement loop with pipeline
for freq in frequencies:
    with tc.pipeline() as pipe:
        pipe.iwrite("vsg CH1:FREQ", freq)
        pipe.iread("pm POWER", meas=True)
        pipe.iread("sa ACPR", meas=True)
        pipe.kset(f"meas:{freq}:done", "1")
        results = pipe.execute()
    power, acpr = results[1], results[2]
```

---

## Architecture

### Component Map

| Component           | Module           | Responsibility                                                                 |
|---------------------|------------------|--------------------------------------------------------------------------------|
| Network Layer       | `server.py`      | Accept TCP connections, parse/serialize RESP2, feed commands to the event loop  |
| Protocol            | `protocol.py`    | RESP2 parser/serializer (all 5 types + inline commands)                         |
| Key-Value Store     | `store.py`       | In-memory dict for KSET/KGET/KDEL. Reserved prefixes, per-key RO ownership     |
| Instrument Manager  | `instruments.py` | Instrument registry, the bench, route commands to driver instances              |
| Watch Guards        | `watch.py`       | Periodic reads, thresholds, actions, trip latch                                 |
| Transports          | `transport.py`   | VISA, TCP socket and serial, each with a timeout on every wait for a response   |
| Command Registry    | `commands.py`    | Dispatch table: command name → handler function. All built-in commands          |
| Event System        | `events.py`      | Server-side pub/sub for instrument, bench, KV, measurement and session events  |
| Journal             | `journal.py`     | What was done on the bench, one line per entry: in memory and, if asked, on file |

### Request Flow

```
Client → TCP Socket → RESP Parser (protocol.py)
  → Event Loop (server.py)
  → Dispatch Table Lookup (commands.py)
  → Handler Execution
    → [store.py | instruments.py | direct response]
  → RESP Serializer (protocol.py) → TCP Socket → Client
```

The event loop processes one command at a time. Driver calls are executed via `asyncio.to_thread()` with `asyncio.wait_for()` timeout. If the timeout expires, the instrument goes to `FAULT`.

### Concurrency Model

TestCore uses `asyncio`. The TCP server accepts connections concurrently. Each connection has its own read buffer and RESP parser. Parsed commands are dispatched sequentially from the event loop by default — the Redis model: I/O is multiplexed, execution is serial.

Commands that act on the bench are dispatched one at a time; passive commands (`BINFO`, `ILIST`, `IRESOURCES`, `IWATCHES`, `MGET`, KV reads, `PING`, `JOURNAL` …) are answered at once, also while an instrument command is running. Transport concurrency is handled at a lower level: each `Instrument` carries an `asyncio.Lock` acquired inside `_call_driver()` before every driver call and held until the call has really ended. This means watch guards and foreground commands (IREAD, IWRITE) can coexist on the same instrument without transport collisions. `IMREAD` uses `asyncio.gather` to read all requested resources concurrently — per-instrument serialization is provided automatically by each instrument's lock.

### Project Structure

```
testcore/
├── __init__.py          # Package exports, __version__ (single source of truth)
├── __main__.py          # Entry point (python -m testcore)
├── server.py            # AsyncIO TCP server, client handler
├── protocol.py          # RESP2 parser/serializer
├── store.py             # Key-value store with reserved prefixes
├── instruments.py       # Instrument registry, the bench, two instrument states
├── commands.py          # Command dispatch table, all 48 handlers
├── watch.py             # WatchManager singleton, guard tasks (IWATCH/IUNWATCH/IWATCHES)
├── events.py            # EventBus pub/sub, event publishing helpers
├── journal.py           # Journal: last entries in memory, every entry on file
├── transport.py         # VISA / TCP socket / serial transports
├── base_driver.py       # BaseDriver ABC, ScpiDriver base, DriverError
└── drivers/
    ├── dryrun/          # Built-in dry-run simulator
    ├── agilent33500/    # Agilent 33500 (48 resources, ARB support)
    └── generic_scpi/    # Passthrough-only, any SCPI instrument

testcore_client/         # Python client library
├── __init__.py
├── client.py            # TestCore sync client (pipeline, events)
├── connection.py        # TCP socket, RESP encoding and parsing
└── exceptions.py        # Exception hierarchy, error mapping

cli/                     # Windows C CLI client
├── testcore_cli.c       # CLI source (AGPL-3.0)
├── build.bat            # MinGW build script
└── linenoise/           # Line editing library (BSD-2-Clause)

tests/                   # 884 tests, 26 files, pytest
```

---

## RESP2 Protocol

TestCore implements RESP2 (Redis Serialization Protocol).

| Type          | Prefix | Example                        | Use                    |
|---------------|--------|--------------------------------|------------------------|
| Simple String | `+`    | `+OK\r\n`                     | Success responses      |
| Error         | `-`    | `-ERR unknown command\r\n`     | Error responses        |
| Integer       | `:`    | `:1000\r\n`                    | Counters, timestamps   |
| Bulk String   | `$`    | `$5\r\nhello\r\n`             | Binary-safe values     |
| Array         | `*`    | `*2\r\n$3\r\nfoo\r\n...`      | Multi-value responses  |
| Null          | `$`    | `$-1\r\n`                     | Key not found          |

Clients send commands as RESP arrays of bulk strings. Inline commands (plain text + `\r\n`) are also accepted for telnet compatibility.

---

## Key Concepts

| Concept | Description |
|---------|-------------|
| **Driver** | A Python module implementing `BaseDriver`. Stateless, reusable across multiple instruments of the same type. |
| **Instrument** | A physical device registered with a unique name. It is `OK`, or `FAULT` with the reason. |
| **Bench** | All the instruments registered in the server. One connection at a time controls it: the controller. |
| **Resource** | A capability exposed by a driver (e.g., `FREQ`, `POWER`, `VOLTAGE`). Addressed as `instrument:resource`. |

### The Bench

One thing is taken and released: the whole bench.

```
            BTAKE                        BRELEASE, or the connection closes
  free ───────────────→ taken by one ───────────────────────────────────────→ free
                        connection        every instrument made safe,
                        (the controller)  watches stopped, last values STALE
```

| Who | Can do |
|-----|--------|
| **Controller** (the connection that sent `BTAKE`) | Everything: `IADD`, `IREMOVE`, `IINIT`, `IRECONNECT`, `IREAD`, `IWRITE`, `IRAW`, `IMREAD`, `ILOAD`, `ISAVE`, `IWAIT`, `IWATCH`, `IUNWATCH`, `ISAFE`, `BSAFE`, `BCLEAR`, `BRELEASE`, `SHUTDOWN` |
| **Observer** (every other connection) | Look: `BINFO`, `ILIST`, `IRESOURCES`, `IWATCHES`, `MGET`, `MGETALL`, `MKEYS`, `JOURNAL`, `MONITOR`, `SUBSCRIBE`, `INFO`. The KV store stays open to everyone, reads and writes |

Key behaviors:
- A command that acts on an instrument, sent by an observer, is refused with who holds the bench and since when: `-LOCKED bench in use by TCSeq (session 3) since 09:12:04`. With nobody holding it: `-IDLE bench not taken: BTAKE first`.
- Reading is for the controller too: a read is not passive on an instrument (it can change its configuration and takes bus time). Observers get the values from `MGET` and from the events.
- **One rule for losing the bench, whatever the cause** (`BRELEASE`, or the controller's connection closing): the watches are stopped, `safe_state()` is called on every instrument in the order they were added, the last values are marked `STALE`, the bench is free.
- **The bench is freed even if a safe state fails.** The instrument that could not be made safe is in `FAULT`, the answer to `BRELEASE` is `-FAULT bench released, NOT safe: …`, and `BINFO` keeps it in `last_loss.not_safe` for whoever takes the bench next.

### Instrument States

| State   | Meaning | Instrument commands |
|---------|---------|---------------------|
| `OK`    | The instrument answers | Accepted |
| `FAULT` | It did not answer in time, the driver failed unexpectedly, or it could not be made safe. The reason is kept | `-FAULT psu is FAULT (no answer within 5 s (read)): use IRECONNECT` |

- An error **answered by the instrument** (unknown resource, value refused) is `-DRIVER …` and leaves it `OK`.
- `IRECONNECT name` closes and reopens the connection: the only way out of `FAULT`. The settings of the instrument are not restored.
- There is no "initialized" state: an instrument can be read right after `IADD`. `IINIT` is a command that resets it, to be used when the test wants a known starting point.

### Key-Value Store

The store is a Python `dict`. Keys and values are strings. Identical to Redis string type semantics.

**Reserved key prefixes:** `_sys:`, `_drv:`, `_inst:`, `_sess:`, `_lock:`, `_watch:`, `_meas:`. Client keys must not start with them: KSET on such a key returns `-READONLY`. The server does not write keys there either: introspection is done with `INFO`, `BINFO` and `JOURNAL`.

Client keys can be marked read-only with `KSET key value RO`. Only the creating session can modify or delete them. Other clients get `-READONLY`. Protection is released automatically on disconnect. See KSET command reference for details.

### Event System

When server-side events occur, subscribed clients receive async RESP push messages. Clients subscribe via `SUBSCRIBE`. This is a minimal subset of Redis Pub/Sub — only server-generated events, no client-to-client messaging.

| Channel              | Fires when                                                    |
|----------------------|---------------------------------------------------------------|
| `instrument`         | `ADD`, `REMOVE`, `INIT`, `FAULT` (with the reason), `RECONNECT`, `GUARD_FAULT`, `GUARD_SIGNAL` |
| `bench`              | `taken` (who), `lost` (who, the cause, the instruments that are not safe) |
| `session`            | Client connects or disconnects                                |
| `kv`                 | KSET stores a value (key, value, session_id)                  |
| `kv:<glob>`          | KSET with key matching glob pattern (filtered server-side)    |
| `meas`               | A value is stored or invalidated: `IREAD … MEAS`, every watch reading, `STALE` when the bench is lost |

KV event filtering allows dashboard clients to react to specific changes without polling:

```
SUBSCRIBE kv              -- all KSET events
SUBSCRIBE kv:meas:*       -- only keys starting with "meas:"
SUBSCRIBE kv:alert:*      -- only keys starting with "alert:"
```

### Session Management

Each TCP connection is a session with a sequential integer ID. On disconnect:

1. If the session was the controller, the bench is lost with cause `connection closed`: watches stopped, `safe_state()` on every instrument, last values `STALE`, bench free.
2. Its read-only keys (`KSET … RO`) are released.
3. An event is published on the `session` channel.
4. The session is removed from the MONITOR and SUBSCRIBE lists.

Hardware is never left in an undefined state after a client crash.

A client that does not read what it is sent (events, MONITOR lines) is disconnected after 1 s: an observer cannot slow down the surveillance.

---

## Command Reference (48 commands)

### Command Naming

Commands use **prefix-based naming** and **Redis-style subcommands**:

| Pattern | Category | Examples |
|---------|----------|---------|
| *(none)* | Server | `PING`, `SHUTDOWN`, `INFO`, `MONITOR`, `SUBSCRIBE` |
| `CLIENT *` | Client subcommands | `CLIENT ID`, `CLIENT LIST`, `CLIENT NAME` |
| `COMMAND *` | Command subcommands | `COMMAND LIST` |
| `DRIVER *` | Driver subcommands | `DRIVER LIST` |
| `K*` | Key-Value store | `KSET`, `KGET`, `KDEL`, `KKEYS` |
| `B*` | Bench | `BTAKE`, `BRELEASE`, `BINFO`, `BSAFE`, `BCLEAR` |
| `I*` | Instruments | `IADD`, `IREAD`, `IWATCH`, `ISAVE` |
| `M*` | Measurements | `MGET`, `MGETALL`, `MKEYS` |

### Server Commands

#### PING [message]
Returns `PONG` or echoes the message.
```
PING           →  +PONG
PING hello     →  $5\r\nhello
```

#### SHUTDOWN
Stops the server. Sent by the controller, which loses the bench first (cause `shutdown`: every instrument made safe, as for `BRELEASE`), or by any connection while the bench is free. An observer gets `-LOCKED` while another program holds the bench. The answer is sent before the server stops; then every connection is closed. A program that started the server itself (TCSeq) uses it to stop it.
```
SHUTDOWN       →  +OK
SHUTDOWN       →  -FAULT bench released, NOT safe: psu (…)      (the server stops anyway)
```

#### INFO [section]
Returns server information as bulk string. Sections: `server`, `clients`, `store`, `instruments`, `health`. Without argument, returns all.

#### TIME
Returns `[unix_seconds, microseconds]`. Identical to Redis TIME.

#### JOURNAL [count | +offset [count] | ALL | CLEAR] [REL]
Returns the last entries of the journal, kept in memory (1,000 by default). Tail-style syntax:
```
JOURNAL            →  last 10 entries (default)
JOURNAL 20         →  last 20 entries
JOURNAL +50        →  from entry 50 onward
JOURNAL +50 10     →  10 entries starting at offset 50
JOURNAL ALL        →  all entries in memory
JOURNAL CLEAR      →  clear the entries in memory (the file is not touched)
JOURNAL 20 REL     →  last 20 entries with the time elapsed since the previous one
```

**The journal is the story of the control connection and of the server.** Everything the controller sends is written, from its `BTAKE` to its `BRELEASE`, reads included. What the observers send is not written, and neither is what is sent while nobody holds the bench: none of it can touch an instrument. `MONITOR` still shows every command of every client, live.

One line per entry: local date and time, who, what, how it ended. An error is written with its text. What the server does on its own is written too, with author `server`; the actions of a guard have author `guard:<instrument>:<resource>`.
```
2026-12-09 03:11:58.402 [tsl] IWRITE vsg CH1:FREQ 900e6 -> ok
2026-12-09 03:12:05.118 [server] TRIP pm POWER: 41.2 > MAX 40
2026-12-09 03:12:05.120 [guard:pm:POWER] ISAFE vsg -> ok
2026-12-09 03:12:05.300 [tsl] IREAD sa ACPR -> TRIPPED pm POWER: 41.2 > MAX 40 at 03:12:05; confirm with BCLEAR
2026-12-09 03:40:10.007 [server] FAULT psu: safe state failed: no confirmation within 2 s
2026-12-09 03:40:10.009 [server] BENCH LOST: connection closed; controller tsl (session 3); NOT safe: psu
```

| Line of the server | When |
|---|---|
| `SERVER START version … on host:port`, `SERVER STOP` | start and clean stop. A file that ends without `SERVER STOP` is a server that was killed |
| `BENCH LOST: <cause>; controller <who>; every instrument safe` or `…; NOT safe: a, b` | the bench is released or lost, whatever the cause |
| `FAULT <instrument>: <reason>` | an instrument goes to `FAULT` |
| `TRIP <instrument> <resource>: <cause>` | a guard trips; its actions follow. `TRIP …: actions failed: …` if one failed |
| `SIGNAL <instrument> <resource>: <cause>` | a `DO NONE` guard signals |

Of the controller, `PING`, `JOURNAL` and `COMMAND LIST` are not written; the single readings of a watch are not written either. A command longer than 1,000 characters is cut.

**On file.** With `--journal-file FILE` every line is also appended to `FILE`, as soon as it is recorded: if the server is killed, at most the line in progress is lost. It is the witness of an unattended run.
- If the file cannot be opened the server does not start.
- The file never grows past **5 MB** (about 70,000 lines), so it opens in any text editor. At the limit it is renamed to `FILE.1`, replacing the previous one, and a new file starts: the last 5 to 10 MB are always on disk.
- If writing fails while the server runs (disk full), the server goes on. `BINFO` shows it under `journal` (`error`, and `lost`: the lines that are not in the file), and when writing works again the file gets a line `JOURNAL FILE written again: N lines missing`.

#### CLIENT ID
Returns the numeric session ID of the current connection.

#### CLIENT LIST
Returns info about all connected clients as bulk string.

#### CLIENT NAME [name]
Without argument, returns current name. With argument, assigns a human-readable name.

#### COMMAND LIST [pattern]
Returns array of all registered command names. Glob-style pattern filtering.
```
COMMAND LIST           →  ["PING", "INFO", "KSET", ...]
COMMAND LIST I*        →  ["IADD", "IREAD", "IWRITE", ...]
```

#### MONITOR
Enters monitor mode: streams every command from every client in real time. Sending any command exits monitor mode.
```
MONITOR  →  +OK
         →  1706140800.123456 [#3] "KSET" "freq" "1000"
         →  1706140801.234567 [test-pc#3] "IREAD" "awg:CH1:FREQ"
```

#### SUBSCRIBE channel [channel ...]
Subscribes to event channels. Connection enters subscriber mode.
```
SUBSCRIBE instrument bench
SUBSCRIBE kv:meas:*
```

#### UNSUBSCRIBE [channel ...]
Unsubscribes from channels. Without arguments, unsubscribes from all.

### Key-Value Commands

#### KSET key value [NX|XX] [RO]
Sets a key. `NX`: only if not exists. `XX`: only if exists. `RO`: read-only for other clients — only the session that set the key can overwrite or delete it. Protection is released when the owning client disconnects. Returns `OK` or nil.
```
KSET meas:freq 900e6           →  +OK
KSET meas:freq 900e6 NX        →  $-1  (already exists)
KSET meas:freq 900e6 RO        →  +OK  (protected from other clients)
```

#### KGET key
Returns value or nil.

#### KMGET key [key ...]
Returns array of values for multiple keys. Nil for missing keys.
```
KMGET meas:power meas:freq meas:evm  →  ["-12.3", "900e6", "1.23"]
```

#### KMSET key value [key value ...]
Sets multiple keys atomically.
```
KMSET meas:power -12.3 meas:freq 900e6  →  +OK
```

#### KDEL key [key ...]
Removes one or more keys. Returns count of deleted keys.

#### KEXISTS key [key ...]
Returns count of specified keys that exist.

#### KKEYS pattern
Returns all keys matching glob pattern.

#### KDBSIZE
Returns number of client keys (excluding reserved prefixes).

#### KFLUSH
Removes all client keys. Reserved prefixes untouched.

#### KGETALL [prefix]
Returns all key-value pairs as a flat array `[k1, v1, k2, v2, ...]`. Excludes reserved prefixes. Optional prefix filters keys.
```
KGETALL               →  ["freq", "1000", "power", "-12.3", ...]
KGETALL meas:         →  ["meas:power", "-12.3", "meas:freq", "900e6"]
```

### Bench Commands

#### BTAKE
Takes the bench: the connection becomes the controller. Answers with the state of the bench, the same JSON document as `BINFO`, so the controller knows at once what it has taken: instruments in `FAULT`, how the bench was lost the last time. Sent again by the controller it answers the same way and changes nothing.
```
BTAKE  →  {"owner": {"session": 1, ...}, "trip": null, "last_loss": null, "instruments": {...}}
BTAKE  →  -LOCKED bench in use by TCSeq (session 1) since 09:12:04      (from another connection)
```

#### BRELEASE
**Controller only.** Stops the watches, puts every instrument in its safe state (sources switched off, analysis instruments reset), marks the last values `STALE` and frees the bench. Every instrument is attempted and the bench is freed in any case:
```
BRELEASE  →  +OK
BRELEASE  →  -FAULT bench released, NOT safe: psu safe_state failed: no confirmation within 2 s; use IRECONNECT
```
The same happens when the connection of the controller closes.

#### BINFO
For anyone. One JSON document (indented; shown compact here):
```
BINFO  →  {
  "owner": {"session": 3, "name": "TCSeq", "since": 1796721124.52},
  "trip": null,
  "last_loss": {"cause": "connection closed", "ts": 1796717003.1, "session": 2, "name": "night-run", "not_safe": []},
  "instruments": {
    "psu": {"driver": "keysight_e36xx", "state": "OK", "reason": "", "source": true,
            "watches": 1, "calls": 412, "errors": 0, "mean_response_ms": 3.2},
    "sa":  {"driver": "generic_scpi", "state": "FAULT", "reason": "no answer within 5 s (read)", "source": false,
            "watches": 0, "calls": 37, "errors": 1, "mean_response_ms": 12.8}
  },
  "journal": {"file": "C:/runs/journal.log", "error": null, "lost": 0}
}
```
- `owner`: who holds the bench (`null` if free). `name` is what the client set with `CLIENT NAME`
- `trip`: the guard that tripped and waits for `BCLEAR` (`instrument`, `resource`, `cause`, `ts`, `outcome`), or `null`
- `last_loss`: how the bench was lost the last time. `cause` is `released` or `connection closed`; `not_safe` lists the instruments that could not be made safe
- `instruments`: in the order they were added. `source` is `true` for drivers with `SAFE_STATE_CRITICAL`
- `journal`: `null` if the server was started without `--journal-file`; otherwise the file, the problem that keeps it from being written (`null` when all is well) and the number of lines that are not in it

The identity of an instrument is not in the document: the server sends nothing that was not asked for. The controller reads it with `IRAW name *IDN?`.

`BSAFE` and `BCLEAR` are described with the watch guards.

### Instrument Lifecycle Commands

#### IADD name driver_path [address] [key=value ...]
**Controller only.** Creates an instrument instance. Opens transport based on address, passes it to the driver. State → `OK`. Nothing is sent to the instrument. SCPI drivers require an address — only DryRun works without one.

Address routing (handled by TestCore transport layer):
- VISA strings (`*::INSTR`, `GPIB*`, `USB*`) → pyvisa
- Raw TCP (`host:port`) → socket
- Serial (`COM*`, `/dev/tty*`) → pyserial

Optional `key=value` parameters are passed to the transport layer (e.g., `baudrate=115200`) and to the driver's `connect()` config, so a driver can take its own settings from the bench file. `timeout=` sets the transport timeout (see Timeout and Watchdog).

A driver given as a file path is the class defined in that file; a class only imported there (for example a base driver) is ignored, and a file that defines two driver classes is refused.

```
IADD awg  agilent33500 TCPIP0::192.168.1.10::inst0::INSTR           →  +OK
IADD psu  keysight_e36xx TCPIP::192.168.1.20::5025                  →  +OK
IADD smu  keithley2400 COM3 baudrate=115200                          →  +OK
IADD sim  dryrun                                                      →  +OK
```

#### IREMOVE name
**Controller only.** Stops its watches, calls `safe_state()` and `disconnect()`, removes it from the bench.

#### IINIT name [config_file_path] [TST]
**Controller only.** Brings the instrument to a known starting point: `*RST` + `*CLS`. Optional config file (driver-proprietary format). Optional `TST` flag runs `*TST?` self-test. Calls `init()`, then `discover()` to refresh the resource list. It is not required before reading or writing.
```
IINIT awg                          →  +OK
IINIT awg ./configs/awg_setup.cfg  →  +OK
IINIT awg TST                      →  +OK  (with self-test)
```

#### IRECONNECT name
**Controller only.** Closes the connection to the instrument and opens it again. The only way out of `FAULT`. State → `OK`; the settings of the instrument are not restored. If the instrument still does not answer: `-DRIVER <name> reconnect failed: …` and it stays in `FAULT`.

#### ILIST
Returns array of all instrument names, in the order they were added. For anyone.

#### IRESOURCES name
Returns the resource list the driver declared at `IADD`, `IINIT` and `IRECONNECT`. The instrument is not asked: for anyone.

#### DRIVER LIST
Returns array of registered driver module names.

### Resource Access Commands

#### IREAD instrument resource [MEAS]
Reads current value from hardware. **Controller only.** The `MEAS` flag stores the result as a timestamped measurement entry (see Measurement Commands).
```
IREAD awg CH1:FREQ          →  "1000000.0"
IREAD psu VOLTAGE MEAS      →  "3.300"       (with MEAS storage)
```

#### IWRITE instrument resource value
Writes a value. **Controller only.**
```
IWRITE awg CH1:FREQ 900e6    →  +OK
IWRITE psu VOLTAGE 3.3        →  +OK
```

#### IRAW instrument command_string
Raw SCPI passthrough. **Controller only.**
```
IRAW awg "*IDN?"                    →  "Agilent,33522A,..."
IRAW dmm "MEAS:VOLT:DC?"           →  "1.23456"
```

#### IMREAD resource [resource ...]
Multi-read in one command. Returns array. **Controller only.** Reads on different instruments run concurrently. All reads are attempted; if one fails the reply is its error, without the other values.
```
IMREAD awg:CH1:FREQ awg:CH1:AMPL psu:VOLTAGE  →  ["1e9", "2.5", "3.3"]
```

#### ILOAD instrument target file_path
Loads data from file into instrument (e.g., CSV waveform into arb generator). Driver-specific.
```
ILOAD awg CH1:MyWave ./waveforms/pulse.csv  →  "1024 points loaded"
```

#### ISAVE instrument target file_path
Saves data from instrument to file. Driver-specific.

#### IWAIT name
Waits for the instrument to complete all pending operations. **Controller only.** Calls `*OPC?` on the instrument and blocks until it returns `1`. Used after operations that may complete asynchronously (burst sequences, sweep completion, arbitrary waveform playback).
```
IWRITE awg CH1:BURS_NCYC 1000
IWAIT awg              →  +OK  (blocks until burst complete)
IREAD awg CH1:FREQ     →  "1000000.0"
```

### Measurement Commands

The MEAS system provides structured, timestamped measurement storage separate from the general-purpose KV store. While `KSET` stores raw strings with no metadata, MEAS entries carry value, timestamp, and status — giving clients a reliable way to know *when* a reading was taken and *whether it is still valid*.

#### How it works

Any `IREAD` call with the `MEAS` flag stores the result as a MEAS entry alongside returning the value:

```
IREAD awg CH1:FREQ MEAS    →  "1000000.0"   (also stored as MEAS entry)
IREAD awg CH1:FREQ          →  "1000000.0"   (read-only, no storage)
```

Each MEAS entry contains:
- **value** — the reading as a string (or null if the read failed)
- **ts** — Unix timestamp of when the reading was taken
- **status** — `OK`, `ERROR`, or `STALE`

When the bench is released or lost, all MEAS entries are marked `STALE` — the hardware has been made safe, so previous readings no longer describe it. Subscribers on the `meas` channel receive notifications for every MEAS write and invalidation.

#### Use cases

**Dashboard with live readings** — A test script reads power and frequency with `MEAS` flag at each sweep point. A dashboard client subscribes to `meas` events and displays current values with timestamps. When the test finishes and releases the bench, all readings flip to `STALE` — the dashboard greys them out automatically.

**Multi-instrument snapshot** — A pipeline of `IREAD … MEAS` reads several resources in one round-trip. Each result is stored with its own timestamp:

```python
# Read four instruments in one round-trip, all stored as MEAS
with tc.pipeline() as pipe:
    for target in ("pm1 POWER", "pm2 POWER", "sa ACPR", "vsg CH1:FREQ"):
        pipe.iread(target, meas=True)
    results = pipe.execute()

# Later, retrieve stored results (from any client)
tc.mgetall("pm1")    # {"pm1 POWER": {"value": "-42.3", "ts": 1706140800.1, "status": "OK"}}
```

**Post-test verification** — After a test run, `MGETALL` returns every measurement taken with its timestamp and status. A validation script can check that no readings are `STALE` or `ERROR` before accepting the results.

#### MGET instrument resource
Returns a single MEAS entry as JSON. Same `instrument resource` addressing as `IREAD`.
```
MGET pm1 POWER    →  {"value": "-42.3", "ts": 1706140800.123, "status": "OK"}
```

#### MGETALL [instrument]
Returns all MEAS entries as flat array `[key1, json1, key2, json2, ...]`. Keys use `instrument resource` format. Optional instrument filter.
```
MGETALL              →  ["pm1 POWER", "{...}", "sa ACPR", "{...}"]
MGETALL pm1          →  ["pm1 POWER", "{...}"]
```

#### MKEYS [instrument]
Returns MEAS key names in `instrument resource` format. Optional instrument filter.
```
MKEYS                →  ["pm1 POWER", "pm2 POWER", "sa ACPR", "vsg CH1:FREQ"]
MKEYS pm1            →  ["pm1 POWER"]
```

### Watch Guard Commands

The watch guard system registers background tasks that read hardware resources at a fixed interval and apply safety thresholds. It is the one thing that runs in parallel to the commands of the controller: if a reading falls outside the range, or cannot be taken, the server runs the actions declared with the guard (or switches off every source), marks the MEAS entry `GUARD_FAULT`, and refuses the instrument commands of the controller with `-TRIPPED …` until it sends `BCLEAR`. The reflex is in the server; what to do next is up to the client.

Watch guards complement MEAS: instead of the client polling and reacting, the server monitors and acts automatically.

#### IWATCH name resource interval_ms [MIN=val] [MAX=val] [DO action ...]
Registers a periodic read of `instrument:resource`, every `interval_ms` milliseconds (minimum 100 ms). With `MIN` and/or `MAX` it is a guard, and **`DO` is mandatory**: a threshold always says what it does. `DO NONE` signals only (event `GUARD_SIGNAL`, once per excursion; nothing switched off, nobody blocked). Otherwise `DO` is followed by the actions, one quoted command line each: `ISAFE name`, `BSAFE`, `IWRITE name resource value`, `IRAW name command`. They are checked when the guard is declared (the instruments must be on the bench) and run in the written order when it trips. **Controller only**; the instrument must be `OK`.

Registering a watch on an already-watched resource replaces the previous watch.
```
IWATCH psu VOLTAGE 500 MIN=3.0 MAX=3.6 DO NONE  →  +OK   (signal only)
IWATCH psu VOLTAGE 500 MIN=3.0 MAX=3.6    →  -ERR a threshold requires DO: the actions to run, or DO NONE to signal only
IWATCH psu CURRENT 200                     →  +OK   (polling only, no thresholds)
IWATCH pm POWER 500 MAX=40 DO "ISAFE sg"   →  +OK   (power meter over 40 dBm: generator off)
IWATCH psu IDRAIN 200 MAX=1.5 DO "ISAFE sg" "IWRITE psu DRAIN_OUT OFF" "IWRITE psu GATE_OUT OFF"
IWATCH psu IDRAIN 200 MAX=2.0 DO "BSAFE"   →  +OK   (every source off)
```

Each poll:
1. Reads the resource via `_call_driver()` (serialized by instrument lock)
2. Stores the result as a MEAS entry (`OK` status)
3. Checks thresholds. The guard trips if the value is out of range, **is not a number, cannot be read, or the instrument is in `FAULT`**: losing the safety measurement counts as exceeding the limit
4. Publishes the events, after the reflex and without waiting for the subscribers

On a trip, in this order:
1. the bench is latched: the controller's `IREAD`, `IWRITE`, `IRAW`, `IMREAD`, `IWAIT`, `ILOAD`, `ISAVE` answer `-TRIPPED pm POWER: 41.2 > MAX 40 at 03:12:05; confirm with BCLEAR`
2. the actions run in order. If one fails, the list stops and every source of the bench is switched off (as `BSAFE`)
3. events: `meas` with status `GUARD_FAULT`, and `GUARD_FAULT` on the `instrument` channel with `cause`, `actions`, `safe_state` (`ok` or what could not be done)

If an action failed, the refusal says what failed and what was done instead: `…; actions failed: <text>`.

The instrument that was read is not touched and stays `OK`. The guard that tripped is disarmed until `BCLEAR`; the other guards stay armed. Actions are plain command lines, with no waits and no conditions: a longer procedure is the client's job, after it learns of the trip. A guard trips at the first reading out of range.

#### ISAFE name
Puts one instrument in its safe state; the bench is kept. **Controller only.** `-FAULT …` if the instrument could not be made safe: it is then in `FAULT`.

#### BSAFE
**Controller only.** Switches off every **source** instrument of the bench (drivers with `SAFE_STATE_CRITICAL`), in the order they were added, and keeps the bench. Analysis instruments keep their configuration. Every source is attempted: `-FAULT not safe: …` lists the failures. With no source on the bench it answers `-ERR no source instrument to switch off`. `generic_scpi` is not a source: an instrument that matters for safety needs its own driver.

#### BCLEAR
**Controller only.** "I have seen the trip, go on": reopens the instrument commands and arms the guards again. If the value is still out of range, the guard trips again at the next reading.

#### IUNWATCH name resource | name ALL | ALL
Stops one or more watch guards. **Controller only.** The stopped resource's MEAS entry is marked `STALE`.
```
IUNWATCH psu VOLTAGE     →  +OK   (stop one resource)
IUNWATCH psu ALL         →  +OK   (stop all watches on psu)
IUNWATCH ALL             →  +OK   (stop all watches of the bench)
```

#### IWATCHES [instrument]
Lists registered watches, for anyone. Without argument, returns all. With instrument name, filters to that instrument.
```
IWATCHES          →  ["psu:VOLTAGE:500:MIN=3.0:MAX=3.6", "psu:CURRENT:200", "pm:POWER:500:MAX=40.0:DO=1:TRIPPED", "pa:TEMP:1000:MAX=70.0:DO=NONE"]
IWATCHES psu      →  ["psu:VOLTAGE:500:MIN=3.0:MAX=3.6", "psu:CURRENT:200"]
```
`DO=<n>` is the number of actions; `TRIPPED` marks a guard that fired and waits for `BCLEAR`.

#### Watch lifecycle
- **BRELEASE**, or the controller's connection closing — stops all watches before the instruments are made safe; a trip waiting for `BCLEAR` is dropped with them
- **IREMOVE** — stops the watches of the instrument before disconnecting the driver
- **Instrument in `FAULT`** — a guard on it trips (the safety measurement is lost); a watch without thresholds waits, and resumes after `IRECONNECT`
- **Two connections** — a client that must know of a trip at once opens a second connection and subscribes to `instrument`: the event arrives while the first one is waiting for a long command. Passive commands (`BINFO`, `MGET`, `MGETALL`, `KGET`, `PING` …) never wait for an instrument command

---

## Bench Configuration File

The `--bench` flag loads a configuration file that pre-populates the instrument registry at server startup. This eliminates the need for every client script to repeat the `IADD` bootstrap sequence.

```bash
python -m testcore --bench bench.cfg
```

### File format

One instrument per line, using the same syntax as `IADD`:

```
# bench.cfg
# name  driver              address                              [key=value ...]
awg     agilent33500        TCPIP0::192.168.1.10::inst0::INSTR
psu     keysight_e36xx      TCPIP::192.168.1.20::5025
dmm     keithley2400        COM3                                 baudrate=115200
sim     dryrun
```

- Lines starting with `#` are comments
- Blank lines are ignored
- A line with fewer than 2 tokens (name + driver) is skipped with a warning
- A failed `IADD` (driver not found, connection error) logs a warning and skips that instrument — other lines continue loading

The server loads the file and leaves the bench free: the first client that sends `BTAKE` controls the instruments. The order of the lines is the order in which the instruments are made safe.

---

## Error Handling

All errors are RESP error strings with a class prefix:

| Prefix       | Meaning                                                            |
|--------------|--------------------------------------------------------------------|
| `ERR`        | Generic: unknown command, wrong argument count, syntax error       |
| `IDLE`       | Nobody holds the bench: send `BTAKE` first                         |
| `LOCKED`     | The bench is held by another connection (who and since when follow) |
| `FAULT`      | The instrument is in `FAULT` (use `IRECONNECT`), or could not be made safe |
| `TRIPPED`    | A guard tripped: the controller confirms with `BCLEAR`             |
| `DRIVER`     | Error from driver (DriverError message follows); a timeout also puts the instrument in `FAULT` |
| `READONLY`   | Reserved key prefix, or key is RO and owned by another session     |
| `NORESOURCE` | Resource does not exist                                            |

Examples:
```
-IDLE bench not taken: BTAKE first
-LOCKED bench in use by TCSeq (session 3) since 09:12:04
-FAULT psu is FAULT (no answer within 5 s (read)): use IRECONNECT
-TRIPPED pm POWER: 41.2 > MAX 40 at 03:12:05; confirm with BCLEAR
-DRIVER unknown resource: INVALID
```

---

## Configuration

Command-line arguments:

| Parameter        | Default     | CLI Flag           | Description                              |
|------------------|-------------|--------------------|-----------------------------------------|
| `bind`           | `127.0.0.1` | `--bind`          | Listen address                           |
| `port`           | `6399`      | `--port`          | Listen port                              |
| `driver_timeout` | `5.0`       | `--driver-timeout` | Watchdog timeout for driver calls (s)   |
| `journal_size`   | `1000`      | `--journal-size`  | Journal entries kept in memory           |
| `journal_file`   | *(none)*    | `--journal-file`  | Append the journal to this file too (5 MB, one previous file kept) |
| `max_clients`    | `64`        | `--max-clients`   | Maximum simultaneous connections         |
| `bench`          | *(none)*    | `--bench`         | Bench config file (see Bench Configuration File) |
| `loglevel`       | `info`      | `--loglevel`      | Logging verbosity                        |

### Reliability

- **Graceful shutdown:** On SIGINT/SIGTERM, `safe_state()` + `disconnect()` on all instruments before exit.
- **Max clients:** Connections beyond limit are rejected with `-ERR max clients reached`.
- **RESP buffer limit:** 1 MB per client. Oversized messages close the connection.
- **Release safety:** If `safe_state()` fails, the instrument goes to `FAULT` and the bench is released anyway: the answer to `BRELEASE`, the `bench` event and `BINFO` (`last_loss.not_safe`) name the instrument that is not safe. A driver of a source instrument reports the failure by raising `DriverError` from `safe_state()`: the Agilent 33500 driver does so when an output cannot be switched off or the instrument does not confirm within 2 s (cable unplugged, instrument off or hung). Analysis instruments get a `*RST` and are not waited for.
- **Slow clients:** a client that does not read its events or MONITOR lines for 1 s is disconnected.
- **Journal on file:** with `--journal-file` every command and every fact of the server is on disk as soon as it happens. The safety of the bench does not depend on the disk: if the file cannot be written the server goes on and says so in `BINFO`.

---

## Writing a Driver

Drivers implement the `BaseDriver` abstract class:

```python
from testcore import BaseDriver, DriverError

class MyInstrumentDriver(BaseDriver):
    def connect(self, config: dict) -> None:
        """Open VISA/TCP connection. Called on IADD and IRECONNECT.
        config contains a ready-to-use transport object."""

    def disconnect(self) -> None:
        """Close connection. Called on IREMOVE, IRECONNECT and shutdown. Must not raise."""

    def init(self, selftest: bool = False) -> None:
        """Reset instrument (*RST + *CLS). Self-test (*TST?) if requested. Called on IINIT."""

    def configure(self, config_path: str) -> None:
        """Apply proprietary config file. Called on IINIT with path."""

    def discover(self) -> list[str]:
        """Return available resources. Called on IADD, IINIT and IRECONNECT;
        IRESOURCES answers with the last list returned."""
        return ["FREQ", "POWER", "MODULATION"]

    def read(self, resource: str) -> str:
        """Read a resource value."""

    def write(self, resource: str, value: str) -> None:
        """Write a resource value."""

    def passthrough(self, command: str) -> str:
        """Raw SCPI tunneling. Called on IRAW."""

    def load(self, target: str, file_path: str) -> str:
        """Load data from file into instrument. Called on ILOAD."""

    def save(self, target: str, file_path: str) -> str:
        """Save data from instrument to file. Called on ISAVE."""

    def safe_state(self) -> None:
        """Put instrument in safe/idle state. Called on BRELEASE, when the
        controller disconnects, on IREMOVE, ISAFE, BSAFE and shutdown.
        Source instrument (set SAFE_STATE_CRITICAL = True): switch the outputs
        off with dedicated commands, have the instrument confirm, and raise
        DriverError if anything failed. The exception is the only way the
        server knows the instrument was not made safe. With ScpiDriver:
            self._make_safe(["OUTP OFF"])
        Analysis instrument: best effort, do not raise. ScpiDriver's default
        sends *RST and does not wait."""

    def wait_complete(self) -> None:
        """Block until all pending operations complete (*OPC?). Called on IWAIT.
        ScpiDriver provides a default implementation via self.opc()."""

    def info(self) -> dict:
        """Return metadata: vendor, model, serial, version. The server does not
        call it: the controller asks the instrument with IRAW name *IDN?."""
```

### DriverError

Drivers signal errors via `raise DriverError(message)`. The server returns `-DRIVER <message>`. The instrument stays `OK`. Any other exception type puts it in `FAULT`.

### ScpiDriver Base

For SCPI instruments, `ScpiDriver` provides a base class with built-in `*RST`, `*CLS`, `*TST?`, `*IDN?` handling, system error checking, and passthrough. Subclass it and define a `_RESOURCES` dict mapping resource names to SCPI query/write strings.

### Bundled Drivers

- **DryRun** (`drivers/dryrun/`) — Simulator for testing without hardware. Stores values in memory, echoes passthrough commands. No address required.
- **Agilent 33500** (`drivers/agilent33500/`) — Waveform generator. 48 mapped resources per channel (frequency, amplitude, burst, sweep, modulation, ARB). CSV waveform loading via ILOAD. Auto-detects 1/2 channel models.
- **Generic SCPI** (`drivers/generic_scpi/`) — Passthrough-only driver. Connect any SCPI instrument without writing a custom driver. Use `IRAW` for all communication. Supports line-by-line SCPI config files.

### Driver Lifecycle Sequence

1. **IADD**: Import module → instantiate → open transport → `connect(config)` → `discover()` → state `OK`
2. **IINIT** (optional reset): `configure(path)` if provided → `init(selftest)` → `discover()`
3. **IRECONNECT**: `disconnect()` → new transport → `connect(config)` → `discover()` → state `OK`
4. **BRELEASE** / controller disconnect: `safe_state()` on every instrument (`FAULT` if it raises)
5. **IREMOVE**: `safe_state()` → `disconnect()` → removed

### Timeout and Watchdog

Every driver method call is wrapped in `asyncio.to_thread()` + `asyncio.wait_for()` with configurable timeout (default: 5s). If timeout fires: the instrument goes to `FAULT`, all subsequent commands return `-FAULT` until `IRECONNECT`.

**Transport timeouts.** Every transport (VISA, TCP socket, serial) also has its own timeout on every wait for a response, 5 s by default (`timeout=` on `IADD`: milliseconds for VISA, seconds for socket and serial). When the instrument does not answer, the transport raises `TransportTimeout` and the instrument goes to `FAULT`, exactly as with the watchdog. So does a connection lost or closed by the instrument; `IRECONNECT` opens it again.

**Safe state.** Instruments are of two kinds, and a driver says which with `SAFE_STATE_CRITICAL` (shown by `BINFO` as `"source": true` or `false`):

| Kind | Examples | `safe_state()` | If it cannot be done |
|---|---|---|---|
| Critical | power supplies, generators: anything that drives the bench | dedicated commands that switch the outputs off (not `*RST`), then `*OPC?` so the instrument confirms, all within 2 s | `FAULT`; the release says which instrument is not safe |
| Best effort (default) | oscilloscopes, analyzers | `*RST` is sent, with no confirmation and no waiting for it to complete | nothing: it is not a risk for the bench |

The 2 s timeout is set on the transport of the instrument being made safe only and the previous one is restored afterwards; a driver can change it with `SAFE_STATE_TIMEOUT`. `generic_scpi` is best effort: a source instrument needs a driver with its own `safe_state()` to be made safe reliably.

---

## Running Tests

```bash
python -m pytest tests/ -v          # 884 tests
python -m pytest tests/ --tb=short  # compact output
python -m pytest tests/ -k "monitor"  # filter by name
```

---

## TC Sequencer (accessory)

The folder [`sequencer/`](sequencer/README.md) holds **TC Sequencer (TCSeq)**, a graphical editor
and runner of test sequences built on TestCore. It is a prototype, documented in Italian. It is
not part of the `testcore` package: it has its own virtual environment (PySide6), it reaches the
instruments only through TestCore, as the controller of the bench, and if no server answers it
starts one from this repository. It shows what a client of TestCore needs: one control
connection, one observation connection for the events, the guards armed with `IWATCH … DO`.

---


## License

AGPL-3.0
