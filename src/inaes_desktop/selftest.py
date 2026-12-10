"""Scripted end-to-end self-test of the real (frozen) INAES app.

Dormant in normal use: ``app.run`` only calls ``schedule_selftest`` when the
environment variable ``INAES_SELFTEST_OUT`` is set. It is meant for CI, where it
drives the built executable through the same path a user follows:

    RAW file -> Analyze RAW (Vali) -> Use analyzed file
    -> Freezing Curves -> Compare Samples FC -> Frozen Fraction

and checks, for every plot tab, that the analysis status is OK, that the Plotly
plots render inside Qt WebEngine (Plotly's "WebGL is not supported" notice
counts as a failure) and that a zoom is applied and changes the screen pixels.

Environment:
    INAES_SELFTEST_OUT      output folder (result JSON, log, screenshots)  [required]
    INAES_SELFTEST_RAW      RAW Micro-PINGUIN CSV to analyze               [required]
    INAES_SELFTEST_TIMEOUT  overall timeout in seconds (default 420)

Exit codes: 0 = passed, 2 = a check failed, 3 = timeout. A native crash ends
the process with the OS crash code; details go to the crash log.
"""
from __future__ import annotations

import json
import os
import platform
import time
import traceback
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QApplication, QTabWidget, QWidget

_PLOT_STATE_JS = """
(function () {
  var d = document.querySelector('.js-plotly-plot');
  var body = (document.body && document.body.innerText) || '';
  var noWebgl = !!document.querySelector('.no-webgl') || body.indexOf('WebGL is not supported') >= 0;
  if (!d || !d._fullLayout) { return JSON.stringify({ready: false, no_webgl: noWebgl}); }
  var xr = (d._fullLayout.xaxis && d._fullLayout.xaxis.range) || null;
  return JSON.stringify({
    ready: true,
    traces: (d.data || []).length,
    svg: document.querySelectorAll('.main-svg').length,
    canvas: document.querySelectorAll('canvas').length,
    no_webgl: noWebgl,
    xrange: xr
  });
})();
"""


class _SelfTestFailed(Exception):
    pass


