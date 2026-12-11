"""Graphics compatibility check and automatic fallback for the Plotly views.

Freezing Curves and Compare Samples FC draw with WebGL (Plotly ``Scattergl``),
which runs on the graphics card through Qt WebEngine (Chromium). On some
machines this crashes the whole app or shows "WebGL is not supported", while
the SVG plots (Frozen Fraction, ...) keep working.

At startup, before the QApplication exists, ``prepare_graphics()`` decides how
Chromium draws:

- ``gpu``    : default Chromium behaviour (graphics card);
- ``compat`` : WebGL drawn by a CPU renderer (Windows WARP or SwiftShader),
               same plots, the graphics card driver is not used;
- ``svg``    : no WebGL at all: the WebGL scatter plots are drawn as SVG
               (like Frozen Fraction); slower with many points.

In "auto" mode (default) the decision comes from a probe: INAES starts a copy
of itself (``--inaes-graphics-probe``) that draws a WebGL scatter plot like the
Freezing Curves one, waits a few seconds, zooms, and reports. A crash, hang or
missing WebGL only ends the probe process. If the GPU probe fails, the CPU
renderers are probed and accepted only if WebGL reports a CPU renderer; if none
works, ``svg`` is used. The result is cached and the probe runs again only when
the Qt version, the OS or (Windows) the graphics driver changes, or when the
previous session in GPU/compat mode did not end cleanly. Users can force a mode
in Settings.

Nothing here changes analyses or plot content.
"""
from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

PROBE_ARG = "--inaes-graphics-probe"
PROBE_VERSION = 2
PROBE_TIMEOUT_S = 45.0
COMPAT_PROBE_TIMEOUT_S = 20.0
MODES = ("auto", "gpu", "compat", "svg")
WEBGL_MODES = ("gpu", "compat")

# Chromium flags for a CPU WebGL renderer, tried in order. Unknown flags are ignored
# by Chromium, so a candidate counts only if WebGL then reports a CPU renderer.
# ("--use-angle=warp" was dropped: on the GitHub Windows runner it hung > 45 s.)
if sys.platform.startswith("win"):
    COMPAT_CANDIDATES = [
        "--use-gl=angle --use-angle=d3d11-warp --ignore-gpu-blocklist",
        "--use-gl=angle --use-angle=swiftshader --enable-unsafe-swiftshader --ignore-gpu-blocklist",
    ]
else:
    COMPAT_CANDIDATES = [
        "--use-gl=angle --use-angle=swiftshader --enable-unsafe-swiftshader --ignore-gpu-blocklist",
    ]
_CPU_RENDERER_MARKERS = ("swiftshader", "warp", "basic render", "llvmpipe", "software")


def is_cpu_renderer(renderer: Any) -> bool:
    txt = str(renderer or "").lower()
    return any(m in txt for m in _CPU_RENDERER_MARKERS)

# Set by prepare_graphics(); read by the main window (status bar, Settings).
CURRENT: dict[str, Any] = {}


# ----------------------------------------------------------------------------- state
def state_path() -> Path:
    override = str(os.environ.get("INAES_GRAPHICS_FILE", "") or "").strip()
    if override:
        return Path(override).expanduser()
    session = str(os.environ.get("INAES_DESKTOP_SESSION_FILE", "") or "").strip()
    if session:
        return Path(session).expanduser().with_name("graphics_v1.json")
    return Path.home() / ".inaes_desktop" / "graphics_v1.json"


def load_state() -> dict[str, Any]:
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(state: dict[str, Any]) -> None:
    try:
        path = state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def user_mode() -> str:
    mode = str(load_state().get("user_mode", "auto") or "auto").strip().lower()
    return mode if mode in MODES else "auto"


def set_user_mode(mode: str) -> None:
    mode = str(mode or "auto").strip().lower()
    state = load_state()
    state["user_mode"] = mode if mode in MODES else "auto"
    save_state(state)


def request_recheck() -> None:
    """Forget the cached probe result: the probe runs again at the next start."""
    state = load_state()
    state.pop("probe", None)
    save_state(state)


def mark_clean_exit() -> None:
    """Call when INAES quits normally (also before a self-restart)."""
    state = load_state()
    changed = state.pop("running", None) is not None
    if state.get("unclean_streak"):
        state["unclean_streak"] = 0
        changed = True
    if changed:
        save_state(state)


def _compat_or_svg(state_reason: str) -> tuple[str, str, str, list[dict[str, Any]]]:
    """Try the CPU WebGL renderers; fall back to SVG. Returns (mode, flags, reason, tried)."""
    tried: list[dict[str, Any]] = []
    for cand in COMPAT_CANDIDATES:
        res = run_probe("compat", cand, timeout_s=COMPAT_PROBE_TIMEOUT_S)
        tried.append(res)
        _log(f"compat probe: {res}")
        if res.get("ok") and is_cpu_renderer(res.get("renderer")):
            return "compat", cand, f"{state_reason}; using CPU WebGL renderer ({res.get('renderer')})", tried
    return "svg", "", f"{state_reason}; no CPU WebGL renderer available, WebGL plots drawn as SVG", tried


