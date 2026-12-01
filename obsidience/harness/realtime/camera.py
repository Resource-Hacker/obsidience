"""On-demand, in-memory capture of the owner's selected physical camera.

Requires the saved media selection, Linux V4L2/sysfs and installed ffmpeg.
This owner acquires only video and drains its one child before releasing capture.
"""

from __future__ import annotations

import asyncio
import re
import stat
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from obsidience.harness.realtime import devices

MAX_CAPTURE_BYTES = 8 * 1024 * 1024
CAPTURE_TIMEOUT_SECONDS = 8
LOOK_TIMEOUT_SECONDS = 6  # Added for a look: the turn itself is bounded at eight.
AWAKE_REUSE_SECONDS = 20
JPEG_QUALITY = 92
_JPEG_SOF_MARKERS = frozenset({
    0xC0, 0xC1, 0xC2, 0xC3,
    0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB,
    0xCD, 0xCE, 0xCF,
})
_CAPTURE_LOCK = asyncio.Lock()
_awake_verified: tuple[float, tuple[object, ...]] | None = None


class CameraCaptureError(ValueError):
    def __init__(self, message: str, *, code: str = "camera_unavailable") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class CameraCapture:
    image_png: bytes
    name: str
    width: int
    height: int
    captured_at_unix_ns: int
    recognition: dict | None = None
    hardware: dict | None = None
    view: dict | None = None
    media_type: str = "image/jpeg"


def _jpeg_size(image: bytes) -> tuple[int, int]:
    if len(image) < 4 or not image.startswith(b"\xff\xd8") or not image.endswith(b"\xff\xd9"):
        raise CameraCaptureError("Camera capture did not return a complete JPEG.")
    index, end = 2, len(image)
    while index < end:
        if image[index] != 0xFF:
            raise CameraCaptureError("Camera capture returned a malformed JPEG.")
        while index < end and image[index] == 0xFF:
            index += 1
        if index >= end:
            break
        marker = image[index]
        index += 1
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            continue
        if marker == 0xDA:
            break
        if index + 2 > end:
            break
        segment_length = int.from_bytes(image[index : index + 2], "big")
        if segment_length < 2 or index + segment_length > end:
            raise CameraCaptureError("Camera capture returned a malformed JPEG.")
        if marker in _JPEG_SOF_MARKERS:
            if segment_length < 7:
                raise CameraCaptureError("Camera capture returned a malformed JPEG.")
            height = int.from_bytes(image[index + 3 : index + 5], "big")
            width = int.from_bytes(image[index + 5 : index + 7], "big")
            return width, height
        index += segment_length
    raise CameraCaptureError("Camera capture did not return a complete JPEG.")


def _selected() -> tuple[str, str, tuple[object, ...]]:
    selection = devices.settings()["camera"]
    if not isinstance(selection, str) or re.fullmatch(r"v4l2:/dev/video\d+", selection) is None:
        raise CameraCaptureError("Select an available physical camera in AI & Voice settings.")
    device = Path(selection.removeprefix("v4l2:"))
    entry = Path("/sys/class/video4linux") / device.name
    try:
        node = device.stat()
        physical = entry.resolve(strict=True)
        identity = physical.stat()
        name = (entry / "name").read_text(encoding="utf-8").strip()
        if (device.resolve(strict=True) != device or not stat.S_ISCHR(node.st_mode)
                or "/devices/virtual/" in str(physical)):
            raise CameraCaptureError("The selected device is not a physical camera.")
    except (OSError, UnicodeDecodeError) as exc:
        raise CameraCaptureError("The selected physical camera is unavailable.") from exc
    return str(device), name[:200] or device.name, (
        selection, node.st_dev, node.st_ino, node.st_rdev,
        str(physical), identity.st_dev, identity.st_ino, name,
    )


def _check_cancel(cancel_event: Any) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise asyncio.CancelledError


def _is_obsbot(device: str) -> bool:
    usb = (Path("/sys/class/video4linux") / Path(device).name / "device").resolve().parent
    try:
        return ((usb / "idVendor").read_text().strip() == "3564"
                and (usb / "idProduct").read_text().strip() == "fef9")
    except OSError:
        return False


