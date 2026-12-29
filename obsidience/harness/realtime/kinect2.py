"""Single-owner Kinect v2 3D ToF depth/IR presence & hand-zone service.

Owns one bounded `kinect2-sensor` subprocess (`libfreenect2` depth+IR only, ~1.4 ms/frame
on CPU, works in complete darkness). Publishes compact 3D occupancy, head/body coordinates,
metric distance, and raised-hand air-zone telemetry for `presence_display` and Stage 2
3D Shell hand controls.

Fault-isolated: if the Kinect v2 is unplugged or busy, stays cleanly `disconnected` with
bounded reconnect attempts and never affects Harness or OBSBOT availability.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

from ..config import CONFIG
from ..execution import trace
from .kinect2_face import (
    DEFAULT_SHM_PATH,
    KinectFaceVerifier,
    ShmFrameReader,
    export_3d_head_metadata,
    make_bg_vision_preexec,
)

logger = logging.getLogger(__name__)

KINECT2_DIR = CONFIG.runtime_dir / "kinect2"
KINECT2_BIN = KINECT2_DIR / "kinect2-sensor"
KINECT2_BG_PATH = KINECT2_DIR / "room-bg.bin"
KINECT2_SHM_PATH = DEFAULT_KINECT2_SHM = DEFAULT_SHM_PATH
DEFAULT_KINECT2_VCAM = "/dev/video44"
VALID_VCAM_MODES = frozenset({"color", "depth", "ir", "pip"})


def _usable_loopback(path: str | None) -> str | None:
    if not path:
        return None
    p = Path(str(path))
    try:
        info = p.stat()
        if not stat.S_ISCHR(info.st_mode) or os.major(info.st_rdev) != 81:
            return None
        real = (Path("/sys/class/video4linux") / p.name).resolve(strict=True)
        if "/devices/virtual/video4linux" not in str(real):
            return None
        if not os.access(p, os.R_OK | os.W_OK):
            return None
        return str(p)
    except OSError:
        return None


class Kinect2Service:
    """Single lifecycle owner of the Kinect v2 3D ToF depth sensor helper."""

    def __init__(self) -> None:
        extras = CONFIG.extras
        self._enabled: bool = extras.get("kinect2_enabled", True) is not False
        self._hz: int = max(2, min(15, int(extras.get("kinect2_hz", 8))))
        vcam_cfg = extras.get("kinect2_virtual_camera", DEFAULT_KINECT2_VCAM)
        self._vcam_cfg: str | None = None if vcam_cfg is False else str(vcam_cfg)
        mode_cfg = str(extras.get("kinect2_vcam_mode", "color")).strip().lower()
        self._vcam_mode: str = mode_cfg if mode_cfg in VALID_VCAM_MODES else "color"
        self._virtual_camera: str | None = None
        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._proc: asyncio.subprocess.Process | None = None

        self._state = "disabled" if not self._enabled else "stopped"
        self._serial: str | None = None
        self._firmware: str | None = None
        self._intrinsics: dict[str, float] | None = None
        self._last_frame_mono: float | None = None
        self._frame_count: int = 0
        self._proc_ms: float | None = None
        self._bg_calibrated: bool = False
        self._human_present: bool = False
        self._chair_occupied: bool = False
        self._chair_cells: int = 0
        self._chair_motion_cells: int = 0
        self._motion_cells: int = 0
        self._nearest_z_m: float | None = None
        self._chair: dict[str, Any] | None = None
        self._hand: dict[str, Any] = {"active": False}
        self._people: list[dict[str, Any]] = []
        self._last_error: str | None = None
        self._face = KinectFaceVerifier(shm_path=KINECT2_SHM_PATH)

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        if not self._enabled:
            self._state = "disabled"
            return
        if not KINECT2_BIN.is_file():
            self._state = "unavailable"
            self._last_error = "kinect2_helper_missing"
            return
        self._state = "starting"
        self._face.start(kinect_hint_cb=lambda: (self._human_present, self._nearest_z_m))
        self._task = asyncio.create_task(self._supervise(), name="kinect2-sensor-loop")

    async def stop(self) -> None:
        self._running = False
        self._face.stop()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self._stop_proc(self._proc)
        self._proc = None
        self._clear_live_data()
        self._state = "stopped" if self._enabled else "disabled"

    async def set_enabled(self, enabled: bool) -> dict[str, Any]:
        enabled = bool(enabled)
        if enabled == self._enabled:
            return self.snapshot()
        self._enabled = enabled
        if not enabled:
            self._face.stop()
            if self._task is not None:
                self._task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._task
                self._task = None
            await self._stop_proc(self._proc)
            self._proc = None
            self._clear_live_data()
            self._state = "disabled"
            trace.emit("status", "Kinect v2 3D depth sensor disabled")
        else:
            self._last_error = None
            if self._running and (self._task is None or self._task.done()):
                if KINECT2_BIN.is_file():
                    self._state = "starting"
                    self._face.start(kinect_hint_cb=lambda: (self._human_present, self._nearest_z_m))
                    self._task = asyncio.create_task(self._supervise(), name="kinect2-sensor-loop")
                else:
                    self._state = "unavailable"
                    self._last_error = "kinect2_helper_missing"
            trace.emit("status", "Kinect v2 3D depth sensor enabled")
        return self.snapshot()

    async def set_vcam_mode(self, mode: str) -> dict[str, Any]:
        mode = str(mode).strip().lower()
        if mode not in VALID_VCAM_MODES:
            raise ValueError(f"vcam_mode must be one of {sorted(VALID_VCAM_MODES)}")
        self._vcam_mode = mode
        proc = self._proc
        if proc is not None and proc.returncode is None and proc.stdin is not None:
            try:
                proc.stdin.write(f"vcam_mode {mode}\n".encode("ascii"))
                await proc.stdin.drain()
            except OSError:
                pass
        trace.emit("status", f"Kinect v2 virtual camera mode -> {mode}")
        return self.snapshot()

    async def reset_bg(self) -> dict[str, Any]:
        proc = self._proc
        if proc is not None and proc.returncode is None and proc.stdin is not None:
            try:
                proc.stdin.write(b"reset_bg\n")
                await proc.stdin.drain()
            except OSError:
                pass
        else:
            with contextlib.suppress(OSError):
                KINECT2_BG_PATH.unlink(missing_ok=True)
        self._bg_calibrated = False
        trace.emit("status", "Kinect v2 background depth envelope reset")
        return self.snapshot()

    async def absorb_bg(self) -> bool:
        """Absorb current static furniture (e.g. moved empty rolling chair) into Kinect BG."""
        proc = self._proc
        if proc is None or proc.returncode is not None or proc.stdin is None:
            return False
        try:
            proc.stdin.write(b"absorb_bg\n")
            await proc.stdin.drain()
            return True
        except OSError:
            return False

    def enroll_face(self, duration_s: float = 22.0) -> dict[str, Any]:
        """Start guided multi-angle Active IR + RGB + 3D relief owner enrollment."""
        self._face.begin_enrollment(duration_s=duration_s)
        return self.snapshot()

    def cancel_enroll(self) -> dict[str, Any]:
        self._face.cancel_enrollment()
        return self.snapshot()

    async def capture_3d_head(self, label: str = "") -> dict[str, Any]:
        """Capture an opt-in factory-calibrated colored 3D head PLY + RGBD/IR bundle."""
        proc = self._proc
        if proc is None or proc.returncode is not None or proc.stdin is None:
            raise RuntimeError("kinect2_sensor_not_running")
        stamp = time.strftime("%Y%m%d-%H%M%S")
        safe = "".join(c for c in str(label or "") if c.isalnum() or c in ("-", "_"))[:24]
        dirname = f"head-{stamp}" + (f"-{safe}" if safe else "")
        out_dir = Path.home() / "3d-scans" / dirname
        out_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(out_dir, 0o700)
        ply_path = out_dir / "head_cloud.ply"
        proc.stdin.write(f"capture_3d {ply_path}\n".encode("utf-8"))
        await proc.stdin.drain()

        # Wait up to 2.5s for registered PLY to finish atomic rename.
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline and not ply_path.is_file():
            await asyncio.sleep(0.08)

        reader = ShmFrameReader(KINECT2_SHM_PATH)
        try:
            frame = await asyncio.to_thread(reader.read_latest, 0)
        finally:
            reader.close()

        meta: dict[str, Any] = {}
        if frame is not None:
            meta = await asyncio.to_thread(export_3d_head_metadata, frame, out_dir, self._face._engine)
        return {
            "ok": ply_path.is_file(),
            "output_dir": str(out_dir),
            "ply_path": str(ply_path) if ply_path.is_file() else None,
            "ply_bytes": ply_path.stat().st_size if ply_path.is_file() else 0,
            "metadata": meta,
        }

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        age_s = None if self._last_frame_mono is None else round(max(0.0, now - self._last_frame_mono), 3)
        fresh = self._state == "running" and age_s is not None and age_s <= 2.0
        return {
            "enabled": self._enabled,
            "state": self._state,
            "fresh": fresh,
            "frame_age_s": age_s,
            "frames": self._frame_count,
            "proc_ms": self._proc_ms,
            "serial": self._serial,
            "firmware": self._firmware,
            "virtual_camera": self._virtual_camera if self._state == "running" else None,
            "vcam_mode": self._vcam_mode,
            "intrinsics": self._intrinsics,
            "bg_calibrated": self._bg_calibrated,
            "human_present": self._human_present if fresh else False,
            "chair_occupied": self._chair_occupied if fresh else False,
            "chair_cells": self._chair_cells if fresh else 0,
            "chair_motion_cells": self._chair_motion_cells if fresh else 0,
            "motion_cells": self._motion_cells if fresh else 0,
            "nearest_z_m": self._nearest_z_m if fresh else None,
            "chair": self._chair if fresh else None,
            "hand": self._hand if fresh else {"active": False},
            "people": list(self._people) if fresh else [],
            "face": self._face.snapshot(),
            "error": self._last_error,
        }

    def _clear_live_data(self) -> None:
        self._last_frame_mono = None
        self._human_present = False
        self._chair_occupied = False
        self._chair_cells = 0
        self._chair_motion_cells = 0
        self._motion_cells = 0
        self._nearest_z_m = None
        self._chair = None
        self._hand = {"active": False}
        self._people = []

    async def _stop_proc(self, proc: asyncio.subprocess.Process | None) -> None:
        if proc is None or proc.returncode is not None:
            return
        if proc.stdin is not None:
            with contextlib.suppress(OSError):
                proc.stdin.write(b"quit\n")
                await proc.stdin.drain()
                proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
            return
        except asyncio.TimeoutError:
            pass
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=1.0)

    async def _supervise(self) -> None:
        backoff_s = 2.0
        while self._running and self._enabled:
            KINECT2_DIR.mkdir(parents=True, exist_ok=True)
            proc: asyncio.subprocess.Process | None = None
            got_frame = False
            try:
                args = [
                    str(KINECT2_BIN),
                    "--hz", str(self._hz),
                    "--bg-path", str(KINECT2_BG_PATH),
                    "--frame-shm", str(KINECT2_SHM_PATH),
                ]
                vcam_dev = _usable_loopback(self._vcam_cfg)
                if vcam_dev is not None:
                    args.extend(["--vcam", vcam_dev, "--vcam-mode", self._vcam_mode])
                proc = await asyncio.create_subprocess_exec(
                    *args,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    preexec_fn=make_bg_vision_preexec(nice_target=5),
                )
                self._proc = proc
                assert proc.stdout is not None
                while self._running and self._enabled:
                    try:
                        raw = await asyncio.wait_for(proc.stdout.readline(), timeout=5.0)
                    except asyncio.TimeoutError:
                        if proc.returncode is not None:
                            break
                        if self._last_frame_mono is not None and (time.monotonic() - self._last_frame_mono) > 8.0:
                            self._last_error = "kinect2_frame_stalled"
                            break
                        continue
                    if not raw:
                        break
                    try:
                        msg = json.loads(raw.decode("utf-8", "replace"))
                    except ValueError:
                        continue
                    if msg.get("ok") is not True:
                        self._last_error = str(msg.get("error") or "kinect2_error")
                        self._state = "disconnected" if self._last_error == "no_kinect2_detected" else "error"
                        break
                    if msg.get("ready") is True:
                        self._serial = str(msg.get("serial") or "") or None
                        self._firmware = str(msg.get("firmware") or "") or None
                        self._virtual_camera = str(msg.get("virtual_camera") or "") or None
                        self._intrinsics = msg.get("intrinsics") if isinstance(msg.get("intrinsics"), dict) else None
                        self._last_error = None
                        self._state = "running"
                        trace.emit("status", f"Kinect v2 3D ToF sensor ready (serial {self._serial})")
                        continue
                    if "frame" in msg:
                        got_frame = True
                        backoff_s = 2.0
                        self._last_frame_mono = time.monotonic()
                        self._state = "running"
                        self._last_error = None
                        self._frame_count = int(msg.get("frame") or 0)
                        self._proc_ms = msg.get("proc_ms")
                        self._bg_calibrated = bool(msg.get("bg_calibrated"))
                        self._human_present = bool(msg.get("human_present"))
                        self._chair_occupied = bool(msg.get("chair_occupied"))
                        self._chair_cells = int(msg.get("chair_cells") or 0)
                        self._chair_motion_cells = int(msg.get("chair_motion_cells") or 0)
                        self._motion_cells = int(msg.get("motion_cells") or 0)
                        self._nearest_z_m = msg.get("nearest_z_m")
                        self._chair = msg.get("chair") if isinstance(msg.get("chair"), dict) else None
                        self._hand = msg.get("hand") if isinstance(msg.get("hand"), dict) else {"active": False}
                        self._people = msg.get("people") if isinstance(msg.get("people"), list) else []
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = f"kinect2_supervisor_error: {exc}"
                self._state = "error"
                logger.warning("Kinect v2 supervisor error: %s", exc)
            finally:
                await self._stop_proc(proc)
                if self._proc is proc:
                    self._proc = None
                self._clear_live_data()
                if self._running and self._enabled and self._state == "running":
                    self._state = "disconnected"
            if self._running and self._enabled:
                await asyncio.sleep(backoff_s)
                backoff_s = min(10.0, backoff_s * 1.5 if not got_frame else 3.0)


SERVICE = Kinect2Service()


async def open_lifecycle() -> None:
    await SERVICE.start()


async def close_lifecycle() -> None:
    await SERVICE.stop()


def snapshot() -> dict[str, Any]:
    return SERVICE.snapshot()
