"""One-shot, in-memory Wayland screen capture."""

from __future__ import annotations

import io
import math
import os
import re
import struct
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path


WAYSHOT_BINARY = Path("/var/lib/ai/opt/obsidience-wayshot/current/wayshot")
MAX_CAPTURE_BYTES = 64 * 1024 * 1024
MAX_CAPTURE_PIXELS = 16_000_000
# Gemma 4 vision uses 16px patches with 3x3 pooling (48x48 px/token).
# Keep VLM transport area up to --image-max-tokens 1120 so visual detail is never lowered.
VLM_MAX_TOKENS = 1120
VLM_PATCH_PIXELS = 48
VLM_MAX_PIXELS = VLM_MAX_TOKENS * VLM_PATCH_PIXELS * VLM_PATCH_PIXELS
VLM_JPEG_QUALITY = 92
_CAPTURE_TIMEOUT_SECONDS = 10
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_IEND = b"\x00\x00\x00\x00IEND\xaeB`\x82"
_JPEG_SOF_MARKERS = frozenset({
    0xC0, 0xC1, 0xC2, 0xC3,
    0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB,
    0xCD, 0xCE, 0xCF,
})
_STABLE_ID = re.compile(r"[0-9a-fA-F]{1,32}\Z")


class ScreenCaptureError(ValueError):
    """A one-shot screen capture failed its bounded contract."""

    def __init__(self, message: str, *, code: str = "capture_unavailable") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class ScreenCapture:
    """One PNG held only in memory, with its exact capture target."""

    image_png: bytes
    target_kind: str
    target: str
    width: int
    height: int
    captured_at_unix_ns: int

    def metadata(self) -> dict[str, str | int]:
        return {
            "mime_type": "image/png",
            "target_kind": self.target_kind,
            "target": self.target,
            "width": self.width,
            "height": self.height,
            "size_bytes": len(self.image_png),
            "captured_at_unix_ns": self.captured_at_unix_ns,
        }

    def vlm_image(
        self,
        *,
        max_pixels: int = VLM_MAX_PIXELS,
        quality: int = VLM_JPEG_QUALITY,
    ) -> tuple[bytes, str, int, int]:
        """Encode a VLM transport JPEG preserving up to 1120 vision tokens without altering native PNG."""
        return encode_vlm_image(self.image_png, max_pixels=max_pixels, quality=quality)


