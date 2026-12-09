"""Crash diagnostics for INAES.

Windowed (frozen) builds have no console, so a native crash (for example inside
Qt WebEngine) or an unhandled exception used to leave no trace. This module
writes such events to a small, always-on crash log:

    <temp dir>/inaes_desktop_crash.log   (override: INAES_CRASH_LOG_FILE)

What is recorded:
- one header line per launch (time, platform, Python, PySide6/Qt versions);
- native crashes via ``faulthandler`` (Python stack of every thread);
- unhandled Python exceptions (main thread and worker threads);
- Qt warnings, criticals and fatals (capped per launch);
- Qt WebEngine render-process terminations (see ``log_event``).

Nothing here changes how the app computes or displays results.
"""
from __future__ import annotations

import faulthandler
import os
import platform
import sys
import tempfile
import threading
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

_MAX_BYTES_BEFORE_ROTATE = 2 * 1024 * 1024
_MAX_QT_MESSAGES_PER_LAUNCH = 300

_fh: TextIO | None = None
_path: Path | None = None
_lock = threading.Lock()
_qt_count = 0
_prev_qt_handler: Any = None
_qt_handler_installed = False


def crash_log_path() -> Path:
    custom = str(os.environ.get("INAES_CRASH_LOG_FILE", "") or "").strip()
    if custom:
        return Path(custom).expanduser()
    return Path(tempfile.gettempdir()) / "inaes_desktop_crash.log"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log_event(message: str) -> None:
    """Append one line to the crash log (no-op if it is not open)."""
    fh = _fh
    if fh is None:
        return
    try:
        with _lock:
            fh.write(f"[{_now()}] {message}\n")
            fh.flush()
    except Exception:
        pass


def _versions_line() -> str:
    parts = [
        f"platform={platform.platform()}",
        f"python={platform.python_version()}",
        f"frozen={bool(getattr(sys, 'frozen', False))}",
    ]
    try:
        import PySide6
        from PySide6.QtCore import qVersion

        parts.append(f"PySide6={PySide6.__version__}")
        parts.append(f"Qt={qVersion()}")
    except Exception:
        pass
    return " | ".join(parts)


def _excepthook(exc_type, exc, tb) -> None:
    text = "".join(traceback.format_exception(exc_type, exc, tb)).rstrip()
    log_event("UNHANDLED EXCEPTION\n" + text)
    try:
        _orig_excepthook(exc_type, exc, tb)
    except Exception:
        pass


def _thread_excepthook(args) -> None:
    text = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)).rstrip()
    name = getattr(args.thread, "name", "?")
    log_event(f"UNHANDLED EXCEPTION in thread {name}\n" + text)
    try:
        _orig_thread_excepthook(args)
    except Exception:
        pass


_orig_excepthook = sys.excepthook
_orig_thread_excepthook = threading.excepthook


def _qt_message_handler(mode, context, message) -> None:
    global _qt_count
    try:
        from PySide6.QtCore import QtMsgType

        level = {
            QtMsgType.QtWarningMsg: "QT-WARNING",
            QtMsgType.QtCriticalMsg: "QT-CRITICAL",
            QtMsgType.QtFatalMsg: "QT-FATAL",
        }.get(mode)
        if level is not None:
            if mode == QtMsgType.QtFatalMsg or _qt_count < _MAX_QT_MESSAGES_PER_LAUNCH:
                _qt_count += 1
                category = str(getattr(context, "category", "") or "")
                prefix = f"{level} [{category}]" if category and category != "default" else level
                log_event(f"{prefix} {message}")
                if _qt_count == _MAX_QT_MESSAGES_PER_LAUNCH:
                    log_event("(further Qt messages in this launch are not recorded)")
    except Exception:
        pass
    prev = _prev_qt_handler
    if prev is not None:
        try:
            prev(mode, context, message)
        except Exception:
            pass
    else:
        # Default Qt behaviour: print to stderr when a console exists.
        try:
            if sys.stderr is not None:
                sys.stderr.write(f"{message}\n")
        except Exception:
            pass


def install_crash_logging() -> Path | None:
    """Open the crash log and install the hooks. Safe to call once at startup."""
    global _fh, _path, _prev_qt_handler, _qt_handler_installed
    if _fh is not None:
        return _path
    path = crash_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > _MAX_BYTES_BEFORE_ROTATE:
            old = path.with_name(path.name + ".old")
            try:
                if old.exists():
                    old.unlink()
                path.rename(old)
            except Exception:
                pass
        fh = open(path, "a", encoding="utf-8", errors="replace")
    except Exception:
        return None
    _fh = fh
    _path = path
    log_event(f"=== INAES start | {_versions_line()}")
    try:
        faulthandler.enable(file=fh, all_threads=True)
    except Exception:
        pass
    sys.excepthook = _excepthook
    threading.excepthook = _thread_excepthook
    try:
        from PySide6.QtCore import qInstallMessageHandler

        _prev_qt_handler = qInstallMessageHandler(_qt_message_handler)
        _qt_handler_installed = True
    except Exception:
        pass
    return path


def detach_qt_message_handler() -> None:
    """Restore Qt's previous message handler (call when the app is quitting)."""
    global _qt_handler_installed
    if not _qt_handler_installed:
        return
    try:
        from PySide6.QtCore import qInstallMessageHandler

        qInstallMessageHandler(_prev_qt_handler)
    except Exception:
        pass
    _qt_handler_installed = False


def watch_web_view(view: Any, label: str = "") -> None:
    """Record Qt WebEngine render-process terminations of ``view`` (once per view)."""
    if getattr(view, "_inaes_crash_watch", False):
        return
    try:
        page = view.page()
        name = label or str(view.objectName() or type(view).__name__)

        def _on_terminated(status, code, _name=name) -> None:
            log_event(f"WEBENGINE render process terminated | view={_name} | status={status} | exit_code={code}")

        page.renderProcessTerminated.connect(_on_terminated)
        view._inaes_crash_watch = True
    except Exception:
        pass
