"""Camera-driven OLED presence dimming and sleep controller.

Single lifecycle owner inside the Harness for:
- One managed upstream `hyprsunset --identity` process (neutral CTM brightness 0..100%)
- One managed `wayland-idle` (`ext-idle-notify-v1`) input-activity helper
- Native Hyprland DPMS off/on (`hl.dsp.dpms`) after 60 s with no human visible
  (or pure-black 0% OLED fade without dropping HDMI when WoW/fullscreen/media is active)

Fail-safe invariant: whenever the camera tracker is stopped, asleep, stale,
unenrolled, or this controller shuts down, displays immediately restore to
DPMS on + 100% brightness.
"""

from __future__ import annotations

import asyncio
from collections import deque
import contextlib
import json
import logging
import os
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import CONFIG
from ..execution import trace

logger = logging.getLogger(__name__)

HYPRSUNSET_BIN = "/usr/bin/hyprsunset"
HYPRCTL_BIN = "/usr/bin/hyprctl"
PLAYERCTL_BIN = "/usr/bin/playerctl"
WAYLAND_IDLE_BIN = CONFIG.runtime_dir / "presence-display" / "wayland-idle"
REMOTE_HOLD_STATE_PATH = CONFIG.runtime_dir / "presence-display" / "remote-hold.json"
REMOTE_SUNSHINE_RTSP_PORT = 48110


def _remote_session_marker_path() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(runtime_dir) / "obsidience-remote-sunshine" / "session-active"


def _load_remote_hold_default() -> bool:
    try:
        if REMOTE_HOLD_STATE_PATH.is_file():
            data = json.loads(REMOTE_HOLD_STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("remote_hold"), bool):
                return data["remote_hold"]
    except (OSError, ValueError):
        pass
    return bool(CONFIG.extras.get("presence_remote_hold", False))


def _save_remote_hold_state(enabled: bool) -> None:
    try:
        REMOTE_HOLD_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = REMOTE_HOLD_STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps({"remote_hold": bool(enabled), "updated_at": round(time.time(), 1)}), encoding="utf-8")
        tmp.replace(REMOTE_HOLD_STATE_PATH)
    except OSError as exc:
        logger.warning("Failed to persist presence remote_hold state: %s", exc)


def _probe_remote_session_sync() -> bool:
    """Return True when an isolated remote Sunshine desktop stream is active."""
    if _remote_session_marker_path().exists():
        return True
    port_hex = f":{REMOTE_SUNSHINE_RTSP_PORT:04X}"
    for proc_net in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(proc_net, "r", encoding="ascii", errors="ignore") as fh:
                next(fh, None)
                for line in fh:
                    parts = line.split()
                    if len(parts) >= 4 and parts[3] == "01" and parts[1].endswith(port_hex):
                        return True
        except OSError:
            continue
    return False

GAME_CLASSES = frozenset({
    "wow.exe",
    "wowb.exe",
    "gamescope",
    "lutris",
})


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _smoothstep(x: float) -> float:
    x = _clamp(x, 0.0, 1.0)
    return x * x * (3.0 - 2.0 * x)


@dataclass(frozen=True)
class PresenceDisplayConfig:
    enabled: bool = True
    away_dim_pct: float = 18.0
    approach_min_pct: float = 20.0
    wake_dpms_pct: float = 15.0
    walk_away_delay_s: float = 1.2
    missing_drop_delay_s: float = 3.0
    approach_continuity_grace_s: float = 1.5
    sleep_after_s: float = 60.0
    oled_dpms_after_s: float = 1800.0
    input_idle_ms: int = 2000
    dpms_sleep: bool = True
    dim_slew_pct_per_s: float = 28.0
    approach_slew_pct_per_s: float = 45.0
    wake_slew_pct_per_s: float = 180.0
    default_seated_face_h: float = 260.0
    default_seated_body_w: float = 640.0
    seated_enter_ratio: float = 0.60
    seated_exit_ratio: float = 0.38
    far_ratio: float = 0.18
    owner_score_threshold: float = 0.50
    chair_body_width_ratio: float = 0.55
    chair_body_min_bottom_y: float = 610.0
    chair_max_abs_yaw_deg: float = 52.0

    @classmethod
    def from_config(cls) -> "PresenceDisplayConfig":
        extras = CONFIG.extras
        return cls(
            enabled=extras.get("presence_display_enabled", True) is not False,
            away_dim_pct=float(extras.get("presence_away_dim_pct", 18.0)),
            approach_min_pct=float(extras.get("presence_approach_min_pct", 20.0)),
            wake_dpms_pct=float(extras.get("presence_wake_dpms_pct", 15.0)),
            walk_away_delay_s=float(extras.get("presence_walk_away_delay_s", 1.5)),
            sleep_after_s=float(extras.get("presence_sleep_after_s", 60.0)),
            oled_dpms_after_s=float(extras.get("presence_oled_dpms_after_s", 1800.0)),
            input_idle_ms=int(extras.get("presence_input_idle_ms", 2000)),
            dpms_sleep=extras.get("presence_dpms_sleep", True) is not False,
        )


def _hyprsunset_socket_path() -> Path | None:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    if not runtime_dir or not sig:
        return None
    return Path(runtime_dir) / "hypr" / sig / ".hyprsunset.sock"


def _send_gamma_sync(sock_path: Path, gamma: float) -> bool:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(0.25)
    try:
        s.connect(str(sock_path))
        s.sendall(f"gamma {_clamp(gamma, 0.0, 100.0):.1f}".encode("ascii"))
        resp = s.recv(64)
        return b"ok" in resp
    except OSError:
        return False
    finally:
        s.close()


OLED_DESCRIPTION_TOKENS = ("samsung", "oled", "g95")


