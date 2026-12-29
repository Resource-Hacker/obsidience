"""Kinect v2 Active 850 nm IR + 3D Depth + Far-RGB face verification (SCRFD-10GF + ArcFace-R50).

Runs strictly on CPU (2 non-spinning ORT threads) reading tear-free frames from the
single-owner kinect2-sensor lock-free SHM buffer. Primary verification uses Kinect's
active 850 nm IR stream (works in pitch darkness, distance-compensated by 1/z^2) paired
with pixel-aligned 3D depth facial-relief liveness (rejects flat photos/screens and
empty chairs). When lit and outside IR range (~1.6..3.4 m), falls back to Kinect's
960x540 RGB stream for early across-the-room approach wake.

Privacy & safety invariants:
- Embeddings and 3D scalar metrics only in 0700/0600 owner-face.json (never images).
- Always reports authentication=False (presence/UX only, never unlocks or grants actions).
- Optional on-demand 3D head capture (PLY + intrinsics for 3DGS/VRChat) runs ONLY when
  explicitly requested by the owner via local API.
"""

from __future__ import annotations

import hashlib
import json
import logging
import mmap
import os
import stat
import struct
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import onnxruntime as ort

from ..config import CONFIG
from ..execution import trace

logger = logging.getLogger(__name__)

MODEL_DIR = Path("/var/lib/ai/models/obsidience-camera/buffalo_l")
DET_MODEL_PATH = MODEL_DIR / "det_10g.onnx"
REC_MODEL_PATH = MODEL_DIR / "w600k_r50.onnx"
LM3D_MODEL_PATH = MODEL_DIR / "1k3d68.onnx"

MODEL_HASHES = {
    "det_10g": "5838f7fe053675b1c7a08b633df49e7af5495cee0493c7dcf6697200b85b5b91",
    "w600k_r50": "4c06341c33c2ca1f86781dab0e829f88ad5b64be9fba56e56bc9ebdefc619e43",
    "1k3d68": "df5c06b8a0c12e422b2ed8947b8869faa4105387f199c477af038aa01f9a45cc",
}

TEMPLATE_FORMAT = "arcface-kinect-v1"
TEMPLATE_DIR = CONFIG.runtime_dir / "kinect2"
TEMPLATE_PATH = TEMPLATE_DIR / "owner-face.json"
DEFAULT_SHM_PATH = Path("/dev/shm/obsidience-kinect2-frame.bin")

SHM_MAGIC = 0x4B324652
SHM_VERSION = 1
SHM_HEADER_SIZE = 128
SHM_HEADER_FMT = "<IIQQqIIIIIffffffff"
SHM_HEADER_LEN = struct.calcsize(SHM_HEADER_FMT)

ARCFACE_DST = np.array(
    [
        [38.2946, 51.6963],
        [73.5318, 51.5014],
        [56.0252, 71.7366],
        [41.5493, 92.3655],
        [70.7299, 92.2041],
    ],
    dtype=np.float32,
)

# Conservative defaults for ArcFace-R50 (512-d cosine similarity).
# Active IR-to-IR same-person scores typically sit 0.55..0.85, impostors < 0.18.
IR_ACQUIRE_THRESHOLD = 0.36
IR_MAINTAIN_THRESHOLD = 0.28
RGB_ACQUIRE_THRESHOLD = 0.40
RGB_MAINTAIN_THRESHOLD = 0.32
ACQUIRE_CONFIRM_HITS = 2
CONFIRM_WINDOW_S = 1.6
VERIFY_HOLD_S = 1.5
ENROLL_DURATION_S = 22.0
ENROLL_MAX_TEMPLATES = 24
ENROLL_DIVERSITY_MAX_COS = 0.90


def background_vision_cpus(
    allowed: set[int] | None = None,
    speech_spec: str | None = None,
) -> set[int] | None:
    """Return allowed CPUs excluding OBSIDIENCE_SPEECH_CPUS (e.g. 12-15,28-31 on CCD1)."""
    spec = (
        os.environ.get("OBSIDIENCE_SPEECH_CPUS", "")
        if speech_spec is None
        else speech_spec
    ).strip()
    if not spec:
        return None
    speech: set[int] = set()
    try:
        for part in spec.split(","):
            part = part.strip()
            if not part:
                continue
            low, _, high = part.partition("-")
            lo, hi = int(low), int(high or low)
            if hi < lo:
                return None
            speech.update(range(lo, hi + 1))
    except ValueError:
        return None
    if not speech:
        return None
    if allowed is None:
        try:
            allowed = set(os.sched_getaffinity(0))
        except (AttributeError, OSError):
            return None
    bg = set(allowed) - speech
    return bg if len(bg) >= 2 else None


def pin_background_vision_thread() -> set[int] | None:
    """Pin the calling vision worker thread off speech cores when OBSIDIENCE_SPEECH_CPUS is set."""
    bg = background_vision_cpus()
    if bg:
        try:
            os.sched_setaffinity(0, bg)
            return bg
        except OSError:
            pass
    return None


def make_bg_vision_preexec(*, nice_target: int = 5) -> Callable[[], None]:
    """Build a minimal preexec_fn pinning a vision subprocess off speech cores and lowering nice."""
    bg_cpus = background_vision_cpus()

    def _preexec() -> None:
        if bg_cpus:
            try:
                os.sched_setaffinity(0, bg_cpus)
            except OSError:
                pass
        if nice_target > 0:
            try:
                cur = os.nice(0)
                if cur < nice_target:
                    os.nice(nice_target - cur)
            except OSError:
                pass

    return _preexec


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _create_ort_session(path: Path, expected_sha256: str, threads: int = 2) -> ort.InferenceSession:
    if not path.is_file():
        raise FileNotFoundError(f"kinect_face_model_missing: {path}")
    actual = _sha256_file(path)
    if actual != expected_sha256:
        raise ValueError(f"kinect_face_model_checksum_mismatch: {path.name}")
    so = ort.SessionOptions()
    so.intra_op_num_threads = max(1, min(4, threads))
    so.inter_op_num_threads = 1
    so.log_severity_level = 3
    so.add_session_config_entry("session.intra_op.allow_spinning", "0")
    so.add_session_config_entry("session.inter_op.allow_spinning", "0")
    return ort.InferenceSession(str(path), sess_options=so, providers=["CPUExecutionProvider"])


