"""TCSeq editor prototype (PySide6).

Layout hierarchy:
  primary   – sequence tree (center) + properties (right)
  variables – Variables with their breaks (bottom left), always visible
  secondary – Output / Results / Instruments in tabs (bottom right),
              Sequences / Steps-to-insert in tabs (left); during a run Call stack / Sequences
"""

from __future__ import annotations

import copy
import html
import json
import os
import subprocess
import sys
import re
import time
from collections import defaultdict

from PySide6.QtCore import (QByteArray, QFileSystemWatcher, QItemSelectionModel, QPointF, Qt, QTimer,
                            QStringListModel, QUrl, Signal)
from PySide6.QtGui import (QAction, QActionGroup, QBrush, QColor, QDesktopServices, QFont,
                           QKeySequence, QPainter, QPen, QPolygonF, QShortcut, QTextCursor)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QCompleter, QFileDialog,
    QFormLayout, QFrame, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMainWindow, QMenu, QMenuBar, QMessageBox, QPushButton,
    QScrollArea, QSizePolicy, QSlider, QSplitter, QStyle, QStyledItemDelegate, QStyleOptionViewItem,
    QPlainTextEdit, QTableWidget, QTableWidgetItem, QTabWidget, QTextEdit, QToolBar, QToolButton,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from . import pymod
from .engine import Engine
from .tc import TCSEQ_ROOT, TcError, TcLink
from .worker import Worker
from .model import (BLOCK_START, HOOKS, GROUPS, SCOPES, STEP_TYPES, VAR_TYPES,
                    Sequence, Step, Variable, Workspace, analyze_blocks, coerce,
                    default_value, expr_candidates, expr_names, format_value, parse_value_text,
                    python_inputs, start_value, COMPARISONS, SOURCE_FIELDS, check_group, field_used, required_limits,
                    LOOPABLE, LOOP_MODES, ON_ERROR, RUN_MODES, run_modes_for, called_params, rename_variable, scope_names, signature, step_field_error, summary,
                    validate_expr, validate_target, validate_workspace)
from . import corr, db, files, gui_prefs, state
from .theme import T, apply_theme

AUTO = os.environ.get("TCSEQ_AUTO") == "1"

C_BP, C_MODE, C_NUM, C_NAME, C_TYPE, C_SUM, C_VAL, C_STAT, C_TIME = range(9)
MODE_MARK = {"Skip": ("S", "skip"), "Force Pass": ("P", "pass"), "Force Fail": ("F", "fail")}
NCOL = 9
NATIVE_FRAME = os.environ.get("TCSEQ_NATIVE_FRAME") == "1"
STEP_ROLE = Qt.UserRole
BP_ROLE = Qt.UserRole + 2
INNER_BP_ROLE = Qt.UserRole + 3
CUR_ROLE = Qt.UserRole + 4
STATUS_STYLE = {   # status -> (theme color key, bold)
    "PASS": ("pass", True), "FAIL": ("fail", True), "Error": ("fail", True),
    "Running": ("running", True), "Stopped": ("out", True), "Done": ("dim", False),
    "Recorded": ("live", False),
    "Skipped": ("faint", False),
    "Tripped": ("out", True),       # refused by TestCore: a guard tripped, not confirmed yet
}

GLYPH = {"Take": "🔒", "Init": "⚙", "Release": "🔓", "Command": "▷", "Write": "⇥", "Read": "⇤", "Raw": "⌁", "Test": "◉",
         "Assign": "≔",
         "Python": "ƒ", "For": "↻", "ForEach": "↻", "While": "⟳", "If": "◇", "Else": "◇",
         "End": "▪", "Exit Loop": "⤓", "Sub Sequence": "↳", "Hook": "↳", "Wait": "⧗",
         "Message": "✉", "Log": "✎", "Tag": "#", "Comment": "//", "DB Open": "⛁", "DB Close": "⛁"}
TYPE_HELP = {      # shown as tooltips (catalog, Properties title)
    "Take": "Take the bench (BTAKE): this TCSeq becomes the controller of every instrument;\n"
            "the other programs connected to TestCore only observe.",
    "Init": "Bring instruments to a known starting point (IINIT), with an optional\n"
            "configuration file. * = every instrument of the bench.",
    "Release": "Release the bench (BRELEASE): every instrument goes to its safe state,\n"
               "the bench is free for another program.",
    "Command": "Send a TestCore command line as it is, with {expressions}: arm a guard\n"
               "(IWATCH psu1 CURRENT 100 MAX={FileVars.i_max} DO \"ISAFE vsg\"), confirm a trip\n"
               "(BCLEAR), … When a guard trips TestCore does the safety action and TC.tripped\n"
               "becomes true; instrument steps are then Tripped (not executed) until BCLEAR.",
    "Write": "Set a resource of an instrument to a value.",
    "Read": "Read a resource of an instrument into a variable.",
    "Raw": "Send a raw command (e.g. SCPI) to an instrument; optionally store the reply.",
    "Test": "Read a value (instrument resource, raw query or expression) and record it in the DB.\n"
            "With a check (numeric limits, text, boolean) it is judged PASS / FAIL;\n"
            "without, it is Recorded. A list gives one DB row per value.",
    "Assign": "Set a variable to the value of an expression.",
    "Python": "Call a function of a user module (.py file in the modules folder).\n"
              "Inputs and outputs are read from the file.",
    "For": "Numeric loop over a declared Number variable.",
    "ForEach": "Loop over the items of a list.",
    "While": "Repeat while the condition is true.",
    "If": "Run the block if the condition is true. Insert Else for the alternative branch.",
    "Else": "Alternative branch of the If.", "End": "Closes the block.",
    "Exit Loop": "Leave the innermost loop.",
    "Sub Sequence": "Call another sequence of the same file, passing its declared parameters.",
    "Hook": "Flow: call the hook of the test sequence file if it overrides it,\n"
                       "otherwise the flow default.",
    "Wait": "Wait a number of seconds.",
    "Message": "Show a message to the operator, optionally asking for a value. Cancel stops the run.",
    "Log": "Write a line to the Output panel. {expression} is replaced by its value.",
    "Tag": "Record a piece of information about the run in the database (table tag):\n"
           "operator, notes typed by hand, ambient temperature, firmware versions…\n"
           "The report script of the bench reads it at the end of the run.",
    "Comment": "A note in the sequence: it does nothing when the sequence runs.\n"
               "The step name is the comment; Details is shown in the Summary column.",
    "DB Open": "Flow: open the run record in the DB.",
    "DB Close": "Flow: close the run record (put it in Cleanup).",
}
FIELD_TIPS = {     # tooltips of the Properties labels (by field key)
    "instrument": "Instrument of the bench",
    "instruments": "* = whole bench, or instrument names separated by spaces",
    "config": "Configuration file passed to the instrument driver (optional)",
    "resource": "Resource of the instrument, as listed by its driver",
    "corr": "Correction of the bench applied to the value read (none: the value as read).\n"
            "at = the x of the formula: the frequency for RF losses, the current for a cable drop…\n"
            "Only the corrected value is stored and judged.",
    "value": "Value to write: any expression",
    "target": "Declared variable that receives the value",
    "command": "Command sent as is to the instrument (e.g. *IDN?)",
    "result": "Measurement name (recorded in the DB) and unit",
    "mode": "Resource: read a driver resource · Raw: send a raw query · Expression: computed value",
    "low": "Limits; in a range an empty limit is open. Without limits the measurement is Recorded.",
    "comp": "What is checked: nothing (record only), numeric limits, nominal ± tolerance,\n"
            "a text, or a boolean. A list is checked value by value.",
    "nominal": "Nominal value ± tolerance (absolute; empty tolerance = exactly equal)",
    "expected": "Expected text (expression, e.g. \"FAKE\" or FileVars.model). Regex: searched in the text, ^…$ = whole text",
    "ignore_case": "Compare without distinguishing upper and lower case",
    "expr": "Expression evaluated on the declared variables",
    "cond": "Condition: expression on the declared variables",
    "var": "Declared variable used as loop variable",
    "items": "Expression giving a list",
    "start": "First value", "stop": "Last value (included)", "step": "Increment",
    "seconds": "Seconds to wait (expression)",
    "timeout": "Longest time of the function, in seconds (expression). Empty: the timeout_s of the\n"
               "bench (bench.json). When it is over the Python process is ended: step Error",
    "text": "Text; {expression} is replaced by its value",
    "buttons": "Buttons offered to the operator",
    "default": "Value proposed in the input field (expression)",
    "serial": "UUT serial number (expression)",
    "status": "Outcome written in the run record (expression)",
    "sequence": "Sequence to call",
    "hook": "Hook to call: the test sequence file's override if present, otherwise the flow default",
    "module": "User module: a .py file in the modules folder",
    "details": "Longer note, shown in the Summary column",
    "function": "Function of the module",
}
STEP_CATALOG = [
    ("Instruments", ["Write", "Read", "Raw", "Test"]),
    ("Bench session", ["Take", "Init", "Command", "Release"]),
    ("Loops and If", ["For", "ForEach", "While", "If", "Else", "Exit Loop"]),
    ("Data", ["Assign", "Python"]),
    ("Calls", ["Sub Sequence"]),
    ("Misc", ["Message", "Log", "Tag", "Wait", "Comment"]),
    ("Flow", ["Hook", "DB Open", "DB Close"]),
]
FILE_KEYS = ("client", "flow", "bench")     # the files of the workspace, attributes of Workspace
SPEEDS = [800, 500, 300, 180, 100, 50, 20, 5, 0]


_NONE = object()


def esc(t):
    return html.escape(str(t), quote=False)   # Qt rich text does not know &#x27;


def sig_html(seq):
    """Signature with the outputs on their own line."""
    return esc(signature(seq)).replace(" → ", "<br>&nbsp;&nbsp;→ ")


def brush(key_or_hex):
    return QBrush(QColor(T.get(key_or_hex, key_or_hex)))


# ---------------------------------------------------------------------------
# Small widgets
# ---------------------------------------------------------------------------

class ExprEdit(QLineEdit):
    """Line edit with token completion of declared variables and functions."""

    TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*$")

    def __init__(self, text="", candidates=(), parent=None):
        super().__init__(text, parent)
        self._model = QStringListModel(list(candidates))
        self.comp = QCompleter(self._model, self)
        self.comp.setWidget(self)
        self.comp.setCaseSensitivity(Qt.CaseInsensitive)
        self.comp.setCompletionMode(QCompleter.PopupCompletion)
        self.comp.activated[str].connect(self._insert)
        self.textEdited.connect(self._maybe_complete)
        f = QFont("Consolas", 9)
        f.setStyleHint(QFont.Monospace)
        self.setFont(f)
        self.setObjectName("code")

    def _token(self):
        m = self.TOKEN.search(self.text()[:self.cursorPosition()])
        return m.group(0) if m else ""

    def _maybe_complete(self, _):
        tok = self._token()
        if not tok:
            self.comp.popup().hide()
            return
        self.comp.setCompletionPrefix(tok)
        if self.comp.completionCount() == 0 or (
                self.comp.completionCount() == 1 and self.comp.currentCompletion() == tok):
            self.comp.popup().hide()
            return
        r = self.cursorRect()
        r.setWidth(260)
        self.comp.complete(r)

    def _insert(self, text):
        tok = self._token()
        pos = self.cursorPosition()
        t = self.text()
        self.setText(t[:pos - len(tok)] + text + t[pos:])
        self.setCursorPosition(pos - len(tok) + len(text))
        self.editingFinished.emit()

    def keyPressEvent(self, e):
        if self.comp.popup().isVisible() and e.key() in (
                Qt.Key_Enter, Qt.Key_Return, Qt.Key_Tab, Qt.Key_Escape, Qt.Key_Backtab):
            e.ignore()
            return
        super().keyPressEvent(e)


class CodeEdit(QPlainTextEdit):
    """Multi-line expression editor: code look, completion of declared names, grows with the
    content (3…10 lines). Enter = new line; the expression may span several lines."""

    editingFinished = Signal()
    TOKEN = ExprEdit.TOKEN

    def __init__(self, text="", candidates=(), parent=None):
        super().__init__(parent)
        self.setObjectName("code")
        f = QFont("Consolas", 9)
        f.setStyleHint(QFont.Monospace)
        self.setFont(f)
        self.setPlainText(text)
        self.setTabChangesFocus(True)
        self.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self._model = QStringListModel(list(candidates))
        self.comp = QCompleter(self._model, self)
        self.comp.setWidget(self)
        self.comp.setCaseSensitivity(Qt.CaseInsensitive)
        self.comp.setCompletionMode(QCompleter.PopupCompletion)
        self.comp.activated[str].connect(self._insert)
        self.textChanged.connect(self._fit)
        self._fit()

    def text(self):
        return self.toPlainText()

    def setPlaceholder(self, t):
        self.setPlaceholderText(t)

    def _fit(self):
        lines = max(3, min(10, self.document().blockCount() + 1))
        h = self.fontMetrics().lineSpacing() * lines + 12
        self.setFixedHeight(h)

    def _token(self):
        c = self.textCursor()
        before = c.block().text()[:c.positionInBlock()]
        m = self.TOKEN.search(before)
        return m.group(0) if m else ""

    def _insert(self, text):
        tok = self._token()
        c = self.textCursor()
        c.movePosition(c.MoveOperation.Left, c.MoveMode.KeepAnchor, len(tok))
        c.insertText(text)
        self.setTextCursor(c)

    def keyPressEvent(self, e):
        if self.comp.popup().isVisible() and e.key() in (
                Qt.Key_Enter, Qt.Key_Return, Qt.Key_Tab, Qt.Key_Escape, Qt.Key_Backtab):
            e.ignore()
            return
        super().keyPressEvent(e)
        if e.text() and (e.text().isalnum() or e.text() in "._"):
            tok = self._token()
            if not tok:
                self.comp.popup().hide()
                return
            self.comp.setCompletionPrefix(tok)
            if self.comp.completionCount() == 0 or (
                    self.comp.completionCount() == 1 and self.comp.currentCompletion() == tok):
                self.comp.popup().hide()
                return
            r = self.cursorRect()
            r.setWidth(260)
            self.comp.complete(r)
        elif e.key() in (Qt.Key_Space, Qt.Key_Backspace, Qt.Key_ParenLeft):
            self.comp.popup().hide()

    def focusOutEvent(self, e):
        super().focusOutEvent(e)
        if not self.comp.popup().isVisible():
            self.editingFinished.emit()


def set_tip(widget, text):
    """Tooltip that survives set_err (errors are shown first, the tip below)."""
    widget.setProperty("tip", text or "")
    widget.setToolTip(text or "")


def set_err(widget, err):
    base = widget.property("tip") or ""
    if err:
        widget.setStyleSheet(f"border:1px solid {T['fail']}; background:{T['err_bg']};")
        widget.setToolTip(err + (f"\n\n{base}" if base else ""))
    else:
        widget.setStyleSheet("")
        widget.setToolTip(base)


def tip_label(text, tip=""):
    lab = QLabel(text)
    if tip:
        lab.setToolTip(tip)
    return lab


class ComboDelegate(QStyledItemDelegate):
    """In-cell combo editor (avoids persistent cell widgets)."""

    def __init__(self, items, parent=None):
        super().__init__(parent)
        self.items = items

    def createEditor(self, parent, option, index):
        c = QComboBox(parent)
        c.addItems(self.items)
        c.activated.connect(lambda _=0, cc=c: (self.commitData.emit(cc), self.closeEditor.emit(cc)))
        return c

    def setEditorData(self, editor, index):
        editor.setCurrentText(index.data() or "")
        editor.showPopup()

    def setModelData(self, editor, model, index):
        model.setData(index, editor.currentText())


def bp_text(s):
    """The breakpoint of a step in words: always, or its condition."""
    return f"if {s.bp_cond.strip()}" if s.bp_cond.strip() else "always"


class GutterDelegate(QStyledItemDelegate):
    """Debugger-style gutter: red breakpoint dot, yellow current-step arrow."""

    def __init__(self, view):
        super().__init__(view)
        self.view = view

    def paint(self, painter, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        opt.widget.style().drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)
        bp = index.data(BP_ROLE)
        inner = index.data(INNER_BP_ROLE)
        cur = index.data(CUR_ROLE)
        if not (bp or inner or cur):
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        r = opt.rect
        cx, cy = r.left() + r.width() / 2, r.top() + r.height() / 2
        dot = QColor(T["bp_dot"])
        if bp:
            painter.setPen(QPen(dot.darker(140), 1))
            painter.setBrush(dot)
            painter.drawEllipse(QPointF(cx, cy), 6.5, 6.5)
            if bp == 2 and not cur:          # a condition: a white bar
                painter.setPen(QPen(QColor("white"), 2))
                painter.drawLine(QPointF(cx - 3, cy), QPointF(cx + 3, cy))
        elif inner and not self.view.isExpanded(index.sibling(index.row(), 0)):
            painter.setPen(QPen(dot, 2))
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(QPointF(cx, cy), 5, 5)
        if cur:
            col = QColor(T["arrow"] if cur == 1 else T["arrow2"])
            painter.setPen(QPen(col.darker(160), 1))
            painter.setBrush(col)
            k = 0.62 if bp else 1.0          # smaller arrow keeps the red dot visible
            pts = [(-7, -3), (0, -3), (0, -7), (7, 0), (0, 7), (0, 3), (-7, 3)]
            poly = QPolygonF([QPointF(cx + x * k, cy + y * k) for x, y in pts])
            painter.drawPolygon(poly)
        painter.restore()


class StepTree(QTreeWidget):
    """Step tree with a custom branch area.

    The indentation area is painted by us so that:
      * the row background (current step, breakpoint, selection) covers the full row,
      * every block start is joined to its End by a bracket line (┌ │ ├ └),
      * expand/collapse arrows are drawn in the theme colors.
    """

    FIXED_COLS = (C_BP, C_MODE, C_NUM)   # breakpoint, run mode, step number
    FILL_COL = C_SUM                     # takes the free width, the others keep theirs

    def __init__(self):
        super().__init__()
        self.brackets = {}      # step id -> [(slot, kind)], kind in start|through|else|end
        self._fitting = False

    def setup_columns(self, widths):
        """Every column can be resized from either border, except the fixed ones. Summary is not a
        Stretch section (its border could not be dragged): it is refitted to fill the free space
        when the view or another column is resized."""
        h = self.header()
        h.setStretchLastSection(False)
        h.setMinimumSectionSize(20)
        for c, wdt in widths:
            h.resizeSection(c, wdt)
        for c in range(self.columnCount()):
            h.setSectionResizeMode(c, QHeaderView.Fixed if c in self.FIXED_COLS else QHeaderView.Interactive)
        h.sectionResized.connect(self._on_section_resized)

    def _on_section_resized(self, col, old, new):
        if self._fitting:
            return
        if col == self.FILL_COL:
            # the border between Summary and Value works like a splitter: dragging it left widens
            # Value (its left border), dragging it right narrows Value
            h = self.header()
            nxt = self.FILL_COL + 1
            self._fitting = True
            try:
                h.resizeSection(nxt, max(40, h.sectionSize(nxt) - (new - old)))
            finally:
                self._fitting = False
        self.fit_columns()

    def fit_columns(self):
        if self._fitting:
            return
        self._fitting = True
        try:
            h = self.header()
            others = sum(h.sectionSize(c) for c in range(self.columnCount()) if c != self.FILL_COL)
            h.resizeSection(self.FILL_COL, max(120, self.viewport().width() - others))
        finally:
            self._fitting = False

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.fit_columns()

    def dataChanged(self, top_left, bottom_right, roles=()):
        # Qt repaints only the changed cells; the branch area (painted by us with the row
        # background) would keep stale colors. Repaint the whole row instead.
        super().dataChanged(top_left, bottom_right, roles)
        vp = self.viewport()
        for row in range(top_left.row(), bottom_right.row() + 1):
            r = self.visualRect(top_left.siblingAtRow(row))
            if r.isValid():
                vp.update(0, r.top(), vp.width(), r.height())

    def _item_info(self, index):
        it = self.itemFromIndex(index)
        if it is None:
            return None, None, 0
        d = it.data(C_BP, STEP_ROLE)
        level, p = 0, it.parent()
        while p is not None:
            level += 1
            p = p.parent()
        return it, d, level

    def drawBranches(self, painter, rect, index):
        it, d, level = self._item_info(index)
        if it is None:
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        ind = self.indentation()
        sel = self.selectionModel().isSelected(index)
        bg = it.background(C_NAME)
        if sel:
            painter.fillRect(rect, self.palette().highlight())
        elif bg.style() != Qt.NoBrush:
            painter.fillRect(rect, bg)
        else:
            painter.fillRect(rect, QColor(T["base"]))
        top, bot, h = rect.top(), rect.bottom() + 1, rect.height()
        cy = top + h / 2
        arrow_r = 4.5
        # brackets
        col = QColor(T["bracket"])
        pen = QPen(col, 1.6)
        pen.setCapStyle(Qt.FlatCap)
        painter.setPen(pen)
        sid = None
        if d and d[0] == "step":
            st = it.data(C_NAME, STEP_ROLE)
            sid = st
        for slot, kind in self.brackets.get(sid, ()):
            x = rect.left() + slot * ind + ind / 2
            if kind == "through":
                painter.drawLine(QPointF(x, top), QPointF(x, bot))
            elif kind == "start":
                painter.drawLine(QPointF(x, cy + arrow_r + 2), QPointF(x, bot))
            elif kind == "else":
                painter.drawLine(QPointF(x, top), QPointF(x, cy - arrow_r - 2))
                painter.drawLine(QPointF(x, cy + arrow_r + 2), QPointF(x, bot))
                if not it.childCount():
                    painter.drawLine(QPointF(x, cy), QPointF(x + ind / 2, cy))
            elif kind == "end":
                painter.drawLine(QPointF(x, top), QPointF(x, cy))
                painter.drawLine(QPointF(x, cy), QPointF(x + ind / 2 + 2, cy))
        # expand / collapse arrow
        if it.childCount():
            x = rect.left() + level * ind + ind / 2
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(T["sel_text"] if sel else T["branch"]))
            r = arrow_r
            if it.isExpanded():
                pts = [(x - r, cy - r / 2), (x + r, cy - r / 2), (x, cy + r * 0.75)]
            else:
                pts = [(x - r / 2, cy - r), (x - r / 2, cy + r), (x + r * 0.75, cy)]
            painter.drawPolygon(QPolygonF([QPointF(a, b) for a, b in pts]))
        painter.restore()


def section_label(text):
    lab = QLabel(text)
    lab.setStyleSheet(f"color:{T['dim']}; font-weight:600; padding-top:8px; "
                      f"border-bottom:1px solid {T['border']};")
    return lab


def panel_title(text):
    lab = QLabel(text)
    lab.setStyleSheet("font-weight:700; padding:3px 2px;")
    return lab


def fill_combo(c, items, current):
    items = list(items)
    if current not in items:
        items.insert(0, current)
    c.addItems(items)
    c.setCurrentText(current)


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------

