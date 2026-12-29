"""Spoken Players Piper/VITS ONNX voice backend for World of Warcraft voices.

Uses the installed Spoken Players Warcraft race ONNX models (trained specifically
on Blizzard/Spoken Warcraft character speech) via ``onnxruntime`` + ``phonemizer``
(``espeak-ng``) + ``soxr`` resampling to 24 kHz mono s16le PCM.

Serves both:
- ``LoopbackTTSHttpServer`` (127.0.0.1:8766 -> in-WoW SAPI5 ``SquanchOn Voice``)
- ``WowSpatialAudioEngine`` (127.0.0.1:8767 -> OpenAL Soft 48 kHz binaural HRTF)

Runs purely on CPU (~30-37x real time, <150 ms first-sentence latency) on its
own lock, never touching GPU VRAM or contending with Computer's Pocket TTS.
"""

from __future__ import annotations

import json
import os
import re
import threading
from collections import OrderedDict
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np

DEFAULT_VOICES_ROOT = Path(
    "/mnt/wow-drive/WoWForeverPrefix/drive_c/Program Files/Spoken Players/voices"
)
TARGET_SAMPLE_RATE = 24_000
ALLOWED_SAMPLE_RATES = frozenset({16_000, 22_050, 24_000, 32_000, 44_100, 48_000})
MAX_CACHED_MODELS = 20
SENTENCE_PAUSE_SECS = 0.30
STREAM_CHUNK_BYTES = 32768
TARGET_ACTIVE_RMS = 0.155  # ~-16.2 dBFS consistent vocal loudness across sentences
SOFT_LIMIT_KNEE = 0.80
SOFT_LIMIT_CEILING = 0.92

# Logical voice tag -> (model_dir, speaker_name, length_scale)
# All WoW voices — including Squancher — run on Spoken Players' trained Warcraft
# Piper/VITS ONNX models on CPU (zero Pocket TTS / GPU cost).
_DEFAULT_VOICE_MAP: dict[str, tuple[str, str, float]] = {
    "squancher": ("orc_male", "spoken_standard", 0.98),
    "wow_orc_male": ("orc_male", "spoken_standard", 0.98),
    "wow_orc_female": ("orc_female", "spoken_warrior", 0.98),
    "wow_troll_male": ("troll_male", "spoken_standard", 0.98),
    "wow_troll_female": ("troll_female", "spoken_standard", 0.98),
    "wow_tauren_male": ("tauren_male", "spoken_warrior", 0.98),
    "wow_tauren_female": ("tauren_female", "spoken_standard", 0.98),
    "wow_scourge_male": ("undead_male", "spoken_dark", 0.98),
    "wow_scourge_female": ("undead_female", "spoken_standard", 0.98),
    "wow_undead_male": ("undead_male", "spoken_dark", 0.98),
    "wow_undead_female": ("undead_female", "spoken_standard", 0.98),
    "wow_human_male": ("human_male", "spoken_standard", 0.98),
    "wow_human_female": ("human_female", "spoken_standard", 0.98),
    "wow_dwarf_male": ("dwarf_male", "spoken_standard", 0.98),
    "wow_dwarf_female": ("dwarf_female", "spoken_standard", 0.98),
    "wow_nightelf_male": ("nightelf_male", "spoken_standard", 0.98),
    "wow_nightelf_female": ("nightelf_female", "spoken_standard", 0.98),
    "wow_gnome_male": ("gnome_male", "spoken_zany", 0.96),
    "wow_gnome_female": ("gnome_female", "spoken_nerdy", 0.96),
    "wow_goblin_male": ("gnome_male", "spoken_zany", 0.96),
    "wow_goblin_female": ("gnome_female", "spoken_nerdy", 0.96),
    "wow_bloodelf_male": ("skyborne_male", "player", 0.98),
    "wow_bloodelf_female": ("skyborne_female", "player", 0.98),
    "wow_murloc": ("murloc", "murloc", 1.00),
}

