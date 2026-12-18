"""Autonomous GUI self-test for the TCSeq prototype.

Drives the real editor window with QtTest (keys, clicks, typing in the
property fields), builds a new sequence from scratch, runs it, debugs the
demo sequence, and saves screenshots for visual inspection.

    .venv\\Scripts\\python tests\\ui_selftest.py            # offscreen
    .venv\\Scripts\\python tests\\ui_selftest.py --show     # visible window
    options: --out DIR (default test_output)  --keep (leave window open at the end)

Exit code 0 when every check passes.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

ap = argparse.ArgumentParser()
ap.add_argument("--show", action="store_true", help="show the window instead of running offscreen")
ap.add_argument("--keep", action="store_true", help="keep the window open at the end (with --show)")
ap.add_argument("--out", default=os.path.join(ROOT, "test_output"))
ARGS = ap.parse_args()

if not ARGS.show:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    if sys.platform == "win32":
        os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")
os.environ["TCSEQ_AUTO"] = "1"          # auto-answer operator dialogs (serial SN-0001, …)
# user Python modules: work on a copy, the scenarios create and edit module files
import json                                                            # noqa: E402
import shutil                                                          # noqa: E402
MOD_DIR = os.path.join(ARGS.out, "modules")
shutil.rmtree(MOD_DIR, ignore_errors=True)
shutil.copytree(os.path.join(ROOT, "modules"), MOD_DIR,
                ignore=shutil.ignore_patterns("__pycache__"))
os.environ["TCSEQ_MODULES"] = MOD_DIR
# station state (kept values): a fresh file for every self-test run
STATE_FILE = os.path.join(ARGS.out, "station_state.json")
if os.path.exists(STATE_FILE):
    os.remove(STATE_FILE)
os.environ["TCSEQ_STATE"] = STATE_FILE
# view preferences of the GUI: a fresh file, never the user's
GUI_FILE = os.path.join(ARGS.out, "gui.json")
if os.path.exists(GUI_FILE):
    os.remove(GUI_FILE)
os.environ["TCSEQ_GUI"] = GUI_FILE
# results database and run diaries: fresh for every self-test run
DB_FILE = os.path.join(ARGS.out, "tcseq.db")
LOGS_DIR = os.path.join(ARGS.out, "logs")
if os.path.exists(DB_FILE):
    os.remove(DB_FILE)
shutil.rmtree(LOGS_DIR, ignore_errors=True)
os.environ["TCSEQ_DB"] = DB_FILE
os.environ["TCSEQ_LOGS"] = LOGS_DIR
# TestCore: the GUI starts its own on a free port (and stops it at the end)
import socket                                                          # noqa: E402
with socket.socket() as _s:
    _s.bind(("127.0.0.1", 0))
    os.environ["TCSEQ_TC_PORT"] = str(_s.getsockname()[1])
import sqlite3                                                         # noqa: E402

from PySide6.QtCore import QEventLoop, QPoint, Qt, QTimer             # noqa: E402
from PySide6.QtGui import QColor, QFont                                # noqa: E402
from PySide6.QtTest import QTest                                       # noqa: E402
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFormLayout, QLabel, QLineEdit, QMenu,
                               QPushButton, QToolButton)  # noqa: E402

app = QApplication(sys.argv)
app.setStyle("Fusion")
app.setFont(QFont("Segoe UI", 9))

from tcseq import ui                                                     # noqa: E402
from tcseq.model import GROUPS                                           # noqa: E402
from tcseq import pymod                                                  # noqa: E402
from tcseq.model import read_list                                        # noqa: E402
from tcseq.theme import T, apply_theme                                   # noqa: E402

RESULTS = []
SHOTS = []


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def check(name, cond, detail=""):
    RESULTS.append((bool(cond), name, detail))
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {name}" + (f"  — {detail}" if detail and not cond else ""))
    return bool(cond)


def shot(w, name):
    os.makedirs(ARGS.out, exist_ok=True)
    path = os.path.join(ARGS.out, f"{name}.png")
    app.processEvents()
    w.grab().save(path)
    SHOTS.append(path)
    print(f"  [shot] {path}")


def wait(ms=30):
    # an event loop as in the application: QTest.qWait keeps the interpreter busy while it
    # waits, and the thread of the engine (worker.py) would crawl
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def wait_until(pred, timeout=20.0, step=10):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        wait(step)
    return pred()


def settle(w, timeout=20.0):
    """The engine works in its own thread: wait until what was asked of it is done."""
    return wait_until(lambda: not w.worker.busy, timeout)


def key(w, k, mod=Qt.NoModifier, target=None):
    """Real key press, delivered to the focused widget (so window shortcuts fire)."""
    QTest.keyClick(target or app.focusWidget() or w, k, mod)
    wait()


def col_dist(a: QColor, b: QColor):
    return abs(a.red() - b.red()) + abs(a.green() - b.green()) + abs(a.blue() - b.blue())


def near(a: QColor, hex_b: str, tol=40):
    return col_dist(a, QColor(hex_b)) <= tol


def find_item(w, name, group=None):
    seq = w.cur_seq
    for g in GROUPS:
        if group and g != group:
            continue
        for s in seq.groups[g]:
            if s.name == name:
                return s, w.item_by_id.get(s.id)
    return None, None


def group_item(w, g):
    for i in range(w.steps.topLevelItemCount()):
        it = w.steps.topLevelItem(i)
        if it.data(ui.C_BP, ui.STEP_ROLE) == ("group", g):
            return it
    return None


def tree_pixel(w, item, x, dy=2):
    """Color at viewport x, `dy` px below the top of the item's row (avoids text)."""
    img = w.steps.viewport().grab().toImage()
    r = w.steps.visualItemRect(item)
    return img.pixelColor(x, r.top() + dy)


def col_x(w, col, off=0):
    return w.steps.header().sectionViewportPosition(col) + off


def field(w, label):
    """Widget in the properties form row whose label is `label`."""
    form = w.props_scroll.widget().layout()
    if not isinstance(form, QFormLayout):
        return None
    # Measure: unit on the Measurement row, both limits on the Limits row
    row_label, idx = {"Unit": ("Measurement", 1), "Low limit": ("Limits", 0),
                      "High limit": ("Limits", 1), "Tolerance": ("Nominal", 1),
                      "Ignore case": ("Expected", 1)}.get(label, (label, 0))
    for r in range(form.rowCount()):
        li = form.itemAt(r, QFormLayout.LabelRole)
        fi = form.itemAt(r, QFormLayout.FieldRole)
        if not (li and li.widget() and li.widget().text() == row_label and fi):
            continue
        if fi.widget() and fi.widget().objectName() != "rowbox":
            return fi.widget()
        lay = fi.widget().layout() if fi.widget() else fi.layout()
        if lay is not None:
            ws_ = [lay.itemAt(i).widget() for i in range(lay.count())]
            ws_ = [x for x in ws_ if x is not None and not isinstance(x, (QLabel, QToolButton))]
            return ws_[idx] if idx < len(ws_) else None
    return None


def type_into(w, label, text):
    wd = field(w, label)
    if wd is None:
        check(f"property field '{label}' exists", False)
        return
    if isinstance(wd, QComboBox) and not wd.isEditable():
        wd.setCurrentText(text)
        wait()
        return
    le = wd.lineEdit() if isinstance(wd, QComboBox) else wd
    le.setFocus()
    le.selectAll()
    QTest.keyClicks(le, text)
    if hasattr(le, "comp"):
        le.comp.popup().hide()
    le.editingFinished.emit()
    wait()


def insert_via_catalog(w, query):
    """Ctrl+I → type in the step filter → Enter (the real keyboard path)."""
    key(w, Qt.Key_I, Qt.ControlModifier)
    if not w.cat_filter.hasFocus():
        w.focus_step_catalog()       # offscreen focus can lag: fall back to the action
    QTest.keyClicks(w.cat_filter, query)
    QTest.keyClick(w.cat_filter, Qt.Key_Return)
    wait()
    sel = w.selected_steps()
    return sel[-1][2] if sel else None