def _list_monitors_sync() -> tuple[list[str], list[str]]:
    """Return (oled_monitor_names, non_oled_monitor_names) from Hyprland."""
    oled: list[str] = []
    other: list[str] = []
    try:
        result = subprocess.run(
            [HYPRCTL_BIN, "monitors", "-j"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
        )
        if result.returncode == 0 and result.stdout:
            for mon in json.loads(result.stdout):
                name = str(mon.get("name") or "").strip()
                if not name:
                    continue
                desc = str(mon.get("description") or "").casefold()
                if any(tok in desc for tok in OLED_DESCRIPTION_TOKENS):
                    oled.append(name)
                else:
                    other.append(name)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return oled, other


def _set_dpms_sync(on: bool, monitor: str | None = None) -> bool:
    action = "on" if on else "off"
    if monitor:
        safe_mon = monitor.replace("\\", "").replace('"', "")
        arg = f'hl.dsp.dpms({{action = "{action}", monitor = "{safe_mon}"}})'
    else:
        arg = f'hl.dsp.dpms({{action = "{action}"}})'
    try:
        result = subprocess.run(
            [HYPRCTL_BIN, "dispatch", arg],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=3.0,
            check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _probe_inhibitors_sync() -> tuple[bool, bool]:
    """Return (game_or_fullscreen, media_playing) via passive read-only probes."""
    game_or_fs = False
    media_playing = False
    try:
        res = subprocess.run(
            [HYPRCTL_BIN, "clients", "-j"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=1.5,
            check=False,
        )
        if res.returncode == 0 and res.stdout:
            clients = json.loads(res.stdout)
            for c in clients:
                if not c.get("mapped"):
                    continue
                cls = str(c.get("class") or "").casefold()
                if cls in GAME_CLASSES or cls.startswith("steam_app_"):
                    game_or_fs = True
                    break
                if c.get("fullscreen") in (1, 2):
                    game_or_fs = True
                    break
    except (OSError, ValueError, subprocess.SubprocessError):
        pass

    if Path(PLAYERCTL_BIN).is_file():
        try:
            res = subprocess.run(
                [PLAYERCTL_BIN, "status"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=1.0,
                check=False,
            )
            if res.returncode == 0:
                status = res.stdout.decode("utf-8", "replace").strip().casefold()
                if status == "playing":
                    media_playing = True
        except (OSError, subprocess.SubprocessError):
            pass

    return game_or_fs, media_playing


class PresenceDisplayController:
    """Smooth OLED presence dimming and empty-room sleep driven by owner tracking."""

    def __init__(self, cfg: PresenceDisplayConfig | None = None) -> None:
        self.cfg = cfg or PresenceDisplayConfig.from_config()
        self._enabled = self.cfg.enabled
        self._realtime = None
        self._hyprsunset: asyncio.subprocess.Process | None = None
        self._idle_proc: asyncio.subprocess.Process | None = None
        self._idle_task: asyncio.Task[None] | None = None
        self._loop_task: asyncio.Task[None] | None = None
        self._reassert_tasks: set[asyncio.Task[None]] = set()
        self._running = False

        # Live runtime state
        now = time.monotonic()
        self._state = "disabled" if not self._enabled else "starting"
        self._current_pct = 100.0
        self._target_pct = 100.0
        self._applied_pct = 100.0
        self._slew_rate = self.cfg.wake_slew_pct_per_s
        self._dpms_asleep = False
        self._non_oled_dpms_asleep = False
        self._asleep_monitors: list[str] = []
        self._input_idle = False
        self._last_input_at = now
        self._last_human_at = now
        self._last_owner_face_at = now
        self._last_chair_present_at = now
        self._owner_at_desk = True
        self._seated_face_h = self.cfg.default_seated_face_h
        self._seated_body_w = self.cfg.default_seated_body_w
        self._smooth_face_h: float | None = None
        self._last_proximity: float | None = None
        self._last_owner_verified = False
        self._last_body_in_chair = False
        self._last_face_in_chair = False
        self._last_kinect_ok = False
        self._last_kinect_chair_occupied = False
        self._last_kinect_human_present = False
        self._last_kinect_nearest_z_m: float | None = None
        self._last_kinect_face_enrolled = False
        self._last_face_source = "none"
        self._last_owner_score: float | None = None
        self._last_face_3d_live = False
        self._last_face_z_m: float | None = None
        self._last_nose_relief_mm: float | None = None
        self._last_kinect_chair_motion_at = now
        self._last_kinect_room_motion_at = now
        self._kinect_chair_ref: tuple[float, float, float, float, float, float] | None = None
        self._kinect_room_ref: tuple[float, float, float, float, float, float] | None = None
        self._approach_far_z: float | None = None
        self._approach_min_z: float | None = None
        self._last_corridor_seen_at = 0.0
        self._last_approach_progress_at = 0.0
        self._cam_empty_since: float | None = None
        self._last_kinect_absorb_at = 0.0
        self._last_very_close_lean_at = 0.0
        self._last_cam_zoom_factor = 1.0
        self._recent_transitions: deque[dict[str, Any]] = deque(maxlen=12)
        self._game_or_fullscreen = False
        self._media_playing = False
        self._remote_hold = _load_remote_hold_default()
        self._remote_session_active = False
        self._last_inhibitor_check = 0.0
        self._hyprsunset_ready = False
        self._idle_ready = False
        self._last_error = ""
        self._last_hyprsunset_start = 0.0

    async def start(self, realtime_runtime=None) -> None:
        if self._running:
            return
        self._realtime = realtime_runtime
        self._running = True
        if not self._enabled:
            self._state = "disabled"
            return
        if not os.environ.get("WAYLAND_DISPLAY") or not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
            self._state = "unavailable"
            self._last_error = "wayland_or_hyprland_env_missing"
            return
        await self._ensure_hyprsunset()
        await self._start_idle_watcher()
        self._state = "seated"
        self._loop_task = asyncio.create_task(self._control_loop(), name="presence-display-loop")

    async def stop(self) -> None:
        self._running = False
        for task in list(self._reassert_tasks):
            task.cancel()
        self._reassert_tasks.clear()
        for task in (self._loop_task, self._idle_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._loop_task = None
        self._idle_task = None
        # Always restore full brightness and wake displays before releasing hyprsunset.
        await self._restore_full_now()
        await self._stop_proc(self._idle_proc)
        self._idle_proc = None
        self._idle_ready = False
        await self._stop_proc(self._hyprsunset)
        self._hyprsunset = None
        self._hyprsunset_ready = False
        self._state = "stopped"

    async def set_enabled(self, enabled: bool) -> dict[str, Any]:
        enabled = bool(enabled)
        if enabled == self._enabled:
            return self.snapshot()
        self._enabled = enabled
        if not enabled:
            self._state = "disabled"
            await self._restore_full_now()
            trace.emit("status", "Presence display dimming disabled")
        else:
            if not self._hyprsunset_ready:
                await self._ensure_hyprsunset()
            if not self._idle_ready:
                await self._start_idle_watcher()
            now = time.monotonic()
            self._last_human_at = now
            self._last_owner_face_at = now
            self._state = "seated"
            if self._loop_task is None or self._loop_task.done():
                self._loop_task = asyncio.create_task(self._control_loop(), name="presence-display-loop")
            trace.emit("status", "Presence display dimming enabled")
        return self.snapshot()

    async def set_remote_hold(self, enabled: bool) -> dict[str, Any]:
        enabled = bool(enabled)
        _save_remote_hold_state(enabled)
        if enabled == self._remote_hold:
            return self.snapshot()
        self._remote_hold = enabled
        if enabled and self._dpms_asleep:
            # Keep OLED HDMI-hot for remote Sunshine/screencopy; non-OLED LCDs stay asleep.
            oled_mons, _ = await asyncio.to_thread(_list_monitors_sync)
            for mon in oled_mons:
                await asyncio.to_thread(_set_dpms_sync, True, mon)
            self._dpms_asleep = False
            self._schedule_wake_reassert()
        trace.emit(
            "status",
            "Presence remote OLED DPMS hold enabled (OLED stays HDMI-hot)"
            if enabled else "Presence remote OLED DPMS hold disabled",
        )
        return self.snapshot()

    async def wake_now(self, reason: str = "manual") -> dict[str, Any]:
        now = time.monotonic()
        self._last_input_at = now
        self._input_idle = False
        self._last_human_at = now
        self._last_owner_face_at = now
        await self._restore_full_now()
        self._state = "active_input" if self._enabled else "disabled"
        trace.emit("status", f"Presence display restored ({reason})")
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        return {
            "enabled": self._enabled,
            "state": self._state,
            "brightness_pct": round(self._current_pct, 1),
            "target_pct": round(self._target_pct, 1),
            "dpms_asleep": self._dpms_asleep,
            "non_oled_dpms_asleep": self._non_oled_dpms_asleep,
            "remote_hold": self._remote_hold,
            "remote_session_active": self._remote_session_active,
            "oled_dpms_inhibited": bool(
                self._remote_hold or self._remote_session_active
                or self._game_or_fullscreen or self._media_playing
                or not self.cfg.dpms_sleep
            ),
            "pure_black_only": bool(
                self._game_or_fullscreen or self._media_playing
                or self._remote_hold or self._remote_session_active
            ),
            "game_or_fullscreen": self._game_or_fullscreen,
            "media_playing": self._media_playing,
            "owner_verified": self._last_owner_verified,
            "owner_score": self._last_owner_score,
            "face_source": self._last_face_source,
            "kinect_face_enrolled": self._last_kinect_face_enrolled,
            "face_3d_live": self._last_face_3d_live,
            "face_z_m": self._last_face_z_m,
            "nose_relief_mm": self._last_nose_relief_mm,
            "owner_at_desk": self._owner_at_desk,
            "body_in_chair": self._last_body_in_chair,
            "face_in_chair": self._last_face_in_chair,
            "kinect_ok": self._last_kinect_ok,
            "kinect_chair_occupied": self._last_kinect_chair_occupied,
            "kinect_human_present": self._last_kinect_human_present,
            "kinect_nearest_z_m": None if self._last_kinect_nearest_z_m is None else round(self._last_kinect_nearest_z_m, 3),
            "cam_zoom_factor": round(self._last_cam_zoom_factor, 2),
            "proximity": None if self._last_proximity is None else round(self._last_proximity, 3),
            "seated_face_h": round(self._seated_face_h, 1),
            "seated_body_w": round(self._seated_body_w, 1),
            "absent_s": round(max(0.0, now - self._last_human_at), 1),
            "input_idle": self._input_idle,
            "hyprsunset_ready": self._hyprsunset_ready,
            "wayland_idle_ready": self._idle_ready,
            "sleep_after_s": self.cfg.sleep_after_s,
            "oled_dpms_after_s": self.cfg.oled_dpms_after_s,
            "away_dim_pct": self.cfg.away_dim_pct,
            "recent_transitions": list(self._recent_transitions),
            "error": self._last_error or None,
        }

    async def _stop_proc(self, proc: asyncio.subprocess.Process | None) -> None:
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=1.0)

    async def _ensure_hyprsunset(self) -> bool:
        sock = _hyprsunset_socket_path()
        if sock is None:
            self._hyprsunset_ready = False
            self._last_error = "hyprsunset_socket_path_unavailable"
            return False
        if self._hyprsunset is not None and self._hyprsunset.returncode is None and sock.exists():
            self._hyprsunset_ready = True
            return True
        # Check if an existing hyprsunset already serves this compositor session.
        if sock.exists() and await asyncio.to_thread(_send_gamma_sync, sock, self._current_pct):
            self._hyprsunset_ready = True
            self._last_error = ""
            return True
        now = time.monotonic()
        if now - self._last_hyprsunset_start < 5.0:
            return False
        self._last_hyprsunset_start = now
        if not Path(HYPRSUNSET_BIN).is_file():
            self._hyprsunset_ready = False
            self._last_error = "hyprsunset_not_installed"
            return False
        try:
            self._hyprsunset = await asyncio.create_subprocess_exec(
                HYPRSUNSET_BIN, "--identity", "--gamma", "100",
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            self._hyprsunset_ready = False
            self._last_error = f"hyprsunset_spawn_failed: {exc}"
            return False
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if self._hyprsunset.returncode is not None:
                break
            if sock.exists() and await asyncio.to_thread(_send_gamma_sync, sock, 100.0):
                self._hyprsunset_ready = True
                self._last_error = ""
                self._applied_pct = 100.0
                return True
            await asyncio.sleep(0.1)
        self._hyprsunset_ready = False
        self._last_error = "hyprsunset_start_timeout"
        return False

    async def _start_idle_watcher(self) -> None:
        if self._idle_task is not None and not self._idle_task.done():
            return
        if not WAYLAND_IDLE_BIN.is_file():
            self._idle_ready = False
            return
        self._idle_task = asyncio.create_task(self._watch_idle(), name="presence-wayland-idle")

    async def _watch_idle(self) -> None:
        while self._running:
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    str(WAYLAND_IDLE_BIN), str(self.cfg.input_idle_ms),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                self._idle_proc = proc
                assert proc.stdout is not None
                while self._running:
                    raw = await proc.stdout.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", "replace").strip()
                    now = time.monotonic()
                    if line == "ready":
                        self._idle_ready = True
                    elif line == "idle":
                        self._input_idle = True
                    elif line == "active":
                        self._input_idle = False
                        self._last_input_at = now
                        self._last_human_at = now
                        self._last_owner_face_at = now
                        if self._dpms_asleep:
                            self._dpms_asleep = False
                            self._non_oled_dpms_asleep = False
                            self._asleep_monitors = []
                            self._current_pct = 35.0
                            self._target_pct = 100.0
                            self._slew_rate = self.cfg.wake_slew_pct_per_s
                            await self._apply_gamma(35.0, force=True)
                            self._schedule_wake_reassert()
                        elif self._non_oled_dpms_asleep:
                            self._non_oled_dpms_asleep = False
                            self._asleep_monitors = []
                            self._target_pct = 100.0
                            self._slew_rate = self.cfg.wake_slew_pct_per_s
                            self._schedule_wake_reassert()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("wayland-idle watcher error: %s", exc)
            finally:
                self._idle_ready = False
                await self._stop_proc(proc)
                if self._idle_proc is proc:
                    self._idle_proc = None
            if self._running:
                await asyncio.sleep(2.0)

    def _voice_active(self) -> bool:
        rt = self._realtime
        if rt is None:
            return False
        try:
            snap = rt.snapshot()
        except Exception:
            return False
        if snap.get("command_open") or snap.get("user_speaking") or snap.get("awaiting_follow_up"):
            return True
        playback = snap.get("playback") or {}
        return playback.get("status") not in (None, "", "idle")

    async def _apply_gamma(self, value: float, *, force: bool = False) -> None:
        clamped = _clamp(value, 0.0, 100.0)
        if not force and abs(clamped - self._applied_pct) < 0.4 and clamped not in (0.0, 100.0):
            return
        sock = _hyprsunset_socket_path()
        if sock is None:
            return
        ok = await asyncio.to_thread(_send_gamma_sync, sock, clamped)
        if ok:
            self._applied_pct = clamped
            self._hyprsunset_ready = True
        else:
            self._hyprsunset_ready = False

    def _schedule_wake_reassert(self) -> None:
        async def _reassert() -> None:
            for delay in (0.6, 1.8):
                await asyncio.sleep(delay)
                if not self._running or self._dpms_asleep:
                    return
                await self._apply_gamma(self._current_pct, force=True)

        task = asyncio.create_task(_reassert(), name="presence-dpms-reassert")
        self._reassert_tasks.add(task)
        task.add_done_callback(self._reassert_tasks.discard)

    async def _wake_dpms(self, initial_pct: float) -> None:
        if self._dpms_asleep:
            self._current_pct = _clamp(initial_pct, 0.0, 100.0)
            await self._apply_gamma(self._current_pct, force=True)
            await asyncio.to_thread(_set_dpms_sync, True)
            self._dpms_asleep = False
            self._non_oled_dpms_asleep = False
            self._asleep_monitors = []
            self._schedule_wake_reassert()
        elif self._non_oled_dpms_asleep:
            # Samsung OLED stayed HDMI-hot at 0% black; wake ONLY the non-OLED LCDs
            # without disturbing the OLED link or jumping _current_pct off 0%.
            monitors = list(self._asleep_monitors)
            for mon in monitors:
                await asyncio.to_thread(_set_dpms_sync, True, mon)
            self._non_oled_dpms_asleep = False
            self._asleep_monitors = []
            self._schedule_wake_reassert()

    async def _sleep_non_oled_dpms(self) -> bool:
        """Sleep non-OLED LCDs at 60 s while keeping OLED HDMI-hot at 0% pure black.

        Returns True if an OLED display was kept hot at 0% black, or False if no OLED
        was detected (caller should fall back to full DPMS sleep).
        """
        if self._non_oled_dpms_asleep:
            return True
        oled_mons, other_mons = await asyncio.to_thread(_list_monitors_sync)
        if not oled_mons:
            return False
        await self._apply_gamma(0.0, force=True)
        asleep: list[str] = []
        for mon in other_mons:
            if await asyncio.to_thread(_set_dpms_sync, False, mon):
                asleep.append(mon)
        self._asleep_monitors = asleep
        self._non_oled_dpms_asleep = True
        return True

    async def _sleep_dpms(self) -> None:
        if self._dpms_asleep:
            return
        await self._apply_gamma(0.0, force=True)
        ok = await asyncio.to_thread(_set_dpms_sync, False)
        if ok:
            self._dpms_asleep = True
            self._non_oled_dpms_asleep = True

    async def _restore_full_now(self) -> None:
        self._target_pct = 100.0
        self._current_pct = 100.0
        self._slew_rate = self.cfg.wake_slew_pct_per_s
        if self._dpms_asleep or self._non_oled_dpms_asleep:
            await asyncio.to_thread(_set_dpms_sync, True)
            self._dpms_asleep = False
            self._non_oled_dpms_asleep = False
            self._asleep_monitors = []
        await self._apply_gamma(100.0, force=True)

    def _transition(self, new_state: str, detail: dict[str, Any] | None = None) -> None:
        if new_state == self._state:
            return
        prev = self._state
        self._state = new_state
        labels = {
            "away_dim": "Displays dimming (owner stepped away)",
            "blackout": "Displays faded to pure black (empty room, game/media open)",
            "dpms_sleep": "Displays sleeping (no human visible for 60s)",
            "waking": "Displays waking gently (owner detected approaching)",
            "approaching": "Displays brightening as owner approaches",
            "seated": "Displays at full brightness (owner seated)",
            "active_input": "Displays at full brightness (input/voice active)",
            "failsafe": "Displays restored to full brightness (camera unavailable)",
        }
        msg = labels.get(new_state, f"Presence display -> {new_state}")
        payload = {"event": "presence.display", "from": prev, "to": new_state, **(detail or {})}
        self._recent_transitions.append({"ts": round(time.time(), 1), "from": prev, "to": new_state, **(detail or {})})
        trace.emit("status", msg, [json.dumps(payload, sort_keys=True)])

    def _is_face_in_chair(self, any_face_box: Any, pose: Any, zoom_factor: float = 1.0) -> bool:
        """True when a desk-close face is looking across the monitors while owner is already seated."""
        if not isinstance(any_face_box, list) or len(any_face_box) != 4:
            return False
        fh = float(any_face_box[3]) / max(1.0, zoom_factor)
        if fh < self.cfg.seated_exit_ratio * self._seated_face_h:
            return False
        if isinstance(pose, dict) and pose.get("yaw") is not None:
            if abs(float(pose["yaw"])) > self.cfg.chair_max_abs_yaw_deg:
                return False
        return True

    def _is_body_in_chair(self, body_box: Any, pose: Any, zoom_factor: float = 1.0) -> bool:
        """True when a desk-close seated torso occupies the chair (e.g. looking at lower/side screens)."""
        if not isinstance(body_box, list) or len(body_box) != 4:
            return False
        x1, y1, x2, y2 = (float(v) for v in body_box)
        z = max(1.0, zoom_factor)
        bw = (x2 - x1) / z
        bh = (y2 - y1) / z
        if bw <= 0.0 or bh <= 0.0:
            return False
        # Standing right up pushes the head against the top border and narrows the shoulder silhouette.
        if y1 < 35.0 and bw < 0.78 * self._seated_body_w:
            return False
        if bw < self.cfg.chair_body_width_ratio * self._seated_body_w:
            return False
        if y2 < self.cfg.chair_body_min_bottom_y:
            return False
        if isinstance(pose, dict) and pose.get("yaw") is not None:
            if abs(float(pose["yaw"])) > self.cfg.chair_max_abs_yaw_deg:
                return False
        return True

    def _proximity_target(self, face_h: float) -> tuple[float, float]:
        ratio = face_h / max(1.0, self._seated_face_h)
        enter = self.cfg.seated_enter_ratio
        far = self.cfg.far_ratio
        if ratio >= enter:
            return 1.0, 100.0
        p = _smoothstep((ratio - far) / max(0.05, enter - far))
        lo = self.cfg.approach_min_pct
        return p, lo + (100.0 - lo) * p

    def _metric_proximity_target(self, z_m: float) -> tuple[float, float]:
        """Smooth OLED brightness curve from Kinect v2 millimeter-calibrated distance."""
        if z_m <= 1.05:
            return 1.0, 100.0
        p = _smoothstep((3.20 - z_m) / (3.20 - 1.05))
        lo = self.cfg.approach_min_pct
        return p, lo + (100.0 - lo) * p

    async def _control_loop(self) -> None:
        from . import kinect2, tracking

        last_tick = time.monotonic()
        while self._running:
            now = time.monotonic()
            dt = _clamp(now - last_tick, 0.01, 0.5)
            last_tick = now

            if not self._enabled:
                await asyncio.sleep(0.5)
                continue

            if not self._hyprsunset_ready:
                await self._ensure_hyprsunset()

            cam = tracking.snapshot()
            cam_ok = (
                cam.get("enabled") is True
                and cam.get("state") == "running"
                and cam.get("enrolled") is True
                and cam.get("awake") is not False
                and cam.get("fresh") is True
                and (cam.get("frame_age_s") is None or float(cam["frame_age_s"]) <= 2.5)
            )
            cam_zoom = max(1.0, float(cam.get("zoom_factor") or 1.0)) if cam_ok else 1.0
            self._last_cam_zoom_factor = cam_zoom

            kin = kinect2.snapshot()
            kinect_ok = (
                kin.get("enabled") is True
                and kin.get("state") == "running"
                and kin.get("fresh") is True
            )
            kinect_bg_cal = bool(kin.get("bg_calibrated")) if kinect_ok else False
            kinect_chair = kin.get("chair") if kinect_ok and isinstance(kin.get("chair"), dict) else None
            kinect_people = kin.get("people") if kinect_ok and isinstance(kin.get("people"), list) else []
            kinect_chair_motion = int(kin.get("chair_motion_cells") or 0) if kinect_ok else 0
            kinect_room_motion = int(kin.get("motion_cells") or 0) if kinect_ok else 0

            # Track true 3D macro centroid displacement (>= 4.5 cm) instead of raw ToF cell
            # jitter: dark mesh office chairs produce 40..70 shot-noise cells/frame while their
            # 3D centroid stays static within +/- 2 mm, whereas a real human shifts >= 4.5 cm.
            if kinect_chair is not None:
                c_sig = (
                    float(kinect_chair.get("x", 0.0)),
                    float(kinect_chair.get("y", 0.0)),
                    float(kinect_chair.get("z", 9.9)),
                    float(kinect_chair.get("head_x", 0.0)),
                    float(kinect_chair.get("head_y", 0.0)),
                    float(kinect_chair.get("head_z", 9.9)),
                )
                if self._kinect_chair_ref is None:
                    self._kinect_chair_ref = c_sig
                else:
                    r = self._kinect_chair_ref
                    body_d = ((c_sig[0] - r[0]) ** 2 + (c_sig[1] - r[1]) ** 2 + (c_sig[2] - r[2]) ** 2) ** 0.5
                    head_d = ((c_sig[3] - r[3]) ** 2 + (c_sig[4] - r[4]) ** 2 + (c_sig[5] - r[5]) ** 2) ** 0.5
                    if body_d >= 0.030 or head_d >= 0.035:
                        self._kinect_chair_ref = c_sig
                        self._last_kinect_chair_motion_at = now
                        self._last_kinect_room_motion_at = now
            else:
                self._kinect_chair_ref = None

            non_chair = next(
                (p for p in kinect_people if isinstance(p, dict) and not p.get("in_chair")),
                None,
            )
            if non_chair is not None:
                p_sig = (
                    float(non_chair.get("x", 0.0)),
                    float(non_chair.get("y", 0.0)),
                    float(non_chair.get("z", 9.9)),
                    float(non_chair.get("head_x", 0.0)),
                    float(non_chair.get("head_y", 0.0)),
                    float(non_chair.get("head_z", 9.9)),
                )
                if self._kinect_room_ref is None:
                    self._kinect_room_ref = p_sig
                else:
                    r = self._kinect_room_ref
                    body_d = ((p_sig[0] - r[0]) ** 2 + (p_sig[1] - r[1]) ** 2 + (p_sig[2] - r[2]) ** 2) ** 0.5
                    head_d = ((p_sig[3] - r[3]) ** 2 + (p_sig[4] - r[4]) ** 2 + (p_sig[5] - r[5]) ** 2) ** 0.5
                    if body_d >= 0.050 or head_d >= 0.060:
                        self._kinect_room_ref = p_sig
                        self._last_kinect_room_motion_at = now
            else:
                self._kinect_room_ref = None
            kinect_chair_z = float(kinect_chair.get("z", 9.9)) if kinect_chair is not None else 9.9
            kinect_head_z = float(kinect_chair.get("head_z", kinect_chair_z)) if kinect_chair is not None else 9.9
            kinect_chair_min_z = float(kinect_chair.get("min_z", kinect_chair_z)) if kinect_chair is not None else 9.9
            kinect_chair_cells = int(kinect_chair.get("cells") or 0) if kinect_chair is not None else 0
            # Seated human sits at ~0.50..0.95 m with 1,500..3,000+ foreground cells
            # (an empty rolling office chair sits ~1.05..1.25 m and is motionless).
            # Keep strict 8 s motion gating when entering/unverified, but allow calm
            # reading/looking down while already seated at close desk distance.
            if self._owner_at_desk and non_chair is None and kinect_chair_z <= 0.88 and kinect_chair_cells >= 900:
                chair_motion_window_s = 90.0
            elif self._owner_at_desk and non_chair is None and kinect_chair_z <= 0.98 and kinect_chair_cells >= 650:
                chair_motion_window_s = 45.0
            else:
                chair_motion_window_s = 8.0
            kinect_chair_motion_fresh = (now - self._last_kinect_chair_motion_at) <= chair_motion_window_s
            kinect_room_motion_fresh = (now - self._last_kinect_room_motion_at) <= 12.0
            max_chair_z = 1.04 if self._owner_at_desk else 0.98
            max_head_z = 1.02 if self._owner_at_desk else 0.94
            kinect_chair_close = bool(
                kinect_ok
                and kin.get("chair_occupied") is True
                and kinect_chair is not None
                and kinect_chair_z <= max_chair_z
                and kinect_head_z <= max_head_z
            )
            kinect_human_present = bool(kinect_ok and kin.get("human_present") is True)
            kinect_nearest_z = (
                float(kin["nearest_z_m"])
                if kinect_ok and kin.get("nearest_z_m") is not None else None
            )
            self._last_kinect_ok = kinect_ok
            self._last_kinect_human_present = kinect_human_present
            self._last_kinect_nearest_z_m = kinect_nearest_z

            # Fail-safe: only when BOTH camera tracking and Kinect 3D ToF are unavailable.
            if not cam_ok and not kinect_ok:
                self._last_owner_verified = False
                self._last_kinect_chair_occupied = False
                self._last_proximity = None
                self._target_pct = 100.0
                self._slew_rate = self.cfg.wake_slew_pct_per_s
                if self._dpms_asleep or self._non_oled_dpms_asleep:
                    await self._wake_dpms(100.0)
                self._transition("failsafe", {"cam_state": cam.get("state"), "awake": cam.get("awake"),
                                              "kinect_state": kin.get("state")})
            else:
                target_label = str(cam.get("target") or "unknown") if cam_ok else "kinect_only"
                face_count = int(cam.get("face_count") or 0) if cam_ok else 0
                body_count = int(cam.get("body_count") or 0) if cam_ok else 0
                cam_owner_score = cam.get("owner_score") if cam_ok else None
                face_box = cam.get("face_box") if cam_ok else None
                any_face_box = cam.get("any_face_box") if cam_ok else None
                body_box = cam.get("body_box") if cam_ok else None
                pose = cam.get("pose") if cam_ok else None
                has_face_box = isinstance(face_box, list) and len(face_box) == 4 and float(face_box[3]) > 0.0
                face_h = (float(face_box[3]) / cam_zoom) if has_face_box else None
                body_in_chair = self._is_body_in_chair(body_box, pose, cam_zoom)
                cam_face_in_chair = self._is_face_in_chair(any_face_box, pose, cam_zoom)

                # Primary face verification: Kinect v2 Active 850 nm IR + 3D Depth (+ Far RGB)
                # using SCRFD-10GF + ArcFace-R50. Works in pitch darkness with 3D anti-spoofing
                # and removes reliance on OBSBOT for face verification once enrolled.
                kin_face = kin.get("face") if kinect_ok and isinstance(kin.get("face"), dict) else {}
                kin_face_enrolled = bool(kin_face.get("enrolled"))
                kin_face_fresh = bool(kinect_ok and kin_face.get("fresh") is True)
                kin_face_live = bool(kin_face_fresh and kin_face.get("depth_3d_live") is True)
                kin_face_count = int(kin_face.get("face_count") or 0) if kin_face_fresh else 0
                kin_face_box = kin_face.get("face_box") if kin_face_fresh else None
                kin_face_box_h = (
                    float(kin_face_box[3])
                    if isinstance(kin_face_box, list) and len(kin_face_box) == 4 else 0.0
                )
                kin_face_src = str(kin_face.get("source") or "none") if kin_face_fresh else "none"
                kin_face_z = (
                    float(kin_face["face_z_m"])
                    if kin_face_fresh and kin_face.get("face_z_m") is not None else None
                )
                # When already verified seated, looking down at lower monitors or leaning
                # inside Kinect's 0.50 m ToF floor drops depth_3d_live even while Kinect RGB/IR
                # still sees a large close face in the chair. Keep strict 3D anti-spoofing
                # for wake/entry (_owner_at_desk is False).
                kin_seated_close_face = bool(
                    self._owner_at_desk
                    and kin_face_fresh
                    and kin_face_count >= 1
                    and (
                        (kin_face_z is not None and kin_face_z <= 1.05)
                        or (kin_face_src == "kinect_rgb" and kin_face_box_h >= 75.0)
                        or (kin_face_src == "kinect_ir" and kin_face_box_h >= 48.0)
                    )
                )
                kin_face_in_chair = bool(
                    (kin_face_live and kin_face_z is not None and kin_face_z <= 1.00)
                    or kin_seated_close_face
                )
                kin_owner_verified = bool(kin_face_fresh and kin_face.get("verified") is True)
                kin_owner_matching = bool(
                    kin_face_fresh and (kin_face.get("matching") is True or kin_face.get("verified") is True)
                )

                if kinect_ok and kin_face_enrolled:
                    owner_verified = kin_owner_verified
                    owner_matching = kin_owner_matching
                    owner_score = kin_face.get("score") if kin_face_fresh else None
                    face_source = str(kin_face.get("source") or "none") if kin_face_fresh else "none"
                    if kin_face_fresh:
                        target_label = str(kin_face.get("target") or target_label)
                else:
                    owner_verified = cam_ok and target_label == "owner_verified" and has_face_box
                    owner_matching = (
                        cam_ok
                        and target_label in ("owner_verified", "confirming_owner")
                        and has_face_box
                        and (cam_owner_score is None or float(cam_owner_score) >= self.cfg.owner_score_threshold)
                    )
                    owner_score = cam_owner_score
                    face_source = "obsbot_fallback" if owner_verified or owner_matching else "none"

                face_in_chair = bool(kin_face_in_chair or cam_face_in_chair)
                self._last_body_in_chair = body_in_chair
                self._last_face_in_chair = face_in_chair
                self._last_owner_verified = owner_verified
                self._last_kinect_face_enrolled = kin_face_enrolled
                self._last_face_source = face_source
                self._last_owner_score = owner_score
                self._last_face_3d_live = kin_face_live
                self._last_face_z_m = round(kin_face_z, 3) if kin_face_z is not None else None
                self._last_nose_relief_mm = kin_face.get("nose_relief_mm") if kin_face_fresh else None

                kin_sees_face = bool(kin_face_live or kin_owner_matching or kin_seated_close_face)
                cam_sees_human = face_count > 0 or body_count > 0 or kin_sees_face
                # OBSBOT actively watching someone who left the chair (walking away / standing).
                # Never treat a live desk-close occupant (Kinect z <= 0.88 m) as walking away
                # just from gimbal yaw while looking across side monitors.
                kinect_very_close_live = bool(
                    kinect_chair_close
                    and kinect_chair_z <= 0.88
                    and kinect_head_z <= 0.84
                    and kinect_chair_motion_fresh
                )
                cam_walking_away = (
                    cam_ok and body_count >= 1
                    and not body_in_chair and not face_in_chair and not owner_verified
                    and not kinect_very_close_live
                )
                # Leaning forward closer than Kinect v2's ~0.50 m ToF minimum range causes
                # depth cells to clip out. Hold seated state briefly when depth drops right
                # after a close lean-in with no outward retreat or room-body motion.
                if non_chair is not None or cam_walking_away or (kinect_chair is not None and kinect_chair_z >= 0.90):
                    self._last_very_close_lean_at = 0.0
                elif self._owner_at_desk and (
                    (kinect_chair is not None and (kinect_chair_min_z <= 0.56 or kinect_head_z <= 0.62))
                    or (kin_seated_close_face and kin_face_box_h >= 120.0)
                ):
                    self._last_very_close_lean_at = now
                lean_in_hold = bool(
                    self._owner_at_desk
                    and not cam_walking_away
                    and non_chair is None
                    and (now - self._last_very_close_lean_at) <= 10.0
                    and (kinect_chair is None or kinect_chair_z <= 0.88)
                )
                if (cam_ok or kin_face_fresh) and not cam_sees_human:
                    if self._cam_empty_since is None:
                        self._cam_empty_since = now
                else:
                    self._cam_empty_since = None

                # If camera + Kinect IR see an empty desk/room for >=4s AND Kinect's 3D
                # macro centroid has stayed static for >=3s (moved empty rolling office chair),
                # absorb it into Kinect's static background! Never absorb a close seated torso.
                if (
                    kinect_ok
                    and not self._owner_at_desk
                    and not (kinect_chair is not None and kinect_chair_z <= 0.95 and kinect_chair_cells >= 650)
                    and self._cam_empty_since is not None
                    and (now - self._cam_empty_since) >= 4.0
                    and (now - self._last_kinect_room_motion_at) >= 3.0
                    and (now - self._last_kinect_chair_motion_at) >= 3.0
                    and (kinect_human_present or kin.get("chair_occupied") is True)
                    and (now - self._last_kinect_absorb_at) >= 15.0
                ):
                    self._last_kinect_absorb_at = now
                    await kinect2.SERVICE.absorb_bg()

                # Fuse Kinect chair occupancy cleanly:
                # - Never override OBSBOT when OBSBOT sees a body actively walking away.
                # - When OBSBOT or Kinect face sees a human in frame, close chair distance confirms seated.
                # - When looking down or leaning into ToF min-range while already seated, allow
                #   the longer close-seated stillness window and brief lean-in hold.
                if cam_walking_away:
                    kinect_chair_occupied = False
                elif cam_sees_human:
                    kinect_chair_occupied = bool(kinect_chair_close or lean_in_hold or (
                        kinect_ok and kin.get("chair_occupied") is True
                        and kinect_chair_z <= 1.05 and (body_in_chair or face_in_chair or owner_verified)
                    ))
                else:
                    kinect_chair_occupied = bool((kinect_chair_close and kinect_chair_motion_fresh) or lean_in_hold)
                self._last_kinect_chair_occupied = kinect_chair_occupied

                # A static empty chair in Kinect must never reset absent_s to 0.
                human_seen = cam_sees_human or kinect_chair_occupied or (kinect_human_present and kinect_room_motion_fresh)

                # Track active return to the desk chair and inward approach along the
                # desk corridor so dim/dark monitors brighten smoothly on walk-up without
                # waiting for mouse/keyboard input or waking sleep for distant passersby.
                kinect_chair_active_now = bool(
                    kinect_chair_close
                    and (now - self._last_kinect_chair_motion_at) <= 2.5
                )
                active_chair_return = bool(
                    (not cam_walking_away)
                    and (
                        kinect_chair_active_now
                        or (body_in_chair and (kinect_chair_close or not kinect_ok))
                        or (face_in_chair and (kinect_chair_close or not kinect_ok))
                    )
                )

                corridor_z: float | None = None
                if kinect_ok and kinect_people:
                    for p in kinect_people:
                        if not isinstance(p, dict):
                            continue
                        if p.get("in_chair") and not kinect_chair_active_now:
                            continue
                        px = float(p.get("x", 9.9))
                        pz = float(p.get("z", 9.9))
                        if abs(px) <= 0.90 and 0.45 <= pz <= 2.80:
                            corridor_z = pz
                            break

                if self._owner_at_desk or not kinect_ok:
                    self._approach_far_z = None
                    self._approach_min_z = None
                    self._last_approach_progress_at = 0.0
                elif corridor_z is not None and kinect_room_motion_fresh:
                    self._last_corridor_seen_at = now
                    if self._approach_far_z is None or corridor_z > self._approach_far_z:
                        self._approach_far_z = corridor_z
                    if self._approach_min_z is None or corridor_z < self._approach_min_z:
                        self._approach_min_z = corridor_z
                    if (self._approach_far_z - corridor_z) >= 0.22:
                        if corridor_z <= (self._approach_min_z + 0.25):
                            self._last_approach_progress_at = now
                        else:
                            # Turned around and started retreating again -> stop approach brighten.
                            self._last_approach_progress_at = 0.0
                            self._approach_far_z = corridor_z
                            self._approach_min_z = corridor_z
                elif (now - self._last_corridor_seen_at) > 2.5:
                    self._approach_far_z = None
                    self._approach_min_z = None
                    self._last_approach_progress_at = 0.0

                kinect_approaching = bool(
                    not self._owner_at_desk
                    and corridor_z is not None
                    and (now - self._last_approach_progress_at) <= 2.5
                )

                if human_seen:
                    self._last_human_at = now
                if owner_verified:
                    self._last_owner_face_at = now
                    if face_h is not None:
                        if self._smooth_face_h is None:
                            self._smooth_face_h = face_h
                        else:
                            self._smooth_face_h = 0.65 * self._smooth_face_h + 0.35 * face_h
                elif owner_matching and face_h is not None:
                    self._smooth_face_h = face_h if self._smooth_face_h is None else (
                        0.65 * self._smooth_face_h + 0.35 * face_h
                    )

                # Auto-calibrate seated face height and chair torso width during active input.
                # Cap the upper bound so leaning in close to inspect text never inflates the
                # baseline and causes normal leaned-back posture to dip below threshold.
                if not self._input_idle:
                    if owner_verified and face_h is not None and face_h >= 120.0:
                        sample_h = min(face_h, 290.0)
                        self._seated_face_h = _clamp(
                            0.96 * self._seated_face_h + 0.04 * sample_h, 140.0, 290.0,
                        )
                    if isinstance(body_box, list) and len(body_box) == 4:
                        bw = (float(body_box[2]) - float(body_box[0])) / cam_zoom
                        by2 = float(body_box[3])
                        if bw >= 350.0 and by2 >= self.cfg.chair_body_min_bottom_y:
                            sample_w = min(bw, 700.0)
                            self._seated_body_w = _clamp(
                                0.95 * self._seated_body_w + 0.05 * sample_w, 450.0, 700.0,
                            )

                absent_s = max(0.0, now - self._last_human_at)
                no_owner_face_s = max(0.0, now - self._last_owner_face_at)
                voice_active = self._voice_active()

                # Refresh game/media/remote-session inhibitor state periodically.
                marker_active = _remote_session_marker_path().exists()
                if marker_active:
                    self._remote_session_active = True
                if (now - self._last_inhibitor_check >= 3.0):
                    self._last_inhibitor_check = now
                    self._remote_session_active = marker_active or await asyncio.to_thread(
                        _probe_remote_session_sync,
                    )
                    if self._input_idle:
                        self._game_or_fullscreen, self._media_playing = await asyncio.to_thread(
                            _probe_inhibitors_sync,
                        )

                keep_oled_hot = bool(self._remote_hold or self._remote_session_active)
                if keep_oled_hot and self._dpms_asleep:
                    oled_mons, _ = await asyncio.to_thread(_list_monitors_sync)
                    if oled_mons:
                        for mon in oled_mons:
                            await asyncio.to_thread(_set_dpms_sync, True, mon)
                        self._dpms_asleep = False
                        self._schedule_wake_reassert()
                    else:
                        await self._wake_dpms(max(self._current_pct, 35.0))

                # Priority 1: Direct input (mouse/keyboard) or active voice -> instant full brightness.
                if not self._input_idle or voice_active:
                    self._owner_at_desk = True
                    self._last_chair_present_at = now
                    self._target_pct = 100.0
                    self._slew_rate = self.cfg.wake_slew_pct_per_s
                    self._last_proximity = 1.0
                    if self._dpms_asleep or self._non_oled_dpms_asleep:
                        await self._wake_dpms(max(self._current_pct, 35.0))
                    self._transition("active_input")

                # Priority 2: Owner verified face visible (Kinect Active IR+3D / Far RGB primary,
                # or OBSBOT fallback before Kinect enrollment) -> seated or smooth approach ramp.
                elif owner_verified and (kin_face_enrolled or self._smooth_face_h is not None):
                    if kinect_ok and kin_face_enrolled:
                        v_z = kin_face_z if kin_face_z is not None else (
                            corridor_z if corridor_z is not None else kinect_nearest_z
                        )
                        kin_box = kin_face.get("face_box") if kin_face_fresh else None
                        kin_face_h = (
                            float(kin_box[3])
                            if isinstance(kin_box, list) and len(kin_box) == 4 else 0.0
                        )
                        # Leaning closer than Kinect ToF min range (~0.50 m) yields v_z=None;
                        # a desk-close verified face height (RGB >= 85 px or IR >= 58 px) or
                        # seated chair state confirms close range rather than mid-room approach.
                        near_by_box = (
                            (face_source == "kinect_rgb" and kin_face_h >= 85.0)
                            or (face_source == "kinect_ir" and kin_face_h >= 58.0)
                        )
                        # Only use OBSBOT body_in_chair when Kinect ToF depth is unavailable/clipped;
                        # when Kinect measures v_z > 1.05 m (approaching across room), never let
                        # OBSBOT auto-zoom flicker between approaching and seated.
                        far_face = v_z is not None and v_z > 1.25
                        if (
                            self._media_playing
                            or (kinect_chair_occupied and not far_face)
                            or kin_face_in_chair
                            or (v_z is not None and v_z <= 1.05)
                            or (v_z is None and (near_by_box or body_in_chair or face_in_chair or self._owner_at_desk))
                        ):
                            self._owner_at_desk = True
                            self._last_chair_present_at = now
                            self._last_proximity = 1.0
                            self._target_pct = 100.0
                            self._slew_rate = self.cfg.approach_slew_pct_per_s
                            if self._dpms_asleep or self._non_oled_dpms_asleep:
                                await self._wake_dpms(self.cfg.wake_dpms_pct)
                            self._transition("seated", {
                                "source": face_source,
                                "score": owner_score,
                                "kinect_z": None if v_z is None else round(v_z, 2),
                                "media": self._media_playing,
                            })
                        else:
                            self._owner_at_desk = False
                            if v_z is not None:
                                prox, tgt = self._metric_proximity_target(v_z)
                            else:
                                prox, tgt = 0.35, 50.0
                            self._last_proximity = prox
                            self._target_pct = tgt
                            self._slew_rate = (
                                self.cfg.approach_slew_pct_per_s
                                if tgt >= self._current_pct else self.cfg.dim_slew_pct_per_s
                            )
                            if self._dpms_asleep or self._non_oled_dpms_asleep:
                                await self._wake_dpms(self.cfg.wake_dpms_pct)
                            self._transition("approaching", {
                                "source": face_source,
                                "score": owner_score,
                                "kinect_z": None if v_z is None else round(v_z, 2),
                                "target_pct": round(tgt, 1),
                            })
                    else:
                        assert self._smooth_face_h is not None
                        ratio = self._smooth_face_h / max(1.0, self._seated_face_h)
                        at_desk_angle = not (
                            isinstance(pose, dict) and pose.get("yaw") is not None
                            and abs(float(pose["yaw"])) > self.cfg.chair_max_abs_yaw_deg
                        )
                        kinect_far = kinect_ok and kinect_nearest_z is not None and kinect_nearest_z > 1.35 and not kinect_chair_occupied
                        if self._media_playing or kinect_chair_occupied:
                            self._owner_at_desk = True
                            self._last_chair_present_at = now
                            self._last_proximity = 1.0
                            self._target_pct = 100.0
                            self._slew_rate = self.cfg.approach_slew_pct_per_s
                            if self._dpms_asleep or self._non_oled_dpms_asleep:
                                await self._wake_dpms(self.cfg.wake_dpms_pct)
                            self._transition("seated", {
                                "ratio": round(ratio, 2),
                                "kinect_z": None if kinect_nearest_z is None else round(kinect_nearest_z, 2),
                                "media": self._media_playing,
                            })
                        elif not kinect_far and at_desk_angle and ratio >= (
                            self.cfg.seated_exit_ratio if self._owner_at_desk else self.cfg.seated_enter_ratio
                        ):
                            self._owner_at_desk = True
                            self._last_chair_present_at = now
                            self._last_proximity = 1.0
                            self._target_pct = 100.0
                            self._slew_rate = self.cfg.approach_slew_pct_per_s
                            if self._dpms_asleep or self._non_oled_dpms_asleep:
                                await self._wake_dpms(self.cfg.wake_dpms_pct)
                            self._transition("seated", {"ratio": round(ratio, 2), "face_h": round(self._smooth_face_h, 1)})
                        else:
                            self._owner_at_desk = False
                            if kinect_ok and kinect_nearest_z is not None:
                                prox, tgt = self._metric_proximity_target(kinect_nearest_z)
                            else:
                                prox, tgt = self._proximity_target(self._smooth_face_h)
                            self._last_proximity = prox
                            self._target_pct = tgt
                            self._slew_rate = (
                                self.cfg.approach_slew_pct_per_s
                                if tgt >= self._current_pct else self.cfg.dim_slew_pct_per_s
                            )
                            if self._dpms_asleep or self._non_oled_dpms_asleep:
                                await self._wake_dpms(self.cfg.wake_dpms_pct)
                            self._transition("approaching", {
                                "ratio": round(ratio, 2),
                                "kinect_z": None if kinect_nearest_z is None else round(kinect_nearest_z, 2),
                                "target_pct": round(tgt, 1),
                            })

                # Priority 3: Seated occupant holding or returning to chair (OBSBOT desk-close
                # face/torso OR Kinect v2 live close-range 3D occupancy, works in pitch darkness).
                elif (self._owner_at_desk and (body_in_chair or face_in_chair or kinect_chair_occupied)) or active_chair_return or (
                    not cam_ok and kinect_chair_occupied
                ):
                    self._owner_at_desk = True
                    self._last_chair_present_at = now
                    self._last_proximity = 1.0
                    self._target_pct = 100.0
                    self._slew_rate = self.cfg.approach_slew_pct_per_s
                    if self._dpms_asleep or self._non_oled_dpms_asleep:
                        await self._wake_dpms(self.cfg.wake_dpms_pct)
                    reason = (
                        "kinect_chair" if (kinect_chair_occupied or kinect_chair_active_now)
                        else ("face_in_chair" if face_in_chair else "body_in_chair")
                    )
                    self._transition("seated", {
                        "reason": reason,
                        "kinect_z": None if kinect_nearest_z is None else round(kinect_nearest_z, 2),
                    })

                # Priority 4: Owner approaching from afar (SFace/ArcFace match, or inward Kinect
                # desk-corridor motion while already awake in away_dim/waking/approaching).
                elif owner_matching or (
                    self._state in ("away_dim", "waking", "approaching")
                    and (kinect_approaching or (not kinect_ok and target_label == "owner_track_continuity"))
                ):
                    if self._dpms_asleep:
                        await self._wake_dpms(self.cfg.wake_dpms_pct)
                        self._target_pct = self.cfg.approach_min_pct
                        self._slew_rate = self.cfg.approach_slew_pct_per_s
                        self._transition("waking", {"score": owner_score})
                    elif self._state == "blackout":
                        if self._non_oled_dpms_asleep:
                            await self._wake_dpms(self.cfg.wake_dpms_pct)
                        self._target_pct = self.cfg.approach_min_pct
                        self._slew_rate = self.cfg.approach_slew_pct_per_s
                        self._transition("waking", {"score": owner_score})
                    else:
                        approach_z = corridor_z if corridor_z is not None else kinect_nearest_z
                        if kinect_ok and approach_z is not None:
                            prox, tgt = self._metric_proximity_target(approach_z)
                        elif self._smooth_face_h is not None:
                            prox, tgt = self._proximity_target(self._smooth_face_h)
                        else:
                            prox, tgt = 0.25, max(self.cfg.approach_min_pct, 40.0)
                        self._last_proximity = prox
                        self._target_pct = tgt
                        self._slew_rate = (
                            self.cfg.approach_slew_pct_per_s
                            if tgt >= self._current_pct else self.cfg.dim_slew_pct_per_s
                        )
                        self._transition("approaching", {
                            "reason": "owner_matching" if owner_matching else (
                                "track_continuity" if target_label == "owner_track_continuity" else "kinect_approach"
                            ),
                            "kinect_z": None if approach_z is None else round(approach_z, 2),
                            "target_pct": round(tgt, 1),
                        })

                # Priority 5: Out of chair / walked away / back turned / non-owner / empty room.
                else:
                    self._smooth_face_h = None
                    self._last_proximity = 0.0
                    out_of_chair_s = max(0.0, now - max(self._last_owner_face_at, self._last_chair_present_at))
                    # Empty room for >= 60 s -> fade smoothly to 0% pure black; sleep non-OLED
                    # LCDs immediately while keeping Samsung OLED HDMI-hot at 0% black so
                    # returning within 5 min fades smoothly back up with zero standby pop-in.
                    # After >= 5 min (oled_dpms_after_s), drop full DPMS off (unless game/media).
                    if absent_s >= self.cfg.sleep_after_s:
                        self._owner_at_desk = False
                        self._target_pct = 0.0
                        self._slew_rate = self.cfg.dim_slew_pct_per_s
                        if self._current_pct <= 0.5:
                            if self._game_or_fullscreen or self._media_playing or not self.cfg.dpms_sleep:
                                self._transition("blackout", {
                                    "absent_s": round(absent_s, 1),
                                    "game_or_fs": self._game_or_fullscreen,
                                    "media": self._media_playing,
                                    "remote_hold": self._remote_hold,
                                    "remote_session": self._remote_session_active,
                                })
                            elif keep_oled_hot:
                                # Remote work / active remote Sunshine stream: sleep non-OLED LCDs
                                # while keeping Samsung OLED HDMI-hot at 0-nit pure black CTM
                                # indefinitely (zwlr_screencopy captures 100% brightness pre-CTM).
                                await self._sleep_non_oled_dpms()
                                self._transition("blackout", {
                                    "absent_s": round(absent_s, 1),
                                    "oled_hot": True,
                                    "remote_hold": self._remote_hold,
                                    "remote_session": self._remote_session_active,
                                })
                            elif absent_s >= self.cfg.oled_dpms_after_s:
                                if not self._dpms_asleep:
                                    await self._sleep_dpms()
                                    self._transition("dpms_sleep", {"absent_s": round(absent_s, 1)})
                            else:
                                oled_kept_hot = await self._sleep_non_oled_dpms()
                                if oled_kept_hot:
                                    self._transition("blackout", {
                                        "absent_s": round(absent_s, 1),
                                        "oled_hot": True,
                                        "dpms_in_s": round(max(0.0, self.cfg.oled_dpms_after_s - absent_s), 1),
                                    })
                                elif not self._dpms_asleep:
                                    await self._sleep_dpms()
                                    self._transition("dpms_sleep", {"absent_s": round(absent_s, 1)})
                    # Already sleeping or pure black: non-owner passersby never wake OLEDs.
                    elif self._state in ("dpms_sleep", "blackout"):
                        self._owner_at_desk = False
                        self._target_pct = 0.0
                    # Brief continuity grace while owner turns head slightly pulling out chair during approach.
                    elif (self._state == "approaching"
                          and target_label == "owner_track_continuity"
                          and no_owner_face_s < self.cfg.approach_continuity_grace_s):
                        pass
                    # Immediate dim when body is walking away OR calibrated Kinect confirms an empty chair;
                    # slightly longer grace (3 s) on transient sensor drops while chair is still occupied.
                    elif out_of_chair_s >= (
                        self.cfg.walk_away_delay_s
                        if (
                            body_count >= 1
                            or non_chair is not None
                            or (kinect_ok and kinect_bg_cal and kinect_chair is None and not lean_in_hold)
                        )
                        else self.cfg.missing_drop_delay_s
                    ):
                        self._owner_at_desk = False
                        self._target_pct = self.cfg.away_dim_pct
                        self._slew_rate = self.cfg.dim_slew_pct_per_s
                        self._transition("away_dim", {
                            "target": target_label,
                            "body_count": body_count,
                            "face_count": face_count,
                            "owner_score": owner_score,
                            "kinect_chair": kinect_chair_occupied,
                            "kinect_z": None if kinect_nearest_z is None else round(kinect_nearest_z, 2),
                            "yaw": pose.get("yaw") if isinstance(pose, dict) else None,
                            "out_of_chair_s": round(out_of_chair_s, 1),
                        })

            # Advance smooth brightness ramp.
            if not self._dpms_asleep:
                diff = self._target_pct - self._current_pct
                if abs(diff) > 0.05:
                    step = self._slew_rate * dt
                    if abs(diff) <= step:
                        self._current_pct = self._target_pct
                    else:
                        self._current_pct += step if diff > 0 else -step
                    await self._apply_gamma(self._current_pct)
                elif abs(self._applied_pct - self._target_pct) >= 0.4:
                    await self._apply_gamma(self._target_pct)

            animating = not self._dpms_asleep and abs(self._target_pct - self._current_pct) > 0.1
            await asyncio.sleep(0.05 if animating else 0.2)


CONTROLLER = PresenceDisplayController()


async def open_lifecycle(realtime_runtime=None) -> None:
    await CONTROLLER.start(realtime_runtime)


async def close_lifecycle() -> None:
    await CONTROLLER.stop()


def snapshot() -> dict[str, Any]:
    return CONTROLLER.snapshot()