# Warcraft pronunciation polish before espeak-ng phonemization.
# Avoid hyphenating every syllable (espeak adds primary stress to each piece);
# keep raw words that espeak already phonemizes cleanly (Squancher, Squanchy, Azeroth, Kalimdor).
_PRONUNCIATION_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bgnomish\b", re.IGNORECASE), "gnomeish"),
    (re.compile(r"\bdurotar\b", re.IGNORECASE), "Durotahr"),
    (re.compile(r"\borgrimmar\b", re.IGNORECASE), "Orgrimahr"),
    (re.compile(r"\blok['’]?tar\b", re.IGNORECASE), "loke tar"),
    (re.compile(r"\bogar\b", re.IGNORECASE), "oh gar"),
    (re.compile(r"\bthrom-?ka\b", re.IGNORECASE), "throm kah"),
    (re.compile(r"\bzug-?zug\b", re.IGNORECASE), "zugg zugg"),
    (re.compile(r"\bquilboar(s?)\b", re.IGNORECASE), r"quillboar\1"),
    (re.compile(r"\bstonard\b", re.IGNORECASE), "Stoneard"),
    (re.compile(r"\bgar['’]?thok\b", re.IGNORECASE), "Garthock"),
    (re.compile(r"\borgnil\b", re.IGNORECASE), "Orgnill"),
    (re.compile(r"\bpozzik\b", re.IGNORECASE), "Pahzik"),
    (re.compile(r"\bkravel\b", re.IGNORECASE), "Krahvell"),
    (re.compile(r"\bmukdrak\b", re.IGNORECASE), "Muckdrack"),
    (re.compile(r"\broxxik\b", re.IGNORECASE), "Rocksick"),
    (re.compile(r"\bragefire\b", re.IGNORECASE), "Rage fire"),
    (re.compile(r"\brazorfen\b", re.IGNORECASE), "Razor fen"),
)

_ABBREV_GUARD_RE = re.compile(r"\b(Lv|Mr|Mrs|Ms|Dr|St|vs|No)\.", re.IGNORECASE)
_SENTENCE_SPLIT_RE = re.compile(r"(?:(?<=[.!?…])|(?<=[.!?…][\"'”’]))\s+")


def _apply_pronunciations(text: str) -> str:
    out = re.sub(r"\s*[—–]\s*", ", ", text)
    for pat, repl in _PRONUNCIATION_RULES:
        out = pat.sub(repl, out)
    return " ".join(out.split()).strip()


def _dc_block(wav: np.ndarray, sample_rate: int) -> np.ndarray:
    """Remove sub-45 Hz DC drift and VITS low-frequency thumps."""
    if wav.size < 8:
        return wav
    wav = wav - float(np.mean(wav))
    try:
        from scipy.signal import lfilter

        r = float(np.exp(-2.0 * np.pi * 45.0 / float(sample_rate)))
        return lfilter([1.0, -1.0], [1.0, -r], wav).astype(np.float32, copy=False)
    except Exception:
        return wav.astype(np.float32, copy=False)


def _soft_limit(wav: np.ndarray, knee: float = SOFT_LIMIT_KNEE, ceiling: float = SOFT_LIMIT_CEILING) -> np.ndarray:
    """Apply a smooth soft-knee tanh limiter so plosives never hard-clip."""
    mag = np.abs(wav)
    over = mag > knee
    if not np.any(over):
        return wav
    out = wav.copy()
    headroom = max(1e-4, ceiling - knee)
    excess = (mag[over] - knee) / headroom
    out[over] = np.sign(wav[over]) * (knee + headroom * np.tanh(excess))
    return out


def _active_rms(wav: np.ndarray) -> float:
    """Estimate voiced RMS above -38 dBFS so silences do not skew gain."""
    if wav.size == 0:
        return 0.0
    active = wav[np.abs(wav) > 0.012]
    src = active if active.size >= 128 else wav
    return float(np.sqrt(np.mean(src * src)))


