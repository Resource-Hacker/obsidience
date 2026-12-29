"""One CPU camera capture owner with local owner recognition and bounded follow.

The host disables native AI/Zone tracking before start and owns camera power.
This module never controls power, native tracking, authentication or services.
Tracker stays the sole lifecycle owner inside the Harness: it owns the motor
helper, steering and one vision child process. The child owns the FFmpeg stream
and CPU recognition, and returns only compact analyses plus one requested frame.
Model artifacts: OpenCV Zoo YuNet (MIT), SFace (Apache-2.0).
Optional person_module supplies existing pure PersonDetector/ImageTracker code.
"""
from __future__ import annotations

import hashlib
import importlib.util
import itertools
import json
import logging
import math
from multiprocessing.connection import Connection
import os
import re
import select
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time


def _background_vision_cpus(allowed=None, speech_spec=None):
    """Return allowed CPUs excluding OBSIDIENCE_SPEECH_CPUS (e.g. 12-15,28-31 on CCD1)."""
    spec = (
        os.environ.get("OBSIDIENCE_SPEECH_CPUS", "")
        if speech_spec is None
        else speech_spec
    ).strip()
    if not spec:
        return None
    speech = set()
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


def _make_bg_vision_preexec(*, nice_target=5):
    """Build a minimal preexec_fn pinning a vision subprocess off speech cores and lowering nice."""
    bg_cpus = _background_vision_cpus()

    def _preexec():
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


if __name__ == "__main__":
    _make_bg_vision_preexec(nice_target=5)()

import numpy as np

if __name__ == "__main__":
    import cv2  # Only the vision child loads OpenCV.


MODEL_HASHES = {
    "detector_model": "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
    "recognizer_model": "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79",
}
PERSON_HASH = "a77dd863933f184a19e84361c64b788228a7c7dacc2c78939239a96ad3efca3b"
WIDTH, HEIGHT = 1280, 720
DETECT_WIDTH, DETECT_HEIGHT = 640, 360
DETECT_SCALE = 2.0
MOTION_WIDTH, MOTION_HEIGHT = 160, 90
MOTION_MEAN_THRESHOLD = 1.8
MOTION_PIXEL_DIFF = 14
MOTION_CHANGED_FRACTION = 0.008
IDLE_INFER_INTERVAL_S = 0.95
SFACE_REVERIFY_INTERVAL_S = 0.95
PERSON_ACTIVE_INTERVAL_S = 0.65
PERSON_IDLE_INTERVAL_S = 1.0
PERSON_WITH_FACE_INTERVAL_S = 1.0
MOTOR_PARKED_HEARTBEAT_S = 1.5
YUNET_SCORE_THRESHOLD = 0.72
SFACE_ACQUIRE_THRESHOLD = 0.50
SFACE_MAINTAIN_THRESHOLD = 0.40
FRAME_TARGET_X, FRAME_TARGET_Y = 640.0, 300.0
FOLLOW_START_X, FOLLOW_START_Y = 28.0, 22.0
FOLLOW_STOP_X, FOLLOW_STOP_Y = 14.0, 12.0
MAX_YAW_SPEED = 24.0
MAX_PITCH_SPEED = 15.0
MOTOR_ACCEL_DEG_S2 = 42.0
MOTOR_ACTIVE_PERIOD_S = 0.08
AUTO_ZOOM_MAX = 2.4
AUTO_ZOOM_MIN_INTERVAL_S = 0.40
DEFAULT_VIRTUAL_CAMERA = "/dev/video43"


def _usable_loopback_camera(path):
    """Return path if it is a writable virtual v4l2loopback char device, else None."""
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
VISION_KEYS = ("detector_model", "recognizer_model", "person_model", "person_module",
               "template_path", "frame_max_age_s", "native_capture_timestamps")
VISION_FAILURES = {"camera_capture_ended", "camera_capture_error",
                   "camera_frame_stalled", "camera_inference_error"}
MESSAGE_BYTES = 65536
# One look step per picture direction as a motor pose change (yaw, pitch): the
# follow law shows that the view goes picture-right as yaw falls and down as
# pitch rises. A step ends inside the limits by more than the helper's .75
# degree stop margin, or it would never be reached.
LOOK_STEPS = {"left": (30., 0.), "right": (-30., 0.), "up": (0., -15.), "down": (0., 15.)}
LOOK_INSET = 1.5
_LOOK_IDS = itertools.count(1)


def _look_room(pose, limits):
    """Whole degrees a look can still turn from a pose, by picture direction."""
    room = {}
    for direction, step in LOOK_STEPS.items():
        axis = 0 if step[0] else 1
        low, high = limits[axis]
        room[direction] = max(0, int(high-LOOK_INSET-pose[axis] if step[axis] > 0
                                     else pose[axis]-low-LOOK_INSET))
    return room


