#!/usr/bin/env python3
"""
Cross-platform keyboard + mouse recorder (macOS / Linux / Windows) using pynput.

Writes newline-delimited JSON (JSONL) with both wall-clock and monotonic timestamps
so you can sync with screen recordings.

Features:
- Records keyboard press/release, mouse move/click/scroll
- Timestamp fields: ts_wall (time.time), ts_wall_ms (string, wall seconds with 3 decimals), ts_mono (time.monotonic)
- Non-blocking callbacks: event queue + dedicated writer thread
- Optional mouse-move rate limiting
- Flush on every line, optional fsync interval
- Signal-safe shutdown (SIGINT/SIGTERM)
- Watchdog restarts listeners if they stop unexpectedly

Usage:
If on macOS, you may need to grant accessibility permissions to the terminal or Python interpreter.
pip install pynput
python3 record_inputs.py --out /path/to/events.jsonl --move-interval 0.05
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import platform
import queue
import signal
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pynput import keyboard, mouse  # type: ignore
from pynput.keyboard import Key, KeyCode  # type: ignore
from pynput.mouse import Button  # type: ignore


def minimize_console() -> None:
    if platform.system() == "Windows":
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            SW_MINIMIZE = 6
            ctypes.windll.user32.ShowWindow(hwnd, SW_MINIMIZE)
    return None


# ----------------------------
# Scale factor helpers
# ----------------------------


def _get_logical_screen_width() -> float:
    """Return the OS logical coordinate space width that pynput reports in."""
    if platform.system() == "Darwin":
        try:
            cg = ctypes.cdll.LoadLibrary(
                "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
            )
            cg.CGMainDisplayID.restype = ctypes.c_uint32

            class CGRect(ctypes.Structure):
                _fields_ = [
                    ("x", ctypes.c_double), ("y", ctypes.c_double),
                    ("width", ctypes.c_double), ("height", ctypes.c_double),
                ]

            cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
            cg.CGDisplayBounds.restype = CGRect
            bounds = cg.CGDisplayBounds(cg.CGMainDisplayID())
            if bounds.width > 0:
                return float(bounds.width)
        except Exception:
            pass
    elif platform.system() == "Windows":
        try:
            return float(ctypes.windll.user32.GetSystemMetrics(0))
        except Exception:
            pass
    return 0.0


def _compute_scale_factor(obs_canvas_w: int | None) -> float:
    """
    factor = obs_canvas_width / pynput_logical_width.
    If no --obs-canvas provided, returns 1.0 (raw coordinates, no corruption).
    """
    if obs_canvas_w is None or obs_canvas_w <= 0:
        return 1.0
    logical_w = _get_logical_screen_width()
    if logical_w <= 0:
        return 1.0
    return obs_canvas_w / logical_w


# ----------------------------
# Pre-flight sync check (--sync-check)
# ----------------------------


def run_sync_check(duration_s: float, obs_canvas: str | None) -> int:
    """
    Live source-level verification BEFORE recording: compares, in real time,
      jsonl  = what this logger WOULD write  (pynput position x logger scale)
      video  = where the cursor will actually appear in the recorded frame
               (physical pixel position x canvas/physical-resolution)
    and prints the offset. If these match while you move the mouse around,
    the logged coordinates are guaranteed to land on the cursor in the video.

    Scope: assumes OBS records a FULL-SCREEN capture of the primary display
    (this setup's configuration). It cannot see OBS source cropping/offsets.
    Windows-only (uses GetPhysicalCursorPos as DPI-independent ground truth).
    """
    if platform.system() != "Windows":
        sys.stderr.write("[sync-check] Windows-only.\n")
        return 2

    from pynput import mouse as _mouse  # same library the listener logs from

    user32 = ctypes.windll.user32

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    class DEVMODEW(ctypes.Structure):
        _fields_ = [
            ("dmDeviceName", ctypes.c_wchar * 32),
            ("dmSpecVersion", ctypes.c_ushort), ("dmDriverVersion", ctypes.c_ushort),
            ("dmSize", ctypes.c_ushort), ("dmDriverExtra", ctypes.c_ushort),
            ("dmFields", ctypes.c_ulong),
            ("dmOrientation", ctypes.c_short), ("dmPaperSize", ctypes.c_short),
            ("dmPaperLength", ctypes.c_short), ("dmPaperWidth", ctypes.c_short),
            ("dmScale", ctypes.c_short), ("dmCopies", ctypes.c_short),
            ("dmDefaultSource", ctypes.c_short), ("dmPrintQuality", ctypes.c_short),
            ("dmColor", ctypes.c_short), ("dmDuplex", ctypes.c_short),
            ("dmYResolution", ctypes.c_short), ("dmTTOption", ctypes.c_short),
            ("dmCollate", ctypes.c_short), ("dmFormName", ctypes.c_wchar * 32),
            ("dmLogPixels", ctypes.c_ushort), ("dmBitsPerPel", ctypes.c_ulong),
            ("dmPelsWidth", ctypes.c_ulong), ("dmPelsHeight", ctypes.c_ulong),
            ("dmDisplayFlags", ctypes.c_ulong), ("dmDisplayFrequency", ctypes.c_ulong),
        ]

    # physical display mode = the pixels OBS actually records (DPI-independent)
    dm = DEVMODEW(); dm.dmSize = ctypes.sizeof(DEVMODEW)
    ENUM_CURRENT_SETTINGS = -1
    if not user32.EnumDisplaySettingsW(None, ENUM_CURRENT_SETTINGS, ctypes.byref(dm)):
        sys.stderr.write("[sync-check] could not read display mode\n")
        return 2
    phys_w, phys_h = int(dm.dmPelsWidth), int(dm.dmPelsHeight)

    logical_w = user32.GetSystemMetrics(0)   # what pynput / the logger see
    logical_h = user32.GetSystemMetrics(1)
    monitors = user32.GetSystemMetrics(80)   # SM_CMONITORS

    canvas_w, canvas_h = phys_w, phys_h
    if obs_canvas:
        try:
            parts = obs_canvas.lower().split("x")
            canvas_w, canvas_h = int(parts[0]), int(parts[1])
        except (ValueError, IndexError):
            sys.stderr.write(f"[sync-check] bad --obs-canvas '{obs_canvas}', using display size\n")

    # EXACTLY the logger's math: one width-based factor, applied to both axes
    logger_scale = _compute_scale_factor(canvas_w)
    vid_sx, vid_sy = canvas_w / phys_w, canvas_h / phys_h

    print("=== LOGGER <-> VIDEO SYNC CHECK ===")
    print(f"monitors        : {monitors}")
    print(f"display logical : {logical_w}x{logical_h}   (what pynput sees)")
    print(f"display physical: {phys_w}x{phys_h}   (what OBS records)")
    print(f"obs canvas      : {canvas_w}x{canvas_h}")
    print(f"logger scale    : {logger_scale:.6f} (canvas_w/logical_w, applied to BOTH axes)")
    if monitors > 1:
        print("[warn] multiple monitors: this check is only valid while the cursor is on")
        print("       the display OBS captures; offsets elsewhere are expected.")
    if (logical_w, logical_h) != (phys_w, phys_h):
        print(f"[warn] DPI virtualization active (logical != physical) - this is exactly")
        print(f"       what this check verifies; watch the offset below.")
    if abs(canvas_w / canvas_h - phys_w / phys_h) > 0.01:
        print(f"[warn] canvas aspect != display aspect; logger uses the WIDTH factor for")
        print(f"       both axes, so expect a vertical offset. Fix the OBS canvas instead.")
    print()
    print(f"Move the cursor around for {duration_s:.0f}s - hit all four screen corners.")

    pctl = _mouse.Controller()
    pt = POINT()
    has_phys = hasattr(user32, "GetPhysicalCursorPos")
    max_off, max_at = 0.0, (0, 0)
    t_end = time.monotonic() + max(3.0, duration_s)
    try:
        while time.monotonic() < t_end:
            px, py = pctl.position                      # pynput's view (what gets logged)
            if has_phys and user32.GetPhysicalCursorPos(ctypes.byref(pt)):
                fx, fy = pt.x, pt.y                     # physical ground truth
            else:
                user32.GetCursorPos(ctypes.byref(pt))   # fallback (same view as pynput)
                fx, fy = pt.x, pt.y
            jx, jy = int(px * logger_scale), int(py * logger_scale)     # jsonl value
            vx, vy = fx * vid_sx, fy * vid_sy                           # video position
            dx, dy = jx - vx, jy - vy
            off = (dx * dx + dy * dy) ** 0.5
            if off > max_off:
                max_off, max_at = off, (jx, jy)
            sys.stdout.write(f"\r  jsonl=({jx:5d},{jy:5d})  video=({vx:7.1f},{vy:7.1f})"
                             f"  offset=({dx:+6.1f},{dy:+6.1f})  max={max_off:5.1f}px   ")
            sys.stdout.flush()
            time.sleep(0.1)
    except KeyboardInterrupt:
        pass
    print("\n")
    if max_off <= 2.0:
        print(f"RESULT: max offset {max_off:.1f}px -> PASS")
        print("Logged coordinates will land on the cursor in the video.")
        return 0
    level = "WARN" if max_off <= 5.0 else "FAIL"
    print(f"RESULT: max offset {max_off:.1f}px at jsonl={max_at} -> {level}")
    print("Likely causes: mixed-DPI monitors, OBS canvas mismatch, or cursor on a")
    print("display OBS does not capture. Fix before recording.")
    return 0 if level == "WARN" else 1


# ----------------------------
# Formatting helpers
# ----------------------------


def _format_key(key: Key | KeyCode | Any) -> dict[str, Any]:
    """
    Return a structured key representation.
    """
    if isinstance(key, KeyCode):
        return {
            "kind": "keycode",
            "char": key.char,
            "vk": getattr(key, "vk", None),
        }
    if isinstance(key, Key):
        return {
            "kind": "key",
            "name": key.name or str(key),
        }
    return {"kind": "unknown", "repr": str(key)}


def _format_button(button: Button | Any) -> str:
    if isinstance(button, Button):
        return button.name
    return str(button)


def _ensure_parent_dir(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def _default_out_path() -> Path:
    # Timestamped default file name in current directory.
    ts = time.strftime("%Y%m%d_%H%M%S", time.localtime())
    return Path.cwd() / f"input_events_{ts}.jsonl"


# ----------------------------
# Writer thread
# ----------------------------


@dataclass
class WriterConfig:
    flush_every_event: bool = True
    fsync_interval_s: float = 0.0  # 0 disables fsync


class EventWriter(threading.Thread):
    def __init__(
        self,
        out_path: Path,
        q: "queue.Queue[dict[str, Any]]",
        stop_event: threading.Event,
        cfg: WriterConfig,
    ) -> None:
        super().__init__(name="event-writer", daemon=True)
        self._out_path = out_path
        self._q = q
        self._stop_event = stop_event
        self._cfg = cfg
        self._fp = None
        self._last_fsync = 0.0

    def _open(self) -> None:
        _ensure_parent_dir(self._out_path)
        # line-buffered text file
        self._fp = self._out_path.open("a", encoding="utf-8", buffering=1)

    def _write_line(self, payload: dict[str, Any]) -> None:
        assert self._fp is not None
        line = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        self._fp.write(line + "\n")
        if self._cfg.flush_every_event:
            self._fp.flush()

        if self._cfg.fsync_interval_s > 0:
            now = time.monotonic()
            if now - self._last_fsync >= self._cfg.fsync_interval_s:
                self._last_fsync = now
                try:
                    os.fsync(self._fp.fileno())
                except Exception:
                    # fsync can fail on some filesystems; keep going
                    pass

    def run(self) -> None:
        try:
            self._open()
        except Exception as exc:
            # fallback to stdout if file cannot be opened
            sys.stderr.write(f"[input-recorder] failed to open log file {self._out_path}: {exc}\n")
            sys.stderr.write("[input-recorder] falling back to stdout\n")
            sys.stderr.flush()
            self._fp = sys.stdout

        # Drain queue until stop_event and queue empty
        while True:
            if self._stop_event.is_set():
                # drain remaining items quickly
                try:
                    payload = self._q.get_nowait()
                except queue.Empty:
                    break
            else:
                try:
                    payload = self._q.get(timeout=0.25)
                except queue.Empty:
                    continue

            try:
                self._write_line(payload)
            except Exception as exc:
                # If writing fails, emit to stderr and continue
                sys.stderr.write(f"[input-recorder] write error: {exc}\n")
                sys.stderr.flush()

        # Close file if it's a real file
        try:
            if self._fp not in (None, sys.stdout):
                self._fp.flush()
                self._fp.close()
        except Exception:
            pass


# ----------------------------
# Recorder
# ----------------------------


@dataclass
class RecorderConfig:
    out_path: Path
    move_interval_s: float
    queue_max: int
    restart_backoff_s: float
    include_modifiers: bool
    obs_canvas_w: int | None = None


class InputRecorder:
    def __init__(self, cfg: RecorderConfig, writer_cfg: WriterConfig) -> None:
        self.cfg = cfg
        self.stop_event = threading.Event()

        self.session_id = str(uuid.uuid4())
        self.pid = os.getpid()

        self.q: "queue.Queue[dict[str, Any]]" = queue.Queue(maxsize=cfg.queue_max)
        self.writer = EventWriter(cfg.out_path, self.q, self.stop_event, writer_cfg)

        self._keyboard_listener: keyboard.Listener | None = None
        self._mouse_listener: mouse.Listener | None = None

        self._pressed_keys_lock = threading.Lock()
        self._pressed_keys: set[str] = set()

        self._last_move_ts = 0.0  # monotonic time

        self._scale = _compute_scale_factor(cfg.obs_canvas_w)

    def _now_payload_base(self) -> dict[str, Any]:
        ts_wall = time.time()
        return {
            "session_id": self.session_id,
            "pid": self.pid,
            "ts_wall": ts_wall,
            "ts_wall_ms": f"{ts_wall:.3f}",
            "ts_mono": time.monotonic(),
        }

    def _enqueue(self, payload: dict[str, Any]) -> None:
        # Never block callback threads; drop if queue is full.
        try:
            self.q.put_nowait(payload)
        except queue.Full:
            # As a compromise: drop move events more readily, keep clicks/keys.
            # If queue is full, we try one best-effort get to make room.
            try:
                _ = self.q.get_nowait()
                self.q.put_nowait(payload)
            except Exception:
                pass

    def _modifiers_snapshot(self) -> list[str]:
        with self._pressed_keys_lock:
            # Only expose common modifier-like keys; you can expand this list.
            mods = []
            for m in (
                "shift",
                "shift_l",
                "shift_r",
                "ctrl",
                "ctrl_l",
                "ctrl_r",
                "alt",
                "alt_l",
                "alt_r",
                "cmd",
                "cmd_l",
                "cmd_r",
            ):
                if m in self._pressed_keys:
                    mods.append(m)
            return mods

    def _key_name_for_set(self, key: Key | KeyCode | Any) -> str:
        if isinstance(key, Key):
            return key.name or str(key)
        if isinstance(key, KeyCode):
            if key.char:
                return key.char
            return f"vk_{getattr(key, 'vk', None)}"
        return str(key)

    # ---- keyboard callbacks ----
    def on_press(self, key: Key | KeyCode) -> None:
        try:
            if self.cfg.include_modifiers:
                with self._pressed_keys_lock:
                    self._pressed_keys.add(self._key_name_for_set(key))

            payload = {
                **self._now_payload_base(),
                "device": "keyboard",
                "action": "press",
                "key": _format_key(key),
            }
            if self.cfg.include_modifiers:
                payload["modifiers"] = self._modifiers_snapshot()

            self._enqueue(payload)
        except Exception as exc:
            sys.stderr.write(f"[input-recorder] keyboard on_press error: {exc}\n")
            sys.stderr.flush()

    def on_release(self, key: Key | KeyCode) -> None:
        try:
            if self.cfg.include_modifiers:
                with self._pressed_keys_lock:
                    self._pressed_keys.discard(self._key_name_for_set(key))

            payload = {
                **self._now_payload_base(),
                "device": "keyboard",
                "action": "release",
                "key": _format_key(key),
            }
            if self.cfg.include_modifiers:
                payload["modifiers"] = self._modifiers_snapshot()

            self._enqueue(payload)
        except Exception as exc:
            sys.stderr.write(f"[input-recorder] keyboard on_release error: {exc}\n")
            sys.stderr.flush()

    # ---- mouse callbacks ----
    def on_move(self, x: int, y: int) -> None:
        try:
            now = time.monotonic()
            if (
                self.cfg.move_interval_s > 0
                and (now - self._last_move_ts) < self.cfg.move_interval_s
            ):
                return
            self._last_move_ts = now
            self._enqueue(
                {
                    **self._now_payload_base(),
                    "device": "mouse",
                    "action": "move",
                    "position": {"x": int(x * self._scale), "y": int(y * self._scale)},
                }
            )
        except Exception as exc:
            sys.stderr.write(f"[input-recorder] mouse on_move error: {exc}\n")
            sys.stderr.flush()

    def on_click(self, x: int, y: int, button: Button, pressed: bool) -> None:
        try:
            self._enqueue(
                {
                    **self._now_payload_base(),
                    "device": "mouse",
                    "action": "press" if pressed else "release",
                    "button": _format_button(button),
                    "position": {"x": int(x * self._scale), "y": int(y * self._scale)},
                }
            )
        except Exception as exc:
            sys.stderr.write(f"[input-recorder] mouse on_click error: {exc}\n")
            sys.stderr.flush()

    def on_scroll(self, x: int, y: int, dx: int, dy: int) -> None:
        try:
            self._enqueue(
                {
                    **self._now_payload_base(),
                    "device": "mouse",
                    "action": "scroll",
                    "delta": {"dx": dx, "dy": dy},
                    "position": {"x": int(x * self._scale), "y": int(y * self._scale)},
                }
            )
        except Exception as exc:
            sys.stderr.write(f"[input-recorder] mouse on_scroll error: {exc}\n")
            sys.stderr.flush()

    # ---- lifecycle ----
    def start(self) -> None:
        self.writer.start()
        self._start_listeners()

    def _start_listeners(self) -> None:
        self._keyboard_listener = keyboard.Listener(
            on_press=self.on_press,
            on_release=self.on_release,
        )
        self._mouse_listener = mouse.Listener(
            on_move=self.on_move,
            on_click=self.on_click,
            on_scroll=self.on_scroll,
        )
        self._keyboard_listener.start()
        self._mouse_listener.start()

    def _stop_listeners(self) -> None:
        for lst in (self._keyboard_listener, self._mouse_listener):
            if lst is None:
                continue
            try:
                lst.stop()
            except Exception:
                pass
        for lst in (self._keyboard_listener, self._mouse_listener):
            if lst is None:
                continue
            try:
                lst.join(timeout=2.0)
            except Exception:
                pass

    def stop(self, reason: str = "stop") -> None:
        if self.stop_event.is_set():
            return
        self.stop_event.set()
        self._stop_listeners()
        # Writer thread will drain remaining queue
        self.writer.join(timeout=5.0)

    def run_forever(self) -> int:
        backoff = self.cfg.restart_backoff_s

        try:
            while not self.stop_event.is_set():
                time.sleep(0.25)

                # Watchdog: restart listeners if they died
                kl = self._keyboard_listener
                ml = self._mouse_listener
                if kl is not None and not kl.is_alive() and not self.stop_event.is_set():
                    self._enqueue(
                        {
                            **self._now_payload_base(),
                            "device": "system",
                            "action": "warn",
                            "msg": "keyboard listener died; restarting",
                        }
                    )
                    self._stop_listeners()
                    time.sleep(backoff)
                    self._start_listeners()

                if ml is not None and not ml.is_alive() and not self.stop_event.is_set():
                    self._enqueue(
                        {
                            **self._now_payload_base(),
                            "device": "system",
                            "action": "warn",
                            "msg": "mouse listener died; restarting",
                        }
                    )
                    self._stop_listeners()
                    time.sleep(backoff)
                    self._start_listeners()

            return 0
        except KeyboardInterrupt:
            self.stop(reason="keyboardinterrupt")
            return 0
        except Exception as exc:
            sys.stderr.write(f"[input-recorder] fatal error: {exc}\n")
            sys.stderr.flush()
            self.stop(reason="fatal_error")
            return 2


# ----------------------------
# CLI
# ----------------------------


def _parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Record global mouse+keyboard input to JSONL.")
    p.add_argument("--out", type=str, default=str(_default_out_path()), help="Output JSONL path.")
    p.add_argument(
        "--move-interval",
        type=float,
        default=0.05,
        help="Mouse move sampling interval (seconds). 0 = log all moves.",
    )
    p.add_argument(
        "--queue-max",
        type=int,
        default=10000,
        help="Max queued events (drops when full).",
    )
    p.add_argument(
        "--restart-backoff",
        type=float,
        default=0.5,
        help="Seconds to wait before restarting dead listeners.",
    )
    p.add_argument("--no-modifiers", action="store_true", help="Do not include modifier snapshot.")
    p.add_argument(
        "--fsync-interval",
        type=float,
        default=0.0,
        help="Call fsync every N seconds (0 disables).",
    )
    p.add_argument(
        "--obs-canvas",
        type=str,
        default=None,
        help="OBS canvas resolution as WxH (e.g. 1920x1080). Passed automatically by the OBS trigger.",
    )
    p.add_argument(
        "--sync-check",
        nargs="?",
        const=15.0,
        type=float,
        default=None,
        metavar="SECONDS",
        help="Pre-flight check (no recording): live-compare what would be logged vs where "
             "the cursor will appear in the video. Run before recording to catch offsets.",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    ns = _parse_args(sys.argv[1:] if argv is None else argv)

    if ns.sync_check is not None:
        # interactive terminal check - do NOT minimize the console
        return run_sync_check(ns.sync_check, ns.obs_canvas)

    minimize_console()   # recording mode: hide the console as before
    out_path = Path(ns.out).expanduser()

    obs_w: int | None = None
    if ns.obs_canvas:
        try:
            parts = ns.obs_canvas.lower().split("x")
            obs_w = int(parts[0])
        except (ValueError, IndexError):
            sys.stderr.write(f"[input-recorder] bad --obs-canvas '{ns.obs_canvas}', ignoring\n")

    recorder_cfg = RecorderConfig(
        out_path=out_path,
        move_interval_s=max(0.0, float(ns.move_interval)),
        queue_max=max(1000, int(ns.queue_max)),
        restart_backoff_s=max(0.1, float(ns.restart_backoff)),
        include_modifiers=not bool(ns.no_modifiers),
        obs_canvas_w=obs_w,
    )
    writer_cfg = WriterConfig(
        flush_every_event=True,
        fsync_interval_s=max(0.0, float(ns.fsync_interval)),
    )

    recorder = InputRecorder(recorder_cfg, writer_cfg)

    def _handle_signal(signum: int, _frame: Any) -> None:
        sys.stderr.write(f"[input-recorder] received signal {signum}, stopping\n")
        sys.stderr.flush()
        recorder.stop(reason=f"signal_{signum}")

    # SIGTERM/SIGINT are the common ones; Windows supports SIGINT; SIGTERM may be limited.
    for sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGINT", None)):
        if sig is not None:
            try:
                signal.signal(sig, _handle_signal)
            except Exception:
                pass

    recorder.start()
    sys.stderr.write(f"[input-recorder] recording to {out_path}\n")
    sys.stderr.flush()
    return recorder.run_forever()


if __name__ == "__main__":
    raise SystemExit(main())