@dataclass
class KinectFrame:
    seq: int
    frame_id: int
    mono_ns: int
    ir_u16: np.ndarray      # (424, 512) uint16, un-mirrored
    depth_mm: np.ndarray    # (424, 512) float32, un-mirrored, 1:1 with ir_u16
    rgb_u8: np.ndarray | None  # (540, 960, 3) uint8 RGB, un-mirrored
    ir_fx: float
    ir_fy: float
    ir_cx: float
    ir_cy: float
    rgb_fx: float
    rgb_fy: float
    rgb_cx: float
    rgb_cy: float


class ShmFrameReader:
    """Lock-free seqlock reader for kinect2-sensor shared memory."""

    def __init__(self, path: Path = DEFAULT_SHM_PATH) -> None:
        self.path = path
        self._fd: int | None = None
        self._mm: mmap.mmap | None = None
        self._ino: int | None = None
        self._size: int = 0

    def close(self) -> None:
        if self._mm is not None:
            try:
                self._mm.close()
            except Exception:
                pass
            self._mm = None
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        self._ino = None
        self._size = 0

    def _ensure_open(self) -> bool:
        try:
            st = os.stat(self.path)
        except OSError:
            self.close()
            return False
        if st.st_size < SHM_HEADER_SIZE:
            return False
        if self._mm is not None and self._ino == st.st_ino and self._size == st.st_size:
            return True
        self.close()
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_CLOEXEC)
            mm = mmap.mmap(fd, st.st_size, prot=mmap.PROT_READ)
            self._fd = fd
            self._mm = mm
            self._ino = st.st_ino
            self._size = st.st_size
            return True
        except OSError:
            self.close()
            return False

    def read_latest(self, last_seq: int = 0) -> KinectFrame | None:
        if not self._ensure_open() or self._mm is None:
            return None
        mm = self._mm
        for _ in range(4):
            hdr = struct.unpack_from(SHM_HEADER_FMT, mm, 0)
            magic, version, seq1, frame_id, mono_ns, ir_w, ir_h, rgb_w, rgb_h, has_rgb = hdr[:10]
            if magic != SHM_MAGIC or version != SHM_VERSION:
                return None
            if seq1 == 0 or (seq1 & 1):
                time.sleep(0.001)
                continue
            if seq1 == last_seq:
                return None
            ir_bytes = ir_w * ir_h * 2
            depth_bytes = ir_w * ir_h * 4
            rgb_bytes = rgb_w * rgb_h * 3
            need = SHM_HEADER_SIZE + ir_bytes + depth_bytes + (rgb_bytes if has_rgb else 0)
            if need > self._size:
                return None
            off = SHM_HEADER_SIZE
            ir_raw = bytes(mm[off : off + ir_bytes])
            off += ir_bytes
            depth_raw = bytes(mm[off : off + depth_bytes])
            off += depth_bytes
            rgb_raw = bytes(mm[off : off + rgb_bytes]) if has_rgb else None

            seq2 = struct.unpack_from("<Q", mm, 8)[0]
            if seq1 != seq2:
                time.sleep(0.001)
                continue

            ir_u16 = np.frombuffer(ir_raw, dtype=np.uint16).reshape((ir_h, ir_w))
            depth_mm = np.frombuffer(depth_raw, dtype=np.float32).reshape((ir_h, ir_w))
            rgb_u8 = (
                np.frombuffer(rgb_raw, dtype=np.uint8).reshape((rgb_h, rgb_w, 3))
                if rgb_raw is not None else None
            )
            ir_fx, ir_fy, ir_cx, ir_cy, rgb_fx, rgb_fy, rgb_cx, rgb_cy = hdr[10:18]
            return KinectFrame(
                seq=seq1,
                frame_id=frame_id,
                mono_ns=mono_ns,
                ir_u16=ir_u16,
                depth_mm=depth_mm,
                rgb_u8=rgb_u8,
                ir_fx=float(ir_fx),
                ir_fy=float(ir_fy),
                ir_cx=float(ir_cx),
                ir_cy=float(ir_cy),
                rgb_fx=float(rgb_fx),
                rgb_fy=float(rgb_fy),
                rgb_cx=float(rgb_cx),
                rgb_cy=float(rgb_cy),
            )
        return None


def ir_to_rgb8(ir_u16: np.ndarray, depth_mm: np.ndarray, clahe: cv2.CLAHE) -> np.ndarray:
    """Convert raw 16-bit 850 nm active IR into distance-compensated crisp RGB8.

    Compensating by z^2 cancels inverse-square IR emitter falloff across 0.5..2.0 m
    so facial contrast stays uniform whether seated close or walking up in total darkness.
    """
    valid_d = (depth_mm >= 420.0) & (depth_mm <= 3200.0) & np.isfinite(depth_mm)
    if np.any(valid_d):
        near = depth_mm[valid_d]
        fill_z = float(np.clip(np.percentile(near, 25.0) * 0.001, 0.55, 1.50))
    else:
        fill_z = 0.85
    z_m = np.where(valid_d, depth_mm * 0.001, fill_z).astype(np.float32)
    ir_comp = ir_u16.astype(np.float32) * (z_m * z_m)
    log_ir = np.log1p(np.maximum(0.0, ir_comp))
    pos = log_ir[log_ir > 0.5]
    if pos.size >= 64:
        lo, hi = np.percentile(pos, (2.0, 99.4))
    else:
        lo, hi = 0.0, 10.0
    span = max(1e-3, float(hi - lo))
    norm = np.clip((log_ir - float(lo)) * (255.0 / span), 0.0, 255.0).astype(np.uint8)
    eq = clahe.apply(norm)
    return np.repeat(eq[:, :, None], 3, axis=2)