def _parse_squancher_override(raw: str) -> tuple[str, str, float] | None:
    val = (raw or "").strip()
    if not val or ":" not in val:
        return None
    parts = [p.strip() for p in val.split(":")]
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return None
    lscale = 0.94
    if len(parts) >= 3:
        try:
            lscale = max(0.75, min(1.30, float(parts[2])))
        except ValueError:
            pass
    return (parts[0], parts[1], lscale)


class _LoadedModel:
    __slots__ = ("name", "session", "sample_rate", "tok_map", "speakers", "noise_scale", "noise_w")

    def __init__(
        self,
        name: str,
        session: Any,
        sample_rate: int,
        tok_map: dict[str, int],
        speakers: dict[str, int],
        noise_scale: float,
        noise_w: float,
    ) -> None:
        self.name = name
        self.session = session
        self.sample_rate = sample_rate
        self.tok_map = tok_map
        self.speakers = speakers
        self.noise_scale = noise_scale
        self.noise_w = noise_w


class SpokenOnnxTTS:
    """Thread-safe LRU Piper/VITS ONNX synthesizer backed by Spoken Players models."""

    def __init__(self, voices_root: Path | None = None, *, num_threads: int = 2) -> None:
        env_root = os.environ.get("OBSIDIENCE_SPOKEN_VOICES_DIR", "").strip()
        self._root = Path(env_root) if env_root else (voices_root or DEFAULT_VOICES_ROOT)
        self._num_threads = max(1, min(2, int(num_threads)))
        self._lock = threading.Lock()
        self._models_lock = threading.Lock()
        self._model_load_locks: dict[str, threading.Lock] = {}
        self._models: OrderedDict[str, _LoadedModel] = OrderedDict()
        self._voice_map: dict[str, tuple[str, str, float]] = dict(_DEFAULT_VOICE_MAP)

        override = _parse_squancher_override(os.environ.get("OBSIDIENCE_SQUANCHER_ONNX", ""))
        if override is not None:
            self._voice_map["squancher"] = override

        self._ort: Any = None
        self._soxr: Any = None
        self._espeak: Any = None
        self._available = False
        self._error: str | None = None
        self._init_runtime()

    def _init_runtime(self) -> None:
        if not self._root.is_dir():
            self._error = f"voices_dir_missing:{self._root}"
            return
        try:
            import onnxruntime as ort
            import soxr
            from phonemizer.backend import EspeakBackend

            self._ort = ort
            self._soxr = soxr
            self._espeak = EspeakBackend("en-us", preserve_punctuation=True, with_stress=True)
            # Only expose voices whose model.onnx actually exists on disk.
            present = {
                vkey: spec
                for vkey, spec in self._voice_map.items()
                if (self._root / spec[0] / "model.onnx").is_file()
                and (self._root / spec[0] / "tokens.txt").is_file()
                and (self._root / spec[0] / "voice.json").is_file()
            }
            self._voice_map = present
            self._available = bool(present)
            if not self._available:
                self._error = "no_models_found"
        except Exception as exc:
            self._available = False
            self._error = f"{type(exc).__name__}: {exc}"

    @property
    def available(self) -> bool:
        return self._available

    def supports(self, voice: str | None) -> bool:
        if not self._available or not isinstance(voice, str):
            return False
        key = voice.strip().casefold()
        return key in self._voice_map

    def default_voice(self) -> str | None:
        if not self._available:
            return None
        for candidate in ("wow_orc_male", "squancher", "wow_human_male"):
            if candidate in self._voice_map:
                return candidate
        return next(iter(self._voice_map), None)

    def preload(self, voice: str = "squancher") -> bool:
        if not self.supports(voice):
            return False
        spec = self._voice_map[voice.strip().casefold()]
        try:
            self._get_model(spec[0])
            return True
        except Exception:
            return False

    def status(self) -> dict[str, Any]:
        sq = self._voice_map.get("squancher")
        with self._models_lock:
            loaded = list(self._models.keys())
        return {
            "available": self._available,
            "root": str(self._root),
            "squancher_voice": f"{sq[0]}:{sq[1]}" if sq else None,
            "supported_voices": sorted(self._voice_map.keys()),
            "loaded_models": loaded,
            "error": self._error,
        }

    def _build_session_options(self) -> Any:
        opts = self._ort.SessionOptions()
        opts.intra_op_num_threads = self._num_threads
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = self._ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        opts.log_severity_level = 3
        opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
        opts.add_session_config_entry("session.inter_op.allow_spinning", "0")
        return opts

    def _get_model(self, model_name: str) -> _LoadedModel:
        with self._models_lock:
            cached = self._models.get(model_name)
            if cached is not None:
                self._models.move_to_end(model_name)
                return cached
            load_lock = self._model_load_locks.setdefault(model_name, threading.Lock())

        with load_lock:
            with self._models_lock:
                cached = self._models.get(model_name)
                if cached is not None:
                    self._models.move_to_end(model_name)
                    return cached

            vdir = self._root / model_name
            meta = json.loads((vdir / "voice.json").read_text(encoding="utf-8"))
            tok_map: dict[str, int] = {}
            for line in (vdir / "tokens.txt").read_text(encoding="utf-8").splitlines():
                if not line:
                    continue
                parts = line.rsplit(" ", 1)
                if len(parts) == 2:
                    tok_map[parts[0]] = int(parts[1])

            speakers_list = meta.get("speakers") or []
            speakers = {str(name).strip().casefold(): idx for idx, name in enumerate(speakers_list)}
            inf = meta.get("inference") or {}

            opts = self._build_session_options()
            session = self._ort.InferenceSession(
                str(vdir / "model.onnx"),
                sess_options=opts,
                providers=["CPUExecutionProvider"],
            )
            loaded = _LoadedModel(
                name=model_name,
                session=session,
                sample_rate=int(meta.get("sample_rate") or 22050),
                tok_map=tok_map,
                speakers=speakers,
                noise_scale=float(inf.get("noise_scale", 0.6)),
                noise_w=float(inf.get("noise_w", 0.65)),
            )
            with self._models_lock:
                self._models[model_name] = loaded
                self._models.move_to_end(model_name)
                while len(self._models) > MAX_CACHED_MODELS:
                    self._models.popitem(last=False)
            return loaded

    def iter_pcm_chunks(
        self,
        voice: str,
        text: str,
        cancelled: threading.Event | None = None,
        *,
        sample_rate: int = TARGET_SAMPLE_RATE,
        flush_marker: bool = False,
    ) -> Iterator[bytes]:
        """Yield smooth mono s16le PCM chunks at ``sample_rate`` Hz sentence-by-sentence."""
        if not self.supports(voice):
            return
        clean = _apply_pronunciations(text)
        if not clean:
            return
        out_rate = int(sample_rate) if int(sample_rate) in ALLOWED_SAMPLE_RATES else TARGET_SAMPLE_RATE
        model_name, spk_name, length_scale = self._voice_map[voice.strip().casefold()]
        if cancelled is not None and cancelled.is_set():
            return
        # Load/fetch the ONNX session outside self._lock so cold model loads never stall active speech.
        model = self._get_model(model_name)
        if cancelled is not None and cancelled.is_set():
            return
        guarded = _ABBREV_GUARD_RE.sub(lambda m: m.group(1) + "\x01", clean)
        sents = [s.replace("\x01", ".").strip() for s in _SENTENCE_SPLIT_RE.split(guarded) if s.strip()]
        if not sents:
            sents = [clean]

        lead_margin_n = int(out_rate * 0.015)
        lead_ramp_n = int(out_rate * 0.010)
        tail_margin_n = int(out_rate * 0.060)
        tail_ramp_n = int(out_rate * 0.016)
        pause_pcm = bytes(int(out_rate * SENTENCE_PAUSE_SECS) * 2)
        utterance_gain: float | None = None

        for idx, sent in enumerate(sents):
            if cancelled is not None and cancelled.is_set():
                return
            with self._lock:
                if cancelled is not None and cancelled.is_set():
                    return
                ipa = self._espeak.phonemize([sent], strip=True)[0]
                bos = model.tok_map.get("^", 1)
                eos = model.tok_map.get("$", 2)
                pad = model.tok_map.get("_", 0)
                ids = [bos]
                for ch in ipa:
                    tid = model.tok_map.get(ch)
                    if tid is not None:
                        ids.append(tid)
                        ids.append(pad)
                ids.append(eos)
                if len(ids) <= 2:
                    continue

                sid = model.speakers.get(spk_name.casefold(), 0)
                scales = np.array([model.noise_scale, length_scale, model.noise_w], dtype=np.float32)
                wav = model.session.run(
                    None,
                    {
                        "input": np.array([ids], dtype=np.int64),
                        "input_lengths": np.array([len(ids)], dtype=np.int64),
                        "scales": scales,
                        "sid": np.array([sid], dtype=np.int64),
                    },
                )[0].squeeze().astype(np.float32)

            if wav.size == 0:
                continue

            # Remove DC drift and sub-45 Hz VITS rumble before resampling.
            wav = _dc_block(wav, model.sample_rate)

            # Edge-padded VHQ resampling only when output rate differs from native 22.05 kHz.
            if model.sample_rate != out_rate:
                pad_in = 256
                padded = np.pad(wav, (pad_in, pad_in), mode="constant")
                resampled = self._soxr.resample(
                    padded, model.sample_rate, out_rate, quality="VHQ"
                ).astype(np.float32)
                pad_out = int(round(pad_in * out_rate / float(model.sample_rate)))
                expected_len = int(round(wav.size * out_rate / float(model.sample_rate)))
                end_out = min(resampled.size, pad_out + expected_len)
                wav = resampled[pad_out:end_out].copy()
                if wav.size == 0:
                    continue

            # Utterance-consistent RMS loudness leveling + soft-knee limiter (zero hard clipping).
            rms = _active_rms(wav)
            if rms > 1e-4:
                desired_gain = max(0.75, min(1.45, TARGET_ACTIVE_RMS / rms))
                if utterance_gain is None:
                    utterance_gain = desired_gain
                else:
                    # Smooth gain gently across sentences so volume never jumps abruptly.
                    utterance_gain = 0.65 * utterance_gain + 0.35 * desired_gain
                wav = _soft_limit(wav * utterance_gain)
            else:
                wav = _soft_limit(wav)

            # Trim dead leading/trailing air AFTER loudness leveling so quiet remarks aren't clipped.
            nz = np.flatnonzero(np.abs(wav) > 0.004)
            onset_clipped_near_zero = False
            if nz.size > 0:
                first_nz = int(nz[0])
                start = max(0, first_nz - lead_margin_n)
                end = min(wav.size, int(nz[-1]) + tail_margin_n)
                if start == 0 and first_nz < lead_ramp_n:
                    onset_clipped_near_zero = True
                if end > start:
                    wav = wav[start:end].copy()

            # Smooth cosine fade-in (use crisp 3.5 ms ramp if consonant starts at sample 0 so S/Sh/F stays sharp)
            # and 16 ms fade-out for zero boundary clicks.
            eff_lead_ramp = max(8, int(round(out_rate * 0.0035))) if onset_clipped_near_zero else lead_ramp_n
            ramp_in = min(eff_lead_ramp, wav.size // 2)
            if ramp_in > 1:
                wav[:ramp_in] *= 0.5 * (1.0 - np.cos(np.linspace(0.0, np.pi, ramp_in, dtype=np.float32)))
            ramp_out = min(tail_ramp_n, wav.size // 2)
            if ramp_out > 1:
                wav[-ramp_out:] *= 0.5 * (1.0 + np.cos(np.linspace(0.0, np.pi, ramp_out, dtype=np.float32)))

            pcm = np.rint(np.clip(wav, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
            if pcm:
                for off in range(0, len(pcm), STREAM_CHUNK_BYTES):
                    if cancelled is not None and cancelled.is_set():
                        return
                    yield pcm[off:off + STREAM_CHUNK_BYTES]
                if idx + 1 < len(sents):
                    yield pause_pcm
                if flush_marker and not (cancelled is not None and cancelled.is_set()):
                    yield b""
