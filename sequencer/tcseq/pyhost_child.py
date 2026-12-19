"""The process that runs the functions of the Python steps. Started by pyhost.py with the
interpreter of the bench: only the standard library here, and nothing of TCSeq.

    <interpreter> pyhost_child.py <modules folder>

One JSON line in, JSON lines out:
    <- {"ready": "3.9.12"}                                        once, at the start
    -> {"module": "rf_utils", "function": "ramp_step", "args": {...}}
    <- {"loaded": true}                                           the module is imported
    <- {"result": {...}}  or  {"error": "...", "traceback": "..."}

What a module prints goes to stderr (pyhost.py shows it in the Output), never in the replies.
"""

import importlib
import json
import os
import platform
import queue
import sys
import threading
import traceback


def plain(o):
    """numpy arrays and numbers as lists and numbers; anything else cannot cross the process."""
    if hasattr(o, "tolist"):
        return o.tolist()
    raise TypeError("a value of type %s cannot be returned (numbers, strings, booleans, lists)"
                    % type(o).__name__)


def failure(text, e, folder):
    """The error reply: where it happened in the user's code, and the traceback without ours."""
    te = traceback.TracebackException(type(e), e, e.__traceback__)
    frames = [f for f in te.stack if f.filename != __file__ and not f.filename.startswith("<frozen ")]
    te.stack = traceback.StackSummary.from_list(frames)
    own = [f for f in frames if os.path.dirname(os.path.abspath(f.filename)) == folder]
    where = " (%s line %d)" % (os.path.basename(own[-1].filename), own[-1].lineno) if own else ""
    return {"error": "%s %s: %s%s" % (text, type(e).__name__, e, where), "traceback": "".join(te.format())}


def main():
    folder = os.path.abspath(sys.argv[1])
    # the replies have a private copy of stdout: prints of the modules (also from C code) go to stderr
    requests_in = os.fdopen(os.dup(0), "rb")
    replies = os.fdopen(os.dup(1), "wb")
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    os.dup2(2, 1)
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [folder] + [p for p in sys.path if os.path.abspath(p or ".") != here]

    def send(msg):
        replies.write(json.dumps(msg, default=plain).encode("ascii") + b"\n")
        replies.flush()

    todo = queue.Queue()

    def read():
        for line in iter(requests_in.readline, b""):
            todo.put(line)
        if todo.unfinished_tasks:       # TCSeq is gone while a function runs: do not stay behind
            os._exit(1)
        todo.put(None)                  # end of the run: a normal exit (atexit of the modules)

    def run(req):
        name, function = req["module"], req["function"]
        try:
            mod = importlib.import_module(name)
        except BaseException as e:
            return failure("%s.py failed to load:" % name, e, folder)
        path = os.path.join(folder, name + ".py")
        if os.path.normcase(os.path.abspath(getattr(mod, "__file__", None) or "")) != os.path.normcase(path):
            return {"error": "%s is also the name of a module of Python: rename %s.py" % (name, name)}
        send({"loaded": True})
        fn = getattr(mod, function, None)
        if not callable(fn):
            return {"error": "%s.%s not found" % (name, function)}
        try:
            out = fn(**req["args"])
        except BaseException as e:
            return failure("%s.%s raised" % (name, function), e, folder)
        return {"result": {str(k): v for k, v in out.items()} if isinstance(out, dict) else {"return": out}}

    threading.Thread(target=read, daemon=True).start()
    send({"ready": platform.python_version()})
    while True:
        line = todo.get()
        if line is None:
            return
        req = json.loads(line.decode("ascii"))
        reply = run(req)
        try:
            send(reply)
        except (TypeError, ValueError) as e:
            send({"error": "%s.%s: %s" % (req["module"], req["function"], e)})
        todo.task_done()


if __name__ == "__main__":
    main()
