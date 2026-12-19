"""Where the files of TCSeq are, and how they are read and written.

Two folders, two owners:
  bench/      the bench: bench.json (instruments, BenchVars, corrections, report script)
              and exactly one .tcseq, the flow. Prepared once by who runs the bench; every
              test sequence of the bench uses them. TCSEQ_BENCH moves it.
  sequences/  the test sequence files (.tcseq), one per product. TCSEQ_SEQUENCES moves it.

Both are sequence files of the same format: "kind" in the file says which one it is ("flow" for the
flow, "client" for a test sequence file).

New, Open and Save as work on the test sequence file. Save writes the file of the sequence on
screen (test sequence file or flow), Save all every modified file, the bench included.
"""

from __future__ import annotations

import json
import os

from .model import Bench, SeqFile, Sequence

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BENCH_DIR = os.path.abspath(os.environ.get("TCSEQ_BENCH") or os.path.join(ROOT, "bench"))
SEQ_DIR = os.path.abspath(os.environ.get("TCSEQ_SEQUENCES") or os.path.join(ROOT, "sequences"))


class FilesError(Exception):
    """A file or a folder that is not as it must be: the text says what and where."""


def read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except json.JSONDecodeError as e:
        raise FilesError(f"{path}: not a valid file ({e})")


def read_text(path):
    """The text on disk, None when there is no file: to see if somebody else changed it."""
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except (OSError, UnicodeDecodeError):
        return None


def write_json(path, data):
    """Write through a temporary file: a failure never leaves half a file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def load_bench(d=None):
    """(flow, flow path, bench, bench path) from the bench folder."""
    d = os.path.abspath(d or BENCH_DIR)
    if not os.path.isdir(d):
        raise FilesError(f"bench folder {d} does not exist (TCSEQ_BENCH moves it)")
    bench_path = os.path.join(d, "bench.json")
    if not os.path.isfile(bench_path):
        raise FilesError(f"bench folder {d}: bench.json is missing")
    flows = sorted(n for n in os.listdir(d) if n.endswith(".tcseq"))
    if len(flows) != 1:
        raise FilesError(f"bench folder {d}: one .tcseq expected, the flow, found {len(flows)}"
                         + (f": {', '.join(flows)}" if flows else ""))
    flow_path = os.path.join(d, flows[0])
    try:
        flow = SeqFile.from_dict(read_json(flow_path))
        bench = Bench.from_dict(read_json(bench_path))
    except (KeyError, TypeError, ValueError) as e:
        raise FilesError(f"bench folder {d}: {e!r}")
    if flow.kind != "flow":
        raise FilesError(f"{flow_path}: not a flow (kind {flow.kind!r})")
    flow.name = flows[0]
    return flow, flow_path, bench, bench_path


def load_seq(path):
    """A test sequence file."""
    try:
        f = SeqFile.from_dict(read_json(path))
    except OSError as e:
        raise FilesError(f"{path}: {e.strerror or e}")
    except (KeyError, TypeError, ValueError) as e:
        raise FilesError(f"{path}: {e!r}")
    if f.kind != "client":
        raise FilesError(f"{path}: this is a flow, not a test sequence file")
    f.name = os.path.basename(path)
    return f


def check_place(path, flow_path):
    """A test sequence file stays out of the bench folder and has another name than the flow:
    FileVars, kept values and results say the file by its name."""
    if os.path.normcase(os.path.dirname(os.path.abspath(path))) == os.path.normcase(os.path.dirname(flow_path)):
        raise FilesError(f"{path}: the bench folder is for the flow only, test sequence files go in {SEQ_DIR}")
    name = os.path.basename(flow_path)
    if os.path.normcase(os.path.basename(path)) == os.path.normcase(name):
        raise FilesError(f"{path}: {name} is the name of the flow, a test sequence file needs another one")


def new_seq():
    """A new test sequence file: Entry, the sequence the flow calls, empty."""
    return SeqFile("untitled.tcseq", "client", sequences=[Sequence("Entry", "")])


def write_demo(bench_dir=None, seq_dir=None, overwrite=False):
    """Write the demo (tcseq/demo.py) as files: bench/bench.json, bench/flow.tcseq,
    sequences/rf_char.tcseq. Existing files are kept unless overwrite. Returns the paths written."""
    from .demo import make_bench, make_client, make_flow
    bench_dir = os.path.abspath(bench_dir or BENCH_DIR)
    seq_dir = os.path.abspath(seq_dir or SEQ_DIR)
    out = []
    for d, name, obj in ((bench_dir, "bench.json", make_bench()), (bench_dir, None, make_flow()),
                         (seq_dir, None, make_client())):
        path = os.path.join(d, name or obj.name)
        if overwrite or not os.path.exists(path):
            write_json(path, obj.to_dict())
            out.append(path)
    return out


if __name__ == "__main__":
    import sys
    written = write_demo(overwrite="--overwrite" in sys.argv)
    print("\n".join(written) if written else "demo files already there (--overwrite to write them again)")