# ----------------------------------------------------------------------- fingerprint
def _windows_gpu_drivers() -> list[str]:
    out: list[str] = []
    try:
        import winreg  # type: ignore[import-not-found]

        key = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as k:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(k, i)
                except OSError:
                    break
                i += 1
                if not sub.isdigit():
                    continue
                try:
                    with winreg.OpenKey(k, sub) as sk:
                        desc = str(winreg.QueryValueEx(sk, "DriverDesc")[0])
                        ver = str(winreg.QueryValueEx(sk, "DriverVersion")[0])
                        out.append(f"{desc} {ver}")
                except OSError:
                    continue
    except Exception:
        pass
    return sorted(out)


def fingerprint() -> dict[str, Any]:
    fp: dict[str, Any] = {"probe_version": PROBE_VERSION, "platform": platform.platform()}
    try:
        import PySide6
        from PySide6.QtCore import qVersion

        fp["pyside6"] = str(PySide6.__version__)
        fp["qt"] = str(qVersion())
    except Exception:
        pass
    if sys.platform.startswith("win"):
        fp["gpu_drivers"] = _windows_gpu_drivers()
    return fp


# ----------------------------------------------------------------------------- probe
def _probe_command(mode: str, out_json: Path) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, PROBE_ARG, mode, str(out_json)]
    run_desktop = Path(__file__).resolve().parents[2] / "run_desktop.py"
    return [sys.executable, str(run_desktop), PROBE_ARG, mode, str(out_json)]


def run_probe(mode: str, flags: str = "", timeout_s: float = PROBE_TIMEOUT_S) -> dict[str, Any]:
    """Run the probe in a separate process with the given Chromium ``flags``."""
    t0 = time.monotonic()
    out_json = Path(tempfile.gettempdir()) / f"inaes_graphics_probe_{os.getpid()}_{int(t0 * 1000)}.json"
    try:
        out_json.unlink(missing_ok=True)
    except Exception:
        pass
    env = dict(os.environ)
    env.pop("QTWEBENGINE_CHROMIUM_FLAGS", None)
    if flags:
        env["QTWEBENGINE_CHROMIUM_FLAGS"] = flags
    env.pop("INAES_SELFTEST_OUT", None)
    result: dict[str, Any] = {"mode": mode, "flags": flags, "ok": False}
    try:
        proc = subprocess.run(
            _probe_command(mode, out_json),
            env=env,
            timeout=timeout_s,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
        )
        result["exit_code"] = int(proc.returncode)
        if out_json.exists():
            try:
                result.update(json.loads(out_json.read_text(encoding="utf-8")))
            except Exception as exc:
                result["reason"] = f"unreadable probe result: {exc}"
        if proc.returncode != 0:
            result["ok"] = False
            result["reason"] = result.get("reason") or f"probe process ended with exit code {proc.returncode} (crash)"
        elif not out_json.exists():
            result["ok"] = False
            result["reason"] = "probe process wrote no result"
    except subprocess.TimeoutExpired:
        result["reason"] = f"probe did not finish within {timeout_s:.0f} s"
    except Exception as exc:
        result["reason"] = f"probe could not start: {exc}"
    finally:
        try:
            out_json.unlink(missing_ok=True)
        except Exception:
            pass
    result["elapsed_s"] = round(time.monotonic() - t0, 2)
    return result


def _log(msg: str) -> None:
    try:
        from inaes_desktop.crash_log import log_event

        log_event(f"GRAPHICS {msg}")
    except Exception:
        pass