def _output_name(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 128:
        raise ScreenCaptureError("output_name must contain 1-128 characters")
    if value != value.strip() or any(ord(character) < 32 for character in value):
        raise ScreenCaptureError("output_name contains invalid characters")
    return value


def _hyprland_stable_id(value: object) -> str:
    if not isinstance(value, str) or _STABLE_ID.fullmatch(value) is None:
        raise ScreenCaptureError("stable_id must be a 1-32 character hexadecimal value")
    return value.lower()


def _png_size(image: bytes) -> tuple[int, int]:
    if len(image) > MAX_CAPTURE_BYTES:
        raise ScreenCaptureError("captured image exceeded 64 MiB")
    if (
        len(image) < 45
        or not image.startswith(_PNG_SIGNATURE)
        or image[8:16] != b"\x00\x00\x00\rIHDR"
        or not image.endswith(_PNG_IEND)
    ):
        raise ScreenCaptureError("capture did not return a complete PNG")
    width, height = struct.unpack(">II", image[16:24])
    if not width or not height or width * height > MAX_CAPTURE_PIXELS:
        raise ScreenCaptureError("captured image dimensions exceeded the pixel bound")
    return width, height


def _jpeg_size(image: bytes) -> tuple[int, int]:
    if len(image) < 4 or not image.startswith(b"\xff\xd8") or not image.endswith(b"\xff\xd9"):
        raise ValueError("incomplete JPEG")
    index, end = 2, len(image)
    while index < end:
        if image[index] != 0xFF:
            raise ValueError("malformed JPEG marker")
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
            raise ValueError("malformed JPEG segment")
        if marker in _JPEG_SOF_MARKERS:
            if segment_length < 7:
                raise ValueError("malformed JPEG SOF segment")
            height = int.from_bytes(image[index + 3 : index + 5], "big")
            width = int.from_bytes(image[index + 5 : index + 7], "big")
            if not width or not height:
                raise ValueError("invalid JPEG dimensions")
            return width, height
        index += segment_length
    raise ValueError("JPEG missing SOF header")


def image_media_and_size(image: bytes) -> tuple[str, int, int]:
    """Return (mime_type, width, height) for PNG, JPEG, or Pillow-readable image bytes."""
    if len(image) >= 24 and image.startswith(_PNG_SIGNATURE) and image[8:16] == b"\x00\x00\x00\rIHDR":
        width, height = struct.unpack(">II", image[16:24])
        if width and height:
            return "image/png", width, height
    if image.startswith(b"\xff\xd8"):
        try:
            width, height = _jpeg_size(image)
            return "image/jpeg", width, height
        except ValueError:
            pass
    from PIL import Image

    with Image.open(io.BytesIO(image)) as decoded:
        fmt = (decoded.format or "PNG").lower()
        mime = "image/jpeg" if fmt in {"jpg", "jpeg"} else f"image/{fmt}"
        return mime, decoded.width, decoded.height


def encode_vlm_image(
    image: bytes,
    *,
    max_pixels: int = VLM_MAX_PIXELS,
    quality: int = VLM_JPEG_QUALITY,
) -> tuple[bytes, str, int, int]:
    """Prepare a VLM transport JPEG preserving full 1120-token area without upscaling.

    Native lossless PNGs stay untouched in callers (for PP-OCRv6 and regional crops).
    Already-JPEG frames within ``max_pixels`` pass through unchanged without re-encoding.
    """
    if image.startswith(b"\xff\xd8"):
        try:
            width, height = _jpeg_size(image)
            if width * height <= max_pixels:
                return image, "image/jpeg", width, height
        except ValueError:
            pass
    from PIL import Image

    with Image.open(io.BytesIO(image)) as decoded:
        width, height = decoded.size
        if width * height > max_pixels:
            scale = math.sqrt(max_pixels / (width * height))
            target_width = max(1, int(width * scale))
            target_height = max(1, int(height * scale))
            work = decoded.resize((target_width, target_height), Image.Resampling.LANCZOS)
        else:
            work = decoded
        if work.mode != "RGB":
            work = work.convert("RGB")
        output = io.BytesIO()
        # 4:4:4 chroma (subsampling=0) keeps small UI text crisp and encodes faster than 4:2:0.
        work.save(output, "JPEG", quality=quality, subsampling=0)
        return output.getvalue(), "image/jpeg", work.width, work.height


def capture_screen(
    *,
    output_name: str | None = None,
    stable_id: str | None = None,
) -> ScreenCapture:
    """Capture exactly one output or Hyprland stable toplevel identifier."""
    if (output_name is None) == (stable_id is None):
        raise ScreenCaptureError("provide exactly one of output_name or stable_id")

    if output_name is not None:
        target_kind = "output"
        target = _output_name(output_name)
        selector = "--output"
    else:
        target_kind = "toplevel"
        target = _hyprland_stable_id(stable_id)
        selector = "--toplevel"

    if not os.environ.get("WAYLAND_DISPLAY", "").strip():
        # Never guess wayland-0 or probe other sessions when the Harness was
        # started outside its graphical session. UWSM owns this environment.
        raise ScreenCaptureError(
            "The Harness has no Wayland display; restart it after graphical-session readiness.",
            code="capture_session_unavailable",
        )

    command = [
        str(WAYSHOT_BINARY),
        "--config",
        "/dev/null",
        "--encoding",
        "png",
        selector,
        target,
        "-",
    ]
    try:
        completed = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=_CAPTURE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise ScreenCaptureError("screen capture timed out") from exc
    except OSError as exc:
        raise ScreenCaptureError(f"screen capture could not start: {exc}") from exc

    if completed.returncode:
        detail = completed.stderr[:512].decode("utf-8", errors="replace").strip()
        suffix = f": {detail}" if detail else ""
        raise ScreenCaptureError(f"screen capture failed{suffix}")

    image = bytes(completed.stdout)
    width, height = _png_size(image)
    return ScreenCapture(
        image_png=image,
        target_kind=target_kind,
        target=target,
        width=width,
        height=height,
        captured_at_unix_ns=time.time_ns(),
    )