def _nms(boxes: np.ndarray, scores: np.ndarray, iou_thresh: float = 0.40) -> list[int]:
    if boxes.shape[0] == 0:
        return []
    x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
    areas = np.maximum(0.0, x2 - x1 + 1.0) * np.maximum(0.0, y2 - y1 + 1.0)
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        w = np.maximum(0.0, xx2 - xx1 + 1.0)
        h = np.maximum(0.0, yy2 - yy1 + 1.0)
        inter = w * h
        ovr = inter / np.maximum(1e-6, areas[i] + areas[order[1:]] - inter)
        order = order[np.where(ovr <= iou_thresh)[0] + 1]
    return keep


class ScrfdArcFaceEngine:
    """SCRFD-10GF face detector + ArcFace-R50 512-dim recognizer on CPU ORT."""

    def __init__(self, threads: int = 2) -> None:
        self._det = _create_ort_session(DET_MODEL_PATH, MODEL_HASHES["det_10g"], threads=threads)
        self._rec = _create_ort_session(REC_MODEL_PATH, MODEL_HASHES["w600k_r50"], threads=threads)
        self._det_input = self._det.get_inputs()[0].name
        self._rec_input = self._rec.get_inputs()[0].name
        self._center_cache: dict[tuple[int, int, int], np.ndarray] = {}

    def _anchors(self, fh: int, fw: int, stride: int) -> np.ndarray:
        key = (fh, fw, stride)
        cached = self._center_cache.get(key)
        if cached is not None:
            return cached
        centers = np.stack(np.mgrid[:fh, :fw][::-1], axis=-1).astype(np.float32)
        centers = (centers * stride).reshape((-1, 2))
        centers = np.stack([centers, centers], axis=1).reshape((-1, 2))
        self._center_cache[key] = centers
        return centers

    def detect(
        self,
        img_rgb: np.ndarray,
        input_wh: tuple[int, int],
        score_thresh: float = 0.50,
    ) -> list[dict[str, Any]]:
        src_h, src_w = img_rgb.shape[:2]
        in_w, in_h = input_wh
        scale = min(in_w / float(src_w), in_h / float(src_h))
        if abs(scale - 1.0) < 1e-4:
            resized = img_rgb
            new_w, new_h = src_w, src_h
        else:
            new_w = max(1, int(round(src_w * scale)))
            new_h = max(1, int(round(src_h * scale)))
            resized = cv2.resize(img_rgb, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
        canvas = np.zeros((in_h, in_w, 3), dtype=np.uint8)
        canvas[:new_h, :new_w] = resized

        blob = ((canvas.astype(np.float32) - 127.5) / 128.0).transpose(2, 0, 1)[None, ...]
        outs = self._det.run(None, {self._det_input: blob})

        fmc = 3
        strides = (8, 16, 32)
        all_scores: list[np.ndarray] = []
        all_boxes: list[np.ndarray] = []
        all_kps: list[np.ndarray] = []
        for idx, stride in enumerate(strides):
            scores = outs[idx][:, 0]
            pos = np.where(scores >= score_thresh)[0]
            if pos.size == 0:
                continue
            centers = self._anchors(in_h // stride, in_w // stride, stride)[pos]
            bbox_p = outs[idx + fmc][pos] * stride
            kps_p = outs[idx + fmc * 2][pos] * stride

            boxes = np.stack(
                [
                    centers[:, 0] - bbox_p[:, 0],
                    centers[:, 1] - bbox_p[:, 1],
                    centers[:, 0] + bbox_p[:, 2],
                    centers[:, 1] + bbox_p[:, 3],
                ],
                axis=-1,
            )
            kps = np.empty((pos.size, 5, 2), dtype=np.float32)
            kps[:, :, 0] = centers[:, 0:1] + kps_p[:, 0::2]
            kps[:, :, 1] = centers[:, 1:2] + kps_p[:, 1::2]

            all_scores.append(scores[pos])
            all_boxes.append(boxes)
            all_kps.append(kps)

        if not all_scores:
            return []
        scores_cat = np.concatenate(all_scores, axis=0)
        boxes_cat = np.concatenate(all_boxes, axis=0) / scale
        kps_cat = np.concatenate(all_kps, axis=0) / scale

        keep = _nms(boxes_cat, scores_cat, 0.40)
        results: list[dict[str, Any]] = []
        for i in keep:
            x1, y1, x2, y2 = (float(v) for v in boxes_cat[i])
            if (x2 - x1) < 20.0 or (y2 - y1) < 20.0:
                continue
            results.append(
                {
                    "score": float(scores_cat[i]),
                    "box": [x1, y1, x2 - x1, y2 - y1],
                    "kps": kps_cat[i],
                }
            )
        results.sort(key=lambda d: d["box"][2] * d["box"][3], reverse=True)
        return results

    def embed(self, img_rgb: np.ndarray, kps: np.ndarray) -> np.ndarray | None:
        m, _ = cv2.estimateAffinePartial2D(kps.astype(np.float32), ARCFACE_DST, method=cv2.LMEDS)
        if m is None:
            return None
        aligned = cv2.warpAffine(img_rgb, m, (112, 112), borderValue=(0, 0, 0))
        blob = ((aligned.astype(np.float32) - 127.5) / 127.5).transpose(2, 0, 1)[None, ...]
        emb = self._rec.run(None, {self._rec_input: blob})[0][0].astype(np.float32)
        norm = float(np.linalg.norm(emb))
        if not np.isfinite(norm) or norm < 1e-8:
            return None
        return emb / norm


def _patch_depth_mm(depth_mm: np.ndarray, u: float, v: float, radius: int = 2) -> float | None:
    h, w = depth_mm.shape
    cx = int(round(u))
    cy = int(round(v))
    if cx < 0 or cx >= w or cy < 0 or cy >= h:
        return None
    x0 = max(0, cx - radius)
    x1 = min(w, cx + radius + 1)
    y0 = max(0, cy - radius)
    y1 = min(h, cy + radius + 1)
    patch = depth_mm[y0:y1, x0:x1]
    valid = patch[(patch >= 420.0) & (patch <= 2800.0) & np.isfinite(patch)]
    if valid.size == 0:
        return None
    return float(np.median(valid))


def _project_3d(u: float, v: float, z_mm: float, fx: float, fy: float, cx: float, cy: float) -> np.ndarray:
    z = z_mm * 0.001
    x = (u - cx) * z / fx
    y = -(v - cy) * z / fy
    return np.array([x, y, z], dtype=np.float32)


def measure_3d_face(
    depth_mm: np.ndarray,
    kps: np.ndarray,
    fx: float,
    fy: float,
    cx: float,
    cy: float,
) -> dict[str, Any]:
    """Compute exact 3D head coords, inter-ocular distance, and 3D nose-relief anti-spoof."""
    le, re, nose, lm, rm = kps[0], kps[1], kps[2], kps[3], kps[4]
    z_le = _patch_depth_mm(depth_mm, float(le[0]), float(le[1]), radius=2)
    z_re = _patch_depth_mm(depth_mm, float(re[0]), float(re[1]), radius=2)
    z_nose = _patch_depth_mm(depth_mm, float(nose[0]), float(nose[1]), radius=2)
    z_lm = _patch_depth_mm(depth_mm, float(lm[0]), float(lm[1]), radius=2)
    z_rm = _patch_depth_mm(depth_mm, float(rm[0]), float(rm[1]), radius=2)

    # Outer cheek/temple reference points capture true facial depth curvature cleanly
    # even when eye sockets have glasses or slight yaw.
    eye_vec = re - le
    cheek_l = le - 0.40 * eye_vec + np.array([0.0, 0.35 * float(np.linalg.norm(eye_vec))], dtype=np.float32)
    cheek_r = re + 0.40 * eye_vec + np.array([0.0, 0.35 * float(np.linalg.norm(eye_vec))], dtype=np.float32)
    z_cl = _patch_depth_mm(depth_mm, float(cheek_l[0]), float(cheek_l[1]), radius=3)
    z_cr = _patch_depth_mm(depth_mm, float(cheek_r[0]), float(cheek_r[1]), radius=3)

    all_z = [z for z in (z_le, z_re, z_nose, z_lm, z_rm) if z is not None]
    face_z_m = round(float(np.median(all_z)) * 0.001, 3) if all_z else None

    face_x_m = None
    face_y_m = None
    if z_nose is not None:
        p = _project_3d(float(nose[0]), float(nose[1]), z_nose, fx, fy, cx, cy)
        face_x_m, face_y_m = round(float(p[0]), 3), round(float(p[1]), 3)
    elif face_z_m is not None:
        mid = 0.5 * (le + re)
        p = _project_3d(float(mid[0]), float(mid[1]), face_z_m * 1000.0, fx, fy, cx, cy)
        face_x_m, face_y_m = round(float(p[0]), 3), round(float(p[1]), 3)

    ref_depths = [z for z in (z_le, z_re, z_cl, z_cr, z_lm, z_rm) if z is not None]
    nose_relief_mm = None
    if z_nose is not None and len(ref_depths) >= 2:
        # Real human nose protrudes 12..45 mm closer than eyes/cheeks/mouth corners;
        # flat photos / phone screens sit near 0 +/- 4 mm.
        nose_relief_mm = round(float(np.median(ref_depths) - z_nose), 1)

    iod_mm = None
    if z_le is not None and z_re is not None:
        p_le = _project_3d(float(le[0]), float(le[1]), z_le, fx, fy, cx, cy)
        p_re = _project_3d(float(re[0]), float(re[1]), z_re, fx, fy, cx, cy)
        iod_mm = round(float(np.linalg.norm(p_re - p_le)) * 1000.0, 1)

    # Normalized 5-point head pose (-1..+1).
    eye_mid_x = 0.5 * (float(le[0]) + float(re[0]))
    eye_mid_y = 0.5 * (float(le[1]) + float(re[1]))
    mouth_mid_y = 0.5 * (float(lm[1]) + float(rm[1]))
    iod_px = max(1.0, float(np.hypot(re[0] - le[0], re[1] - le[1])))
    yaw_norm = max(-1.0, min(1.0, (float(nose[0]) - eye_mid_x) / (0.55 * iod_px)))
    em_span = max(1.0, mouth_mid_y - eye_mid_y)
    pitch_norm = max(-1.0, min(1.0, ((float(nose[1]) - eye_mid_y) / em_span - 0.50) * 2.5))

    depth_3d_live = bool(
        face_z_m is not None
        and 0.42 <= face_z_m <= 2.30
        and nose_relief_mm is not None
        and 6.0 <= nose_relief_mm <= 75.0
        and (iod_mm is None or 38.0 <= iod_mm <= 98.0)
    )
    return {
        "face_x_m": face_x_m,
        "face_y_m": face_y_m,
        "face_z_m": face_z_m,
        "nose_relief_mm": nose_relief_mm,
        "iod_mm": iod_mm,
        "depth_3d_live": depth_3d_live,
        "head_pose": {"yaw": round(yaw_norm, 3), "pitch": round(pitch_norm, 3)},
    }


class KinectFaceVerifier:
    """Background CPU face verifier reading Kinect v2 Active IR + 3D Depth + Far RGB."""

    def __init__(self, shm_path: Path = DEFAULT_SHM_PATH, template_path: Path = TEMPLATE_PATH) -> None:
        self._shm_path = shm_path
        self._template_path = template_path
        self._lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._thread: threading.Thread | None = None
        self._engine: ScrfdArcFaceEngine | None = None
        self._ir_templates: np.ndarray | None = None   # (N, 512) float32
        self._rgb_templates: np.ndarray | None = None  # (M, 512) float32
        self._geometry_3d: dict[str, float] = {}
        self._kinect_hint_cb = None  # returns (human_present, nearest_z_m)

        # Verification tracking state
        self._state = "stopped"
        self._error: str | None = None
        self._last_mono: float | None = None
        self._last_verified_mono: float = 0.0
        self._last_verified_xyz: tuple[float, float, float] | None = None
        self._last_embed_mono: float = 0.0
        self._last_embed_source: str | None = None
        self._last_embed_score: float | None = None
        self._confirm_hits: list[float] = []

        self._target = "unknown"
        self._verified = False
        self._matching = False
        self._score: float | None = None
        self._source: str = "none"
        self._face_count = 0
        self._face_box: list[float] | None = None
        self._depth_3d_live = False
        self._face_z_m: float | None = None
        self._face_x_m: float | None = None
        self._face_y_m: float | None = None
        self._nose_relief_mm: float | None = None
        self._iod_mm: float | None = None
        self._head_pose: dict[str, float] | None = None
        self._inference_ms: float | None = None

        # Multi-angle enrollment state
        self._enroll_active = False
        self._enroll_started_at = 0.0
        self._enroll_deadline = 0.0
        self._enroll_ir: list[np.ndarray] = []
        self._enroll_rgb: list[np.ndarray] = []
        self._enroll_iods: list[float] = []
        self._enroll_reliefs: list[float] = []
        self._enroll_state = "idle"
        self._enroll_note = ""

    def start(self, kinect_hint_cb=None) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._kinect_hint_cb = kinect_hint_cb
            self._stop_ev.clear()
            self._state = "starting"
            self._error = None
            self._thread = threading.Thread(
                target=self._run_loop,
                name="kinect2-face-verifier",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_ev.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=3.0)
        with self._lock:
            self._thread = None
            self._state = "stopped"
            self._verified = False
            self._matching = False
            self._target = "unknown"

    def _load_templates(self) -> None:
        self._ir_templates = None
        self._rgb_templates = None
        self._geometry_3d = {}
        p = self._template_path
        if not p.is_file():
            return
        try:
            st = p.stat()
            if st.st_size > 2_000_000 or (st.st_mode & 0o077) != 0:
                logger.warning("Refusing Kinect owner-face template with unsafe permissions/size: %s", p)
                return
            data = json.loads(p.read_text("utf-8"))
            if data.get("format") != TEMPLATE_FORMAT or data.get("model_sha256") != MODEL_HASHES["w600k_r50"]:
                return
            ir_list = data.get("ir_templates") or []
            rgb_list = data.get("rgb_templates") or []
            if ir_list:
                arr = np.asarray(ir_list, dtype=np.float32)
                if arr.ndim == 2 and arr.shape[1] == 512 and np.isfinite(arr).all():
                    norms = np.linalg.norm(arr, axis=1, keepdims=True)
                    self._ir_templates = arr / np.maximum(1e-8, norms)
            if rgb_list:
                arr = np.asarray(rgb_list, dtype=np.float32)
                if arr.ndim == 2 and arr.shape[1] == 512 and np.isfinite(arr).all():
                    norms = np.linalg.norm(arr, axis=1, keepdims=True)
                    self._rgb_templates = arr / np.maximum(1e-8, norms)
            geom = data.get("geometry_3d")
            if isinstance(geom, dict):
                self._geometry_3d = {k: float(v) for k, v in geom.items() if isinstance(v, (int, float))}
        except Exception as exc:
            logger.warning("Failed loading Kinect face templates: %s", exc)

    def _save_templates(
        self,
        ir_vecs: list[np.ndarray],
        rgb_vecs: list[np.ndarray],
        iods: list[float],
        reliefs: list[float],
    ) -> dict[str, Any]:
        TEMPLATE_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(TEMPLATE_DIR, 0o700)
        payload = {
            "format": TEMPLATE_FORMAT,
            "model_sha256": MODEL_HASHES["w600k_r50"],
            "created_unix": round(time.time(), 1),
            "ir_templates": [v.astype(float).tolist() for v in ir_vecs[:ENROLL_MAX_TEMPLATES]],
            "rgb_templates": [v.astype(float).tolist() for v in rgb_vecs[:ENROLL_MAX_TEMPLATES]],
            "geometry_3d": {
                "median_iod_mm": round(float(np.median(iods)), 1) if iods else 0.0,
                "median_nose_relief_mm": round(float(np.median(reliefs)), 1) if reliefs else 0.0,
            },
        }
        tmp = self._template_path.with_suffix(".json.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        os.chmod(tmp, 0o600)
        os.replace(tmp, self._template_path)
        self._load_templates()
        return {
            "ir_count": len(ir_vecs[:ENROLL_MAX_TEMPLATES]),
            "rgb_count": len(rgb_vecs[:ENROLL_MAX_TEMPLATES]),
            "geometry_3d": payload["geometry_3d"],
        }

    def begin_enrollment(self, duration_s: float = ENROLL_DURATION_S) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if self._state != "running":
                raise ValueError(f"kinect_face_verifier_not_running ({self._state})")
            self._enroll_active = True
            self._enroll_started_at = now
            self._enroll_deadline = now + max(6.0, min(60.0, float(duration_s)))
            self._enroll_ir = []
            self._enroll_rgb = []
            self._enroll_iods = []
            self._enroll_reliefs = []
            self._enroll_state = "collecting"
            self._enroll_note = "Look naturally at center, left, right, up, and slightly back."
        trace.emit("status", "Kinect v2 multi-angle IR + 3D face enrollment started")
        return self.snapshot()

    def cancel_enrollment(self) -> dict[str, Any]:
        with self._lock:
            self._enroll_active = False
            self._enroll_state = "cancelled"
            self._enroll_note = "Enrollment cancelled"
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            age_s = None if self._last_mono is None else round(max(0.0, now - self._last_mono), 3)
            fresh = self._state == "running" and age_s is not None and age_s <= 2.5
            ir_n = 0 if self._ir_templates is None else int(self._ir_templates.shape[0])
            rgb_n = 0 if self._rgb_templates is None else int(self._rgb_templates.shape[0])
            enrolled = ir_n > 0
            remaining = max(0.0, round(self._enroll_deadline - now, 1)) if self._enroll_active else 0.0
            return {
                "state": self._state,
                "fresh": fresh,
                "age_s": age_s,
                "model": "scrfd_10g+arcface_r50",
                "enrolled": enrolled,
                "ir_templates": ir_n,
                "rgb_templates": rgb_n,
                "geometry_3d": dict(self._geometry_3d),
                "target": self._target if fresh else "unknown",
                "verified": bool(self._verified and fresh),
                "matching": bool(self._matching and fresh),
                "score": self._score if fresh else None,
                "source": self._source if fresh else "none",
                "face_count": self._face_count if fresh else 0,
                "face_box": list(self._face_box) if (fresh and self._face_box) else None,
                "depth_3d_live": bool(self._depth_3d_live and fresh),
                "face_x_m": self._face_x_m if fresh else None,
                "face_y_m": self._face_y_m if fresh else None,
                "face_z_m": self._face_z_m if fresh else None,
                "nose_relief_mm": self._nose_relief_mm if fresh else None,
                "iod_mm": self._iod_mm if fresh else None,
                "head_pose": dict(self._head_pose) if (fresh and self._head_pose) else None,
                "inference_ms": self._inference_ms if fresh else None,
                "authentication": False,
                "enrollment": {
                    "state": self._enroll_state,
                    "active": self._enroll_active,
                    "ir_samples": len(self._enroll_ir),
                    "rgb_samples": len(self._enroll_rgb),
                    "remaining_s": remaining,
                    "note": self._enroll_note,
                },
                "error": self._error,
            }

    @staticmethod
    def _is_diverse(vec: np.ndarray, existing: list[np.ndarray], max_cos: float = ENROLL_DIVERSITY_MAX_COS) -> bool:
        if not existing:
            return True
        mat = np.stack(existing, axis=0)
        return float(np.max(mat @ vec)) <= max_cos

    def _run_loop(self) -> None:
        pin_background_vision_thread()
        try:
            self._engine = ScrfdArcFaceEngine(threads=2)
            self._load_templates()
        except Exception as exc:
            logger.exception("Failed to initialize Kinect SCRFD+ArcFace engine")
            with self._lock:
                self._state = "error"
                self._error = str(exc)
            return

        reader = ShmFrameReader(self._shm_path)
        clahe = cv2.createCLAHE(clipLimit=1.8, tileGridSize=(8, 8))
        last_seq = 0
        with self._lock:
            self._state = "running"
            self._error = None

        try:
            while not self._stop_ev.is_set():
                enrolling = self._enroll_active
                human_present = True
                nearest_z = None
                if self._kinect_hint_cb is not None:
                    try:
                        human_present, nearest_z = self._kinect_hint_cb()
                    except Exception:
                        pass

                period_s = 0.18 if enrolling else (0.25 if human_present else 1.0)
                t_start = time.monotonic()

                frame = reader.read_latest(last_seq=last_seq)
                if frame is None:
                    self._stop_ev.wait(0.10)
                    continue
                last_seq = frame.seq

                self._process_frame(frame, clahe, human_present, nearest_z)

                elapsed = time.monotonic() - t_start
                sleep_s = max(0.02, period_s - elapsed)
                self._stop_ev.wait(sleep_s)
        finally:
            reader.close()

    def _process_frame(
        self,
        frame: KinectFrame,
        clahe: cv2.CLAHE,
        human_present: bool,
        nearest_z: float | None,
    ) -> None:
        assert self._engine is not None
        t0 = time.perf_counter()
        now = time.monotonic()

        # 1) Primary pass: Active 850 nm IR (512x424, native 1:1 padded to 512x448 -> zero blur!)
        ir_rgb = ir_to_rgb8(frame.ir_u16, frame.depth_mm, clahe)
        ir_faces = self._engine.detect(ir_rgb, (512, 448), score_thresh=0.58)

        # Handle active multi-angle enrollment first.
        if self._enroll_active:
            self._handle_enrollment(frame, ir_rgb, ir_faces, now, t0)
            return

        with self._lock:
            ir_tpl = self._ir_templates
            rgb_tpl = self._rgb_templates

        best_match: dict[str, Any] | None = None
        best_any: dict[str, Any] | None = None
        face_count = len(ir_faces)

        if ir_faces:
            # Evaluate top 2 IR faces against 3D depth relief + ArcFace IR templates.
            maintaining = (now - self._last_verified_mono) <= VERIFY_HOLD_S
            ir_thresh = IR_MAINTAIN_THRESHOLD if maintaining else IR_ACQUIRE_THRESHOLD

            for idx, det in enumerate(ir_faces[:2]):
                geom = measure_3d_face(
                    frame.depth_mm, det["kps"],
                    frame.ir_fx, frame.ir_fy, frame.ir_cx, frame.ir_cy,
                )
                entry = {
                    "source": "kinect_ir",
                    "box": [round(v, 1) for v in det["box"]],
                    "det_score": round(det["score"], 3),
                    "score": None,
                    "matched": False,
                    **geom,
                }
                if best_any is None:
                    best_any = entry

                if ir_tpl is not None and geom["depth_3d_live"]:
                    # Reuse recent verified embedding when 3D face position stayed within 4 cm (<0.65 s).
                    reuse = (
                        idx == 0
                        and maintaining
                        and self._last_embed_source == "kinect_ir"
                        and self._last_embed_score is not None
                        and (now - self._last_embed_mono) <= 0.65
                        and self._last_verified_xyz is not None
                        and geom["face_x_m"] is not None
                        and geom["face_y_m"] is not None
                        and geom["face_z_m"] is not None
                        and (
                            abs(geom["face_x_m"] - self._last_verified_xyz[0]) <= 0.04
                            and abs(geom["face_y_m"] - self._last_verified_xyz[1]) <= 0.04
                            and abs(geom["face_z_m"] - self._last_verified_xyz[2]) <= 0.04
                        )
                    )
                    if reuse:
                        cos_score = float(self._last_embed_score)
                    else:
                        emb = self._engine.embed(ir_rgb, det["kps"])
                        if emb is None:
                            continue
                        cos_score = float(np.max(ir_tpl @ emb))
                        self._last_embed_mono = now
                        self._last_embed_source = "kinect_ir"
                        self._last_embed_score = cos_score

                    entry["score"] = round(cos_score, 3)
                    if cos_score >= ir_thresh:
                        entry["matched"] = True
                        if best_match is None or cos_score > (best_match["score"] or -1.0):
                            best_match = entry

        # 2) Far-range RGB assist (1.4..3.5 m when lit & IR did not match yet).
        need_rgb = (
            best_match is None
            and frame.rgb_u8 is not None
            and rgb_tpl is not None
            and (human_present or (nearest_z is not None and nearest_z >= 1.2) or face_count == 0)
        )
        if need_rgb and frame.rgb_u8 is not None:
            rgb_faces = self._engine.detect(frame.rgb_u8, (640, 384), score_thresh=0.55)
            face_count = max(face_count, len(rgb_faces))
            maintaining = (now - self._last_verified_mono) <= VERIFY_HOLD_S
            rgb_thresh = RGB_MAINTAIN_THRESHOLD if maintaining else RGB_ACQUIRE_THRESHOLD
            for det in rgb_faces[:2]:
                emb = self._engine.embed(frame.rgb_u8, det["kps"])
                if emb is None:
                    continue
                cos_score = float(np.max(rgb_tpl @ emb))
                # Normalize head pose from RGB landmarks too.
                le, re, nose, lm, rm = det["kps"]
                iod_px = max(1.0, float(np.hypot(re[0] - le[0], re[1] - le[1])))
                yaw_norm = max(-1.0, min(1.0, (float(nose[0]) - 0.5 * (float(le[0]) + float(re[0]))) / (0.55 * iod_px)))
                em_span = max(1.0, 0.5 * (float(lm[1]) + float(rm[1])) - 0.5 * (float(le[1]) + float(re[1])))
                pitch_norm = max(-1.0, min(1.0, ((float(nose[1]) - 0.5 * (float(le[1]) + float(re[1]))) / em_span - 0.50) * 2.5))
                entry = {
                    "source": "kinect_rgb",
                    "box": [round(v, 1) for v in det["box"]],
                    "det_score": round(det["score"], 3),
                    "score": round(cos_score, 3),
                    "matched": cos_score >= rgb_thresh,
                    "face_x_m": None,
                    "face_y_m": None,
                    "face_z_m": round(nearest_z, 3) if nearest_z is not None else None,
                    "nose_relief_mm": None,
                    "iod_mm": None,
                    "depth_3d_live": False,
                    "head_pose": {"yaw": round(yaw_norm, 3), "pitch": round(pitch_norm, 3)},
                }
                if best_any is None or (entry["score"] or -1.0) > (best_any["score"] or -1.0):
                    best_any = entry
                if entry["matched"] and (best_match is None or cos_score > (best_match["score"] or -1.0)):
                    best_match = entry

        # Temporal confirmation: acquire after 2 hits within 1.6s, maintain immediately.
        verified = False
        matching = False
        target = "unknown"
        chosen = best_match or best_any
        if best_match is not None:
            matching = True
            self._confirm_hits = [t for t in self._confirm_hits if (now - t) <= CONFIRM_WINDOW_S]
            self._confirm_hits.append(now)
            was_verified = (now - self._last_verified_mono) <= VERIFY_HOLD_S
            if was_verified or len(self._confirm_hits) >= ACQUIRE_CONFIRM_HITS:
                verified = True
                target = "owner_verified"
                self._last_verified_mono = now
                if (
                    best_match.get("face_x_m") is not None
                    and best_match.get("face_y_m") is not None
                    and best_match.get("face_z_m") is not None
                ):
                    self._last_verified_xyz = (
                        float(best_match["face_x_m"]),
                        float(best_match["face_y_m"]),
                        float(best_match["face_z_m"]),
                    )
            else:
                target = "confirming_owner"
        else:
            self._confirm_hits = [t for t in self._confirm_hits if (now - t) <= CONFIRM_WINDOW_S]
            if face_count > 0:
                target = "person_unidentified"

        inf_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        with self._lock:
            self._last_mono = now
            self._target = target
            self._verified = verified
            self._matching = matching
            self._score = chosen["score"] if chosen else None
            self._source = chosen["source"] if chosen else "none"
            self._face_count = face_count
            self._face_box = chosen["box"] if chosen else None
            self._depth_3d_live = bool(chosen.get("depth_3d_live")) if chosen else False
            self._face_x_m = chosen.get("face_x_m") if chosen else None
            self._face_y_m = chosen.get("face_y_m") if chosen else None
            self._face_z_m = chosen.get("face_z_m") if chosen else None
            self._nose_relief_mm = chosen.get("nose_relief_mm") if chosen else None
            self._iod_mm = chosen.get("iod_mm") if chosen else None
            self._head_pose = chosen.get("head_pose") if chosen else None
            self._inference_ms = inf_ms

    def _handle_enrollment(
        self,
        frame: KinectFrame,
        ir_rgb: np.ndarray,
        ir_faces: list[dict[str, Any]],
        now: float,
        t0: float,
    ) -> None:
        assert self._engine is not None
        if len(ir_faces) == 1:
            det = ir_faces[0]
            geom = measure_3d_face(
                frame.depth_mm, det["kps"],
                frame.ir_fx, frame.ir_fy, frame.ir_cx, frame.ir_cy,
            )
            if det["score"] >= 0.65 and det["box"][3] >= 36.0 and geom["depth_3d_live"]:
                emb = self._engine.embed(ir_rgb, det["kps"])
                if emb is not None and self._is_diverse(emb, self._enroll_ir):
                    self._enroll_ir.append(emb)
                    if geom["iod_mm"] is not None:
                        self._enroll_iods.append(float(geom["iod_mm"]))
                    if geom["nose_relief_mm"] is not None:
                        self._enroll_reliefs.append(float(geom["nose_relief_mm"]))

        # Simultaneously collect matching far/lit RGB templates from Kinect 1080p stream.
        if frame.rgb_u8 is not None and len(self._enroll_rgb) < ENROLL_MAX_TEMPLATES:
            rgb_faces = self._engine.detect(frame.rgb_u8, (640, 384), score_thresh=0.70)
            if len(rgb_faces) == 1 and rgb_faces[0]["box"][3] >= 48.0:
                emb_rgb = self._engine.embed(frame.rgb_u8, rgb_faces[0]["kps"])
                if emb_rgb is not None and self._is_diverse(emb_rgb, self._enroll_rgb):
                    self._enroll_rgb.append(emb_rgb)

        done_full = len(self._enroll_ir) >= ENROLL_MAX_TEMPLATES
        timed_out = now >= self._enroll_deadline
        inf_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        if done_full or timed_out:
            if len(self._enroll_ir) >= 4:
                summary = self._save_templates(
                    self._enroll_ir, self._enroll_rgb, self._enroll_iods, self._enroll_reliefs,
                )
                with self._lock:
                    self._enroll_active = False
                    self._enroll_state = "completed"
                    self._enroll_note = (
                        f"Saved {summary['ir_count']} IR + {summary['rgb_count']} RGB ArcFace templates "
                        f"(IOD {summary['geometry_3d']['median_iod_mm']} mm, "
                        f"nose relief {summary['geometry_3d']['median_nose_relief_mm']} mm)"
                    )
                    self._last_mono = now
                    self._inference_ms = inf_ms
                trace.emit("status", f"Kinect v2 face enrollment complete: {self._enroll_note}")
            else:
                with self._lock:
                    self._enroll_active = False
                    self._enroll_state = "failed"
                    self._enroll_note = f"Only captured {len(self._enroll_ir)} valid 3D IR face frames; need >= 4"
                    self._last_mono = now
                    self._inference_ms = inf_ms
        else:
            with self._lock:
                self._last_mono = now
                self._inference_ms = inf_ms
                self._face_count = len(ir_faces)


def export_3d_head_metadata(
    frame: KinectFrame,
    out_dir: Path,
    engine: ScrfdArcFaceEngine | None = None,
) -> dict[str, Any]:
    """Save aligned RGB, 16-bit IR, 16-bit depth(mm), intrinsics & 68-pt 3D landmarks (opt-in)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)

    depth_u16 = np.clip(np.nan_to_num(frame.depth_mm, nan=0.0), 0.0, 65535.0).astype(np.uint16)
    cv2.imwrite(str(out_dir / "ir16.png"), frame.ir_u16)
    cv2.imwrite(str(out_dir / "depth16_mm.png"), depth_u16)
    if frame.rgb_u8 is not None:
        cv2.imwrite(str(out_dir / "rgb_half.png"), cv2.cvtColor(frame.rgb_u8, cv2.COLOR_RGB2BGR))

    meta: dict[str, Any] = {
        "captured_unix": round(time.time(), 2),
        "frame_id": frame.frame_id,
        "ir_intrinsics": {
            "width": int(frame.ir_u16.shape[1]),
            "height": int(frame.ir_u16.shape[0]),
            "fx": frame.ir_fx,
            "fy": frame.ir_fy,
            "cx": frame.ir_cx,
            "cy": frame.ir_cy,
        },
        "rgb_half_intrinsics": {
            "width": int(frame.rgb_u8.shape[1]) if frame.rgb_u8 is not None else 0,
            "height": int(frame.rgb_u8.shape[0]) if frame.rgb_u8 is not None else 0,
            "fx": frame.rgb_fx,
            "fy": frame.rgb_fy,
            "cx": frame.rgb_cx,
            "cy": frame.rgb_cy,
        },
    }
    if engine is not None:
        clahe = cv2.createCLAHE(clipLimit=1.8, tileGridSize=(8, 8))
        ir_rgb = ir_to_rgb8(frame.ir_u16, frame.depth_mm, clahe)
        faces = engine.detect(ir_rgb, (512, 448), score_thresh=0.50)
        if faces:
            det = faces[0]
            geom = measure_3d_face(
                frame.depth_mm, det["kps"],
                frame.ir_fx, frame.ir_fy, frame.ir_cx, frame.ir_cy,
            )
            meta["ir_face"] = {
                "box": [round(v, 1) for v in det["box"]],
                "kps_2d": [[round(float(x), 2), round(float(y), 2)] for x, y in det["kps"]],
                **geom,
            }
    (out_dir / "metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return meta
