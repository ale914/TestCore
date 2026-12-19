"""Dark / light themes. All UI colors come from T (the active theme)."""

from PySide6.QtGui import QColor, QPalette

THEMES = {
    "dark": {
        "window": "#1e1f22", "base": "#26282c", "alt": "#2a2c31", "button": "#2b2d31",
        "text": "#dcdfe4", "dim": "#8b9099", "faint": "#5c616b", "border": "#3a3d43",
        "hover": "#34373d", "sel": "#2f5d9e", "sel_text": "#ffffff",
        "header_bg": "#141518", "header_fg": "#7d838d",
        "group_bg": "#353944", "group_fg": "#e6e9ee",
        "groups": {"Setup": "#6cb6ff", "Main": "#4fd1a1", "Cleanup": "#ff9e64"},
        "bracket": "#9d7cd8", "branch": "#8b9099", "running": "#7cc4ff",
        "current": "#1c3d5c", "caller": "#1a2b3c", "bp_row": "#3e2427", "bp_dot": "#f0474b",
        "arrow": "#7cc4ff", "arrow2": "#4f8fc4",
        "err_bg": "#4a2227", "err_fg": "#ff8a80", "ok": "#4fd1a1",
        "pass": "#4fd1a1", "fail": "#ff6b6b", "live": "#7cc4ff", "out": "#ff9e64",
        "disabled": "#6b7079", "code_bg": "#17181b", "code_fg": "#d4e0f0",
        "skip": "#e3b341", "comment": "#6a9955",
        "cat": {"hw": "#6cb6ff", "meas": "#4fd1a1", "data": "#e3b341", "flow": "#c792ea",
                "call": "#ff9e64", "misc": "#a0a6b0", "db": "#4fd1a1"},
        "scope": {"Params": "#3a2f22", "Locals": "#1f2f40", "FileVars": "#1f3527", "BenchVars": "#2e2640"},
        "log": {"info": "#dcdfe4", "warn": "#e3b341", "error": "#ff6b6b", "event": "#c792ea",
                "db": "#4fd1a1", "call": "#ff9e64", "cmd": "#7cc4ff", "ts": "#5c616b"},
    },
    "light": {
        "window": "#f3f4f6", "base": "#ffffff", "alt": "#f7f8fa", "button": "#ffffff",
        "text": "#111827", "dim": "#6b7280", "faint": "#9ca3af", "border": "#d6d9df",
        "hover": "#e8edf7", "sel": "#2f6fca", "sel_text": "#ffffff",
        "header_bg": "#cfd5df", "header_fg": "#374151",
        "group_bg": "#eceff5", "group_fg": "#1f2937",
        "groups": {"Setup": "#1f6fb2", "Main": "#0b8457", "Cleanup": "#c0560c"},
        "bracket": "#8e5bb5", "branch": "#6b7280", "running": "#1769aa",
        "current": "#d3e9fb", "caller": "#eaf3fb", "bp_row": "#fde8e8", "bp_dot": "#d92d20",
        "arrow": "#1769aa", "arrow2": "#6a9cc9",
        "err_bg": "#fde2e1", "err_fg": "#b42318", "ok": "#0b8457",
        "pass": "#0b8457", "fail": "#b42318", "live": "#1d4ed8", "out": "#c0560c",
        "disabled": "#a3a3a3", "code_bg": "#f5f7fb", "code_fg": "#1f2937",
        "skip": "#b45309", "comment": "#2e7d32",
        "cat": {"hw": "#1f6fb2", "meas": "#0b8457", "data": "#8a6100", "flow": "#7d3c98",
                "call": "#c0560c", "misc": "#555555", "db": "#0b8457"},
        "scope": {"Params": "#fdf1e1", "Locals": "#e9f2fb", "FileVars": "#eaf6ea", "BenchVars": "#f1ecf9"},
        "log": {"info": "#111827", "warn": "#b45309", "error": "#b42318", "event": "#7c3aed",
                "db": "#0b8457", "call": "#c0560c", "cmd": "#1d4ed8", "ts": "#9ca3af"},
    },
}

T = dict(THEMES["dark"])