class Tracker:
    """start/close are host lifecycle calls; frame is the only camera image seam."""

    def __init__(self):
        self._lock = threading.RLock()
        self._motor_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._frame_lock = threading.Lock()
        self._frame_ready = threading.Condition(self._lock)
        self._motor_wake = threading.Condition(self._lock)
        self._stop = threading.Event()
        self._stop.set()
        self._threads = []
        self._vision = None
        self._socket = None
        self._connection = None
        self._helper = None
        self._frame_mono = None
        self._observed_mono = None
        self._enroll_requests = self._enroll_ack = 0
        self._child_enrolling = False
        self._child_active = False
        self._generation = 0
        self._look = None
        self._measurement_hold = None
        self._status = {"state": "stopped", "enrollment": {"state": "idle", "samples": 0}}

    def start(self, device, name, identity, config):
        """Start once; errors tear down acquired resources. No automatic restart."""
        self.close()
        config = dict(config)
        home = (float(config.get("home_yaw", 0)), float(config.get("home_pitch", 0)))
        limits = (tuple(config.get("yaw_limits", (-35, 60))),
                  tuple(config.get("pitch_limits", (-20, 20))))
        if (not all(math.isfinite(x) for x in home + limits[0] + limits[1]) or
                any(len(pair) != 2 or pair[0] >= pair[1] for pair in limits) or
                not all(pair[0] <= value <= pair[1] for value, pair in zip(home, limits))):
            raise ValueError("camera_invalid_motor_bounds")
        with self._lock:
            self._generation += 1
            generation = self._generation
            self._stop = threading.Event()
            self._config = config
            self._identity = identity
            self._home = home
            self._limits = limits
            self._max_age = min(.75, max(.1, float(config.get("frame_max_age_s", .75))))
            self._frame_mono = None
            self._observed_mono = None
            self._frame_request = 0
            self._frame_reply = None
            self._enroll_requests = self._enroll_ack = 0
            self._child_enrolling = False
            self._child_active = False
            self._lost_since = time.monotonic()
            self._last_message = self._lost_since
            self._home_verified = False
            self._motion_watch = [None, None]
            self._desired_motion = None
            self._zoom_factor = 1.0
            self._last_zoom_cmd = 0.0
            self._follow_active = False
            self._smooth_target = None
            self._status = {"state": "starting", "name": str(name)[:96],
                            "enrolled": False, "frames": 0, "inferences": 0,
                            "face_count": 0, "owner_score": None, "pose": None,
                            "target_center": None, "inference_ms": None, "pose_read_ms": None,
                            "motor_ms": None, "motor_commands": 0, "reported_speed": None,
                            "submitted_speed": None, "feedback_age_s": None, "velocity_submitted": False,
                            "awake": None, "zoom_factor": 1.0, "camera_optics": None,
                            "head_pose": None, "virtual_camera": None,
                            "body_count": 0, "body_id": None, "bound_body_id": None,
                            "face_box": None, "any_face_box": None, "body_box": None,
                            "framing_anchor": None, "look": None,
                            "motion_reason": "holding", "motor_state": "idle",
                            "target": "unknown", "enrollment": {"state": "idle", "samples": 0}}
        # Optional measurement metadata only; receipt/freshness clocks below
        # remain authoritative for the existing camera lifecycle and steering.
        # Opt-in: camera-owner/settings.json -> native_capture_timestamps: true.
        # When the v4l2loopback virtual camera (/dev/video43) is available, capture
        # 1920x1080@30fps MJPG once and split inside FFmpeg: 5 fps 720p BGR24 to
        # tracking (preserving V4L2 PTS) and 30 fps 1080p YU12 to Discord/apps.
        native_timestamps = config.get("native_capture_timestamps") is True
        vcam_cfg = config.get("virtual_camera_device", DEFAULT_VIRTUAL_CAMERA)
        vcam_dev = None if vcam_cfg is False else _usable_loopback_camera(vcam_cfg)
        if vcam_dev is not None:
            try:
                subprocess.run(
                    ["/usr/bin/v4l2-ctl", f"--device={vcam_dev}", "--set-ctrl=timeout=1000", "--set-output-parm=30"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=2.0, check=False,
                )
            except OSError:
                pass
            with self._lock:
                self._status["virtual_camera"] = vcam_dev
            track_chain = "framestep=3,scale=1280:720,showinfo=checksum=0" if native_timestamps else "framestep=3,scale=1280:720"
            fgraph = f"[0:v]split=2[v_track][v_virt];[v_track]{track_chain}[out_track];[v_virt]format=yuv420p[out_virt]"
            command = [str(config.get("ffmpeg_path", "ffmpeg")), "-nostdin", "-hide_banner",
                       "-loglevel", "info" if native_timestamps else "error",
                       *(["-nostats"] if native_timestamps else []), "-fflags", "+discardcorrupt", "-err_detect", "explode", "-f", "v4l2",
                       "-input_format", "mjpeg", "-video_size", "1920x1080", "-framerate", "30",
                       "-threads", "2", *(["-copyts", "-timestamps", "default"] if native_timestamps else []),
                       "-i", str(device), "-filter_complex", fgraph,
                       "-map", "[out_track]", "-an", "-sn", "-fps_mode", "passthrough",
                       "-threads", "1", "-pix_fmt", "bgr24", "-f", "rawvideo", "pipe:1",
                       "-map", "[out_virt]", "-an", "-sn", "-f", "v4l2", "-pix_fmt", "yuv420p", vcam_dev]
        else:
            vf = ("framestep=3,scale=1280:720,showinfo=checksum=0"
                  if native_timestamps else "framestep=3,scale=1280:720")
            command = [str(config.get("ffmpeg_path", "ffmpeg")), "-nostdin", "-hide_banner",
                       "-loglevel", "info" if native_timestamps else "error",
                       *(["-nostats"] if native_timestamps else []), "-fflags", "+discardcorrupt", "-err_detect", "explode", "-f", "v4l2",
                       "-input_format", "mjpeg", "-video_size", "1280x720", "-framerate", "15",
                       "-threads", "1", *(["-copyts", "-timestamps", "default"] if native_timestamps else []),
                       "-i", str(device), "-an", "-sn", "-vf", vf,
                       "-fps_mode", "passthrough",
                       "-threads", "1", "-pix_fmt", "bgr24", "-f", "rawvideo", "pipe:1"]
        try:
            with self._lock:
                if not self._current(generation):
                    raise RuntimeError("camera_start_cancelled")
                ours, theirs = socket.socketpair()
                try:
                    self._socket = ours
                    self._connection = Connection(os.dup(ours.fileno()))
                    # The child is this owner's only vision resource: it exits on
                    # control EOF, so Harness death or close drains its FFmpeg.
                    self._vision = subprocess.Popen(
                        [sys.executable, "-P", str(Path(__file__).resolve()), str(theirs.fileno())],
                        pass_fds=(theirs.fileno(),), stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL, start_new_session=True,
                        preexec_fn=_make_bg_vision_preexec(nice_target=5))
                finally:
                    theirs.close()
            self._send({"op": "load", "config": {key: config[key] for key in VISION_KEYS if key in config}})
            loaded = self._reply(generation, "ready", timeout=30)
            with self._lock:
                if not self._current(generation):
                    raise RuntimeError("camera_start_cancelled")
                self._status["enrolled"] = loaded.get("enrolled") is True
                self._helper_buffer = bytearray()
                self._helper = subprocess.Popen([str(config["gimbal_helper"])], stdin=subprocess.PIPE,
                                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                                bufsize=0, start_new_session=True)
            ready = self._helper_line(generation, timeout=10)
            if ready.get("ready") is not True or ready.get("ok") is not True:
                raise RuntimeError("camera_gimbal_start_failed")
            if not self._current(generation):
                raise RuntimeError("camera_start_cancelled")
            self._send({"op": "capture", "command": command})
            self._reply(generation, "capturing", timeout=10)
            with self._lock:
                if not self._current(generation):
                    raise RuntimeError("camera_start_cancelled")
                self._last_message = time.monotonic()
                self._threads = [
                    threading.Thread(target=self._read_vision, args=(generation,), name="camera-owner-results"),
                    threading.Thread(target=self._motor_loop, args=(generation,), name="camera-motor-control"),
                ]
                for thread in self._threads:
                    thread.start()
        except Exception:
            self.close()
            raise
        return self.snapshot()

    def _send(self, message):
        with self._send_lock:
            self._connection.send_bytes(json.dumps(message, separators=(",", ":")).encode())

    def _notify_child_active(self, active):
        active = bool(active)
        with self._lock:
            if self._stop.is_set() or self._connection is None or self._child_active == active:
                return
            self._child_active = active
        try:
            self._send({"op": "active", "active": active})
        except (OSError, ValueError):
            pass

    def _reply(self, generation, expected, timeout):
        """One startup reply before the result reader owns the connection."""
        try:
            if not self._connection.poll(timeout):
                raise RuntimeError("camera_inference_start_timeout")
            message = json.loads(self._connection.recv_bytes(MESSAGE_BYTES))
        except (EOFError, OSError) as error:
            raise RuntimeError("camera_inference_start_failed") from error
        if not self._current(generation):
            raise RuntimeError("camera_start_cancelled")
        if message.get("type") == "error":
            detail = str(message.get("error", ""))[:200]
            if message.get("kind") == "ValueError":
                raise ValueError(detail)
            raise RuntimeError(f"{str(message.get('kind', 'Error'))[:40]}: {detail}")
        if message.get("type") != expected:
            raise RuntimeError("camera_inference_protocol_error")
        return message

    def _current(self, generation):
        return generation == self._generation and not self._stop.is_set()

    def _enrolling(self):
        return self._enroll_requests > self._enroll_ack or self._child_enrolling

    def _fail(self, generation, reason):
        with self._lock:
            if not self._current(generation):
                return
            self._status.update(state="failed", error=reason, target="unknown", awake=None)
            if self._enrolling():
                self._status["enrollment"] = {"state": "cancelled",
                                              "samples": self._status["enrollment"].get("samples", 0)}
                self._child_enrolling = False
                self._enroll_ack = self._enroll_requests
            self._stop.set()
            self._frame_mono = None
            self._observed_mono = None
            self._desired_motion = None
            self._clear_look()
            self._frame_ready.notify_all()
            self._motor_wake.notify_all()
            if self._helper is not None and self._helper.poll() is None:
                try:
                    self._helper.terminate()
                except ProcessLookupError:
                    pass
            self._shutdown_vision()
        notify = self._config.get("on_failure")
        if callable(notify):
            # The lifecycle owner schedules recovery outside our threads/locks.
            # Calling close here would join the failing thread itself.
            try:
                notify(reason)
            except Exception:
                logging.exception("Camera failure notification failed")

    def _shutdown_vision(self):
        # Control EOF makes the child stop and drain its FFmpeg stream.
        if self._socket is not None:
            try:
                self._socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _read_vision(self, generation):
        connection = self._connection
        try:
            while True:
                message = json.loads(connection.recv_bytes(MESSAGE_BYTES))
                kind = message.get("type")
                if kind == "frame":
                    pixels = connection.recv_bytes(WIDTH * HEIGHT * 3) if message.get("pixels") else None
                    with self._lock:
                        if generation != self._generation:
                            return
                        self._frame_reply = (message, pixels)
                        self._frame_ready.notify_all()
                elif kind == "analysis":
                    self._apply(generation, message)
                elif kind == "failed":
                    error = message.get("error")
                    self._fail(generation, error if error in VISION_FAILURES else "camera_inference_error")
                    return
        except (EOFError, OSError, ValueError, KeyError, TypeError):
            pass
        self._fail(generation, "camera_inference_ended")

    def _apply(self, generation, message):
        """Steering decision for one analyzed frame; pixels stay in the child."""
        with self._lock:
            if not self._current(generation):
                return
            self._last_message = time.monotonic()
            self._frame_mono = message["frame_mono"]
            self._child_enrolling = message["enrolling_now"] is True
            self._enroll_ack = int(message["enroll_ack"])
            status = dict(message["status"])
            if self._enroll_ack < self._enroll_requests:
                # Analysed before the requested enrollment began.
                status.pop("enrollment", None)
                status.pop("enrolled", None)
            self._status.update(status)
            if message.get("running") and self._status["state"] == "starting":
                self._status["state"] = "running"
            decision = message.get("decision")
            if decision is None:
                return
            observed, now, target = decision["observed"], decision["now"], decision["target"]
            self._observed_mono = observed
            if self._look is not None and self._look["phase"] == "returning" and target is not None:
                # Someone is back in the picture: following replaces the return.
                self._clear_look()
            if decision["enrolling"] or self._enrolling():
                self._lost_since = now
                self._desired_motion = None
            elif self._look is not None:
                # A look outranks follow and return_home until it is returning.
                # Reissued per analysed frame: the motor acts only on fresh ones.
                if target is not None:
                    self._lost_since = now
                self._steer_look()
            elif target is not None:
                self._lost_since = now
                self._home_verified = False
                self._desired_motion = {"generation": generation, "at": observed, "center": target,
                                        "reason": "follow", "binding": decision["binding"]}
            elif now-self._lost_since >= 4 and not self._home_verified:
                self._desired_motion = {"generation": generation, "at": observed, "center": None,
                                        "reason": "return_home", "binding": None}
            else:
                self._desired_motion = None
            self._status["motion_reason"] = "holding" if self._desired_motion is None else self._desired_motion["reason"]
            if self._desired_motion is not None or self._look is not None:
                self._motor_wake.notify_all()

    def frame(self, *, latest=False):
        """Fetch one bounded frame from the child on demand."""
        with self._frame_lock:
            with self._lock:
                if self._stop.is_set() or self._connection is None:
                    return None
                generation = self._generation
                self._frame_request += 1
                request = self._frame_request
                self._frame_reply = None
            try:
                self._send({"op": "frame", "id": request, "latest": latest})
            except (OSError, ValueError):
                return None
            deadline = time.monotonic()+1
            with self._lock:
                while self._current(generation) and (
                        self._frame_reply is None or self._frame_reply[0].get("id") != request):
                    remaining = deadline-time.monotonic()
                    if remaining <= 0:
                        return None
                    self._frame_ready.wait(remaining)
                if not self._current(generation):
                    return None
                (message, pixels), self._frame_reply = self._frame_reply, None
                identity, max_age = self._identity, self._max_age
            if pixels is None or time.monotonic()-message["mono"] > max_age:
                return None
            image = np.frombuffer(pixels, dtype=np.uint8).reshape(HEIGHT, WIDTH, 3).copy()
            return image, message["unix_ns"], message["mono"], identity, dict(message["metadata"])

    def snapshot(self):
        with self._lock:
            result = json.loads(json.dumps(self._status))
            frame_mono = self._frame_mono
            result["frame_age_s"] = None if frame_mono is None else round(time.monotonic() - frame_mono, 3)
            result["fresh"] = (not self._stop.is_set() and frame_mono is not None and
                               time.monotonic() - frame_mono <= getattr(self, "_max_age", .75))
            result["authentication"] = False
            analyzed = self._observed_mono
            result["recognition_age_s"] = None if analyzed is None else round(time.monotonic()-analyzed, 3)
            pose = result.get("pose")
            result["look_room"] = None if pose is None else _look_room(
                (pose["yaw"], pose["pitch"]), self._limits)
            return result

    def begin_enrollment(self):
        with self._lock:
            if self._stop.is_set():
                raise RuntimeError("camera_tracker_not_running")
            if self._enrolling():
                raise RuntimeError("camera_enrollment_already_active")
            self._enroll_requests += 1
            self._observed_mono = None
            self._desired_motion = None
            self._clear_look()
            self._status["enrollment"] = {"state": "sampling", "samples": 0, "required": 20,
                                          "deadline_s": 40, "last_rejection": None}
            self._motor_wake.notify_all()
        try:
            self._send({"op": "enroll"})
        except (OSError, ValueError) as error:
            raise RuntimeError("camera_tracker_not_running") from error
        return self.snapshot()

    def begin_measurement_hold(self):
        """Finite motor pause for optical timing, within the existing camera owner."""
        with self._motor_lock, self._lock:
            if self._stop.is_set() or self._status["state"] != "running" or self._look is not None or self._enrolling():
                raise RuntimeError("camera_not_available_for_measurement")
            if self._measurement_hold is not None:
                raise RuntimeError("camera_measurement_already_active")
            token = next(_LOOK_IDS)
            self._measurement_hold = (token, time.monotonic() + 155)
            self._desired_motion = None
            self._motor_wake.notify_all()
            return token

    def end_measurement_hold(self, token):
        with self._lock:
            if self._measurement_hold is not None and self._measurement_hold[0] == token:
                self._measurement_hold = None
                self._desired_motion = None  # Await a fresh ordinary tracking decision.
                self._motor_wake.notify_all()

    def begin_look(self, direction):
        """Turn one step toward a picture direction; the motor loop settles,
        holds and returns it. A look begun during another composes with it."""
        step = LOOK_STEPS[direction]
        with self._lock:
            if self._stop.is_set() or self._status["state"] != "running":
                raise RuntimeError("camera_tracker_not_running")
            if self._enrolling():
                raise RuntimeError("camera_enrollment_active")
            pose = self._status["pose"]
            if pose is None:
                raise RuntimeError("camera_pose_unavailable")
            pose = (pose["yaw"], pose["pitch"])
            look = self._look
            start = pose if look is None or look["phase"] == "returning" else look["goal"]
            # The pose can rest outside the limits. Only the stepped axis moves,
            # to the inset limit at most and never back across its start; the
            # return aims inside the limits, where the helper lets it arrive.
            self._look = {
                "id": next(_LOOK_IDS), "direction": direction, "phase": "moving",
                "origin": look["origin"] if look is not None else tuple(
                    max(low+LOOK_INSET, min(high-LOOK_INSET, at))
                    for at, (low, high) in zip(pose, self._limits)),
                "goal": tuple(at if not move else
                              max(at, min(high-LOOK_INSET, at+move)) if move > 0 else
                              min(at, max(low+LOOK_INSET, at+move))
                              for at, move, (low, high) in zip(start, step, self._limits)),
                "deadline": time.monotonic()+8, "settled_mono": None, "still": 0, "pose": None}
            self._home_verified = False
            self._steer_look()
            self._motor_wake.notify_all()
            look_id = self._look["id"]
        self._notify_child_active(True)
        return look_id

    def end_look(self, look_id):
        """Start that look's return now; its own deadlines do so otherwise."""
        woke = False
        with self._lock:
            look = self._look
            if look is not None and look["id"] == look_id and look["phase"] != "returning":
                look.update(phase="returning", deadline=time.monotonic()+8)
                self._steer_look()
                self._motor_wake.notify_all()
                woke = True
        if woke:
            self._notify_child_active(True)

    def _steer_look(self):
        """Publish the look and make it the desired motion; lock held."""
        look, at = self._look, self._observed_mono
        self._status["look"] = {
            "id": look["id"], "direction": look["direction"], "phase": look["phase"],
            "goal": {"yaw": round(look["goal"][0], 2), "pitch": round(look["goal"][1], 2)},
            "settled_mono": look["settled_mono"]}
        # The binding is the pose steered to, so a new goal restarts the
        # frozen-motor watch and cancels a speed computed for the old one.
        self._desired_motion = None if at is None else {
            "generation": self._generation, "at": at, "center": None, "reason": "look",
            "phase": look["phase"],
            "binding": look["origin"] if look["phase"] == "returning" else look["goal"]}
        self._status["motion_reason"] = "holding" if self._desired_motion is None else "look"

    def _clear_look(self):
        """Drop any look and its motion; lock held. Ordinary policy resumes."""
        self._look = None
        self._status["look"] = None
        if self._desired_motion is not None and self._desired_motion["reason"] == "look":
            self._desired_motion = None
            self._status["motion_reason"] = "holding"

    def _advance_look(self, pose):
        """One motor tick of the look's phases; lock held."""
        look = self._look
        if look is None:
            return
        now = time.monotonic()
        returning = look["phase"] == "returning"
        error = max(abs(goal-at) for goal, at in zip(look["origin"] if returning else look["goal"], pose))
        # Settled needs the goal reached, a zero submitted speed and a resting
        # pose on two consecutive ticks.
        still = (error <= .5 and not any(self._velocity) and look["pose"] is not None
                 and max(abs(at-before) for at, before in zip(pose, look["pose"])) < .2)
        look["pose"] = pose
        look["still"] = look["still"]+1 if still else 0
        if look["phase"] == "moving" and look["still"] >= 2:
            # Hold so that a following look composes before the return, and not
            # less than the moving deadline: a look with no room settles at once,
            # long before the capture's power readback lets it take the picture.
            look.update(phase="holding", settled_mono=now, deadline=max(now+5, look["deadline"]))
        elif returning and (error < .3 or now >= look["deadline"]):
            # Home stays unverified: nobody seen for four seconds still goes home.
            self._clear_look()
            return
        elif not returning and now >= look["deadline"]:
            look.update(phase="returning", deadline=now+8)
        else:
            return
        self._steer_look()

    def _helper_line(self, generation, timeout):
        deadline = time.monotonic()+timeout
        child = self._helper
        while self._current(generation) and child is not None:
            if b"\n" in self._helper_buffer:
                line, _, remaining = self._helper_buffer.partition(b"\n")
                self._helper_buffer = bytearray(remaining)
                return json.loads(line)
            remaining_time = deadline-time.monotonic()
            if remaining_time <= 0 or child.poll() is not None:
                break
            readable, _, _ = select.select([child.stdout], [], [], min(.1, remaining_time))
            if not readable:
                continue
            chunk = os.read(child.stdout.fileno(), 4096)
            if not chunk:
                break
            self._helper_buffer.extend(chunk)
            if len(self._helper_buffer) > 4096:
                raise RuntimeError("camera_motor_protocol_error")
        raise RuntimeError("camera_motor_response_unavailable")

    def _gimbal(self, generation, velocity=None, motion=None, zoom_norm=None):
        operation_started = time.monotonic()
        if zoom_norm is not None:
            z = max(1.0, min(2.0, float(zoom_norm)))
            command = f"zoom {z:.4f}\n"
        elif velocity is None:
            command = "get\n"
        else:
            command = "speed " + " ".join(format(float(v), ".4f") for v in velocity) + "\n"
        moving = velocity is not None and any(abs(float(v)) > 1e-6 for v in velocity)
        if moving:
            check = self._config.get("identity_check")
            try:
                identity_valid = callable(check) and check() == self._identity
            except Exception:
                identity_valid = False
            if not identity_valid:
                self._fail(generation, "camera_identity_changed")
                return None
        try:
            with self._lock:
                if not self._current(generation):
                    return None
                if moving:
                    current = self._desired_motion
                    if (self._enrolling() or current is None or motion is None
                            or current["generation"] != generation or current["reason"] != motion["reason"]
                            or current["binding"] != motion["binding"]
                            or time.monotonic()-motion["at"] > self._max_age):
                        return None
                child = self._helper
                child.stdin.write(command.encode("ascii"))
                child.stdin.flush()
                if velocity is not None:
                    self._status["motor_commands"] += 1
            data = self._helper_line(generation, timeout=1)
            pose = (float(data["yaw_motor"]), float(data["pitch_motor"]))
            reported = (float(data["reported_yaw_speed"]), float(data["reported_pitch_speed"]))
            submitted = (float(data["submitted_yaw_speed"]), float(data["submitted_pitch_speed"]))
            feedback_age = float(data["feedback_age_s"])
            if (data.get("ok") is not True or data.get("feedback_valid") is not True
                    or feedback_age > .7 or not all(math.isfinite(v) for v in pose+reported+submitted+(feedback_age,))):
                raise ValueError("unavailable motor feedback")
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            # SIGTERM reaches the helper's independent zero-velocity shutdown path.
            # The previous nonzero speed is never replayed.
            self._fail(generation, "camera_velocity_delivery_uncertain" if velocity is not None else "camera_pose_unavailable")
            return None
        # Power & optical status pushed by the helper's own SDK connection.
        power, power_age = data.get("dev_status"), data.get("status_age_s")
        status_fresh = type(power_age) in (int, float) and 0 <= power_age <= 5
        awake = (power == 1 if type(power) is int and power in (1, 3, 4) and status_fresh else None)
        submitted_zoom = data.get("submitted_zoom")
        zoom_ratio = data.get("zoom_ratio")
        if type(submitted_zoom) in (int, float) and math.isfinite(submitted_zoom) and 1.0 <= submitted_zoom <= 2.0:
            zoom_factor = 1.0 + 3.0 * (float(submitted_zoom) - 1.0)
        elif type(zoom_ratio) is int and 0 <= zoom_ratio <= 100 and status_fresh:
            zoom_factor = 1.0 + 3.0 * (zoom_ratio / 100.0)
        else:
            zoom_factor = self._zoom_factor
        optics = None
        if status_fresh and type(zoom_ratio) is int and zoom_ratio >= 0:
            optics = {
                "zoom_ratio": zoom_ratio,
                "auto_focus": bool(data.get("auto_focus")) if data.get("auto_focus") in (0, 1) else None,
                "face_ae": bool(data.get("face_ae")) if data.get("face_ae") in (0, 1) else None,
                "hdr": bool(data.get("hdr")) if data.get("hdr") in (0, 1) else None,
            }
        with self._lock:
            if not self._current(generation):
                return None
            self._zoom_factor = zoom_factor
            self._status.update(pose={"yaw": round(pose[0],2), "pitch": round(pose[1],2)},
                                reported_speed={"yaw": round(reported[0],3), "pitch": round(reported[1],3)},
                                submitted_speed={"yaw": round(submitted[0],3), "pitch": round(submitted[1],3)},
                                feedback_age_s=round(feedback_age,3), velocity_submitted=velocity is not None,
                                awake=awake, zoom_factor=round(zoom_factor, 2), camera_optics=optics)
            if zoom_norm is None:
                self._status["motor_ms" if velocity is not None else "pose_read_ms"] = round(
                    float(time.monotonic()-operation_started)*1000,1)
            self._velocity = submitted
        return pose

    def _motor_loop(self, generation):
        self._velocity = (0.,0.)
        previous = time.monotonic()
        try:
            while self._current(generation):
                tick = time.monotonic()
                with self._lock:
                    silent = tick-self._last_message > 10
                if silent:
                    # The child reports every analysed frame and its own stalls.
                    self._fail(generation, "camera_inference_unresponsive")
                    return
                with self._motor_lock:
                    feedback = self._gimbal(generation)
                    if feedback is None:
                        return
                    pose = feedback
                    with self._lock:
                        self._advance_look(pose)
                        if self._home_verified and max(abs(home-at) for home,at in zip(self._home,pose)) > 1:
                            # The idle head creeps about two degrees a minute with
                            # zero speed submitted. Having reached home once does
                            # not hold it: let return_home bring it back.
                            self._home_verified = False
                        holding = self._measurement_hold is not None and tick < self._measurement_hold[1]
                        if self._measurement_hold is not None and not holding:
                            self._measurement_hold = None
                        motion = None if holding else self._desired_motion
                        fresh = (motion is not None and motion["generation"] == generation
                                 and time.monotonic()-motion["at"] <= self._max_age
                                 and not self._enrolling())
                    # SDK readbacks can keep returning success with frozen motor
                    # angles. Evaluate actual bounded submissions, never requested
                    # speed (the helper clamps it to zero near physical limits).
                    binding = (motion["reason"], motion["binding"]) if fresh else None
                    progressed = False
                    for axis, (position, speed) in enumerate(zip(pose, self._velocity)):
                        window = self._motion_watch[axis]
                        if not fresh or abs(speed) < 1.5:
                            self._motion_watch[axis] = None
                            continue
                        direction = 1 if speed > 0 else -1
                        if (window is None or window["binding"] != binding
                                or window["direction"] != direction or tick-window["last"] > .45):
                            window = {"binding": binding, "direction": direction,
                                      "position": position, "since": tick, "last": tick}
                            self._motion_watch[axis] = window
                        elif abs(position-window["position"]) >= .2:
                            progressed = True
                            window.update(position=position, since=tick)
                        elif tick-window["since"] >= 5:
                            self._fail(generation, "camera_motor_unresponsive")
                            return
                        window["last"] = tick
                    if progressed:
                        notify = self._config.get("on_motion")
                        if callable(notify):
                            # Queue-only callback: motor ownership stays here.
                            try:
                                notify()
                            except Exception:
                                logging.exception("Camera motion notification failed")
                    wanted = (0.,0.)
                    reason = "optical_measurement_hold" if holding else "stopped_no_fresh_target"
                    cur_zoom = max(1.0, float(self._zoom_factor))
                    desired_zoom = 1.0
                    if fresh and motion["reason"] == "follow":
                        raw_tx, raw_ty = float(motion["center"][0]), float(motion["center"][1])
                        if self._smooth_target is None:
                            self._smooth_target = (raw_tx, raw_ty)
                        else:
                            self._smooth_target = (
                                0.78 * raw_tx + 0.22 * self._smooth_target[0],
                                0.78 * raw_ty + 0.22 * self._smooth_target[1],
                            )
                        ex = self._smooth_target[0] - FRAME_TARGET_X
                        ey = self._smooth_target[1] - FRAME_TARGET_Y
                        if not self._follow_active:
                            if abs(ex) > FOLLOW_START_X or abs(ey) > FOLLOW_START_Y:
                                self._follow_active = True
                        elif abs(ex) < FOLLOW_STOP_X and abs(ey) < FOLLOW_STOP_Y:
                            self._follow_active = False
                        if self._follow_active:
                            # Critically-damped soft-landing curve: gentle gain within 60 px
                            # of center (zero phase-lag overshoot), brisk gain further out.
                            # Scale by 1/zoom_factor so zoomed 4K crop never oscillates.
                            inv_z = 1.0 / cur_zoom
                            def _soft_rate(err, stop, px_per_deg):
                                a = abs(err)
                                if a < stop:
                                    return 0.0
                                near = min(a, 60.0)
                                far = max(0.0, a - 60.0)
                                deg_s = (1.10 * near + 2.20 * far) * inv_z / px_per_deg
                                return math.copysign(deg_s, err)
                            wanted = (-_soft_rate(ex, FOLLOW_STOP_X, 17.18),
                                      _soft_rate(ey, FOLLOW_STOP_Y, 17.78))
                            reason = "continuous_centering"
                        else:
                            wanted = (0., 0.)
                            reason = "centered_deadzone"
                        # Lossless 4K sensor-crop auto-zoom for distant approach & recognition.
                        with self._lock:
                            fbox = self._status.get("face_box") or self._status.get("any_face_box")
                            bbox = self._status.get("body_box")
                            tlabel = self._status.get("target")
                        if isinstance(fbox, list) and len(fbox) == 4 and float(fbox[3]) > 0:
                            raw_fh = float(fbox[3]) / cur_zoom
                            if raw_fh >= 130.0:
                                desired_zoom = 1.0
                            elif raw_fh < 105.0:
                                desired_zoom = min(AUTO_ZOOM_MAX, max(1.0, 145.0 / max(32.0, raw_fh)))
                            else:
                                desired_zoom = cur_zoom
                        elif tlabel == "person_unidentified" and isinstance(bbox, list) and len(bbox) == 4:
                            raw_bh = (float(bbox[3]) - float(bbox[1])) / cur_zoom
                            if raw_bh < 440.0:
                                desired_zoom = min(AUTO_ZOOM_MAX, max(1.35, 540.0 / max(160.0, raw_bh)))
                            else:
                                desired_zoom = 1.0
                        else:
                            desired_zoom = cur_zoom if cur_zoom > 1.05 and tlabel == "owner_track_continuity" else 1.0
                    elif fresh and motion["reason"] == "return_home":
                        self._follow_active = False
                        self._smooth_target = None
                        error = (self._home[0]-pose[0], self._home[1]-pose[1])
                        wanted = tuple(0. if abs(v)<.3 else 1.4*v for v in error)
                        reason = "smooth_return_home"
                        if max(abs(v) for v in error)<.3:
                            with self._lock:
                                if self._desired_motion is motion:
                                    self._home_verified = True
                                    self._desired_motion = None
                                    self._status["motion_reason"] = "holding"
                            wanted = (0.,0.)
                    elif fresh and motion["reason"] == "look":
                        self._follow_active = False
                        self._smooth_target = None
                        # The return_home law, toward the look's goal or origin.
                        wanted = tuple(0. if abs(goal-at)<.3 else 1.4*(goal-at)
                                       for goal,at in zip(motion["binding"],pose))
                        reason = "look_"+motion["phase"]
                    else:
                        self._follow_active = False
                        self._smooth_target = None
                    # Apply smooth rate-limited optical zoom (pure lossless 4K sensor crop <= 2.4x).
                    if (tick - self._last_zoom_cmd) >= AUTO_ZOOM_MIN_INTERVAL_S:
                        z_diff = desired_zoom - cur_zoom
                        if abs(z_diff) >= 0.08 or (desired_zoom <= 1.01 and cur_zoom > 1.03):
                            next_zoom = cur_zoom + max(-0.45, min(0.45, z_diff))
                            if desired_zoom <= 1.01 and next_zoom < 1.06:
                                next_zoom = 1.0
                            next_zoom = max(1.0, min(AUTO_ZOOM_MAX, next_zoom))
                            zoom_norm = 1.0 + (next_zoom - 1.0) / 3.0
                            self._last_zoom_cmd = tick
                            if self._gimbal(generation, zoom_norm=zoom_norm) is None:
                                return
                    dt = min(.3,max(.01,tick-previous))
                    previous = tick
                    if fresh:
                        wanted = (max(-MAX_YAW_SPEED, min(MAX_YAW_SPEED, wanted[0])),
                                  max(-MAX_PITCH_SPEED, min(MAX_PITCH_SPEED, wanted[1])))
                        # Smooth acceleration limit; loss/cancellation stops immediately.
                        step = MOTOR_ACCEL_DEG_S2 * dt
                        velocity = tuple(float(old+max(-step,min(step,new-old))) for old,new in zip(self._velocity,wanted))
                    else:
                        velocity = (0.,0.)
                    with self._lock:
                        self._status["motor_state"] = reason
                        need_speed = any(velocity) or any(self._velocity)
                    if need_speed:
                        if self._gimbal(generation,velocity=velocity,motion=motion if fresh else None) is None:
                            # A target replaced between compute and dispatch is cancelled;
                            # stop it explicitly instead of letting the previous speed persist.
                            if self._current(generation):
                                self._gimbal(generation,velocity=(0.,0.))
                with self._lock:
                    want_child_active = (
                        self._look is not None
                        or (self._desired_motion is not None
                            and self._desired_motion["reason"] in ("return_home", "look"))
                    )
                self._notify_child_active(want_child_active)
                with self._lock:
                    parked = (
                        self._home_verified
                        and self._desired_motion is None
                        and self._look is None
                        and self._measurement_hold is None
                        and not any(self._velocity)
                        and not any(self._motion_watch)
                        and not self._enrolling()
                    )
                    timeout = MOTOR_PARKED_HEARTBEAT_S if parked else max(0.0, MOTOR_ACTIVE_PERIOD_S-(time.monotonic()-tick))
                    if self._current(generation) and timeout > 0:
                        self._motor_wake.wait(timeout)
        except Exception:
            logging.exception("Camera velocity control failed")
            self._fail(generation,"camera_motor_control_error")

    def close(self):
        # Disarm before waiting: no new child or motor action can pass the lock.
        with self._lock:
            self._stop.set()
            self._generation += 1
            helper, vision = self._helper, self._vision
            threads = list(self._threads)
            self._frame_mono = None
            self._observed_mono = None
            self._desired_motion = None
            self._clear_look()
            if self._enrolling():
                self._status["enrollment"] = {"state": "cancelled",
                                              "samples": self._status["enrollment"].get("samples", 0)}
                self._child_enrolling = False
                self._enroll_ack = self._enroll_requests
            self._frame_ready.notify_all()
            self._motor_wake.notify_all()
            if helper is not None and helper.poll() is None:
                try:
                    helper.terminate()
                except ProcessLookupError:
                    pass
            self._shutdown_vision()
        for child, grace in ((helper, 2), (vision, 5)):
            if child is None:
                continue
            try:
                child.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=2)
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join()
        with self._motor_lock:
            with self._lock:
                connection, owned = self._connection, self._socket
                self._helper = self._vision = self._connection = self._socket = None
                self._threads = []
                self._status.update(state="stopped", target="unknown", awake=None)
        if helper is not None:
            for pipe in (helper.stdin, helper.stdout, helper.stderr):
                if pipe is not None:
                    pipe.close()
        for resource in (connection, owned):
            if resource is not None:
                resource.close()