class TitleBar(QWidget):
    """Integrated title bar (VS Code style): logo, menus, centered title, window buttons."""

    H = 34

    def __init__(self, win, menubar):
        super().__init__(win)
        self.win = win
        self.setObjectName("TitleBar")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFixedHeight(self.H)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 0, 0, 0)
        lay.setSpacing(4)
        self.logo = QLabel("◆ TCSeq")
        self.logo.setObjectName("TitleLogo")
        lay.addWidget(self.logo)
        self.menubar = menubar
        menubar.setObjectName("TitleMenu")
        lay.addWidget(menubar)
        lay.addStretch(1)
        self.title = QLabel(self)
        self.title.setObjectName("TitleText")
        self.title.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.btns = []
        for name, text, tip, slot in (("WinBtn", "—", "Minimize", win.showMinimized),
                                      ("WinBtn", "☐", "Maximize", self.toggle_max),
                                      ("WinClose", "✕", "Close", win.close)):
            b = QToolButton()
            b.setObjectName(name)
            b.setText(text)
            b.setToolTip(tip)
            b.setFixedSize(46, self.H)
            b.setFocusPolicy(Qt.NoFocus)
            b.clicked.connect(slot)
            lay.addWidget(b)
            self.btns.append(b)
        self.b_max = self.btns[1]

    def set_title(self, text):
        self.title.setText(text)
        self.win.setWindowTitle(f"{text} — TCSeq")
        self._place_title()

    def toggle_max(self):
        if self.win.isMaximized():
            self.win.showNormal()
        else:
            self.win.showMaximized()

    def update_max(self):
        m = self.win.isMaximized()
        self.b_max.setText("❐" if m else "☐")
        self.b_max.setToolTip("Restore" if m else "Maximize")

    def _place_title(self):
        self.title.adjustSize()
        w = self.title.width()
        x = (self.width() - w) // 2
        left = self.menubar.geometry().right() + 24
        right = self.btns[0].geometry().left() - 24
        x = max(left, min(x, right - w))
        self.title.move(x, (self.H - self.title.height()) // 2)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._place_title()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and self.win.windowHandle() is not None:
            self.win.windowHandle().startSystemMove()
            e.accept()
            return
        super().mousePressEvent(e)

    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.toggle_max()



class ResizeGrip(QWidget):
    """Invisible strip on an edge/corner of the frameless window: own cursor, system resize."""

    def __init__(self, win, edges, cursor):
        super().__init__(win)
        self.win, self.edges = win, edges
        self.setCursor(cursor)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and self.win.windowHandle() is not None:
            self.win.windowHandle().startSystemResize(self.edges)
            e.accept()
            return
        super().mousePressEvent(e)


class EditorWindow(QMainWindow):
    BORDER = 4          # frameless window: resize grip around the edges

    # ---- frameless window: resize grips in the border margin, 1 px frame.
    # Each grip owns its cursor, so Qt restores the normal cursor by itself when the mouse leaves
    # it (setting the cursor on the window would be inherited by every child and stick).
    def _make_grips(self):
        self.grips = []
        for edges, cur in ((Qt.LeftEdge, Qt.SizeHorCursor), (Qt.RightEdge, Qt.SizeHorCursor),
                           (Qt.TopEdge, Qt.SizeVerCursor), (Qt.BottomEdge, Qt.SizeVerCursor),
                           (Qt.LeftEdge | Qt.TopEdge, Qt.SizeFDiagCursor),
                           (Qt.RightEdge | Qt.BottomEdge, Qt.SizeFDiagCursor),
                           (Qt.RightEdge | Qt.TopEdge, Qt.SizeBDiagCursor),
                           (Qt.LeftEdge | Qt.BottomEdge, Qt.SizeBDiagCursor)):
            g = ResizeGrip(self, edges, cur)
            self.grips.append(g)
        self._place_grips()

    def _place_grips(self):
        if not getattr(self, "grips", None):
            return
        b, c = self.BORDER, self.BORDER * 3          # edge thickness, corner size
        w, h = self.width(), self.height()
        geo = {Qt.LeftEdge: (0, c, b, h - 2 * c), Qt.RightEdge: (w - b, c, b, h - 2 * c),
               Qt.TopEdge: (c, 0, w - 2 * c, b), Qt.BottomEdge: (c, h - b, w - 2 * c, b)}
        show = not self.isMaximized() and not self.isFullScreen()
        for g in self.grips:
            if g.edges in geo:
                g.setGeometry(*geo[g.edges])
            else:
                x = 0 if g.edges & Qt.LeftEdge else w - c
                y = 0 if g.edges & Qt.TopEdge else h - c
                g.setGeometry(x, y, c, c)
            g.setVisible(show)
            g.raise_()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._place_grips()

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() == e.Type.WindowStateChange and not NATIVE_FRAME and hasattr(self, "titlebar"):
            m = 0 if self.isMaximized() else self.BORDER
            self.setContentsMargins(m, m, m, m)
            self.titlebar.update_max()
            self._place_grips()

    def paintEvent(self, e):
        super().paintEvent(e)
        if not NATIVE_FRAME and not self.isMaximized():
            p = QPainter(self)
            p.setPen(QColor(T["border"]))
            p.drawRect(self.rect().adjusted(0, 0, -1, -1))

    def __init__(self, theme, ws, paths):
        """ws: the files to edit; paths: where they are written ({"client", "flow", "bench"}; the
        client path is None for a file never saved). See files.py and main()."""
        super().__init__()
        self.theme = theme
        self.ws = ws
        self.paths = dict(paths)
        self._state_applied = state.load(self.ws)
        self.reports = []               # report scripts still running: (process, run, output, script)
        self.link = TcLink(os.path.abspath(os.environ.get("TCSEQ_LOGS") or os.path.join(TCSEQ_ROOT, "logs")))
        # the engine runs in its own thread (worker.py): it reaches the GUI only through the worker
        self.worker = Worker()
        self.engine = Engine(self.ws, self.link,
                             lambda text, level="info": self.worker.post(self.log, text, level),
                             lambda *a: self.worker.call(self.ask, *a))
        try:
            self.engine.recorder = db.Recorder()
        except Exception as e:                       # no DB: the run still works, Results in memory
            self.engine.recorder = None
            self._db_error = str(e)
        self.logs_dir = os.path.abspath(os.environ.get("TCSEQ_LOGS") or
                                        os.path.join(os.path.dirname(os.path.dirname(__file__)), "logs"))
        self._log_from = 0
        self._messages_shown = 0
        self.cur = ("client", "Entry")
        self.undo_stack = [self.ws.to_json()]
        self.redo_stack = []
        self.clipboard = []
        self.issues = []
        self.issue_by_step = defaultdict(list)
        self.item_by_id = {}
        self.collapsed = set()          # step ids of collapsed blocks, "grp:<kind>:<seq>:<g>"
        self.mode = "idle"              # idle | starting (waiting for TestCore) | running | paused
        self.step_until = None          # step over / out: predicate on the frames, True = stop
        self.view_frame = None
        self.log_entries = []
        self._building = False
        self._hl = []
        self._results_shown = 0
        self._first_field = None
        # per file ("client", "flow", "bench"): the content at the last open / save, and the text
        # then on disk, to see a file changed by somebody else
        self._saved = {k: self._file_json(k) for k in FILE_KEYS}
        self._on_disk = {k: files.read_text(p) for k, p in self.paths.items() if p}
        self.modified = []                  # the files with unsaved changes (refresh_marks)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.opened_files = []          # files opened in the external editor (TCSEQ_AUTO: not opened)
        self._py_memory = {}            # (step id, "module.function") → bindings, while switching
        self._exec_open = False         # Properties: Execution section expanded
        self.diagnostics = False         # the saved choice is applied by apply_view_prefs
        self.mod_watch = QFileSystemWatcher(self)
        self._watch_modules()
        self.mod_watch.directoryChanged.connect(lambda _: self._modules_changed())
        self.mod_watch.fileChanged.connect(lambda _: self._modules_changed())
        if not NATIVE_FRAME:
            self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint)
            self.setContentsMargins(self.BORDER, self.BORDER, self.BORDER, self.BORDER)
            self._make_grips()

        self.setWindowTitle("TCSeq — editor prototype on TestCore")
        self.resize(1680, 980)
        self._build_menus()
        self._build_ui()
        self.refresh_all()
        self.revalidate()
        self.log(f"Ready · bench {self.ws.bench.name}, {len(self.ws.bench.instruments)} instruments", "info")
        self.set_diagnostics(self.diagnostics)
        self.events_timer = QTimer(self)           # events of TestCore outside a run
        self.events_timer.setInterval(300)
        self.events_timer.timeout.connect(self.idle_events)
        self.events_timer.start()
        QTimer.singleShot(0, self.connect_tc)

    # ------------------------------------------------------------------ menus / toolbar
    def _act(self, text, slot, key=None, tip=None):
        a = QAction(text, self)
        if key:
            a.setShortcut(QKeySequence(key))
        if tip:
            a.setToolTip(tip + (f"  ({key})" if key else ""))
        a.triggered.connect(slot)
        return a

    def _build_menus(self):
        mb = QMenuBar()
        self.titlebar = TitleBar(self, mb)
        if NATIVE_FRAME:
            self.setMenuBar(mb)
            self.titlebar.hide()
        else:
            self.setMenuWidget(self.titlebar)
        m = mb.addMenu("File")
        self.a_new = self._act("New test sequence file", self.new_file, "Ctrl+N")
        self.a_open = self._act("Open…", self.open_files, "Ctrl+O",
                                "Open a test sequence file (.tcseq); the bench and the flow stay")
        self.a_save = self._act("Save", self.save_file, "Ctrl+S",
                                "Save the file of the sequence on screen")
        self.a_save_as = self._act("Save as…", self.save_as, "Ctrl+Shift+S",
                                   "Save the test sequence file with another name")
        self.a_save_all = self._act("Save all", self.save_all, "Ctrl+Alt+S",
                                    "Save every modified file (marked with *), the bench included")
        m.addActions([self.a_new, self.a_open, self.a_save, self.a_save_as, self.a_save_all])
        m.addSeparator()
        m.addAction(self._act("Exit", self.close, "Ctrl+Q"))

        m = mb.addMenu("Edit")
        self.a_undo = self._act("Undo", self.undo, "Ctrl+Z")
        self.a_redo = self._act("Redo", self.redo, "Ctrl+Y")
        m.addActions([self.a_undo, self.a_redo])
        m.addSeparator()
        self.a_insert = self._act("Insert step…", self.focus_step_catalog, "Ctrl+I")
        m.addAction(self.a_insert)
        self.edit_actions = [
            self._act("Cut", self.cut_steps, "Ctrl+X"),
            self._act("Copy", self.copy_steps, "Ctrl+C"),
            self._act("Paste", self.paste_steps, "Ctrl+V"),
            self._act("Duplicate", self.duplicate_steps, "Ctrl+D"),
            self._act("Delete", self.delete_steps, "Delete"),
            self._act("Move up", lambda: self.move_steps(-1), "Alt+Up"),
            self._act("Move down", lambda: self.move_steps(1), "Alt+Down"),
            self._act("Skip on/off", self.toggle_skip, "Ctrl+E"),
            self._act("Rename", self.rename_current, "F2"),
        ]
        for a in self.edit_actions:
            a.setShortcutContext(Qt.WidgetWithChildrenShortcut)
            m.addAction(a)
        m.addSeparator()
        self.a_validate = self._act("Validate", self.show_issues, "Ctrl+B")
        m.addAction(self.a_validate)

        m = mb.addMenu("Run")
        self.a_run_flow = self._act("▶  Run with flow", lambda: self.start_run("flow"), "F5",
                                  "Runs the flow entry point (one UUT)")
        self.a_run_seq = self._act("▷  Run sequence", lambda: self.start_run("seq"), "Ctrl+F5",
                                   "Runs the displayed sequence, without flow")
        self.a_run_sel = self._act("Run selected steps", self.run_selected, "Ctrl+R",
                                   "Run selected steps. In pause: they run in the context of the run,\n"
                                   "then the run is paused again where it was (recorded, not counted)")
        self.a_pause = self._act("⏸  Pause", self.toggle_pause, "F6", "Pause / resume")
        self.a_over = self._act("⤼  Step over", self.step_over, "F10",
                                "Step over: to the next step of this sequence (a call runs whole)")
        self.a_into = self._act("⤵  Step into", self.step_into, "F11",
                                "Step into: to the next step that runs, also inside a call")
        self.a_out = self._act("⤴  Step out", self.step_out, "Shift+F11",
                               "Step out: the rest of this sequence, then back to the caller")
        self.a_next = self._act("↷  Next step here", self.set_next_here, "Ctrl+Shift+F10",
                                "In pause: the run goes on from the selected step, nothing runs\n"
                                "(same sequence and block)")
        self.a_stop = self._act("⏹  Stop", self.stop_run, "Shift+F5",
                                "Stop: runs the Cleanup groups. Press again: abort without cleanup")
        self.a_bp = self._act("Breakpoint on/off", self.toggle_breakpoints, "F9")
        self.a_bp_clear = self._act("Clear all breakpoints", self.clear_breakpoints)
        m.addActions([self.a_run_flow, self.a_run_seq, self.a_run_sel])
        m.addSeparator()
        m.addActions([self.a_pause, self.a_over, self.a_into, self.a_out, self.a_next, self.a_stop])
        m.addSeparator()
        m.addActions([self.a_bp, self.a_bp_clear])

        sp = m.addMenu("Animation speed")
        sp.setToolTipsVisible(True)
        self.speed_group = QActionGroup(self)
        for label, idx in (("Slow", 1), ("Normal", 3), ("Fast", 5), ("Full speed", len(SPEEDS) - 1)):
            a = QAction(label, self, checkable=True)
            a.setData(idx)
            a.triggered.connect(lambda _=False, i=idx: self.set_speed(i))
            self.speed_group.addAction(a)
            sp.addAction(a)
        self.speed_idx = len(SPEEDS) - 1    # index in SPEEDS (ms between steps): full speed
        self._sync_speed_menu(self.speed_idx)

        m = mb.addMenu("View")
        m.addAction(self._act("Expand all", self.expand_all, "Ctrl+]"))
        m.addAction(self._act("Collapse all blocks", self.collapse_blocks, "Ctrl+["))
        m.addSeparator()
        self.a_diag = QAction("Diagnostics", self, checkable=True)
        self.a_diag.setShortcut(QKeySequence("Ctrl+Shift+D"))
        self.a_diag.setToolTip("TC trace, command console")
        self.a_diag.toggled.connect(self.set_diagnostics)
        m.addAction(self.a_diag)
        m.addSeparator()
        grp = QActionGroup(self)
        for name, label in (("dark", "Dark theme"), ("light", "Light theme")):
            a = QAction(label, self, checkable=True)
            a.setChecked(name == self.theme)
            a.triggered.connect(lambda _=False, n=name: self.set_theme(n))
            grp.addAction(a)
            m.addAction(a)

        tb = QToolBar("Run")
        tb.setMovable(False)
        tb.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.addToolBar(tb)
        self.a_run_flow.setIconText("▶ Run")
        self.a_run_seq.setIconText("▷ Sequence")
        self.a_pause.setIconText("⏸ Pause")
        self.a_over.setIconText("⤼ Step over")
        self.a_into.setIconText("⤵ Step into")
        self.a_out.setIconText("⤴ Step out")
        self.a_stop.setIconText("⏹ Stop")
        tb.addActions([self.a_run_flow, self.a_run_seq])
        tb.addSeparator()
        tb.addActions([self.a_pause, self.a_over, self.a_into, self.a_out, self.a_stop])
        self.diag_actions = []              # toolbar items of the Diagnostics view only
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        tb.addWidget(spacer)
        self.st_issues = QToolButton()
        self.st_issues.clicked.connect(self.show_issues)
        tb.addWidget(self.st_issues)

    # ------------------------------------------------------------------ layout
    def _build_ui(self):
        # ---- left: tabs Sequences | Steps
        self.left_tabs = QTabWidget()
        w = QWidget()
        lv = QVBoxLayout(w)
        lv.setContentsMargins(4, 4, 4, 4)
        self.seq_tree = QTreeWidget()
        self.seq_tree.setHeaderHidden(True)
        self.seq_tree.setIndentation(14)
        self.seq_tree.itemSelectionChanged.connect(self.on_seq_selected)
        self.seq_tree.itemChanged.connect(self.on_seq_renamed)
        self.seq_tree.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        self.seq_tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.seq_tree.customContextMenuRequested.connect(
            lambda pos: self.build_seq_menu(self.seq_tree.itemAt(pos)).exec(
                self.seq_tree.viewport().mapToGlobal(pos)))
        lv.addWidget(self.seq_tree)
        self.seq_tab = w
        self.left_tabs.addTab(w, "Sequences")

        w = QWidget()
        lv = QVBoxLayout(w)
        lv.setContentsMargins(4, 4, 4, 4)
        self.cat_filter = QLineEdit()
        self.cat_filter.setPlaceholderText("Search step…  (Enter inserts)")
        self.cat_filter.textChanged.connect(self.filter_catalog)
        self.cat_filter.returnPressed.connect(self.insert_from_filter)
        lv.addWidget(self.cat_filter)
        self.catalog = QTreeWidget()
        self.catalog.setHeaderHidden(True)
        self.catalog.setIndentation(12)
        self.catalog.itemDoubleClicked.connect(lambda it, _c: self.insert_from_catalog(it))
        self.catalog.itemSelectionChanged.connect(self.on_catalog_selected)
        lv.addWidget(self.catalog, 1)
        self.cat_help = QLabel()
        self.cat_help.setWordWrap(True)
        self.cat_help.setMinimumHeight(48)
        lv.addWidget(self.cat_help)
        self.b_insert = QPushButton("Insert after the selected step")
        self.b_insert.clicked.connect(lambda: self.insert_from_catalog(self.catalog.currentItem()))
        lv.addWidget(self.b_insert)
        self.steps_tab = w
        self.left_tabs.addTab(w, "Steps")

        # ---- center: sequence tree
        center = QWidget()
        cv = QVBoxLayout(center)
        cv.setContentsMargins(4, 4, 4, 0)
        hr = QHBoxLayout()
        self.header_buttons = []
        self.seq_header = QLabel()
        self.seq_header.setTextFormat(Qt.RichText)
        hr.addWidget(self.seq_header, 1)
        for text, tip, slot in (("⊞", "Expand all (Ctrl+])", self.expand_all),
                                ("⊟", "Collapse all blocks (Ctrl+[)", self.collapse_blocks)):
            b = QToolButton()
            b.setText(text)
            b.setToolTip(tip)
            b.setAutoRaise(True)
            b.clicked.connect(slot)
            hr.addWidget(b)
            self.header_buttons.append(b)
        cv.addLayout(hr)

        self.run_banner = QLabel()
        self.run_banner.setTextFormat(Qt.RichText)
        self.run_banner.setVisible(False)
        self.run_banner.mousePressEvent = self._banner_clicked
        cv.addWidget(self.run_banner)

        self.steps = StepTree()
        self.steps.setColumnCount(NCOL)
        self.steps.setHeaderLabels(["", "", "#", "Step", "Type", "Summary", "Value", "Status", "Time"])
        self.steps.headerItem().setToolTip(C_MODE, "Run mode: S Skip · P Force Pass · F Force Fail "
                                                   "(blank = Normal). Right-click › Run mode")
        self.steps.headerItem().setTextAlignment(C_TIME, Qt.AlignRight | Qt.AlignVCenter)
        self.steps.headerItem().setToolTip(C_TIME, "Execution time of the step (blocks and sub sequences: "
                                                   "total)")
        self.steps.setTreePosition(C_NAME)
        self.steps.setIndentation(18)
        self.steps.setUniformRowHeights(True)
        self.steps.setAlternatingRowColors(False)
        self.steps.setAnimated(False)
        self.steps.setExpandsOnDoubleClick(False)
        self.steps.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.steps.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.steps.setItemDelegateForColumn(C_BP, GutterDelegate(self.steps))
        self.steps.setup_columns([(C_BP, 28), (C_MODE, 22), (C_NUM, 40), (C_NAME, 270), (C_TYPE, 122),
                                  (C_VAL, 170), (C_STAT, 70), (C_TIME, 64)])
        self.steps.itemSelectionChanged.connect(self.on_step_selection)
        self.steps.itemClicked.connect(self.on_step_clicked)
        self.steps.itemDoubleClicked.connect(self.on_step_double)
        self.steps.itemChanged.connect(self.on_step_item_changed)
        self.steps.itemExpanded.connect(lambda it: self.on_expand(it, True))
        self.steps.itemCollapsed.connect(lambda it: self.on_expand(it, False))
        self.steps.setContextMenuPolicy(Qt.CustomContextMenu)
        self.steps.customContextMenuRequested.connect(self.steps_menu)
        for a in self.edit_actions + [self.a_bp]:
            self.steps.addAction(a)
        cv.addWidget(self.steps, 1)

        # ---- right: properties
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(4, 4, 4, 0)
        rv.addWidget(panel_title("Properties"))
        self.props_scroll = QScrollArea()
        self.props_scroll.setWidgetResizable(True)
        self.props_scroll.setFrameShape(QFrame.NoFrame)
        self.props_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        rv.addWidget(self.props_scroll, 1)

        top = QSplitter(Qt.Horizontal)
        top.addWidget(self.left_tabs)
        top.addWidget(center)
        top.addWidget(right)
        top.setSizes([250, 1010, 420])
        top.setStretchFactor(1, 1)

        # ---- left, during a run: the call stack in place of the Steps tab (see _run_tabs)
        w = QWidget()
        bv = QVBoxLayout(w)
        bv.setContentsMargins(4, 4, 4, 4)
        self.stack_list = QListWidget()
        self.stack_list.itemSelectionChanged.connect(self.on_stack_selected)
        self.stack_list.setToolTip("Click: show that sequence, its variables and where it is")
        bv.addWidget(self.stack_list)
        self.stack_tab = w
        self.left_tabs.insertTab(0, w, "Call stack")
        self.left_tabs.setTabVisible(0, False)
        self.watch_hit = ""                 # a break on End / Else: the stop is on the next row
        self.var_breaks = {}                # var key -> {"on": bool, "when": text} (see _var_key)
        self._vars_shown = {}               # var key -> value text when the run left the last pause

        # ---- bottom left: variables
        w = QWidget()
        bv = QVBoxLayout(w)
        bv.setContentsMargins(4, 4, 4, 4)
        hr = QHBoxLayout()
        self.vars_title = panel_title("Variables")
        hr.addWidget(self.vars_title)
        hr.addStretch()
        bv.addLayout(hr)
        self.vars = QTableWidget(0, 9)
        self.vars.setHorizontalHeaderLabels(["Scope", "Name", "Type", "Dir", "Value", "Last run", "Keep",
                                             "Break", "When"])
        self.vars.horizontalHeaderItem(4).setToolTip("During a run: red when changed since the run left the last pause")
        self.vars.horizontalHeaderItem(7).setToolTip(
            "Stop the run after the step that changed the variable (When empty), or when When\n"
            "becomes true. Checked after every step, also inside calls; not by the steps run with\n"
            "Ctrl+R, not by a value typed in a pause. Saved with the view choices (state/gui.json).")
        self.vars.horizontalHeaderItem(8).setToolTip(
            "Empty: break when the value changes · a comparison: break when it becomes true,\n"
            "e.g.  > 30   == 0   != Locals.last   <= BenchVars.limit")
        self.vars.horizontalHeaderItem(5).setToolTip(
            "Value at the end of the last execution of this sequence (Locals and Params only "
            "exist while the sequence runs)")
        self.vars.horizontalHeaderItem(6).setToolTip(
            "Keep between runs (FileVars and BenchVars): the next run starts from the value at the end\n"
            "of the last one. Saved automatically in state/kept_values.json, not in the sequence files.")
        self.vars.setColumnWidth(6, 44)
        self.vars.setColumnWidth(7, 48)
        self.vars.setColumnWidth(8, 110)
        self.vars.verticalHeader().setVisible(False)
        self.vars.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)
        self.vars.horizontalHeader().setSectionResizeMode(5, QHeaderView.Stretch)
        for c, wdt in [(0, 84), (1, 120), (2, 76), (3, 40)]:
            self.vars.setColumnWidth(c, wdt)
        self.vars.verticalHeader().setDefaultSectionSize(22)
        self.vars.setItemDelegateForColumn(2, ComboDelegate(list(VAR_TYPES), self.vars))
        self.vars.setItemDelegateForColumn(3, ComboDelegate(["in", "out"], self.vars))
        self.vars.itemChanged.connect(self.on_var_item_changed)
        self.vars.cellClicked.connect(self.on_vars_cell_clicked)
        self.vars.setContextMenuPolicy(Qt.CustomContextMenu)
        self.vars.customContextMenuRequested.connect(
            lambda pos: self.build_vars_menu(self.vars.rowAt(pos.y())).exec(self.vars.viewport().mapToGlobal(pos)))
        self.vars.setToolTip("Right-click: new variable, rename, type, delete…")
        self.vars.installEventFilter(self)
        bv.addWidget(self.vars)
        vars_w = w

        # ---- bottom right: secondary tabs
        self.side_tabs = QTabWidget()
        w = QWidget()
        bv = QVBoxLayout(w)
        bv.setContentsMargins(4, 4, 4, 4)
        self.output = QTextEdit()
        self.output.setReadOnly(True)
        self.output.setStyleSheet("font-family:Consolas; font-size:12px;")
        bv.addWidget(self.output)
        self.console = QLineEdit()
        self.console.setPlaceholderText("TestCore: BTAKE · IREAD pm1 POWER · IWRITE vsg OUTPUT OFF · IRAW sa *IDN? · BINFO · BRELEASE  ·  ? Locals.p + 1")
        self.console.setStyleSheet("font-family:Consolas;")
        self.console.returnPressed.connect(self.on_console)
        bv.addWidget(self.console)
        self.side_tabs.addTab(w, "Output")

        w = QWidget()
        bv = QVBoxLayout(w)
        bv.setContentsMargins(4, 4, 4, 4)
        self.results = QTableWidget(0, 10)
        self.results.setHorizontalHeaderLabels(["Run", "Serial", "Context", "Measurement", "Value",
                                                "Unit", "Limits", "Status", "Run mode", "Step"])
        self.results.setToolTip(f"Rows written to the results database: {db.DB_PATH}")
        self.results.verticalHeader().setVisible(False)
        self.results.verticalHeader().setDefaultSectionSize(21)
        self.results.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.results.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        bv.addWidget(self.results)
        b = QPushButton("Clear")
        b.clicked.connect(self.clear_results)
        bv.addWidget(b, 0, Qt.AlignRight)
        self.side_tabs.addTab(w, "Results")

        w = QWidget()
        bv = QVBoxLayout(w)
        bv.setContentsMargins(4, 4, 4, 4)
        self.messages = QTableWidget(0, 7)
        self.messages.setHorizontalHeaderLabels(["Run", "Time", "Level", "Run mode", "Step", "Context", "Text"])
        self.messages.setToolTip("Log steps, step errors, interactive actions, steps not executed "
                                 "(run mode). Also written to the results database.")
        self.messages.verticalHeader().setVisible(False)
        self.messages.verticalHeader().setDefaultSectionSize(21)
        self.messages.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.messages.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.messages.horizontalHeader().setStretchLastSection(True)
        bv.addWidget(self.messages)
        self.side_tabs.addTab(w, "Log")

        w = QWidget()
        bv = QVBoxLayout(w)
        bv.setContentsMargins(4, 4, 4, 4)
        self.bench_tree = QTreeWidget()
        self.bench_tree.setColumnCount(3)
        self.bench_tree.setHeaderLabels(["Instrument", "State / last value", "Driver"])
        self.bench_tree.setIndentation(12)
        self.bench_tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.bench_tree.customContextMenuRequested.connect(self.bench_menu)
        self.bench_tree.header().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        bv.addWidget(self.bench_tree)
        self.side_tabs.addTab(w, "Instruments")

        w = QWidget()
        bv = QVBoxLayout(w)
        bv.setContentsMargins(4, 4, 4, 4)
        hr = QHBoxLayout()
        self.tr_labels = QCheckBox("Labels")
        self.tr_labels.setChecked(True)
        self.tr_labels.setToolTip("Markers for loops, sub sequence calls, measures, DB")
        self.tr_resp = QCheckBox("RESP wire format")
        self.tr_resp.setToolTip("Show the exact bytes exchanged with TestCore")
        self.tr_filter = QLineEdit()
        self.tr_filter.setPlaceholderText("filter (e.g. pm1, IRAW, Ramp)")
        for cb in (self.tr_labels, self.tr_resp):
            cb.toggled.connect(lambda _=False: self.render_trace())
        self.tr_filter.textChanged.connect(lambda _: self.render_trace())
        b = QPushButton("Clear")
        b.clicked.connect(self.clear_trace)
        hr.addWidget(self.tr_labels)
        hr.addWidget(self.tr_resp)
        hr.addWidget(self.tr_filter, 1)
        hr.addWidget(b)
        bv.addLayout(hr)
        self.trace_view = QTextEdit()
        self.trace_view.setReadOnly(True)
        self.trace_view.setLineWrapMode(QTextEdit.NoWrap)
        self.trace_view.setStyleSheet("font-family:Consolas; font-size:12px;")
        bv.addWidget(self.trace_view)
        self.side_tabs.addTab(w, "TC trace")
        self.trace_tab = w
        self._trace_shown = 0

        bottom = QSplitter(Qt.Horizontal)
        bottom.addWidget(vars_w)
        bottom.addWidget(self.side_tabs)
        bottom.setSizes([830, 850])

        main = QSplitter(Qt.Vertical)
        main.addWidget(top)
        main.addWidget(bottom)
        main.setSizes([690, 270])
        main.setStretchFactor(0, 1)
        self.setCentralWidget(main)
        self.splitters = {"main": main, "top": top, "bottom": bottom}

        self.st_mode = QLabel()
        self.st_info = QLabel()
        self.statusBar().addWidget(self.st_mode)
        self.statusBar().addPermanentWidget(self.st_info)
        self.refresh_catalog()
        self.update_mode_ui()

    # ------------------------------------------------------------------ theme
    def set_theme(self, name):
        self.theme = name
        apply_theme(QApplication.instance(), name)
        self.render_log()
        self.render_trace()
        self.refresh_all()
        self.refresh_catalog()
        self.revalidate()
        self._results_shown = 0
        self.results.setRowCount(0)
        self.update_results()
        self._messages_shown = 0
        self.messages.setRowCount(0)
        self.update_messages()
        if self.mode != "idle":
            self.update_run_views(follow=False)

    # ------------------------------------------------------------------ model helpers
    @property
    def cur_file(self):
        return self.ws.client if self.cur[0] == "client" else self.ws.flow

    @property
    def cur_seq(self):
        return self.cur_file.seq(self.cur[1])

    def file_by_kind(self, kind):
        return self.ws.client if kind == "client" else self.ws.flow

    def kind_of(self, f):
        return "client" if f is self.ws.client else "flow"

    def selected_steps(self):
        out = []
        for it in self.steps.selectedItems():
            d = it.data(C_BP, STEP_ROLE)
            if d and d[0] == "step":
                out.append((d[1], d[2]))
        seq = self.cur_seq
        out.sort(key=lambda x: (GROUPS.index(x[0]), x[1]))
        return [(g, i, seq.groups[g][i]) for g, i in out if i < len(seq.groups[g])]

    def editable(self):
        return self.mode == "idle"

    @staticmethod
    def unit_range(steps, info, i):
        """A step's editing unit: block start/End → whole block, Else → its branch."""
        t = steps[i].type
        if t in BLOCK_START and i in info.end_of:
            return i, info.end_of[i]
        if t == "End" and i in info.start_of:
            return info.start_of[i], i
        if t == "Else" and i in info.if_of_else:
            return i, info.end_of[info.if_of_else[i]] - 1
        return i, i

    def selected_units(self):
        """{group: sorted list of indices} with blocks expanded to whole units."""
        res = defaultdict(set)
        seq = self.cur_seq
        infos = {g: analyze_blocks(seq.groups[g]) for g in GROUPS}
        for g, i, _ in self.selected_steps():
            a, b = self.unit_range(seq.groups[g], infos[g], i)
            res[g].update(range(a, b + 1))
        return {g: sorted(v) for g, v in res.items()}

    # ------------------------------------------------------------------ undo / commit
    def commit(self, refresh_steps=False):
        j = self.ws.to_json()
        if j != self.undo_stack[-1]:
            self.undo_stack.append(j)
            self.redo_stack.clear()
        if refresh_steps:
            self.refresh_steps()
        self.revalidate()
        self.update_mode_ui()

    def restore(self, j):
        sel = [s.id for _, _, s in self.selected_steps()]
        self.ws = Workspace.from_json(j)
        state.load(self.ws)                 # kept values live in state/kept_values.json, not in the files
        self.engine.ws = self.ws
        if self.cur_seq is None:
            self.cur = ("client", self.ws.client.sequences[0].name)
        self.refresh_all(select_ids=sel)
        self.revalidate()
        self.update_mode_ui()

    def undo(self):
        if self.editable() and len(self.undo_stack) > 1:
            self.redo_stack.append(self.undo_stack.pop())
            self.restore(self.undo_stack[-1])

    def redo(self):
        if self.editable() and self.redo_stack:
            j = self.redo_stack.pop()
            self.undo_stack.append(j)
            self.restore(j)

    # ------------------------------------------------------------------ refresh
    def refresh_all(self, select_ids=None):
        self.refresh_seq_tree()
        self.refresh_steps(select_ids)
        self.refresh_bench()
        self.refresh_vars()
        self.refresh_props()
        self.update_stack()

    def _mark(self, key):
        """The sign of the unsaved changes, next to the name of the file."""
        return " *" if key in self.modified else ""

    def _tree_title(self, kind):
        return (("Flow · " if kind == "flow" else "Test sequence file · ")
                + self.file_by_kind(kind).name + self._mark(kind))

    def _show_title(self):
        seq, name = self.cur_seq, self.cur_file.name + self._mark(self.cur[0])
        self.titlebar.set_title(f"{name} › {seq.name}")
        self.seq_header.setText(
            f"<span style='font-size:15px'><b>{esc(name)} › {esc(seq.name)}</b></span>"
            f"&nbsp;&nbsp;<span style='color:{T['dim']}'>{esc(seq.description)}</span>"
            + (f"<br><span style='font-family:Consolas;color:{T['cat']['call']}'>{esc(signature(seq))}</span>"
               if seq.params else ""))
        self.a_save_as.setEnabled(self.editable() and self.cur[0] == "client")

    def refresh_marks(self):
        """Which files have unsaved changes, and the * wherever their name is shown."""
        self.modified = [k for k in FILE_KEYS if self._file_json(k) != self._saved[k]]
        building, self._building = self._building, True
        for i in range(self.seq_tree.topLevelItemCount()):
            top = self.seq_tree.topLevelItem(i)
            top.setText(0, self._tree_title(top.data(0, STEP_ROLE)[1]))
        for r, (sc, v) in enumerate(getattr(self, "var_rows", [])):
            if sc is None and self.vars.item(r, 0) is not None:
                self.vars.item(r, 0).setText(self._var_header_text(v))
        self._building = building
        if self.cur_seq is not None:
            self._show_title()
        self.a_save_all.setEnabled(self.editable() and bool(self.modified))
        info = self.engine.run_info
        self.st_info.setText(f"UUT {info['serial']} · run #{info['id']}" if info and not self.editable() else
                             f"{self.ws.client.name}{self._mark('client')} · flow {self.ws.flow.name}"
                             f"{self._mark('flow')} · bench {self.ws.bench.name}{self._mark('bench')}")

    def refresh_seq_tree(self):
        self._building = True
        self.seq_tree.clear()
        for f in self.ws.files():
            kind = self.kind_of(f)
            top = QTreeWidgetItem([self._tree_title(kind)])
            fnt = top.font(0)
            fnt.setBold(True)
            top.setFont(0, fnt)
            top.setData(0, STEP_ROLE, ("file", kind))
            top.setFlags(Qt.ItemIsEnabled)
            self.seq_tree.addTopLevelItem(top)
            for s in f.sequences:
                note = ""
                if kind == "flow" and s.name == f.entry:
                    note = "  ▶ entry"
                elif kind == "flow" and s.name in HOOKS:
                    note = "  (overridden)" if self.ws.client.seq(s.name) else "  (default)"
                elif kind == "client" and s.name in HOOKS:
                    note = "  ⤷ hook"
                it = QTreeWidgetItem([s.name + note])
                it.setData(0, STEP_ROLE, ("seq", kind, s.name))
                it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsEditable)
                if note == "  (overridden)":
                    it.setForeground(0, brush("faint"))
                top.addChild(it)
                if (kind, s.name) == self.cur:
                    it.setSelected(True)
            top.setExpanded(True)
        self._building = False

    def _grp_key(self, g):
        return f"grp:{self.cur[0]}:{self.cur[1]}:{g}"

    def refresh_steps(self, select_ids=None):
        seq = self.cur_seq
        if select_ids is None:
            select_ids = [s.id for _, _, s in self.selected_steps()] if self.item_by_id else []
        self._building = True
        self.steps.clear()
        self.item_by_id = {}
        self._hl = []
        self._show_title()
        bold = QFont()
        bold.setBold(True)
        mono = QFont("Consolas", 9)
        expand_later = []
        self.steps.brackets = {}
        for g in GROUPS:
            steps = seq.groups[g]
            head = QTreeWidgetItem([""] * NCOL)
            head.setText(C_NAME, g.upper())
            head.setText(C_SUM, f"{len(steps)} step" + ("" if len(steps) == 1 else "s"))
            head.setData(C_BP, STEP_ROLE, ("group", g))
            head.setFont(C_NAME, bold)
            head.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            for c in range(NCOL):
                head.setBackground(c, brush("group_bg"))
            head.setForeground(C_NAME, brush(T["groups"][g]))
            head.setForeground(C_SUM, brush("dim"))
            self.steps.addTopLevelItem(head)
            if self._grp_key(g) not in self.collapsed:
                expand_later.append(head)
            info = analyze_blocks(steps)
            stack = []      # [(item, block_start_index)]

            def parent():
                return stack[-1][0] if stack else head
            for i, s in enumerate(steps):
                t = s.type
                if t == "Else" and i in info.if_of_else:
                    while stack and stack[-1][1] != info.if_of_else[i]:
                        stack.pop()
                    if stack:
                        stack.pop()
                    it = self._make_step_item(parent(), g, i, s, mono)
                    stack.append((it, info.if_of_else[i]))
                elif t == "End" and i in info.start_of:
                    while stack and stack[-1][1] != info.start_of[i]:
                        stack.pop()
                    if stack:
                        stack.pop()
                    it = self._make_step_item(parent(), g, i, s, mono)
                else:
                    it = self._make_step_item(parent(), g, i, s, mono)
                    if t in BLOCK_START and i in info.end_of:
                        stack.append((it, i))
                if s.id in select_ids:
                    it.setSelected(True)
            # mark blocks that contain breakpoints (shown when collapsed)
            for i, s in enumerate(steps):
                if s.type in BLOCK_START or s.type == "Else":
                    a, b = self.unit_range(steps, info, i)
                    if any(x.breakpoint for x in steps[a + 1:b + 1]):
                        self.item_by_id[s.id].setData(C_BP, INNER_BP_ROLE, True)
            # bracket lines: block start ┌ … ├ Else … └ End
            for i, end in info.end_of.items():
                it = self.item_by_id[steps[i].id]
                slot, p = 0, it.parent()
                while p is not None:
                    slot += 1
                    p = p.parent()
                br = self.steps.brackets
                br.setdefault(steps[i].id, []).append((slot, "start"))
                for j in range(i + 1, end):
                    kind = "else" if info.if_of_else.get(j) == i else "through"
                    br.setdefault(steps[j].id, []).append((slot, kind))
                br.setdefault(steps[end].id, []).append((slot, "end"))
        for head in expand_later:
            head.setExpanded(True)
        for sid, it in self.item_by_id.items():
            if it.childCount() and sid not in self.collapsed:
                it.setExpanded(True)
        for sid, it in self.item_by_id.items():
            self._update_collapsed_text(it)
        self._building = False
        self._mark_issues()
        if self.mode != "idle":
            self.refresh_marks()
            self.update_highlight()

    def _make_step_item(self, parent, g, i, s, mono):
        spec = STEP_TYPES.get(s.type, {"cat": "misc"})
        it = QTreeWidgetItem(["", "", "", s.name, f"{GLYPH.get(s.type, '?')} {s.type}",
                              self.step_summary(s), "", ""])
        it.setData(C_BP, STEP_ROLE, ("step", g, i))
        it.setData(C_NAME, STEP_ROLE, s.id)
        it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsEditable)
        it.setForeground(C_TYPE, brush(T["cat"][spec["cat"]]))
        it.setFont(C_SUM, mono)
        it.setFont(C_VAL, mono)
        it.setToolTip(C_SUM, self.step_summary(s))
        self._paint_step_flags(it, s)
        self._set_result(it, self.engine.step_result.get(s.id))
        self._set_time(it, self.engine.step_time.get(s.id))
        parent.addChild(it)
        self.item_by_id[s.id] = it
        return it

    @staticmethod
    def fmt_time(sec):
        if sec is None:
            return ""
        if sec < 0.01:
            return f"{sec * 1e3:.1f} ms"
        if sec < 1:
            return f"{sec * 1e3:.0f} ms"
        if sec < 60:
            return f"{sec:.2f} s"
        return f"{int(sec // 60)}:{sec % 60:04.1f}"

    def _set_time(self, it, sec):
        txt = self.fmt_time(sec)
        if it.text(C_TIME) != txt:
            it.setText(C_TIME, txt)
            it.setTextAlignment(C_TIME, Qt.AlignRight | Qt.AlignVCenter)
            it.setForeground(C_TIME, brush("dim"))

    def _set_result(self, it, res):
        """Fill the Value / Status columns from an engine (value, status) result."""
        value, status = res if res else ("", "")
        if it.text(C_VAL) != value:
            it.setText(C_VAL, value)
            it.setToolTip(C_VAL, value)
        if it.text(C_STAT) != status:
            it.setText(C_STAT, status)
            key, bold = STATUS_STYLE.get(status, ("dim", False))
            it.setForeground(C_STAT, brush(key))
            f = QFont(it.font(C_STAT))
            f.setBold(bold)
            it.setFont(C_STAT, f)
            it.setForeground(C_VAL, brush("fail" if status in ("FAIL", "Error") else
                                          "running" if status == "Running" else "text"))

    def step_summary(self, s):
        return summary(s, called_params(self.ws, self.cur_file, s))

    def _paint_step_flags(self, it, s):
        it.setData(C_BP, BP_ROLE, (2 if s.bp_cond.strip() else 1) if s.breakpoint else 0)
        it.setToolTip(C_BP, f"Breakpoint: {bp_text(s)}\nClick: on/off (F9)" if s.breakpoint
                      else "Click: breakpoint (F9)")
        mark, color = MODE_MARK.get(s.run_mode, ("", "dim"))
        off = s.run_mode != "Normal"              # the step will not be executed
        it.setText(C_MODE, mark)
        it.setToolTip(C_MODE, f"Run mode: {s.run_mode}" if off else "")
        it.setTextAlignment(C_MODE, Qt.AlignCenter)
        it.setForeground(C_MODE, brush(color))
        fm = QFont(it.font(C_MODE))
        fm.setBold(off)
        it.setFont(C_MODE, fm)
        note = s.type == "Comment"
        for c in (C_NAME, C_TYPE, C_SUM):
            f = QFont("Consolas", 9) if c == C_SUM else QFont(it.font(c))
            f.setItalic(off or note)
            f.setStrikeOut(False)
            it.setFont(c, f)
            if c != C_TYPE:
                it.setForeground(c, brush("comment" if note else "disabled" if off else
                                          ("text" if c == C_NAME else "dim")))
        self._paint_row_bg(it, s)

    def _row_bg(self, s, current=0):
        if current == 1:
            return brush("current")
        if current == 2:
            return brush("caller")
        if s.breakpoint:
            return brush("bp_row")
        return QBrush()

    def _paint_row_bg(self, it, s, current=0):
        bg = self._row_bg(s, current)
        for c in range(NCOL):
            if c == C_NUM and self.issue_by_step.get(s.id):
                continue
            it.setBackground(c, bg)

    def _update_collapsed_text(self, it):
        d = it.data(C_BP, STEP_ROLE)
        if not d or d[0] != "step":
            return
        s = self.cur_seq.groups[d[1]][d[2]]
        text = self.step_summary(s)
        if it.childCount() and not it.isExpanded():
            n = self._count_desc(it)
            text = f"{text}   ⋯ {n} steps"
        it.setText(C_SUM, text)

    def _count_desc(self, it):
        n = 0
        for k in range(it.childCount()):
            c = it.child(k)
            n += 1 + self._count_desc(c)
        return n

    def on_expand(self, it, expanded):
        if self._building:
            return
        key = self._key_of(it)
        if key is None:
            return
        if expanded:
            self.collapsed.discard(key)
        else:
            self.collapsed.add(key)
        self._building = True
        self._update_collapsed_text(it)
        self._building = False

    def expand_all(self):
        self.collapsed = {k for k in self.collapsed if not k.startswith(f"grp:{self.cur[0]}:{self.cur[1]}:")}
        for s in [s for _, s in self.cur_seq.all_steps()]:
            self.collapsed.discard(s.id)
        self.refresh_steps()

    def collapse_blocks(self):
        for _, s in self.cur_seq.all_steps():
            if s.type in BLOCK_START or s.type == "Else":
                self.collapsed.add(s.id)
        self.refresh_steps()

    def touch_step(self, s):
        it = self.item_by_id.get(s.id)
        if it is None:
            return
        self._building = True
        it.setText(C_NAME, s.name)
        it.setToolTip(C_SUM, self.step_summary(s))
        self._update_collapsed_text(it)
        self._paint_step_flags(it, s)
        self._building = False

    def _mark_issues(self):
        self._building = True
        seq = self.cur_seq
        for g in GROUPS:
            for i, s in enumerate(seq.groups[g]):
                it = self.item_by_id.get(s.id)
                if not it:
                    continue
                errs = self.issue_by_step.get(s.id, [])
                it.setText(C_NUM, ("⚠" if errs else "") + str(i + 1))
                if errs:
                    it.setBackground(C_NUM, brush("err_bg"))
                it.setForeground(C_NUM, brush("err_fg" if errs else "faint"))
                it.setToolTip(C_NUM, "\n".join(e.message for e in errs))
        self._building = False

    # ---- Diagnostics view (TC trace, console)
    def set_diagnostics(self, on):
        on = bool(on)
        self.diagnostics = on
        if hasattr(self, "a_diag") and self.a_diag.isChecked() != on:
            self.a_diag.setChecked(on)
            return
        if not hasattr(self, "trace_tab"):
            return
        self.side_tabs.setTabVisible(self.side_tabs.indexOf(self.trace_tab), on)
        self.console.setVisible(on)
        for a in self.diag_actions:
            a.setVisible(on)

    def set_speed(self, idx):
        """Animation speed (Run › Animation speed): index in SPEEDS, ms between steps."""
        self.speed_idx = idx
        self.timer.setInterval(SPEEDS[idx])
        self._sync_speed_menu(idx)

    def _sync_speed_menu(self, v):
        for a in self.speed_group.actions():
            a.setChecked(a.data() == v)

    # ---- user Python modules
    def _py_update(self, refill=True):
        """Refresh the Python step in place: Function list, function card, inputs/outputs read
        from the .py file, Open/Create. Choosing another function pre-fills the bindings."""
        py = getattr(self, "_py", None)
        if not py or "io" not in py:
            return
        try:
            step, fc, card, ob = py["step"], py["function"], py["sig"], py["open"]
            mod = step.props.get("module", "")
            try:
                funcs = pymod.functions(mod)
            except pymod.ModuleError:
                funcs = {}
            if refill and not fc.view().isVisible():
                cur = step.props.get("function", "")
                fc.blockSignals(True)
                fc.clear()
                fc.addItems(list(funcs))
                fc.setCurrentText(cur)
                fc.blockSignals(False)
            fn = step.props.get("function", "")
            info = pymod.try_describe(mod, fn) if fn in funcs else None
            key = f"{mod}.{fn}"
            if info is not None and key != py.get("fn"):
                # remember the bindings of the previous function: switching back restores them
                mem = self._py_memory
                if py.get("fn"):
                    mem[(step.id, py["fn"])] = (copy.deepcopy(step.props.get("inputs") or {}),
                                                copy.deepcopy(step.props.get("outputs") or {}))
                if (step.id, key) in mem:
                    ins, outs = mem[(step.id, key)]
                    step.props["inputs"], step.props["outputs"] = copy.deepcopy(ins), copy.deepcopy(outs)
                    self.touch_step(step)
                else:
                    self._py_prefill(step, info, py["names"])
                py["fn"] = key
            card.setText(esc(info.summary) if info and info.summary else
                         "<i>no description (add a docstring)</i>" if info else "")
            card.setToolTip(self._func_card_html(info) if info else "")
            card.setVisible(info is not None)
            self._py_io(py, info)
            ob.setText("Open ↗" if os.path.exists(pymod.path_of(mod or "_")) else "Create ↗")
            py["check"]("module", py["module"])
            py["check"]("function", fc)
        except RuntimeError:        # panel already rebuilt
            self._py = None

    def _func_card_html(self, info):
        src = f"{info.module}.py" + (f", line {info.line}" if info.line else "")
        h = (f"<div style='font-size:13px'><b>{esc(info.name)}</b>"
             f"&nbsp;&nbsp;<span style='color:{T['faint']}'>{esc(src)}</span></div>")
        if info.summary:
            h += f"<div style='margin-top:3px'>{esc(info.summary)}</div>"
        else:
            h += (f"<div style='margin-top:3px; color:{T['faint']}'>No description: add a docstring "
                  f"to the function (see Args: / Returns:).</div>")
        if info.details:
            h += f"<div style='margin-top:4px; color:{T['dim']}'>{esc(info.details)}</div>"
        return h

    @staticmethod
    def _same_name_var(names, name):
        for sc in ("Locals", "Params", "FileVars", "BenchVars"):
            if name in names.get(sc, {}):
                return f"{sc}.{name}"
        return ""

    def _py_prefill(self, step, info, names):
        """Bindings for a newly chosen function: keep what still matches, then bind by name."""
        old_in = python_inputs(step, info)
        old_out = step.props.get("outputs") or {}
        new_in, new_out = {}, {}
        for p in info.inputs:
            v = old_in.get(p.name) or self._same_name_var(names, p.name)
            if v:
                new_in[p.name] = v
        for o in info.outputs:
            v = old_out.get(o.name) or (self._same_name_var(names, o.name) if o.name != "return" else "")
            if v:
                new_out[o.name] = v
        step.props["inputs"], step.props["outputs"] = new_in, new_out
        self.touch_step(step)

    def _py_io(self, py, info):
        """Rows for the function's inputs and outputs, with types and descriptions from the file."""
        step, io, names = py["step"], py["io"], py["names"]
        lay = io.layout()
        while lay.count():
            it = lay.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
            elif it.layout():
                sub = it.layout()
                while sub.count():
                    w2 = sub.takeAt(0).widget()
                    if w2:
                        w2.deleteLater()
        if info is None:
            lay.addWidget(QLabel(f"<span style='color:{T['dim']}'>choose a function</span>"))
            return
        f, seq = self.cur_file, self.cur_seq
        mono = QFont("Consolas", 9)
        binding = python_inputs(step, info)

        def head(text, tip):
            lab = QLabel(f"<b>{text}</b>")
            lab.setStyleSheet(f"color:{T['dim']}; padding-top:4px;")
            lab.setToolTip(tip)
            lay.addWidget(lab)


        def errs(kind):
            return step_field_error(self.ws, f, seq, step, "inputs" if kind == "py_inputs" else "outputs",
                                    kind, names)

        def row(p, out):
            key = "outputs" if out else "inputs"
            cur = (step.props.get("outputs") or {}).get(p.name, "") if out else binding.get(p.name, "")
            w = QComboBox()
            w.setEditable(True)
            if out:
                w.addItems([""] + [c for c in py["var_cands"]])
                w.setCurrentText(cur)
                w.lineEdit().setFont(mono)
                w.lineEdit().setPlaceholderText("(not stored)")
            else:
                le = ExprEdit(cur, py["cands"])
                w.setLineEdit(le)
                w.setCompleter(None)
                same, other = [], []
                for c in py["var_cands"]:
                    sc, _, n = c.partition(".")
                    var = names.get(sc, {}).get(n)
                    (same if var is not None and p.type and var.type == p.type else other).append(c)
                w.addItems([""] + same + other)
                w.setCurrentText(cur)
                le.setPlaceholderText("required" if p.required else f"default: {p.default!r}")
            w.setObjectName(f"py_{key}_{p.name}")

            def on(t, pn=p.name, ww=w, o=out):
                if o:
                    m = step.props.setdefault("outputs", {})
                else:
                    m = step.props.setdefault("inputs", {})
                if t.strip():
                    m[pn] = t.strip()
                else:
                    m.pop(pn, None)
                self.touch_step(step)
                e = errs("py_outputs" if o else "py_inputs")
                set_err(ww, e if e and (e.startswith(pn + ":") or f"'{pn}'" in e) else None)
            w.currentTextChanged.connect(on)
            w.lineEdit().editingFinished.connect(self.commit)
            w.activated.connect(lambda _=0: self.commit())
            set_tip(w, p.description)
            e = errs("py_outputs" if out else "py_inputs")
            set_err(w, e if e and (e.startswith(p.name + ":") or f"'{p.name}'" in e) else None)
            arrow = "→" if out else "←"   # data flow: input ← value, output → variable
            typ = f" <span style='color:{T['dim']}'>{p.type}</span>" if p.type else ""
            lab = QLabel(f"<span style='font-family:Consolas'><b>{esc(p.name)}</b></span>{typ} {arrow}")
            lab.setMinimumWidth(120)
            lab.setToolTip(p.description or "(no description in the docstring)")
            h = QHBoxLayout()
            h.addWidget(lab)
            h.addWidget(w, 1)
            lay.addLayout(h)

        if info.inputs:
            head("Inputs", "Parameters of the function, read from the .py file. "
                           "Empty = the function's default.")
            for p in info.inputs:
                row(p, False)
        else:
            lay.addWidget(QLabel(f"<span style='color:{T['dim']}'>no inputs</span>"))
        if info.outputs:
            head("Outputs", "Keys of the returned dict (or 'return' for a plain value), read from the "
                            ".py file. Empty = not stored.")
            for o in info.outputs:
                row(o, True)
        else:
            lay.addWidget(QLabel(f"<span style='color:{T['dim']}'>returns nothing</span>"))
        stale = [k for k in binding if k not in {p.name for p in info.inputs}] if not info.varargs else []
        stale += [k for k in (step.props.get("outputs") or {}) if k not in {o.name for o in info.outputs}]
        if stale:
            h = QHBoxLayout()
            lab = QLabel(f"<span style='color:{T['err_fg']}'>not in the function any more: "
                         f"{esc(', '.join(stale))}</span>")
            lab.setWordWrap(True)
            b = QPushButton("Remove")

            def rm():
                ins = python_inputs(step, info)
                step.props["inputs"] = {k: v for k, v in ins.items() if k not in stale}
                step.props["outputs"] = {k: v for k, v in (step.props.get("outputs") or {}).items()
                                         if k not in stale}
                self.touch_step(step)
                self.commit()
                QTimer.singleShot(0, self.refresh_props)
            b.clicked.connect(rm)
            h.addWidget(lab, 1)
            h.addWidget(b)
            lay.addLayout(h)
        hb = QHBoxLayout()
        hb.addStretch(1)
        bb = QPushButton("Bind by name")
        bb.setToolTip("Bind empty inputs/outputs to variables with the same name")

        def bind():
            for p in info.inputs:
                if not binding.get(p.name):
                    v = self._same_name_var(names, p.name)
                    if v:
                        binding[p.name] = v
            step.props["inputs"] = binding
            outs = step.props.setdefault("outputs", {})
            for o in info.outputs:
                if not outs.get(o.name) and o.name != "return":
                    v = self._same_name_var(names, o.name)
                    if v:
                        outs[o.name] = v
            self.touch_step(step)
            self.commit()
            QTimer.singleShot(0, self.refresh_props)
        bb.clicked.connect(bind)
        hb.addWidget(bb)
        lay.addLayout(hb)

    # ---- code fields: Check button
    def _code_box(self, w, step, key):
        box = QWidget()
        box.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        v = QVBoxLayout(box)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(2)
        v.addWidget(w)
        h = QHBoxLayout()
        res = QLabel()
        res.setObjectName("CheckResult")
        res.setWordWrap(True)
        res.setTextInteractionFlags(Qt.TextSelectableByMouse)
        b = QToolButton()
        b.setObjectName(f"check_{key}")
        b.setText("✓ Check")
        b.setToolTip("Check syntax and names, then evaluate with the initial values of the variables\n"
                     "(with the current values when paused)")
        b.clicked.connect(lambda _=0: self.check_code(w.toPlainText(), res))
        h.addStretch(1)
        h.addWidget(b)
        v.addLayout(h)
        v.addWidget(res)
        res.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
        res.hide()
        w.textChanged.connect(res.hide)
        return box

    @staticmethod
    def _set_check(res, html_text):
        # word-wrapped label in a form row: size it from the editor width (the layout's
        # height-for-width estimate leaves a large gap)
        res.setText(html_text)
        res.show()
        w = res.parentWidget().width() if res.parentWidget() else 300
        res.setFixedHeight(res.heightForWidth(max(w, 120)) + 2)

    def check_code(self, text, res):
        seq, f = self.cur_seq, self.cur_file
        names = scope_names(self.ws, seq)
        err = validate_expr(text, names)
        res.show()
        if err:
            self._set_check(res, f"<span style='color:{T['fail']}'>✗ {esc(err)}</span>")
            return False
        frame = None
        if self.mode == "paused":
            fr = self._frame_for_view()
            if fr is not None and fr.seq is seq:
                frame = fr
        where = "current values" if frame is not None else "initial values"
        try:
            val, used = self.engine.preview(text, seq, f, frame)
        except Exception as e:
            self._set_check(res, f"<span style='color:{T['ok']}'>✓ syntax and names OK</span><br>"
                        f"<span style='color:{T['log']['warn']}'>with the {where}: "
                        f"{esc(type(e).__name__)}: {esc(str(e))}</span>")
            return True
        uses = ", ".join(f"{k} = {format_value(x)}" for k, x in used.items())
        self._set_check(res, f"<span style='color:{T['ok']}'>✓ valid</span>"
                    f"<span style='color:{T['dim']}'> · with the {where}"
                    + (f": {esc(uses)}" if uses else "") + "</span><br>"
                    f"→ <b>{esc(format_value(val))}</b> <span style='color:{T['dim']}'>"
                    f"({type(val).__name__})</span>")
        return True

    def _watch_modules(self):
        d = pymod.MODULES_DIR
        if os.path.isdir(d):
            paths = [d] + [pymod.path_of(m) for m in pymod.list_modules()]
            new = [p for p in paths if p not in self.mod_watch.files() + self.mod_watch.directories()]
            if new:
                self.mod_watch.addPaths(new)

    def _modules_changed(self):
        # editors often replace the file: re-add it, then re-check the Python steps
        self._watch_modules()
        if self.mode == "idle":
            self.revalidate()
            self._py_update()

    def open_module(self, name):
        name = (name or "").strip()
        if not re.fullmatch(r"[A-Za-z_]\w*", name):
            self.log(f"Invalid module name '{name}'", "warn")
            return
        p = pymod.path_of(name)
        if not os.path.exists(p):
            os.makedirs(pymod.MODULES_DIR, exist_ok=True)
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(f'# {name}: user functions for TCSeq Python steps.\n\n\n'
                         f'def example(x):\n    # Return x + 1 (output key: return)\n'
                         f'    return x + 1\n')
            self.log(f"Created module {p}", "info")
            self._watch_modules()
            self.revalidate()
            QTimer.singleShot(0, self.refresh_props)
        self.opened_files.append(p)
        if not AUTO:
            QDesktopServices.openUrl(QUrl.fromLocalFile(p))

    def revalidate(self):
        self.issues = validate_workspace(self.ws)
        self.issue_by_step = defaultdict(list)
        for iss in self.issues:
            if iss.step_id:
                self.issue_by_step[iss.step_id].append(iss)
        self._mark_issues()
        n = len(self.issues)
        self.st_issues.setText(f"⚠ {n} errors" if n else "✓ valid")
        self.st_issues.setToolTip("Show validation errors (Ctrl+B)")
        self.st_issues.setStyleSheet(f"color:{T['fail'] if n else T['ok']}; font-weight:600;")

    # ------------------------------------------------------------------ step catalog (Steps tab)
    def refresh_catalog(self):
        self.catalog.clear()
        flow = self.cur_file.kind == "flow"
        for title, types in STEP_CATALOG:
            top = QTreeWidgetItem([title])
            f = top.font(0)
            f.setBold(True)
            top.setFont(0, f)
            top.setForeground(0, brush("dim"))
            top.setFlags(Qt.ItemIsEnabled)
            self.catalog.addTopLevelItem(top)
            for t in types:
                it = QTreeWidgetItem([f"{GLYPH[t]}  {t}"])
                it.setData(0, STEP_ROLE, t)
                allowed = flow or not STEP_TYPES[t].get("flow_only")
                it.setForeground(0, brush(T["cat"][STEP_TYPES[t]["cat"]] if allowed else "faint"))
                it.setToolTip(0, TYPE_HELP.get(t, "") + ("" if allowed else "\n(flow only)"))
                if not allowed:
                    it.setFlags(Qt.ItemIsEnabled)
                top.addChild(it)
            top.setExpanded(True)
        self.filter_catalog(self.cat_filter.text())

    def filter_catalog(self, text):
        text = text.strip().lower()
        for i in range(self.catalog.topLevelItemCount()):
            top = self.catalog.topLevelItem(i)
            vis = 0
            for k in range(top.childCount()):
                c = top.child(k)
                show = not text or text in c.data(0, STEP_ROLE).lower()
                c.setHidden(not show)
                vis += show
            top.setHidden(vis == 0)

    def on_catalog_selected(self):
        it = self.catalog.currentItem()
        t = it.data(0, STEP_ROLE) if it else None
        self.cat_help.setText(f"<b>{esc(t)}</b><br><span style='color:{T['dim']}'>"
                              f"{esc(TYPE_HELP.get(t, ''))}</span>" if t else
                              f"<span style='color:{T['dim']}'>Double-click or Enter to insert "
                              f"after the selected step of the sequence.</span>")

    def insert_from_catalog(self, it):
        if it is None:
            return
        t = it.data(0, STEP_ROLE)
        if t:
            self.insert_step(t)

    def insert_from_filter(self):
        for i in range(self.catalog.topLevelItemCount()):
            top = self.catalog.topLevelItem(i)
            for k in range(top.childCount()):
                c = top.child(k)
                if not c.isHidden() and c.flags() & Qt.ItemIsSelectable:
                    self.insert_step(c.data(0, STEP_ROLE))
                    self.cat_filter.clear()
                    return

    def focus_step_catalog(self):
        self.left_tabs.setCurrentWidget(self.steps_tab)
        self.cat_filter.setFocus()
        self.cat_filter.selectAll()

    # ------------------------------------------------------------------ bench panel
    # State of each instrument as TestCore gives it (OK, FAULT with the reason; "—" before the
    # connection). The values are the last ones this TCSeq read or wrote: TCSeq does not poll.
    def _inst_state(self, name):
        if not self.link.connected:
            return "—", ""
        return self.engine.inst_state.get(name, ("not on TC", ""))

    def refresh_bench(self):
        """The instruments, collapsed; the ones the user expanded stay so when the list is rebuilt."""
        tops = [self.bench_tree.topLevelItem(i) for i in range(self.bench_tree.topLevelItemCount())]
        expanded = {it.text(0) for it in tops if it.isExpanded()}
        self.bench_tree.clear()
        bold = QFont()
        bold.setBold(True)
        for name, inst in self.ws.bench.instruments.items():
            it = QTreeWidgetItem([name, "", os.path.basename(inst["driver"])])
            it.setToolTip(2, inst["driver"] + "".join(f"  {k}={v}" for k, v in
                                                       (inst.get("options") or {}).items()))
            it.setFont(0, bold)
            for r in inst["resources"]:
                it.addChild(QTreeWidgetItem([r, "", ""]))
            self.bench_tree.addTopLevelItem(it)
            it.setExpanded(name in expanded)
        self.update_bench_values()

    def update_bench_values(self):
        seen = self.engine.seen
        for i in range(self.bench_tree.topLevelItemCount()):
            it = self.bench_tree.topLevelItem(i)
            name = it.text(0)
            st, reason = self._inst_state(name)
            it.setText(1, f"{st} ({reason})" if reason else st)
            it.setToolTip(1, reason)
            it.setForeground(1, brush(self._state_color(st)))
            for j in range(it.childCount()):
                c = it.child(j)
                c.setText(1, format_value(seen.get(name, {}).get(c.text(0), "")))

    def bench_menu(self, pos):
        it = self.bench_tree.itemAt(pos)
        if it and not it.parent():
            self.build_bench_menu(it.text(0)).exec(self.bench_tree.viewport().mapToGlobal(pos))

    def build_bench_menu(self, name):
        """Right click on an instrument: Reconnect, the way out of FAULT. It reopens the connection
        of that instrument and nothing else: a reset is another thing (the flow does it)."""
        m = QMenu(self)
        a = m.addAction(f"Reconnect {name}", lambda: self.reconnect(name))
        a.setEnabled(self._inst_state(name)[0] == "FAULT" and self.mode in ("idle", "paused"))
        return m

    def reconnect(self, name):
        """IRECONNECT. TestCore wants the bench taken: outside a run TCSeq takes it and keeps it
        until the end of the next run, because BRELEASE resets every instrument."""
        e = self.engine

        def job():
            lines = [f"IRECONNECT {name}"] if e.holding else ["BTAKE", f"IRECONNECT {name}"]
            res = []
            for line in lines:
                res.append((line, str(e.console(line))))
                if not e.holding:               # the bench is of another program
                    break
            return res, len(lines) == 2 and e.holding

        def done(res, err):
            if err is not None:
                self._engine_crashed(err)
                return
            lines, taken = res
            for line, out in lines:
                if line != "BTAKE" or out.startswith("-"):
                    self.log(f"{line}: {out}", "error" if out.startswith("-") else "info")
            if taken:
                self.log("The bench stays taken by TCSeq until the end of the next run "
                         "(releasing it now would reset every instrument)", "info")
            self.refresh_tc()
            self.update_trace()
        self.worker.submit(job, done, f"reconnect {name}")

    @staticmethod
    def _state_color(st):
        return {"OK": "ok", "—": "dim"}.get(st, "fail")

    # --- TestCore link ------------------------------------------------------------------------
    def connect_tc(self):
        """Startup: TestCore must answer (TCSeq starts it if nothing answers on its port). In the
        worker: starting TestCore takes seconds, the window is already usable."""
        def done(_, err):
            if isinstance(err, TcError):
                self.log(f"[TC] {err}", "error")
                self.log("[TC] the run will try again; the console too", "warn")
            elif err is not None:
                self._engine_crashed(err)
            self.refresh_tc()
            self.refresh_bench()
        self.worker.submit(self.engine.connect, done, "connect to TestCore")

    def refresh_tc(self):
        """Instrument states from BINFO (only outside a run: see Engine.refresh_state)."""
        if not self.link.connected or self.mode == "running":
            if not self.worker.executing:
                self.update_bench_values()
            return

        def done(doc, err):
            if isinstance(err, TcError):
                self.log(f"[TC] {err}", "error")
                return
            if err is not None:
                self._engine_crashed(err)
                return
            owner = doc.get("owner")
            if owner and not self.engine.holding:
                self.log(f"[TC] the bench is in use by {owner.get('name') or 'session ' + str(owner['session'])}"
                         f" since {time.strftime('%H:%M:%S', time.localtime(owner['since']))}", "warn")
            self.update_bench_values()
        self.worker.submit(self.engine.refresh_state, done, "BINFO")

    def idle_events(self):
        """When the engine is not advancing (idle or paused) the events of TestCore still
        arrive (a guard that trips, an instrument in FAULT, the bench taken by another
        program): they go to the log, the bench panel and TC.tripped."""
        self._reports_done()
        if self.mode == "running" or self.worker.busy:
            return
        if self.engine.drain_events():
            self.update_bench_values()
            self.update_trace()

    def run_report(self):
        """The report script of the bench, in its own process, on the run just finished. The
        GUI does not wait: idle_events picks up its end and writes its output in the log."""
        script = (self.ws.bench.report or "").strip()
        rec = self.engine.recorder
        if not script or rec is None:
            return
        path = script if os.path.isabs(script) else os.path.join(TCSEQ_ROOT, script)
        rid = self.engine.run_id
        os.makedirs(self.logs_dir, exist_ok=True)
        out_path = os.path.join(self.logs_dir, f"report_run{rid}.out")
        out = open(out_path, "w", encoding="utf-8")
        try:
            proc = subprocess.Popen(
                [sys.executable, path, "--db", rec.path, "--run", str(rid), "--out", self.logs_dir],
                cwd=TCSEQ_ROOT, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                creationflags=0x08000000 if os.name == "nt" else 0)          # no console window
        except OSError as e:
            self.log(f"Report script {script}: {e}", "error")
            return
        finally:
            out.close()
        self.reports.append((proc, rid, out_path, script))
        self.log(f"Report script {os.path.basename(path)} started on run #{rid}", "db")

    def _reports_done(self):
        for item in list(self.reports):
            proc, rid, out_path, script = item
            if proc.poll() is None:
                continue
            self.reports.remove(item)
            try:
                with open(out_path, encoding="utf-8", errors="replace") as fh:
                    lines = [l.rstrip() for l in fh if l.strip()]
            except OSError:
                lines = []
            ok = proc.returncode == 0
            self.log(f"Report script of run #{rid}: " + ("done" if ok else f"exit code {proc.returncode}"),
                     "db" if ok else "error")
            for l in lines[-20:]:
                self.log(f"  {l}", "info" if ok else "error")

    def closeEvent(self, ev):
        if not self._may_discard("Close"):
            ev.ignore()
            return
        gui_prefs.save(self.view_prefs())
        self.engine.python.stop()           # a function in progress does not outlive the window
        self.worker.stop()
        self.link.close()
        super().closeEvent(ev)

    # ------------------------------------------------------------------ view preferences
    def view_prefs(self):
        """The view choices of the user, saved in gui_prefs.PATH when the window closes."""
        h = self.steps.header()
        return {"theme": self.theme,
                "last_file": self.paths["client"],
                "speed": self.speed_idx,
                "diagnostics": self.diagnostics,
                "geometry": bytes(self.saveGeometry().toHex()).decode(),
                "splitters": {k: sp.sizes() for k, sp in self.splitters.items()},
                "tabs": {"left": "steps" if self.left_tabs.currentWidget() is self.steps_tab else "sequences",
                         "bottom": self.side_tabs.currentIndex()},
                "step_columns": [h.sectionSize(c) for c in range(NCOL)],
                "vars_collapsed": sorted(getattr(self, "_vars_collapsed", set())),
                "var_breaks": [{"scope": k[0], "file": k[1], "seq": k[2], "name": k[3], **b}
                               for k, b in self.var_breaks.items()],
                "exec_open": self._exec_open}

    def apply_view_prefs(self, p):
        """Apply what view_prefs saved. What is missing or does not fit stays as it is. The theme
        and the window geometry are applied by main(), before the window is shown."""
        sp = p.get("speed")
        if isinstance(sp, int) and not isinstance(sp, bool) and 0 <= sp < len(SPEEDS):
            self.set_speed(sp)
        if isinstance(p.get("diagnostics"), bool):
            self.set_diagnostics(p["diagnostics"])
        splitters = p.get("splitters")
        for k, sizes in (splitters.items() if isinstance(splitters, dict) else ()):
            spl = self.splitters.get(k)
            if spl is not None and isinstance(sizes, list) and len(sizes) == spl.count() \
                    and all(isinstance(x, int) and x >= 0 for x in sizes):
                spl.setSizes(sizes)
        tabs = p.get("tabs") if isinstance(p.get("tabs"), dict) else {}
        left = {"sequences": self.seq_tab, "steps": self.steps_tab}.get(tabs.get("left"))
        if left is not None:
            self.left_tabs.setCurrentWidget(left)
        i = tabs.get("bottom")
        if isinstance(i, int) and 0 <= i < self.side_tabs.count() and self.side_tabs.isTabVisible(i):
            self.side_tabs.setCurrentIndex(i)
        cols = p.get("step_columns")
        if isinstance(cols, list) and len(cols) == NCOL and all(isinstance(x, int) and x > 0 for x in cols):
            h = self.steps.header()
            self.steps._fitting = True
            try:
                for c, wdt in enumerate(cols):
                    if c not in self.steps.FIXED_COLS and c != self.steps.FILL_COL:
                        h.resizeSection(c, wdt)
            finally:
                self.steps._fitting = False
            self.steps.fit_columns()
        vc = p.get("vars_collapsed")
        if isinstance(vc, list):
            self._vars_collapsed = {k for k in vc if k in dict(self.VAR_SECTIONS)}
            self.refresh_vars()
        if isinstance(p.get("exec_open"), bool):
            self._exec_open = p["exec_open"]
            self.refresh_props()
        vb = p.get("var_breaks")
        if isinstance(vb, list):
            self.var_breaks = {}
            for d in vb:
                if isinstance(d, dict) and d.get("scope") in SCOPES and isinstance(d.get("name"), str) \
                        and isinstance(d.get("on"), bool) and isinstance(d.get("when"), str) \
                        and all(d.get(k) is None or isinstance(d.get(k), str) for k in ("file", "seq")):
                    self.var_breaks[(d["scope"], d.get("file"), d.get("seq"), d["name"])] = \
                        {"on": d["on"], "when": d["when"]}
            self.refresh_vars()

    # ------------------------------------------------------------------ variables panel
    def _frame_for_view(self):
        frames = self.engine.frames
        if not frames:
            return None
        if self.view_frame is not None and self.view_frame < len(frames):
            return frames[self.view_frame]
        return frames[-1]

    VAR_SECTIONS = (("seq", "Sequence"), ("file", "FileVars"), ("bench", "BenchVars"))

    def _var_section_title(self, key):
        seq, f = self.cur_seq, self.cur_file
        return {"seq": f"Sequence · {seq.name}",
                "file": f"FileVars · {f.name}{self._mark(self.cur[0])}",
                "bench": f"BenchVars · {self.ws.bench.name}{self._mark('bench')}"}[key]

    def _var_header_text(self, key):
        seq = self.cur_seq
        n = {"seq": seq and len(seq.params) + len(seq.locals), "file": len(self.cur_file.globals),
             "bench": len(self.ws.bench.variables)}[key] if seq else 0
        return (("▸ " if key in self._vars_collapsed else "▾ ")
                + (self._var_section_title(key) if seq else "") + ("" if n else "   — none"))

    def refresh_vars(self):
        """One section per level, each with a header row (click: collapse / expand). A header row
        is (None, section key) in var_rows; a variable row is (scope, Variable)."""
        seq, f = self.cur_seq, self.cur_file
        collapsed = getattr(self, "_vars_collapsed", set())
        self._vars_collapsed = collapsed
        content = {"seq": [("Params", v) for v in seq.params] + [("Locals", v) for v in seq.locals],
                   "file": [("FileVars", v) for v in f.globals],
                   "bench": [("BenchVars", v) for v in self.ws.bench.variables]}
        rows = []
        for key, _ in self.VAR_SECTIONS:
            rows.append((None, key))
            rows += content[key]
        self.var_rows = rows
        self._building = True
        self.vars.clearSpans()
        self.vars.setRowCount(len(rows))
        live = self.mode != "idle"
        frame = self._frame_for_view() if live else None
        if frame is not None and (frame.seq.name != seq.name or frame.file is not f):
            frame = None
        self.vars_title.setText(f"Variables · {seq.name}" +
                                ("  — LIVE" if frame is not None else "  — initial values"))
        mono = QFont("Consolas", 9)
        section = None
        for r, (sc, v) in enumerate(rows):
            if sc is None:                               # section header
                section = v
                h = QTableWidgetItem(self._var_header_text(v))
                h.setFlags(Qt.ItemIsEnabled)
                hf = QFont(h.font())
                hf.setBold(True)
                h.setFont(hf)
                h.setBackground(brush("group_bg"))
                h.setForeground(brush("group_fg"))
                h.setToolTip("Click to collapse / expand · right-click: new variable")
                self.vars.setItem(r, 0, h)
                for c in range(1, 9):
                    self.vars.setItem(r, c, QTableWidgetItem(""))
                self.vars.setSpan(r, 0, 1, 9)
                self.vars.setRowHidden(r, False)
                continue
            self.vars.setRowHidden(r, section in collapsed)
            a = QTableWidgetItem(sc)
            a.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            a.setBackground(brush(T["scope"][sc]))
            n = QTableWidgetItem(v.name)
            n.setFont(mono)
            if live:
                n.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            ti = QTableWidgetItem(v.type)
            ti.setToolTip("Double-click to change the type")
            if live:
                ti.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                ti.setForeground(brush("faint"))
            d = QTableWidgetItem(v.direction if sc == "Params" else "")
            if sc != "Params" or live:
                d.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            if sc == "Params":
                d.setForeground(brush("out" if v.direction == "out" else "text"))
            val = self.engine._store(frame, sc).get(v.name, "") if frame is not None else start_value(v)
            vi = QTableWidgetItem(format_value(val))
            vi.setFont(mono)
            if frame is None and v.persistent and v.kept is not None:
                fk = QFont(mono)
                fk.setItalic(True)
                vi.setFont(fk)
                vi.setToolTip(f"Kept from the last run; declared value: {format_value(v.value)}\n"
                              "Edit to restart from a new value · right-click › Forget kept value")
            if live and not (self.mode == "paused" and frame is not None):
                vi.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            if frame is not None:
                key = self._var_key(sc, v.name, frame.file.name, frame.seq.name)
                vi.setForeground(brush(T["fail"] if self._var_red(key, vi.text()) else "live"))
            last = self._last_run_value(seq, f, sc, v)
            li = QTableWidgetItem("" if last is _NONE else format_value(last))
            li.setFont(mono)
            li.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            li.setForeground(brush("dim"))
            ki = QTableWidgetItem("")
            if sc in ("FileVars", "BenchVars"):
                ki.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable |
                            (Qt.ItemIsUserCheckable if not live else Qt.NoItemFlags))
                ki.setCheckState(Qt.Checked if v.persistent else Qt.Unchecked)
            else:
                ki.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            b = self.var_breaks.get(self._var_key(sc, v.name), {"on": False, "when": ""})
            bi = QTableWidgetItem("")
            bi.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
            bi.setCheckState(Qt.Checked if b["on"] else Qt.Unchecked)
            wi = QTableWidgetItem(b["when"])
            wi.setFont(mono)
            wi.setToolTip("Empty: break on change · a comparison: break when it becomes true (> 30, == 0)")
            if not b["on"]:
                wi.setForeground(brush("dim"))
            for c, item in enumerate((a, n, ti, d, vi, li, ki, bi, wi)):
                self.vars.setItem(r, c, item)
        self._building = False

    def _last_run_value(self, seq, f, sc, v):
        e = self.engine
        if not e.has_run:
            return _NONE
        if sc in ("Params", "Locals"):
            return e.last_values.get((f.name, seq.name), {}).get(sc, {}).get(v.name, _NONE)
        if sc == "FileVars":
            return e.file_globals.get(f.name, {}).get(v.name, _NONE)
        return e.bench_vars.get(v.name, _NONE)

    def update_var_values(self):
        frame = self._frame_for_view()
        if frame is None or frame.seq.name != self.cur_seq.name or frame.file is not self.cur_file:
            return
        self._building = True
        for r, (sc, v) in enumerate(self.var_rows):
            it = self.vars.item(r, 4)
            if it and sc is not None:
                it.setText(format_value(self.engine._store(frame, sc).get(v.name, "")))
                key = self._var_key(sc, v.name, frame.file.name, frame.seq.name)
                it.setForeground(brush(T["fail"] if self._var_red(key, it.text()) else "live"))
        self._building = False

    def on_var_item_changed(self, item):
        if self._building:
            return
        r, c = item.row(), item.column()
        sc, v = self.var_rows[r]
        if sc is None:
            return
        if c == 1:
            new = item.text().strip()
            lst = self._var_list(sc)
            if not re.fullmatch(r"[A-Za-z_]\w*", new) or any(x.name == new and x is not v for x in lst):
                self.log(f"Name '{new}' is invalid or already used in {sc}", "warn")
                self.refresh_vars()
                return
            old = v.name
            v.name = new
            rename_variable(self.ws, self.cur_seq, sc, old, new)
            self.log(f"Renamed {sc}.{old} → {sc}.{new} (references updated)", "info")
            self.commit(refresh_steps=True)
            self.refresh_props()
        elif c == 2:
            if item.text() in VAR_TYPES and item.text() != v.type:
                v.type = item.text()
                try:
                    v.value = coerce(v.type, v.value)
                except Exception:
                    v.value = default_value(v.type)
                self.commit()
                self.refresh_vars()
        elif c == 3:
            if item.text() in ("in", "out") and item.text() != v.direction:
                v.direction = item.text()
                self.commit()
                self.refresh_props()
            self.refresh_vars()
        elif c == 6:
            on = item.checkState() == Qt.Checked
            if sc in ("FileVars", "BenchVars") and on != v.persistent:
                v.persistent = on
                if not on and v.kept is not None:
                    v.kept = None
                    self._save_state()
                self.log(f"{sc}.{v.name}: " + ("kept between runs" if on else
                                                "not kept: starts from its value at every run"), "info")
                self.commit()
        elif c == 7:
            b = self.var_breaks.get(self._var_key(sc, v.name), {"when": ""})
            self.set_var_break(sc, v.name, item.checkState() == Qt.Checked, b["when"])
        elif c == 8:
            b = self.var_breaks.get(self._var_key(sc, v.name), {"on": False})
            when = item.text().strip()
            self.set_var_break(sc, v.name, b["on"] or bool(when), when)
        elif c == 4:
            try:
                val = parse_value_text(v.type, item.text())
            except Exception as e:
                self.log(f"Invalid value for {sc}.{v.name} ({v.type}): {e}", "warn")
                self.refresh_vars()
                return
            if self.mode == "paused":
                frame = self._frame_for_view()
                self.engine._store(frame, sc)[v.name] = coerce(v.type, val)
                self.log(f"[debug] {sc}.{v.name} = {format_value(val)}", "warn")
            else:
                v.value = val
                if v.kept is not None:               # a new start value replaces the kept one
                    v.kept = None
                    self._save_state()
                self.commit()
                self.refresh_vars()

    def _save_state(self):
        try:
            state.save(self.ws)
        except OSError as e:
            self.log(f"Kept values not saved: {e}", "error")

    def forget_kept(self, v):
        v.kept = None
        self._save_state()
        self.log(f"{v.name}: kept value forgotten, the next run starts from {format_value(v.value)}", "info")
        self.refresh_vars()

    def on_vars_cell_clicked(self, r, c):
        if 0 <= r < len(self.var_rows) and self.var_rows[r][0] is None:
            key = self.var_rows[r][1]
            self._vars_collapsed ^= {key}
            self.refresh_vars()

    def _var_list(self, sc):
        if sc in ("Params", "Locals"):
            return self.cur_seq.var_list(sc)
        if sc == "FileVars":
            return self.cur_file.globals
        return self.ws.bench.variables

    # ---- Variables: context menu and keys (Del, F2) — no buttons
    def eventFilter(self, obj, e):
        if obj is getattr(self, "vars", None) and e.type() in (e.Type.ShortcutOverride, e.Type.KeyPress):
            key = e.key()
            if key in (Qt.Key_Delete, Qt.Key_F2) and self.vars.state() != QAbstractItemView.EditingState:
                if e.type() == e.Type.ShortcutOverride:
                    e.accept()          # the window's Del/F2 act on steps: not while here
                    return True
                if key == Qt.Key_Delete:
                    self.delete_variable()
                else:
                    self.rename_variable_row(self.vars.currentRow())
                return True
        return super().eventFilter(obj, e)

    def build_vars_menu(self, row):
        m = QMenu(self)
        m.setObjectName("vars_menu")
        edit = self.editable()
        new = m.addMenu("New variable")
        new.setObjectName("vars_new")
        new.setEnabled(edit)
        for label, sc, d in (("Params · input", "Params", "in"), ("Params · output", "Params", "out"),
                             ("Locals", "Locals", "in"), ("FileVars", "FileVars", "in"), ("BenchVars", "BenchVars", "in")):
            new.addAction(label, lambda sc=sc, d=d: self.add_variable(sc, d))
        if row is None or row < 0 or row >= len(getattr(self, "var_rows", [])) or self.var_rows[row][0] is None:
            return m
        self.vars.selectRow(row)
        sc, v = self.var_rows[row]
        m.addSeparator()
        hdr = m.addAction(f"{sc}.{v.name}")
        hdr.setEnabled(False)
        a = m.addAction("Rename\tF2", lambda: self.rename_variable_row(row))
        a.setEnabled(edit)
        tm = m.addMenu("Type")
        tm.setEnabled(edit)
        for t in VAR_TYPES:
            a = tm.addAction(t, lambda t=t: self._set_var_item(row, 2, t))
            a.setCheckable(True)
            a.setChecked(t == v.type)
        if sc == "Params":
            dm = m.addMenu("Direction")
            dm.setEnabled(edit)
            for d in ("in", "out"):
                a = dm.addAction(d, lambda d=d: self._set_var_item(row, 3, d))
                a.setCheckable(True)
                a.setChecked(d == v.direction)
        if sc in ("FileVars", "BenchVars"):
            a = m.addAction("Keep between runs",
                            lambda: self.vars.item(row, 6).setCheckState(
                                Qt.Unchecked if v.persistent else Qt.Checked))
            a.setCheckable(True)
            a.setChecked(v.persistent)
            a.setEnabled(edit)
            if v.persistent and v.kept is not None:
                a = m.addAction(f"Forget kept value ({format_value(v.kept)})", lambda: self.forget_kept(v))
                a.setObjectName("forget_kept")
                a.setEnabled(edit)
        m.addAction("Copy reference", lambda: QApplication.clipboard().setText(f"{sc}.{v.name}"))
        b = self.var_breaks.get(self._var_key(sc, v.name), {"on": False, "when": ""})
        a = m.addAction("Break" + (f" when {b['when']}" if b["when"] else " on change"),
                        lambda: self.set_var_break(sc, v.name, not b["on"], b["when"]))
        a.setCheckable(True)
        a.setChecked(b["on"])
        m.addSeparator()
        a = m.addAction("Delete\tDel", self.delete_variable)
        a.setEnabled(edit)
        return m

    def _set_var_item(self, row, col, text):
        it = self.vars.item(row, col)
        if it is not None:
            it.setText(text)            # → on_var_item_changed (validation, commit, refresh)

    def rename_variable_row(self, row):
        if not self.editable() or row is None or row < 0 or row >= self.vars.rowCount()                 or self.var_rows[row][0] is None:
            return
        self.vars.setCurrentCell(row, 1)
        self.vars.editItem(self.vars.item(row, 1))

    def add_variable(self, sc, direction="in"):
        if not self.editable():
            return
        lst = self._var_list(sc)
        n = 1
        while any(x.name == f"var{n}" for x in lst):
            n += 1
        lst.append(Variable(sc, f"var{n}", "Number", 0.0, direction if sc == "Params" else "in"))
        self.commit()
        self.refresh_vars()
        r = [i for i, (s, v) in enumerate(self.var_rows) if v is lst[-1]][0]
        self.vars.setCurrentCell(r, 1)
        self.vars.editItem(self.vars.item(r, 1))

    def delete_variable(self):
        if not self.editable():
            return
        r = self.vars.currentRow()
        if r < 0 or self.var_rows[r][0] is None:
            return
        sc, v = self.var_rows[r]
        self._var_list(sc).remove(v)
        self.log(f"Deleted {sc}.{v.name}: remaining references are flagged by validation", "warn")
        self.commit()
        self.refresh_vars()
        var_rows = [i for i, (x, _) in enumerate(self.var_rows) if x is not None]
        if var_rows:                         # stay on a variable, not on a section header
            near = min(var_rows, key=lambda i: (abs(i - r), i > r))
            self.vars.setCurrentCell(near, self.vars.currentColumn() if self.vars.currentColumn() >= 0 else 1)
        self.refresh_props()

    # ------------------------------------------------------------------ sequences
    def on_seq_selected(self):
        if self._building:
            return
        items = self.seq_tree.selectedItems()
        if not items:
            return
        d = items[0].data(0, STEP_ROLE)
        if d and d[0] == "seq" and (d[1], d[2]) != self.cur:
            self.cur = (d[1], d[2])
            self.refresh_steps(select_ids=[])
            self.refresh_vars()
            self.refresh_props()
            self.refresh_catalog()
            if self.mode != "idle":
                self.update_highlight()

    def on_seq_renamed(self, item, col):
        if self._building:
            return
        d = item.data(0, STEP_ROLE)
        if not d or d[0] != "seq":
            return
        f = self.file_by_kind(d[1])
        seq = f.seq(d[2])
        new = item.text(0).split("  ")[0].strip()
        if not self.editable() or not re.fullmatch(r"[A-Za-z_]\w*", new) or f.seq(new):
            QTimer.singleShot(0, self.refresh_seq_tree)
            return
        old = seq.name
        seq.name = new
        for s2 in f.sequences:
            for _, st in s2.all_steps():
                if st.type == "Sub Sequence" and st.props.get("sequence") == old:
                    st.props["sequence"] = new
        if f.kind == "flow" and f.entry == old:
            f.entry = new
        if self.cur == (d[1], old):
            self.cur = (d[1], new)
        self.log(f"Sequence {old} → {new} (calls updated)", "info")
        self.commit()
        QTimer.singleShot(0, self.refresh_all)

    def build_seq_menu(self, item):
        """Right click on the Sequences panel: New sequence (in the file clicked), Rename, Delete."""
        m = QMenu(self)
        m.setObjectName("seq_menu")
        edit = self.editable()
        d = item.data(0, STEP_ROLE) if item is not None else None
        kind = d[1] if d else self.cur[0]
        on_seq = bool(d) and d[0] == "seq"
        if on_seq and (d[1], d[2]) != self.cur:
            self.seq_tree.setCurrentItem(item)          # the menu acts on the sequence clicked
        a = m.addAction("New sequence", lambda: self.add_sequence(kind))
        a.setEnabled(edit)
        if on_seq:
            a = m.addAction("Rename\tF2", lambda: self.seq_tree.editItem(item, 0))
            a.setEnabled(edit)
            a = m.addAction("Delete", self.delete_sequence)
            a.setEnabled(edit and len(self.file_by_kind(kind).sequences) > 1)
        return m

    def add_sequence(self, kind=None):
        if not self.editable():
            return
        f = self.file_by_kind(kind) if kind else self.cur_file
        n = 1
        while f.seq(f"Sequence{n}"):
            n += 1
        f.sequences.append(Sequence(f"Sequence{n}", "New sequence"))
        self.cur = (self.kind_of(f), f"Sequence{n}")
        self.commit()
        self.refresh_all()

    def delete_sequence(self):
        if not self.editable():
            return
        f, seq = self.cur_file, self.cur_seq
        if len(f.sequences) <= 1:
            return
        if QMessageBox.question(self, "Delete sequence", f"Delete {seq.name}?") != QMessageBox.Yes:
            return
        f.sequences.remove(seq)
        self.cur = (self.cur[0], f.sequences[0].name)
        self.commit()
        self.refresh_all()

    # ------------------------------------------------------------------ steps editing
    def on_step_selection(self):
        if not self._building:
            self.refresh_props()

    def on_step_clicked(self, item, col):
        d = item.data(C_BP, STEP_ROLE)
        if not d or d[0] != "step":
            return
        s = self.cur_seq.groups[d[1]][d[2]]
        if col == C_BP:
            self._set_bp([s], not s.breakpoint)

    def _set_bp(self, steps, value):
        for s in steps:
            s.breakpoint = value
        if self.editable():
            self.commit()
        # refresh to update "breakpoint inside" markers on collapsed blocks
        self.refresh_steps()
        if self.mode != "idle":
            self.refresh_marks()
            self.update_highlight()

    def toggle_breakpoints(self):
        sel = [s for _, _, s in self.selected_steps()]
        if sel:
            self._set_bp(sel, not all(s.breakpoint for s in sel))

    def clear_breakpoints(self):
        steps = [s for f in self.ws.files() for q in f.sequences for _, s in q.all_steps()]
        self._set_bp(steps, False)

    def on_step_double(self, item, col):
        d = item.data(C_BP, STEP_ROLE)
        if not d or d[0] != "step" or not self.editable():
            if d and d[0] == "group" or (d and item.childCount()):
                item.setExpanded(not item.isExpanded())
            return
        if col == C_NAME:
            self.steps.editItem(item, C_NAME)
        elif col in (C_TYPE, C_SUM, C_VAL, C_STAT):
            if self._first_field is not None:
                self._first_field.setFocus()
                if isinstance(self._first_field, QLineEdit):
                    self._first_field.selectAll()

    def rename_current(self):
        it = self.steps.currentItem()
        if it and self.editable() and it.data(C_BP, STEP_ROLE)[0] == "step":
            self.steps.editItem(it, C_NAME)

    def on_step_item_changed(self, item, col):
        if self._building or col != C_NAME:
            return
        d = item.data(C_BP, STEP_ROLE)
        if not d or d[0] != "step":
            return
        s = self.cur_seq.groups[d[1]][d[2]]
        if item.text(C_NAME) != s.name:
            s.name = item.text(C_NAME).strip() or s.type
            self.commit()
            self.refresh_props()

    def _insert_pos(self):
        seq = self.cur_seq
        sel = self.selected_steps()
        if sel:
            g, i, s = sel[-1]
            steps = seq.groups[g]
            info = analyze_blocks(steps)
            it = self.item_by_id.get(s.id)
            inside = it is not None and (it.isExpanded() or it.childCount() == 0)  # empty block: go inside
            if s.type in BLOCK_START and i in info.end_of:
                return g, (i + 1 if inside else info.end_of[i] + 1)
            if s.type == "Else" and i in info.if_of_else:
                end = info.end_of[info.if_of_else[i]]
                return g, (i + 1 if inside else end + 1)
            return g, i + 1
        it = self.steps.currentItem()
        if it:
            d = it.data(C_BP, STEP_ROLE)
            if d and d[0] == "group":
                self.collapsed.discard(self._grp_key(d[1]))
                return d[1], len(seq.groups[d[1]])
        return "Main", len(seq.groups["Main"])

    def insert_step(self, stype):
        if not self.editable():
            return
        if STEP_TYPES[stype].get("flow_only") and self.cur_file.kind != "flow":
            self.log(f"{stype} can only be used in the flow", "warn")
            return
        g, pos = self._insert_pos()
        s = Step.make(stype)
        if "instrument" in s.props:
            first = next(iter(self.ws.bench.instruments))
            s.props["instrument"] = first
            if "resource" in s.props:
                s.props["resource"] = self.ws.bench.instruments[first]["resources"][0]
        new = [s] + ([Step.make("End")] if stype in BLOCK_START else [])
        self.cur_seq.groups[g][pos:pos] = new
        self.collapsed.discard(self._grp_key(g))
        self.commit()
        self.refresh_steps(select_ids=[s.id])
        self.reveal(self.item_by_id[s.id])
        self.steps.setCurrentItem(self.item_by_id[s.id])
        self.refresh_props()
        if self._first_field is not None:
            self._first_field.setFocus()

    def _key_of(self, it):
        d = it.data(C_BP, STEP_ROLE)
        if not d:
            return None
        return self._grp_key(d[1]) if d[0] == "group" else self.cur_seq.groups[d[1]][d[2]].id

    def reveal(self, it):
        p = it.parent()
        while p is not None:
            if not p.isExpanded():
                self.collapsed.discard(self._key_of(p))
                p.setExpanded(True)
                self._update_collapsed_text(p)
            p = p.parent()
        self.steps.scrollToItem(it)

    def delete_steps(self):
        if not self.editable():
            return
        units = self.selected_units()
        if not units:
            return
        for g, idx in units.items():
            for i in reversed(idx):
                del self.cur_seq.groups[g][i]
        self.commit(refresh_steps=True)
        self.refresh_props()

    def _unit_steps(self):
        out = []
        for g, idx in self.selected_units().items():
            out.extend(self.cur_seq.groups[g][i] for i in idx)
        return out

    def duplicate_steps(self):
        if not self.editable():
            return
        units = self.selected_units()
        if len(units) != 1:
            return
        g, idx = next(iter(units.items()))
        clones = []
        for i in idx:
            c = Step.from_dict(copy.deepcopy(self.cur_seq.groups[g][i].to_dict()))
            c.id = Step.make("Log").id
            c.breakpoint, c.bp_cond = False, ""
            clones.append(c)
        self.cur_seq.groups[g][idx[-1] + 1:idx[-1] + 1] = clones
        self.commit()
        self.refresh_steps(select_ids=[clones[0].id])
        self.refresh_props()

    def cut_steps(self):
        if self.editable() and self.selected_steps():
            self.copy_steps()
            self.delete_steps()

    def copy_steps(self):
        self.clipboard = [copy.deepcopy(s.to_dict()) for s in self._unit_steps()]
        self.log(f"{len(self.clipboard)} steps copied", "info")

    def paste_steps(self):
        if not self.editable() or not self.clipboard:
            return
        g, pos = self._insert_pos()
        new = []
        for d in self.clipboard:
            c = Step.from_dict(copy.deepcopy(d))
            c.id = Step.make("Log").id
            new.append(c)
        self.cur_seq.groups[g][pos:pos] = new
        self.commit()
        self.refresh_steps(select_ids=[new[0].id])
        self.refresh_props()

    def move_steps(self, delta):
        """Move the selected unit past the neighbouring unit (whole blocks move together)."""
        if not self.editable():
            return
        units = self.selected_units()
        if len(units) != 1:
            return
        g, idx = next(iter(units.items()))
        steps = self.cur_seq.groups[g]
        a, b = idx[0], idx[-1]
        if idx != list(range(a, b + 1)) or steps[a].type == "Else":
            self.log("Move: select contiguous steps or blocks (an Else cannot be moved alone)", "warn")
            return
        info = analyze_blocks(steps)
        block = steps[a:b + 1]
        if delta < 0:
            if a == 0:
                return
            k = a - 1
            na = info.start_of[k] if steps[k].type == "End" and k in info.start_of else k
            del steps[a:b + 1]
            steps[na:na] = block
        else:
            if b == len(steps) - 1:
                return
            k = b + 1
            nb = info.end_of[k] if steps[k].type in BLOCK_START and k in info.end_of else k
            del steps[a:b + 1]
            ins = nb - len(block) + 1
            steps[ins:ins] = block
        self.commit()
        self.refresh_steps(select_ids=[block[0].id])
        self.reveal(self.item_by_id[block[0].id])

    def set_run_mode(self, mode, steps=None):
        """Run mode of the selected steps; steps that do not allow it (flow steps and Force) keep theirs."""
        if not self.editable():
            return
        for s in (steps if steps is not None else [x for _, _, x in self.selected_steps()]):
            if mode in run_modes_for(s.type) and s.run_mode != mode:
                s.run_mode = mode
                self.touch_step(s)
        self.commit()
        self.refresh_props()

    def toggle_skip(self):
        """Ctrl+E: Skip ↔ Normal on the selection."""
        sel = [x for _, _, x in self.selected_steps() if "Skip" in run_modes_for(x.type)]
        if sel:
            self.set_run_mode("Normal" if all(x.run_mode == "Skip" for x in sel) else "Skip", sel)

    def build_run_mode_menu(self, parent, sel):
        rm = parent.addMenu("Run mode")
        rm.setObjectName("run_mode_menu")
        steps = [x for _, _, x in sel]
        rm.setEnabled(self.editable() and bool(steps))
        cur = {x.run_mode for x in steps}
        for mode in RUN_MODES:
            mark = MODE_MARK.get(mode, ("", ""))[0]
            a = rm.addAction(f"{mode}" + (f"\t{mark}" if mark else ""), lambda m_=mode: self.set_run_mode(m_))
            a.setCheckable(True)
            a.setChecked(cur == {mode})
            a.setEnabled(any(mode in run_modes_for(x.type) for x in steps))
        rm.addSeparator()
        rm.addAction("Skip on/off\tCtrl+E", self.toggle_skip)
        return rm

    def steps_menu(self, pos):
        m = self.build_steps_menu()
        m.exec(self.steps.viewport().mapToGlobal(pos))

    def build_steps_menu(self):
        """Context menu of the step tree: the frequent actions on top, the rest in sub menus."""
        sel = self.selected_steps()
        one = sel[0][2] if len(sel) == 1 else None
        edit = self.editable()
        m = QMenu(self)
        m.setObjectName("steps_menu")

        def act(menu, text, slot, enabled=True):
            a = menu.addAction(text, slot)
            a.setEnabled(enabled)
            return a

        # go to: contextual
        if one is not None and one.type in ("Sub Sequence", "Hook") and self._callee(one):
            callee = self._callee(one)
            act(m, f"Open {callee[1].name}", lambda: self.open_sequence(*callee))
        if one is not None and one.type == "Python" and one.props.get("module"):
            act(m, f"Open {one.props['module']}.py", lambda: self.open_module(one.props["module"]))
        if one is not None and one.type == "Test":
            n = len(self.step_result_rows(one))
            a = act(m, f"Show in Results ({n})" if n else "Show in Results (not run yet)",
                    lambda: self.show_step_results(one), bool(n))
            a.setObjectName("show_results")
        if m.actions():
            m.addSeparator()
        # insert: by category
        ins = m.addMenu("Insert step")
        ins.setObjectName("insert_menu")
        ins.setEnabled(edit)
        kind = self.kind_of(self.cur_file)
        for title, types in STEP_CATALOG:
            allowed = [t for t in types if not (STEP_TYPES[t].get("flow_only") and kind != "flow")]
            if not allowed:
                continue
            sub = ins.addMenu(title)
            for t in allowed:
                a = sub.addAction(f"{GLYPH.get(t, '')}  {t}", lambda t=t: self.insert_step(t))
                a.setToolTip(TYPE_HELP.get(t, ""))
            sub.setToolTipsVisible(True)
        ins.addSeparator()
        act(ins, "Search…\tCtrl+I", self.focus_step_catalog)
        m.addSeparator()
        # edit
        act(m, "Cut\tCtrl+X", self.cut_steps, edit and bool(sel))
        act(m, "Copy\tCtrl+C", self.copy_steps, bool(sel))
        act(m, "Paste\tCtrl+V", self.paste_steps, edit and bool(self.clipboard))
        act(m, "Duplicate\tCtrl+D", self.duplicate_steps, edit and bool(sel))
        act(m, "Delete\tDel", self.delete_steps, edit and bool(sel))
        act(m, "Rename\tF2", self.rename_current, edit and one is not None)
        m.addSeparator()
        self.build_run_mode_menu(m, sel)
        # run & debug
        rd = m.addMenu("Run")
        paused = self.mode == "paused" and self.engine.inter is None
        act(rd, "Run selected steps\tCtrl+R", self.run_selected, (edit or paused) and bool(sel))
        act(rd, "Next step here\tCtrl+Shift+F10", self.set_next_here, paused and one is not None)
        act(rd, "Breakpoint on/off\tF9", self.toggle_breakpoints, bool(sel))
        # view
        vw = m.addMenu("View")
        act(vw, "Expand all\tCtrl+]", self.expand_all)
        act(vw, "Collapse all blocks\tCtrl+[", self.collapse_blocks)
        return m

    # ------------------------------------------------------------------ properties panel
    def refresh_props(self):
        self._first_field = None
        w = QWidget()
        form = QFormLayout(w)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        form.setContentsMargins(6, 4, 6, 4)
        sel = self.selected_steps()
        if len(sel) == 1:
            self._build_step_form(form, sel[0][2])
        elif len(sel) > 1:
            self._build_multi_form(form, sel)
        else:
            self._build_seq_form(form)
        for cb in w.findChildren(QComboBox):
            cb.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            cb.setMinimumContentsLength(8)
        for le in w.findChildren(QLineEdit):
            le.setCursorPosition(0)
        w.setEnabled(self.editable())
        self.props_scroll.setWidget(w)

    def _build_multi_form(self, form, sel):
        form.addRow(QLabel(f"<b>{len(sel)} steps selected</b>"))
        hint = QLabel("Operations on blocks (For, If, …) include the whole content up to the End.")
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color:{T['dim']};")
        form.addRow(hint)

    def _build_seq_form(self, form):
        f, seq = self.cur_file, self.cur_seq
        form.addRow(QLabel(f"<span style='font-size:14px'><b>Sequence {esc(seq.name)}</b></span>"))
        e = QLineEdit(seq.description)

        def desc():
            if e.text() != seq.description:
                seq.description = e.text()
                self.commit()
                self.refresh_steps()
        e.editingFinished.connect(desc)
        form.addRow("Description", e)
        form.addRow("File", QLabel(f"{f.name}  ({'flow' if f.kind == 'flow' else 'test sequence file'})"))
        self._props_form = form
        if f.kind == "flow":
            c = QComboBox()
            c.addItems([s.name for s in f.sequences])
            c.setCurrentText(f.entry)

            def entry(t):
                f.entry = t
                self.commit()
                self.refresh_seq_tree()
            c.currentTextChanged.connect(entry)
            form.addRow("Entry point", c)
        self._interface_editor(form, seq)
        callers = []
        for ff in self.ws.files():
            for s2 in ff.sequences:
                for _, st in s2.all_steps():
                    if (st.type == "Sub Sequence" and ff is f and st.props.get("sequence") == seq.name) or \
                            (st.type == "Hook" and st.props.get("hook") == seq.name):
                        callers.append(f"{s2.name} › {st.name}")
        form.addRow(section_label("Called by"))
        form.addRow(QLabel("<br>".join(esc(c) for c in callers) or "—"))

    def _build_step_form(self, form, step):
        self._py = None             # Python step widgets, updated in place (see _py_update)
        f, seq = self.cur_file, self.cur_seq
        names = scope_names(self.ws, seq)
        cands = expr_candidates(names)
        var_cands = [f"{sc}.{n}" for sc in SCOPES for n in names[sc]]
        spec = STEP_TYPES[step.type]
        color = T["cat"][spec["cat"]]
        title = QLabel(f"<span style='font-size:15px;color:{color}'><b>{GLYPH.get(step.type, '')} "
                       f"{esc(step.type)}</b></span>")
        title.setObjectName("StepTitle")
        title.setToolTip(TYPE_HELP.get(step.type, ""))
        form.addRow(title)
        self._props_form = form

        name = QLineEdit(step.name)

        def on_name(t):
            step.name = t
            self.touch_step(step)
        name.textChanged.connect(on_name)
        name.editingFinished.connect(self.commit)
        form.addRow("Comment" if step.type == "Comment" else "Name", name)

        widgets = {}

        def check(key, kind, w):
            set_err(w, step_field_error(self.ws, f, seq, step, key, kind, names))

        def changed(key, kind, w, value, do_commit=False):
            step.props[key] = value
            self.touch_step(step)
            check(key, kind, w)
            if do_commit:
                self.commit()

        def var_combo(key, kind, optional):
            c = QComboBox()
            c.setEditable(True)
            c.addItems(([""] if optional else []) + var_cands)
            c.setCurrentText(step.props.get(key, ""))
            c.lineEdit().setFont(QFont("Consolas", 9))
            c.currentTextChanged.connect(lambda t: changed(key, kind, c, t))
            c.lineEdit().editingFinished.connect(self.commit)
            c.activated.connect(lambda _=0: self.commit())
            return c

        measure = step.type == "Test"

        def recheck():
            for k, _, kd in spec["fields"]:
                ww = widgets.get(k)
                if ww is not None and kd not in ("params_map", "outputs_map"):
                    try:
                        check(k, kd, ww)
                    except RuntimeError:
                        pass
        widgets["_recheck"] = recheck

        def row_box(*parts):
            """Several fields on one form row, in a widget (so the row can be hidden)."""
            box = QWidget()
            box.setObjectName("rowbox")
            h = QHBoxLayout(box)
            h.setContentsMargins(0, 0, 0, 0)
            for x, stretch in parts:
                h.addWidget(x, stretch)
            return box

        for key, label, kind in spec["fields"]:
            w = None
            tip = FIELD_TIPS.get(key, "")
            if measure and key in ("unit", "high", "tol", "ignore_case"):
                continue                      # on the row of 'result' / 'low' / 'nominal' / 'expected'
            if measure and key == "expected":
                ex = ExprEdit(step.props.get("expected", ""), cands)
                ic = QCheckBox("ignore case")
                ic.setChecked(bool(step.props.get("ignore_case")))
                set_tip(ex, tip)
                set_tip(ic, FIELD_TIPS["ignore_case"])
                ex.textChanged.connect(lambda t, ww=ex: changed("expected", "expr", ww, t))
                ex.editingFinished.connect(self.commit)
                ic.toggled.connect(lambda on, ww=ic: changed("ignore_case", "bool", ww, on, True))
                check("expected", "expr", ex)
                box = row_box((ex, 1), (ic, 0))
                form.addRow(tip_label("Expected", tip), box)
                widgets["expected"], widgets["ignore_case"], widgets["_expected"] = ex, ic, box
                continue
            if measure and key == "nominal":
                nom = ExprEdit(step.props.get("nominal", ""), cands)
                tol = ExprEdit(step.props.get("tol", ""), cands)
                nom.setPlaceholderText("nominal")
                tol.setPlaceholderText("tolerance (exact)")
                set_tip(nom, "Nominal value (expression)")
                set_tip(tol, "Absolute tolerance (expression); empty = exactly equal")
                for k, ww in (("nominal", nom), ("tol", tol)):
                    ww.textChanged.connect(lambda t, k=k, ww=ww: changed(k, "expr_opt", ww, t))
                    ww.editingFinished.connect(self.commit)
                    check(k, "expr_opt", ww)
                box = row_box((nom, 1), (QLabel("±"), 0), (tol, 1))
                form.addRow(tip_label("Nominal", FIELD_TIPS["nominal"]), box)
                widgets["nominal"], widgets["tol"], widgets["_nominal"] = nom, tol, box
                continue
            if kind == "comp":
                w = QComboBox()
                w.setObjectName("comparison")
                grp = None
                for code, (text, g, _f) in COMPARISONS.items():
                    if g != grp and g != "None":       # group header, not selectable
                        w.addItem(g)
                        it = w.model().item(w.count() - 1)
                        it.setEnabled(False)
                        f_ = it.font()
                        f_.setBold(True)
                        it.setFont(f_)
                    grp = g
                    if g == "Number":
                        w.addItem(f"    {text}   ·  {code}", code)
                    else:
                        w.addItem(("    " if g != "None" else "") + text, code)
                cur = step.props.get("comp", "GELE")
                w.setCurrentIndex(max(0, w.findData(cur)))

                def on_comp(_i, ww=w):
                    changed("comp", "comp", ww, ww.currentData(), True)
                    self._apply_measure_mode(step, widgets)
                    recheck()
                w.currentIndexChanged.connect(on_comp)
                set_tip(w, tip)
                form.addRow(tip_label(label, tip), w)
                widgets[key] = w
                continue
            if kind == "bool":
                w = QCheckBox()
                w.setChecked(bool(step.props.get(key)))
                w.toggled.connect(lambda on, k=key, ww=w: changed(k, "bool", ww, on, True))
                set_tip(w, tip)
                form.addRow(tip_label(label, tip), w)
                widgets[key] = w
                continue
            if measure and key == "result":
                w = QLineEdit(step.props.get("result", ""))
                w.textChanged.connect(lambda t, ww=w: changed("result", "text", ww, t))
                w.editingFinished.connect(self.commit)
                u = QLineEdit(step.props.get("unit", ""))
                u.setPlaceholderText("unit")
                u.setFixedWidth(70)
                set_tip(u, "Unit")
                u.textChanged.connect(lambda t, ww=u: changed("unit", "text", ww, t))
                u.editingFinished.connect(self.commit)
                h = QHBoxLayout()
                h.addWidget(w, 1)
                h.addWidget(u)
                form.addRow(tip_label("Measurement", tip), h)
                widgets["result"], widgets["unit"] = w, u
                check("result", "text", w)
                continue
            if measure and key == "low":
                lo = ExprEdit(step.props.get("low", ""), cands)
                hi = ExprEdit(step.props.get("high", ""), cands)
                set_tip(lo, "Low limit (expression)")
                set_tip(hi, "High limit (expression)")
                for k, ww in (("low", lo), ("high", hi)):
                    ww.textChanged.connect(lambda t, k=k, ww=ww: changed(k, "expr_opt", ww, t))
                    ww.editingFinished.connect(self.commit)
                    check(k, "expr_opt", ww)
                dots = QLabel("…")
                box = row_box((lo, 1), (dots, 0), (hi, 1))
                form.addRow(tip_label("Limits", tip), box)
                widgets["low"], widgets["high"], widgets["_dots"], widgets["_limits"] = lo, hi, dots, box
                continue
            if key == "corr":
                cc = QComboBox()
                cc.setObjectName("corr")
                fill_combo(cc, ["none"] + list(self.ws.bench.corrections),
                           step.props.get("corr", "none") or "none")
                at = ExprEdit(step.props.get("corr_at", ""), cands)
                at.setObjectName("corr_at")
                at_l = QLabel("at")

                def corr_ui(cc=cc, at=at):
                    name = cc.currentText()
                    formula = self.ws.bench.corrections.get(name)
                    set_tip(cc, f"{name} = {formula}" if formula else "No correction: the value as read")
                    at.setEnabled(formula is not None)
                    at.setPlaceholderText("" if formula is None else
                                          "x of the formula (required), e.g. Locals.f"
                                          if corr.uses_x(formula) else "(not used by the formula)")

                def on_corr(t, cc=cc, at=at):
                    changed("corr", "corr", cc, t, True)
                    corr_ui()
                    check("corr_at", "corr_at", at)
                cc.currentTextChanged.connect(on_corr)
                at.textChanged.connect(lambda t, ww=at: changed("corr_at", "corr_at", ww, t))
                at.editingFinished.connect(self.commit)
                corr_ui()
                form.addRow(tip_label("Correction", tip), row_box((cc, 1), (at_l, 0), (at, 2)))
                widgets["corr"], widgets["corr_at"] = cc, at
                check("corr", "corr", cc)
                check("corr_at", "corr_at", at)
                continue
            if key == "corr_at":
                continue                     # on the row of the correction
            if kind == "code":
                w = CodeEdit(step.props.get(key, ""), cands)
                w.textChanged.connect(lambda k=key, kd=kind, ww=w: changed(k, kd, ww, ww.toPlainText()))
                w.editingFinished.connect(self.commit)
                set_tip(w, "Expression · Enter = new line · Tab = next field")
                box = self._code_box(w, step, key)
                form.addRow(tip_label(label, tip), box)
                widgets[key] = w
                check(key, kind, w)
                if self._first_field is None:
                    self._first_field = w
                continue
            if kind in ("expr", "expr_opt", "expr_list", "fmt"):
                w = ExprEdit(step.props.get(key, ""), cands)
                w.textChanged.connect(lambda t, k=key, kd=kind, ww=w: changed(k, kd, ww, t))
                w.editingFinished.connect(self.commit)
                if kind == "expr_opt":
                    decl = self.ws.bench.python
                    default = key == "timeout" and isinstance(decl, dict) and decl.get("timeout_s")
                    w.setPlaceholderText(f"{default} (bench)" if default else "(none)")
                if kind == "expr_list":
                    w.setPlaceholderText("arg1, arg2, …")
            elif kind in ("text", "instr_list"):
                w = QLineEdit(step.props.get(key, ""))
                if kind == "instr_list":
                    w.setPlaceholderText("* = whole bench, or e.g. vsg sa pm1")
                w.textChanged.connect(lambda t, k=key, kd=kind, ww=w: changed(k, kd, ww, t))
                w.editingFinished.connect(self.commit)
            elif kind in ("var", "var_opt"):
                w = var_combo(key, kind, kind == "var_opt")
            elif kind == "instr":
                w = QComboBox()
                fill_combo(w, self.ws.bench.instruments, step.props.get(key, ""))

                def on_instr(t, ww=w, k=key, kd=kind):
                    changed(k, kd, ww, t)
                    rc = widgets.get("resource")
                    if rc is not None:
                        res = self.ws.bench.instruments.get(t, {}).get("resources", [])
                        cur = step.props.get("resource", "")
                        rc.blockSignals(True)
                        rc.clear()
                        rc.addItems(res)
                        rc.setCurrentText(cur if cur in res else (res[0] if res else ""))
                        rc.blockSignals(False)
                        changed("resource", "resource", rc, rc.currentText())
                    self.commit()
                w.currentTextChanged.connect(on_instr)
            elif kind == "resource":
                w = QComboBox()
                w.setEditable(True)
                w.addItems(self.ws.bench.instruments.get(step.props.get("instrument", ""), {})
                           .get("resources", []))
                w.setCurrentText(step.props.get(key, ""))
                w.currentTextChanged.connect(lambda t, k=key, kd=kind, ww=w: changed(k, kd, ww, t))
                w.activated.connect(lambda _=0: self.commit())
                w.lineEdit().editingFinished.connect(self.commit)
            elif kind.startswith("choice:"):
                w = QComboBox()
                fill_combo(w, kind.split(":", 1)[1].split("|"), step.props.get(key, ""))

                def on_choice(t, k=key, ww=w):
                    changed(k, "choice", ww, t, True)
                    self._apply_measure_mode(step, widgets)
                    recheck()
                w.currentTextChanged.connect(on_choice)
            elif kind == "seq":
                w = QComboBox()
                fill_combo(w, [s.name for s in f.sequences if s is not seq], step.props.get(key, ""))

                def on_seq(t, k=key, ww=w):
                    changed(k, "seq", ww, t, True)
                    QTimer.singleShot(0, self.refresh_props)
                w.currentTextChanged.connect(on_seq)
            elif kind == "hook":
                w = QComboBox()
                fill_combo(w, HOOKS, step.props.get(key, ""))

                def on_cb(t, k=key, ww=w):
                    changed(k, "hook", ww, t, True)
                    QTimer.singleShot(0, self.refresh_props)
                w.currentTextChanged.connect(on_cb)
                cb = step.props.get(key, "")
                where = ("test sequence file override" if self.ws.client.seq(cb)
                         else "flow default" if self.ws.flow.seq(cb) else "not implemented")
                lab = QLabel(where)
                lab.setStyleSheet(f"color:{T['dim']};")
                h = QHBoxLayout()
                h.addWidget(w, 1)
                h.addWidget(lab)
                form.addRow(tip_label(label, tip), h)
                widgets[key] = w
                check(key, kind, w)
                continue
            elif kind == "module":
                # Module / Function are updated in place: rebuilding the panel on editingFinished
                # would destroy a combo popup that the user is opening (it opens and closes).
                w = QComboBox()
                w.setEditable(True)
                w.addItems(pymod.list_modules())
                w.setCurrentText(step.props.get(key, ""))
                w.lineEdit().setFont(QFont("Consolas", 9))
                w.currentTextChanged.connect(lambda t, k=key, ww=w: (changed(k, "module", ww, t),
                                                                     self._py_update()))
                w.activated.connect(lambda _=0: self.commit())
                w.lineEdit().editingFinished.connect(self.commit)
                ob = QToolButton()
                ob.setObjectName("open_module")
                ob.setToolTip(f"Open the module in the editor associated with .py files\n"
                              f"{pymod.MODULES_DIR}")
                ob.clicked.connect(lambda _=0: self.open_module(step.props.get("module", "")))
                row = QHBoxLayout()
                row.addWidget(w, 1)
                row.addWidget(ob)
                form.addRow(tip_label(label, tip), row)
                widgets[key] = w
                w.setObjectName("py_module")
                self._py = {"step": step, "module": w, "open": ob,
                            "check": lambda k, ww: check(k, k, ww)}
                continue
            elif kind == "function":
                w = QComboBox()
                w.setEditable(True)
                w.lineEdit().setFont(QFont("Consolas", 9))
                w.currentTextChanged.connect(lambda t, k=key, ww=w: (changed(k, "function", ww, t),
                                                                     self._py_update(refill=False)))
                w.activated.connect(lambda _=0: self.commit())
                w.lineEdit().editingFinished.connect(self.commit)
                form.addRow(tip_label(label, tip), w)
                lab = QLabel()
                lab.setObjectName("FuncCard")
                lab.setWordWrap(True)
                lab.setStyleSheet(f"color:{T['dim']};")
                form.addRow("", lab)
                widgets[key] = w
                if self._py:
                    self._py.update(function=w, sig=lab,
                                    fn=f"{step.props.get('module', '')}.{step.props.get(key, '')}")
                w.setObjectName("py_function")
                continue
            elif kind == "py_inputs":
                io = QFrame()
                io.setObjectName("pbox")
                io.setStyleSheet(f"QFrame#pbox{{border:1px solid {T['border']}; border-radius:3px;}}")
                QVBoxLayout(io).setContentsMargins(6, 4, 6, 6)
                form.addRow(section_label("Parameters"))
                form.addRow(io)
                if self._py:
                    self._py.update(io=io, names=names, cands=cands, var_cands=var_cands)
                    self._py_update()
                continue
            elif kind == "py_outputs":
                continue
            elif kind == "params_map":
                w = self._params_widget(step, key, names, cands, var_cands, f)
            elif kind == "outputs_map":
                w = self._outputs_widget(step, key, names, var_cands)
            if w is None:
                continue
            widgets[key] = w
            if kind == "params_map":          # full width: the interface needs room
                form.addRow(section_label(label))
                form.addRow(w)
            elif kind == "seq":
                ob = QToolButton()
                ob.setText("Open ↗")
                ob.setObjectName("open_sequence")
                ob.setToolTip("Go to the called sequence")
                ob.clicked.connect(lambda _=0: (self._callee(step) and self.open_sequence(*self._callee(step))))
                h = QHBoxLayout()
                h.addWidget(w, 1)
                h.addWidget(ob)
                form.addRow(tip_label(label, tip), h)
            else:
                if kind != "outputs_map" and tip:
                    set_tip(w, tip)
                form.addRow(tip_label(label, tip), w)
            if kind not in ("params_map", "outputs_map"):
                check(key, kind, w)
                if self._first_field is None:
                    self._first_field = w
        self._apply_measure_mode(step, widgets)

        if step.type not in ("Else", "End", "Comment"):
            p = step.props
            parts = []
            if (p.get("precondition") or "").strip():
                parts.append("precondition")
            if p.get("on_error", "Stop") != "Stop":
                parts.append(f"on error {p['on_error'].lower()}")
            if step.type in LOOPABLE and p.get("loop", "None") != "None":
                parts.append("loop")
            if step.run_mode != "Normal":
                parts.append(step.run_mode.lower())
            if step.breakpoint:
                parts.append("breakpoint" + (" (conditional)" if step.bp_cond.strip() else ""))
            if (p.get("comment") or "").strip():
                parts.append("note")
            open_ = self._exec_open or bool(parts)
            tog = QToolButton()
            tog.setObjectName("exec_toggle")
            tog.setCheckable(True)
            tog.setChecked(open_)
            tog.setAutoRaise(True)
            tog.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
            tog.setArrowType(Qt.DownArrow if open_ else Qt.RightArrow)
            tog.setText("Options" + (f"   ·  {', '.join(parts)}" if parts else ""))
            tog.setToolTip("Precondition, error handling, loop, run mode, breakpoint, notes")
            tog.setStyleSheet(f"QToolButton{{color:{T['dim']}; font-weight:600; border:none; padding:6px 0 2px 0;}}")
            form.addRow(tog)
            first_exec_row = form.rowCount()
            loop_w = []                    # (combo, [count widgets]) when the step can loop

            def fix_loop():
                for lp_, xs in loop_w:
                    for x in xs:
                        x.setVisible(tog.isChecked() and lp_.currentText() != "None")
            pre = ExprEdit(step.props.get("precondition", ""), cands)
            pre.setPlaceholderText("(always)")
            pre.textChanged.connect(lambda t: changed("precondition", "expr_opt", pre, t))
            pre.editingFinished.connect(self.commit)
            check("precondition", "expr_opt", pre)
            set_tip(pre, "Run the step only if this expression is true (empty = always)")
            form.addRow("Precondition", pre)
            oe = QComboBox()
            oe.addItems(list(ON_ERROR))
            oe.setCurrentText(step.props.get("on_error", "Stop"))
            set_tip(oe, "An error of the step (instrument, expression, Python), not a FAIL:\n"
                        "Stop: the sequence's Cleanup runs and the error goes to the caller,\n"
                        "up to the end of the run (default)\n"
                        "Continue: mark the step Error and go on")
            oe.currentTextChanged.connect(lambda t: changed("on_error", "choice", oe, t, True))
            form.addRow("On error", oe)
            if step.type in LOOPABLE:
                lrow = QHBoxLayout()
                lp = QComboBox()
                lp.addItems(list(LOOP_MODES))
                lp.setCurrentText(step.props.get("loop", "None"))
                lp.setToolTip("Repeat the step. Fixed count: FAIL if any iteration fails.\n"
                              "Until pass / Until fail: stop at the first PASS / FAIL (max = count).")
                lc = ExprEdit(step.props.get("loop_count", "10"), cands)
                lc.setFixedWidth(70)
                set_tip(lc, "Iterations (Fixed count) or maximum iterations")
                lcl = QLabel("count")
                loop_w.append((lp, [lc, lcl]))

                def on_loop(t):
                    fix_loop()
                    changed("loop", "choice", lp, t, True)
                lp.currentTextChanged.connect(on_loop)
                lc.textChanged.connect(lambda t: changed("loop_count", "expr", lc, t))
                lc.editingFinished.connect(self.commit)
                lrow.addWidget(lp, 1)
                lrow.addWidget(lcl)
                lrow.addWidget(lc)
                form.addRow("Loop", lrow)
            row = QHBoxLayout()
            en = QComboBox()
            en.setObjectName("run_mode")
            en.addItems(list(run_modes_for(step.type)))
            en.setCurrentText(step.run_mode)
            en.setEnabled(len(run_modes_for(step.type)) > 1)
            set_tip(en, "Normal: run the step · Skip: do not run it (a For/If skips its block)\n"
                        "Force Pass / Force Fail: do not run it, set its status (counted in the UUT outcome)")
            en.currentTextChanged.connect(lambda t: self.set_run_mode(t, [step]))
            bp = QCheckBox("Breakpoint")
            bp.setChecked(step.breakpoint)
            bp.toggled.connect(lambda v: self._set_bp([step], bool(v)))
            row.addWidget(en)
            row.addWidget(bp)
            row.addStretch()
            form.addRow("Run mode", row)
            brow = QHBoxLayout()
            bc = ExprEdit(step.bp_cond, cands)
            bc.setObjectName("bp_cond")
            bc.setPlaceholderText("(always)")
            set_tip(bc, "The breakpoint stops only when this expression is true (empty = always)")

            def on_bc(t):
                step.bp_cond = t
                set_err(bc, validate_expr(t, names, allow_empty=True))
                self.touch_step(step)
            bc.textChanged.connect(on_bc)
            bc.editingFinished.connect(self.commit)
            set_err(bc, validate_expr(step.bp_cond, names, allow_empty=True))
            brow.addWidget(bc, 1)
            form.addRow("Break if", brow)
            note = QLineEdit(step.props.get("comment", ""))
            note.setPlaceholderText("free note")
            note.textChanged.connect(lambda t: step.props.__setitem__("comment", t))
            note.editingFinished.connect(self.commit)
            form.addRow("Notes", note)
            rows = list(range(first_exec_row, form.rowCount()))

            def show_exec(on):
                self._exec_open = on
                tog.setArrowType(Qt.DownArrow if on else Qt.RightArrow)
                for r in rows:
                    form.setRowVisible(r, on)
                fix_loop()
            tog.toggled.connect(show_exec)
            for r in rows:
                form.setRowVisible(r, open_)
            fix_loop()

        errs = self.issue_by_step.get(step.id, [])
        if errs:
            lab = QLabel("<br>".join("⚠ " + esc(e.message) for e in errs))
            lab.setStyleSheet(f"color:{T['err_fg']}; padding-top:8px;")
            lab.setWordWrap(True)
            form.addRow(lab)

    def _apply_measure_mode(self, step, widgets):
        """Test steps: show only the rows of the source mode and of the check."""
        if step.type != "Test":
            return
        form = getattr(self, "_props_form", None)
        if form is None:
            return

        def show(w, on):
            if w is not None:
                try:
                    form.setRowVisible(w, on)
                except RuntimeError:
                    pass
        for key in SOURCE_FIELDS:
            show(widgets.get(key), field_used(step, key))
        show(widgets.get("_expected"), field_used(step, "expected"))
        if widgets.get("unit") is not None:
            try:
                widgets["unit"].setVisible(field_used(step, "unit"))
            except RuntimeError:
                pass
        if "_limits" not in widgets:
            return
        lo_on, hi_on, nom_on = (field_used(step, k) for k in ("low", "high", "nominal"))
        req = required_limits(step)
        try:
            widgets["low"].setVisible(lo_on)
            widgets["high"].setVisible(hi_on)
            widgets["_dots"].setVisible(lo_on and hi_on)
            widgets["low"].setPlaceholderText("low limit (required)" if "low" in req else "no low limit")
            widgets["high"].setPlaceholderText("high limit (required)" if "high" in req else "no high limit")
        except RuntimeError:
            return
        show(widgets["_limits"], lo_on or hi_on)
        show(widgets.get("_nominal"), nom_on)

    def _params_widget(self, step, key, names, cands, var_cands, f):
        """Caller side of a call: the callee's declared Inputs / Outputs, found automatically."""
        box = QFrame()
        box.setObjectName("pbox")
        box.setStyleSheet(f"QFrame#pbox{{border:1px solid {T['border']}; border-radius:3px;}}")
        v = QVBoxLayout(box)
        v.setContentsMargins(6, 4, 6, 6)
        decl = called_params(self.ws, f, step) or {}
        mapping = step.props.setdefault(key, {})
        callee = self._callee(step)
        if callee is None:
            v.addWidget(QLabel(f"<span style='color:{T['dim']}'>choose a sequence</span>"))
            return box
        box.setToolTip(f"{signature(callee[1])}")
        mono = QFont("Consolas", 9)

        def head(text, tip):
            lab = QLabel(f"<b>{text}</b>")
            lab.setStyleSheet(f"color:{T['dim']}; padding-top:6px;")
            lab.setToolTip(tip)
            v.addWidget(lab)

        def param_row(p):
            val = mapping.get(p.name, "")
            if p.direction == "out":
                w = QComboBox()
                w.setEditable(True)
                w.addItems([""] + [c for c in var_cands if not c.startswith("BenchVars.")])
                w.setCurrentText(val)
                w.lineEdit().setFont(mono)
                w.lineEdit().setPlaceholderText("(not returned)")
                signal = w.currentTextChanged
                w.lineEdit().editingFinished.connect(self.commit)
                w.activated.connect(lambda _=0: self.commit())
            else:
                # dropdown of caller variables (same type first) + free expression with completion
                w = QComboBox()
                w.setEditable(True)
                le = ExprEdit(val, cands)
                w.setLineEdit(le)
                w.setCompleter(None)
                same, other = [], []
                for c in var_cands:
                    sc, _, n = c.partition(".")
                    var = names.get(sc, {}).get(n)
                    (same if var is not None and var.type == p.type else other).append(c)
                w.addItems([""] + same + other)
                w.setCurrentText(val)
                le.setPlaceholderText("required" if p.required else f"default: {format_value(p.value)}")
                le.setToolTip("Pick a variable or type any expression")
                signal = w.currentTextChanged
                le.editingFinished.connect(self.commit)
                w.activated.connect(lambda _=0: self.commit())

            def err_of(t):
                e = step_field_error(self.ws, f, self.cur_seq, step, key, "params_map", names)
                if e and e.startswith(p.name + ":"):
                    return e
                if p.direction == "in" and p.required and not t.strip():
                    return "required input: bind a value"
                return None

            def on(t, pn=p.name, ww=w):
                if t.strip():
                    mapping[pn] = t
                else:
                    mapping.pop(pn, None)
                self.touch_step(step)
                set_err(ww, err_of(t))
            signal.connect(on)
            w.setObjectName(f"bind_{p.name}")
            set_err(w, err_of(val))
            arrow = "→" if p.direction == "out" else "←"   # data flow: input ← value, output → variable
            lab = QLabel(f"<span style='font-family:Consolas'><b>{esc(p.name)}</b></span> "
                         f"<span style='color:{T['dim']}'>{p.type}</span> {arrow}")
            lab.setToolTip(p.description or "(no description)")
            if p.description:
                set_tip(w, p.description)
                set_err(w, err_of(val))
            row = QHBoxLayout()
            lab.setMinimumWidth(120)
            row.addWidget(lab)
            row.addWidget(w, 1)
            v.addLayout(row)

        ins = [p for p in decl.values() if p.direction == "in"]
        outs = [p for p in decl.values() if p.direction == "out"]
        if not decl:
            v.addWidget(QLabel(f"<span style='color:{T['dim']}'>{esc(callee[1].name)} declares no "
                               f"parameters.</span>"))
        if ins:
            head("Inputs", "Values passed to the sequence. Empty = declared default.")
            for p in ins:
                param_row(p)
        if outs:
            head("Outputs", "Copied into the chosen variable when the sequence returns.")
            for p in outs:
                param_row(p)
        stale = [k for k in mapping if k not in decl]
        if stale:
            h = QHBoxLayout()
            lab = QLabel(f"<span style='color:{T['err_fg']}'>no longer declared: {esc(', '.join(stale))}</span>")
            lab.setWordWrap(True)
            b = QPushButton("Remove")

            def rm_stale():
                for k in stale:
                    mapping.pop(k, None)
                self.touch_step(step)
                self.commit()
                QTimer.singleShot(0, self.refresh_props)
            b.clicked.connect(rm_stale)
            h.addWidget(lab, 1)
            h.addWidget(b)
            v.addLayout(h)
        h = QHBoxLayout()
        if decl:
            b = QPushButton("Bind by name")
            b.setToolTip("Bind every unbound parameter to a caller variable with the same name")
            b.clicked.connect(lambda: self.bind_by_name(step, decl))
            h.addWidget(b)
        h.addStretch()
        v.addLayout(h)
        return box

    def _callee(self, step):
        """(kind, Sequence) actually called by a call step, or None."""
        if step.type == "Sub Sequence":
            seq = self.cur_file.seq(step.props.get("sequence", ""))
            return (self.kind_of(self.cur_file), seq) if seq else None
        if step.type == "Hook":
            cb = step.props.get("hook", "")
            if self.ws.client.seq(cb):
                return "client", self.ws.client.seq(cb)
            if self.ws.flow.seq(cb):
                return "flow", self.ws.flow.seq(cb)
        return None

    def bind_by_name(self, step, decl):
        names = scope_names(self.ws, self.cur_seq)
        mapping = step.props.setdefault("params", {})
        bound = []
        for pn, p in decl.items():
            if mapping.get(pn, "").strip():
                continue
            scopes = ("Locals", "Params", "FileVars") if p.direction == "out" else ("Locals", "Params", "FileVars", "BenchVars")
            for sc in scopes:
                var = names[sc].get(pn)
                if var is not None and (p.direction == "in" or var.type == p.type):
                    mapping[pn] = f"{sc}.{pn}"
                    bound.append(f"{pn} ↔ {sc}.{pn}")
                    break
        self.log("Bind by name: " + (", ".join(bound) if bound else "no matching variable"), "info")
        if bound:
            self.touch_step(step)
            self.commit()
        self.refresh_props()

    def open_sequence(self, kind, seq):
        self.cur = (kind, seq.name)
        self.refresh_seq_tree()
        self.refresh_steps(select_ids=[])
        self.refresh_vars()
        self.refresh_props()
        self.refresh_catalog()

    def _interface_editor(self, form, seq):
        """Callee side: explicit declaration of the sequence parameters."""
        lab = section_label("Parameters")
        lab.setToolTip("Interface of the sequence: every Sub Sequence step calling it shows these "
                       "inputs and outputs automatically.")
        form.addRow(lab)
        mono = QFont("Consolas", 9)
        for direction, title in (("in", "Inputs"), ("out", "Outputs")):
            lab = QLabel(f"<b>{title}</b>")
            lab.setStyleSheet(f"color:{T['dim']}; padding-top:6px;")
            form.addRow(lab)
            for p in [x for x in seq.params if x.direction == direction]:
                form.addRow(self._param_editor(seq, p, mono))
            b = QPushButton(f"+ {'input' if direction == 'in' else 'output'}")
            b.clicked.connect(lambda _=False, d=direction: self.add_param(seq, d))
            form.addRow(b)

    def _param_editor(self, seq, p, mono):
        box = QFrame()
        box.setObjectName("pedit")
        box.setStyleSheet(f"QFrame#pedit{{border:1px solid {T['border']}; border-radius:3px;}}")
        v = QVBoxLayout(box)
        v.setContentsMargins(4, 3, 4, 3)
        v.setSpacing(3)
        r1 = QHBoxLayout()
        name = QLineEdit(p.name)
        name.setFont(mono)
        name.setObjectName(f"pname_{p.name}")
        name.setToolTip("Parameter name (renaming updates the callers)")
        typ = QComboBox()
        typ.addItems(list(VAR_TYPES))
        typ.setCurrentText(p.type)
        dflt = QLineEdit(format_value(p.value))
        dflt.setFont(mono)
        dflt.setFixedWidth(70)
        dflt.setToolTip("Default value" if p.direction == "in" else "Initial value inside the sequence")
        x = QToolButton()
        x.setText("✕")
        x.setAutoRaise(True)
        x.setToolTip("Delete parameter")
        r1.addWidget(name, 1)
        r1.addWidget(typ)
        r1.addWidget(dflt)
        req = None
        if p.direction == "in":
            req = QCheckBox("required")
            req.setChecked(p.required)
            req.setToolTip("The caller must bind a value; the default is not used")
            r1.addWidget(req)
            dflt.setEnabled(not p.required)
        r1.addWidget(x)
        v.addLayout(r1)
        desc = QLineEdit(p.description)
        desc.setPlaceholderText("description (shown to callers)")
        v.addWidget(desc)

        def on_name():
            new = name.text().strip()
            if new == p.name:
                return
            if not re.fullmatch(r"[A-Za-z_]\w*", new) or any(q.name == new for q in seq.params + seq.locals):
                set_err(name, "invalid or already used name")
                return
            old = p.name
            p.name = new
            rename_variable(self.ws, seq, "Params", old, new)
            self.log(f"Parameter {seq.name}.{old} → {new} (callers updated)", "info")
            self.commit(refresh_steps=True)
            self.refresh_vars()
            QTimer.singleShot(0, self.refresh_props)

        def on_type(t):
            if t != p.type:
                p.type = t
                try:
                    p.value = coerce(t, p.value)
                except Exception:
                    p.value = default_value(t)
                self.commit(refresh_steps=True)
                self.refresh_vars()
                QTimer.singleShot(0, self.refresh_props)

        def on_default():
            try:
                val = parse_value_text(p.type, dflt.text())
            except Exception as e:
                set_err(dflt, f"not a {p.type}: {e}")
                return
            set_err(dflt, None)
            if val != p.value:
                p.value = val
                self.commit(refresh_steps=True)
                self.refresh_vars()

        def on_req(vv):
            p.required = bool(vv)
            dflt.setEnabled(not p.required)
            self.commit(refresh_steps=True)

        def on_desc():
            if desc.text() != p.description:
                p.description = desc.text()
                self.commit()

        def on_del():
            seq.params.remove(p)
            self.log(f"Deleted parameter {seq.name}.{p.name}: callers binding it are flagged", "warn")
            self.commit(refresh_steps=True)
            self.refresh_vars()
            QTimer.singleShot(0, self.refresh_props)
        name.editingFinished.connect(on_name)
        typ.currentTextChanged.connect(on_type)
        dflt.editingFinished.connect(on_default)
        if req is not None:
            req.toggled.connect(on_req)
        desc.editingFinished.connect(on_desc)
        x.clicked.connect(on_del)
        return box

    def add_param(self, seq, direction):
        if not self.editable():
            return
        base = "in" if direction == "in" else "out"
        n = 1
        while any(q.name == f"{base}{n}" for q in seq.params + seq.locals):
            n += 1
        p = Variable("Params", f"{base}{n}", "Number", 0.0, direction)
        seq.params.append(p)
        self.commit(refresh_steps=True)
        self.refresh_vars()
        self.refresh_props()
        ed = self.props_scroll.widget().findChild(QLineEdit, f"pname_{p.name}")
        if ed is not None:
            ed.setFocus()
            ed.selectAll()

    def _outputs_widget(self, step, key, names, var_cands):
        box = QFrame()
        box.setObjectName("obox")
        box.setStyleSheet(f"QFrame#obox{{border:1px solid {T['border']}; border-radius:3px;}}")
        v = QVBoxLayout(box)
        v.setContentsMargins(6, 4, 6, 4)
        mapping = step.props.setdefault(key, {})
        rows = []

        def rebuild_dict():
            new = {}
            for ke, ce in rows:
                k = ke.text().strip()
                if k:
                    new[k] = ce.currentText().strip()
            step.props[key] = new
            self.touch_step(step)
            for ke, ce in rows:
                set_err(ce, validate_target(ce.currentText(), names))

        def add_row(k="", t=""):
            h = QHBoxLayout()
            ke = QLineEdit(k)
            ke.setPlaceholderText("key / return")
            ke.setToolTip("A key of the returned dict, or 'return' for a plain return value")
            ke.setFixedWidth(80)
            ce = QComboBox()
            ce.setEditable(True)
            ce.addItems(var_cands)
            ce.setCurrentText(t)
            x = QToolButton()
            x.setText("✕")
            x.setAutoRaise(True)
            h.addWidget(ke)
            h.addWidget(QLabel("→"))
            h.addWidget(ce, 1)
            h.addWidget(x)
            v.insertLayout(v.count() - 1, h)
            rows.append((ke, ce))
            ke.textChanged.connect(lambda _: rebuild_dict())
            ce.currentTextChanged.connect(lambda _: rebuild_dict())
            ke.editingFinished.connect(self.commit)
            ce.activated.connect(lambda _=0: self.commit())

            def rm():
                rows.remove((ke, ce))
                rebuild_dict()
                self.commit()
                QTimer.singleShot(0, self.refresh_props)
            x.clicked.connect(rm)
            set_err(ce, validate_target(t, names))

        addb = QPushButton("+ output")
        addb.clicked.connect(lambda: add_row())
        v.addWidget(addb)
        for k, t in mapping.items():
            add_row(k, t)
        return box

    # ------------------------------------------------------------------ results / output
    def clear_run_views(self):
        """F5 (flow): a new UUT. Output, Results, Log and TC trace start empty: what
        the previous UUTs did is in the database and in their run diaries (logs/). The lists of
        the engine are emptied by the start job, in the thread of the engine."""
        self.log_entries.clear()
        self.output.clear()
        self._log_from = 0
        self._results_shown = 0
        self.results.setRowCount(0)
        self.side_tabs.setTabText(1, "Results")
        self._messages_shown = 0
        self.messages.setRowCount(0)
        self.side_tabs.setTabText(self.side_tabs.indexOf(self.messages.parentWidget()), "Log")
        self._trace_shown = 0
        self.trace_view.clear()
        self.side_tabs.setTabText(self.side_tabs.indexOf(self.trace_tab), "TC trace")

    def clear_results(self):
        """Clears the table, not the database."""
        self.engine.results.clear()
        self._results_shown = 0
        self.results.setRowCount(0)
        self.side_tabs.setTabText(1, "Results")

    def update_messages(self):
        ms = self.engine.messages
        if self._messages_shown >= len(ms):
            return
        for m in ms[self._messages_shown:]:
            row = self.messages.rowCount()
            self.messages.insertRow(row)
            where = f"{m['seq']} › {m['step']}" if m["step"] else m["seq"]
            vals = [m["run"], m["time"], m["level"], "" if m["run_mode"] == "Normal" else m["run_mode"],
                    where, m["ctx"], m["text"]]
            for c, v in enumerate(vals):
                it = QTableWidgetItem(str(v))
                if c == 2 or c == 6:
                    it.setForeground(brush(T["log"]["error"] if m["level"] == "error" else
                                           T["log"]["warn"] if m["level"] == "warn" else "text"))
                self.messages.setItem(row, c, it)
        self._messages_shown = len(ms)
        self.messages.scrollToBottom()
        i = self.side_tabs.indexOf(self.messages.parentWidget())
        self.side_tabs.setTabText(i, f"Log ({len(ms)})")

    def write_diary(self):
        """The Output of the run, in a text file per run (logs/<date>_run<id>_<serial>.log)."""
        e = self.engine
        lines = [f"{ts}  {level.upper():5}  {text}" for ts, text, level in self.log_entries[self._log_from:]]
        if not lines:
            return None
        name = f"{time.strftime('%Y%m%d_%H%M%S')}_run{e.run_id}" + (f"_{e.serial}" if e.serial else "") + ".log"
        name = re.sub(r"[^\w.\-]", "_", name)
        try:
            os.makedirs(self.logs_dir, exist_ok=True)
            path = os.path.join(self.logs_dir, name)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
            return path
        except OSError as err:
            self.log(f"Run diary not written: {err}", "error")
            return None

    def step_result_rows(self, step):
        """Indexes of the DB rows of a step in its latest execution."""
        rs = self.engine.results
        rows = [i for i, r in enumerate(rs) if r.get("sid") == step.id]
        if not rows:
            return []
        last = max(rs[i].get("exec", 0) for i in rows)
        return [i for i in rows if rs[i].get("exec", 0) == last]

    def show_step_results(self, step):
        """Results tab with the rows recorded by the step (latest execution) selected."""
        self.update_results()
        rows = [r for r in self.step_result_rows(step) if r < self.results.rowCount()]
        self.side_tabs.setCurrentWidget(self.results.parentWidget())
        self.results.clearSelection()
        sm = self.results.selectionModel()
        for r in rows:
            sm.select(self.results.model().index(r, 0),
                      QItemSelectionModel.Select | QItemSelectionModel.Rows)
        if rows:
            self.results.scrollToItem(self.results.item(rows[-1], 0))
            self.results.scrollToItem(self.results.item(rows[0], 0), QAbstractItemView.PositionAtTop)

    def update_results(self):
        rs = self.engine.results
        if self._results_shown >= len(rs):
            return
        for r in rs[self._results_shown:]:
            row = self.results.rowCount()
            self.results.insertRow(row)
            vals = [r["run"], r["serial"], r["ctx"], r["name"],
                    "" if r["value"] is None else format_value(r["value"]),
                    r["unit"], r.get("limits", ""), r["status"],
                    "" if r.get("run_mode", "Normal") == "Normal" else r["run_mode"], f"{r['seq']} › {r['step']}"]
            for c, v in enumerate(vals):
                it = QTableWidgetItem(str(v))
                if c == 7:
                    it.setForeground(brush("pass" if v == "PASS" else "fail" if v == "FAIL" else "dim"))
                if c == 8 and v:
                    it.setForeground(brush(MODE_MARK.get(v, ("", "dim"))[1]))
                self.results.setItem(row, c, it)
        self._results_shown = len(rs)
        self.results.scrollToBottom()
        self.side_tabs.setTabText(1, f"Results ({len(rs)})")

    # ------------------------------------------------------------------ TC trace
    TRACE_STYLE = {   # kind -> (theme log key, prefix, bold)
        "tx": ("cmd", "→ ", False), "rx": ("ts", "← ", False), "err": ("error", "← ", True),
        "push": ("event", "⚡ ", True), "label": ("info", "", True), "group": ("ts", "── ", True),
        "loop": ("warn", "", True), "call": ("call", "", True), "flow": ("event", "", False),
        "meas": ("db", "", False), "db": ("db", "", True), "stop": ("error", "", True),
        "session": ("info", "══ ", True), "console": ("cmd", "", True),
    }

    def _trace_html(self, e):
        kind = e["kind"]
        is_label = kind not in ("tx", "rx", "err", "push")
        if is_label and not self.tr_labels.isChecked():
            return None
        flt = self.tr_filter.text().strip().lower()
        if flt and flt not in e["text"].lower():
            return None
        key, prefix, bold = self.TRACE_STYLE.get(kind, ("info", "", False))
        color = T["log"].get(key, T["text"])
        ts = f"{e['t']:9.3f}"
        text = e["resp"] if (self.tr_resp.isChecked() and e["resp"] and not is_label) else e["text"]
        if kind == "rx" and text.startswith("+OK"):
            color = T["ok"]
        ind = "&nbsp;" * (2 * e["depth"])
        body = f"{prefix}{esc(text)}"
        if bold:
            body = f"<b>{body}</b>"
        return (f"<span style='color:{T['log']['ts']}'>{ts}</span> {ind}"
                f"<span style='color:{color}'>{body}</span>")

    def update_trace(self):
        tr = self.engine.trace
        if self._trace_shown > len(tr):          # trimmed or cleared
            self.render_trace()
            return
        if self._trace_shown == len(tr):
            return
        lines = [h for h in (self._trace_html(e) for e in tr[self._trace_shown:]) if h]
        self._trace_shown = len(tr)
        if lines:
            self.trace_view.append("<br>".join(lines))
        n = sum(1 for e in tr if e["kind"] == "tx")
        self.side_tabs.setTabText(self.side_tabs.indexOf(self.trace_tab), f"TC trace ({n})")

    def render_trace(self):
        self.trace_view.clear()
        self._trace_shown = 0
        self.update_trace()
        self.trace_view.moveCursor(QTextCursor.End)

    def clear_trace(self):
        self.engine.trace.clear()
        self._trace_shown = 0
        self.trace_view.clear()
        self.side_tabs.setTabText(self.side_tabs.indexOf(self.trace_tab), "TC trace")

    def _log_html(self, ts, text, level):
        return (f"<span style='color:{T['log']['ts']}'>{ts}</span> "
                f"<span style='color:{T['log'].get(level, T['text'])}'>{esc(text)}</span>")

    def log(self, text, level="info"):
        ts = time.strftime("%H:%M:%S")
        self.log_entries.append((ts, text, level))
        self.output.append(self._log_html(ts, text, level))

    def render_log(self):
        self.output.clear()
        self.output.setHtml("<br>".join(self._log_html(*e) for e in self.log_entries))
        self.output.moveCursor(QTextCursor.End)

    def on_console(self):
        line = self.console.text().strip()
        if not line:
            return
        self.console.clear()
        self.log(f"> {line}", "cmd")
        if self.worker.executing:
            self.log(f"  (after the step in progress: {self.worker.current})", "warn")

        def done(out, err):
            if err is not None:
                self._engine_crashed(err)
                return
            out = str(out)
            level = "error" if out.startswith("-") else "info"
            for l in out.splitlines() or [""]:
                self.log(l, level)
            if self.mode == "idle":
                self.refresh_tc()
            self.update_trace()
            self.update_bench_values()
        self.worker.submit(lambda: self.engine.console(line), done, line)

    def ask(self, text, buttons, want_input, proposed=""):
        if AUTO:
            return True, proposed or "AUTO"
        running = self.timer.isActive()
        self.timer.stop()
        try:
            if want_input:
                val, ok = QInputDialog.getText(self, "Sequence", text, text=proposed)
                return ok, val
            if buttons == "OK/Cancel":
                r = QMessageBox.question(self, "Sequence", text, QMessageBox.Ok | QMessageBox.Cancel)
                return r == QMessageBox.Ok, None
            QMessageBox.information(self, "Sequence", text)
            return True, None
        finally:
            if running and self.mode == "running":
                self.timer.start()

    def show_issues(self):
        self.side_tabs.setCurrentIndex(0)
        if not self.issues:
            self.log("Validation: no errors", "db")
            return
        self.log(f"Validation: {len(self.issues)} errors", "error")
        for iss in self.issues:
            step = ""
            if iss.step_id:
                for ff in self.ws.files():
                    for s in ff.sequences:
                        for _, st in s.all_steps():
                            if st.id == iss.step_id:
                                step = f" › {st.name}"
            self.log(f"  {iss.where()}{step}: {iss.message}", "error")
        self.goto_issue(self.issues[0])

    def goto_issue(self, iss):
        kind = "flow" if iss.file == self.ws.flow.name else "client"
        if (kind, iss.seq) != self.cur and self.file_by_kind(kind).seq(iss.seq):
            self.cur = (kind, iss.seq)
            self.refresh_seq_tree()
            self.refresh_steps(select_ids=[])
            self.refresh_vars()
        it = self.item_by_id.get(iss.step_id)
        if it:
            self.steps.clearSelection()
            self.reveal(it)
            it.setSelected(True)
            self.steps.setCurrentItem(it)
        self.refresh_props()

    # ------------------------------------------------------------------ files
    def _file_json(self, key):
        return json.dumps(getattr(self.ws, key).to_dict())

    def _file_name(self, key):
        return os.path.basename(self.paths[key]) if self.paths.get(key) else self.ws.client.name

    def _not_saved(self, why):
        self.log(f"Not saved: {why}", "error")
        if not AUTO:
            QMessageBox.warning(self, "Save", f"Not saved:\n{why}")
        return False

    def _may_discard(self, what, keys=FILE_KEYS):
        """Unsaved changes in these files: Save, Discard or Cancel. True when the caller may go on."""
        self.refresh_marks()
        keys = [k for k in keys if k in self.modified]
        if not keys or AUTO:
            return True
        save = QMessageBox.Save if len(keys) == 1 else QMessageBox.SaveAll
        r = QMessageBox.question(self, what, "Unsaved changes in:\n\n"
                                 + "\n".join("    " + self._file_name(k) for k in keys),
                                 save | QMessageBox.Discard | QMessageBox.Cancel, save)
        if r == save:
            return self._save(keys)
        return r == QMessageBox.Discard

    def save_file(self):
        """Save: the file of the sequence on screen, only that one. True when it is on disk."""
        if not self.editable():
            return False
        key = self.cur[0]
        self.refresh_marks()
        if self.paths[key] and key not in self.modified:
            self.log(f"{self._file_name(key)}: no changes to save", "info")
            return True
        return self._save([key])

    def save_all(self):
        """Every file with unsaved changes, the bench included."""
        if not self.editable():
            return False
        self.refresh_marks()
        if not self.modified:
            self.log("No changes to save", "info")
            return True
        return self._save(self.modified)

    def _save(self, keys):
        """Write these files; a test sequence file never saved asks its name. It stops at the first
        one not saved."""
        if not self.editable():
            return False
        for key in list(keys):
            if not self.paths[key]:
                if not self.save_as():
                    return False
            elif not (self._overwrite_ok(key) and self._write_file(key)):
                return False
        return True

    def _overwrite_ok(self, key):
        """A file changed on disk since it was opened (an editor, another TCSeq) is overwritten only
        if the user says so."""
        path = self.paths[key]
        now = files.read_text(path)
        if now is None or now == self._on_disk.get(key):
            return True
        if not AUTO:
            r = QMessageBox.question(self, "Save", f"{path}\n\nchanged on disk after TCSeq opened it. "
                                     "Saving overwrites those changes. Overwrite?",
                                     QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
            if r == QMessageBox.Yes:
                return True
        self.log(f"Not saved: {path} changed on disk after TCSeq opened it", "error")
        return False

    def _write_file(self, key):
        path = self.paths[key]
        try:
            files.write_json(path, getattr(self.ws, key).to_dict())
        except OSError as e:
            return self._not_saved(e)
        self._saved[key] = self._file_json(key)
        self._on_disk[key] = files.read_text(path)
        self.refresh_marks()
        self.log(f"Saved {path}", "db")
        return True

    def save_as(self):
        """The test sequence file with another name: the flow is one, with its place."""
        if not self.editable():
            return False
        start = self.paths["client"] or os.path.join(files.SEQ_DIR, self.ws.client.name)
        path = (os.environ.get("TCSEQ_SAVE_AS") if AUTO else
                QFileDialog.getSaveFileName(self, "Save test sequence file", start,
                                            "TCSeq test sequence files (*.tcseq)")[0])
        if not path:
            return False
        if not path.endswith(".tcseq"):
            path += ".tcseq"
        try:
            files.check_place(path, self.paths["flow"])
        except files.FilesError as e:
            return self._not_saved(e)
        before = self.ws.client.name, self.paths["client"]
        self.ws.client.name, self.paths["client"] = os.path.basename(path), path
        if not self._write_file("client"):
            self.ws.client.name, self.paths["client"] = before
            self.refresh_marks()
            return False
        for stack in (self.undo_stack, self.redo_stack):    # Undo does not bring the old name back
            for i, j in enumerate(stack):
                d = json.loads(j)
                d["client"]["name"] = self.ws.client.name
                stack[i] = json.dumps(d)
        self.refresh_vars()
        return True

    def _set_client(self, client, path):
        """Another test sequence file in the editor; the bench and the flow stay."""
        self.ws = Workspace(client, self.ws.flow, self.ws.bench)
        self.paths["client"] = path
        kept = state.load(self.ws)
        if kept:
            self.log(f"Kept values: {', '.join(kept)} start from the value kept at the last run", "db")
        self.engine.ws = self.ws
        self.cur = ("client", client.sequences[0].name if client.sequences else "")
        self.undo_stack = [self.ws.to_json()]
        self.redo_stack = []
        self._saved["client"] = self._file_json("client")       # the flow and the bench keep their changes
        self._on_disk["client"] = files.read_text(path) if path else None
        self.refresh_marks()
        self.refresh_all()
        self.revalidate()

    def new_file(self):
        if not self.editable() or not self._may_discard("New", ["client"]):
            return
        self._set_client(files.new_seq(), None)
        self.log("New test sequence file: Save gives it a name in " + files.SEQ_DIR, "info")

    def open_files(self, path=None):
        if not self.editable() or not self._may_discard("Open", ["client"]):
            return
        if not path:
            start = os.path.dirname(self.paths["client"]) if self.paths["client"] else files.SEQ_DIR
            path, _ = QFileDialog.getOpenFileName(self, "Open test sequence file", start,
                                                  "TCSeq test sequence files (*.tcseq);;All (*)")
        if not path:
            return
        try:
            client = files.load_seq(path)
            files.check_place(path, self.paths["flow"])
        except files.FilesError as e:
            self.log(f"Open: {e}", "error")
            if not AUTO:
                QMessageBox.warning(self, "Open", str(e))
            return
        self._set_client(client, path)
        self.log(f"Opened {path}", "info")

    # ------------------------------------------------------------------ execution
    def update_mode_ui(self):
        idle = self.mode == "idle"
        for a in [self.a_new, self.a_open, self.a_save, self.a_run_flow, self.a_run_seq,
                  self.a_validate, self.a_insert] + self.edit_actions:
            a.setEnabled(idle)
        paused = self.mode == "paused" and self.engine.inter is None
        self.a_run_sel.setEnabled(idle or paused)
        self.a_next.setEnabled(paused)
        self.a_undo.setEnabled(idle and len(self.undo_stack) > 1)
        self.a_redo.setEnabled(idle and bool(self.redo_stack))
        self.a_pause.setEnabled(self.mode in ("running", "paused"))
        self.a_stop.setEnabled(not idle)
        self.a_over.setEnabled(paused)
        self.a_into.setEnabled(paused)
        self.a_out.setEnabled(paused)
        self.a_pause.setText("▶  Resume" if self.mode == "paused" else "⏸  Pause")
        self.a_pause.setIconText("▶ Resume" if self.mode == "paused" else "⏸ Pause")
        for b in [self.b_insert]:
            b.setEnabled(idle)
        self.catalog.setEnabled(idle)
        self.cat_filter.setEnabled(idle)
        txt = {"idle": ("● Edit", T["dim"]), "starting": ("◌ Starting", T["dim"]),
               "running": ("▶ Running", T["running"]),
               "paused": ("⏸ Paused", T["arrow"])}[self.mode]
        self.st_mode.setText(f"<b style='color:{txt[1]}'>{txt[0]}</b>")
        for w_ in [self.seq_header] + self.header_buttons:     # during the run: the banner
            w_.setVisible(idle)
        self.update_run_banner()            # RUNNING / PAUSED / STOPPING
        self.refresh_marks()                # title, * of the unsaved files, Save as, Save all

    def start_run(self, kind):
        if not self.editable():
            return
        subset = None
        if kind == "sel":
            units = self.selected_units()
            if not units:
                self.log("Run selected: no step selected", "warn")
                return
            if len(units) > 1:
                self.log("Run selected: steps must be in the same group", "warn")
                return
            g, idx = next(iter(units.items()))
            subset = [self.cur_seq.groups[g][i] for i in idx]
            blk = analyze_blocks(subset).errors
            if blk:
                self.log("Run selected: unbalanced blocks (" + "; ".join(blk.values()) + ")", "error")
                return
            ids = {s.id for s in subset}
            issues = [i for i in self.issues if i.step_id in ids]
        else:
            issues = self.issues
        if issues:
            self.log(f"Run blocked: {len(issues)} validation errors", "error")
            self.show_issues()
            if not AUTO:
                QMessageBox.warning(self, "Validation", f"{len(issues)} validation errors.\n"
                                    "Sequences must be valid before running.")
            return
        self.engine.ws = self.ws
        label = {"flow": f"Flow › {self.ws.flow.entry}",
                 "seq": f"{self.cur_file.name} › {self.cur_seq.name}",
                 "sel": f"{len(subset or [])} steps of {self.cur_seq.name}"}[kind]
        if kind == "flow":
            self.clear_run_views()          # a new UUT: nothing of the previous ones
        self._log_from = len(self.log_entries)
        self.log(f"══ Start: {label}", "call")
        self.side_tabs.setCurrentIndex(0)
        self.run_origin = self.cur          # the view returns here when the run ends
        was_connected = self.link.connected
        seq, file = self.cur_seq, self.cur_file
        self.mode = "starting"              # until TestCore answers: no editing, no second start
        self.update_mode_ui()
        e = self.engine

        def start():
            if kind == "flow":                # the lists of the engine, in its thread
                e.results.clear()
                e.messages.clear()
                e.trace.clear()
            e.start(seq, file, kind == "flow", subset)
        self.worker.submit(start, lambda _, err: self._started(err, was_connected), "start")

    def _started(self, err, was_connected):
        if err is not None:
            self.mode = "idle"
            self.update_mode_ui()
        if isinstance(err, TcError):
            self.log(f"══ Not started: {err}", "error")
            if not AUTO:
                QMessageBox.warning(self, "TestCore", f"The run cannot start:\n{err}")
            return
        if err is not None:
            self._engine_crashed(err)
            return
        if not was_connected:
            self.refresh_bench()
        self._building = True
        for it in self.item_by_id.values():
            self._set_result(it, None)          # clear results of the previous run
            self._set_time(it, None)
        self.run_banner.setVisible(False)
        self._building = False
        self.mode = "running"
        self.view_frame = None
        self.step_until = None
        self._vars_shown = {}
        self.watch_hit = ""
        self._run_tabs(True)
        self.timer.setInterval(SPEEDS[self.speed_idx])
        self.update_mode_ui()
        self.refresh_props()
        self.refresh_vars()
        self.timer.start()

    def tick(self):
        """Advance the run in the worker. What waits for the worker (a Stop, a console line)
        goes first; the views are updated when the steps are done."""
        if self.mode != "running" or self.worker.busy:
            return
        batch = 1 if self.timer.interval() > 0 else 40
        until = self.step_until
        # no ticks while the worker advances (at full speed the timer would compete with it
        # for the interpreter): _advanced starts the timer again
        self.timer.stop()
        watches = self._watch_breaks()
        self.worker.submit(lambda: self._advance(batch, until, watches), self._advanced, "run")

    def _advance(self, batch, until, watches=()):
        """Worker thread: up to `batch` pause points, stopping where the GUI must look (end of the
        run, a Wait, a breakpoint, the end of a step over, a pause asked meanwhile, 50 ms)."""
        e = self.engine
        t0 = time.perf_counter()
        inter = e.inter is not None
        for _ in range(batch):
            if not e.advance():
                return "end"
            hit = e.check_watches(watches) if watches else ""
            if inter and e.inter is None and not e.terminating:
                return "back"               # the rows run while paused are done
            if e.in_step:
                return "wait"               # a Wait is running: nothing to check, nothing to do
            if e.inter is not None:         # the rows run while paused do not stop
                continue
            if hit:                         # stop at the next row worth a stop (not End, Else)
                after = f" (after {e.last_step.name})" if e.last_step is not None else ""
                self.watch_hit = "; ".join(x for x in (self.watch_hit, hit + after) if x)
            if e.break_here():
                self.watch_hit = ""
                return "breakpoint"
            if self.watch_hit and e.frames[-1].step.type not in self.NO_STOP:
                e.bp_note, self.watch_hit = self.watch_hit, ""
                return "watch"
            if until is not None and self.step_until is until and until(e.frames):
                return "over"       # (a Stop meanwhile ends the step over)
            if self.mode != "running" or time.perf_counter() - t0 > 0.05:
                break
        return "ok"

    def _advanced(self, res, err):
        if self.mode == "idle":
            return                          # finished meanwhile (stop, abort)
        if self.mode == "running":
            self.timer.start()
        if err is not None:
            self._engine_crashed(err)
            return
        if res == "end":
            self.finish_run()
            return
        if res == "breakpoint" and self.mode == "running":
            fr = self.engine.frames[-1]
            note = self.engine.bp_note
            self.log(f"Breakpoint: {fr.seq.name} › {fr.step.name}" + (f" ({note})" if note else ""), "warn")
            self.pause()
            return
        if res == "watch" and self.mode == "running":
            self.log(f"Break on variable: {self.engine.bp_note}", "warn")
            self.pause()
            return
        if res == "back":
            fr = self.engine.frames[-1]
            self.log(f"Run selected: done, paused again at {fr.seq.name} › {fr.step.name}", "info")
            self.pause()
            return
        if res == "over":
            self.pause()
            return
        if self.mode == "paused":           # paused while the worker was busy
            self._show_paused()
        elif self.mode == "running":
            self.update_run_views()

    def _engine_crashed(self, err):
        """An exception the engine did not expect (a bug): log it, end the run, release the bench."""
        self.log(f"Internal error of the engine: {err!r}", "error")
        for l in (getattr(err, "tcseq_traceback", "") or "").splitlines()[-12:]:
            self.log(f"  {l}", "error")
        e = self.engine
        if self.mode == "idle":
            return

        def end():
            if not e.finished:
                e.finished = True
                e.outcome = f"Error: internal error ({err})"
                e.frames = []
                e._end()
        self.worker.submit(end, lambda *_: self.finish_run(), "end of the run")

    def live_results(self):
        """Engine results; every active Sub Sequence row is Running (the path is in Executing)."""
        res = dict(self.engine.step_result)
        frames = self.engine.frames
        for i in range(len(frames) - 1):
            call = frames[i].step
            if call is not None:
                res[call.id] = ("", "Running")
        return res

    def show_banner(self):
        e = self.engine
        st = e.uut_outcome()
        u = e.uut
        color = {"Passed": T["pass"], "Failed": T["fail"], "Error": T["fail"]}.get(st, T["out"])
        serial = e.serial
        who = f"UUT {esc(serial)}" if serial else "Run"
        dur = self.fmt_time(e.elapsed)
        self.run_banner.setText(
            f"<span style='font-size:20px; font-weight:800; color:{color}'>{who} · {st.upper()}</span>"
            f"&nbsp;&nbsp;&nbsp;<span style='color:{T['dim']}'>{u['PASS']} pass · {u['FAIL']} fail · "
            f"{u['Error']} error · {u['Recorded']} recorded"
            + (f" · <span style='color:{T['log']['warn']}'>{u['forced']} forced</span>" if u.get("forced") else "")
            + (f" · <span style='color:{T['log']['warn']}'>{u['interactive']} interactive</span>"
               if u.get("interactive") else "")
            + (f" · <span style='color:{T['log']['warn']}'>{u['Tripped']} tripped</span>" if u.get("Tripped") else "")
            + f" · {dur}</span>")
        self.run_banner.setStyleSheet(f"background:{T['base']}; border:1px solid {color}; "
                                      f"border-left:6px solid {color}; padding:6px 10px;")
        self.run_banner.setToolTip("Click to close")
        self.run_banner.setCursor(Qt.PointingHandCursor)
        self.run_banner.setVisible(True)

    def _banner_clicked(self, ev):
        """The result of the run closes with a click; during a run the banner stays."""
        if self.mode == "idle":
            self.run_banner.setVisible(False)

    def update_run_banner(self):
        """During a run the banner at the top says what is running: the UUT and the state, where
        (sequence › step ▸ sub sequence › step) and the loops (iteration / total). At the end
        show_banner puts the result in the same place."""
        e = self.engine
        frames = e.frames
        if self.mode == "idle" or not frames or self.worker.executing:
            return
        self.run_banner.setToolTip("")
        self.run_banner.unsetCursor()
        if e.terminating:
            state, color = "STOPPING", T["log"]["warn"]
        else:
            state, color = ("PAUSED" if self.mode == "paused" else "RUNNING"), T["running"]
        who = f"UUT {esc(e.serial)}" if e.serial else esc(frames[0].seq.name)
        u = e.uut
        counts = (f"{u['PASS']} pass · {u['FAIL']} fail · {u['Error']} error"
                  + (f" · {u['interactive']} interactive" if u.get("interactive") else "")
                  + (f" · {u['Tripped']} tripped" if u.get("Tripped") else "") + f" · {self.fmt_time(e.elapsed)}")
        if e.inter is not None:
            state = "RUN SELECTED"
        parts = []
        for i, fr in enumerate(frames):
            col = T["arrow"] if i == len(frames) - 1 else T["arrow2"]
            step = esc(fr.step.name) if fr.step is not None else ""
            shown = (self.kind_of(fr.file), fr.seq.name) == self.cur
            name = (f"<u style='color:{T['text']}'>{esc(fr.seq.name)}</u>" if shown
                    else f"<span style='color:{T['dim']}'>{esc(fr.seq.name)}</span>")
            parts.append(f"{name} › <b style='color:{col}'>{step}</b>")
        sep = f"&nbsp;&nbsp;<span style='color:{T['faint']}'>▸</span>&nbsp;&nbsp;"
        loops = []
        for fr in frames:
            for name, k, n in fr.loops.values():
                loops.append(f"{esc(name)} <b>{k}/{n}</b>" if n is not None else f"{esc(name)} <b>{k}</b>")
            if fr.iteration and fr.step is not None:
                loops.append(f"{esc(fr.step.name)} <b>{fr.iteration[0]}/{fr.iteration[1]}</b>")
        dot = f"&nbsp;&nbsp;<span style='color:{T['faint']}'>·</span>&nbsp;&nbsp;"
        self.run_banner.setText(
            f"<span style='font-size:20px; font-weight:800; color:{color}'>{who} · {state}</span>"
            f"&nbsp;&nbsp;&nbsp;<span style='color:{T['dim']}'>{counts}</span><br>"
            + sep.join(parts)
            + (f"<br><span style='color:{T['dim']}'>loop</span>&nbsp;&nbsp;" + dot.join(loops) if loops else ""))
        self.run_banner.setStyleSheet(f"background:{T['base']}; border:1px solid {color}; "
                                      f"border-left:6px solid {color}; padding:6px 10px;")
        self.run_banner.setVisible(True)

    def update_run_views(self, follow=True):
        frames = self.engine.frames
        if not frames:
            return
        if follow:
            self.view_frame = None          # the grid shows where the run is
        fr = self._frame_for_view()
        kind = self.kind_of(fr.file)
        if (kind, fr.seq.name) != self.cur:
            self.cur = (kind, fr.seq.name)
            self.refresh_seq_tree()
            self.refresh_steps(select_ids=[])
            self.refresh_vars()
            self.refresh_props()
        self.update_highlight()
        self._building = True
        live = self.live_results()
        times = self.engine.step_time
        for sid, it in self.item_by_id.items():
            self._set_result(it, live.get(sid))     # None clears results of the previous run
            self._set_time(it, times.get(sid))
        self._building = False
        self.update_run_banner()
        self.update_trace()
        self.update_stack()
        self.update_var_values()
        self.update_results()
        self.update_messages()
        self.update_bench_values()
        self.update_mode_ui()

    def _restore_bg(self, it):
        d = it.data(C_BP, STEP_ROLE)
        if not d:
            return
        if d[0] == "group":
            for c in range(NCOL):
                it.setBackground(c, brush("group_bg"))
        elif d[2] < len(self.cur_seq.groups[d[1]]):
            self._paint_row_bg(it, self.cur_seq.groups[d[1]][d[2]])
            self._mark_issues()

    def _visible_item(self, it):
        res, p = it, it.parent()
        while p is not None:
            if not p.isExpanded():
                res = p
            p = p.parent()
        return res

    def update_highlight(self):
        self._building = True
        for it in self._hl:
            it.setData(C_BP, CUR_ROLE, 0)
            self._restore_bg(it)
        self._hl = []
        frames = self.engine.frames
        if frames:
            idx = self.view_frame if self.view_frame is not None else len(frames) - 1
            fr = frames[idx]
            if fr.step is not None and (self.kind_of(fr.file), fr.seq.name) == self.cur:
                it = self.item_by_id.get(fr.step.id)
                if it is not None:
                    if self.mode == "paused":
                        self.reveal(it)
                    vis = self._visible_item(it)
                    kind = 1 if idx == len(frames) - 1 else 2
                    vis.setData(C_BP, CUR_ROLE, kind)
                    for c in range(NCOL):
                        vis.setBackground(c, brush("current" if kind == 1 else "caller"))
                    self.steps.scrollToItem(vis)
                    self._hl.append(vis)
        self._building = False

    def update_stack(self):
        self._building = True
        self.stack_list.blockSignals(True)
        self.stack_list.clear()
        frames = self.engine.frames
        if not frames:
            it = QListWidgetItem("— no run in progress —")
            it.setFlags(Qt.NoItemFlags)
            self.stack_list.addItem(it)
        for i in range(len(frames) - 1, -1, -1):
            fr = frames[i]
            pos = f"{fr.group} #{fr.pc + 1} {fr.step.name if fr.step else ''}"
            it = QListWidgetItem(f"{'➜ ' if i == len(frames) - 1 else '   '}{fr.seq.name} · {pos}")
            it.setToolTip(fr.file.name)
            it.setData(Qt.UserRole, i)
            self.stack_list.addItem(it)
            if (self.view_frame is None and i == len(frames) - 1) or self.view_frame == i:
                it.setSelected(True)
        self.stack_list.blockSignals(False)
        self._building = False

    # ---- breaks on variables: Engine.check_watches reads them after every step
    WHEN_RE = re.compile(r"^\s*(==|!=|>=|<=|=|>|<)\s*(.+?)\s*$")

    def _var_key(self, sc, name, file=None, seq=None):
        """Which variable: Params and Locals of a sequence, FileVars of a file, BenchVars."""
        file = file or self.cur_file.name
        seq = seq or self.cur_seq.name
        if sc in ("Params", "Locals"):
            return (sc, file, seq, name)
        return (sc, file, None, name) if sc == "FileVars" else (sc, None, None, name)

    def _when_error(self, when):
        """None if the When text is right: empty (change) or a comparison with an expression."""
        if not when.strip():
            return None
        m = self.WHEN_RE.match(when)
        if not m:
            return "empty (break on change) or a comparison: > 30, == 0, != Locals.last"
        return validate_expr(m.group(2), scope_names(self.ws, self.cur_seq))

    def set_var_break(self, sc, name, on, when):
        """Break on the variable sc.name of the shown sequence. Returns the error text or None."""
        err = self._when_error(when)
        if err:
            self.log(f"Break on {sc}.{name}: {err}", "warn")
            self.refresh_vars()
            return err
        m = self.WHEN_RE.match(when)
        when = f"{'==' if m.group(1) == '=' else m.group(1)} {m.group(2)}" if m else ""
        key = self._var_key(sc, name)
        if on or when:
            self.var_breaks[key] = {"on": bool(on), "when": when}
        else:
            self.var_breaks.pop(key, None)
        self.refresh_vars()
        return None

    def _watch_breaks(self):
        """The active breaks as the engine reads them (Engine.check_watches; copies for the worker)."""
        out = []
        for (sc, file, seq, name), b in self.var_breaks.items():
            if not b["on"]:
                continue
            ref = f"{sc}.{name}"
            m = self.WHEN_RE.match(b["when"])
            out.append({"id": f"{sc}|{file}|{seq}|{name}", "file": file, "seq": seq,
                        "expr": f"{ref} {m.group(1)} {m.group(2)}" if m else ref,
                        "brk": "true" if m else "change"})
        return out

    def _vars_now(self):
        """Value texts of the variables where the run is (innermost frame of each sequence)."""
        e = self.engine
        out = {}
        for fr in e.frames:
            for sc in ("Params", "Locals"):
                for n, v in e._store(fr, sc).items():
                    out[(sc, fr.file.name, fr.seq.name, n)] = format_value(v)
        for fname, d in e.file_globals.items():
            for n, v in d.items():
                out[("FileVars", fname, None, n)] = format_value(v)
        for n, v in e.bench_vars.items():
            out[("BenchVars", None, None, n)] = format_value(v)
        return out

    def _watch_sync(self):
        """Before the run goes on from a pause: what the operator changed in the pause (a value
        typed in Variables, a console line, rows run with Ctrl+R) is the new starting point, and
        what is red at the next pause is what changed from here."""
        if self.engine.frames and not self.worker.busy:
            self.engine.check_watches(self._watch_breaks())
            self.watch_hit = ""
            self._vars_shown = self._vars_now()

    def _var_red(self, key, text):
        prev = self._vars_shown.get(key)
        return prev is not None and prev != text

    def _run_tabs(self, running):
        """During a run the left tabs are Call stack | Sequences (the Steps to insert are of no use);
        at the end the tab that was open comes back."""
        lt = self.left_tabs
        if running:
            self._left_before = lt.currentWidget()
            lt.setTabVisible(lt.indexOf(self.stack_tab), True)
            lt.setTabVisible(lt.indexOf(self.steps_tab), False)
            lt.setCurrentWidget(self.stack_tab)
        else:
            lt.setTabVisible(lt.indexOf(self.steps_tab), True)
            lt.setTabVisible(lt.indexOf(self.stack_tab), False)
            before = getattr(self, "_left_before", None)
            lt.setCurrentWidget(before if before in (self.seq_tab, self.steps_tab) else self.seq_tab)

    def on_stack_selected(self):
        if self._building or self.mode == "idle":
            return
        items = self.stack_list.selectedItems()
        if not items or items[0].data(Qt.UserRole) is None:
            return
        i = items[0].data(Qt.UserRole)
        self.view_frame = None if i == len(self.engine.frames) - 1 else i
        fr = self.engine.frames[i]
        kind = self.kind_of(fr.file)
        if (kind, fr.seq.name) != self.cur:
            self.cur = (kind, fr.seq.name)
            self.refresh_seq_tree()
            self.refresh_steps(select_ids=[])
            self.refresh_props()
        self.refresh_vars()
        self.update_highlight()

    def pause(self):
        self.step_until = None              # a breakpoint or a pause ends a step
        self.view_frame = None              # a pause shows where the run is
        self.mode = "paused"
        self.timer.stop()
        self.update_mode_ui()
        if not self.worker.executing:       # otherwise when the step in progress ends (_advanced)
            self._show_paused()

    def _show_paused(self):
        self.update_run_views(follow=False)
        self.refresh_vars()

    def toggle_pause(self):
        if self.mode == "running":
            self.pause()
        elif self.mode == "paused":
            self._watch_sync()
            self.mode = "running"
            self.view_frame = None
            self.refresh_vars()
            self.update_mode_ui()
            self.timer.start()

    # Stepping, as in the debuggers of code. The highlighted row is the next to run.
    #   F11 into  the next row that runs, wherever it is: inside a call, inside a For, one
    #             iteration of a step with a loop
    #   F10 over  the next row of this sequence: a call runs whole, a step with a loop runs every
    #             iteration, a For / While / If goes to the first row it runs
    #   Shift+F11 out  the rest of this sequence, then the row after the call
    # No stop on End and Else (nothing to see there). A breakpoint on the way stops the run.
    # The grid always shows where the run is.
    NO_STOP = ("End", "Else")

    def _step(self, left):
        """Run until left(frames) and the run is on a row worth a stop."""
        if self.mode != "paused" or self.worker.busy or not self.engine.frames:
            return
        self.step_until = lambda frames: left(frames) and frames[-1].step.type not in self.NO_STOP
        self._watch_sync()
        self.mode = "running"
        self.view_frame = None
        self.update_mode_ui()
        self.timer.start()

    def step_into(self):
        self._step(lambda frames: True)

    def step_over(self):
        if not self.engine.frames:
            return
        fr = self.engine.frames[-1]
        at = (fr.group, fr.pc)
        self._step(lambda frames: not any(f is fr for f in frames)
                   or (frames[-1] is fr and (fr.group, fr.pc) != at))

    def step_out(self):
        if not self.engine.frames:
            return
        fr = self.engine.frames[-1]
        self._step(lambda frames: not any(f is fr for f in frames))

    def run_selected(self):
        """Ctrl+R. Idle: a run of the selected steps. Paused: the selected rows of the paused
        sequence run in the context of the run (its variables, its loop values); then the run is
        paused again where it was. Whole blocks only; breakpoints do not stop them. Their results
        and messages are recorded (Interactive), not counted in the UUT outcome."""
        if self.mode == "idle":
            self.start_run("sel")
            return
        e = self.engine
        if self.mode != "paused" or self.worker.busy or not e.frames or e.inter is not None:
            return
        fr = e.frames[-1]
        if self.view_frame is not None or (self.kind_of(fr.file), fr.seq.name) != self.cur:
            self.log(f"Run selected: only steps of {fr.seq.name}, where the run is paused", "warn")
            return
        if e.in_step:
            self.log("Run selected: the run is inside a Wait: go to the next step first", "warn")
            return
        units = self.selected_units()
        if not units:
            self.log("Run selected: no step selected", "warn")
            return
        if len(units) > 1:
            self.log("Run selected: steps must be in the same group", "warn")
            return
        g, idx = next(iter(units.items()))
        subset = [self.cur_seq.groups[g][i] for i in idx]
        blk = analyze_blocks(subset).errors
        if blk:
            self.log("Run selected: unbalanced blocks (" + "; ".join(blk.values()) + ")", "error")
            return
        ids = {x.id for x in subset}
        issues = [i for i in self.issues if i.step_id in ids]
        if issues:
            self.log(f"Run selected: {len(issues)} validation errors", "error")
            self.show_issues()
            return
        self.log(f"Run selected while paused: {len(subset)} step(s) of {fr.seq.name}", "call")
        self._watch_sync()
        e.run_interactive(g, subset)
        self.mode = "running"
        self.step_until = None
        self.view_frame = None
        self.update_mode_ui()
        self.timer.start()

    def set_next_here(self):
        """Ctrl+Shift+F10, in pause: the run goes on from the selected row. Nothing runs; the
        rows in between are not executed. Same sequence, same group, same block."""
        e = self.engine
        if self.mode != "paused" or self.worker.busy or not e.frames or e.inter is not None:
            return
        fr = e.frames[-1]
        sel = self.selected_steps()
        if self.view_frame is not None or (self.kind_of(fr.file), fr.seq.name) != self.cur or len(sel) != 1:
            self.log(f"Next step here: select one step of {fr.seq.name}, where the run is paused", "warn")
            return
        g, i, s = sel[0]
        why = e.jump_refusal(g, i)
        if why:
            self.log(f"Next step here: {why}", "warn")
            return
        self.log(f"Next step here: {fr.step.name} → {s.name}", "warn")
        e.set_next(i)

        def moved(_, err):
            if err is not None:
                self._engine_crashed(err)
            elif e.finished:
                self.finish_run()
            elif self.mode == "paused":
                self._show_paused()
        self.worker.submit(e.advance, moved, "next step")

    def stop_run(self):
        """Stop (then Abort). In the worker, after the step in progress: a step waiting for an
        instrument ends with the instrument's timeout. A Python function is ended at once."""
        if self.mode == "idle":
            return
        again = self.engine.terminating
        self.step_until = None              # a Stop ends a step over: the Cleanup runs to its end
        if self.engine.python.stop():
            self.log("Stop: the function of the Python step in progress is ended", "warn")
            if not again:                   # the engine stops the run by itself: Cleanup, then the end
                self.mode = "running"
                self.update_mode_ui()
                self.timer.start()          # (it was stopped, if the run was going to pause)
                return
        elif self.worker.executing:
            self.log(f"Stop: after the step in progress ({self.worker.current})", "warn")

        def done(_, err):
            if self.mode == "idle":
                return
            if err is not None:
                self._engine_crashed(err)
                return
            if self.engine.finished:
                self.finish_run()
                return
            self.mode = "running"
            self.update_mode_ui()
            self.timer.start()
        self.worker.submit(self.engine.terminate, done, "stop")

    def finish_run(self):
        self.timer.stop()
        self.mode = "idle"
        self.step_until = None
        self.view_frame = None
        out = self.engine.outcome
        good = out.startswith("Passed")
        self.log(f"══ Run finished: {out}", "db" if good else "error")
        self.show_banner()
        self.run_report()
        origin = getattr(self, "run_origin", None)
        if origin and origin != self.cur and self.file_by_kind(origin[0]).seq(origin[1]):
            self.cur = origin
            self.refresh_seq_tree()
            self.refresh_steps(select_ids=[])
        if getattr(self.engine, "kept", None):
            try:
                path = state.save(self.ws)
                self.log("Kept for the next run: " + ", ".join(self.engine.kept) + f"  (saved in {path})", "db")
            except OSError as e:
                self.log(f"Kept values not saved: {e}", "error")
        diary = self.write_diary()
        if self.engine.recorder is not None:
            self.log(f"Run #{self.engine.run_id} written to the results database ({db.DB_PATH})"
                     + (f"; diary: {diary}" if diary else ""), "db")
        self.update_results()
        self.update_messages()
        self.update_trace()
        self.refresh_tc()
        self.update_stack()
        self.update_highlight()
        self.update_run_banner()
        self._run_tabs(False)
        self.refresh_vars()
        self.refresh_props()
        self._building = True
        for sid, it in self.item_by_id.items():
            r = self.engine.step_result.get(sid)
            if r is not None:
                self._set_result(it, r)
            self._set_time(it, self.engine.step_time.get(sid))
        self._building = False
        self.update_mode_ui()


def main():
    import sys
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setFont(QFont("Segoe UI", 9))
    prefs = gui_prefs.load()
    theme = prefs.get("theme") if prefs.get("theme") in ("dark", "light") else "dark"
    apply_theme(app, theme)
    try:
        ws, paths, note = load_files(sys.argv[1] if len(sys.argv) > 1 else None, prefs.get("last_file"))
    except files.FilesError as e:
        QMessageBox.critical(None, "TCSeq", f"The bench cannot be loaded:\n{e}")
        sys.exit(1)
    w = EditorWindow(theme, ws, paths)
    if note:
        w.log(note, "warn")
    geo = prefs.get("geometry")
    if not (isinstance(geo, str) and w.restoreGeometry(QByteArray.fromHex(geo.encode()))):
        fit_to_screen(app, w)
    w.show()
    w.apply_view_prefs(prefs)           # after show: panel sizes on the window at its size
    sys.exit(app.exec())


def load_files(path=None, last=None):
    """(workspace, paths, note): the bench and the flow from their folder, and the test sequence file asked
    for (path: an error if it cannot be read), else the last one used, else a new one (note says
    why when the last one could not be opened)."""
    flow, flow_path, bench, bench_path = files.load_bench()
    note = ""
    client = None
    if path:
        client = files.load_seq(path)
        files.check_place(path, flow_path)
    elif isinstance(last, str) and last:
        try:
            files.check_place(last, flow_path)
            client, path = files.load_seq(last), last
        except files.FilesError as e:
            note = f"The last file used cannot be opened: {e}"
    if client is None:
        client, path = files.new_seq(), None
    ws = Workspace(client, flow, bench)
    return ws, {"client": path, "flow": flow_path, "bench": bench_path}, note


def fit_to_screen(app, w):
    """Size the window to the screen under the mouse (max 92%) and center it there."""
    from PySide6.QtGui import QCursor
    screen = app.screenAt(QCursor.pos()) or app.primaryScreen()
    avail = screen.availableGeometry()
    width = min(1680, int(avail.width() * 0.92))
    height = min(980, int(avail.height() * 0.92))
    w.resize(width, height)
    w.move(avail.x() + (avail.width() - width) // 2,
           avail.y() + (avail.height() - height) // 2)
    if avail.width() < 1400 or avail.height() < 800:
        w.setWindowState(w.windowState() | Qt.WindowMaximized)