def click_gutter(w, item):
    r = w.steps.visualItemRect(item)
    x = col_x(w, ui.C_BP, w.steps.header().sectionSize(ui.C_BP) // 2)
    QTest.mouseClick(w.steps.viewport(), Qt.LeftButton, Qt.NoModifier, QPoint(x, r.center().y()))
    wait()


def run_and_wait(w, timeout=30):
    return wait_until(lambda: w.mode in ("idle", "paused"), timeout)


def last_start(w):
    """The last '══ Start' line of the Output (F5 empties the Output: compare the entry, not a count)."""
    return next((e for e in reversed(w.log_entries) if e[1].startswith("══ Start")), None)


def start_with_key(w, k, mod, action, label):
    """Press the shortcut; check it started a run (runs may end instantly)."""
    before = last_start(w)
    if app.activeWindow() is not w:          # e.g. a completer popup took activation
        w.activateWindow()
        QTest.qWaitForWindowActive(w, 1000)
    w.steps.setFocus()
    key(w, k, mod)
    if not check(f"{label} shortcut starts the run", last_start(w) is not before):
        action.trigger()


def set_speed(w, idx):
    w.set_speed(idx)
    wait()


# ---------------------------------------------------------------------------
# scenarios
# ---------------------------------------------------------------------------

def s_product(w):
    print("\n== product look: names, Properties, context menu, Diagnostics view")
    check("Diagnostics off by default: no trace tab, no console",
          not w.diagnostics and not w.side_tabs.isTabVisible(w.side_tabs.indexOf(w.trace_tab))
          and not w.console.isVisible())
    check("speed: no slider, Execute › Animation speed, Full speed by default",
          not hasattr(w, "speed") and w.speed_idx == len(ui.SPEEDS) - 1
          and [a.text() for a in w.speed_group.actions() if a.isChecked()] == ["Full speed"])
    tabs = [w.side_tabs.tabText(i) for i in range(w.side_tabs.count())]
    check("tab names", tabs[:4] == ["Output", "Results", "Messages", "Instruments"], str(tabs))
    cats = [t for t, _ in ui.STEP_CATALOG]
    check("step catalog without TC prefixes", cats[:2] == ["Instruments", "Bench session"]
          and ui.STEP_CATALOG[0][1] == ["Write", "Read", "Raw", "Test"]
          and ui.STEP_CATALOG[1][1] == ["Take", "Init", "Command", "Release"])
    select_seq(w, "client", "Entry")
    st, it = select_step(w, "ACPR")
    body = w.props_scroll.widget()
    title = body.findChild(QLabel, "StepTitle")
    check("type description is a tooltip of the title, not a paragraph", title is not None
          and "Read a value" in title.toolTip()
          and not any("Read a value" in lab.text() for lab in body.findChildren(QLabel)))
    check("Test: unit beside the name, limits on one row",
          any(lab.text() == "Limits" for lab in body.findChildren(QLabel))
          and body.findChildren(QLineEdit, "") is not None)
    form = w._props_form
    res_w = [c for c in body.findChildren(QComboBox) if c.currentText() == "" and c.isEditable()]
    raw_cmd = [e for e in body.findChildren(QLineEdit) if e.text() == ":CALC:ACPR:RES?"][0]
    check("Test Raw: Raw command shown, Resource row hidden",
          raw_cmd.isVisible() and not any(lab.text() == "Resource" and lab.isVisible()
                                          for lab in body.findChildren(QLabel)))
    tog = body.findChild(QToolButton, "exec_toggle")
    pre = [e for e in body.findChildren(QLineEdit) if e.placeholderText() == "(always)"][0]
    check("Execution collapsed when all defaults", tog is not None and not tog.isChecked()
          and not pre.isVisible(), tog.text() if tog else "none")
    tog.click()
    wait()
    check("Execution expands on click", pre.isVisible())
    shot(w, "00_props_measure")
    tog.click()
    wait()
    select_step(w, "Ramp to target")
    body = w.props_scroll.widget()
    check("Sub Sequence: no signature line, descriptions as tooltips",
          not any("Ramp(target" in lab.text() for lab in body.findChildren(QLabel))
          and not any("Target output power" in lab.text() for lab in body.findChildren(QLabel))
          and "Target output power" in body.findChild(QComboBox, "bind_target").toolTip())

    labs = [lab.text() for lab in body.findChildren(QLabel)]
    check("Sub Sequence arrows follow the data: input ←, output →",
          any("<b>target</b>" in t and t.endswith("←") for t in labs)
          and any("<b>p_reached</b>" in t and t.endswith("→") for t in labs), str([t for t in labs if "<b>" in t][:3]))
    select_seq(w, "client", "Ramp")
    select_step(w, "Compute step")
    labs = [lab.text() for lab in w.props_scroll.widget().findChildren(QLabel)]
    check("Python arrows follow the data: input ←, output →",
          any("<b>target</b>" in t and t.endswith("←") for t in labs)
          and any("<b>next</b>" in t and t.endswith("→") for t in labs))
    select_seq(w, "client", "Entry")
    select_step(w, "Ramp to target")

    # context menu: frequent actions on top, the rest in sub menus
    m = w.build_steps_menu()
    top = [a.text().split("\t")[0] for a in m.actions() if not a.isSeparator()]
    check("context menu grouped", top == ["Open Ramp", "Insert step", "Cut", "Copy", "Paste", "Duplicate",
                                          "Delete", "Rename", "Run mode", "Run and debug", "View"], str(top))
    ins = m.findChild(QMenu, "insert_menu")
    subs = [a.text() for a in ins.actions() if not a.isSeparator() and not a.text().startswith("Search")]
    check("Insert step by category (client file: no UUT flow steps)",
          subs == ["Instruments", "Bench session", "Flow", "Data", "Calls", "Misc"], str(subs))
    paste = [a for a in m.actions() if a.text().startswith("Paste")][0]
    check("Paste disabled with an empty clipboard", paste.isEnabled() == bool(w.clipboard))
    m.deleteLater()

    w.a_diag.trigger()
    wait()
    check("View › Diagnostics shows trace and console",
          w.diagnostics and w.side_tabs.isTabVisible(w.side_tabs.indexOf(w.trace_tab))
          and w.console.isVisible())


def s_corrections(w):
    print("\n== corrections of the bench: chosen in the step (default none), x written in the step")
    from tcseq import corr as corr_mod
    from tcseq.model import FUNCS
    select_seq(w, "client", "Entry")
    st, it = select_step(w, "Output power")
    body = w.props_scroll.widget()
    cc, at = body.findChild(QComboBox, "corr"), body.findChild(QLineEdit, "corr_at")
    items = [cc.itemText(i) for i in range(cc.count())] if cc else []
    check("Test: Correction combo (none + corrections of the bench) and its x on one row",
          cc is not None and at is not None and items == ["none", "pm2_out", "vdd_cable"]
          and cc.currentText() == "pm2_out" and at.text() == "Locals.f" and at.isEnabled()
          and "s21(x" in cc.toolTip(), f"{items} {at.text() if at else None}")
    check("summary shows the correction and its x", "· pm2_out @ Locals.f" in it.text(ui.C_SUM), it.text(ui.C_SUM))
    cc.setCurrentText("none")
    wait()
    check("none: x disabled, the summary without correction, no error",
          st.props["corr"] == "none" and not at.isEnabled() and "pm2_out" not in it.text(ui.C_SUM)
          and w.st_issues.text().startswith("✓"), w.st_issues.text())
    cc.setCurrentText("pm2_out")
    wait()
    at.clear()
    at.editingFinished.emit()
    wait()
    check("a correction that uses x without x is an error that blocks the run",
          w.st_issues.text().startswith("⚠") and "uses x" in at.toolTip(), at.toolTip()[:60])
    at.setText("Locals.f")              # not typed: the completer popup would take the activation
    at.editingFinished.emit()
    wait()
    check("x restored: valid again", w.st_issues.text().startswith("✓"), w.st_issues.text())
    select_seq(w, "client", "Ramp")
    st_r, _ = select_step(w, "Read pm1")
    body = w.props_scroll.widget()
    cc, at = body.findChild(QComboBox, "corr"), body.findChild(QLineEdit, "corr_at")
    check("Read: Correction none by default, nothing to fill", cc is not None and cc.currentText() == "none"
          and not at.isEnabled() and st_r.props["corr"] == "none")
    check("formulas: only value, x and functions; value required",
          corr_mod.formula_error("value - s21(x, 'a.s2p')", FUNCS) is None
          and "does not use value" in corr_mod.formula_error("x + 1", {})
          and corr_mod.uses_x("value - 0.05 * x") and not corr_mod.uses_x("value + 0.3"))
    select_seq(w, "client", "Entry")
    w.steps.setFocus()                  # not on a Properties field (rebuilt, then destroyed)
    wait()


def s_variables(w):
    print("\n== Variables: right-click menu, Del / F2 keys")
    select_seq(w, "client", "Entry")
    check("no + / ✕ buttons in the Variables panel",
          not any(b.text().startswith("+ ") or b.text() == "✕" for b in w.findChildren(QToolButton)
                  if b.isVisible() and b.parent() is w.vars.parentWidget()))
    m = w.build_vars_menu(-1)
    new = m.findChild(QMenu, "vars_new")
    check("empty area: only New variable", [a.text() for a in m.actions()] == ["New variable"]
          and [a.text() for a in new.actions()] == ["Params · input", "Params · output", "Locals", "FileVars", "Bench"])
    new.actions()[3].trigger()                          # New variable › File
    wait()
    QTest.keyClick(app.focusWidget(), Qt.Key_Return)    # accept the proposed name
    wait()
    f = w.ws.client
    var = f.globals[-1]
    check("new File variable declared", var.name.startswith("var") and var.scope == "FileVars", var.name)
    r = [i for i, (sc, v) in enumerate(w.var_rows) if v is var][0]
    m = w.build_vars_menu(r)
    texts = [a.text().split("\t")[0] for a in m.actions() if not a.isSeparator()]
    check("row menu: rename, type, keep, copy, delete", texts == ["New variable", f"FileVars.{var.name}", "Rename",
                                                                 "Type", "Keep between runs", "Copy reference",
                                                                 "Delete"], str(texts))
    tm = [a for a in m.actions() if a.text() == "Type"][0]
    m.findChildren(QMenu)[1].actions()[1].trigger()     # Type › String
    wait()
    check("Type › String", var.type == "String", var.type)
    r = [i for i, (sc, v) in enumerate(w.var_rows) if v is var][0]
    m = w.build_vars_menu(r)
    [a for a in m.actions() if a.text() == "Copy reference"][0].trigger()
    check("Copy reference", QApplication.clipboard().text() == f"FileVars.{var.name}", QApplication.clipboard().text())
    # Del with a step still selected in the tree: deletes the variable, not the step
    st, it = find_item(w, "ACPR")
    w.steps.setCurrentItem(it)
    it.setSelected(True)
    n_steps = sum(len(g) for g in w.cur_seq.groups.values())
    r = [i for i, (sc, v) in enumerate(w.var_rows) if v is var][0]
    w.vars.setFocus()
    w.vars.setCurrentCell(r, 1)
    wait()
    QTest.keyClick(w.vars, Qt.Key_Delete)
    wait()
    check("Del in Variables deletes the variable, not the selected step",
          var not in f.globals and sum(len(g) for g in w.cur_seq.groups.values()) == n_steps)
    QTest.keyClick(w.vars, Qt.Key_F2)
    wait()
    check("F2 in Variables renames (edits the name)", w.vars.state() == ui.QAbstractItemView.State.EditingState
          and w.vars.currentColumn() == 1)
    QTest.keyClick(app.focusWidget(), Qt.Key_Escape)
    wait()


def s_testcore(w):
    print("\n== TestCore: started by TCSeq, bench panel, Wait, another program on the bench")
    check("TCSeq started TestCore on its port", w.link.connected and w.link.started_here,
          w.link.where())
    states = {w.bench_tree.topLevelItem(i).text(0): w.bench_tree.topLevelItem(i).text(1)
              for i in range(w.bench_tree.topLevelItemCount())}
    check("bench panel: every instrument OK (BINFO)", set(states.values()) == {"OK"}
          and len(states) == len(w.ws.bench.instruments), str(states))
    check("resources from TestCore (IRESOURCES)", "POWER" in w.ws.bench.instruments["pm1"]["resources"])

    n = len(w.engine.trace)
    w._bench_command(["IRECONNECT", "pm1"])
    settle(w)
    texts = [e["text"] for e in w.engine.trace[n:]]
    check("Reconnect with the bench free: BTAKE, IRECONNECT, BRELEASE",
          [t for t in texts if t in ("BTAKE", "IRECONNECT pm1", "BRELEASE")]
          == ["BTAKE", "IRECONNECT pm1", "BRELEASE"], str(texts))

    seq = ui.Sequence("WaitOnly")
    wait_step = ui.Step.make("Wait", "Settle", seconds="0.6")
    seq.groups["Main"].append(wait_step)
    w.ws.client.sequences.append(seq)
    w.commit(refresh_steps=True)
    w.refresh_seq_tree()
    select_seq(w, "client", "WaitOnly")
    check("the temporary sequence is selected", w.cur == ("client", "WaitOnly"), str(w.cur))
    set_speed(w, len(ui.SPEEDS) - 1)
    t0 = time.time()
    w.a_run_seq.trigger()
    check("Wait: the run waits inside the step, the GUI goes on",
          wait_until(lambda: w.engine.in_step, 5) and w.mode == "running")
    check("Wait: the run ends after the time", wait_until(lambda: w.mode == "idle", 10)
          and time.time() - t0 >= 0.6, w.engine.outcome)
    check("Wait: step time is the real time", w.engine.step_time.get(wait_step.id, 0) >= 0.6,
          str(w.engine.step_time.get(wait_step.id)))

    # a slow instrument command: the window goes on, Stop waits for the end of the command
    slow_seq = ui.Sequence("SlowOnly")
    slow = ui.Step.make("Raw", "Slow query", instrument="pm1", command="SIM:DELAY? 1.5")
    after = ui.Step.make("Log", "After the slow query", text="after")
    slow_seq.groups["Main"] = [slow, after]
    w.ws.client.sequences.append(slow_seq)
    w.commit(refresh_steps=True)
    w.refresh_seq_tree()
    select_seq(w, "client", "SlowOnly")
    ticks = []
    tm = QTimer()
    tm.timeout.connect(lambda: ticks.append(time.perf_counter()))
    w.a_run_seq.trigger()
    in_slow = wait_until(lambda: w.worker.executing and w.mode == "running"
                         and "SIM:DELAY" in (w.engine.trace[-1]["text"] if w.engine.trace else ""), 5)
    tm.start(50)
    wait(700)
    w.stop_run()                            # during the slow command: queued after it
    check("slow command: the window keeps working (a 50 ms timer fires during it)",
          in_slow and len(ticks) >= 10 and w.mode == "running", f"{len(ticks)} ticks")
    check("Stop during a slow command: said, then done after the command",
          any(e[1].startswith("Stop: after the step in progress") for e in w.log_entries[-5:])
          and wait_until(lambda: w.mode == "idle", 10) and w.engine.outcome.startswith("Terminated"),
          w.engine.outcome)
    tm.stop()
    check("…the slow command was completed, the step after it was not run",
          w.engine.step_result.get(slow.id, ("", ""))[1] == "Done" and after.id not in w.engine.step_result,
          str(w.engine.step_result.get(slow.id)))
    select_seq(w, "client", "WaitOnly")
    w.ws.client.sequences.remove(slow_seq)
    w.commit(refresh_steps=True)
    w.refresh_seq_tree()

    names = {sc: {} for sc in ui.SCOPES}
    check("expressions: TC.tripped and TC.trip are known, other TC names are not",
          ui.validate_expr("TC.tripped and TC.trip != ''", names) is None
          and "does not exist" in (ui.validate_expr("TC.foo", names) or ""))

    # a guard that trips at once; the instrument command after it is refused by TestCore
    trip_seq = ui.Sequence("TripOnly")
    raw1 = ui.Step.make("Raw", "Query while tripped", instrument="pm1", command="*IDN?")
    raw2 = ui.Step.make("Raw", "Query after BCLEAR", instrument="pm1", command="*IDN?")
    trip_seq.groups["Main"] = [
        ui.Step.make("Command", "Guard", line='IWATCH pm1 POWER 100 MAX=-200 DO "ISAFE vsg"'),
        ui.Step.make("Wait", "Let it trip", seconds="0.4"),
        raw1,
        ui.Step.make("Log", "Seen", text="tripped={TC.tripped} {TC.trip}"),
        ui.Step.make("Command", "Stop the guard", line="IUNWATCH pm1 POWER"),
        ui.Step.make("Command", "Confirm", line="BCLEAR"),
        raw2,
    ]
    w.ws.client.sequences.append(trip_seq)
    w.commit(refresh_steps=True)
    w.refresh_seq_tree()
    select_seq(w, "client", "TripOnly")
    w.a_run_seq.trigger()
    check("trip: the run ends normally", wait_until(lambda: w.mode == "idle", 10)
          and not w.engine.uut["term"] and w.engine.uut["Error"] == 0, w.engine.outcome)
    check("trip: the refused step is Tripped (not an error), the one after BCLEAR runs",
          w.engine.step_result[raw1.id][1] == "Tripped" and w.engine.step_result[raw2.id][1] == "Done"
          and w.engine.uut["Tripped"] == 1, f"{w.engine.step_result[raw1.id]} {w.engine.step_result[raw2.id]}")
    check("trip: the sequence read TC.tripped and TC.trip",
          any(e[1].startswith("tripped=True pm1 POWER: ") for e in w.log_entries))
    check("trip: banner counts the tripped step", "1 tripped" in w.run_banner.text(), w.run_banner.text())
    select_seq(w, "client", "WaitOnly")
    w.ws.client.sequences.remove(trip_seq)
    w.commit(refresh_steps=True)
    w.refresh_seq_tree()

    from testcore_client import TestCore
    other = TestCore("127.0.0.1", w.link.port, name="other")
    other.btake()
    w.a_run_seq.trigger()
    wait_until(lambda: w.mode == "idle", 10)
    check("another program holds the bench: the run is refused with its name",
          "LOCKED" in w.engine.outcome and "other" in w.engine.outcome, w.engine.outcome)
    other.close()
    check("its connection closes: the bench is free again",
          wait_until(lambda: w.link.binfo()["owner"] is None, 5))
    select_seq(w, "client", "Entry")
    w.ws.client.sequences.remove(seq)
    w.commit(refresh_steps=True)
    w.refresh_seq_tree()


def s_startup(w):
    print("\n== startup / layout")
    check("window title", w.windowTitle().endswith("— TCSeq"), w.windowTitle())
    labels = [w.steps.headerItem().text(c) for c in range(ui.NCOL)]
    check("columns Value + Status", labels[ui.C_VAL] == "Value" and labels[ui.C_STAT] == "Status", str(labels))
    check("demo validates", w.st_issues.text().startswith("✓"), w.st_issues.text())
    # header vs group row color
    hdr = w.steps.header().grab().toImage().pixelColor(col_x(w, ui.C_TYPE, 30), 4)
    g = group_item(w, "Setup")
    grp = tree_pixel(w, g, col_x(w, ui.C_SUM, 30))
    check("header color ≠ group row color", col_dist(hdr, grp) > 40,
          f"header {hdr.name()} group {grp.name()}")
    h = w.steps.header()
    from PySide6.QtWidgets import QHeaderView
    modes = {c: h.sectionResizeMode(c) for c in range(ui.NCOL)}
    check("columns: fixed breakpoint/enabled/#, all the others resizable",
          all(modes[c] == QHeaderView.Fixed for c in (ui.C_BP, ui.C_MODE, ui.C_NUM))
          and all(modes[c] == QHeaderView.Interactive for c in range(ui.NCOL)
                  if c not in (ui.C_BP, ui.C_MODE, ui.C_NUM)), str(modes))
    total = lambda: sum(h.sectionSize(c) for c in range(ui.NCOL))
    check("columns fill the view", abs(total() - w.steps.viewport().width()) <= 1,
          f"{total()} vs {w.steps.viewport().width()}")
    v0, s0 = h.sectionSize(ui.C_VAL), h.sectionSize(ui.C_SUM)
    h.resizeSection(ui.C_SUM, s0 - 40)           # drag Value's left border 40 px to the left
    wait()
    check("dragging Value's left border widens Value", h.sectionSize(ui.C_VAL) == v0 + 40
          and abs(total() - w.steps.viewport().width()) <= 1, f"{v0} → {h.sectionSize(ui.C_VAL)}")
    h.resizeSection(ui.C_SUM, s0)                # back: Summary must have room to give
    wait()
    n0 = h.sectionSize(ui.C_NAME)
    h.resizeSection(ui.C_NAME, n0 + 30)
    wait()
    check("widening another column: Summary gives the space", abs(total() - w.steps.viewport().width()) <= 1,
          f"{total()} vs {w.steps.viewport().width()}, summary {h.sectionSize(ui.C_SUM)}")
    h.resizeSection(ui.C_NAME, n0)
    h.resizeSection(ui.C_VAL, v0)
    wait()
    # no group stripe any more (removed on request)
    stripe = tree_pixel(w, g, col_x(w, ui.C_NAME, 1), dy=6)
    check("no colored group stripe", not near(stripe, T["groups"]["Setup"]), stripe.name())
    # brackets
    s_fe, it_fe = find_item(w, "For each frequency")
    s_in, it_in = find_item(w, "Set frequency")
    check("ForEach has a bracket", ("start" in [k for _, k in w.steps.brackets.get(s_fe.id, [])]))
    slot = [sl for sl, k in w.steps.brackets.get(s_in.id, []) if k == "through"]
    ok = False
    if slot:
        x = col_x(w, ui.C_NAME, int(slot[0] * w.steps.indentation() + w.steps.indentation() / 2))
        img = w.steps.viewport().grab().toImage()
        r = w.steps.visualItemRect(it_in)
        ok = any(near(img.pixelColor(xx, r.center().y()), T["bracket"], 90) for xx in range(x - 2, x + 3))
    check("bracket line drawn through inner rows", ok)
    shot(w, "01_startup_dark")


def new_sequence(w):
    """Sequences panel, right click on the empty area › New sequence."""
    m = w.build_seq_menu(None)
    [a for a in m.actions() if a.text() == "New sequence"][0].trigger()
    m.deleteLater()
    wait()


def s_new_sequence(w):
    print("\n== create a new sequence from the UI")
    check("Sequences panel: no buttons, a right-click menu", not hasattr(w, "b_add_seq")
          and [a.text() for a in w.build_seq_menu(None).actions()] == ["New sequence"])
    top = w.seq_tree.topLevelItem(0)
    m = w.build_seq_menu(top.child(0))
    check("right click on a sequence: New sequence, Rename, Delete",
          [a.text().split("\t")[0] for a in m.actions()] == ["New sequence", "Rename", "Delete"]
          and w.cur == top.child(0).data(0, ui.STEP_ROLE)[1:], str(w.cur))
    m.deleteLater()
    new_sequence(w)
    check("new sequence selected", w.cur_seq is not None and w.cur_seq.name.startswith("Sequence"),
          str(w.cur))
    seq = w.cur_seq
    # declare Locals.i and Locals.p via the variables table
    for name in ("i", "p"):
        w.build_vars_menu(-1).findChild(QMenu, "vars_new").actions()[2].trigger()   # New variable › Locals
        wait()
        r = w.vars.currentRow()
        w.vars.closePersistentEditor(w.vars.item(r, 1))
        w.vars.item(r, 1).setText(name)
        wait()
    check("Locals declared", [v.name for v in seq.locals] == ["i", "p"], str([v.name for v in seq.locals]))
    # select the Main group header so insertion goes into Main
    g = group_item(w, "Main")
    w.steps.setCurrentItem(g)
    wait()
    st = insert_via_catalog(w, "For")
    check("For inserted via catalog", st is not None and st.type == "For", st and st.type)
    type_into(w, "Variable", "Locals.i")
    type_into(w, "From", "1")
    type_into(w, "To", "3")
    st = insert_via_catalog(w, "Write")
    check("Write inserted inside For", st is not None and w.item_by_id[st.id].parent() is not None
          and w.item_by_id[st.id].parent().text(ui.C_NAME) == "For", st and st.type)
    type_into(w, "Instrument", "vsg")
    type_into(w, "Resource", "POWER")
    type_into(w, "Value", "Locals.i * 2 - 10")
    st = insert_via_catalog(w, "Test")
    type_into(w, "Name", "Power")
    type_into(w, "Measurement", "pout")
    type_into(w, "Instrument", "pm1")
    type_into(w, "Unit", "dBm")
    type_into(w, "Low limit", "-100")
    type_into(w, "High limit", "100")
    type_into(w, "Also store in", "Locals.p")
    st = insert_via_catalog(w, "Test")
    type_into(w, "Name", "Power tight")
    type_into(w, "Instrument", "pm1")
    type_into(w, "High limit", "-80")
    st = insert_via_catalog(w, "Log")
    type_into(w, "Text", "i={Locals.i} p={round(Locals.p, 2)}")
    types = [s.type for s in seq.groups["Main"]]
    check("Main = For, Write, Test, Test, Log, End",
          types == ["For", "Write", "Test", "Test", "Log", "End"], str(types))
    check("new sequence validates", w.st_issues.text().startswith("✓"), w.st_issues.text())
    shot(w, "02_new_sequence")

    print("\n== run the new sequence (Ctrl+F5)")
    set_speed(w, len(ui.SPEEDS) - 1)
    start_with_key(w, Qt.Key_F5, Qt.ControlModifier, w.a_run_seq, "Ctrl+F5")
    check("run finished", run_and_wait(w))
    m1, it1 = find_item(w, "Power")
    m2, it2 = find_item(w, "Power tight")
    check("Test 'Power' status PASS", it1.text(ui.C_STAT) == "PASS", it1.text(ui.C_STAT))
    check("Test 'Power tight' status FAIL", it2.text(ui.C_STAT) == "FAIL", it2.text(ui.C_STAT))
    check("PASS shown green", near(it1.foreground(ui.C_STAT).color(), T["pass"], 5))
    check("FAIL shown red", near(it2.foreground(ui.C_STAT).color(), T["fail"], 5))
    check("value column: only the value (no unit, no arrows)", is_number(it1.text(ui.C_VAL)), it1.text(ui.C_VAL))
    check("6 DB rows (3 iterations × 2)", w.results.rowCount() == 6,
          f"{w.results.rowCount()}: " + str([(r['name'], r['ctx']) for r in w.engine.results]))
    # "Also store in" → visible after the run in the Variables "Last run" column
    row = [r for r, (sc, v) in enumerate(w.var_rows) if sc == "Locals" and v.name == "p"][0]
    last = w.vars.item(row, 5).text()
    check("Also store in: Locals.p shows the last measured value",
          last != "" and it1.text(ui.C_VAL).startswith(last), f"last run '{last}' vs '{it1.text(ui.C_VAL)}'")
    shot(w, "03_new_sequence_done")


def select_seq(w, kind, name):
    for i in range(w.seq_tree.topLevelItemCount()):
        top = w.seq_tree.topLevelItem(i)
        for k in range(top.childCount()):
            c = top.child(k)
            if c.data(0, ui.STEP_ROLE) == ("seq", kind, name):
                w.seq_tree.setCurrentItem(c)
                c.setSelected(True)
                wait()
                return


def s_debug_demo(w):
    print("\n== breakpoint + step over a Sub Sequence (demo, F5 with UUT flow)")
    select_seq(w, "client", "Entry")
    check("Entry displayed", w.cur == ("client", "Entry"), str(w.cur))
    s_call, it_call = find_item(w, "Ramp to target")
    click_gutter(w, it_call)
    check("gutter click sets breakpoint", s_call.breakpoint)
    it_call = w.item_by_id[s_call.id]
    img = w.steps.viewport().grab().toImage()
    r = w.steps.visualItemRect(it_call)
    dot = img.pixelColor(col_x(w, ui.C_BP, w.steps.header().sectionSize(ui.C_BP) // 2), r.center().y())
    check("red breakpoint dot painted", near(dot, T["bp_dot"], 60), dot.name())

    set_speed(w, len(ui.SPEEDS) - 1)
    start_with_key(w, Qt.Key_F5, Qt.NoModifier, w.a_run_flow, "F5")
    check("paused at breakpoint", wait_until(lambda: w.mode == "paused", 20))
    fr = w.engine.frames[-1] if w.engine.frames else None
    check("paused on the Sub Sequence step", fr is not None and fr.step is s_call,
          fr and fr.step and fr.step.name)
    it_call = w.item_by_id[s_call.id]
    w.steps.clearSelection()
    wait()
    # whole row yellow: indentation area, name, summary, value
    xs = {"indent": col_x(w, ui.C_NAME, 10), "name": col_x(w, ui.C_NAME, 100),
          "summary": col_x(w, ui.C_SUM, 200), "value": col_x(w, ui.C_VAL, 150)}
    bad = {k: tree_pixel(w, it_call, x, 1).name() for k, x in xs.items()
           if not near(tree_pixel(w, it_call, x, 1), T["current"], 12)}
    check("current row fully highlighted (incl. indentation)", not bad, str(bad))
    ban = w.run_banner.text()
    check("banner at the top during the run: UUT, PAUSED, sequence › step, loop iteration",
          w.run_banner.isVisible() and "PAUSED" in ban and "Entry" in ban and "Ramp to target" in ban
          and "For each frequency <b>1/5</b>" in ban and "UUT SN-" in ban, ban[-300:])
    check("the run colour (light blue) on the banner state and on the executing row",
          T["running"].lower() in ban.lower() and T["running"].lower() in w.run_banner.styleSheet().lower()
          and T["arrow"] == T["running"], f"{T['running']} / {T['arrow']}")
    check("during the run the sequence header and its buttons are hidden (the banner says it)",
          not w.seq_header.isVisible() and not any(b.isVisible() for b in w.header_buttons))
    QTest.mouseClick(w.run_banner, Qt.LeftButton)
    wait()
    check("during the run a click on the banner does not hide it", w.run_banner.isVisible())
    shot(w, "04_breakpoint_pause")

    set_speed(w, 5)                          # 50 ms per step: slow enough to observe
    key(w, Qt.Key_F10)
    if w.mode == "paused":
        w.a_over.trigger()
    inside = wait_until(lambda: len(w.engine.frames) >= 3 and w.engine.frames[-1].seq.name == "Ramp"
                        and w.engine.frames[-1].group == "Main" and w.engine.frames[-1].pc >= 6, 20)
    check("step over runs inside Ramp", inside)
    check("the grid follows the run into the call during step over", w.cur == ("client", "Ramp"), str(w.cur))
    ban = w.run_banner.text()
    check("banner shows the sub sequence and its loop while running", "RUNNING" in ban
          and ">Ramp</u> ›" in ban and "While below target <b>" in ban, ban[-300:])
    shot(w, "05_step_over_live")
    check("step over ends paused on the row after the call, in the caller",
          wait_until(lambda: w.mode == "paused" and not w.worker.busy, 30)
          and w.engine.frames[-1].step.name == "Target reached?" and w.cur == ("client", "Entry"),
          f"{w.engine.frames[-1].step.name} {w.cur}")
    it_call = w.item_by_id[s_call.id]
    check("Sub Sequence value: the returned out param, nothing else",
          is_number(it_call.text(ui.C_VAL)) and it_call.text(ui.C_STAT) == "Done",
          f"{it_call.text(ui.C_VAL)} / {it_call.text(ui.C_STAT)}")
    shot(w, "06_after_step_over")

    print("\n== overcurrent: TestCore switches the VSG off, the sequence reads TC.tripped")
    s_call.breakpoint = False
    w.refresh_steps()
    # The demo armed its guard in Setup (psu1 CURRENT, MAX 3 A). After the ramp the PA draws
    # about 0.95 A: a new IWATCH with MAX=0.5 replaces it and trips at its first reading.
    w.console.setText('IWATCH psu1 CURRENT 100 MAX=0.5 DO "ISAFE vsg"')
    w.on_console()
    settle(w)
    check("console: IWATCH accepted by TestCore", w.log_entries[-1][1] == "OK", w.log_entries[-1][1])
    check("paused: the trip arrives and TC.tripped becomes true",
          wait_until(lambda: w.engine.trip is not None, 5) and w.engine.console("? TC.tripped") == "True",
          str(w.engine.trip))
    check("the log says what TestCore did", any("GUARD_FAULT psu1 CURRENT" in e[1] and "ISAFE vsg" in e[1]
                                                for e in w.log_entries))
    set_speed(w, len(ui.SPEEDS) - 1)
    key(w, Qt.Key_F6)
    if w.mode == "paused":
        w.a_pause.trigger()
    check("the run goes on to the end (the sequence decides, not the engine)",
          run_and_wait(w, 40) and not w.engine.uut["term"], w.engine.outcome)
    rows = {r["ctx"]: r["status"] for r in w.engine.results
            if r["name"] == "overcurrent_ok" and r["run"] == w.engine.run_id}
    check("'No overcurrent' FAIL at 900 MHz, then the next frequencies are tested",
          rows.get("f=900e6") == "FAIL" and "f=925e6" in rows, str(rows))
    check("UUT Failed", w.engine.outcome == "Failed", w.engine.outcome)
    check("the sequence logged it and confirmed the trip (BCLEAR from a Command step)",
          any("Overcurrent at 900" in e[1] and "MHz: psu1 CURRENT" in e[1] for e in w.log_entries)
          and any(e["kind"] == "tx" and e["text"] == "BCLEAR" and e["depth"] >= 1 for e in w.engine.trace))
    check("the bench is free after the run", w.link.binfo()["owner"] is None and w.engine.trip is None)
    shot(w, "07_guard_fault")


def s_stepping(w):
    print("\n== stepping: F11 the next row that runs, F10 the next row of this sequence, Shift+F11 the rest of the sequence")
    S = ui.Step.make
    helper = ui.Sequence("StepHelper")
    helper.groups["Main"] = [S("Log", "H1", text="h1"), S("Log", "H2", text="h2"), S("Log", "H3", text="h3")]
    seq = ui.Sequence("Stepping")
    seq.locals = [ui.Variable("Locals", "i", "Number", 0.0), ui.Variable("Locals", "n", "Number", 0.0)]
    reset = S("Assign", "Reset", target="Locals.n", expr="0")
    looped = S("Assign", "Looped", target="Locals.n", expr="Locals.n + 10", loop="Fixed count", loop_count="3")
    seq.groups["Main"] = [
        reset,
        S("For", "Loop A", var="Locals.i", start="1", stop="3", step="1"),
        S("Assign", "Count", target="Locals.n", expr="Locals.n + 1"),
        S("Log", "Inside", text="i={Locals.i}"),
        S("End", "End"),
        S("For", "Loop B", var="Locals.i", start="1", stop="2", step="1"),
        S("Assign", "Count2", target="Locals.n", expr="Locals.n + 100"),
        S("End", "End"),
        looped,
        S("Sub Sequence", "Call helper", sequence="StepHelper"),
        S("Log", "Done", text="n={Locals.n}"),
    ]
    w.ws.client.sequences += [seq, helper]
    w.commit(refresh_steps=True)
    w.refresh_seq_tree()
    select_seq(w, "client", "Stepping")
    reset.breakpoint = True
    w.refresh_steps()

    def at():
        fr = w.engine.frames[-1]
        return f"{fr.seq.name}:{fr.step.name}"

    def n():
        return w.engine.frames[0].locals["n"]

    def step(fn):
        fn()
        wait()
        return wait_until(lambda: w.mode == "paused" and not w.worker.busy, 20)

    w.a_run_seq.trigger()
    check("paused at the breakpoint", wait_until(lambda: w.mode == "paused" and not w.worker.busy, 20)
          and at() == "Stepping:Reset", at() if w.engine.frames else "")
    reset.breakpoint = False
    step(w.step_over)
    check("F10 on a simple step = the next row", at() == "Stepping:Loop A", at())
    step(w.step_into)
    check("F11 on a For: its first row (banner: Loop A 1/3)", at() == "Stepping:Count"
          and "Loop A <b>1/3</b>" in w.run_banner.text(), at())
    step(w.step_over)
    check("F10 in a block: the next row", at() == "Stepping:Inside", at())
    step(w.step_over)
    check("no stop on End: back on the For, next iteration", at() == "Stepping:Loop A" and n() == 1,
          f"{at()} n={n()}")
    step(w.step_over)
    check("F10 on a For: its first row, not the whole loop", at() == "Stepping:Count"
          and "Loop A <b>2/3</b>" in w.run_banner.text() and n() == 1, f"{at()} n={n()}")
    looped.breakpoint = True
    w.steps.setFocus()
    key(w, Qt.Key_F6)
    check("resume: stops at the next breakpoint", wait_until(lambda: w.mode == "paused" and not w.worker.busy, 20)
          and at() == "Stepping:Looped" and n() == 203, f"{at()} n={n()}")
    looped.breakpoint = False
    step(w.step_into)
    check("F11 on a step with a loop: one iteration", at() == "Stepping:Looped" and n() == 213, f"{at()} n={n()}")
    step(w.step_over)
    check("F10 on a step with a loop: the remaining iterations", at() == "Stepping:Call helper" and n() == 233,
          f"{at()} n={n()}")
    step(w.step_into)
    check("F11 on a call: its first row, and the grid shows the called sequence",
          at() == "StepHelper:H1" and w.cur == ("client", "StepHelper"), f"{at()} {w.cur}")
    step(w.step_over)
    check("F10 in the called sequence: its next row", at() == "StepHelper:H2", at())
    w.steps.setFocus()
    key(w, Qt.Key_F11, Qt.ShiftModifier)
    check("Shift+F11: the rest of the sequence, then the row after the call, in the caller",
          wait_until(lambda: w.mode == "paused" and not w.worker.busy, 20)
          and at() == "Stepping:Done" and w.cur == ("client", "Stepping"), f"{at()} {w.cur}")
    reset.breakpoint = False
    w.toggle_pause()
    check("resume: the run ends", run_and_wait(w) and w.mode == "idle", w.engine.outcome)
    check("after the run the sequence header is back", w.seq_header.isVisible())
    check("at the end the banner shows the result", w.run_banner.isVisible() and "Click to close" in w.run_banner.toolTip())
    QTest.mouseClick(w.run_banner, Qt.LeftButton)
    wait()
    check("with the run ended a click closes the result banner", not w.run_banner.isVisible())
    select_seq(w, "client", "Entry")
    w.ws.client.sequences.remove(seq)
    w.ws.client.sequences.remove(helper)
    w.commit(refresh_steps=True)
    w.refresh_seq_tree()


def s_view_prefs(w):
    print("\n== view preferences: saved in a GUI file, applied at the next start")
    from tcseq import gui_prefs
    path = os.path.join(ARGS.out, "gui_prefs_test.json")
    check("the self-test uses its own file", gui_prefs.PATH == os.path.abspath(GUI_FILE), gui_prefs.PATH)
    w.set_speed(3)
    w.set_diagnostics(True)
    w.splitters["main"].setSizes([600, 360])
    w.side_tabs.setCurrentIndex(1)
    w.left_tabs.setCurrentIndex(1)
    w.steps.header().resizeSection(ui.C_NAME, 333)
    w._vars_collapsed = {"bench"}
    saved = w.view_prefs()
    check("saving writes the file", gui_prefs.save(saved, path) is None and os.path.exists(path))
    w.set_speed(len(ui.SPEEDS) - 1)
    w.set_diagnostics(False)
    w.splitters["main"].setSizes([800, 160])
    w.side_tabs.setCurrentIndex(0)
    w.left_tabs.setCurrentIndex(0)
    w.steps.header().resizeSection(ui.C_NAME, 270)
    w._vars_collapsed = set()
    w.apply_view_prefs(gui_prefs.load(path))
    wait()
    check("speed, Diagnostics, tabs, column, collapsed sections come back",
          w.speed_idx == 3 and w.diagnostics and w.a_diag.isChecked() and w.side_tabs.currentIndex() == 1
          and w.left_tabs.currentIndex() == 1 and w.steps.header().sectionSize(ui.C_NAME) == 333
          and w._vars_collapsed == {"bench"},
          f"{w.speed_idx} {w.diagnostics} {w.side_tabs.currentIndex()} {w.steps.header().sectionSize(ui.C_NAME)}")
    check("panel sizes come back", w.splitters["main"].sizes() == saved["splitters"]["main"],
          f"{w.splitters['main'].sizes()} vs {saved['splitters']['main']}")
    check("theme and window geometry are in the file (applied at start)",
          saved["theme"] == w.theme and len(saved["geometry"]) > 20)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("{not json")
    check("an unreadable file means the defaults", gui_prefs.load(path) == {})
    w.apply_view_prefs({"speed": 99, "diagnostics": "yes", "splitters": {"main": [1]}, "tabs": {"left": 9},
                        "step_columns": [1, 2], "vars_collapsed": ["nope"], "exec_open": 3})
    check("wrong values are ignored", w.speed_idx == 3 and w._vars_collapsed == set())
    w.set_speed(len(ui.SPEEDS) - 1)
    w.set_diagnostics(True)
    w.side_tabs.setCurrentIndex(0)
    w.left_tabs.setCurrentIndex(0)
    w.steps.header().resizeSection(ui.C_NAME, 270)
    w.splitters["main"].setSizes([690, 270])
    w.refresh_vars()
    os.remove(path)
    head = w.steps.topLevelItem(0)
    check("group row: the step count in Summary, Type empty",
          head.text(ui.C_SUM).endswith("steps") and head.text(ui.C_TYPE) == "", head.text(ui.C_SUM))


def s_trace(w):
    print("\n== full demo run: Recorded status + TC trace")
    w.clear_breakpoints()
    select_seq(w, "client", "Entry")
    set_speed(w, len(ui.SPEEDS) - 1)
    w.a_run_seq.trigger()
    check("full run completes", wait_until(lambda: w.mode == "idle", 30), w.engine.outcome)
    s_obw, it_obw = find_item(w, "OBW")
    check("Test without limits → status Recorded", it_obw.text(ui.C_STAT) == "Recorded",
          it_obw.text(ui.C_STAT))

    texts = [e["text"] for e in w.engine.trace]
    last = max(i for i, t in enumerate(texts) if t == "BTAKE")
    check("trace: without the UUT flow the engine takes the bench, no IINIT",
          "IINIT pm1" not in texts[last:] and "no UUT flow → the engine takes the bench" in texts)
    check("trace: IWRITE / IREAD / IRAW with replies",
          any(t.startswith("IWRITE vsg FREQ") for t in texts) and "IREAD pm1 POWER" in texts
          and any(t.startswith("IRAW sa :CALC:ACPR") for t in texts) and "+OK" in texts)
    check("trace: labels for loop, sub sequence, measure",
          any(t.startswith("↻ For each frequency 1/5") for t in texts)
          and any(t.startswith("→ Ramp to target: Ramp(") for t in texts)
          and any(t.startswith("↩ Ramp") for t in texts) and any(t.startswith("◉ ACPR") for t in texts))
    check("trace: GUARD_FAULT event and BRELEASE at the end",
          "event instrument GUARD_FAULT psu1" in texts and "BRELEASE" in texts[last:]
          and any(t.startswith("session closed") for t in texts[last:]))
    w.side_tabs.setCurrentWidget(w.trace_tab)
    wait()
    check("trace tab shows the session", "IREAD pm1 POWER" in w.trace_view.toPlainText())
    shot(w, "07b_tc_trace")
    w.tr_resp.setChecked(True)
    wait()
    check("RESP wire format toggle", "*3\\r\\n$5\\r\\nIREAD" in w.trace_view.toPlainText())
    w.tr_resp.setChecked(False)
    w.tr_filter.setText("Ramp")
    wait()
    plain = w.trace_view.toPlainText()
    check("trace filter", "Ramp" in plain and "IINIT" not in plain)
    w.tr_filter.setText("")
    w.side_tabs.setCurrentIndex(0)


def s_stop(w):
    print("\n== Stop (Shift+F5) runs Cleanup")
    select_seq(w, "client", "Entry")
    set_speed(w, 6)
    start_with_key(w, Qt.Key_F5, Qt.ControlModifier, w.a_run_seq, "Ctrl+F5 (stop test)")
    wait_until(lambda: len(w.engine.frames) >= 2, 10)
    key(w, Qt.Key_F5, Qt.ShiftModifier)
    if w.mode == "running" and not w.engine.terminating:
        w.a_stop.trigger()
    check("run ends after stop", run_and_wait(w))
    check("outcome is user stop", "user stop" in w.engine.outcome, w.engine.outcome)
    s_off, _ = find_item(w, "PSU OFF", "Cleanup")
    check("Cleanup executed after stop", w.engine.step_result.get(s_off.id, ("", ""))[1] == "Done")
    s_call, it_call = find_item(w, "Ramp to target")
    check("interrupted Sub Sequence marked Stopped (not Error)",
          it_call.text(ui.C_STAT) == "Stopped", it_call.text(ui.C_STAT))


def s_validation(w):
    print("\n== undeclared variable blocks the run, undo restores")
    select_seq(w, "client", "Sequence1")
    s_log, it_log = find_item(w, "Log")
    w.steps.clearSelection()
    w.steps.setCurrentItem(it_log)
    it_log.setSelected(True)
    wait()
    type_into(w, "Text", "x={Locals.missing}")
    check("validation reports errors", w.st_issues.text().startswith("⚠"), w.st_issues.text())
    check("step number flagged ⚠", w.item_by_id[s_log.id].text(ui.C_NUM).startswith("⚠"))
    w.a_run_seq.trigger()
    wait()
    check("run blocked", w.mode == "idle" and any("Run blocked" in e[1] for e in w.log_entries[-12:]))
    shot(w, "08_validation_error")
    for _ in range(3):
        if w.st_issues.text().startswith("✓"):
            break
        key(w, Qt.Key_Z, Qt.ControlModifier)
        if not w.st_issues.text().startswith("✓"):
            w.undo()
    check("undo restores a valid workspace", w.st_issues.text().startswith("✓"), w.st_issues.text())


def s_collapsed_and_light(w):
    print("\n== collapsed view + light theme")
    select_seq(w, "client", "Entry")
    w.collapse_blocks()
    for g in GROUPS:
        gi = group_item(w, g)
        gi.setExpanded(False)
    wait()
    hdr = w.steps.header().grab().toImage().pixelColor(col_x(w, ui.C_TYPE, 30), 4)
    grp = tree_pixel(w, group_item(w, "Main"), col_x(w, ui.C_SUM, 30))
    check("collapsed: header distinct from groups", col_dist(hdr, grp) > 40, f"{hdr.name()} {grp.name()}")
    shot(w, "09_collapsed_dark")
    w.expand_all()
    w.set_theme("light")
    wait()
    hdr = w.steps.header().grab().toImage().pixelColor(col_x(w, ui.C_TYPE, 30), 4)
    grp = tree_pixel(w, group_item(w, "Main"), col_x(w, ui.C_SUM, 30))
    check("light: header distinct from groups", col_dist(hdr, grp) > 40, f"{hdr.name()} {grp.name()}")
    shot(w, "10_light")
    w.set_theme("dark")


def s_live_highlight(w):
    """Check what is really on screen (backing store), not a fresh grab(): catches
    rows that Qt did not repaint, e.g. stale highlight in the indentation area."""
    print("\n== live highlight while running (screen contents, not grab)")
    select_seq(w, "client", "Entry")
    set_speed(w, 3)
    w.a_run_seq.trigger()
    wait_until(lambda: w.mode == "running", 10)     # the start goes through the worker
    wait(60)
    s_off, it_off = find_item(w, "PSU OFF", "Cleanup")
    check("previous run results cleared at start", it_off.text(ui.C_STAT) == "", it_off.text(ui.C_STAT))
    cur = QColor(T["current"])
    hdr = w.steps.header()
    stale, partial, frames = [], [], 0
    for _ in range(40):
        wait(170)
        if w.mode == "idle":
            break
        frames += 1
        w.timer.stop()                 # freeze the run: compare screen and state of the same step
        for _ in range(3):
            app.processEvents()
        img = w.screen().grabWindow(w.winId()).toImage()
        if w.mode == "running":
            w.timer.start()
        vp = w.steps.viewport()
        off = vp.mapTo(w, vp.rect().topLeft())
        hl = {id(i) for i in w._hl}
        xs = {"gutter": 2, "num": hdr.sectionViewportPosition(ui.C_NUM) + 3,
              "indent": hdr.sectionViewportPosition(ui.C_NAME) + 8,
              "name": hdr.sectionViewportPosition(ui.C_NAME) + 150,
              "summary": hdr.sectionViewportPosition(ui.C_SUM) + 250}
        it = w.steps.topLevelItem(0)
        while it is not None:
            r = w.steps.visualItemRect(it)
            y = off.y() + r.top() + 1
            yellow = {c: col_dist(img.pixelColor(off.x() + x, y), cur) < 15 for c, x in xs.items()}
            if id(it) in hl and not all(yellow.values()):
                partial.append((it.text(ui.C_NAME), [c for c, v in yellow.items() if not v]))
            elif id(it) not in hl and any(yellow.values()):
                stale.append((it.text(ui.C_NAME), [c for c, v in yellow.items() if v]))
            it = w.steps.itemBelow(it)
        if frames == 6:
            os.makedirs(ARGS.out, exist_ok=True)
            img.save(os.path.join(ARGS.out, "11_live_running_screen.png"))
    w.stop_run()
    w.stop_run()
    run_and_wait(w)
    check(f"no stale highlight on other rows ({frames} frames)", not stale, str(stale[:3]))
    check("current row fully highlighted on screen", not partial, str(partial[:3]))


def props_button(w, text):
    for b in w.props_scroll.widget().findChildren(QPushButton):
        if b.text() == text:
            return b
    return None


def edit_line(le, text):
    le.setFocus()
    le.selectAll()
    QTest.keyClicks(le, text)
    if hasattr(le, "comp"):
        le.comp.popup().hide()
    le.editingFinished.emit()
    wait()


def s_interface(w):
    print("\n== sub sequence interface: declared in the callee, found by the caller")
    w.clear_breakpoints()       # undo snapshots of earlier scenarios may contain breakpoints
    select_seq(w, "client", "Ramp")
    w.steps.clearSelection()
    w.refresh_props()
    wait()
    labs = [x.text() for x in w.props_scroll.widget().findChildren(QLabel)]
    check("callee: Parameters section, signature not repeated (it is in the header)",
          "Parameters" in labs and not any("Ramp(target" in t for t in labs))
    check("signature in the sequence header", "Ramp(target" in w.seq_header.text())
    QTest.mouseClick(props_button(w, "+ input"), Qt.LeftButton)
    wait()
    ed = w.props_scroll.widget().findChild(QLineEdit, "pname_in1")
    check("'+ input' adds a parameter with focus on its name", ed is not None)
    edit_line(ed, "max_dbm")
    ramp = w.ws.client.seq("Ramp")
    check("parameter renamed", any(p.name == "max_dbm" for p in ramp.params))
    ed = w.props_scroll.widget().findChild(QLineEdit, "pname_max_dbm")
    req = ed.parent().findChild(QCheckBox)
    req.setChecked(True)
    wait()
    check("required flag set", next(p for p in ramp.params if p.name == "max_dbm").required)
    shot(w, "12_interface_callee")

    select_seq(w, "client", "Entry")
    s_call, it_call = find_item(w, "Ramp to target")
    w.steps.clearSelection()
    w.steps.setCurrentItem(it_call)
    it_call.setSelected(True)
    wait()
    combo = w.props_scroll.widget().findChild(QComboBox, "bind_max_dbm")
    check("caller finds the new input automatically", combo is not None)
    items = [combo.itemText(i) for i in range(combo.count())]
    check("input binding is a dropdown of caller variables (same type first)",
          "FileVars.target_power" in items and "Locals.p_out" in items
          and items.index("Locals.p_out") < items.index("Params.serial"), str(items[:6]))
    bind = combo.lineEdit()
    check("unbound required input is a validation error",
          any("required input 'max_dbm'" in i.message for i in w.issues), w.st_issues.text())
    edit_line(bind, "33")
    check("binding it makes the workspace valid", w.st_issues.text().startswith("✓"), w.st_issues.text())
    check("summary shows inputs and outputs",
          "max_dbm = 33" in it_call.text(ui.C_SUM) and "Locals.p_out ← p_reached" in w.item_by_id[s_call.id].text(ui.C_SUM),
          w.item_by_id[s_call.id].text(ui.C_SUM))
    shot(w, "13_caller_params")

    set_speed(w, len(ui.SPEEDS) - 1)
    w.a_run_seq.trigger()
    check("run completes", wait_until(lambda: w.mode == "idle", 30), w.mode)
    check("view returns to the started sequence", w.cur == ("client", "Entry"), str(w.cur))
    select_seq(w, "client", "Entry")
    s_call, it_call = find_item(w, "Ramp to target")
    check("return shows the returned value", is_number(it_call.text(ui.C_VAL)), it_call.text(ui.C_VAL))

    # rename an output in the callee → caller binding follows
    select_seq(w, "client", "Ramp")
    w.steps.clearSelection()
    w.refresh_props()
    edit_line(w.props_scroll.widget().findChild(QLineEdit, "pname_p_reached"), "p_final")
    check("renaming a parameter updates the caller binding",
          s_call.props["params"].get("p_final") == "Locals.p_out" and "p_reached" not in s_call.props["params"],
          str(s_call.props["params"]))
    # type mismatch on an output
    ed = w.props_scroll.widget().findChild(QLineEdit, "pname_p_final")
    typ = ed.parent().findChild(QComboBox)
    typ.setCurrentText("String")
    wait()
    check("output type ≠ caller variable type is an error",
          any("output is String but Locals.p_out is Number" in i.message for i in w.issues), w.st_issues.text())
    key(w, Qt.Key_Z, Qt.ControlModifier)
    if not w.st_issues.text().startswith("✓"):
        w.undo()
    check("undo restores the type", w.st_issues.text().startswith("✓"), w.st_issues.text())
    # delete an input in the callee → stale binding in the caller
    w.steps.clearSelection()
    w.refresh_props()
    ed = w.props_scroll.widget().findChild(QLineEdit, "pname_max_dbm")
    x = [b for b in ed.parent().findChildren(QToolButton) if b.text() == "✕"][0]
    QTest.mouseClick(x, Qt.LeftButton)
    wait()
    check("deleted parameter flags the caller", any("no longer a parameter" in i.message for i in w.issues))
    select_seq(w, "client", "Entry")
    s_call, it_call = find_item(w, "Ramp to target")
    w.steps.clearSelection()
    w.steps.setCurrentItem(it_call)
    it_call.setSelected(True)
    wait()
    shot(w, "14_stale_binding")
    QTest.mouseClick(props_button(w, "Remove"), Qt.LeftButton)
    wait(60)
    check("'Remove' clears the stale binding", w.st_issues.text().startswith("✓"), w.st_issues.text())
    # bind by name
    s_call.props["params"].pop("target", None)
    w.ws.client.seq("Entry").locals.append(ui.Variable("Locals", "target", "Number", 31.0))
    w.commit(refresh_steps=True)
    w.refresh_vars()
    s_call, it_call = find_item(w, "Ramp to target")
    w.steps.setCurrentItem(it_call)
    it_call.setSelected(True)
    wait()
    QTest.mouseClick(props_button(w, "Bind by name"), Qt.LeftButton)
    wait(60)
    check("'Bind by name' binds target ↔ Locals.target",
          s_call.props["params"].get("target") == "Locals.target", str(s_call.props["params"]))
    QTest.mouseClick(w.props_scroll.widget().findChild(QToolButton, "open_sequence"), Qt.LeftButton)
    wait()
    check("'Open Ramp ›' goes to the callee", w.cur == ("client", "Ramp"), str(w.cur))


def select_step(w, name, group=None):
    st, it = find_item(w, name, group)
    w.steps.clearSelection()
    w.steps.setCurrentItem(it)
    it.setSelected(True)
    wait()
    return st, it


def s_pm_features(w):
    print("\n== UUT flow: station hooks, UUT result, step time, title bar")
    w.clear_breakpoints()
    check("frameless window with integrated title bar",
          bool(w.windowFlags() & Qt.FramelessWindowHint) and w.titlebar.isVisible())
    left = [g for g in w.grips if g.edges == Qt.LeftEdge][0]
    corner = [g for g in w.grips if g.edges == (Qt.RightEdge | Qt.BottomEdge)][0]
    check("resize grips own their cursor, window has none",
          len(w.grips) == 8 and all(g.isVisible() for g in w.grips)
          and left.cursor().shape() == Qt.SizeHorCursor and corner.cursor().shape() == Qt.SizeFDiagCursor
          and not w.testAttribute(Qt.WA_SetCursor)
          and left.geometry().width() == w.BORDER and left.geometry().x() == 0
          and corner.geometry().bottomRight() == w.rect().bottomRight(),
          f"{left.geometry()} {corner.geometry()} {w.rect()}")
    inner = w.childAt(w.width() // 2, w.height() // 2)
    check("content does not inherit a resize cursor", inner is not None
          and inner.cursor().shape() not in (Qt.SizeHorCursor, Qt.SizeVerCursor), type(inner).__name__)
    w.showMaximized()
    wait()
    check("grips hidden when maximized", not any(g.isVisible() for g in w.grips))
    w.showNormal()
    wait()
    select_seq(w, "client", "Entry")
    check("title bar shows file › sequence", w.titlebar.title.text() == "rf_char.tcseq › Entry",
          w.titlebar.title.text())
    check("bench free before the run", w.link.binfo()["owner"] is None and not w.engine.holding)
    set_speed(w, len(ui.SPEEDS) - 1)
    last = [v for v in w.ws.flow.globals if v.name == "last_serial"][0]
    next_serial = pymod.get_function("station_utils", "next_serial")
    check("next_serial() comes from the user module modules/station_utils.py",
          "next_serial" not in ui.FUNCS if hasattr(ui, "FUNCS") else True)
    check("next_serial()",[next_serial(x) for x in ("", "SN-0041", "A7-B", "X")]
          == ["SN-0001", "SN-0042", "A8-B", "X1"])
    before = ui.start_value(last)
    declared = last.value
    start_with_key(w, Qt.Key_F5, Qt.NoModifier, w.a_run_flow, "F5 (UUT flow)")
    check("UUT flow run completes", wait_until(lambda: w.mode == "idle", 40), w.engine.outcome)
    check("UUT result Passed, written by DB Close", w.engine.uut_status() == "Passed"
          and w.engine.outcome == "Passed", f"{w.engine.uut_status()} / {w.engine.outcome}")
    check("result banner", w.run_banner.isVisible() and "PASSED" in w.run_banner.text(), w.run_banner.text()[:80])
    expect = next_serial(before)
    check("BeforeUUT proposes last serial + 1, kept in persistent FileVars.last_serial",
          w.engine.serial == expect and last.kept == expect and last.persistent,
          f"before={before!r} serial={w.engine.serial!r} kept={last.kept!r}")
    check("kept value saved in the station state file, declared value unchanged",
          json.load(open(STATE_FILE, encoding="utf-8"))["files"]["default.tcflow"]["last_serial"] == expect
          and last.value == declared, str(open(STATE_FILE, encoding="utf-8").read())[:200])
    select_seq(w, "flow", "BeforeUUT")
    r = [i for i, (sc, v) in enumerate(w.var_rows) if v is last][0]
    check("Variables: Keep checked, value updated after the run",
          w.vars.item(r, 6).checkState() == Qt.Checked and w.vars.item(r, 4).text() == expect)
    shot(w, "18_persistent_serial")
    select_seq(w, "client", "Entry")
    texts = [(e["kind"], e["depth"], e["text"]) for e in w.engine.trace]
    check("StationSetup takes the bench and inits from the UUT flow (not the engine)",
          any(k == "tx" and d >= 1 and t == "BTAKE" for k, d, t in texts)
          and any(k == "tx" and d >= 1 and t == "IINIT pm1" for k, d, t in texts)
          and any(k == "call" and "StationSetup" in t for k, d, t in texts))
    check("StationCleanup releases the bench", w.link.binfo()["owner"] is None
          and any(k == "tx" and t == "BRELEASE" and d >= 1 for k, d, t in texts))
    s_call, it_call = find_item(w, "Ramp to target")
    s_fe, it_fe = find_item(w, "For each frequency")
    s_acpr, it_acpr = find_item(w, "ACPR")
    check("Time column: measure in ms (real time)", it_acpr.text(ui.C_TIME).endswith("ms"), it_acpr.text(ui.C_TIME))
    check("Time column: sub sequence and loop totals", it_call.text(ui.C_TIME).endswith("ms")
          and it_fe.text(ui.C_TIME).endswith((" s", "ms")), f"{it_call.text(ui.C_TIME)} / {it_fe.text(ui.C_TIME)}")
    shot(w, "15_pm_passed_banner")

    print("\n== step errors: Stop by default (no dialog), Continue when chosen")
    check("On error: Stop and Continue only, Stop by default",
          ui.ON_ERROR == ("Stop", "Continue") and ui.Step.make("Log", "x").props["on_error"] == "Stop")
    s_bad = ui.Step.make("Python", "Broken module", module="rf_utils", function="dbm_to_w",
                         inputs={"p": "[900e6, 925e6]"})          # a list where a number is expected
    w.ws.client.seq("Entry").groups["Setup"].insert(0, s_bad)
    w.commit(refresh_steps=True)
    w.a_run_flow.trigger()
    check("error with Stop: the run ends, Cleanup runs, bench released, UUT Error",
          wait_until(lambda: w.mode == "idle", 40) and w.engine.uut_status() == "Error"
          and w.link.binfo()["owner"] is None
          and any("closed · Error" in e["text"] for e in w.engine.trace), w.engine.outcome)
    check("…and the measurements after it were not run", not any(
        r["name"] == "acpr" and r["run"] == w.engine.run_id for r in w.engine.results))
    check("next run proposes the following serial", w.engine.serial == next_serial(expect),
          w.engine.serial)
    s_bad.props["on_error"] = "Continue"
    w.commit(refresh_steps=True)
    w.a_run_flow.trigger()
    check("error with Continue: step Error, the run goes on, UUT Error",
          wait_until(lambda: w.mode == "idle", 40)
          and w.engine.step_result[s_bad.id][1] == "Error" and w.engine.uut_status() == "Error"
          and any(r["name"] == "acpr" and r["run"] == w.engine.run_id for r in w.engine.results)
          and "ERROR" in w.run_banner.text(), w.engine.uut_status())
    shot(w, "16_error_continue")
    w.ws.client.seq("Entry").groups["Setup"].remove(s_bad)
    w.commit(refresh_steps=True)

    print("\n== step looping (properties panel)")
    select_seq(w, "client", "Entry")
    s_acpr, it_acpr = select_step(w, "ACPR")
    lp = [c for c in w.props_scroll.widget().findChildren(QComboBox) if c.findText("Fixed count") >= 0][0]
    lp.setCurrentText("Fixed count")
    wait()
    lc = [e for e in w.props_scroll.widget().findChildren(QLineEdit) if e.text() == "10"]
    edit_line(lc[0], "5")
    check("loop props stored", s_acpr.props["loop"] == "Fixed count" and s_acpr.props["loop_count"] == "5",
          str((s_acpr.props.get("loop"), s_acpr.props.get("loop_count"))))
    check("summary shows the loop", "⟲ 5×" in w.item_by_id[s_acpr.id].text(ui.C_SUM))
    n0 = len(w.engine.results)
    w.a_run_seq.trigger()
    wait_until(lambda: w.mode == "idle", 40)
    s_acpr, it_acpr = find_item(w, "ACPR")
    vals = it_acpr.text(ui.C_VAL).split(", ")
    check("looped test: the 5 values, nothing else", len(vals) == 5 and all(is_number(v) for v in vals)
          and it_acpr.text(ui.C_STAT) in ("PASS", "FAIL"), it_acpr.text(ui.C_VAL))
    rows = [r for r in w.engine.results[n0:] if r["name"] == "acpr"]
    check("one DB row per iteration with iter context (5 per executed ACPR)",
          len(rows) > 0 and len(rows) % 5 == 0 and rows[4]["ctx"].endswith("iter=5/5"),
          f"{len(rows)} {rows[4]['ctx'] if len(rows) > 4 else ''}")
    check("looped measure time (real time)", it_acpr.text(ui.C_TIME).endswith("ms"), it_acpr.text(ui.C_TIME))
    shot(w, "17_step_loop")


def s_python_modules(w):
    print("\n== Python step: user modules loaded from files")
    check("modules folder from TCSEQ_MODULES", os.path.samefile(pymod.MODULES_DIR, MOD_DIR), pymod.MODULES_DIR)
    select_seq(w, "flow", "BeforeUUT")
    st, it = select_step(w, "Propose serial")
    body = w.props_scroll.widget()
    mc = [c for c in body.findChildren(QComboBox) if c.currentText() == "station_utils"]
    check("module combo lists the files in modules/", bool(mc) and
          {mc[0].itemText(i) for i in range(mc[0].count())} >= {"rf_utils", "station_utils"})
    card = body.findChild(QLabel, "FuncCard")
    check("function: one-line description, details and source in the tooltip", card is not None
          and card.isVisible() and card.text() == "Propose the next UUT serial number."
          and "station_utils.py, line" in card.toolTip() and "zero padding" in card.toolTip(),
          card.text()[:120] if card else "none")
    rows = {c.objectName(): c for c in body.findChildren(QComboBox)
            if c.objectName().startswith(("py_inputs_", "py_outputs_"))}
    check("inputs and outputs read from the .py file",
          set(rows) == {"py_inputs_last", "py_inputs_first", "py_outputs_return"}, str(sorted(rows)))
    check("bindings shown, default as placeholder", rows["py_inputs_last"].currentText() == "FileVars.last_serial"
          and rows["py_outputs_return"].currentText() == "Locals.proposed"
          and "SN-0001" in rows["py_inputs_first"].lineEdit().placeholderText())
    check("parameter descriptions from the docstring, as tooltips",
          "serial of the previous UUT" in rows["py_inputs_last"].toolTip()
          and "the serial to propose to the operator" in rows["py_outputs_return"].toolTip())
    shot(w, "19_python_module")

    # user report: with the focus in Module, clicking the Function combo opened and closed it
    mcb = mc[0]
    fc = [c for c in body.findChildren(QComboBox) if c.currentText() == "next_serial"][0]
    mcb.lineEdit().setFocus()
    wait()
    QTest.mouseClick(fc, Qt.LeftButton, Qt.NoModifier, QPoint(fc.width() - 8, fc.height() // 2))
    wait(400)
    try:
        still = fc.view().isVisible()
    except RuntimeError:
        still = False
    check("Function popup stays open after leaving the Module field", still)
    if still:
        fc.hidePopup()
    QTest.mouseClick(mcb, Qt.LeftButton, Qt.NoModifier, QPoint(mcb.width() - 8, mcb.height() // 2))
    wait(400)
    try:
        still = mcb.view().isVisible()
    except RuntimeError:
        still = False
    check("Module popup stays open", still)
    if still:
        mcb.hidePopup()
    mcb.setCurrentText("rf_utils")
    wait()
    items = {fc.itemText(i) for i in range(fc.count())}
    check("Function list follows the module, panel not rebuilt", items >= {"ramp_step", "dbm_to_w"}, str(items))
    fc.setCurrentText("dbm_to_w")
    wait()
    check("card and outputs follow the function", "Convert dBm to watts." in body.findChild(QLabel, "FuncCard").text()
          and body.findChild(QComboBox, "py_outputs_w") is not None and body.findChild(QComboBox, "py_inputs_p"))
    mcb.setCurrentText("station_utils")
    fc.setCurrentText("next_serial")
    w.commit()
    check("restored", st.props["module"] == "station_utils" and st.props["function"] == "next_serial")
    check("switching back restores the bindings", st.props.get("inputs") == {"last": "FileVars.last_serial"}
          and st.props.get("outputs") == {"return": "Locals.proposed"}, str((st.props.get("inputs"),
                                                                              st.props.get("outputs"))))

    # a module that does not exist → validation error on the step
    st.props["module"] = "nope"
    w.commit(refresh_steps=True)
    check("missing module flagged by validation",
          any("module 'nope' not found" in i.message for i in w.issues), str([i.message for i in w.issues][:3]))
    st.props["module"] = "station_utils"
    w.commit(refresh_steps=True)
    check("valid again", not w.issues, str([i.message for i in w.issues][:3]))

    # the user edits the module: the next run uses the new code, no restart
    path = os.path.join(MOD_DIR, "station_utils.py")
    src = open(path, encoding="utf-8").read()
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(src + "\n\ndef lot_serial(last):\n    return 'LOT-' + str(last)\n")
    wait_until(lambda: "lot_serial" in pymod.functions("station_utils"), 3)
    check("edited module reloaded (new function listed)", "lot_serial" in pymod.functions("station_utils"))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(src.replace("return first", "return 'B-001'"))
    lsv = w.ws.flow.globals[[v.name for v in w.ws.flow.globals].index("last_serial")]
    lsv.value, lsv.kept = "", None
    w.a_run_flow.trigger()
    wait_until(lambda: w.mode == "idle", 40)
    check("run uses the edited code", w.engine.serial == "B-001", w.engine.serial)

    # syntax error in the module → readable validation message, run blocked
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(src + "\ndef broken(:\n")
    wait(400)
    w.revalidate()
    msg = [i.message for i in w.issues]
    check("syntax error reported with file and line", any("station_utils.py line" in m for m in msg), str(msg[:2]))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(src)
    wait(400)
    w.revalidate()
    check("fixed module: valid again", not w.issues, str([i.message for i in w.issues][:3]))

    # Create ↗ on a new module name: file with a template, then listed
    w.open_module("mes_link")
    check("Create makes a module from a template", os.path.exists(os.path.join(MOD_DIR, "mes_link.py"))
          and "example" in pymod.functions("mes_link") and w.opened_files[-1].endswith("mes_link.py"))


def s_python_interface(w):
    print("\n== Python step: interface read from the file, pre-filled bindings")
    select_seq(w, "client", "Ramp")
    s_new = ui.Step.make("Python", "Convert", module="rf_utils", function="")
    w.ws.client.seq("Ramp").groups["Main"].append(s_new)
    w.commit(refresh_steps=True)
    select_step(w, "Convert")
    body = w.props_scroll.widget()
    fcb = body.findChild(QComboBox, "py_function")
    fcb.setCurrentText("ramp_step")
    wait()
    check("choosing a function pre-fills inputs by name", s_new.props.get("inputs") == {"target": "Params.target"},
          str(s_new.props.get("inputs")))
    w.commit(refresh_steps=True)
    msg = [i.message for i in w.issues if i.step_id == s_new.id]
    check("unbound required inputs flagged", any("required input 'measured' not bound" in m for m in msg), str(msg))
    body = w.props_scroll.widget()
    labels = " ".join(lab.text() for lab in body.findChildren(QLabel))
    nx, dl = body.findChild(QComboBox, "py_outputs_next"), body.findChild(QComboBox, "py_outputs_delta")
    check("output descriptions (tooltips) and types from the docstring / hints",
          "VSG power to set for the next step" in nx.toolTip() and "step applied [dB]" in dl.toolTip()
          and "Number" in labels, labels[:200])
    shot(w, "20_python_prefill")
    w.ws.client.seq("Ramp").groups["Main"].remove(s_new)
    w.commit(refresh_steps=True)

    # undocumented function: interface from the signature and the returned dict literals
    with open(os.path.join(MOD_DIR, "nodoc.py"), "w", encoding="utf-8") as fh:
        fh.write("def f(a, b=2.5, c='x'):\n    if a:\n        return {'x': a, 'y': b}\n"
                 "    return {'x': 0, 'z': 1}\n")
    info = pymod.describe("nodoc", "f")
    check("no docstring: inputs from the signature, outputs from the return dicts",
          [(p.name, p.type, p.required) for p in info.inputs] == [("a", "", True), ("b", "Number", False),
                                                                    ("c", "String", False)]
          and [o.name for o in info.outputs] == ["x", "y", "z"], str(info))


def s_code_fields(w):
    print("\n== code fields: multi-line Condition with Check")
    select_seq(w, "client", "Ramp")
    st, it = select_step(w, "While below target")
    body = w.props_scroll.widget()
    ce = body.findChildren(ui.CodeEdit)
    check("Condition is a multi-line code editor", len(ce) == 1
          and ce[0].height() >= 3 * ce[0].fontMetrics().lineSpacing() and ce[0].objectName() == "code")
    b = body.findChild(QToolButton, "check_cond")
    res = body.findChild(QLabel, "CheckResult")
    b.click()
    wait()
    check("Check: valid, evaluated with the initial values", res.isVisible() and "✓ valid" in res.text()
          and "Locals.p = 0" in res.text() and "True" in res.text(), res.text()[:160])
    orig = st.props["cond"]
    ce[0].setPlainText("Locals.p < Params.target\n    and Locals.n < FileVars.max_steps")
    b.click()
    wait()
    check("multi-line expression is valid", "✓ valid" in res.text(), res.text()[:120])
    shot(w, "21_code_condition")
    ce[0].setPlainText("Locals.p < ")
    b.click()
    wait()
    check("Check reports a syntax error", "✗" in res.text() and "syntax" in res.text(), res.text()[:120])
    ce[0].setPlainText("Locals.q < 3")
    b.click()
    wait()
    check("Check reports an undeclared name", "Locals.q not declared" in res.text(), res.text()[:120])
    ce[0].setPlainText("Locals.p < Params.target\n    and Locals.n < FileVars.max_steps")
    w.commit(refresh_steps=True)
    check("multi-line condition: no validation issue", not w.issues, str([i.message for i in w.issues][:2]))
    select_seq(w, "client", "Entry")
    w.a_run_seq.trigger()
    wait_until(lambda: w.mode == "idle", 40)
    check("multi-line condition runs", w.engine.outcome.startswith(("Completed", "Passed")), w.engine.outcome)
    st.props["cond"] = orig
    w.commit(refresh_steps=True)


def is_number(t):
    try:
        float(t)
        return True
    except ValueError:
        return False


def comp_combo(w):
    return w.props_scroll.widget().findChild(QComboBox, "comparison")


def set_comp(w, code):
    c = comp_combo(w)
    c.setCurrentIndex(c.findData(code))
    wait()


def row_shown(w, label):
    form = w.props_scroll.widget().layout()
    for r in range(form.rowCount()):
        li = form.itemAt(r, QFormLayout.LabelRole)
        if li and li.widget() and li.widget().text() == label:
            return li.widget().isVisible()
    return None


def s_test_steps(w):
    print("\n== Test step: numeric / text / boolean checks, lists, summary")
    select_seq(w, "client", "Entry")
    st, it = select_step(w, "ACPR")
    c = comp_combo(w)
    codes = [c.itemData(i) for i in range(c.count()) if c.itemData(i)]
    heads = [c.itemText(i) for i in range(c.count()) if not c.itemData(i)]
    check("Check combo: none, then Numeric / Text / Boolean groups", c is not None and c.currentData() == "LE"
          and codes == list(ui.COMPARISONS) and heads == ["Numeric", "Text", "Boolean"], str(heads))
    lo, hi = field(w, "Low limit"), field(w, "High limit")
    check("LE: only the high limit is shown, no Nominal / Expected rows", hi.isVisible() and not lo.isVisible()
          and row_shown(w, "Limits") and not row_shown(w, "Nominal") and not row_shown(w, "Expected"))
    check("summary: the applied limit, no '→ DB'", it.text(ui.C_SUM).startswith("acpr ≤ -40 dBc  ⇐")
          and "DB" not in it.text(ui.C_SUM), it.text(ui.C_SUM))
    texts = {s_.name: w.item_by_id[s_.id].text(ui.C_SUM) for _, s_ in w.cur_seq.all_steps() if s_.type == "Test"}
    check("summaries: EQ, text, recorded", texts["Supply voltage"].startswith("vdd = 28 ± 0.5 V")
          and texts["SA identity"].startswith('sa_idn starts with "FAKE"')
          and texts["OBW"].startswith("obw [Hz]  ⇐"), str(texts))
    st, it = select_step(w, "Supply voltage")
    check("EQ: Nominal ± tolerance row, no Limits row", row_shown(w, "Nominal") and not row_shown(w, "Limits")
          and field(w, "Nominal").text() == "28" and field(w, "Tolerance").text() == "0.5")
    shot(w, "22_test_eq")
    st, it = select_step(w, "SA identity")
    check("Text check: Expected row, no limits, unit hidden", row_shown(w, "Expected")
          and not row_shown(w, "Limits") and not row_shown(w, "Nominal") and not field(w, "Unit").isVisible())

    # a new sequence with Test steps on expressions (no instruments) + one raw text check
    new_sequence(w)
    seq = w.cur_seq
    w.steps.setCurrentItem(group_item(w, "Main"))
    wait()

    def new_test(name, value, comp):
        st_ = insert_via_catalog(w, "Test")
        type_into(w, "Name", name)
        if value is not None:
            type_into(w, "Source", "Expression")
            type_into(w, "Value", value)
        set_comp(w, comp)
        return st_
    st = new_test("Expr GE", "2 + 1", "GE")
    check("Test inserted from the catalog", st is not None and st.type == "Test", st and st.type)
    check("Source Expression: Value shown, Instrument / Resource rows hidden",
          row_shown(w, "Value") and not row_shown(w, "Instrument") and not row_shown(w, "Resource"))
    lo, hi = field(w, "Low limit"), field(w, "High limit")
    check("GE: only the low limit, marked required", lo.isVisible() and not hi.isVisible()
          and "required" in lo.placeholderText(), lo.placeholderText())
    w.commit(refresh_steps=True)
    check("GE without low limit: validation issue", any("required by the comparison" in i.message
                                                        for i in w.issues), str([i.message for i in w.issues][:3]))
    type_into(w, "Low limit", "3")
    new_test("Expr EQ", "28.3", "EQ")
    type_into(w, "Nominal", "28")
    type_into(w, "Tolerance", "0.2")
    new_test("Expr GTLT", "2", "GTLT")
    type_into(w, "Low limit", "0")
    type_into(w, "High limit", "2")
    new_test("List LE", "[1, 5, 2]", "LE")
    type_into(w, "High limit", "4")
    new_test("SCPI list", '"-41.2,-40.8,-39.5"', "LT")
    type_into(w, "High limit", "-40")
    st = new_test("IDN contains", None, "CONTAINS")
    type_into(w, "Source", "Raw")
    type_into(w, "Instrument", "sa")
    type_into(w, "Raw command", "*IDN?")
    type_into(w, "Expected", '"fake"')
    field(w, "Ignore case").setChecked(True)
    wait()
    check("Text check on Raw: Raw command and Expected shown, Value hidden",
          row_shown(w, "Raw command") and row_shown(w, "Expected") and not row_shown(w, "Value")
          and st.props["ignore_case"] is True)
    new_test("Serial regex", '"SN-0042"', "REGEX")
    type_into(w, "Expected", '"^SN-\\d{4}$"')
    new_test("Impossible", "1 > 2", "TRUE")
    check("Boolean check: no limits, no Expected", not row_shown(w, "Limits") and not row_shown(w, "Nominal")
          and not row_shown(w, "Expected"))
    new_test("Recorded list", "[1, 2]", "LOG")
    w.commit(refresh_steps=True)
    check("test sequence validates", not w.issues, str([i.message for i in w.issues][:3]))
    shot(w, "23_test_steps")

    n0 = len(w.engine.results)
    w.a_run_seq.trigger()
    wait_until(lambda: w.mode == "idle", 40)
    want = {"Expr GE": "PASS", "Expr EQ": "FAIL", "Expr GTLT": "FAIL", "List LE": "FAIL", "SCPI list": "FAIL",
            "IDN contains": "PASS", "Serial regex": "PASS", "Impossible": "FAIL", "Recorded list": "Recorded"}
    got = {n: find_item(w, n)[1].text(ui.C_STAT) for n in want}
    check("statuses (GE, EQ ± tol, GTLT, list, SCPI list, contains/any case, regex, boolean, recorded)",
          got == want, str(got))
    rows = w.engine.results[n0:]
    by = {}
    for r in rows:
        by.setdefault(r["step"], []).append(r)
    check("a list gives one DB row per value, each judged",
          [(r["value"], r["status"], r["ctx"]) for r in by.get("List LE", [])]
          == [(1, "PASS", "item=1/3"), (5, "FAIL", "item=2/3"), (2, "PASS", "item=3/3")]
          and [r["status"] for r in by.get("SCPI list", [])] == ["PASS", "PASS", "FAIL"]
          and len(by.get("Recorded list", [])) == 2, str({k: len(v) for k, v in by.items()}))
    lim = {k: v[0]["limits"] for k, v in by.items()}
    check("DB rows carry the applied check", lim.get("Expr GE") == "x ≥ 3" and lim.get("Expr EQ") == "x = 28 ± 0.2"
          and lim.get("Expr GTLT") == "0 < x < 2" and lim.get("IDN contains") == "x contains 'fake' (any case)"
          and lim.get("Impossible") == "x is true" and lim.get("Recorded list") == "", str(lim))
    check("list value column: only the values",
          find_item(w, "List LE")[1].text(ui.C_VAL) == "1, 5, 2",
          find_item(w, "List LE")[1].text(ui.C_VAL))
    hdr = [w.results.horizontalHeaderItem(c).text() for c in range(w.results.columnCount())]
    check("Results table: Limits column before Status", hdr[6:8] == ["Limits", "Status"], str(hdr))
    # right-click on a Test → Show in Results: the rows of its latest execution are selected
    st_l, it_l = select_step(w, "List LE")
    m = w.build_steps_menu()
    a = [x for x in m.actions() if x.objectName() == "show_results"][0]
    check("context menu: Show in Results (3)", a.text() == "Show in Results (3)" and a.isEnabled(), a.text())
    a.trigger()
    wait()
    sel = sorted({ix.row() for ix in w.results.selectionModel().selectedRows()})
    check("Results tab shown with the 3 rows of the step selected",
          w.side_tabs.currentWidget() is w.results.parentWidget() and len(sel) == 3
          and [w.results.item(r, 2).text() for r in sel] == ["item=1/3", "item=2/3", "item=3/3"]
          and all(w.results.item(r, 9).text().endswith("List LE") for r in sel),
          str([(w.results.item(r, 2).text(), w.results.item(r, 9).text()) for r in sel]))
    shot(w, "25_show_in_results")
    st_w, it_w = select_step(w, "Expr GE")
    check("Write / Test values without arrows", "←" not in it_w.text(ui.C_VAL) and it_w.text(ui.C_VAL) == "3",
          it_w.text(ui.C_VAL))
    w.side_tabs.setCurrentIndex(0)
    check("UUT status Failed (a test failed)", w.engine.uut_status() == "Failed", w.engine.uut_status())
    w.side_tabs.setCurrentIndex(1)
    wait()
    shot(w, "24_test_results")
    w.side_tabs.setCurrentIndex(0)


def select_many(w, names):
    items = [find_item(w, n)[1] for n in names]
    w.steps.setCurrentItem(items[0])
    for it in items:
        it.setSelected(True)
    wait()
    return items


def run_mode_action(w, mode):
    rm = w.build_steps_menu().findChild(QMenu, "run_mode_menu")
    return [a for a in rm.actions() if a.text().split("\t")[0] == mode][0]


def s_run_mode(w):
    print("\n== run mode: Normal / Skip / Force Pass / Force Fail")
    select_seq(w, "client", "Entry")
    hdr = w.steps.headerItem()
    check("no enabled ✓ column: the run mode column has no header text", hdr.text(ui.C_MODE) == ""
          and "Run mode" in hdr.toolTip(ui.C_MODE))
    st, it = select_step(w, "Supply voltage")
    check("Normal step: run mode cell empty", it.text(ui.C_MODE) == "")
    w.steps.itemClicked.emit(it, ui.C_MODE)          # clicking the cell changes nothing any more
    wait()
    check("clicking the run mode cell does not toggle", st.run_mode == "Normal", st.run_mode)
    run_mode_action(w, "Force Fail").trigger()
    wait()
    st2, it2 = select_step(w, "SA identity")
    run_mode_action(w, "Force Pass").trigger()
    wait()
    # group: two steps at once
    items = select_many(w, ["VSG output OFF", "W-CDMA modulation"])
    run_mode_action(w, "Skip").trigger()
    wait()
    steps = {x.name: x for _, x in w.cur_seq.all_steps()}
    check("run mode set on a group selection", steps["W-CDMA modulation"].run_mode == "Skip"
          and [x.run_mode for g, x in w.cur_seq.all_steps() if x.name == "VSG output OFF"] == ["Skip", "Normal"],
          str([(x.name, x.run_mode) for _, x in w.cur_seq.all_steps() if x.run_mode != "Normal"]))
    _, it = find_item(w, "Supply voltage")
    _, it2 = find_item(w, "SA identity")
    _, it3 = find_item(w, "W-CDMA modulation")
    check("marks: F red, P green, S yellow", (it.text(ui.C_MODE), it2.text(ui.C_MODE), it3.text(ui.C_MODE)) == ("F", "P", "S")
          and near(it.foreground(ui.C_MODE).color(), T["fail"], 5) and near(it2.foreground(ui.C_MODE).color(), T["pass"], 5)
          and near(it3.foreground(ui.C_MODE).color(), T["skip"], 5))
    check("not-executed rows are grey italic", it.font(ui.C_NAME).italic() and it3.font(ui.C_NAME).italic()
          and near(it3.foreground(ui.C_NAME).color(), T["disabled"], 5))
    # flow steps: only Normal / Skip
    select_step(w, "For each frequency")
    check("flow step: Force Pass / Force Fail not available", not run_mode_action(w, "Force Pass").isEnabled()
          and run_mode_action(w, "Skip").isEnabled())
    # Properties › Execution
    st, it = select_step(w, "Supply voltage")
    body = w.props_scroll.widget()
    combo = body.findChild(QComboBox, "run_mode")
    tog = body.findChild(QToolButton, "exec_toggle")
    check("Execution: Run mode combo, summarized in the section title", combo is not None
          and combo.currentText() == "Force Fail" and "force fail" in tog.text() and tog.isChecked(), tog.text())
    shot(w, "26_run_mode")

    # run with the UUT flow
    set_speed(w, len(ui.SPEEDS) - 1)
    w.a_run_flow.trigger()
    check("UUT flow run completes", wait_until(lambda: w.mode == "idle", 60), w.mode)
    select_seq(w, "client", "Entry")
    stat = {n: find_item(w, n)[1].text(ui.C_STAT) for n in ("Supply voltage", "SA identity", "W-CDMA modulation")}
    check("Force Fail → FAIL, Force Pass → PASS, Skip → Skipped (not executed)",
          stat == {"Supply voltage": "FAIL", "SA identity": "PASS", "W-CDMA modulation": "Skipped"}, str(stat))
    rows = {r["step"]: r for r in w.engine.results if r["step"] in ("Supply voltage", "SA identity")}
    check("forced tests: one row each, no value, status and run mode",
          len(rows) == 2 and rows["Supply voltage"]["value"] is None
          and (rows["Supply voltage"]["status"], rows["Supply voltage"]["run_mode"]) == ("FAIL", "Force Fail")
          and (rows["SA identity"]["status"], rows["SA identity"]["run_mode"]) == ("PASS", "Force Pass"),
          str({k: (v["status"], v["run_mode"]) for k, v in rows.items()}))
    con = sqlite3.connect(DB_FILE)
    rid = w.engine.run_id
    dbrows = con.execute("SELECT step, value, status, run_mode FROM result WHERE run_id=? AND run_mode != 'Normal'",
                         (rid,)).fetchall()
    msgs = con.execute("SELECT step, level, run_mode FROM message WHERE run_id=? AND run_mode != 'Normal'",
                       (rid,)).fetchall()
    nf = con.execute("SELECT n_forced, outcome FROM run WHERE id=?", (rid,)).fetchone()
    con.close()
    check("DB: run_mode column on the forced Test rows and on the skipped Write message",
          sorted(dbrows) == [("SA identity", None, "PASS", "Force Pass"), ("Supply voltage", None, "FAIL", "Force Fail")]
          and ("W-CDMA modulation", "warn", "Skip") in msgs and nf == (2, "Failed"), f"{dbrows} {msgs} {nf}")
    check("UUT Failed, 2 forced steps counted and shown in the banner", w.engine.uut_status() == "Failed"
          and w.engine.uut["forced"] == 2 and "2 forced" in w.run_banner.text(), w.run_banner.text()[-160:])
    trace = " ".join(t["text"] for t in w.engine.trace if t.get("kind") == "flow")
    check("trace notes the forced step", "run mode Force Fail (not executed)" in trace)
    shot(w, "27_run_mode_done")

    # Ctrl+E: Skip ↔ Normal; file round trip
    select_many(w, ["W-CDMA modulation"])
    w.toggle_skip()
    check("Ctrl+E action: Skip → Normal", steps["W-CDMA modulation"].run_mode == "Normal")
    d = steps["Supply voltage"].to_dict()
    check("saved as run_mode, restored", d.get("run_mode") == "Force Fail"
          and ui.Step.from_dict(d).run_mode == "Force Fail" and "run_mode" not in steps["PSU ON"].to_dict())
    for x in [x for _, x in w.cur_seq.all_steps() if x.run_mode != "Normal"]:
        w.set_run_mode("Normal", [x])
    check("back to Normal", all(x.run_mode == "Normal" for _, x in w.cur_seq.all_steps()))


def s_globals(w):
    print("\n== globals: Variables sections, Test sequence / UUT flow, station state")
    tops = [w.seq_tree.topLevelItem(i).text(0) for i in range(w.seq_tree.topLevelItemCount())]
    check("tree: 'Test sequence' and 'UUT flow' files", any(t.startswith("Test sequence · rf_char.tcseq") for t in tops)
          and any(t.startswith("UUT flow · default.tcflow") for t in tops), str(tops))
    select_seq(w, "client", "Entry")
    heads = [(r, v) for r, (sc, v) in enumerate(w.var_rows) if sc is None]
    texts = [w.vars.item(r, 0).text() for r, _ in heads]
    check("Variables: Sequence / FileVars / Bench sections",
          [k for _, k in heads] == ["seq", "file", "bench"] and texts[0].startswith("▾ Sequence · Entry")
          and texts[1].startswith("▾ FileVars · rf_char.tcseq") and texts[2].startswith("▾ Bench · RF-BENCH-01")
          and w.vars.columnSpan(heads[0][0], 0) == 7, str(texts))
    file_rows = [r for r, (sc, v) in enumerate(w.var_rows) if sc == "FileVars"]
    w.on_vars_cell_clicked(heads[1][0], 0)
    wait()
    check("click on a section header collapses it", all(w.vars.isRowHidden(r) for r in file_rows)
          and w.vars.item(heads[1][0], 0).text().startswith("▸"))
    w.on_vars_cell_clicked(heads[1][0], 0)
    wait()
    check("…and expands it", not any(w.vars.isRowHidden(r) for r in file_rows))
    shot(w, "29_variables_sections")
    # restart: a fresh workspace picks up the kept serial from the station state file
    ws2 = ui.make_workspace()
    applied = ui.state.load(ws2)
    last2 = [v for v in ws2.flow.globals if v.name == "last_serial"][0]
    last = [v for v in w.ws.flow.globals if v.name == "last_serial"][0]
    check("after a restart the kept serial is the start value", "FileVars.last_serial" in applied
          and last2.kept == last.kept and ui.start_value(last2) == last.kept, f"{applied} {last2.kept!r}")
    select_seq(w, "flow", "BeforeUUT")
    r = [i for i, (sc, v) in enumerate(w.var_rows) if v is last][0]
    check("kept value shown in italic", w.vars.item(r, 4).font().italic() and "Kept" in w.vars.item(r, 4).toolTip())
    m = w.build_vars_menu(r)
    a = [x for x in m.actions() if x.objectName() == "forget_kept"]
    check("row menu: Forget kept value", len(a) == 1, str([x.text() for x in m.actions()]))
    a[0].trigger()
    wait()
    check("forgotten: next run starts from the declared value, state file updated", last.kept is None
          and "last_serial" not in json.load(open(STATE_FILE, encoding="utf-8"))["files"].get("default.tcflow", {}))
    select_seq(w, "client", "Entry")


def s_comment(w):
    print("\n== Comment step: a note that does nothing")
    select_seq(w, "client", "Entry")
    st, it = find_item(w, "Frequency sweep: ramp to target power, then run the tests")
    check("demo has a Comment at the top of Main", st is not None and st.type == "Comment")
    check("comment row: green italic name, details in Summary", it.font(ui.C_NAME).italic()
          and near(it.foreground(ui.C_NAME).color(), T["comment"], 5)
          and it.text(ui.C_SUM) == "below target the tests are not run", it.text(ui.C_SUM))
    st, it = select_step(w, "PSU ON")
    st = insert_via_catalog(w, "Comment")
    check("Comment inserted from the catalog (Misc)", st is not None and st.type == "Comment"
          and "Comment" in dict(ui.STEP_CATALOG)["Misc"], st and st.type)
    body = w.props_scroll.widget()
    check("Properties: the name row is the comment, no Execution section",
          field(w, "Comment") is not None and field(w, "Details") is not None
          and body.findChild(QToolButton, "exec_toggle") is None)
    type_into(w, "Comment", "Power supply is on from here")
    type_into(w, "Details", "remember the 28 V limit")
    rm = w.build_steps_menu().findChild(QMenu, "run_mode_menu")
    check("Comment: no run mode other than Normal",
          [a.text().split("\t")[0] for a in rm.actions() if a.isEnabled() and not a.isSeparator()]
          in (["Normal", "Skip on/off"], ["Normal"]))
    shot(w, "28_comment")
    w.a_run_seq.trigger()
    wait_until(lambda: w.mode == "idle", 40)
    _, it = find_item(w, "Power supply is on from here")
    _, itn = find_item(w, "Frequency sweep: ramp to target power, then run the tests")
    check("comments do nothing at run time: no value, status or time",
          (it.text(ui.C_VAL), it.text(ui.C_STAT), it.text(ui.C_TIME)) == ("", "", "")
          and itn.text(ui.C_STAT) == "" and w.engine.outcome.startswith(("Completed", "Passed")), w.engine.outcome)
    w.delete_steps()


def s_database(w):
    print("\n== results database: run / result / message, Messages tab, run diary")
    select_seq(w, "client", "Entry")
    w.a_run_flow.trigger()
    check("UUT flow run completes", wait_until(lambda: w.mode == "idle", 60), w.mode)
    rid = w.engine.run_id
    con = sqlite3.connect(DB_FILE)
    run = con.execute("SELECT kind, serial, station, outcome, n_pass, n_fail, n_recorded, ended, meta FROM run WHERE id=?",
                      (rid,)).fetchone()
    meta = json.loads(run[8])
    check("run row: UUT run with serial, station, outcome, counts, end time",
          run[0] == "uut" and run[1] == w.engine.serial and run[2] == "RF-BENCH-01" and run[3] == "Passed"
          and run[4] == w.engine.uut["PASS"] and run[6] == w.engine.uut["Recorded"] and run[7], str(run[:8]))
    check("run meta: file versions, configuration snapshot, instruments",
          set(meta["files"]) == {"rf_char.tcseq", "default.tcflow"} and len(meta["files"]["rf_char.tcseq"]["sha1"]) == 12
          and "cable_loss_db" in meta["config"]["Bench"] and "target_power" in meta["config"]["FileVars"]["rf_char.tcseq"]
          and any(i["name"] == "sa" for i in meta["instruments"]), str(list(meta)))
    n_db = con.execute("SELECT COUNT(*) FROM result WHERE run_id=?", (rid,)).fetchone()[0]
    n_mem = sum(1 for r in w.engine.results if r["run"] == rid)
    check("F5: Results, Messages, TC trace and Output hold this UUT only",
          all(r["run"] == rid for r in w.engine.results) and w.results.rowCount() == len(w.engine.results)
          and all(m["exec"] == w.engine.exec_id for m in w.engine.messages)
          and w.messages.rowCount() == len(w.engine.messages)
          and w.log_entries[0][1].startswith("══ Start: UUT flow")
          and not any(f"run #{rid - 1}" in e[1] for e in w.log_entries)
          and w.engine.trace and w.engine.trace[0]["t"] < 1.0,
          f"{w.log_entries[0][1]!r} results runs {sorted({r['run'] for r in w.engine.results})}")
    check("one result row per recorded value (same as the Results table)", n_db == n_mem and n_db > 20, f"{n_db} / {n_mem}")
    acpr = con.execute("SELECT value, unit, check_, high, status, json_extract(ctx, '$.f'), json_extract(ctx, '$.item')"
                       " FROM result WHERE run_id=? AND name='acpr_ch' LIMIT 1", (rid,)).fetchone()
    check("numeric limits in columns, loop context as JSON", acpr[1:4] == ("dBc", "LE", -38.0)
          and acpr[5] == 900e6 and acpr[6] == 1, str(acpr))
    idn = con.execute("SELECT value, text, check_, expected FROM result WHERE run_id=? AND name='sa_idn'", (rid,)).fetchone()
    check("text values in the text column, expected stored", idn[0] is None and idn[1].startswith("FAKE")
          and idn[2:] == ("STARTS", "FAKE"), str(idn))
    logs = con.execute("SELECT step, level, text FROM message WHERE run_id=? AND step='Start'", (rid,)).fetchall()
    check("Log step stored as a message", len(logs) == 1 and logs[0][1] == "info" and "frequencies" in logs[0][2],
          str(logs))
    con.close()
    tabs = [w.side_tabs.tabText(i) for i in range(w.side_tabs.count())]
    check("Messages tab with the Log lines", tabs[2].startswith("Messages (") and
          any(w.messages.item(r, 6).text().startswith("UUT ") for r in range(w.messages.rowCount())), tabs[2])
    w.side_tabs.setCurrentIndex(2)
    wait()
    shot(w, "30_messages")
    w.side_tabs.setCurrentIndex(0)
    diaries = [f for f in os.listdir(LOGS_DIR) if f"_run{rid}_" in f and f.endswith(".log")]
    text = open(os.path.join(LOGS_DIR, diaries[0]), encoding="utf-8").read() if diaries else ""
    check("run diary written (logs/<date>_run<id>_<serial>.log)", len(diaries) == 1 and "Start: UUT flow" in text
          and "Run finished" in text, str(diaries))

    print("\n== tags and the report script of the station")
    con = sqlite3.connect(DB_FILE)
    tags = dict(con.execute("SELECT key, value FROM tag WHERE run_id=?", (rid,)).fetchall())
    n_rows = con.execute("SELECT COUNT(*) FROM result WHERE run_id=?", (rid,)).fetchone()[0]
    con.close()
    check("Tag steps of StationSetup in the DB (SA identity, ambient temperature)",
          tags.get("sa_idn", "").startswith("FAKE,rfsim-sa") and is_number(tags.get("ambient_temp_C", "")),
          str(tags))
    check("report script ends without errors", wait_until(lambda: not w.reports, 20)
          and any(e[1].startswith(f"Report script of run #{rid}: done") for e in w.log_entries))
    csvs = [f for f in os.listdir(LOGS_DIR) if f"_run{rid}_" in f and f.endswith(".csv")]
    lines = open(os.path.join(LOGS_DIR, csvs[0]), encoding="utf-8-sig").read().splitlines() if csvs else []
    blank = lines.index("") if "" in lines else -1
    head = dict(l.split(";", 1) for l in lines[:blank]) if blank > 0 else {}
    check("CSV: conditions first (run, operator, tags), then one line per measurement",
          len(csvs) == 1 and head.get("serial") == w.engine.serial and "operator" in head
          and head.get("sa_idn", "").startswith("FAKE") and "ambient_temp_C" in head
          and lines[blank + 1].startswith("f;") and len(lines) - blank - 2 == n_rows,
          f"{csvs} {list(head)[:6]} rows {len(lines) - blank - 2} / {n_rows}")
    con = sqlite3.connect(DB_FILE)
    con_rows = con.execute("SELECT name, value, corr FROM result WHERE run_id=? AND corr IS NOT NULL", (rid,)).fetchall()
    con.close()
    p_out = [r for r in con_rows if r[0] == "p_out"]
    vdd = [r for r in con_rows if r[0] == "vdd_uut"]
    check("corrected values in the DB, with the correction and its x (and only them)",
          p_out and all(r[2].startswith("pm2_out @ ") and 29 < r[1] < 33 for r in p_out)
          and len(vdd) == len(p_out) and all(r[2].startswith("vdd_cable @ ") and 27.8 < r[1] < 28 for r in vdd)
          and {r[0] for r in con_rows} == {"p_out", "vdd_uut"}, str(con_rows[:3]))
    check("run meta: formulas and sha1 of the files they read",
          set(meta.get("corrections", {})) == {"pm2_out", "vdd_cable"}
          and set(meta.get("correction_files", {})) == {"s2p/coupler_fwd.s2p", "s2p/cable_A.s2p"}
          and all(len(v) == 12 for v in meta["correction_files"].values()), str(meta.get("correction_files")))
    check("CSV: corrections in the conditions, a correction column",
          head.get("correction pm2_out", "").startswith("value - s21(") and "correction file s2p/cable_A.s2p" in head
          and "correction" in lines[blank + 1].split(";"))
    check("read_list: the demo frequencies come from data/freqs.txt",
          read_list("freqs.txt") == [900e6, 925e6, 950e6, 1800e6, 1850e6]
          and {r["ctx_d"]["f"] for r in w.engine.results if r["name"] == "acpr" and r["run"] == rid}
          == {900e6, 925e6, 950e6})


# ---------------------------------------------------------------------------

def main():
    apply_theme(app, "dark")
    w = ui.EditorWindow("dark")
    w.resize(1680, 980)
    w.show()
    w.activateWindow()
    QTest.qWaitForWindowActive(w, 2000)
    w.steps.setFocus()
    wait(150)
    for sc in (s_product, s_corrections, s_variables, s_startup, s_testcore, s_new_sequence, s_debug_demo, s_stepping, s_view_prefs, s_trace, s_live_highlight, s_stop, s_validation,
               s_collapsed_and_light, s_interface, s_pm_features, s_python_modules,
               s_python_interface, s_code_fields, s_test_steps, s_run_mode, s_comment, s_globals, s_database):
        try:
            sc(w)
        except Exception as e:
            traceback.print_exc()
            check(f"{sc.__name__} raised no exception", False, repr(e))
            settle(w)
            for _ in range(2):              # stop, then abort
                if w.mode != "idle":
                    w.stop_run()
                    settle(w)
            if w.mode != "idle":
                w.finish_run()
    w.link.close()
    check("TestCore stopped at the end (SHUTDOWN, exit code 0)",
          w.link.proc is not None and w.link.proc.returncode == 0,
          str(w.link.proc and w.link.proc.returncode))
    n_fail = sum(1 for ok, _, _ in RESULTS if not ok)
    print(f"\n{len(RESULTS) - n_fail}/{len(RESULTS)} checks passed, {len(SHOTS)} screenshots in {ARGS.out}")
    for ok, name, detail in RESULTS:
        if not ok:
            print(f"  FAIL: {name}  {detail}")
    if ARGS.show and ARGS.keep:
        app.exec()
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