class _Vision:
    """Vision child: one FFmpeg stream, recognition and the latest frames."""

    def __init__(self, config, send):
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._send = send
        self._capture = None
        self._threads = []
        self._timestamp_condition = threading.Condition(self._lock)
        self._frame_cond = threading.Condition(self._lock)
        self._timestamp_pts = {}
        self._timestamp_base = None
        self._timestamp_next = self._timestamp_floor = 0
        self._timestamp_last = None
        self._timestamps_enabled = config.get("native_capture_timestamps") is True
        self._timestamps_invalid = False
        for key, expected in MODEL_HASHES.items():
            if hashlib.sha256(Path(config[key]).read_bytes()).hexdigest() != expected:
                raise ValueError("camera_model_checksum_mismatch")
        cv2.setNumThreads(2)
        self._detector = cv2.FaceDetectorYN.create(
            str(config["detector_model"]), "", (DETECT_WIDTH, DETECT_HEIGHT), YUNET_SCORE_THRESHOLD, .3, 5000,
            cv2.dnn.DNN_BACKEND_OPENCV, cv2.dnn.DNN_TARGET_CPU)
        self._recognizer = cv2.FaceRecognizerSF.create(
            str(config["recognizer_model"]), "", cv2.dnn.DNN_BACKEND_OPENCV,
            cv2.dnn.DNN_TARGET_CPU)
        self._person_detector = self._person_tracker = None
        if config.get("person_model"):
            if hashlib.sha256(Path(config["person_model"]).read_bytes()).hexdigest() != PERSON_HASH:
                raise ValueError("camera_person_model_checksum_mismatch")
            spec = importlib.util.spec_from_file_location("_camera_person_vision", config["person_module"])
            if spec is None or spec.loader is None:
                raise ValueError("camera_person_module_unavailable")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self._person_detector = module.PersonDetector(Path(config["person_model"]))
            self._person_tracker = module.ImageTracker()
        self._templates = self._load_templates(Path(config["template_path"]))
        self._config = config
        self._max_age = min(.75, max(.1, float(config.get("frame_max_age_s", .75))))
        self._latest = None
        self._observed = None
        self._samples = []
        self._enrollment_started = None
        self._enroll_ack = 0
        self._last_sample = 0.
        self._match_times = []
        self._last_match = 0.
        self._owner_confirmed = False
        self._body_id = None
        self._framing_anchor = None
        self._started_mono = time.monotonic()
        self._last_sequence = 0
        self._last_inferred_sequence = 0
        self._external_active = False
        self._motion_ref_gray = None
        self._last_full_infer = 0.0
        self._settled = False
        self._centered_streak = 0
        self._absent_since = None
        self._last_sface_mono = None
        self._last_sface_face = None
        self._last_verified_face = None
        self._last_owner_score = None
        self._last_person_infer = 0.0
        self._cached_bodies = []
        self._prev_had_faces = False
        self._running = False
        self._status = {"enrolled": bool(self._templates), "frames": 0, "inferences": 0,
                        "face_count": 0, "owner_score": None, "target_center": None,
                        "inference_ms": None, "body_count": 0, "body_id": None,
                        "bound_body_id": None, "face_box": None, "any_face_box": None, "body_box": None,
                        "head_pose": None, "framing_anchor": None, "target": "unknown",
                        "enrollment": {"state": "idle", "samples": 0}}

    def _load_templates(self, path):
        if not path.exists():
            return []
        if path.stat().st_size > 128_000 or path.stat().st_mode & 0o077:
            raise ValueError("camera_template_permissions_or_size")
        data = json.loads(path.read_text())
        if data.get("format") != "sface-owner-v1" or data.get("model_sha256") != MODEL_HASHES["recognizer_model"]:
            raise ValueError("camera_template_format_mismatch")
        arrays = [np.asarray(row, dtype=np.float32).reshape(1, -1) for row in data["templates"]]
        if not 1 <= len(arrays) <= 20 or any(x.shape != (1, 128) or not np.isfinite(x).all() for x in arrays):
            raise ValueError("camera_template_invalid")
        return [self._normalize(x) for x in arrays]

    @staticmethod
    def _normalize(feature):
        norm = float(np.linalg.norm(feature))
        if not math.isfinite(norm) or norm < 1e-8:
            raise ValueError("camera_invalid_feature")
        return np.asarray(feature, dtype=np.float32) / norm

    def capture(self, command):
        with self._lock:
            self._started_mono = time.monotonic()
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       stdin=subprocess.DEVNULL, bufsize=0, start_new_session=True,
                                       preexec_fn=_make_bg_vision_preexec(nice_target=5))
            self._capture = process
            self._threads = [
                threading.Thread(target=self._read_frames, args=(process,), name="camera-reader"),
                threading.Thread(target=self._read_errors, args=(process,), name="camera-stderr"),
                threading.Thread(target=self._infer, name="camera-owner-inference"),
            ]

    def run(self):
        # Started only after the owner has its capture reply.
        for thread in self._threads:
            thread.start()

    def _current(self):
        return not self._stop.is_set()

    def _fail(self, reason):
        with self._lock:
            if not self._current():
                return
            self._stop.set()
            self._latest = None
            self._observed = None
            self._frame_cond.notify_all()
            if self._capture is not None and self._capture.poll() is None:
                try:
                    self._capture.terminate()
                except ProcessLookupError:
                    pass
        try:
            self._send({"type": "failed", "error": reason})
        except (OSError, ValueError):
            pass

    def _timestamp_line(self, line):
        # Our graph has framestep -> scale -> showinfo. Never parse
        # paths, SEI payloads or unrelated stderr as timing metadata.
        match = re.match(rb"^\[Parsed_showinfo_[0-9]+ @ [^\]]{1,64}\] (.*)$", line)
        if not match:
            return
        content = match[1]
        with self._timestamp_condition:
            if self._timestamps_invalid:
                return
            base = re.match(rb"config in time_base: ([0-9]{1,10})/([0-9]{1,10}),", content)
            if base:
                value = tuple(map(int, base.groups()))
                if self._timestamp_base is not None or not all(0 < part <= 1_000_000_000 for part in value):
                    self._timestamps_invalid = True  # Reinitialization can reset n.
                else:
                    self._timestamp_base = value
            elif content.startswith(b"n:"):
                frame = re.match(rb"n:\s*([0-9]{1,20})\s+pts:\s*(-?[0-9]{1,20})\s+pts_time:", content)
                if frame is None or self._timestamp_base is None:
                    self._timestamps_invalid = True
                else:
                    index, pts = map(int, frame.groups())
                    numerator, denominator = self._timestamp_base
                    stamp = pts * numerator * 1_000_000_000 // denominator
                    if (index != self._timestamp_next or not 0 < stamp < 2**63
                            or (self._timestamp_last is not None and stamp <= self._timestamp_last)):
                        self._timestamps_invalid = True
                    else:
                        self._timestamp_next += 1
                        self._timestamp_last = stamp
                        if index >= self._timestamp_floor:
                            self._timestamp_pts[index] = stamp
                        if len(self._timestamp_pts) > 32:
                            self._timestamps_invalid = True
            if self._timestamps_invalid:
                self._timestamp_pts.clear()
            self._timestamp_condition.notify_all()

    def _capture_metadata(self, index, receipt_ns):
        if not self._timestamps_enabled:
            return {}
        result = {"capture_mono_ns": None, "capture_timestamp_source": "unavailable",
                  "capture_frame_index": index}
        deadline = time.monotonic() + .010
        with self._timestamp_condition:
            while (index not in self._timestamp_pts and not self._timestamps_invalid
                   and self._current() and self._timestamp_next <= index):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._timestamp_condition.wait(remaining)
            stamp = self._timestamp_pts.pop(index, None)
            self._timestamp_floor = index + 1
        # Default V4L2 PTS may use realtime or monotonic. Do not map epochs or
        # synthesize capture time from receipt. Label only recent monotonic-
        # compatible kernel values; FFmpeg does not expose SOE/EOF flags here.
        if stamp is not None and 0 <= receipt_ns - stamp <= 2_000_000_000:
            result.update(capture_mono_ns=stamp,
                          capture_timestamp_source="v4l2_kernel_pts_monotonic_compatible")
        return result

    def _read_errors(self, process):
        # Drain always; keep neither raw diagnostics nor hardware paths.
        pending = b""
        oversized = False
        try:
            while chunk := process.stderr.read(4096):
                if not self._timestamps_enabled:
                    continue
                for piece in chunk.splitlines(keepends=True):
                    pending += piece
                    if len(pending) > 4096:
                        pending = b""
                        oversized = True
                    if piece.endswith((b"\n", b"\r")):
                        if not oversized:
                            self._timestamp_line(pending.rstrip(b"\r\n"))
                        pending = b""
                        oversized = False
        except (OSError, ValueError):
            pass

    def _read_frames(self, process):
        size = WIDTH * HEIGHT * 3
        # showinfo n is zero-based; public status frame sequence stays one-based.
        index = 0
        try:
            while self._current():
                payload = bytearray(size)
                view = memoryview(payload)
                got = 0
                while got < size:
                    read = process.stdout.readinto(view[got:])
                    if not read:
                        self._fail("camera_capture_ended")
                        return
                    got += read
                image = np.frombuffer(payload, dtype=np.uint8).reshape(HEIGHT, WIDTH, 3)
                now, unix_ns = time.monotonic(), time.time_ns()
                capture_metadata = self._capture_metadata(index, time.monotonic_ns())
                index += 1
                with self._lock:
                    if not self._current():
                        return
                    self._status["frames"] += 1
                    sequence = self._status["frames"]
                    self._latest = (image, unix_ns, now, sequence, capture_metadata)
                    self._running = True
                    self._frame_cond.notify_all()
        except (OSError, ValueError):
            self._fail("camera_capture_error")

    def send_frame(self, request, *, latest=False):
        with self._lock:
            item = None if latest else self._observed
            if item is None or time.monotonic()-item[2] > self._max_age:
                raw = self._latest
                item = None if raw is None else (*raw[:3], {
                    "analyzed": False, "target": "unknown", "cosine": None,
                    "face_box": None, "checked_unix_ns": None, **raw[4]})
            if self._stop.is_set() or item is None or time.monotonic() - item[2] > self._max_age:
                item = None
        if item is None:
            self._send({"type": "frame", "id": request, "pixels": False})
            return
        # Frames are never mutated after publication; send outside the lock.
        self._send({"type": "frame", "id": request, "pixels": True, "unix_ns": item[1],
                    "mono": item[2], "metadata": item[3]}, item[0])

    def _message(self, decision=None):
        """Compact state for the owner; called with the lock held."""
        message = {"type": "analysis", "status": json.loads(json.dumps(self._status)),
                   "running": self._running,
                   "frame_mono": None if self._latest is None else self._latest[2],
                   "enrolling_now": self._enrollment_started is not None,
                   "enroll_ack": self._enroll_ack}
        if decision is not None:
            message["decision"] = decision
        return message

    def set_external_active(self, active):
        with self._lock:
            self._external_active = bool(active)
            if self._external_active:
                self._settled = False
                self._centered_streak = 0
            self._frame_cond.notify_all()

    def begin_enrollment(self):
        with self._lock:
            self._enroll_ack += 1
            if self._current() and self._enrollment_started is None:
                self._samples = []
                self._last_sample = 0.
                self._enrollment_started = time.monotonic()
                self._match_times = []
                self._owner_confirmed = False
                self._body_id = None
                self._framing_anchor = None
                self._observed = None
                self._settled = False
                self._centered_streak = 0
                self._absent_since = None
                self._motion_ref_gray = None
                self._last_sface_mono = None
                self._last_sface_face = None
                self._last_verified_face = None
                self._last_owner_score = None
                self._cached_bodies = []
                self._status["enrollment"] = {"state": "sampling", "samples": 0, "required": 20,
                                              "deadline_s": 40, "last_rejection": None}
                self._frame_cond.notify_all()
            message = self._message()
        self._send(message)

    def _quality_feature(self, image, face, *, enrollment=True):
        x, y, width, height = face[:4]
        margin = 2 if enrollment else -24
        if (min(width, height) < (80 if enrollment else 48)
                or x < margin or y < margin
                or x + width > WIDTH - margin or y + height > HEIGHT - margin):
            return None, "small_or_clipped"
        landmarks = face[4:14].reshape(5, 2)
        if (not np.isfinite(face).all()
                or np.linalg.norm(landmarks[0] - landmarks[1]) < (20 if enrollment else 12)
                or (landmarks[:, 0] < 2).any() or (landmarks[:, 0] > WIDTH - 2).any()
                or (landmarks[:, 1] < 2).any() or (landmarks[:, 1] > HEIGHT - 2).any()):
            return None, "landmarks"
        crop = self._recognizer.alignCrop(image, face)
        if float(cv2.Laplacian(cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var()) < (40 if enrollment else 22):
            return None, "blur"
        return self._normalize(self._recognizer.feature(crop)), None

    def _enroll(self, image, faces, now):
        with self._lock:
            started = self._enrollment_started
        if started is None:
            return
        if now - started >= 45:
            with self._lock:
                self._status["enrollment"].update(state="insufficient_quality", samples=len(self._samples))
                self._samples = []
                self._enrollment_started = None
            return
        rejection = "exactly_one_face_required"
        feature = None
        if len(faces) == 1:
            feature, rejection = self._quality_feature(image, faces[0])
        with self._lock:
            if not self._current() or self._enrollment_started != started:
                return
            if feature is not None and now - self._last_sample < .4:
                rejection = "sample_interval"
            if feature is not None and self._samples:
                similarities = [(feature @ sample.T).item() for sample in self._samples]
                # Require genuine pose diversity (reject near-duplicate static views)
                # while allowing smooth multi-angle sweeps across monitors.
                if max(similarities) >= .965:
                    rejection = "duplicate_view"
                elif max(similarities) < .42 or similarities[0] < .25:
                    rejection = "identity_changed"
            if rejection is not None:
                self._status["enrollment"]["last_rejection"] = rejection
                return
            self._samples.append(feature.copy())
            self._last_sample = now
            self._status["enrollment"].update(samples=len(self._samples), last_rejection=None)
            if len(self._samples) < 20:
                return
            # Save embeddings only. Publication and cancellation share this lock.
            path = Path(self._config["template_path"])
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            data = {"format": "sface-owner-v1", "model_sha256": MODEL_HASHES["recognizer_model"],
                    "templates": [sample.ravel().tolist() for sample in self._samples]}
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                                 prefix=".owner-template-", delete=False) as output:
                    temporary = output.name
                    os.fchmod(output.fileno(), 0o600)
                    json.dump(data, output, separators=(",", ":"))
                    output.flush()
                    os.fsync(output.fileno())
                if not self._current():
                    return
                os.replace(temporary, path)
                temporary = None
                self._templates = list(self._samples)
                self._samples = []
                self._enrollment_started = None
                self._match_times = []
                self._status.update(enrolled=True)
                self._status["enrollment"].update(state="complete", samples=20)
            finally:
                if temporary is not None:
                    Path(temporary).unlink(missing_ok=True)

    @staticmethod
    def _estimate_head_pose(face):
        """Lightweight normalized head yaw/pitch (-1..+1) from YuNet's 5 landmarks."""
        if face is None or len(face) < 14 or not np.isfinite(face[:14]).all():
            return None
        re_x, re_y = float(face[4]), float(face[5])
        le_x, le_y = float(face[6]), float(face[7])
        n_x, n_y = float(face[8]), float(face[9])
        rm_x, rm_y = float(face[10]), float(face[11])
        lm_x, lm_y = float(face[12]), float(face[13])
        iod = math.hypot(le_x - re_x, le_y - re_y)
        if iod < 8.0:
            return None
        eye_mid_x = 0.5 * (re_x + le_x)
        eye_mid_y = 0.5 * (re_y + le_y)
        mouth_mid_y = 0.5 * (rm_y + lm_y)
        em_dist = max(8.0, mouth_mid_y - eye_mid_y)
        yaw = max(-1.0, min(1.0, (n_x - eye_mid_x) / (0.55 * iod)))
        pitch = max(-1.0, min(1.0, ((n_y - eye_mid_y) / em_dist - 0.52) / 0.35))
        return {"yaw": round(yaw, 3), "pitch": round(pitch, 3)}

    @staticmethod
    def _scale_faces(detected):
        """Scale 640x360 YuNet boxes and 5 landmarks back to 1280x720; leave score unchanged."""
        if detected is None or len(detected) == 0:
            return []
        scaled = np.asarray(detected, dtype=np.float32).copy()
        scaled[:, :14] *= DETECT_SCALE
        return list(scaled)

    @staticmethod
    def _motion_detected(gray, ref_gray):
        if ref_gray is None or gray.shape != ref_gray.shape:
            return True
        if "cv2" in globals():
            diff = cv2.absdiff(gray, ref_gray)
        else:
            diff = np.abs(gray.astype(np.int16) - ref_gray.astype(np.int16))
        if float(diff.mean()) >= MOTION_MEAN_THRESHOLD:
            return True
        return float(np.count_nonzero(diff > MOTION_PIXEL_DIFF)) / diff.size >= MOTION_CHANGED_FRACTION

    @staticmethod
    def _face_box_small_movement(face, prev_box, sface_box):
        if prev_box is None or sface_box is None or not np.isfinite(face).all():
            return False
        x, y, width, height = (float(face[0]), float(face[1]), float(face[2]), float(face[3]))
        if min(width, height) < 48 or x < 2 or y < 2 or x + width > WIDTH - 2 or y + height > HEIGHT - 2:
            return False
        cx, cy = x + width / 2.0, y + height / 2.0
        for ref_box, rel_limit, px_limit, ratio_low, ratio_high in (
            (prev_box, 0.35, 60.0, 0.75, 1.33),
            (sface_box, 0.60, 100.0, 0.70, 1.43),
        ):
            rx, ry, rw, rh = (float(ref_box[0]), float(ref_box[1]), float(ref_box[2]), float(ref_box[3]))
            ref_size = max(rw, rh, 1.0)
            dx = abs(cx - (rx + rw / 2.0))
            dy = abs(cy - (ry + rh / 2.0))
            if dx > rel_limit * ref_size or dy > rel_limit * ref_size or math.hypot(dx, dy) > px_limit:
                return False
            w_ratio = width / max(rw, 1.0)
            h_ratio = height / max(rh, 1.0)
            if not (ratio_low <= w_ratio <= ratio_high and ratio_low <= h_ratio <= ratio_high):
                return False
        return True

    def _bodies(self, small_bgr, now):
        if self._person_detector is None:
            return []
        from PIL import Image
        # Existing detector uses 640x480. Letterbox wide 640x360 frame into y=60..420.
        padded = np.zeros((480, 640, 3), dtype=np.uint8)
        padded[60:420] = cv2.cvtColor(small_bgr, cv2.COLOR_BGR2RGB)
        detections, _ = self._person_detector.detect(Image.fromarray(padded))
        tracks = self._person_tracker.update(detections, now)
        return [{**track, "box": [track["box"][0]*2, (track["box"][1]-60)*2,
                                  track["box"][2]*2, (track["box"][3]-60)*2]} for track in tracks
                if track.get("current_detection")]

    @staticmethod
    def _containing_body(face, bodies):
        x, y, width, height = face[:4]
        cx, cy = x + width/2, y + height/2
        candidates = [body for body in bodies if body["box"][0] <= cx <= body["box"][2]
                      and body["box"][1] <= cy <= body["box"][3]]
        return candidates[0] if len(candidates) == 1 else None

    @staticmethod
    def _body_unambiguous(body, bodies):
        if body is None:
            return False
        a = body["box"]
        area = max(1, (a[2]-a[0])*(a[3]-a[1]))
        for other in bodies:
            if other["id"] == body["id"]:
                continue
            b = other["box"]
            intersection = max(0, min(a[2],b[2])-max(a[0],b[0]))*max(0, min(a[3],b[3])-max(a[1],b[1]))
            if intersection/min(area, max(1, (b[2]-b[0])*(b[3]-b[1]))) > .2:
                return False
        return True

    def _infer(self):
        try:
            while self._current():
                with self._lock:
                    def _ready():
                        if not self._current():
                            return True
                        latest = self._latest
                        if latest is None:
                            return False
                        if latest[3] != self._last_sequence:
                            return True
                        return ((self._external_active or self._enrollment_started is not None)
                                and latest[3] != self._last_inferred_sequence)

                    if not _ready():
                        self._frame_cond.wait_for(_ready, timeout=0.25)
                    if not self._current():
                        break
                    tick = time.monotonic()
                    item = self._latest
                    templates = list(self._templates)
                    enrolling = self._enrollment_started is not None
                    external_active = self._external_active
                    has_new = item is not None and (
                        item[3] != self._last_sequence
                        or ((external_active or enrolling) and item[3] != self._last_inferred_sequence)
                    )
                    if item is not None and has_new:
                        item = (item[0].copy(), *item[1:])
                if item is None or tick - item[2] > self._max_age or not has_new:
                    last_frame = self._started_mono if item is None else item[2]
                    if tick - last_frame > (5 if item is None else 3):
                        self._fail("camera_frame_stalled")
                        return
                    continue
                image, _, observed, sequence, capture_metadata = item
                gray = cv2.cvtColor(
                    cv2.resize(image, (MOTION_WIDTH, MOTION_HEIGHT), interpolation=cv2.INTER_AREA),
                    cv2.COLOR_BGR2GRAY,
                )
                motion = self._motion_detected(gray, self._motion_ref_gray)
                skip_infer = (
                    self._settled
                    and not enrolling
                    and not external_active
                    and not motion
                    and self._last_full_infer > 0.0
                    and (observed - self._last_full_infer) < IDLE_INFER_INTERVAL_S
                )
                if skip_infer:
                    self._last_sequence = sequence
                    with self._lock:
                        if not self._current():
                            break
                        heartbeat = self._message()
                    try:
                        self._send(heartbeat)
                    except (OSError, ValueError):
                        return
                    continue
                self._last_sequence = sequence
                self._last_inferred_sequence = sequence
                self._last_full_infer = observed
                self._motion_ref_gray = gray
                if motion:
                    self._settled = False
                    self._centered_streak = 0
                small = cv2.resize(image, (DETECT_WIDTH, DETECT_HEIGHT), interpolation=cv2.INTER_AREA)
                _, detected = self._detector.detect(small)
                faces = self._scale_faces(detected)
                self._enroll(image, faces, observed)
                matches = []
                best = None
                quality_rejections = {}
                if templates and not enrolling:
                    reuse_sface = (
                        self._owner_confirmed
                        and len(faces) == 1
                        and self._last_sface_mono is not None
                        and (observed - self._last_sface_mono) < SFACE_REVERIFY_INTERVAL_S
                        and self._face_box_small_movement(faces[0], self._last_verified_face, self._last_sface_face)
                    )
                    if reuse_sface:
                        matches = [faces[0]]
                        best = self._last_owner_score
                        self._last_verified_face = faces[0][:4].copy()
                    else:
                        for face in faces:
                            feature, rejection = self._quality_feature(image, face, enrollment=False)
                            if feature is None:
                                quality_rejections[rejection] = quality_rejections.get(rejection, 0) + 1
                                continue
                            # Require agreement with multiple exemplars, not one lucky maximum.
                            scores = sorted(((feature @ template.T).item() for template in templates), reverse=True)
                            score = float(np.mean(scores[:min(3, len(scores))]))
                            best = score if best is None else max(best, score)
                            maintaining = (
                                self._owner_confirmed
                                and len(faces) == 1
                                and (
                                    self._body_id is not None
                                    or self._face_box_small_movement(face, self._last_verified_face, self._last_sface_face)
                                )
                            )
                            threshold = SFACE_MAINTAIN_THRESHOLD if maintaining else SFACE_ACQUIRE_THRESHOLD
                            if score >= threshold:
                                matches.append(face)
                        if len(matches) == 1:
                            self._last_sface_mono = observed
                            self._last_sface_face = matches[0][:4].copy()
                            self._last_verified_face = matches[0][:4].copy()
                            self._last_owner_score = best
                        else:
                            self._last_sface_mono = None
                            self._last_sface_face = None
                            self._last_verified_face = None
                            self._last_owner_score = None
                else:
                    self._last_sface_mono = None
                    self._last_sface_face = None
                    self._last_verified_face = None
                    self._last_owner_score = None
                bodies = []
                ran_person_detector = False
                face_dropped = self._prev_had_faces and len(faces) == 0
                self._prev_had_faces = len(faces) > 0
                if self._person_detector is not None and templates and not enrolling:
                    if len(faces) == 0:
                        tracking_body = (
                            self._body_id is not None
                            or bool(self._cached_bodies)
                            or bool(self._person_tracker and self._person_tracker.tracks)
                        )
                        need_person_probe = (
                            face_dropped or motion or tracking_body or self._owner_confirmed
                            or self._absent_since is None or (observed - self._absent_since) < 6.0
                        )
                        interval = PERSON_ACTIVE_INTERVAL_S if tracking_body else PERSON_IDLE_INTERVAL_S
                        if need_person_probe:
                            if face_dropped or (observed - self._last_person_infer) >= interval:
                                self._last_person_infer = observed
                                bodies = self._bodies(small, observed)
                                self._cached_bodies = bodies
                                ran_person_detector = True
                            elif (observed - self._last_person_infer) < 1.5:
                                bodies = self._cached_bodies
                        else:
                            self._cached_bodies = []
                    else:
                        # Refresh body track periodically while a face is visible so
                        # owner_track_continuity and single-person framing stay live on head turns.
                        if len(faces) == 1 or self._owner_confirmed or len(matches) == 1:
                            if (observed - self._last_person_infer) >= PERSON_WITH_FACE_INTERVAL_S:
                                self._last_person_infer = observed
                                bodies = self._bodies(small, observed)
                                self._cached_bodies = bodies
                                ran_person_detector = True
                            elif (observed - self._last_person_infer) < 1.8:
                                bodies = self._cached_bodies
                        else:
                            self._cached_bodies = []
                else:
                    self._cached_bodies = []
                now = time.monotonic()
                if not self._current():
                    break
                # No actuation can use work that outlived its original source frame.
                if now - observed > self._max_age:
                    self._stop.wait(.02)
                    continue
                target = None
                selected_body_id = None
                label = "unknown"
                if not ran_person_detector and not bodies:
                    # PersonDetector was gated off; clear stale body binding
                    # only when no face is actively maintaining identity.
                    if len(matches) != 1:
                        self._body_id = None
                        self._framing_anchor = None
                    body = None
                    bound = False
                else:
                    body = next((b for b in bodies if b["id"] == self._body_id and b["score"] >= .5), None)
                    bound = self._body_unambiguous(body, bodies)
                    if self._body_id is not None and not bound:
                        self._body_id = None
                        self._framing_anchor = None
                        if len(matches) != 1:
                            self._owner_confirmed = False
                            self._match_times = []
                retained = self._owner_confirmed and (bound or (observed - self._last_match <= 1.5))
                if not retained:
                    self._owner_confirmed = False
                if len(matches) == 1:
                    matched_body = self._containing_body(matches[0], bodies)
                    if self._body_id is not None and matched_body is not None and matched_body["id"] != self._body_id:
                        # A different body ID needs its own initial repeated face proof.
                        self._body_id = None
                        self._framing_anchor = None
                        self._owner_confirmed = False
                        self._match_times = []
                        retained = False
                    if self._match_times and observed - self._match_times[-1] > .6:
                        self._match_times = []
                    self._match_times.append(observed)
                    self._match_times = [value for value in self._match_times if observed-value <= 2]
                    if retained or (len(self._match_times) >= 3 and observed-self._match_times[0] >= .8):
                        face = matches[0]
                        body = matched_body
                        if bodies or ran_person_detector:
                            self._body_id = body["id"] if self._body_unambiguous(body, bodies) and body["score"] >= .5 else None
                        selected_body_id = self._body_id
                        self._last_match = observed
                        self._owner_confirmed = True
                        # Always steer directly to the live detected face center (never overwrite
                        # with a slower-refreshing body-box fraction). Save a head-clamped framing
                        # anchor purely as a fallback for frames when no face is visible.
                        target = (float(face[0] + face[2] / 2.0), float(face[1] + face[3] / 2.0))
                        if self._body_id is not None and body is not None:
                            x1,y1,x2,y2 = body["box"]
                            relative = ((target[0]-x1)/max(1,x2-x1), (target[1]-y1)/max(1,y2-y1))
                            if all(math.isfinite(value) for value in relative):
                                fractions = (max(.15,min(.85,float(relative[0]))), max(.05,min(.30,float(relative[1]))))
                                previous = self._framing_anchor
                                if previous is not None and previous[0] == self._body_id:
                                    fractions = tuple(float(.7*old+.3*new) for old,new in zip(previous[1],fractions))
                                self._framing_anchor = (self._body_id, fractions)
                        elif bodies or ran_person_detector:
                            self._framing_anchor = None
                        label = "owner_verified"
                    else:
                        label = "confirming_owner"
                elif len(matches) > 1:
                    self._match_times = []
                    self._body_id = None
                    self._framing_anchor = None
                    self._owner_confirmed = False
                    self._last_sface_mono = None
                    self._last_sface_face = None
                    self._last_verified_face = None
                    self._last_owner_score = None
                    label = "ambiguous"
                else:
                    self._match_times = []
                    # Identity is historical face evidence; continuity is the exact
                    # current unambiguous body track. If YuNet sees a face inside that
                    # bound body (e.g. turned head or clipped top edge), steer straight
                    # to that face so the gimbal re-centers the head instead of diving
                    # into the torso!
                    if bound and self._owner_confirmed:
                        x1,y1,x2,y2 = body["box"]
                        body_faces = [
                            f for f in faces
                            if x1 - 40.0 <= (f[0] + f[2] / 2.0) <= x2 + 40.0
                            and y1 - 80.0 <= (f[1] + f[3] / 2.0) <= y2
                        ]
                        if len(body_faces) == 1:
                            bf = body_faces[0]
                            target = (float(bf[0] + bf[2] / 2.0), float(bf[1] + bf[3] / 2.0))
                        else:
                            anchor = self._framing_anchor
                            fractions = anchor[1] if anchor is not None and anchor[0] == self._body_id else (.5,.22)
                            target = (float(x1+fractions[0]*(x2-x1)), float(y1+min(.28, fractions[1])*(y2-y1)))
                        selected_body_id = self._body_id
                        label = "owner_track_continuity"
                    else:
                        self._body_id = None
                        self._framing_anchor = None
                        self._owner_confirmed = False
                # Person framing and owner identification are separate outcomes.
                # A single repeated anonymous person may bring their face into view.
                if target is None and not enrolling and len(matches) <= 1 and len(bodies) == 1:
                    person = bodies[0]
                    if person["score"] >= .5 and person.get("observations", 0) >= 2:
                        x1,y1,x2,y2 = person["box"]
                        pfaces = [
                            f for f in faces
                            if x1 - 40.0 <= (f[0] + f[2] / 2.0) <= x2 + 40.0
                            and y1 - 80.0 <= (f[1] + f[3] / 2.0) <= y2
                        ]
                        if len(pfaces) == 1:
                            pf = pfaces[0]
                            target = (float(pf[0] + pf[2] / 2.0), float(pf[1] + pf[3] / 2.0))
                        else:
                            target = ((x1+x2)/2, y1+.22*(y2-y1))
                        selected_body_id = person["id"]
                        label = "person_unidentified"
                if target is None and not faces and not bodies and not enrolling and not self._owner_confirmed:
                    if self._absent_since is None:
                        self._absent_since = observed
                    self._centered_streak = 0
                    self._settled = (not external_active and (observed - self._absent_since) >= 6.0)
                else:
                    self._absent_since = None
                    if (label == "owner_verified" and self._owner_confirmed and target is not None
                            and not enrolling and not external_active
                            and abs(target[0] - FRAME_TARGET_X) < FOLLOW_START_X
                            and abs(target[1] - FRAME_TARGET_Y) < FOLLOW_START_Y):
                        self._centered_streak += 1
                        self._settled = self._centered_streak >= 3
                    else:
                        self._centered_streak = 0
                        self._settled = False
                with self._lock:
                    if not self._current():
                        break
                    self._status.update(face_count=len(faces), owner_score=None if best is None else round(best, 3), target=label)
                    self._status.update(target_center=None if target is None else [round(float(v), 1) for v in target],
                                        inference_ms=round((now-tick)*1000, 1), quality_rejections=quality_rejections)
                    self._status.update(body_count=len(bodies), body_id=bodies[0]["id"] if len(bodies)==1 else None,
                                        bound_body_id=self._body_id)
                    owner_face_box = [round(float(v), 1) for v in matches[0][:4]] if len(matches) == 1 else None
                    largest_face = max(faces, key=lambda f: float(f[2]) * float(f[3])) if len(faces) >= 1 else None
                    any_face_box = [round(float(v), 1) for v in largest_face[:4]] if largest_face is not None else None
                    head_pose = self._estimate_head_pose(matches[0] if len(matches) == 1 else largest_face)
                    active_body = (
                        next((b for b in bodies if b["id"] == selected_body_id), None)
                        if selected_body_id is not None else (bodies[0] if len(bodies) == 1 else None)
                    )
                    active_body_box = ([round(float(v), 1) for v in active_body["box"]]
                                       if active_body is not None else None)
                    self._status.update(face_box=owner_face_box, any_face_box=any_face_box,
                                        body_box=active_body_box, head_pose=head_pose)
                    anchor = self._framing_anchor
                    self._status["framing_anchor"] = None if anchor is None else {
                        "body_id": int(anchor[0]), "x_fraction": round(float(anchor[1][0]),4), "y_fraction": round(float(anchor[1][1]),4)}
                    self._status["inferences"] += 1
                    metadata = {**capture_metadata, "analyzed": True, "target": label,
                                "cosine": None if best is None else round(best, 3),
                                "face_box": owner_face_box,
                                "checked_unix_ns": time.time_ns()}
                    metadata["target_center"] = self._status["target_center"]
                    self._observed = (image, item[1], observed, metadata)
                    # The owner applies enrollment, loss and home policy to steer.
                    message = self._message({
                        "observed": observed, "now": now, "enrolling": enrolling,
                        "target": None if target is None else [float(v) for v in target],
                        "binding": None if selected_body_id is None else int(selected_body_id)})
                try:
                    self._send(message)
                except (OSError, ValueError):
                    return  # The owner closed; its EOF drains this child.
        except Exception:
            logging.exception("Camera owner inference failed")
            self._fail("camera_inference_error")

    def close(self):
        with self._lock:
            self._stop.set()
            self._frame_cond.notify_all()
            process, threads = self._capture, list(self._threads)
        if process is not None:
            if process.poll() is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        for thread in threads:
            if thread.ident is not None:
                thread.join()
        if process is not None:
            for pipe in (process.stdout, process.stderr):
                pipe.close()