async def _read_bounded(stream: asyncio.StreamReader, maximum: int) -> bytes:
    result = bytearray()
    while chunk := await stream.read(min(65536, maximum + 1 - len(result))):
        result.extend(chunk)
        if len(result) > maximum:
            raise CameraCaptureError("Camera capture exceeded its output bound.")
    return bytes(result)


async def _join(task: asyncio.Task) -> None:
    """Drain owned cleanup even if another STOP arrives while it is running."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    task.result()
    if cancelled:
        raise asyncio.CancelledError


async def wake_selected_camera(*, cancel_event: Any = None) -> None:
    """Explicit wake through the existing owner; ordinary capture stays read-only.

    SDK/motor preparation has its own bounded native waits. Drain it even on
    cancellation before releasing the selected-device operation; image capture
    then has its separate eight-second freshness budget.
    """
    async with _CAPTURE_LOCK:
        _check_cancel(cancel_event)
        device, _name, identity = _selected()
        if not _is_obsbot(device):
            raise CameraCaptureError("Wake is supported only for the selected OBSBOT Tiny 2 Lite.")
        from . import tracking
        state = await asyncio.to_thread(tracking.snapshot)
        if (state.get("state") == "running" and state.get("fresh") and state.get("awake") is True
                and state.get("recovery", {}).get("state") == "idle"):
            # The owner already attests what a wake establishes: a running
            # tracker with fresh frames whose motor helper reads the camera
            # awake. No power command and no tracker restart. After an
            # automatic recovery the full wake runs: it restarts the tracker
            # and re-arms the single recovery allowance.
            return
        # Otherwise the wake must reach the hardware owner: fresh frames alone
        # do not attest an awake camera.
        _check_cancel(cancel_event)
        preparation = asyncio.create_task(asyncio.to_thread(devices.set_obsbot_camera_active, True))
        try:
            await _join(preparation)
        except RuntimeError as exc:
            raise CameraCaptureError(f"Camera wake could not be verified: {exc}") from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CameraCaptureError("The native camera wake failed or timed out; delivery is unverified.") from exc
        _check_cancel(cancel_event)
        if _selected()[2] != identity:
            raise CameraCaptureError("The selected camera changed during wake.", code="camera_changed")


class _Look:
    """One capture's turn of the tracked camera, entered under the capture lock.

    After a success the tracker's own hold-then-return deadline brings the
    camera back. A failure or cancellation sends it back at once.
    """

    def __init__(self, direction: str | None, cancel_event: Any) -> None:
        self.direction, self.cancel_event, self.id = direction, cancel_event, None

    async def __aenter__(self) -> int | None:
        if self.direction is None:
            return None
        from . import tracking
        # A wake has just restarted the tracker: let it reach running first.
        while (await asyncio.to_thread(tracking.snapshot)).get("state") == "starting":
            _check_cancel(self.cancel_event)
            await asyncio.sleep(.05)
        begin = asyncio.create_task(asyncio.to_thread(tracking.begin_look, self.direction))
        try:
            await _join(begin)
        except ValueError as exc:
            # The power readback comes after the begin, so name the recovery here.
            hint = (" Use wake:true with look if the camera is asleep or tracking has stopped."
                    if str(exc) == "camera_tracker_not_running" else "")
            raise CameraCaptureError(f"The camera cannot turn {self.direction} now ({exc}). "
                                     "A look needs the running owner tracker." + hint) from exc
        except asyncio.CancelledError:
            # The join drained the begin first, so the look exists.
            self.id = begin.result()
            await self.end()
            raise
        self.id = begin.result()
        return self.id

    async def __aexit__(self, kind, error, trace) -> None:
        if kind is not None:
            await self.end()

    async def end(self) -> None:
        """Start the return now; nothing to do before a begin or once it returns."""
        if self.id is not None:
            from . import tracking
            await _join(asyncio.create_task(asyncio.to_thread(tracking.end_look, self.id)))


async def _look_settled(look_id: int, cancel_event: Any) -> float:
    """Wait until this look rests on its goal; return that monotonic time."""
    from . import tracking
    while True:
        _check_cancel(cancel_event)
        state = await asyncio.to_thread(tracking.snapshot)
        if state.get("state") != "running":
            reason = state.get("error") or state.get("state", "unavailable")
            raise CameraCaptureError(f"The camera could not finish turning: owner tracking is {reason}.")
        current = state.get("look")
        if not isinstance(current, dict) or current.get("id") != look_id:
            raise CameraCaptureError("The camera could not finish turning: the look was cancelled.")
        if current.get("settled_mono") is not None:
            return current["settled_mono"]
        if current.get("phase") == "returning":
            raise CameraCaptureError("The camera did not reach the requested direction in time and is turning back.")
        await asyncio.sleep(.05)


async def _awake_recently(identity: tuple[object, ...]) -> bool:
    """Whether the last power readback still stands for this picture.

    A readback opens a second SDK connection beside the tracker's motor helper.
    Seven in a row stalled both: the last readback failed and the tracker lost
    its pose. One request's pictures share a readback while the tracker runs.
    """
    verified = _awake_verified
    if (verified is None or verified[1] != identity
            or time.monotonic()-verified[0] > AWAKE_REUSE_SECONDS):
        return False
    from . import tracking
    return (await asyncio.to_thread(tracking.snapshot)).get("state") == "running"


async def _capture(cancel_event: Any, turn: _Look) -> CameraCapture:
    global _awake_verified
    async with _CAPTURE_LOCK, turn as look_id:
        _check_cancel(cancel_event)
        device, name, identity = _selected()
        from . import tracking
        tracking_state = await asyncio.to_thread(tracking.snapshot)
        # The tracker's motor helper reports the power state its own SDK
        # connection keeps reading. Only without that report is it read here.
        awake = (tracking_state.get("awake")
                 if tracking_state.get("state") in {"starting", "running"} else None)
        if _is_obsbot(device) and awake is False:
            _awake_verified = None
            raise CameraCaptureError("The selected camera is asleep. Use wake:true for a requested camera wake.")
        if _is_obsbot(device) and awake is None and not await _awake_recently(identity):
            # Sleeping hardware can still clock blank V4L2 frames. Fresh pixels
            # and a cached power flag do not attest an awake physical camera.
            readback = asyncio.create_task(asyncio.to_thread(devices.obsbot_camera_state, refresh=True))
            try:
                await _join(readback)
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                raise CameraCaptureError("The physical camera power state could not be verified.") from exc
            _check_cancel(cancel_event)
            if not readback.result()["active"]:
                raise CameraCaptureError("The selected camera is asleep. Use wake:true for a requested camera wake.")
            if _selected()[2] != identity:
                raise CameraCaptureError("The selected camera changed.", code="camera_changed")
            _awake_verified = (time.monotonic(), identity)
        tracking_state = await asyncio.to_thread(tracking.snapshot)
        if tracking_state.get("enabled"):
            # The existing media lease owns one persistent video stream while
            # owner tracking is enabled. Never compete with it for V4L2.
            # A look's picture is taken once the camera has rested on its goal.
            not_before = 0. if look_id is None else await _look_settled(look_id, cancel_event) + .3
            frame = await asyncio.to_thread(tracking.frame)
            while frame is None or frame[2] < not_before:
                _check_cancel(cancel_event)
                tracking_state = await asyncio.to_thread(tracking.snapshot)
                if tracking_state.get("state") not in {"starting", "running"}:
                    reason = tracking_state.get("error") or tracking_state.get("state", "unavailable")
                    raise CameraCaptureError(
                        f"Owner camera tracking is {reason}. Use wake:true for a requested camera wake or recovery.")
                # Wait for actual fresh pixels, not a fixed startup delay.
                # The surrounding capture deadline and STOP remain authoritative.
                await asyncio.sleep(.05)
                frame = await asyncio.to_thread(tracking.frame)
            pixels, captured_at, captured_mono, frame_identity, recognition = frame
            if frame_identity != identity:
                raise CameraCaptureError("The selected camera changed.", code="camera_changed")
            if look_id is not None:
                tracking_state = await asyncio.to_thread(tracking.snapshot)
                current = tracking_state.get("look") or {}
                if current.get("id") != look_id or current.get("phase") != "holding":
                    raise CameraCaptureError("The camera turned back before its picture was taken.")
            room = tracking_state.get("look_room")
            def encode() -> bytes:
                import cv2
                ok, encoded = cv2.imencode(".jpg", pixels, [int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY])
                if not ok:
                    raise CameraCaptureError("The camera frame could not be encoded.")
                return encoded.tobytes()
            image = await asyncio.to_thread(encode)
            _check_cancel(cancel_event)
            if _selected()[2] != identity or time.monotonic() - captured_mono > .75:
                raise CameraCaptureError("The camera frame changed or expired during capture.")
            if len(image) > MAX_CAPTURE_BYTES:
                raise CameraCaptureError("Camera capture exceeded its output bound.")
            return CameraCapture(image, name, pixels.shape[1], pixels.shape[0], captured_at,
                                 {**recognition, "authentication": False},
                                 {"tracking_state": tracking_state.get("state"),
                                  "motor_state": tracking_state.get("motor_state"),
                                  "recovery": tracking_state.get("recovery"),
                                  "indicator_verified": False},
                                 None if room is None else {"looked": turn.direction, "room": room})
        if look_id is not None:
            raise CameraCaptureError("The camera turned, but owner tracking is no longer enabled.")
        spawn = asyncio.create_task(asyncio.create_subprocess_exec(
            "/usr/bin/ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            # Stream startup can deliver a partial MJPEG packet. Reject it
            # instead of letting the decoder conceal missing rows as green.
            "-fflags", "+discardcorrupt", "-err_detect", "explode",
            "-f", "video4linux2", "-input_format", "mjpeg", "-video_size", "1280x720",
            "-framerate", "30", "-i", device, "-frames:v", "1", "-an",
            "-threads", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "2", "pipe:1",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        ))
        readers: list[asyncio.Task] = []

        async def cleanup() -> None:
            # Shielded creation lets cleanup recover the exact child if STOP
            # interrupts process creation before its handle reaches this scope.
            try:
                child = await spawn
            except OSError:
                return
            if child.returncode is None:
                try:
                    child.kill()
                except ProcessLookupError:
                    pass
            for reader in readers:
                reader.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
            # Drain the killed child's pipe tail too: Process.wait alone can
            # wait on an unread full pipe even after the native process exited.
            await child.communicate()

        try:
            child = await asyncio.shield(spawn)
            _check_cancel(cancel_event)
            assert child.stdout is not None and child.stderr is not None
            readers = [
                asyncio.create_task(_read_bounded(child.stdout, MAX_CAPTURE_BYTES)),
                asyncio.create_task(_read_bounded(child.stderr, 16384)),
            ]
            image, errors = await asyncio.gather(*readers)
            captured_at = time.time_ns()
            await child.wait()
            _check_cancel(cancel_event)
            if child.returncode:
                busy = b"busy" in errors.lower()
                raise CameraCaptureError(
                    "The selected camera is busy." if busy else "The selected camera could not supply a frame.",
                    code="camera_busy" if busy else "camera_unavailable",
                )
            if _selected()[2] != identity:
                raise CameraCaptureError("The selected camera changed during capture.", code="camera_changed")
            width, height = _jpeg_size(image)
            if not (0 < width <= 1280 and 0 < height <= 720):
                raise CameraCaptureError("Camera image dimensions exceeded their bound.")
            return CameraCapture(image, name, width, height, captured_at)
        except OSError as exc:
            raise CameraCaptureError("The native camera capture dependency is unavailable.") from exc
        finally:
            await _join(asyncio.create_task(cleanup()))


async def capture_selected_camera(*, cancel_event: Any = None, look: str | None = None) -> CameraCapture:
    """Capture once, without waking hardware, choosing alternatives or saving video.

    look (left, right, up or down, as seen in the picture) first turns the
    tracked camera one step that way; it needs the running owner tracker.
    """
    _check_cancel(cancel_event)
    turn = _Look(look, cancel_event)
    task = asyncio.create_task(_capture(cancel_event, turn))
    try:
        async with asyncio.timeout(CAPTURE_TIMEOUT_SECONDS + (LOOK_TIMEOUT_SECONDS if look else 0)):
            while not task.done():
                _check_cancel(cancel_event)
                await asyncio.wait({task}, timeout=0.05)
            _check_cancel(cancel_event)
            return task.result()
    except TimeoutError as exc:
        raise CameraCaptureError("The selected camera capture timed out.", code="camera_timeout") from exc
    finally:
        if not task.done():
            task.cancel()
        # _capture owns native cleanup; never leave its child holding V4L2.
        async def drain() -> None:
            if not task.done():
                # An interrupted look turns back now, not after that cleanup.
                await turn.end()
            await asyncio.gather(task, return_exceptions=True)
        await _join(asyncio.create_task(drain()))
