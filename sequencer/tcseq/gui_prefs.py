"""View choices of the GUI, kept between sessions: theme, animation speed, Diagnostics, window
position and size, panel sizes, tabs shown, column widths, sections collapsed.

They belong to the GUI, not to the station or the sequences: a file of their own, separate from
the station state (state.py) and from the sequence files. Written when the window closes, read when
it opens. A missing or unreadable file means the defaults; writing it never raises.

Location: TCSEQ_GUI, otherwise state/gui.json next to the program.
"""

from __future__ import annotations

import json
import os

PATH = os.path.abspath(os.environ.get("TCSEQ_GUI") or
                       os.path.join(os.path.dirname(os.path.dirname(__file__)), "state", "gui.json"))


def load(path=None):
    try:
        with open(path or PATH, encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def save(prefs, path=None):
    """Returns None, or the error text."""
    path = path or PATH
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(prefs, fh, indent=2)
        os.replace(tmp, path)
    except OSError as e:
        return str(e)
    return None