def apply_theme(app, name):
    T.clear()
    T.update(THEMES[name])
    c = QColor
    p = QPalette()
    for role, key in [(QPalette.Window, "window"), (QPalette.WindowText, "text"),
                      (QPalette.Base, "base"), (QPalette.AlternateBase, "alt"),
                      (QPalette.ToolTipBase, "base"), (QPalette.ToolTipText, "text"),
                      (QPalette.Text, "text"), (QPalette.Button, "button"),
                      (QPalette.ButtonText, "text"), (QPalette.Highlight, "sel"),
                      (QPalette.HighlightedText, "sel_text"), (QPalette.PlaceholderText, "faint"),
                      (QPalette.Link, "live")]:
        p.setColor(role, c(T[key]))
    for role in (QPalette.Text, QPalette.WindowText, QPalette.ButtonText):
        p.setColor(QPalette.Disabled, role, c(T["disabled"]))
    p.setColor(QPalette.Disabled, QPalette.Base, c(T["window"]))
    p.setColor(QPalette.Light, c(T["border"]))
    p.setColor(QPalette.Mid, c(T["border"]))
    p.setColor(QPalette.Dark, c(T["window"]))
    app.setPalette(p)
    app.setStyleSheet(f"""
        QToolTip {{ color:{T['text']}; background:{T['base']}; border:1px solid {T['border']}; padding:3px; }}
        QTabWidget::pane {{ border:1px solid {T['border']}; top:-1px; }}
        QTabBar::tab {{ padding:4px 12px; color:{T['dim']}; background:{T['window']};
                        border:1px solid {T['border']}; border-bottom:none; margin-right:1px; }}
        QTabBar::tab:selected {{ color:{T['text']}; background:{T['base']}; }}
        QTabBar::tab:hover {{ color:{T['text']}; }}
        QHeaderView::section {{ background:{T['header_bg']}; color:{T['header_fg']}; border:none;
                                border-right:1px solid {T['border']}; border-bottom:2px solid {T['border']};
                                padding:3px 5px; font-weight:600; }}
        QToolBar {{ border:none; spacing:2px; padding:3px; background:{T['window']}; }}
        QToolBar QToolButton {{ padding:3px 9px; border-radius:3px; }}
        QToolBar QToolButton:hover {{ background:{T['hover']}; }}
        QToolBar QToolButton:disabled {{ color:{T['faint']}; }}
        QSplitter::handle {{ background:{T['border']}; }}
        QTreeView, QTableView, QListView, QTextEdit {{ border:1px solid {T['border']}; }}
        QMenuBar {{ background:{T['window']}; }}
        QMenuBar::item:selected {{ background:{T['hover']}; }}
        QStatusBar {{ color:{T['dim']}; }}
        QLineEdit#code, QPlainTextEdit#code {{ background:{T['code_bg']}; color:{T['code_fg']};
            border:1px solid {T['border']}; border-left:3px solid {T['cat']['data']};
            border-radius:2px; selection-background-color:{T['sel']}; }}
        QLineEdit#code:focus, QPlainTextEdit#code:focus {{ border-color:{T['sel']};
            border-left:3px solid {T['cat']['data']}; }}
        #CheckResult {{ font-family:Consolas; font-size:11px; }}
        #FuncCard {{ padding:0 0 2px 2px; }}
        #TitleBar {{ background:{T['header_bg']}; border-bottom:1px solid {T['border']}; }}
        #TitleBar QMenuBar {{ background:transparent; border:none; }}
        #TitleBar QMenuBar::item {{ background:transparent; padding:6px 9px; color:{T['text']}; }}
        #TitleBar QMenuBar::item:selected {{ background:{T['hover']}; border-radius:4px; }}
        #TitleLogo {{ color:{T['cat']['call']}; font-weight:800; padding-right:6px; }}
        #TitleText {{ color:{T['dim']}; }}
        #WinBtn, #WinClose {{ border:none; background:transparent; color:{T['text']}; font-size:13px; }}
        #WinBtn:hover {{ background:{T['hover']}; }}
        #WinClose:hover {{ background:#e81123; color:#ffffff; }}
    """)
