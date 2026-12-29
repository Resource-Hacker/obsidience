"""Real-time 3D binaural HRTF + EFX spatial audio engine for WoW /say and /yell.

Uses OpenAL Soft loopback rendering (48 kHz 2ch s16 stereo with native HRTF and
EFX EAXREVERB + per-source direct/send low-pass filtering) driven at 50 Hz
(20 ms / 960 stereo frames per tick) and streamed lazily to PipeWire via
``pw-cat`` on WoW's active audio sink.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import ctypes
import ctypes.util
import json
import math
import os
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from loguru import logger

WOW_SPATIAL_DEFAULT_PORT = 8767
WOW_SPATIAL_MAX_TEXT_CHARS = 1_200
WOW_SPATIAL_MAX_SOURCES = 12
WOW_SPATIAL_OUT_RATE = 48_000
WOW_SPATIAL_IN_RATE = 48_000
WOW_SPATIAL_TICK_SECS = 0.020
WOW_SPATIAL_TICK_FRAMES = 960  # 20 ms at 48 kHz
WOW_SPATIAL_REVERB_TAIL_SECS = 0.90
WOW_SPATIAL_POSE_TAU_SECS = 0.045
WOW_SPATIAL_TELEPORT_YARDS = 50.0
WOW_SPATIAL_METERS_PER_YARD = 0.9144
WOW_SPATIAL_SINK_CACHE_TTL_SECS = 20.0
WOW_SPATIAL_COALESCE_FLUSH_SECS = 0.080

# ---------------------------------------------------------------------------
# OpenAL / ALC / AL_EXT / ALC_SOFT_loopback / ALC_SOFT_HRTF / EFX constants
# (verified against /usr/include/AL/{al,alc,alext,efx}.h on OpenAL Soft 1.25.2)
# ---------------------------------------------------------------------------

ALC_FALSE = 0
ALC_TRUE = 1
ALC_FREQUENCY = 0x1007
ALC_FORMAT_CHANNELS_SOFT = 0x1990
ALC_FORMAT_TYPE_SOFT = 0x1991
ALC_SHORT_SOFT = 0x1402
ALC_STEREO_SOFT = 0x1501
ALC_HRTF_SOFT = 0x1992
ALC_HRTF_STATUS_SOFT = 0x1993
ALC_HRTF_ENABLED_SOFT = 0x0001
ALC_HRTF_REQUIRED_SOFT = 0x0003
ALC_HRTF_HEADPHONES_DETECTED_SOFT = 0x0004
ALC_MAX_AUXILIARY_SENDS = 0x20003

AL_FALSE = 0
AL_TRUE = 1
AL_POSITION = 0x1004
AL_VELOCITY = 0x1006
AL_BUFFER = 0x1009
AL_GAIN = 0x100A
AL_ORIENTATION = 0x100F
AL_SOURCE_STATE = 0x1010
AL_INITIAL = 0x1011
AL_PLAYING = 0x1012
AL_PAUSED = 0x1013
AL_STOPPED = 0x1014
AL_BUFFERS_QUEUED = 0x1015
AL_BUFFERS_PROCESSED = 0x1016
AL_REFERENCE_DISTANCE = 0x1020
AL_ROLLOFF_FACTOR = 0x1021
AL_MAX_DISTANCE = 0x1023
AL_SOURCE_RADIUS = 0x1031
AL_FORMAT_MONO16 = 0x1101
AL_INVERSE_DISTANCE_CLAMPED = 0xD002
AL_VERSION = 0xB002
AL_RENDERER = 0xB003

# EFX constants
AL_METERS_PER_UNIT = 0x20004
AL_DIRECT_FILTER = 0x20005
AL_AUXILIARY_SEND_FILTER = 0x20006
AL_AIR_ABSORPTION_FACTOR = 0x20007
AL_AUXILIARY_SEND_FILTER_GAIN_AUTO = 0x2000B

AL_EFFECT_TYPE = 0x8001
AL_EFFECT_EAXREVERB = 0x8000
AL_EFFECTSLOT_NULL = 0
AL_EFFECTSLOT_EFFECT = 0x0001
AL_EFFECTSLOT_GAIN = 0x0002
AL_EFFECTSLOT_AUXILIARY_SEND_AUTO = 0x0003

AL_FILTER_NULL = 0
AL_FILTER_TYPE = 0x8001
AL_FILTER_LOWPASS = 0x0001
AL_LOWPASS_GAIN = 0x0001
AL_LOWPASS_GAINHF = 0x0002

AL_EAXREVERB_DENSITY = 0x0001
AL_EAXREVERB_DIFFUSION = 0x0002
AL_EAXREVERB_GAIN = 0x0003
AL_EAXREVERB_GAINHF = 0x0004
AL_EAXREVERB_GAINLF = 0x0005
AL_EAXREVERB_DECAY_TIME = 0x0006
AL_EAXREVERB_DECAY_HFRATIO = 0x0007
AL_EAXREVERB_DECAY_LFRATIO = 0x0008
AL_EAXREVERB_REFLECTIONS_GAIN = 0x0009
AL_EAXREVERB_REFLECTIONS_DELAY = 0x000A
AL_EAXREVERB_LATE_REVERB_GAIN = 0x000C
AL_EAXREVERB_LATE_REVERB_DELAY = 0x000D
AL_EAXREVERB_ECHO_TIME = 0x000F
AL_EAXREVERB_ECHO_DEPTH = 0x0010
AL_EAXREVERB_MODULATION_TIME = 0x0011
AL_EAXREVERB_MODULATION_DEPTH = 0x0012
AL_EAXREVERB_AIR_ABSORPTION_GAINHF = 0x0013
AL_EAXREVERB_HFREFERENCE = 0x0014
AL_EAXREVERB_LFREFERENCE = 0x0015
AL_EAXREVERB_ROOM_ROLLOFF_FACTOR = 0x0016
AL_EAXREVERB_DECAY_HFLIMIT = 0x0017


@dataclass(frozen=True)
class _ChannelProfile:
    ref_dist: float
    max_dist: float
    rolloff: float
    air_absorption: float
    source_radius: float
    default_dist: float
    direct_gainhf_near: float
    direct_gainhf_far: float
    reverb_outdoors_near: float
    reverb_outdoors_far: float
    reverb_indoors_near: float
    reverb_indoors_far: float


_CHANNEL_PROFILES: dict[str, _ChannelProfile] = {
    "say": _ChannelProfile(
        ref_dist=3.0,
        max_dist=35.0,
        rolloff=1.0,
        air_absorption=1.0,
        source_radius=0.4,
        default_dist=8.0,
        direct_gainhf_near=1.0,
        direct_gainhf_far=0.38,
        reverb_outdoors_near=0.08,
        reverb_outdoors_far=0.08,
        reverb_indoors_near=0.25,
        reverb_indoors_far=0.25,
    ),
    "yell": _ChannelProfile(
        ref_dist=8.0,
        max_dist=140.0,
        rolloff=0.65,
        air_absorption=2.2,
        source_radius=0.6,
        default_dist=35.0,
        direct_gainhf_near=1.0,
        direct_gainhf_far=0.28,
        reverb_outdoors_near=0.15,
        reverb_outdoors_far=0.55,
        reverb_indoors_near=0.35,
        reverb_indoors_far=0.65,
    ),
}

# Outdoor rolling-plains / subtle valley tail tuned for intelligible speech + distant yell echoes.
_EAX_OUTDOORS: dict[int, float | int] = {
    AL_EAXREVERB_DENSITY: 0.85,
    AL_EAXREVERB_DIFFUSION: 0.45,
    AL_EAXREVERB_GAIN: 0.3162,
    AL_EAXREVERB_GAINHF: 0.28,
    AL_EAXREVERB_GAINLF: 0.6310,
    AL_EAXREVERB_DECAY_TIME: 1.65,
    AL_EAXREVERB_DECAY_HFRATIO: 0.30,
    AL_EAXREVERB_DECAY_LFRATIO: 0.55,
    AL_EAXREVERB_REFLECTIONS_GAIN: 0.24,
    AL_EAXREVERB_REFLECTIONS_DELAY: 0.065,
    AL_EAXREVERB_LATE_REVERB_GAIN: 0.55,
    AL_EAXREVERB_LATE_REVERB_DELAY: 0.045,
    AL_EAXREVERB_ECHO_TIME: 0.19,
    AL_EAXREVERB_ECHO_DEPTH: 0.30,
    AL_EAXREVERB_MODULATION_TIME: 0.25,
    AL_EAXREVERB_MODULATION_DEPTH: 0.0,
    AL_EAXREVERB_AIR_ABSORPTION_GAINHF: 0.9943,
    AL_EAXREVERB_HFREFERENCE: 4399.1,
    AL_EAXREVERB_LFREFERENCE: 242.9,
    AL_EAXREVERB_ROOM_ROLLOFF_FACTOR: 0.0,
    AL_EAXREVERB_DECAY_HFLIMIT: 0,
}

# EFX_REVERB_PRESET_STONEROOM from /usr/include/AL/efx-presets.h.
_EAX_INDOORS: dict[int, float | int] = {
    AL_EAXREVERB_DENSITY: 1.0,
    AL_EAXREVERB_DIFFUSION: 1.0,
    AL_EAXREVERB_GAIN: 0.3162,
    AL_EAXREVERB_GAINHF: 0.7079,
    AL_EAXREVERB_GAINLF: 1.0,
    AL_EAXREVERB_DECAY_TIME: 2.31,
    AL_EAXREVERB_DECAY_HFRATIO: 0.64,
    AL_EAXREVERB_DECAY_LFRATIO: 1.0,
    AL_EAXREVERB_REFLECTIONS_GAIN: 0.4411,
    AL_EAXREVERB_REFLECTIONS_DELAY: 0.012,
    AL_EAXREVERB_LATE_REVERB_GAIN: 1.1003,
    AL_EAXREVERB_LATE_REVERB_DELAY: 0.017,
    AL_EAXREVERB_ECHO_TIME: 0.25,
    AL_EAXREVERB_ECHO_DEPTH: 0.0,
    AL_EAXREVERB_MODULATION_TIME: 0.25,
    AL_EAXREVERB_MODULATION_DEPTH: 0.0,
    AL_EAXREVERB_AIR_ABSORPTION_GAINHF: 0.9943,
    AL_EAXREVERB_HFREFERENCE: 5000.0,
    AL_EAXREVERB_LFREFERENCE: 250.0,
    AL_EAXREVERB_ROOM_ROLLOFF_FACTOR: 0.0,
    AL_EAXREVERB_DECAY_HFLIMIT: 1,
}


def resolve_wow_spatial_port(port: int | None = None) -> int:
    if port is not None:
        return int(port)
    raw = os.environ.get("OBSIDIENCE_WOW_SPATIAL_PORT", "").strip()
    if raw:
        try:
            parsed = int(raw)
            if 0 <= parsed <= 65535:
                return parsed
        except ValueError:
            pass
    return WOW_SPATIAL_DEFAULT_PORT


def _finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _parse_vec3(val: Any) -> tuple[float, float, float] | None:
    if not isinstance(val, (list, tuple)) or len(val) < 3:
        return None
    a = _finite_float(val[0])
    b = _finite_float(val[1])
    c = _finite_float(val[2])
    if a is None or b is None or c is None:
        return None
    return (a, b, c)


def _parse_listener(val: Any) -> tuple[float, float, float, float] | None:
    if not isinstance(val, (list, tuple)) or len(val) < 4:
        return None
    n = _finite_float(val[0])
    w = _finite_float(val[1])
    z = _finite_float(val[2])
    yaw = _finite_float(val[3])
    if n is None or w is None or z is None or yaw is None:
        return None
    return (n, w, z, yaw)


def wow_to_openal(north: float, west: float, z: float) -> tuple[float, float, float]:
    """Convert WoW world (north, west, z) yards to OpenAL right-handed (X, Y, Z)."""
    return (-west, z, -north)


def listener_basis(yaw: float) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    """Return OpenAL (forward, right) unit vectors for WoW yaw (0=North, CCW positive)."""
    s = math.sin(yaw)
    c = math.cos(yaw)
    fwd = (-s, 0.0, -c)
    right = (c, 0.0, -s)
    return fwd, right


def camera_relative_to_world(
    listener_pos: tuple[float, float, float],
    yaw: float,
    az: float,
    el: float,
    dist: float,
    behind: bool,
) -> tuple[float, float, float]:
    """Convert camera-relative (az right-pos, el up-pos, dist, behind) to OpenAL world coords."""
    d = max(0.5, dist)
    cos_el = math.cos(el)
    local_right = cos_el * math.sin(az)
    local_up = math.sin(el)
    local_fwd = cos_el * math.cos(az)
    if behind and local_fwd > 0.0:
        local_fwd = -local_fwd
    fwd, right = listener_basis(yaw)
    lx, ly, lz = listener_pos
    return (
        lx + d * (local_right * right[0] + local_fwd * fwd[0]),
        ly + d * local_up,
        lz + d * (local_right * right[2] + local_fwd * fwd[2]),
    )


def _wrap_angle_delta(target: float, current: float) -> float:
    return ((target - current + math.pi) % (2.0 * math.pi)) - math.pi


class _OpenAL:
    """Explicitly typed ctypes wrapper around libopenal (OpenAL Soft loopback + HRTF + EFX)."""

    def __init__(self) -> None:
        lib_name = ctypes.util.find_library("openal") or "libopenal.so.1"
        lib = ctypes.CDLL(lib_name)
        self.lib = lib

        # ALC core
        self.alcCreateContext = lib.alcCreateContext
        self.alcCreateContext.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        self.alcCreateContext.restype = ctypes.c_void_p

        self.alcMakeContextCurrent = lib.alcMakeContextCurrent
        self.alcMakeContextCurrent.argtypes = [ctypes.c_void_p]
        self.alcMakeContextCurrent.restype = ctypes.c_byte

        self.alcDestroyContext = lib.alcDestroyContext
        self.alcDestroyContext.argtypes = [ctypes.c_void_p]
        self.alcDestroyContext.restype = None

        self.alcCloseDevice = lib.alcCloseDevice
        self.alcCloseDevice.argtypes = [ctypes.c_void_p]
        self.alcCloseDevice.restype = ctypes.c_byte

        self.alcGetError = lib.alcGetError
        self.alcGetError.argtypes = [ctypes.c_void_p]
        self.alcGetError.restype = ctypes.c_int

        self.alcGetIntegerv = lib.alcGetIntegerv
        self.alcGetIntegerv.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int),
        ]
        self.alcGetIntegerv.restype = None

        self.alcIsExtensionPresent = lib.alcIsExtensionPresent
        self.alcIsExtensionPresent.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        self.alcIsExtensionPresent.restype = ctypes.c_byte

        self.alcGetProcAddress = lib.alcGetProcAddress
        self.alcGetProcAddress.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        self.alcGetProcAddress.restype = ctypes.c_void_p

        # AL core
        self.alGetError = lib.alGetError
        self.alGetError.argtypes = []
        self.alGetError.restype = ctypes.c_int

        self.alGetString = lib.alGetString
        self.alGetString.argtypes = [ctypes.c_int]
        self.alGetString.restype = ctypes.c_char_p

        self.alIsExtensionPresent = lib.alIsExtensionPresent
        self.alIsExtensionPresent.argtypes = [ctypes.c_char_p]
        self.alIsExtensionPresent.restype = ctypes.c_byte

        self.alGetProcAddress = lib.alGetProcAddress
        self.alGetProcAddress.argtypes = [ctypes.c_char_p]
        self.alGetProcAddress.restype = ctypes.c_void_p

        self.alDistanceModel = lib.alDistanceModel
        self.alDistanceModel.argtypes = [ctypes.c_int]
        self.alDistanceModel.restype = None

        self.alListenerf = lib.alListenerf
        self.alListenerf.argtypes = [ctypes.c_int, ctypes.c_float]
        self.alListenerf.restype = None

        self.alListener3f = lib.alListener3f
        self.alListener3f.argtypes = [ctypes.c_int, ctypes.c_float, ctypes.c_float, ctypes.c_float]
        self.alListener3f.restype = None

        self.alListenerfv = lib.alListenerfv
        self.alListenerfv.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_float)]
        self.alListenerfv.restype = None

        self.alGenSources = lib.alGenSources
        self.alGenSources.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
        self.alGenSources.restype = None

        self.alDeleteSources = lib.alDeleteSources
        self.alDeleteSources.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
        self.alDeleteSources.restype = None

        self.alSourcef = lib.alSourcef
        self.alSourcef.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.c_float]
        self.alSourcef.restype = None

        self.alSource3f = lib.alSource3f
        self.alSource3f.argtypes = [
            ctypes.c_uint, ctypes.c_int, ctypes.c_float, ctypes.c_float, ctypes.c_float,
        ]
        self.alSource3f.restype = None

        self.alSourcei = lib.alSourcei
        self.alSourcei.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.c_int]
        self.alSourcei.restype = None

        self.alSource3i = lib.alSource3i
        self.alSource3i.argtypes = [
            ctypes.c_uint, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ]
        self.alSource3i.restype = None

        self.alGetSourcei = lib.alGetSourcei
        self.alGetSourcei.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
        self.alGetSourcei.restype = None

        self.alSourcePlay = lib.alSourcePlay
        self.alSourcePlay.argtypes = [ctypes.c_uint]
        self.alSourcePlay.restype = None

        self.alSourceStop = lib.alSourceStop
        self.alSourceStop.argtypes = [ctypes.c_uint]
        self.alSourceStop.restype = None

        self.alSourceQueueBuffers = lib.alSourceQueueBuffers
        self.alSourceQueueBuffers.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
        self.alSourceQueueBuffers.restype = None

        self.alSourceUnqueueBuffers = lib.alSourceUnqueueBuffers
        self.alSourceUnqueueBuffers.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
        self.alSourceUnqueueBuffers.restype = None

        self.alGenBuffers = lib.alGenBuffers
        self.alGenBuffers.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
        self.alGenBuffers.restype = None

        self.alDeleteBuffers = lib.alDeleteBuffers
        self.alDeleteBuffers.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
        self.alDeleteBuffers.restype = None

        self.alBufferData = lib.alBufferData
        self.alBufferData.argtypes = [
            ctypes.c_uint, ctypes.c_int, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
        ]
        self.alBufferData.restype = None

        # ALC_SOFT_loopback functions
        self.alcLoopbackOpenDeviceSOFT = self._alc_proc(
            None, b"alcLoopbackOpenDeviceSOFT",
            ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_char_p),
        )
        self.alcIsRenderFormatSupportedSOFT = self._alc_proc(
            None, b"alcIsRenderFormatSupportedSOFT",
            ctypes.CFUNCTYPE(ctypes.c_byte, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int),
        )
        self.alcRenderSamplesSOFT = self._alc_proc(
            None, b"alcRenderSamplesSOFT",
            ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int),
        )

        # EFX functions (resolved once context is current)
        self.alGenEffects: Any = None
        self.alDeleteEffects: Any = None
        self.alEffecti: Any = None
        self.alEffectf: Any = None
        self.alGenFilters: Any = None
        self.alDeleteFilters: Any = None
        self.alFilteri: Any = None
        self.alFilterf: Any = None
        self.alGenAuxiliaryEffectSlots: Any = None
        self.alDeleteAuxiliaryEffectSlots: Any = None
        self.alAuxiliaryEffectSloti: Any = None
        self.alAuxiliaryEffectSlotf: Any = None

    def _alc_proc(self, device: int | None, name: bytes, ctype: Any) -> Any:
        ptr = self.alcGetProcAddress(device, name)
        if not ptr:
            raise RuntimeError(f"OpenAL missing ALC proc {name.decode('ascii')}")
        return ctype(ptr)

    def _al_proc(self, name: bytes, ctype: Any) -> Any:
        ptr = self.alGetProcAddress(name)
        if not ptr:
            return None
        return ctype(ptr)

    def load_efx(self) -> bool:
        procs = {
            "alGenEffects": ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.POINTER(ctypes.c_uint)),
            "alDeleteEffects": ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.POINTER(ctypes.c_uint)),
            "alEffecti": ctypes.CFUNCTYPE(None, ctypes.c_uint, ctypes.c_int, ctypes.c_int),
            "alEffectf": ctypes.CFUNCTYPE(None, ctypes.c_uint, ctypes.c_int, ctypes.c_float),
            "alGenFilters": ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.POINTER(ctypes.c_uint)),
            "alDeleteFilters": ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.POINTER(ctypes.c_uint)),
            "alFilteri": ctypes.CFUNCTYPE(None, ctypes.c_uint, ctypes.c_int, ctypes.c_int),
            "alFilterf": ctypes.CFUNCTYPE(None, ctypes.c_uint, ctypes.c_int, ctypes.c_float),
            "alGenAuxiliaryEffectSlots": ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.POINTER(ctypes.c_uint)),
            "alDeleteAuxiliaryEffectSlots": ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.POINTER(ctypes.c_uint)),
            "alAuxiliaryEffectSloti": ctypes.CFUNCTYPE(None, ctypes.c_uint, ctypes.c_int, ctypes.c_int),
            "alAuxiliaryEffectSlotf": ctypes.CFUNCTYPE(None, ctypes.c_uint, ctypes.c_int, ctypes.c_float),
        }
        resolved: dict[str, Any] = {}
        for name, ctype in procs.items():
            fn = self._al_proc(name.encode("ascii"), ctype)
            if fn is None:
                return False
            resolved[name] = fn
        for name, fn in resolved.items():
            setattr(self, name, fn)
        return True


class _SpatialSource:
    """State for one active concurrent 3D spatialized voice source."""

    __slots__ = (
        "utt_id",
        "channel",
        "profile",
        "vol",
        "speaker",
        "created_at",
        "tier",
        "fallback_dist",
        "cur_pos",
        "tgt_pos",
        "al_source",
        "al_direct_filter",
        "al_send_filter",
        "last_direct_gainhf",
        "last_send_gain",
        "last_send_gainhf",
        "pending_pcm",
        "queued_buffers",
        "synthesis_done",
        "started_playing",
        "cancelled",
        "halt",
        "synth_task",
    )

    def __init__(
        self,
        *,
        utt_id: str,
        channel: str,
        profile: _ChannelProfile,
        vol: float,
        speaker: str,
        tier: int,
        fallback_dist: float,
        pos: tuple[float, float, float],
        al_source: int,
        al_direct_filter: int,
        al_send_filter: int,
    ) -> None:
        self.utt_id = utt_id
        self.channel = channel
        self.profile = profile
        self.vol = vol
        self.speaker = speaker
        self.created_at = time.monotonic()
        self.tier = tier
        self.fallback_dist = fallback_dist
        self.cur_pos: list[float] = [pos[0], pos[1], pos[2]]
        self.tgt_pos: list[float] = [pos[0], pos[1], pos[2]]
        self.al_source = al_source
        self.al_direct_filter = al_direct_filter
        self.al_send_filter = al_send_filter
        self.last_direct_gainhf = -1.0
        self.last_send_gain = -1.0
        self.last_send_gainhf = -1.0
        self.pending_pcm: collections.deque[bytes] = collections.deque()
        self.queued_buffers: set[int] = set()
        self.synthesis_done = False
        self.started_playing = False
        self.cancelled = threading.Event()
        self.halt = threading.Event()
        self.synth_task: asyncio.Task[Any] | None = None


class SpatialMixer:
    """Thread-safe OpenAL Soft loopback HRTF + EFX 3D audio mixer.

    Accepts 24 kHz mono s16le PCM chunks per concurrent utterance, smoothly
    interpolates listener and source poses at 50 Hz, and renders 48 kHz stereo
    s16le binaural frames on demand via ``render_frames()``.
    """

    def __init__(self, *, sample_rate: int = WOW_SPATIAL_OUT_RATE) -> None:
        self._lock = threading.RLock()
        self._sample_rate = int(sample_rate)
        self._al = _OpenAL()
        self._device: int | None = None
        self._ctx: int | None = None
        self._hrtf_status = 0
        self._efx = False
        self._has_source_radius = False
        self._aux_slot = 0
        self._outdoor_effect = 0
        self._indoor_effect = 0
        self._indoors = False
        self._version = ""
        self._closed = False

        # Listener state in OpenAL coordinates + WoW yaw (radians, 0=North, CCW+)
        self._listener_initialized = False
        self._cur_listener_pos: list[float] = [0.0, 0.0, 0.0]
        self._tgt_listener_pos: list[float] = [0.0, 0.0, 0.0]
        self._cur_yaw = 0.0
        self._tgt_yaw = 0.0

        self._sources: dict[str, _SpatialSource] = {}
        self._render_buf = (ctypes.c_int16 * (WOW_SPATIAL_TICK_FRAMES * 2))()
        self._init_openal()

    def _init_openal(self) -> None:
        al = self._al
        dev = al.alcLoopbackOpenDeviceSOFT(None)
        if not dev:
            raise RuntimeError("alcLoopbackOpenDeviceSOFT returned NULL")
        self._device = dev

        try:
            if not al.alcIsRenderFormatSupportedSOFT(
                dev, self._sample_rate, ALC_STEREO_SOFT, ALC_SHORT_SOFT,
            ):
                raise RuntimeError(
                    f"OpenAL loopback format unsupported: {self._sample_rate} Hz stereo s16",
                )

            attrs = (ctypes.c_int * 11)(
                ALC_FREQUENCY, self._sample_rate,
                ALC_FORMAT_CHANNELS_SOFT, ALC_STEREO_SOFT,
                ALC_FORMAT_TYPE_SOFT, ALC_SHORT_SOFT,
                ALC_HRTF_SOFT, ALC_TRUE,
                ALC_MAX_AUXILIARY_SENDS, 2,
                0,
            )
            ctx = al.alcCreateContext(dev, attrs)
            if not ctx:
                raise RuntimeError("alcCreateContext returned NULL")
            self._ctx = ctx

            if not al.alcMakeContextCurrent(ctx):
                raise RuntimeError("alcMakeContextCurrent failed")

            hrtf_status = ctypes.c_int(0)
            al.alcGetIntegerv(dev, ALC_HRTF_STATUS_SOFT, 1, ctypes.byref(hrtf_status))
            self._hrtf_status = int(hrtf_status.value)

            raw_ver = al.alGetString(AL_VERSION)
            self._version = raw_ver.decode("utf-8", errors="replace") if raw_ver else ""
            self._has_source_radius = bool(al.alIsExtensionPresent(b"AL_EXT_SOURCE_RADIUS"))

            al.alDistanceModel(AL_INVERSE_DISTANCE_CLAMPED)
            al.alListenerf(AL_GAIN, 1.0)
            self._apply_listener_al()

            if al.alcIsExtensionPresent(dev, b"ALC_EXT_EFX") and al.load_efx():
                self._init_efx()
        except Exception:
            self.close()
            raise

    def _apply_eax_preset(self, effect_id: int, preset: dict[int, float | int]) -> None:
        al = self._al
        al.alEffecti(effect_id, AL_EFFECT_TYPE, AL_EFFECT_EAXREVERB)
        for param, val in preset.items():
            if param == AL_EAXREVERB_DECAY_HFLIMIT:
                al.alEffecti(effect_id, param, int(val))
            else:
                al.alEffectf(effect_id, param, float(val))

    def _init_efx(self) -> None:
        al = self._al
        al.alGetError()
        al.alListenerf(AL_METERS_PER_UNIT, WOW_SPATIAL_METERS_PER_YARD)

        slot = ctypes.c_uint(0)
        al.alGenAuxiliaryEffectSlots(1, ctypes.byref(slot))
        effects = (ctypes.c_uint * 2)()
        al.alGenEffects(2, effects)
        if not slot.value or not effects[0] or not effects[1]:
            if slot.value:
                al.alDeleteAuxiliaryEffectSlots(1, ctypes.byref(slot))
            if effects[0] or effects[1]:
                al.alDeleteEffects(2, effects)
            return

        self._aux_slot = int(slot.value)
        self._outdoor_effect = int(effects[0])
        self._indoor_effect = int(effects[1])
        self._apply_eax_preset(self._outdoor_effect, _EAX_OUTDOORS)
        self._apply_eax_preset(self._indoor_effect, _EAX_INDOORS)
        al.alAuxiliaryEffectSloti(self._aux_slot, AL_EFFECTSLOT_AUXILIARY_SEND_AUTO, AL_TRUE)
        al.alAuxiliaryEffectSlotf(self._aux_slot, AL_EFFECTSLOT_GAIN, 1.0)
        al.alAuxiliaryEffectSloti(self._aux_slot, AL_EFFECTSLOT_EFFECT, self._outdoor_effect)
        self._efx = (al.alGetError() == 0)

    def _apply_listener_al(self) -> None:
        al = self._al
        lx, ly, lz = self._cur_listener_pos
        fwd, _ = listener_basis(self._cur_yaw)
        al.alListener3f(AL_POSITION, lx, ly, lz)
        al.alListener3f(AL_VELOCITY, 0.0, 0.0, 0.0)
        orient = (ctypes.c_float * 6)(fwd[0], fwd[1], fwd[2], 0.0, 1.0, 0.0)
        al.alListenerfv(AL_ORIENTATION, orient)

    def _apply_source_acoustics_al(self, src: _SpatialSource, *, force: bool = False) -> None:
        al = self._al
        sx, sy, sz = src.cur_pos
        al.alSource3f(src.al_source, AL_POSITION, sx, sy, sz)

        if not self._efx:
            return

        lx, ly, lz = self._cur_listener_pos
        dx, dy, dz = sx - lx, sy - ly, sz - lz
        dist = math.sqrt(dx * dx + dy * dy + dz * dz)
        prof = src.profile
        span = max(0.001, prof.max_dist - prof.ref_dist)
        t = min(1.0, max(0.0, (dist - prof.ref_dist) / span))

        # Distance HF rolloff + subtle rear-hemisphere pinna softening.
        direct_gainhf = prof.direct_gainhf_near + (prof.direct_gainhf_far - prof.direct_gainhf_near) * t
        if dist > 0.05:
            fwd, _ = listener_basis(self._cur_yaw)
            front_dot = (dx * fwd[0] + dz * fwd[2]) / dist
            if front_dot < 0.0:
                direct_gainhf *= (1.0 + 0.18 * front_dot)
        direct_gainhf = min(1.0, max(0.15, direct_gainhf))

        # Reverb send gain: flat light send for /say, distance-scaled for /yell so
        # distant yells carry an open-air valley echo across Durotar/Barrens.
        if self._indoors:
            base_send = prof.reverb_indoors_near + (prof.reverb_indoors_far - prof.reverb_indoors_near) * t
        else:
            base_send = prof.reverb_outdoors_near + (prof.reverb_outdoors_far - prof.reverb_outdoors_near) * t
        # Gentle diffuse field attenuation (much slower than direct 1/r rolloff).
        wet_atten = 1.0 / (1.0 + 0.012 * max(0.0, dist - prof.ref_dist))
        send_gain = min(1.0, max(0.0, base_send * wet_atten))
        send_gainhf = min(1.0, max(0.35, 0.92 - 0.35 * t))

        if src.al_direct_filter and (force or abs(direct_gainhf - src.last_direct_gainhf) >= 0.008):
            al.alFilterf(src.al_direct_filter, AL_LOWPASS_GAIN, 1.0)
            al.alFilterf(src.al_direct_filter, AL_LOWPASS_GAINHF, direct_gainhf)
            al.alSourcei(src.al_source, AL_DIRECT_FILTER, src.al_direct_filter)
            src.last_direct_gainhf = direct_gainhf

        if (
            src.al_send_filter
            and self._aux_slot
            and (
                force
                or abs(send_gain - src.last_send_gain) >= 0.006
                or abs(send_gainhf - src.last_send_gainhf) >= 0.01
            )
        ):
            al.alFilterf(src.al_send_filter, AL_LOWPASS_GAIN, send_gain)
            al.alFilterf(src.al_send_filter, AL_LOWPASS_GAINHF, send_gainhf)
            al.alSource3i(src.al_source, AL_AUXILIARY_SEND_FILTER, self._aux_slot, 0, src.al_send_filter)
            src.last_send_gain = send_gain
            src.last_send_gainhf = send_gainhf

    def _destroy_source_locked(self, src: _SpatialSource) -> None:
        src.cancelled.set()
        src.halt.set()
        src.pending_pcm.clear()
        if self._closed:
            return
        al = self._al
        if src.al_source:
            al.alSourceStop(src.al_source)
            al.alSourcei(src.al_source, AL_BUFFER, 0)
            if self._efx:
                al.alSourcei(src.al_source, AL_DIRECT_FILTER, AL_FILTER_NULL)
                al.alSource3i(
                    src.al_source, AL_AUXILIARY_SEND_FILTER,
                    AL_EFFECTSLOT_NULL, 0, AL_FILTER_NULL,
                )
            sid = ctypes.c_uint(src.al_source)
            al.alDeleteSources(1, ctypes.byref(sid))
            src.al_source = 0
        if src.queued_buffers:
            buf_arr = (ctypes.c_uint * len(src.queued_buffers))(*src.queued_buffers)
            al.alDeleteBuffers(len(src.queued_buffers), buf_arr)
            src.queued_buffers.clear()
        if self._efx:
            for attr in ("al_direct_filter", "al_send_filter"):
                fid = getattr(src, attr)
                if fid:
                    cfid = ctypes.c_uint(fid)
                    al.alDeleteFilters(1, ctypes.byref(cfid))
                    setattr(src, attr, 0)

    def _set_indoors_locked(self, indoors: bool) -> None:
        flag = bool(indoors)
        if flag == self._indoors:
            return
        self._indoors = flag
        if self._efx and self._aux_slot and not self._closed:
            effect = self._indoor_effect if flag else self._outdoor_effect
            self._al.alAuxiliaryEffectSloti(self._aux_slot, AL_EFFECTSLOT_EFFECT, effect)
            for src in self._sources.values():
                self._apply_source_acoustics_al(src, force=True)

    def _update_listener_locked(self, listener: tuple[float, float, float, float]) -> None:
        north, west, z, yaw = listener
        ox, oy, oz = wow_to_openal(north, west, z)
        if not self._listener_initialized:
            self._cur_listener_pos = [ox, oy, oz]
            self._tgt_listener_pos = [ox, oy, oz]
            self._cur_yaw = yaw
            self._tgt_yaw = yaw
            self._listener_initialized = True
            self._apply_listener_al()
            return

        dx = ox - self._cur_listener_pos[0]
        dy = oy - self._cur_listener_pos[1]
        dz = oz - self._cur_listener_pos[2]
        if (dx * dx + dy * dy + dz * dz) > (WOW_SPATIAL_TELEPORT_YARDS ** 2):
            # Snap immediately on teleport / zoning rather than gliding across the map.
            self._cur_listener_pos = [ox, oy, oz]
            self._cur_yaw = yaw
            self._tgt_listener_pos = [ox, oy, oz]
            self._tgt_yaw = yaw
            self._apply_listener_al()
        else:
            self._tgt_listener_pos = [ox, oy, oz]
            self._tgt_yaw = yaw

    def _resolve_source_pos_locked(
        self,
        *,
        profile: _ChannelProfile,
        pos: tuple[float, float, float] | None,
        az: float | None,
        el: float | None,
        dist: float | None,
        behind: bool,
    ) -> tuple[int, float, tuple[float, float, float]]:
        # Use target listener pose so anchors arriving in the same packet match that frame.
        lpos = (self._tgt_listener_pos[0], self._tgt_listener_pos[1], self._tgt_listener_pos[2])
        lyaw = self._tgt_yaw

        if pos is not None:
            return 1, profile.default_dist, wow_to_openal(pos[0], pos[1], pos[2])
        if az is not None:
            d = max(0.5, dist) if dist is not None else profile.default_dist
            e = el if el is not None else 0.0
            return 2, d, camera_relative_to_world(lpos, lyaw, az, e, d, behind)
        fallback_dist = max(0.5, dist) if dist is not None else profile.default_dist
        return 3, fallback_dist, camera_relative_to_world(lpos, lyaw, 0.0, 0.0, fallback_dist, behind)

    @property
    def hrtf_status(self) -> int:
        return self._hrtf_status

    @property
    def hrtf_enabled(self) -> bool:
        return self._hrtf_status in (
            ALC_HRTF_ENABLED_SOFT,
            ALC_HRTF_REQUIRED_SOFT,
            ALC_HRTF_HEADPHONES_DETECTED_SOFT,
        )

    @property
    def efx(self) -> bool:
        return self._efx

    @property
    def indoors(self) -> bool:
        return self._indoors

    @property
    def version(self) -> str:
        return self._version

    @property
    def active_source_count(self) -> int:
        with self._lock:
            return len(self._sources)

    def has_pending_or_playing_audio(self) -> bool:
        with self._lock:
            for src in self._sources.values():
                if src.pending_pcm or src.queued_buffers:
                    return True
            return False

    def create_source(
        self,
        *,
        utt_id: str,
        channel: str = "say",
        vol: float = 1.0,
        speaker: str = "",
        indoors: bool | None = None,
        listener: tuple[float, float, float, float] | None = None,
        pos: tuple[float, float, float] | None = None,
        az: float | None = None,
        el: float | None = None,
        dist: float | None = None,
        behind: bool = False,
    ) -> _SpatialSource:
        with self._lock:
            if self._closed:
                raise RuntimeError("SpatialMixer is closed")
            if listener is not None:
                self._update_listener_locked(listener)
            if indoors is not None:
                self._set_indoors_locked(indoors)

            old = self._sources.pop(utt_id, None)
            if old is not None:
                self._destroy_source_locked(old)
                if old.synth_task is not None and not old.synth_task.done():
                    old.synth_task.cancel()

            while len(self._sources) >= WOW_SPATIAL_MAX_SOURCES:
                oldest_id = next(iter(self._sources))
                victim = self._sources.pop(oldest_id)
                self._destroy_source_locked(victim)
                if victim.synth_task is not None and not victim.synth_task.done():
                    victim.synth_task.cancel()

            chan = "yell" if str(channel).casefold() == "yell" else "say"
            prof = _CHANNEL_PROFILES[chan]
            clamped_vol = min(1.0, max(0.0, float(vol)))
            tier, fallback_dist, world_pos = self._resolve_source_pos_locked(
                profile=prof, pos=pos, az=az, el=el, dist=dist, behind=behind,
            )

            al = self._al
            sid = ctypes.c_uint(0)
            al.alGenSources(1, ctypes.byref(sid))
            if not sid.value:
                raise RuntimeError("alGenSources failed")
            al_source = int(sid.value)

            al.alSourcef(al_source, AL_GAIN, clamped_vol)
            al.alSourcef(al_source, AL_REFERENCE_DISTANCE, prof.ref_dist)
            al.alSourcef(al_source, AL_MAX_DISTANCE, prof.max_dist)
            al.alSourcef(al_source, AL_ROLLOFF_FACTOR, prof.rolloff)
            al.alSource3f(al_source, AL_VELOCITY, 0.0, 0.0, 0.0)
            if self._has_source_radius:
                al.alSourcef(al_source, AL_SOURCE_RADIUS, prof.source_radius)

            al_direct_filter = 0
            al_send_filter = 0
            if self._efx:
                al.alSourcef(al_source, AL_AIR_ABSORPTION_FACTOR, prof.air_absorption)
                al.alSourcei(al_source, AL_AUXILIARY_SEND_FILTER_GAIN_AUTO, AL_FALSE)
                fids = (ctypes.c_uint * 2)()
                al.alGenFilters(2, fids)
                if fids[0]:
                    al_direct_filter = int(fids[0])
                    al.alFilteri(al_direct_filter, AL_FILTER_TYPE, AL_FILTER_LOWPASS)
                if fids[1]:
                    al_send_filter = int(fids[1])
                    al.alFilteri(al_send_filter, AL_FILTER_TYPE, AL_FILTER_LOWPASS)

            src = _SpatialSource(
                utt_id=utt_id,
                channel=chan,
                profile=prof,
                vol=clamped_vol,
                speaker=speaker,
                tier=tier,
                fallback_dist=fallback_dist,
                pos=world_pos,
                al_source=al_source,
                al_direct_filter=al_direct_filter,
                al_send_filter=al_send_filter,
            )
            self._apply_source_acoustics_al(src, force=True)
            self._sources[utt_id] = src
            return src

    def enqueue_pcm(self, utt_id: str, pcm_24k_mono: bytes) -> bool:
        if not pcm_24k_mono:
            return False
        aligned = len(pcm_24k_mono) & ~1
        if aligned <= 0:
            return False
        chunk = pcm_24k_mono[:aligned] if aligned != len(pcm_24k_mono) else pcm_24k_mono
        with self._lock:
            src = self._sources.get(utt_id)
            if src is None or src.cancelled.is_set() or self._closed:
                return False
            src.pending_pcm.append(chunk)
            return True

    def mark_synthesis_done(self, utt_id: str) -> None:
        with self._lock:
            src = self._sources.get(utt_id)
            if src is None:
                return
            src.synthesis_done = True
            if not src.pending_pcm and not src.queued_buffers and not src.started_playing:
                self._sources.pop(utt_id, None)
                self._destroy_source_locked(src)

    def update_pose(
        self,
        *,
        listener: tuple[float, float, float, float] | None = None,
        indoors: bool | None = None,
        sources: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        with self._lock:
            if self._closed:
                return
            if listener is not None:
                self._update_listener_locked(listener)
            if indoors is not None:
                self._set_indoors_locked(indoors)

            if isinstance(sources, dict):
                for utt_id, sdata in sources.items():
                    src = self._sources.get(str(utt_id))
                    if src is None or not isinstance(sdata, dict):
                        continue
                    pos = _parse_vec3(sdata.get("pos"))
                    az = _finite_float(sdata.get("az"))
                    el = _finite_float(sdata.get("el"))
                    dist = _finite_float(sdata.get("dist"))
                    behind = bool(sdata.get("behind", False))
                    if pos is not None:
                        src.tier = 1
                        ox, oy, oz = wow_to_openal(pos[0], pos[1], pos[2])
                        src.tgt_pos = [ox, oy, oz]
                    elif az is not None:
                        src.tier = 2
                        d = max(0.5, dist) if dist is not None else src.fallback_dist
                        e = el if el is not None else 0.0
                        lpos = (
                            self._tgt_listener_pos[0],
                            self._tgt_listener_pos[1],
                            self._tgt_listener_pos[2],
                        )
                        wx, wy, wz = camera_relative_to_world(lpos, self._tgt_yaw, az, e, d, behind)
                        src.tgt_pos = [wx, wy, wz]
                    elif dist is not None and src.tier == 3:
                        src.fallback_dist = max(0.5, dist)

            # Non-localized Tier 3 fallbacks stay gently centered ahead of listener.
            lpos = (self._tgt_listener_pos[0], self._tgt_listener_pos[1], self._tgt_listener_pos[2])
            for src in self._sources.values():
                if src.tier == 3:
                    wx, wy, wz = camera_relative_to_world(
                        lpos, self._tgt_yaw, 0.0, 0.0, src.fallback_dist, False,
                    )
                    src.tgt_pos = [wx, wy, wz]

    def stop_source(self, utt_id: str | None = None) -> list[_SpatialSource]:
        """Stop one source (by id) or all sources (if id is None/empty/'*')."""
        with self._lock:
            removed: list[_SpatialSource] = []
            if not utt_id or utt_id == "*":
                for src in list(self._sources.values()):
                    self._destroy_source_locked(src)
                    removed.append(src)
                self._sources.clear()
                # Reset EAX delay lines on full stop so old reverb cannot bleed over Squancher.
                if self._efx and self._aux_slot and not self._closed:
                    self._al.alAuxiliaryEffectSloti(self._aux_slot, AL_EFFECTSLOT_EFFECT, AL_EFFECTSLOT_NULL)
                    effect = self._indoor_effect if self._indoors else self._outdoor_effect
                    self._al.alAuxiliaryEffectSloti(self._aux_slot, AL_EFFECTSLOT_EFFECT, effect)
                return removed

            src = self._sources.pop(utt_id, None)
            if src is not None:
                self._destroy_source_locked(src)
                removed.append(src)
            return removed

    def skip_oldest(self) -> list[_SpatialSource]:
        with self._lock:
            if not self._sources:
                return []
            oldest_id = min(self._sources, key=lambda key: self._sources[key].created_at)
            src = self._sources.pop(oldest_id)
            self._destroy_source_locked(src)
            return [src]

    def render_frames(self, num_frames: int = WOW_SPATIAL_TICK_FRAMES) -> tuple[bytes, int]:
        """Advance smooth pose interpolation, feed OpenAL queues, and render stereo s16 PCM.

        Returns ``(stereo_s16_bytes, active_playing_sources)``.
        """
        with self._lock:
            if self._closed or not self._device:
                return b"", 0

            dt = num_frames / float(self._sample_rate)
            alpha = 1.0 - math.exp(-dt / WOW_SPATIAL_POSE_TAU_SECS)

            # Smoothly interpolate listener position and wrapped heading.
            for i in range(3):
                self._cur_listener_pos[i] += (self._tgt_listener_pos[i] - self._cur_listener_pos[i]) * alpha
            self._cur_yaw += _wrap_angle_delta(self._tgt_yaw, self._cur_yaw) * alpha
            self._apply_listener_al()

            al = self._al
            finished_ids: list[str] = []
            playing_count = 0

            for utt_id, src in self._sources.items():
                # 1. Reclaim processed OpenAL buffers.
                processed = ctypes.c_int(0)
                al.alGetSourcei(src.al_source, AL_BUFFERS_PROCESSED, ctypes.byref(processed))
                if processed.value > 0:
                    unq = (ctypes.c_uint * processed.value)()
                    al.alSourceUnqueueBuffers(src.al_source, processed.value, unq)
                    al.alDeleteBuffers(processed.value, unq)
                    for i in range(processed.value):
                        src.queued_buffers.discard(int(unq[i]))

                # 2. Queue any freshly arrived 24 kHz mono PCM chunks.
                while src.pending_pcm:
                    pcm = src.pending_pcm.popleft()
                    bid = ctypes.c_uint(0)
                    al.alGenBuffers(1, ctypes.byref(bid))
                    if not bid.value:
                        break
                    al.alBufferData(bid.value, AL_FORMAT_MONO16, pcm, len(pcm), WOW_SPATIAL_IN_RATE)
                    al.alSourceQueueBuffers(src.al_source, 1, ctypes.byref(bid))
                    src.queued_buffers.add(int(bid.value))

                # 3. Smoothly interpolate source position and refresh distance/angle filters.
                for i in range(3):
                    src.cur_pos[i] += (src.tgt_pos[i] - src.cur_pos[i]) * alpha
                self._apply_source_acoustics_al(src)

                # 4. Start playback or reclaim finished source.
                state = ctypes.c_int(0)
                queued = ctypes.c_int(0)
                al.alGetSourcei(src.al_source, AL_SOURCE_STATE, ctypes.byref(state))
                al.alGetSourcei(src.al_source, AL_BUFFERS_QUEUED, ctypes.byref(queued))
                if state.value != AL_PLAYING and queued.value > 0:
                    al.alSourcePlay(src.al_source)
                    src.started_playing = True
                    state.value = AL_PLAYING

                if state.value == AL_PLAYING or queued.value > 0 or src.pending_pcm:
                    playing_count += 1
                elif src.synthesis_done and queued.value == 0 and not src.pending_pcm:
                    finished_ids.append(utt_id)

            for utt_id in finished_ids:
                done_src = self._sources.pop(utt_id, None)
                if done_src is not None:
                    self._destroy_source_locked(done_src)

            if num_frames == WOW_SPATIAL_TICK_FRAMES:
                buf = self._render_buf
            else:
                buf = (ctypes.c_int16 * (num_frames * 2))()
            al.alcRenderSamplesSOFT(self._device, buf, num_frames)
            return ctypes.string_at(buf, num_frames * 4), playing_count

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            for src in list(self._sources.values()):
                self._destroy_source_locked(src)
            self._sources.clear()

            al = self._al
            if self._efx:
                if self._aux_slot:
                    al.alAuxiliaryEffectSloti(self._aux_slot, AL_EFFECTSLOT_EFFECT, AL_EFFECTSLOT_NULL)
                    slot = ctypes.c_uint(self._aux_slot)
                    al.alDeleteAuxiliaryEffectSlots(1, ctypes.byref(slot))
                    self._aux_slot = 0
                effects = [eid for eid in (self._outdoor_effect, self._indoor_effect) if eid]
                if effects:
                    arr = (ctypes.c_uint * len(effects))(*effects)
                    al.alDeleteEffects(len(effects), arr)
                self._outdoor_effect = 0
                self._indoor_effect = 0
                self._efx = False

            self._closed = True
            if self._ctx:
                al.alcMakeContextCurrent(None)
                al.alcDestroyContext(self._ctx)
                self._ctx = None
            if self._device:
                al.alcCloseDevice(self._device)
                self._device = None


class _SpatialUdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, on_datagram: Callable[[bytes], None]) -> None:
        self._on_datagram = on_datagram

    def datagram_received(self, data: bytes, addr: Any) -> None:
        self._on_datagram(data)

    def error_received(self, exc: Exception) -> None:
        logger.warning("wow-spatial UDP socket error: {}", exc)


class WowSpatialAudioEngine:
    """Asyncio UDP listener + Pocket TTS bridge + 50 Hz binaural PipeWire streamer."""

    def __init__(
        self,
        *,
        tts_server: Any = None,
        sink_resolver: Callable[[], tuple[str | None, float]] | None = None,
        port: int | None = None,
        enable_audio_output: bool = True,
    ) -> None:
        self._tts_server = tts_server
        self._sink_resolver = sink_resolver
        self._requested_port = resolve_wow_spatial_port(port)
        self._enable_audio_output = enable_audio_output

        self._mixer: SpatialMixer | None = None
        self._init_error: str | None = None
        try:
            self._mixer = SpatialMixer(sample_rate=WOW_SPATIAL_OUT_RATE)
        except Exception as exc:
            self._init_error = f"{type(exc).__name__}: {exc}"
            logger.warning("wow-spatial OpenAL HRTF unavailable: {}", self._init_error)

        self._transport: asyncio.DatagramTransport | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._running = False
        self._closing = False
        self._utt_seq = 0
        self._synth_tasks: set[asyncio.Task[Any]] = set()

        # Render thread & lazy pw-cat state
        self._wake_cond = threading.Condition()
        self._render_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._flush_output = False
        self._pw_proc: subprocess.Popen[bytes] | None = None
        self._output_active = False
        self._sink_cache: tuple[float, tuple[str | None, float]] | None = None
        self._sink_cache_lock = threading.Lock()
        self._sink_warm_task: asyncio.Task[Any] | None = None

        # Telemetry counters for /health
        self._packets_rx = 0
        self._speaks_rx = 0
        self._poses_rx = 0

    @property
    def mixer(self) -> SpatialMixer | None:
        return self._mixer

    @property
    def port(self) -> int | None:
        if self._transport is None:
            return None
        sockname = self._transport.get_extra_info("sockname")
        if isinstance(sockname, tuple) and len(sockname) >= 2:
            return int(sockname[1])
        return None

    def status(self) -> dict[str, Any]:
        mixer = self._mixer
        return {
            "available": mixer is not None,
            "running": self._running,
            "port": self.port,
            "sample_rate": WOW_SPATIAL_OUT_RATE,
            "hrtf_status": mixer.hrtf_status if mixer is not None else 0,
            "hrtf_enabled": mixer.hrtf_enabled if mixer is not None else False,
            "efx": mixer.efx if mixer is not None else False,
            "indoors": mixer.indoors if mixer is not None else False,
            "active_sources": mixer.active_source_count if mixer is not None else 0,
            "output_active": self._output_active,
            "packets_rx": self._packets_rx,
            "speaks_rx": self._speaks_rx,
            "poses_rx": self._poses_rx,
            "openal_version": mixer.version if mixer is not None else None,
            "error": self._init_error,
        }

    async def start(self) -> bool:
        if self._mixer is None:
            return False
        if self._running:
            return True
        self._closing = False
        self._stop_event.clear()
        self._loop = asyncio.get_running_loop()
        try:
            transport, _ = await self._loop.create_datagram_endpoint(
                lambda: _SpatialUdpProtocol(self._handle_datagram),
                local_addr=("127.0.0.1", self._requested_port),
                family=socket.AF_INET,
            )
        except OSError as exc:
            self._init_error = f"bind 127.0.0.1:{self._requested_port}: {exc}"
            logger.warning("wow-spatial UDP bind failed: {}", self._init_error)
            return False

        self._transport = transport
        self._running = True
        if self._enable_audio_output:
            if self._sink_resolver is not None:
                self._sink_warm_task = self._loop.create_task(
                    asyncio.to_thread(self._resolve_sink),
                    name="wow-spatial-sink-warm",
                )
            self._render_thread = threading.Thread(
                target=self._render_loop,
                name="wow-spatial-render",
                daemon=True,
            )
            self._render_thread.start()
        logger.info(
            "wow-spatial HRTF engine listening on 127.0.0.1:{} (hrtf_status={} efx={} version={!r})",
            self.port, self._mixer.hrtf_status, self._mixer.efx, self._mixer.version,
        )
        return True

    async def close(self) -> None:
        self._closing = True
        self._running = False
        transport, self._transport = self._transport, None
        if transport is not None:
            transport.close()

        if self._mixer is not None:
            self._mixer.stop_source(None)

        warm_task, self._sink_warm_task = self._sink_warm_task, None
        if warm_task is not None and not warm_task.done():
            warm_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await warm_task

        tasks = list(self._synth_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._synth_tasks.clear()

        self._stop_event.set()
        with self._wake_cond:
            self._flush_output = True
            self._wake_cond.notify_all()

        render_thread, self._render_thread = self._render_thread, None
        if render_thread is not None and render_thread.is_alive():
            await asyncio.to_thread(render_thread.join, 2.0)

        self._stop_pw_cat()
        mixer, self._mixer = self._mixer, None
        if mixer is not None:
            mixer.close()

    async def stop(self) -> None:
        await self.close()

    def _wake_render(self, *, flush: bool = False) -> None:
        with self._wake_cond:
            if flush:
                self._flush_output = True
            self._wake_cond.notify_all()

    @staticmethod
    def _extract_listener(payload: dict[str, Any]) -> tuple[float, float, float, float] | None:
        listener = _parse_listener(payload.get("listener"))
        if listener is not None:
            return listener
        cam = _parse_vec3(payload.get("cam"))
        yaw = _finite_float(payload.get("yaw"))
        if cam is not None and yaw is not None:
            return (cam[0], cam[1], cam[2], yaw)
        return None

    @staticmethod
    def _extract_id(raw_id: Any) -> str | None:
        if isinstance(raw_id, str) and raw_id.strip():
            return raw_id.strip()
        if isinstance(raw_id, (int, float)) and not isinstance(raw_id, bool) and math.isfinite(float(raw_id)):
            return str(int(raw_id)) if float(raw_id).is_integer() else str(raw_id)
        return None

    @staticmethod
    def _normalize_sources(raw_sources: Any) -> dict[str, dict[str, Any]] | None:
        if isinstance(raw_sources, dict):
            return {str(k): v for k, v in raw_sources.items() if isinstance(v, dict)}
        if isinstance(raw_sources, list):
            out: dict[str, dict[str, Any]] = {}
            for item in raw_sources:
                if not isinstance(item, dict):
                    continue
                sid = WowSpatialAudioEngine._extract_id(item.get("id"))
                if sid:
                    out[sid] = item
            return out or None
        return None

    def _handle_datagram(self, data: bytes) -> None:
        if self._closing or self._mixer is None or not data:
            return
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(payload, dict):
            return
        self._packets_rx += 1
        op = payload.get("op")
        if op == "pose":
            self._poses_rx += 1
            self._handle_pose(payload)
        elif op == "speak":
            self._speaks_rx += 1
            self._handle_speak(payload)
        elif op == "stop":
            self._handle_stop(payload)
        elif op == "skip":
            self._handle_skip(payload)

    def _handle_pose(self, payload: dict[str, Any]) -> None:
        if self._mixer is None:
            return
        listener = self._extract_listener(payload)
        indoors = bool(payload["indoors"]) if "indoors" in payload else None
        sources = self._normalize_sources(payload.get("sources"))
        self._mixer.update_pose(
            listener=listener,
            indoors=indoors,
            sources=sources,
        )

    def _handle_stop(self, payload: dict[str, Any]) -> None:
        if self._mixer is None:
            return
        utt_id = self._extract_id(payload.get("id"))
        removed = self._mixer.stop_source(utt_id)
        for src in removed:
            if src.synth_task is not None and not src.synth_task.done():
                src.synth_task.cancel()
        if not utt_id or utt_id == "*":
            self._wake_render(flush=True)

    def _handle_skip(self, payload: dict[str, Any] | None = None) -> None:
        if self._mixer is None:
            return
        utt_id = self._extract_id(payload.get("id")) if isinstance(payload, dict) else None
        removed = self._mixer.stop_source(utt_id) if utt_id else self._mixer.skip_oldest()
        for src in removed:
            if src.synth_task is not None and not src.synth_task.done():
                src.synth_task.cancel()

    def _handle_speak(self, payload: dict[str, Any]) -> None:
        if self._mixer is None:
            return
        raw_text = payload.get("text")
        if not isinstance(raw_text, str):
            return
        clean = " ".join(raw_text.split())[:WOW_SPATIAL_MAX_TEXT_CHARS].strip()
        if not clean:
            return

        utt_id = self._extract_id(payload.get("id"))
        if not utt_id:
            self._utt_seq += 1
            utt_id = f"utt-{self._utt_seq}"

        voice = payload.get("voice") if isinstance(payload.get("voice"), str) else ""
        channel = payload.get("channel") if isinstance(payload.get("channel"), str) else "say"
        raw_vol = _finite_float(payload.get("vol"))
        if raw_vol is None:
            vol = 1.0
        elif raw_vol > 1.5:
            vol = min(1.0, max(0.0, raw_vol / 100.0))
        else:
            vol = min(1.0, max(0.0, raw_vol))
        indoors = bool(payload["indoors"]) if "indoors" in payload else None
        listener = self._extract_listener(payload)
        pos = _parse_vec3(payload.get("pos"))
        az = _finite_float(payload.get("az"))
        el = _finite_float(payload.get("el"))
        dist = _finite_float(payload.get("dist"))
        behind = bool(payload.get("behind", False))
        speaker = payload.get("speaker") if isinstance(payload.get("speaker"), str) else ""

        try:
            src = self._mixer.create_source(
                utt_id=utt_id,
                channel=channel,
                vol=vol,
                speaker=speaker,
                indoors=indoors,
                listener=listener,
                pos=pos,
                az=az,
                el=el,
                dist=dist,
                behind=behind,
            )
        except Exception as exc:
            logger.warning("wow-spatial create_source failed for {!r}: {}", utt_id, exc)
            return

        if self._tts_server is None or self._loop is None:
            self._mixer.mark_synthesis_done(utt_id)
            return

        task = self._loop.create_task(
            self._synthesize_source(src, voice, clean),
            name=f"wow-spatial-synth-{utt_id[:24]}",
        )
        src.synth_task = task
        self._synth_tasks.add(task)
        task.add_done_callback(self._synth_tasks.discard)

    async def _synthesize_source(self, src: _SpatialSource, voice: str, text: str) -> None:
        mixer = self._mixer
        tts_server = self._tts_server
        if mixer is None or tts_server is None:
            return

        # Coalesce chunks up to ~32 KB (~340 ms @ 48 kHz) to keep OpenAL buffer overhead low,
        # while flushing at every sentence boundary (empty flush marker) or >80 ms elapsed so
        # <32 KB sentence tails never starve OpenAL while the next sentence synthesizes.
        pending_buf = bytearray()
        COALESCE_BYTES = 32768
        last_flush_mono = time.monotonic()

        def flush_buf() -> None:
            nonlocal last_flush_mono
            if not pending_buf:
                return
            data = bytes(pending_buf)
            pending_buf.clear()
            last_flush_mono = time.monotonic()
            if mixer.enqueue_pcm(src.utt_id, data) and not self._output_active:
                self._wake_render()

        def on_chunk(pcm_bytes: bytes) -> None:
            if not pcm_bytes:
                flush_buf()
                return
            pending_buf.extend(pcm_bytes)
            if (
                len(pending_buf) >= COALESCE_BYTES
                or (time.monotonic() - last_flush_mono) >= WOW_SPATIAL_COALESCE_FLUSH_SECS
            ):
                flush_buf()

        try:
            coro: Coroutine[Any, Any, bool] = tts_server.synthesize_spatial_pcm(
                voice,
                text,
                on_chunk,
                src.cancelled,
                src.halt,
                sample_rate=WOW_SPATIAL_IN_RATE,
            )
            await coro
            flush_buf()
        except asyncio.CancelledError:
            src.cancelled.set()
            src.halt.set()
            raise
        except Exception as exc:
            logger.warning("wow-spatial synthesis error for {!r}: {}", src.utt_id, type(exc).__name__)
        finally:
            flush_buf()
            mixer.mark_synthesis_done(src.utt_id)
            if not self._output_active:
                self._wake_render()

    # ------------------------------------------------------------------
    # PipeWire stereo output (lazy start on audio, clean release on idle)
    # ------------------------------------------------------------------

    def _resolve_sink(self, *, force: bool = False) -> tuple[str | None, float]:
        now = time.monotonic()
        with self._sink_cache_lock:
            cached = self._sink_cache
        if not force and cached is not None and now < cached[0]:
            return cached[1]

        sink_name: str | None = None
        wow_vol = 0.85
        if self._sink_resolver is not None:
            try:
                if force:
                    try:
                        sink_name, wow_vol = self._sink_resolver(force=True)  # type: ignore[call-arg]
                    except TypeError:
                        sink_name, wow_vol = self._sink_resolver()
                else:
                    sink_name, wow_vol = self._sink_resolver()
            except Exception as exc:
                logger.warning("wow-spatial sink resolution failed: {}", exc)
                if cached is not None:
                    return cached[1]

        result = (sink_name, wow_vol)
        with self._sink_cache_lock:
            self._sink_cache = (time.monotonic() + WOW_SPATIAL_SINK_CACHE_TTL_SECS, result)
        return result

    def _invalidate_sink_cache(self) -> None:
        with self._sink_cache_lock:
            self._sink_cache = None

    def _start_pw_cat(self, *, force_sink: bool = False) -> subprocess.Popen[bytes] | None:
        if self._pw_proc is not None and self._pw_proc.poll() is None:
            return self._pw_proc
        self._stop_pw_cat()

        sink_name, wow_vol = self._resolve_sink(force=force_sink)

        cmd = [
            "pw-cat", "--playback", "--raw",
            "--rate", str(WOW_SPATIAL_OUT_RATE),
            "--channels", "2",
            "--channel-map", "FL,FR",
            "--format", "s16",
            "--media-role", "Game",
            "--latency", "180ms",
            "--properties",
            '{ application.name = "Obsidience WoW Voice" media.name = "WoW 3D Proximity Voice" }',
        ]
        if sink_name:
            cmd += ["--target", sink_name]
        cmd += ["--volume", f"{wow_vol:.2f}", "-"]
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            self._invalidate_sink_cache()
            logger.warning("wow-spatial pw-cat spawn failed: {}", exc)
            return None

        self._pw_proc = proc
        self._output_active = True
        return proc

    def _stop_pw_cat(self, *, immediate: bool = False) -> None:
        proc, self._pw_proc = self._pw_proc, None
        self._output_active = False
        if proc is None:
            return
        stdin = proc.stdin
        if stdin is not None and not stdin.closed:
            with contextlib.suppress(OSError):
                stdin.close()
        if immediate and proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.terminate()
        try:
            proc.wait(timeout=0.15 if immediate else 0.35)
        except subprocess.TimeoutExpired:
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.terminate()
                try:
                    proc.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(OSError):
                        proc.kill()
                    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                        proc.wait(timeout=0.3)

    @staticmethod
    def _write_pcm(proc: subprocess.Popen[bytes], data: bytes) -> bool:
        stdin = proc.stdin
        if stdin is None or stdin.closed:
            return False
        view = memoryview(data)
        try:
            while view:
                n = stdin.write(view)
                if not n:
                    return False
                view = view[n:]
            return True
        except (BrokenPipeError, OSError):
            return False

    def _render_loop(self) -> None:
        mixer = self._mixer
        if mixer is None:
            return

        tail_until = 0.0
        next_tick = 0.0
        force_sink_refresh = False

        while not self._stop_event.is_set():
            do_flush = False
            do_idle_stop = False
            with self._wake_cond:
                if self._flush_output:
                    self._flush_output = False
                    do_flush = True
                else:
                    now = time.monotonic()
                    has_audio = mixer.has_pending_or_playing_audio()
                    in_tail = tail_until > now
                    if not has_audio and not in_tail:
                        if self._pw_proc is not None:
                            do_idle_stop = True
                        else:
                            self._wake_cond.wait(timeout=0.5)
                            continue

            if do_flush:
                tail_until = 0.0
                next_tick = 0.0
                self._stop_pw_cat(immediate=True)
                continue

            if do_idle_stop:
                next_tick = 0.0
                self._stop_pw_cat(immediate=False)
                continue

            proc = self._start_pw_cat(force_sink=force_sink_refresh)
            if proc is None:
                # Avoid hot-looping if pw-cat is momentarily unavailable.
                force_sink_refresh = True
                time.sleep(0.1)
                continue
            force_sink_refresh = False

            now = time.monotonic()
            if next_tick == 0.0:
                # Pre-fill 6 ticks (120 ms) into PipeWire's 180 ms buffer so a 2048-frame
                # (42.67 ms) PipeWire quantum never starves on stream startup.
                next_tick = now - (5.0 * WOW_SPATIAL_TICK_SECS)
            elif now - next_tick > 0.16:
                next_tick = now

            pcm_stereo, playing_count = mixer.render_frames(WOW_SPATIAL_TICK_FRAMES)
            if not pcm_stereo:
                continue

            if not self._write_pcm(proc, pcm_stereo):
                self._invalidate_sink_cache()
                force_sink_refresh = True
                self._stop_pw_cat(immediate=True)
                next_tick = 0.0
                continue

            now_after = time.monotonic()
            if playing_count > 0:
                # Keep pw-cat warm briefly (4s) across consecutive utterances so we don't
                # tear down / respawn pw-cat + call pactl synchronously on every chat line.
                tail_until = now_after + max(WOW_SPATIAL_REVERB_TAIL_SECS, 4.0)
            elif mixer.active_source_count > 0:
                # A source is still synthesizing; keep tail alive briefly.
                tail_until = max(tail_until, now_after + 0.50)

            next_tick += WOW_SPATIAL_TICK_SECS
            while not self._stop_event.is_set():
                sleep_s = next_tick - time.monotonic()
                if sleep_s <= 0.0:
                    break
                with self._wake_cond:
                    if self._flush_output or self._stop_event.is_set():
                        break
                    self._wake_cond.wait(timeout=sleep_s)

        self._stop_pw_cat(immediate=True)
