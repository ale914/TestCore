# DryRun Driver — CLI Examples

Simulated instrument for testing. Default resources: `CH1`, `CH2`, `VOUT`, `FREQ`.

## Setup

```
BTAKE
IADD sim dryrun
```

`BTAKE` takes the bench: this connection is the controller.

## Read / Write Resources

```
IREAD sim VOUT
"0.0"

IWRITE sim VOUT 3.3
OK

IREAD sim VOUT
"3.3"

IWRITE sim FREQ 1000
OK

IREAD sim FREQ
"1000"
```

## Discover Resources

```
IRESOURCES sim
1) "CH1"
2) "CH2"
3) "VOUT"
4) "FREQ"
```

## Read Multiple

```
IMREAD sim:VOUT sim:FREQ
1) "3.3"
2) "1000"
```

## Passthrough (IRAW)

```
IRAW sim *IDN?
"DRYRUN_ECHO: *IDN?"

IRAW sim MEAS:VOLT?
"DRYRUN_ECHO: MEAS:VOLT?"
```

## Bench Info

```
BINFO
{
  "owner": {
    "session": 1,
    "name": "",
    "since": 1796721124.52
  },
  "trip": null,
  "last_loss": null,
  "instruments": {
    "sim": {
      "driver": "dryrun",
      "state": "OK",
      "reason": "",
      "source": false,
      "watches": 0,
      "calls": 4,
      "errors": 0,
      "mean_response_ms": 0.21
    }
  }
}
```

## Load CSV Data

```
ILOAD sim CH1:TestWave /path/to/data.csv
"42 points loaded"
```

## Save Data (ISAVE)

```
ISAVE sim SCREEN /tmp/screenshot.png
"72 bytes saved"

ISAVE sim DATA /tmp/trace.csv
"4 rows saved"
```

Supported targets:
- `SCREEN` — simulated screenshot (PNG header)
- `DATA` — export all resource values as CSV

## Teardown

```
IREMOVE sim
OK

BRELEASE
OK
```

## Full Session Example

```
testcore#1 > BTAKE
{ ...the state of the bench... }
testcore#1 > IADD sim dryrun
OK
testcore#1 > IRESOURCES sim
1) "CH1"
2) "CH2"
3) "VOUT"
4) "FREQ"
testcore#1 > IWRITE sim VOUT 5.0
OK
testcore#1 > IREAD sim VOUT
"5.0"
testcore#1 > KSET meas:voltage 5.0
OK
testcore#1 > KGET meas:voltage
"5.0"
testcore#1 > BRELEASE
OK
```