def prepare_graphics() -> dict[str, Any]:
    """Decide the rendering mode and set Chromium flags. Call before QApplication."""
    global CURRENT
    # A self-restart (os.execl) inherits the flags this function added: drop them.
    if os.environ.pop("INAES_GFX_ADDED", None) == "1":
        os.environ.pop("QTWEBENGINE_CHROMIUM_FLAGS", None)

    if str(os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "") or "").strip():
        CURRENT = {"mode": "external", "reason": "QTWEBENGINE_CHROMIUM_FLAGS set outside INAES; check skipped"}
        _log(CURRENT["reason"])
        return CURRENT

    state = load_state()
    mode_pref = str(state.get("user_mode", "auto") or "auto").strip().lower()
    if mode_pref not in MODES:
        mode_pref = "auto"
    fp = fingerprint()
    decision: dict[str, Any] = {"user_mode": mode_pref}

    flags = ""
    if mode_pref in ("gpu", "svg"):
        decision.update(mode=mode_pref, reason="chosen in Settings")
    elif mode_pref == "compat":
        probe = state.get("probe") if isinstance(state.get("probe"), dict) else {}
        flags = str(probe.get("compat_flags") or COMPAT_CANDIDATES[0])
        decision.update(mode="compat", reason="chosen in Settings")
    else:
        probe = state.get("probe") if isinstance(state.get("probe"), dict) else None
        previous = state.get("running") if isinstance(state.get("running"), dict) else None
        unclean = bool(previous) and previous.get("mode") in WEBGL_MODES
        cached_ok = bool(probe) and probe.get("fingerprint") == fp and probe.get("mode") in ("gpu", "compat", "svg")
        streak = int(state.get("unclean_streak", 0) or 0) + 1 if unclean else 0
        state["unclean_streak"] = streak
        if unclean and streak >= 2:
            # The probe passed but INAES keeps closing in a WebGL mode: step down one level
            # without trusting the probe (gpu -> CPU WebGL or SVG, compat -> SVG).
            prev_mode = str(previous.get("mode"))
            why = f"INAES closed unexpectedly {streak} times in a row in {prev_mode} mode"
            _log(f"stepping down ({why})")
            if prev_mode == "gpu":
                chosen, flags, reason, tried = _compat_or_svg(why)
            else:
                chosen, flags, reason, tried = "svg", "", f"{why}; WebGL plots drawn as SVG", []
            state["probe"] = {
                "fingerprint": fp,
                "mode": chosen,
                "compat_flags": flags,
                "reason": reason,
                "tried": tried,
                "checked_at": datetime.now().isoformat(timespec="seconds"),
            }
            decision.update(mode=chosen, reason=reason, cached=False, trigger=why)
        elif cached_ok and not unclean:
            flags = str(probe.get("compat_flags") or "") if probe["mode"] == "compat" else ""
            decision.update(mode=probe["mode"], reason=str(probe.get("reason") or "cached check"), cached=True)
        else:
            why = (
                f"previous session in {previous.get('mode')} mode did not end cleanly"
                if unclean
                else "first start or system changed"
            )
            _log(f"running probe ({why})")
            tried: list[dict[str, Any]] = []
            gpu = run_probe("gpu")
            tried.append(gpu)
            _log(f"gpu probe: {gpu}")
            if gpu.get("ok"):
                chosen, reason = "gpu", "graphics card check passed"
            else:
                chosen, flags, reason, more = _compat_or_svg(
                    f"graphics card check failed ({gpu.get('reason') or 'unknown'})"
                )
                tried.extend(more)
            state["probe"] = {
                "fingerprint": fp,
                "mode": chosen,
                "compat_flags": flags,
                "reason": reason,
                "tried": tried,
                "checked_at": datetime.now().isoformat(timespec="seconds"),
            }
            decision.update(mode=chosen, reason=reason, cached=False, trigger=why)

    if decision["mode"] == "compat" and flags:
        os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = flags
        os.environ["INAES_GFX_ADDED"] = "1"
        decision["flags"] = flags
    state["running"] = {"mode": decision["mode"], "pid": os.getpid(), "started": datetime.now().isoformat(timespec="seconds")}
    save_state(state)
    CURRENT = decision
    _log(f"mode={decision['mode']} | {decision.get('reason', '')}")
    return decision


def describe_current() -> str:
    mode = CURRENT.get("mode")
    if mode == "gpu":
        return "Graphics card (GPU)"
    if mode == "compat":
        return "Compatibility WebGL (CPU renderer)"
    if mode == "svg":
        return "SVG (no WebGL)"
    if mode == "external":
        return "Set by QTWEBENGINE_CHROMIUM_FLAGS"
    return "Unknown"


def use_webgl() -> bool:
    """False when WebGL scatter plots must be drawn as SVG (``svg`` mode)."""
    return CURRENT.get("mode") != "svg"


# ------------------------------------------------------------------- probe process
_PROBE_JS = """
(function () {
  var d = document.querySelector('.js-plotly-plot');
  var body = (document.body && document.body.innerText) || '';
  var noWebgl = !!document.querySelector('.no-webgl') || body.indexOf('WebGL is not supported') >= 0;
  var info = {ready: !!(d && d._fullLayout), no_webgl: noWebgl};
  try {
    var c = document.createElement('canvas');
    var gl = c.getContext('webgl') || c.getContext('experimental-webgl');
    info.webgl = !!gl;
    if (gl) {
      var ext = gl.getExtension('WEBGL_debug_renderer_info');
      info.renderer = String(ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER));
      info.vendor = String(ext ? gl.getParameter(ext.UNMASKED_VENDOR_WEBGL) : gl.getParameter(gl.VENDOR));
      var lose = gl.getExtension('WEBGL_lose_context');
      if (lose) { lose.loseContext(); }
    }
  } catch (e) { info.webgl = false; info.error = String(e); }
  return JSON.stringify(info);
})();
"""