def _child_main(descriptor):
    """Serve one owner connection; control EOF is the only stop signal needed."""
    logging.basicConfig(format="camera-owner-vision: %(message)s")
    connection = Connection(descriptor)
    send_lock = threading.Lock()

    def send(message, pixels=None):
        with send_lock:
            connection.send_bytes(json.dumps(message, separators=(",", ":")).encode())
            if pixels is not None:
                connection.send_bytes(memoryview(pixels).cast("B"))

    vision = None
    try:
        load = json.loads(connection.recv_bytes(MESSAGE_BYTES))
        try:
            vision = _Vision(load["config"], send)
        except Exception as error:
            send({"type": "error", "kind": type(error).__name__, "error": str(error)[:200]})
            return
        send({"type": "ready", "enrolled": bool(vision._templates)})
        while not vision._stop.is_set():
            if not connection.poll(.2):
                continue
            message = json.loads(connection.recv_bytes(MESSAGE_BYTES))
            operation = message.get("op")
            if operation == "capture":
                try:
                    vision.capture(message["command"])
                except Exception as error:
                    send({"type": "error", "kind": type(error).__name__, "error": str(error)[:200]})
                    return
                send({"type": "capturing"})
                vision.run()
            elif operation == "enroll":
                vision.begin_enrollment()
            elif operation == "active":
                vision.set_external_active(message.get("active") is True)
            elif operation == "frame":
                vision.send_frame(int(message["id"]), latest=message.get("latest") is True)
    except (EOFError, OSError):
        pass
    finally:
        if vision is not None:
            vision.close()
        connection.close()


if __name__ == "__main__":
    _child_main(int(sys.argv[1]))