class _SelfTest:
    def __init__(self, app: QApplication, win: QWidget) -> None:
        self.app = app
        self.win = win
        self.out = Path(os.environ["INAES_SELFTEST_OUT"]).expanduser()
        self.out.mkdir(parents=True, exist_ok=True)
        self.raw = Path(os.environ.get("INAES_SELFTEST_RAW", "")).expanduser()
        self.timeout_s = float(os.environ.get("INAES_SELFTEST_TIMEOUT", "420") or 420)
        self.steps: list[dict[str, Any]] = []
        self.warnings: list[str] = []
        self._log_fh = open(self.out / "selftest.log", "a", encoding="utf-8")
        self._t0 = time.monotonic()

    # ---------------------------------------------------------------- helpers
    def log(self, msg: str) -> None:
        line = f"[{time.monotonic() - self._t0:7.1f}s] {msg}"
        try:
            self._log_fh.write(line + "\n")
            self._log_fh.flush()
        except Exception:
            pass
        try:
            from inaes_desktop.crash_log import log_event

            log_event(f"SELFTEST {msg}")
        except Exception:
            pass

    def pump(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.app.processEvents()
            time.sleep(0.02)

    def wait_until(self, cond: Callable[[], bool], timeout: float, what: str) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.app.processEvents()
            if cond():
                return
            time.sleep(0.05)
        raise _SelfTestFailed(f"timed out after {timeout:.0f}s waiting for {what}")

    def run_js(self, view: QWebEngineView, script: str, timeout: float = 10.0) -> Any:
        holder: dict[str, Any] = {}
        view.page().runJavaScript(script, 0, lambda res: holder.setdefault("res", res))
        self.wait_until(lambda: "res" in holder, timeout, "JavaScript result")
        return holder["res"]

    def plot_state(self, view: QWebEngineView) -> dict[str, Any]:
        raw = self.run_js(view, _PLOT_STATE_JS)
        try:
            return dict(json.loads(raw)) if raw else {"ready": False}
        except Exception:
            return {"ready": False}

    def grab_region(self, widget: QWidget):
        screen = widget.screen() or QGuiApplication.primaryScreen()
        top_left = widget.mapToGlobal(widget.rect().topLeft())
        return screen.grabWindow(0, top_left.x(), top_left.y(), widget.width(), widget.height())

    def screenshot(self, name: str) -> None:
        try:
            win = self.win
            screen = win.screen() or QGuiApplication.primaryScreen()
            geo = win.frameGeometry()
            pix = screen.grabWindow(0, geo.x(), geo.y(), geo.width(), geo.height())
            if pix.isNull():
                pix = win.grab()
            pix.save(str(self.out / f"{name}.png"))
        except Exception as exc:
            self.warnings.append(f"screenshot {name} failed: {exc}")

    def tabs(self) -> QTabWidget:
        tabs = getattr(self.win, "tabs", None)
        if not isinstance(tabs, QTabWidget):
            tabs = self.win.centralWidget()
        if not isinstance(tabs, QTabWidget):
            raise _SelfTestFailed("main tab widget not found")
        return tabs

    def find_tab(self, marker: str) -> tuple[int, QWidget]:
        tabs = self.tabs()
        for i in range(tabs.count()):
            w = tabs.widget(i)
            if hasattr(w, marker):
                return i, w
            inner = w.findChildren(QWidget)
            for c in inner:
                if hasattr(c, marker) and c.parent() is not None:
                    return i, c
        raise _SelfTestFailed(f"tab with '{marker}' not found")

    def step(self, name: str, **info: Any) -> None:
        rec = {"step": name, "t": round(time.monotonic() - self._t0, 1), **info}
        self.steps.append(rec)
        self.log(f"OK {name} {info if info else ''}".rstrip())

    # --------------------------------------------------------------- scenario
    def run(self) -> int:
        self.log(f"start | platform={platform.platform()} | raw={self.raw}")
        try:
            from inaes_desktop import graphics_check

            self.log(f"graphics | {graphics_check.CURRENT}")
        except Exception:
            pass
        if not self.raw.is_file():
            raise _SelfTestFailed(f"RAW file not found: {self.raw}")
        self.pump(1.5)
        tabs = self.tabs()

        data_idx, data_tab = self.find_tab("_analyze_raw")
        tabs.setCurrentIndex(data_idx)
        combo = data_tab.cb_workflow_mode
        idx = combo.findData("raw_analyze")
        if idx < 0:
            raise _SelfTestFailed("workflow mode 'raw_analyze' not available")
        combo.setCurrentIndex(idx)
        self.pump(0.5)
        if not data_tab._load_raw_input_from_path(self.raw, show_errors=False):
            raise _SelfTestFailed("RAW file could not be loaded")
        self.step("raw_loaded")

        data_tab._analyze_raw()
        self.wait_until(lambda: not data_tab._raw_analyze_running(), 180, "RAW analysis")
        self.pump(0.3)
        if data_tab.raw_analyzed_df is None or len(data_tab.raw_analyzed_df) == 0:
            raise _SelfTestFailed(f"RAW analysis produced no table | {data_tab.lbl_raw_status.text()}")
        self.step("raw_analyzed", rows=int(len(data_tab.raw_analyzed_df)))

        data_tab._use_raw_analyzed_as_active_curves()
        self.pump(1.0)
        self.step("use_analyzed")
        self.screenshot("01_data_upload")

        plan = [
            ("freezing_curves", "_run_curves", "_fc_thread", ("size_box", "dil_box", "loc_box")),
            ("compare_samples", "_run_compare", "_cmp_thread", ("sample_box", "size_box", "dil_box")),
            ("frozen_fraction", "_run_ff", "_ff_thread", ("sample_box", "size_box", "dil_box")),
        ]
        for n, (label, run_name, thread_attr, boxes) in enumerate(plan, start=2):
            idx, tab = self.find_tab(run_name)
            tabs.setCurrentIndex(idx)
            self.pump(1.0)
            for box in boxes:
                b = getattr(tab, box, None)
                if b is not None and hasattr(b, "select_all"):
                    b.select_all()
            self.pump(0.3)
            getattr(tab, run_name)()
            self.wait_until(
                lambda: getattr(tab, thread_attr, None) is None
                or not getattr(tab, thread_attr).isRunning(),
                180,
                f"{label} analysis",
            )
            self.pump(0.5)
            status = str(tab.lbl_status.text())
            if "OK" not in status:
                raise _SelfTestFailed(f"{label}: status is not OK | {status}")
            self.check_plots(label, tab)
            self.screenshot(f"{n:02d}_{label}")
        return 0

    def check_plots(self, label: str, tab: QWidget) -> None:
        views = [v for v in tab.findChildren(QWebEngineView) if v.isVisible()]
        if not views:
            raise _SelfTestFailed(f"{label}: no visible plot view")
        rendered = 0
        for v in views:
            try:
                self.wait_until(lambda v=v: bool(self.plot_state(v).get("ready")), 60, f"{label} plot render")
            except _SelfTestFailed:
                continue
            rendered += 1
        if rendered == 0:
            raise _SelfTestFailed(f"{label}: no Plotly plot rendered in {len(views)} view(s)")
        no_webgl = [i for i, v in enumerate(views) if self.plot_state(v).get("no_webgl")]
        if no_webgl:
            raise _SelfTestFailed(
                f"{label}: Plotly reports 'WebGL is not supported' in view(s) {no_webgl}; "
                "WebGL plots (Scattergl) cannot be drawn on this machine"
            )
        # Give Chromium a few seconds: the user-reported crash came a few seconds after loading.
        self.pump(4.0)
        view = next(v for v in views if self.plot_state(v).get("ready"))
        before_state = self.plot_state(view)
        before_px = self.grab_region(view).toImage()
        self.run_js(
            view,
            "(function(){var d=document.querySelector('.js-plotly-plot');"
            "Plotly.relayout(d,{'xaxis.range':[-18,-12]});return 1;})();",
        )
        self.wait_until(
            lambda: (self.plot_state(view).get("xrange") or [None])[0] is not None
            and abs(float(self.plot_state(view)["xrange"][0]) - (-18.0)) < 1e-6,
            15,
            f"{label} zoom",
        )
        self.pump(1.5)
        after_px = self.grab_region(view).toImage()
        px_changed = before_px != after_px
        if not px_changed:
            raise _SelfTestFailed(f"{label}: screen pixels did not change after zoom (plot not drawn on screen?)")
        self.step(
            label,
            views=len(views),
            rendered=rendered,
            traces=before_state.get("traces"),
            canvas=before_state.get("canvas"),
            zoom_applied=True,
            pixels_changed=bool(px_changed),
        )

    # ------------------------------------------------------------------ finish
    def finish(self, code: int, error: str = "") -> None:
        try:
            from inaes_desktop import graphics_check

            graphics = dict(graphics_check.CURRENT)
            graphics_check.mark_clean_exit()
        except Exception:
            graphics = {}
        result = {
            "passed": code == 0,
            "graphics": graphics,
            "exit_code": code,
            "error": error,
            "steps": self.steps,
            "warnings": self.warnings,
            "elapsed_s": round(time.monotonic() - self._t0, 1),
            "platform": platform.platform(),
        }
        try:
            (self.out / "selftest_result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        except Exception:
            pass
        self.log(f"finish | exit_code={code} | {error}".rstrip(" |"))
        try:
            self._log_fh.close()
        except Exception:
            pass
        # Skip Qt teardown: a known QtWebEngine shutdown crash would mask the result.
        os._exit(code)


def schedule_selftest(app: QApplication, win: QWidget) -> None:
    st = _SelfTest(app, win)

    def _on_timeout() -> None:
        st.screenshot("99_timeout")
        st.finish(3, f"overall timeout of {st.timeout_s:.0f}s reached")

    watchdog = QTimer(app)
    watchdog.setSingleShot(True)
    watchdog.timeout.connect(_on_timeout)
    watchdog.start(int(st.timeout_s * 1000))

    def _go() -> None:
        try:
            code = st.run()
            st.finish(code)
        except _SelfTestFailed as exc:
            st.screenshot("99_failure")
            st.finish(2, str(exc))
        except Exception:
            st.screenshot("99_failure")
            st.finish(2, traceback.format_exc())

    QTimer.singleShot(500, _go)