def run_probe_child(argv: list[str]) -> None:
    """Entry point of the probe process: ``INAES --inaes-graphics-probe <mode> <out.json>``."""
    i = argv.index(PROBE_ARG)
    mode = argv[i + 1] if len(argv) > i + 1 else "gpu"  # label only; flags come from the environment
    out_json = Path(argv[i + 2]) if len(argv) > i + 2 else Path(tempfile.gettempdir()) / "inaes_graphics_probe.json"
    t0 = time.monotonic()

    def _write(payload: dict[str, Any]) -> None:
        payload["elapsed_probe_s"] = round(time.monotonic() - t0, 2)
        try:
            out_json.write_text(json.dumps(payload), encoding="utf-8")
        except Exception:
            pass

    try:
        from inaes_desktop.crash_log import install_crash_logging, log_event

        install_crash_logging()
        log_event(f"GRAPHICS probe process start | mode={mode}")
    except Exception:
        pass

    import numpy as np
    import plotly.graph_objects as go
    from PySide6.QtCore import Qt, QTimer, QUrl
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

    app = QApplication([sys.argv[0]])
    win = QWidget()
    win.setWindowTitle("INAES")
    win.setWindowFlag(Qt.WindowStaysOnTopHint, True)
    lay = QVBoxLayout(win)
    lay.setContentsMargins(12, 10, 12, 12)
    lbl = QLabel("INAES is checking graphics compatibility (only after installs or updates)...")
    lbl.setWordWrap(True)
    lay.addWidget(lbl)
    view = QWebEngineView()
    view.setMinimumSize(380, 230)
    lay.addWidget(view)
    win.resize(420, 300)

    rng = np.random.default_rng(0)
    fig = go.Figure()
    for k in range(6):
        x = np.sort(rng.uniform(-30, -5, 400))
        y = 10 ** (8 - 0.25 * (x + 30) + rng.normal(0, 0.1, x.size) - k * 0.3)
        fig.add_trace(go.Scattergl(x=x, y=y, mode="markers", name=f"S{k}", marker=dict(size=6)))
    fig.update_layout(height=230, margin=dict(l=40, r=10, t=10, b=30), showlegend=False)
    fig.update_yaxes(type="log")
    html_path = Path(tempfile.gettempdir()) / f"inaes_graphics_probe_{os.getpid()}.html"
    html_path.write_text(fig.to_html(include_plotlyjs=True, full_html=True), encoding="utf-8")

    stage = {"name": "loading", "deadline": time.monotonic() + 30.0, "info": {}}

    def _finish(ok: bool, reason: str = "") -> None:
        payload = {"ok": bool(ok), "reason": reason, **stage.get("info", {})}
        _write(payload)
        try:
            html_path.unlink(missing_ok=True)
        except Exception:
            pass
        os._exit(0)

    def _on_state(raw: Any) -> None:
        try:
            info = json.loads(raw) if raw else {}
        except Exception:
            info = {}
        stage["info"] = {k: info.get(k) for k in ("webgl", "renderer", "vendor", "no_webgl", "error")}
        if info.get("no_webgl") or info.get("webgl") is False:
            _finish(False, "WebGL is not available")
            return
        if stage["name"] == "loading" and info.get("ready"):
            stage["name"] = "settling"
            # The user-reported crash came a few seconds after the plot appeared.
            QTimer.singleShot(2500, _zoom)

    def _zoom() -> None:
        stage["name"] = "zoom"
        view.page().runJavaScript(
            "Plotly.relayout(document.querySelector('.js-plotly-plot'),{'xaxis.range':[-20,-10]});1;",
            0,
            lambda _r: QTimer.singleShot(1000, lambda: _finish(True, "WebGL plot drawn and zoomed")),
        )

    def _poll() -> None:
        if time.monotonic() > stage["deadline"]:
            _finish(False, f"plot not ready within 30 s (stage {stage['name']})")
            return
        if stage["name"] == "loading":
            view.page().runJavaScript(_PROBE_JS, 0, _on_state)
        QTimer.singleShot(250, _poll)

    def _on_terminated(status: Any, code: int) -> None:
        _finish(False, f"WebEngine render process terminated (status={status}, exit_code={code})")

    view.page().renderProcessTerminated.connect(_on_terminated)
    view.loadFinished.connect(lambda _ok: QTimer.singleShot(200, _poll))
    view.load(QUrl.fromLocalFile(str(html_path)))
    win.show()
    app.exec()
    _finish(False, "probe event loop ended unexpectedly")
