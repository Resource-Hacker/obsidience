"""Upstream Pipecat/NeMo speech connection to Obsidience's conversation lane."""

from __future__ import annotations

import argparse
import asyncio
import atexit
import contextlib
import copy
import json
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import types
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import nemo
import numpy as np
import pyaudio
import torch
from loguru import logger

# NeMo's service package imports optional LLM providers from __init__.py. Load
# only its speech modules: Obsidience's Task-selected model is the sole LLM.
_NEMO_SERVICE_PACKAGE = "nemo.agents.voice_agent.pipecat.services.nemo"
_nemo_voice_services = types.ModuleType(_NEMO_SERVICE_PACKAGE)
_nemo_voice_services.__path__ = [
    str(Path(nemo.__file__).resolve().parent / "agents/voice_agent/pipecat/services/nemo")
]
sys.modules[_NEMO_SERVICE_PACKAGE] = _nemo_voice_services

from nemo.agents.voice_agent.pipecat.services.nemo.streaming_asr import ASRResult, NemoStreamingASRService
from nemo.agents.voice_agent.pipecat.services.nemo.stt import (
    NemoSTTService,
    NeMoSTTInputParams,
)
from nemo.agents.voice_agent.pipecat.services.nemo.utils import CacheFeatureBufferer
from nemo.agents.voice_agent.pipecat.services.nemo.turn_taking import (
    NeMoTurnTakingService,
)
from nemo.collections.asr.parts.context_biasing.boosting_graph_batched import BoostingTreeModelConfig
from nemo.collections.asr.parts.submodules.rnnt_decoding import RNNTBPEDecoding
from nemo.collections.asr.parts.utils.rnnt_utils import Hypothesis
from omegaconf import OmegaConf, open_dict
from pipecat.audio.turn.base_turn_analyzer import EndOfTurnState
from pipecat.audio.turn.smart_turn.base_smart_turn import SmartTurnParams
from pipecat.audio.utils import calculate_audio_volume
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams, VADState
from pipecat.frames.frames import (
    BotStoppedSpeakingFrame,
    CancelFrame,
    EndFrame,
    ErrorFrame,
    Frame,
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    StartFrame,
    StartInterruptionFrame,
    SystemFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.tts_service import TTSService
from pipecat.utils.time import time_now_iso8601
from pipecat.transports.local.audio import (
    LocalAudioInputTransport,
    LocalAudioOutputTransport,
    LocalAudioTransport,
    LocalAudioTransportParams,
)
from pocket_tts import TTSModel
from pocket_tts.default_parameters import MAX_TOKEN_PER_CHUNK
from pocket_tts.models.text_chunking import prepare_text_prompt, split_into_best_sentences
from ..devices import voice_state_path
from .cues import CueAudioFrame, CueMarker, ReplyFinished, load_assets, CHUNK_BYTES, OPENING_CUES

SAMPLE_RATE = 16_000
TTS_SAMPLE_RATE = 24_000
TRANSCRIPT_IDLE_SECS = 0.7
# Smart Turn (CPU ONNX) judges each Silero pause from the audio. NeMo resets
# its ASR context on the VAD stop edge, so it receives that edge only once the
# turn ends; shorter pauses stay inside one utterance. v3.2 (artifacts.lock)
# replaced Pipecat's bundled v3.1 after replay; "bundled" selects v3.1 again.
SMART_TURN_MODEL = "/var/lib/ai/models/obsidience-realtime/smart-turn/smart-turn-v3.2-cpu.onnx"
SMART_TURN_VAD_STOP_SECS = 0.2
# Silence that ends a turn the model judged incomplete, and the longer bound
# while the recognized text cannot end a turn yet (no words yet, a dangling
# end such as "what's" or "the", or only the wake-word address).
SMART_TURN_FALLBACK_SECS = 1.8
SMART_TURN_PENDING_SECS = 3.0
# NeMo emits a final word up to about 1 s of audio after Silero's last voiced
# frame. An earlier end of turn decodes the rest of that tail from silence in
# one encoder call before NeMo resets, instead of waiting for it. Replay of 256
# owner utterances (2026-10-19, asr-v2, one 80 ms step per batch): 0.7 s still
# cut the last word of 5 and 0.32 s (Pipecat's reference padding) of 30; the
# latest word came 10 steps (0.8 s) into the tail. In one call the length is
# nearly free (0.9 s: 17 ms, 1.2 s: 16 ms; stepwise 0.7 s took ~105 ms).
ASR_TAIL_SECS = 1.2
# Early final (realtime_asr_early_final, default off until the Harness consumes
# it): at Silero's 200 ms stop edge, before Smart Turn's verdict, a copy of the
# ASR stream decodes the same tail and the worker emits
# {"type": "speech_early_final", "text", "speech_sequence", "candidate_revision",
#  "mode_revision", "flush_ms"} with the addressed words a final would carry
# now. The real stream, its final and turn-taking are unchanged; later partials
# or the final supersede it (adopt only identical words, as with partials).
# Desktop ASR skips its GPU steps in sustained silence (2026-10-18: 12.5 steps/s
# kept the shared RTX 4000 ~11% busy and cost tensor-split Gemma ~13%, also while
# it answered). A voiced onset after silence already resets NeMo and replays the
# 320 ms pre-roll, so skipped silence cannot change what that utterance decodes;
# the stop edge decodes its own ASR tail. Recognition continues for the unvoiced
# transcript pause after a VAD stop or recognized word, so speech that never
# reaches Silero's onset still finishes an utterance already being recognized.
# realtime_asr_silence_gate = false restores continuous ASR.
ASR_SILENCE_HOLD_SECS = TRANSCRIPT_IDLE_SECS
# Encoder precision. bfloat16 weights, caches and features (NVIDIA's streaming
# pipeline default for this model) cut the encoder step 10.2 -> 6.3 ms and the
# whole step 14.5 -> 10.0 ms on the idle chipset RTX 4000, with the same replay
# WER (2026-10-19, asr-v2 replay). The RNNT decoder and joint stay float32.
# realtime_asr_dtype = "float32" restores full-precision weights.
ASR_DTYPES = {"bfloat16": torch.bfloat16, "float32": torch.float32}
# Desktop phrase boosting (NeMo GPU-PB in the label-looping CUDA-graph greedy
# decoder): the wake word plus the owner's artist, channel and application
# names, one phrase per line ('#' comments), owner-reviewed, built by
# gpu-tuning-20261018/asr-v2/build_phrases.py. Replay (2026-10-19): names cut
# synthetic desk-command WER 8.5 -> 7.3 % at no step cost; song titles of
# everyday words were inserted into ordinary speech. A missing file boosts the
# wake word alone; realtime_asr_phrases names another file, false restores
# NeMo's legacy greedy decoder.
ASR_PHRASES = Path(__file__).resolve().parents[3] / "state/realtime-asr-phrases.txt"
ASR_PHRASES_MAX = 2_000
ASR_BOOST_ALPHA = 1.0
# A trailing filled pause signals that the speaker is still formulating the
# request. Reuse the existing pending-text grace, including after ASR tail
# decoding, instead of accepting Smart Turn's early COMPLETE or delaying every turn.
_HESITATION_END = re.compile(r"(?:^|\s)(?:u+h+|u+m+|erm+)$")
_DANGLING_END = re.compile(
    r"(?:^|\s)(?:what's|whats|what is|you said|the|a|an|and|or|but|to|of|for|with|my|your)$",
)
# Complete short replies the model can score incomplete ("Yes." 0.14): when the
# recognized text is exactly one of these, the turn ends at the model's verdict.
SHORT_REPLIES = frozenset({
    "yes", "no", "yeah", "yep", "nope", "okay", "ok", "sure", "stop", "thanks",
    "thank you", "never mind", "nevermind", "cancel", "correct", "right",
    "one", "two", "three", "four",
    "first", "second", "third", "fourth",
    "first one", "second one", "third one", "fourth one",
    "option one", "option two", "option three", "option four",
    "number one", "number two", "number three", "number four",
    "let's go", "lets go", "not now", "dismiss", "close",
})
WAKE_COMMAND_WAIT_SECS = 8
SQUANCHER_FOLLOW_UP_SECS = 18.0
EXTERNAL_FOLLOW_UP_ONSET_GRACE_SECS = 0.85
PLAYBACK_ECHO_TAIL_SECS = 1.5


def _echo_words(text: str) -> tuple[str, ...]:
    return tuple(re.findall(r"\w+", text.casefold().replace("’", "'").replace("'", "")))


def _echo_prefix(words: tuple[str, ...], reference: tuple[str, ...]) -> bool:
    size = len(words)
    return bool(size) and any(
        words[:-1] == reference[start:start + size - 1]
        and reference[start + size - 1].startswith(words[-1])
        for start in range(len(reference) - size + 1)
    )


SEMANTIC_TEXT_MAX_CHARS = 2_000
WAKE_WINDOW_MAX_SECS = 45.0
SEMANTIC_MAX_SEGMENTS = 6
# A bare wake name starts a segment or follows a recognized-word pause,
# optionally after hey/ok/okay. Explicit "hey <name>" also addresses mid-segment.
WAKE_PAUSE_SECS = 0.4
# A name ending the recognized text may still become "computer's"; the next
# ASR delta normally arrives within one or two 80-160 ms steps.
WAKE_CONFIRM_SECS = 0.35
SQUANCHER_WAKE_CONFIRM_SECS = 0.16
# A CPU keyword spotter (wakeword.py) hears the name ~0.2 s after it ends, well
# before ASR text. At a segment start it chirps and interrupts at once; ASR text
# still opens the command window, or the segment's end drops the spot quietly.
# realtime_wake_spotter = false keeps ASR-only wake detection.
WAKE_SPOTTER_MODEL = "/var/lib/ai/models/obsidience-realtime/wake-word/computer.json"
# Latest spot after the segment's VAD onset: "hey computer", spoken slowly.
WAKE_SPOT_ONSET_SECS = 1.6
WAKE_STRIP = " ,.!?:;—-'’\t\n"
WAKE_QUOTES = ("'", "’", '"', "‘", "“", "”", "«", "»")
_DESKTOP_WAKE_LEAD = re.compile(r"[\W_]*(?:(?:hey|hay|ok|okay)\b[\W_]*)?", re.IGNORECASE)
# Up to two leading fillers or short recognizer scraps can precede an address.
_WAKE_LEAD = re.compile(r"[\W_]*(?:(?:uh|um|er|oh|so|yeah|yo|well|hmm|hm|and|but|[A-Za-z]{1,2})\b[\W_]*){0,2}"
                        r"(?:(?:hey|hay|ok|okay)\b[\W_]*)?", re.IGNORECASE)
# Streaming ASR can spell the spoken greeting "hey" as its homophone "hay".
_WAKE_EXPLICIT_LEAD = re.compile(r"(?<!\w)(?:hey|hay)\b[\W_]*$", re.IGNORECASE)
# Short acknowledgements that must not interrupt a playing Realtime reply.
BACKCHANNEL_PHRASES = ("okay", "uh-huh", "mm-hmm", "yeah", "right")
STOP_CONTROLS = frozenset({
    "stop", "no stop", "please stop", "stop please", "no please stop",
    "stop talking", "stop speaking", "stop responding", "stop it",
    "quiet", "be quiet", "shut up", "enough", "that's enough",
    "cancel", "never mind", "nevermind",
})
_DIRECTED_REQUEST = re.compile(
    r"^(?:(?:are|do|did|have|can|could|would|will) you "
    r"|(?:can|could|should|may) (?:i|we) "
    r"|(?:what|which) (?:\w+ ){1,2}(?:is|are|was|were|do|does|did|should|can|would) "
    r"|(?:what|where|when|why|who|how) (?:is|are|was|were|do|does|did|can|could|should|"
    r"would|will|much|many|long|time|date|day|old|far) "
    r"|(?:what's|where's|when's|who's|how's) "
    r"|(?:is|are|was|were) (?:that|this|it|there) "
    r"|(?:please )?(?:say|show|tell|explain|repeat|open|close|start|stop|pause|resume|"
    r"mute|unmute|turn|set|change|switch|use|find|search|look|check|play|skip|go|take|"
    r"give|make|move|read|summarize|cancel|continue|wait) |(?:no )?i meant "
    r"|actually (?:use|show|set|change|switch|open|close|stop|make) )\w+"
    r"|^(?:that is wrong|that's wrong)\b"
)
# Speech PCM needs level correction independently of the selected device volume.
# A fixed gain preserves pauses and syllable dynamics across streaming chunks.
TTS_GAIN = 10.0 ** (9.0 / 20.0)
HAL_TTS_GAIN = 10.0 ** (6.0 / 20.0)
TTS_PEAK_KNEE = 0.85
TTS_PEAK_CEILING = 0.95

# Silence before the next sentence of one streamed reply (owner, 2026-10-08:
# gapless sentences ran together). Whole 40 ms output chunks.
SENTENCE_PAUSE_SECS = 0.2
# Only cleanup stops the input stream, so a capture that delivers no frames has
# stalled: the UMA-8 has hung with its PCM still RUNNING and no kernel error
# (2026-10-06, 2026-10-09). It is reported, never silently waited out.
CAPTURE_STALL_SECS = 5.0
_SENTENCE_PAUSE_PCM = b"\0" * (round(SENTENCE_PAUSE_SECS * TTS_SAMPLE_RATE * 2 / CHUNK_BYTES) * CHUNK_BYTES)
_SENTENCE_END = re.compile(r"[.!?…][\"'”’)\]*_]*$")
# A spoken reply that asks the owner something: "?" before any closing marks.
_QUESTION_END = re.compile(r"\?[\"'”’»)\]}]*$")
def _speech_pcm(samples: np.ndarray, *, gain: float = TTS_GAIN,
                knee: float = TTS_PEAK_KNEE, ceiling: float = TTS_PEAK_CEILING) -> bytes:
    boosted = samples * gain
    magnitude = np.abs(boosted)
    # A continuous soft knee protects unusually loud peaks without chunk-level
    # normalization, lookahead, or an envelope that pumps between chunks.
    headroom = ceiling - knee
    protected = np.sign(boosted) * (
        knee + headroom * np.tanh((magnitude - knee) / headroom)
    )
    boosted = np.where(magnitude > knee, protected, boosted)
    return np.rint(boosted * 32767.0).astype("<i2").tobytes()


def _turn_words(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9']+", text.lower().replace("’", "'")))


def turn_text_pending(text: str) -> bool:
    """True for missing words, a dangling phrase or a trailing filled pause."""
    words = _turn_words(text)
    return (not words or _DANGLING_END.search(words) is not None
            or _HESITATION_END.search(words) is not None)


def turn_text_short_reply(text: str) -> bool:
    """True when recognized text is exactly one complete short reply."""
    return _turn_words(text) in SHORT_REPLIES


def smart_turn_analyzer(pending, short_reply, model_path: str | None = None, cpu_count: int = 4):
    """Load Smart Turn on CPU, or None to keep the fixed pause endpoint.

    A missing or unloadable model is reported once and keeps the fixed pause.

    ``model_path`` None selects Pipecat's bundled v3.1 ONNX.

    ``pending()`` reports whether the recognized command text cannot end a turn;
    ``short_reply()`` whether it is exactly one complete short reply.
    """
    try:
        from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3

        class SmartTurnGate(LocalSmartTurnAnalyzerV3):
            """Bound the model's verdict by silence and by the recognized text."""

            def __init__(self) -> None:
                # ONNX intra-op threads for the stop-edge verdict on the end-of-turn
                # path (v3.2 int8, 8 s window: 25 ms on one thread, 9 ms on four).
                # The desktop microphone uses four threads.
                super().__init__(smart_turn_model_path=model_path, cpu_count=cpu_count, params=SmartTurnParams(
                    # Upstream ends any turn after this much silence past the VAD stop.
                    stop_secs=SMART_TURN_PENDING_SECS - SMART_TURN_VAD_STOP_SECS,
                    # Silero confirms onset 100 ms late; keep the first syllable.
                    pre_speech_ms=300,
                ))
                self._vetoed = False
                # The model has judged this pause (its early end point).
                self._judged = False

            def append_audio(self, buffer: bytes, is_speech: bool) -> EndOfTurnState:
                state = super().append_audio(buffer, is_speech)
                if is_speech:
                    self._vetoed = self._judged = False
                elif state is EndOfTurnState.INCOMPLETE and self._speech_triggered:
                    silence = self._silence_ms / 1000 + SMART_TURN_VAD_STOP_SECS
                    # A complete verdict held for late ASR words ends once they
                    # arrive, a judged pause once its late text is a complete
                    # short reply; an incomplete one ends at the silence fallback.
                    if ((self._vetoed or silence >= SMART_TURN_FALLBACK_SECS
                         or (self._judged and short_reply()))
                            and not pending()):
                        self._clear(EndOfTurnState.COMPLETE)
                        state = EndOfTurnState.COMPLETE
                # Upstream keeps every frame while a turn stays incomplete; the
                # model reads only the last eight seconds.
                horizon = time.time() - self._params.pre_speech_ms / 1000 - self._params.max_duration_secs
                while self._speech_triggered and self._audio_buffer and self._audio_buffer[0][0] < horizon:
                    self._audio_buffer.pop(0)
                return state

            def _process_speech_segment(self, audio_buffer):
                state, result = super()._process_speech_segment(audio_buffer)
                self._judged = True
                if state is EndOfTurnState.COMPLETE and pending():
                    self._vetoed = True
                    state = EndOfTurnState.INCOMPLETE
                elif state is EndOfTurnState.INCOMPLETE and short_reply() and not pending():
                    state = EndOfTurnState.COMPLETE
                return state, result

            def _clear(self, turn_state: EndOfTurnState) -> None:
                super()._clear(turn_state)
                self._vetoed = self._judged = False

        return SmartTurnGate()
    except Exception as exc:
        emit("turn_detector_unavailable", fallback_pause_secs=TRANSCRIPT_IDLE_SECS,
             error=type(exc).__name__)
        return None


# A name followed straight by a third-person verb is talked ABOUT ("Computer doesn't
# speak fast"), not addressed; a vocative gets a comma or a second-person verb.
_WAKE_MENTION_FOLLOW = re.compile(r"^\s+(?:is|isn't|was|wasn't|are|aren't|were|weren't|has|hasn't|had|does|doesn't|didn't|sounds?|sounded|speaks?|spoke|says?|said|thinks?|thought|would|wouldn't|couldn't|can't|'s|'ll|'d)(?!\w)", re.IGNORECASE)


# "is that (actually) Computer?", "that's Computer", "was it Computer": a question or
# statement ABOUT the name, not an address.
_WAKE_COPULA_LEAD = re.compile(r"\b(?:is|was|isn't|wasn't|that's|it's|thats|its)\s+(?:(?:that|this|it|he|she|actually|really|still|just|even)\s+){0,3}$", re.IGNORECASE)


def classify_wake(text: str, address: int | None, scanned: int, pattern: re.Pattern,
                  *, final: bool = False, segment_start_only: bool = False) -> tuple[str, int, int, list[str]]:
    """Classify explicit wake addresses while rejecting mentions and possessives."""
    lead = _DESKTOP_WAKE_LEAD if segment_start_only else _WAKE_LEAD
    rejected: list[str] = []
    for match in pattern.finditer(text, scanned):
        after = text[match.end():]
        greeting = _WAKE_EXPLICIT_LEAD.search(text, 0, match.start()) is not None
        addressed = (greeting or (address is not None and match.start() >= address
                                  and (not segment_start_only or address == 0)
                                  and lead.fullmatch(text, address, match.start()) is not None))
        if not final and after in ("", "'", "’") and (addressed or not segment_start_only):
            return "pending", match.end(), scanned, rejected
        if after[:1] in ("'", "’") and after[1:2].isalnum():
            rejected.append("possessive")
        elif (not (segment_start_only and greeting)
              and (_WAKE_MENTION_FOLLOW.match(after) is not None
                   or _WAKE_COPULA_LEAD.search(text, 0, match.start()) is not None)):
            rejected.append("mention")
        elif addressed:
            return "accept", match.end(), match.end(), rejected
        else:
            rejected.append("mid_sentence")
        scanned = match.end()
    return "none", len(text), scanned, rejected


def wake_patterns(wake_word: str, wake_aliases=(), wake_anchor: bool = False,
                  wake_explicit_aliases=()) -> tuple[re.Pattern, re.Pattern]:
    """The (name, explicit-address) patterns for one wake identity."""
    canonical = wake_word.strip() or "Computer"
    names = [canonical, *(alias.strip() for alias in wake_aliases if alias.strip())]
    forms: list[str] = []
    canon_low = canonical.casefold()
    for alias in wake_aliases:
        al = alias.strip()
        if al and len(al) < len(canonical) and canon_low.startswith(al.casefold()):
            tail = canonical[len(al):].strip()
            if tail:
                forms.append(r"[\W_]*".join(map(re.escape, (*al.split(), *tail.split()))))
    for name in sorted(dict.fromkeys(names), key=len, reverse=True):
        forms.append(r"[\W_]*".join(map(re.escape, name.split())))
    if wake_anchor and (tail := (canonical.split() or [""])[-1]):
        forms.append(r"(?:[a-z]+[\W_]*){0,2}" + re.escape(tail))
    forms = list(dict.fromkeys(forms))
    pattern = re.compile(rf"(?<!\w)(?:{'|'.join(forms)})(?!\w)", re.IGNORECASE)
    explicit = [alias.strip() for alias in wake_explicit_aliases if alias.strip()]
    explicit_forms = forms + [r"[\W_]*".join(map(re.escape, alias.split())) for alias in explicit]
    return pattern, (re.compile(rf"(?<!\w)(?:{'|'.join(explicit_forms)})(?!\w)", re.IGNORECASE)
                     if explicit else pattern)


@dataclass
class ListeningModeFrame(SystemFrame):
    mode: str
    revision: int


@dataclass
class SpeechAdmissionFrame(SystemFrame):
    action: str
    speech_sequence: int
    candidate_revision: int
    mode_revision: int


@dataclass
class SpeechResetFrame(SystemFrame):
    pass


@dataclass
class SpeechPauseFrame(SystemFrame):
    """Silero's stop edge, held while the turn analyzer decides."""
    last_voiced_ns: int | None


@dataclass
class SpeechEarlyFinalFrame(SystemFrame):
    """Words a flushed copy of the ASR stream added at a pause."""
    text: str
    flush_ms: float


class SpeechInputTiming:
    """Bounded boundary timestamps; NeMo remains the sole turn owner."""

    def __init__(self) -> None:
        self.sequence = 0
        self._active = False
        self._stages: list[dict[str, Any]] = []

    def onset(self, monotonic_ns: int | None = None) -> None:
        if not self._active:
            self._active = True
            self.sequence += 1
            if monotonic_ns is not None:
                self._stages.append({"stage": "speech_onset", "monotonic_ns": monotonic_ns})

    def partial(self) -> None:
        if not self._active:
            self.onset()
        if not any(row["stage"] == "first_partial" for row in self._stages):
            self._stages.append({"stage": "first_partial", "monotonic_ns": time.monotonic_ns()})

    def endpoint(self, last_voiced_ns: int | None = None, endpoint_ns: int | None = None) -> None:
        """Record the last VAD speech frame and the end-of-turn decision."""
        if not self._active:
            return
        self._stages = [row for row in self._stages
                        if row["stage"] not in {"last_voiced", "end_of_turn"}]
        onset = next((row["monotonic_ns"] for row in self._stages
                      if row["stage"] == "speech_onset"), 0)
        if type(last_voiced_ns) is int and last_voiced_ns >= onset:
            self._stages.append({"stage": "last_voiced", "monotonic_ns": last_voiced_ns})
        self._stages.append({"stage": "end_of_turn", "monotonic_ns": endpoint_ns
                             if type(endpoint_ns) is int else time.monotonic_ns()})

    def finish(self) -> dict[str, Any]:
        if not self._active:
            self.onset()
        # The first partial can follow the last voiced frame of a short command.
        stages = sorted(self._stages, key=lambda row: row["monotonic_ns"])
        stages.append({"stage": "speech_final", "monotonic_ns": time.monotonic_ns()})
        self._stages = []
        self._active = False
        return {"speech_sequence": self.sequence, "stages": stages}

    def discard(self) -> None:
        self._stages = []
        self._active = False


class NeMoLocalAudioInputTransport(LocalAudioInputTransport):
    """Leave turn interruption to NeMo without replacing Pipecat capture."""

    def __init__(self, *args: Any, input_channel: str = "mono", playback=None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._input_channel = input_channel
        self._playback = playback
        self._last_level_at = 0.0
        self._last_frame_at = 0.0
        self._stall_watch: asyncio.Task | None = None
        self._capture_active = False
        self._last_voiced_ns: int | None = None
        # With a turn analyzer, Silero's stop edge waits here for its verdict.
        self._held_stop: VADUserStoppedSpeakingFrame | None = None

    async def start(self, frame: StartFrame) -> None:
        await super().start(frame)
        self._last_frame_at = time.monotonic()
        if self._stall_watch is None:
            self._stall_watch = self.create_task(self._watch_capture(), name="capture-stall-watch")

    async def cleanup(self) -> None:
        if self._stall_watch is not None:
            await self.cancel_task(self._stall_watch)
            self._stall_watch = None
        await super().cleanup()

    def _audio_in_callback(self, in_data, frame_count, time_info, status):
        # Stamped on PortAudio's thread: a busy event loop is not a stalled device.
        self._last_frame_at = time.monotonic()
        return super()._audio_in_callback(in_data, frame_count, time_info, status)

    async def _watch_capture(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            silent = time.monotonic() - self._last_frame_at
            if silent >= CAPTURE_STALL_SECS:
                emit("input_stalled", seconds=round(silent, 1))
                return

    async def _vad_analyze(self, audio_frame: InputAudioRawFrame) -> VADState:
        state = await super()._vad_analyze(audio_frame)
        if state == VADState.SPEAKING:
            self._last_voiced_ns = time.monotonic_ns()
        return state

    async def push_frame(self, frame: Frame, direction=FrameDirection.DOWNSTREAM) -> None:
        if (direction is FrameDirection.DOWNSTREAM and self._playback is not None
                and isinstance(frame, (VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame))
                and frame is not self._held_stop):
            # Raw Silero edges, before the turn analyzer holds a stop: barge-in ducking.
            self._playback.owner_voice(isinstance(frame, VADUserStartedSpeakingFrame))
        if direction is FrameDirection.DOWNSTREAM and isinstance(frame, VADUserStartedSpeakingFrame):
            if self._held_stop is not None:
                # Speech resumed inside the turn: NeMo never saw the pause.
                self._held_stop = None
                return
            frame.metadata["obsidience_onset_ns"] = time.monotonic_ns()
        elif direction is FrameDirection.DOWNSTREAM and isinstance(frame, VADUserStoppedSpeakingFrame):
            if self._params.turn_analyzer is not None and frame is not self._held_stop:
                frame.metadata["obsidience_last_voiced_ns"] = self._last_voiced_ns
                self._held_stop = frame
                # ASR may flush an early final while the verdict is pending.
                await super().push_frame(SpeechPauseFrame(self._last_voiced_ns), direction)
                return
            self._held_stop = None
            endpoint_ns = frame.metadata["obsidience_endpoint_ns"] = time.monotonic_ns()
            last_voiced_ns = frame.metadata.setdefault("obsidience_last_voiced_ns", self._last_voiced_ns)
            if self._params.turn_analyzer is not None and type(last_voiced_ns) is int:
                elapsed = (endpoint_ns - last_voiced_ns) / 1e9
                frame.metadata["obsidience_asr_tail_frames"] = max(0, round((ASR_TAIL_SECS - elapsed) / 0.02))
        await super().push_frame(frame, direction)

    async def _handle_prediction_result(self, result) -> None:
        # Metrics are disabled; never send per-pause metrics frames through ASR.
        return

    async def push_audio_frame(self, frame: InputAudioRawFrame) -> None:
        if self._input_channel == "left":
            # This UMA-8's left channel contains the cancelled DSP signal;
            # folding its two USB channels to mono reintroduces speaker echo.
            # Select samples inside the existing frame, before metering/VAD/ASR.
            if frame.num_channels != 2 or len(frame.audio) % 4:
                raise ValueError("UMA-8 capture must provide interleaved stereo PCM")
            frame = InputAudioRawFrame(
                audio=np.frombuffer(frame.audio, dtype="<i2")[::2].tobytes(),
                sample_rate=frame.sample_rate, num_channels=1,
            )
        # Observe the existing captured frame before ASR queues or inference.
        # No PCM is retained or sent to the Harness/UI.
        if self._params.audio_in_enabled and not self._paused:
            now = time.monotonic()
            if now - self._last_level_at >= 0.1:
                emit(
                    "input_level",
                    level=round(calculate_audio_volume(frame.audio, frame.sample_rate), 4),
                )
                self._last_level_at = now
        await super().push_audio_frame(frame)

    async def _handle_user_interruption(
        self, vad_state: VADState, emulated: bool = False,
    ) -> None:
        self._user_speaking = vad_state == VADState.SPEAKING
        if not emulated and self._capture_active != self._user_speaking:
            self._capture_active = self._user_speaking
            emit("input_capture", active=self._capture_active)
        if vad_state == VADState.QUIET and not emulated and self._held_stop is not None:
            # The turn analyzer (or its silence bound, or lost input) ended the turn.
            await self.push_frame(self._held_stop)


class NeMoLocalAudioTransport(LocalAudioTransport):
    def __init__(self, *args, playback=None, input_channel="mono", **kwargs):
        super().__init__(*args, **kwargs)
        self._playback = playback
        self._input_channel = input_channel

    def input(self) -> FrameProcessor:
        if self._input is None:
            self._input = NeMoLocalAudioInputTransport(
                self._pyaudio, self._params, input_channel=self._input_channel, playback=self._playback,
            )
        return self._input

    def output(self) -> FrameProcessor:
        if self._output is None:
            self._output = SpeechTimingAudioOutput(self._pyaudio, self._params, self._playback)
        return self._output


# pipewire-pulse resumes a playback stream that ran dry with a few ms of sound and
# then a hole (15 ms live, 81 ms on a timer-driven sink; 2026-10-19), so every cue and
# reply start after a pause stuttered. Between sounds the stream is kept flowing with
# 10 ms of silence whenever less than KEEPALIVE_LEAD_SECS is queued: no hole, and a
# new sound starts behind at most that much silence (a restarted stream would also
# start cleanly, but becomes a new sink-input that the TV voice router does not follow).
KEEPALIVE_LEAD_SECS = 0.025
ENDING_CUE_GAP_SECS = 0.160
KEEPALIVE_PCM = b"\0" * (TTS_SAMPLE_RATE // 100 * 2)
KEEPALIVE_BUSY_NS = 30_000_000  # Consecutive real writes come < 5 ms apart.
# A blocking write returns once the stream has room, leaving about its buffer queued
# (tlength 60 ms with the Harness drop-in 62-speech-pulse-buffers.conf); a writer idle
# longer than that inside one sound let it play silence (playback_gaps).
STREAM_UNDERRUN_NS = 60_000_000

_WOW_SIDE_TARGETS = frozenset({"squancher", "wow_chat"})
_WOW_SINK_CACHE_TTL_SECS = 20.0
_WOW_SINK_DEFAULT_VOLUME = 0.85
_WOW_SINK_VOLUME_MIN = 0.35
_WOW_SINK_VOLUME_MAX = 1.0
_WOW_SINK_TIMEOUT_SECS = 1.5
_WOW_SINK_CACHE_LOCK = threading.Lock()
_WOW_SINK_CACHE: tuple[float, tuple[str | None, float]] | None = None


def _resolve_wow_audio_sink(*, force: bool = False) -> tuple[str | None, float]:
    """Resolve World of Warcraft's active PipeWire sink name and stream volume."""
    global _WOW_SINK_CACHE
    now = time.monotonic()
    if not force:
        with _WOW_SINK_CACHE_LOCK:
            if _WOW_SINK_CACHE is not None and now < _WOW_SINK_CACHE[0]:
                return _WOW_SINK_CACHE[1]

    sink_name: str | None = None
    volume = _WOW_SINK_DEFAULT_VOLUME

    try:
        inputs_res = subprocess.run(
            ["pactl", "list", "sink-inputs"],
            capture_output=True, text=True, check=False, timeout=_WOW_SINK_TIMEOUT_SECS,
        )
        if inputs_res.returncode == 0 and inputs_res.stdout:
            matched_block: str | None = None
            for block in re.split(r"(?m)^(?=Sink Input #)", inputs_res.stdout):
                if not block.startswith("Sink Input #"):
                    continue
                names = re.findall(r'(?m)^\s*(?:application|node)\.name\s*=\s*"([^"]*)"', block)
                if not any("world of warcraft" in name.casefold() for name in names):
                    continue
                if matched_block is None:
                    matched_block = block
                if re.search(r"(?m)^\s*Corked:\s*no\b", block):
                    matched_block = block
                    break

            if matched_block is not None:
                m_vol = re.search(r"(?m)^\s*Volume:\s*(.+)$", matched_block)
                if m_vol:
                    pcts = [int(p) for p in re.findall(r"/\s*(\d+)%", m_vol.group(1))]
                    if pcts:
                        volume = max(_WOW_SINK_VOLUME_MIN, min(_WOW_SINK_VOLUME_MAX, max(pcts) / 100.0))
                m_sink = re.search(r"(?m)^\s*Sink:\s*(\S+)", matched_block)
                if m_sink:
                    sink_id = m_sink.group(1)
                    sinks_res = subprocess.run(
                        ["pactl", "list", "sinks", "short"],
                        capture_output=True, text=True, check=False, timeout=_WOW_SINK_TIMEOUT_SECS,
                    )
                    if sinks_res.returncode == 0 and sinks_res.stdout:
                        for line in sinks_res.stdout.splitlines():
                            parts = line.split()
                            if len(parts) >= 2 and parts[0] == sink_id:
                                sink_name = parts[1]
                                break
    except (OSError, subprocess.SubprocessError):
        pass

    if not sink_name:
        try:
            default_res = subprocess.run(
                ["pactl", "get-default-sink"],
                capture_output=True, text=True, check=False, timeout=_WOW_SINK_TIMEOUT_SECS,
            )
            if default_res.returncode == 0:
                sink_name = default_res.stdout.strip() or None
        except (OSError, subprocess.SubprocessError):
            pass

    result = (sink_name, volume)
    with _WOW_SINK_CACHE_LOCK:
        _WOW_SINK_CACHE = (time.monotonic() + _WOW_SINK_CACHE_TTL_SECS, result)
    return result


def _reap_proc(proc: subprocess.Popen[bytes], io_lock: threading.Lock) -> None:
    if proc.poll() is None:
        with contextlib.suppress(OSError):
            proc.terminate()
        try:
            proc.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=0.5)
    if io_lock.acquire(timeout=0.2):
        try:
            stdin = proc.stdin
            if stdin is not None and not stdin.closed:
                with contextlib.suppress(OSError):
                    stdin.close()
        finally:
            io_lock.release()


def _write_all(proc: subprocess.Popen[bytes], io_lock: threading.Lock, data: bytes) -> None:
    with io_lock:
        stdin = proc.stdin
        if stdin is None or stdin.closed:
            raise BrokenPipeError("pw-cat stdin closed")
        view = memoryview(data)
        while view:
            written = stdin.write(view)
            if not written:
                raise BrokenPipeError("pw-cat short write")
            view = view[written:]


def _finish_blocking(proc: subprocess.Popen[bytes], io_lock: threading.Lock, timeout: float) -> int | None:
    with io_lock:
        stdin = proc.stdin
        if stdin is not None and not stdin.closed:
            with contextlib.suppress(OSError):
                stdin.close()
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _reap_proc(proc, io_lock)
        return proc.returncode


class _GameSinkPlayer:
    """One PipeWire ``pw-cat`` side-sink stream owned by ``SpeechTimingAudioOutput``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self._proc: subprocess.Popen[bytes] | None = None
        self._io_lock: threading.Lock | None = None
        self._draining: tuple[subprocess.Popen[bytes], threading.Lock] | None = None
        self._sample_rate = 0
        self._num_channels = 0

    @property
    def active(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    async def start(
        self,
        *,
        sample_rate: int = TTS_SAMPLE_RATE,
        num_channels: int = 1,
        media_name: str = "WoW Voice",
    ) -> bool:
        with self._lock:
            if (self._proc is not None and self._proc.poll() is None
                    and self._sample_rate == sample_rate and self._num_channels == num_channels):
                return True
        self.abort()
        with self._lock:
            seq = self._seq
        safe_media = re.sub(r'["{}\r\n\\]', "", media_name).strip() or "WoW Voice"
        props = f'{{ application.name = "Obsidience WoW Voice" media.name = "{safe_media}" }}'

        def _start_sync() -> bool:
            sink_name, volume = _resolve_wow_audio_sink()
            with self._lock:
                if seq != self._seq:
                    return False
            cmd = [
                "pw-cat", "--playback", "--raw",
                "--rate", str(sample_rate),
                "--channels", str(num_channels),
                "--format", "s16",
                "--media-role", "Game",
                "--latency", "120ms",
                "--properties", props,
            ]
            if sink_name:
                cmd += ["--target", sink_name]
            cmd += ["--volume", f"{volume:.2f}", "-"]
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    bufsize=0,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                logger.warning("game-sink pw-cat spawn failed: {}", exc)
                return False
            io_lock = threading.Lock()
            with self._lock:
                if seq != self._seq:
                    reap_now = True
                else:
                    self._proc = proc
                    self._io_lock = io_lock
                    self._sample_rate = sample_rate
                    self._num_channels = num_channels
                    reap_now = False
            if reap_now:
                _reap_proc(proc, io_lock)
                return False
            return True

        try:
            return await asyncio.to_thread(_start_sync)
        except asyncio.CancelledError:
            self.abort()
            raise

    async def write(self, data: bytes) -> bool:
        with self._lock:
            proc = self._proc
            io_lock = self._io_lock
            seq = self._seq
        if proc is None or io_lock is None:
            return False
        if not data:
            return proc.poll() is None
        try:
            await asyncio.to_thread(_write_all, proc, io_lock, data)
            return True
        except asyncio.CancelledError:
            self.abort()
            raise
        except (OSError, ValueError):
            reap: tuple[subprocess.Popen[bytes], threading.Lock] | None = None
            with self._lock:
                if self._seq == seq and self._proc is proc:
                    reap = (proc, io_lock)
                    self._proc = None
                    self._io_lock = None
            if reap is not None:
                _reap_proc(*reap)
            return False

    async def finish(self, timeout: float = 2.0) -> int | None:
        with self._lock:
            proc = self._proc
            io_lock = self._io_lock
            if proc is None or io_lock is None:
                return None
            self._proc = None
            self._io_lock = None
            self._draining = (proc, io_lock)
        try:
            return await asyncio.to_thread(_finish_blocking, proc, io_lock, timeout)
        except asyncio.CancelledError:
            _reap_proc(proc, io_lock)
            raise
        finally:
            with self._lock:
                if self._draining is not None and self._draining[0] is proc:
                    self._draining = None

    def abort(self) -> None:
        with self._lock:
            self._seq += 1
            active = (self._proc, self._io_lock) if self._proc is not None and self._io_lock is not None else None
            self._proc = None
            self._io_lock = None
            draining = self._draining
            self._draining = None
        for item in (active, draining):
            if item is not None:
                _reap_proc(*item)


class SpeechTimingAudioOutput(LocalAudioOutputTransport):
    """Observe the ordered output queue and route WoW-targeted replies to WoW's PipeWire sink."""

    def __init__(self, py_audio, params, playback) -> None:
        super().__init__(py_audio, params)
        self._playback = playback
        self._timing = None
        self._first_write = False
        self._binding = None
        self._echo_part: RenderedSpeechFrame | None = None
        self._cue_binding = None
        self._cue_failed = False
        self._cue_wrote = False
        self._reply_failed = False
        self._last_write_ns = 0
        self._play_end = 0.0
        self._speech_end = 0.0
        self._writing = False
        self._keepalive: asyncio.Task | None = None
        self._gaps: dict | None = None
        self._game_sink = _GameSinkPlayer()
        self._side_reply = False
        self._side_fallback = False
        self._side_last_write_ns = 0
        self._side_play_end = 0.0

    def abort_side_sink(self) -> None:
        self._game_sink.abort()

    async def start(self, frame: StartFrame) -> None:
        await super().start(frame)
        if self._keepalive is None and self._out_stream is not None:
            self._keepalive = self.create_task(self._keep_flowing(), name="speech-output-keepalive")

    async def cleanup(self) -> None:
        self._game_sink.abort()
        if self._keepalive is not None:
            await self.cancel_task(self._keepalive)
            self._keepalive = None
            await asyncio.get_running_loop().run_in_executor(self._executor, lambda: None)
        await super().cleanup()

    async def _keep_flowing(self) -> None:
        loop = asyncio.get_running_loop()
        while self._out_stream is not None:
            lead = self._play_end - time.monotonic()
            if lead > KEEPALIVE_LEAD_SECS:
                await asyncio.sleep(max(0.002, lead - KEEPALIVE_LEAD_SECS))
                continue
            if self._writing or (time.monotonic_ns() - self._last_write_ns < KEEPALIVE_BUSY_NS and any(
                    sender._audio_queue.qsize() for sender in self._media_senders.values())):
                await asyncio.sleep(0.005)
                continue
            await loop.run_in_executor(self._executor, self._out_stream.write, KEEPALIVE_PCM)
            self._play_end = max(self._play_end, time.monotonic()) + 0.010

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        if direction is FrameDirection.DOWNSTREAM and isinstance(frame, (StartInterruptionFrame, CancelFrame)):
            self._game_sink.abort()
        if (direction is FrameDirection.DOWNSTREAM
                and isinstance(frame, StartInterruptionFrame)
                and not frame.metadata.get("obsidience_playback_cancel")
                and self._playback._ready_cue_binding is not None):
            return
        await super().process_frame(frame, direction)
        turn = self._playback._turn_taking
        if (direction is FrameDirection.DOWNSTREAM
                and isinstance(frame, StartInterruptionFrame)
                and not frame.metadata.get("obsidience_playback_cancel")
                and frame.metadata.get("obsidience_wake_ready")
                and turn is not None and turn.mode == "wake"
                and frame.metadata.get("obsidience_mode_revision") == turn.mode_revision
                and (turn._timing is None or (
                    turn._timing.sequence > 0
                    and frame.metadata.get("obsidience_speech_sequence") == turn._timing.sequence))
                and turn._wake_cue_eligible):
            await self._playback.queue_cue(turn._wake_cue_name, self._playback.generation)

    async def push_frame(self, frame: Frame, direction=FrameDirection.DOWNSTREAM) -> None:
        if direction is FrameDirection.DOWNSTREAM and isinstance(frame, RenderedSpeechFrame):
            self._echo_part = frame
            return
        if direction is FrameDirection.DOWNSTREAM and isinstance(frame, CueMarker):
            if not frame.end:
                if (frame.cue_name in {"complete", "follow_up", "error"} and self._binding
                        and (frame.generation, frame.epoch) == (self._binding["generation"], self._binding["epoch"])):
                    deadline = self._speech_end + ENDING_CUE_GAP_SECS
                    while self._playback.cue_current(frame):
                        remaining = deadline - max(time.monotonic(), self._play_end)
                        if remaining <= 0:
                            break
                        await asyncio.sleep(remaining)
                self._gaps_start("cue", frame.cue_name)
                self._cue_binding = frame
                self._cue_failed = False
                self._cue_wrote = False
                if frame.cue_name in OPENING_CUES and self._playback.cue_current(frame):
                    self._playback._ready_cue_binding = (frame.generation, frame.epoch)
                if (frame.cue_name in OPENING_CUES
                        and self._playback._pending_ready_cue_binding == (frame.generation, frame.epoch)):
                    self._playback._pending_ready_cue_binding = None
            elif self._cue_binding is not None and self._playback.cue_current(frame) and not self._cue_failed and self._cue_wrote:
                emit("cue_finished", name=frame.cue_name, generation=frame.generation, epoch=frame.epoch)
                if frame.cue_name == "follow_up" and self._playback._turn_taking is not None:
                    self._playback._turn_taking.open_follow_up((frame.generation, frame.epoch), finished=True)
            if frame.end:
                self._gaps_report()
                if (frame.cue_name in OPENING_CUES
                        and self._playback._ready_cue_binding == (frame.generation, frame.epoch)):
                    self._playback._ready_cue_binding = None
                self._cue_binding = None
        elif direction is FrameDirection.DOWNSTREAM and isinstance(frame, ReplyFinished):
            self._gaps_report()
            name = self._playback.reply_finished(frame.binding, frame.successful)
            if self._game_sink.active and not self._playback._chunks:
                await self._game_sink.finish()
            if name and not self._reply_failed:
                await self._playback.close_reply(name, frame.binding["generation"])
        if direction is FrameDirection.DOWNSTREAM and isinstance(frame, TTSStartedFrame):
            binding = frame.metadata.get("obsidience_output")
            new_reply = not _same_reply(binding, self._binding)
            if new_reply:
                self._game_sink.abort()
                self._reply_failed = False
                self._speech_end = 0.0
                self._side_play_end = 0.0
                self._side_fallback = False
            if new_reply or self._gaps is None:
                self._gaps_start("reply", "")
            else:
                self._gaps["armed"] = False
            self._timing = frame.metadata.get("obsidience_timing")
            self._binding = binding
            self._first_write = False
            target = binding.get("target") if isinstance(binding, dict) else None
            self._side_reply = target in _WOW_SIDE_TARGETS
            if (self._side_reply and not self._side_fallback and not self._game_sink.active
                    and binding is not None and self._playback is not None
                    and (binding["generation"], binding["epoch"])
                    == (self._playback.generation, self._playback.epoch)):
                media_name = "Squancher" if target == "squancher" else "WoW Chat"
                started_ok = await self._game_sink.start(
                    sample_rate=self._sample_rate or TTS_SAMPLE_RATE,
                    num_channels=self._params.audio_out_channels,
                    media_name=media_name,
                )
                if not started_ok and (binding["generation"], binding["epoch"]) == (
                    self._playback.generation, self._playback.epoch
                ):
                    logger.warning("game-sink pw-cat start failed; falling back to desk audio")
                    self._side_fallback = True
        elif direction is FrameDirection.DOWNSTREAM and isinstance(frame, (TTSStoppedFrame, BotStoppedSpeakingFrame)):
            if not (isinstance(frame, TTSStoppedFrame) and self._playback.reply_continues(self._binding)):
                if isinstance(frame, TTSStoppedFrame) and self._side_reply:
                    await self._game_sink.finish()
                self._output_level("idle", 0.0)
        await super().push_frame(frame, direction)

    def _gaps_start(self, unit: str, name: str) -> None:
        self._gaps_report()
        self._gaps = {"unit": unit, "name": name, "armed": False, "frames": 0,
                      "count": 0, "ms": 0.0, "max_ms": 0.0, "writer_late": 0}

    def _gaps_note(self, frame, idle_ns: int) -> None:
        gaps = self._gaps
        if gaps is not None:
            if gaps["armed"] and idle_ns > STREAM_UNDERRUN_NS:
                late = (idle_ns - STREAM_UNDERRUN_NS) / 1e6
                gaps["count"] += 1
                gaps["ms"] += late
                gaps["max_ms"] = max(gaps["max_ms"], late)
                sender = self._media_senders.get(frame.transport_destination)
                if sender is not None and sender._audio_queue.qsize() > 0:
                    gaps["writer_late"] += 1
            gaps["armed"] = True
            gaps["frames"] += 1

    def _gaps_report(self) -> None:
        gaps, self._gaps = self._gaps, None
        if gaps is not None and gaps["frames"]:
            emit("playback_gaps", unit=gaps["unit"], name=gaps["name"], frames=gaps["frames"],
                 count=gaps["count"], gap_ms=round(gaps["ms"], 1), max_ms=round(gaps["max_ms"], 1),
                 writer_late=gaps["writer_late"])

    def _output_level(self, status: str, level: float) -> None:
        binding = self._binding
        if (binding is not None and self._playback is not None
                and (binding["generation"], binding["epoch"])
                == (self._playback.generation, self._playback.epoch)):
            emit("output_audio", playback_id=binding["playback_id"],
                 generation=binding["generation"], status=status, level=round(level, 4))

    async def write_audio_frame(self, frame) -> bool:
        is_cue = isinstance(frame, CueAudioFrame)
        cue_marker = self._cue_binding if is_cue else None
        if is_cue and (cue_marker is None or not self._playback.cue_current(cue_marker)):
            return False
        timing = self._timing
        binding = self._binding or (
            frame.metadata.get("obsidience_output") if isinstance(frame.metadata, dict) else None
        )
        def current_reply() -> bool:
            return (binding is not None and self._playback is not None
                    and (binding["generation"], binding["epoch"])
                    == (self._playback.generation, self._playback.epoch))
        if isinstance(frame, TTSAudioRawFrame) and not current_reply():
            if self._game_sink.active:
                self._game_sink.abort()
            return False
        if isinstance(frame, TTSAudioRawFrame) and self._playback is not None:
            held = time.monotonic_ns()
            await self._playback.barge_in_audio(frame, lambda: self._output_level("idle", 0.0))
            if not current_reply():
                if self._game_sink.active:
                    self._game_sink.abort()
                return False
            if self._gaps is not None and time.monotonic_ns() - held >= BARGE_IN_POLL_SECS * 1e9:
                self._gaps["armed"] = False
        target = binding.get("target") if isinstance(binding, dict) else None
        use_side = (not is_cue and isinstance(frame, TTSAudioRawFrame)
                    and target in _WOW_SIDE_TARGETS and not self._side_fallback)
        start = time.monotonic()
        written = False
        side_idle_ns = 0
        idle_ns = 0
        if use_side:
            if not self._game_sink.active:
                media_name = "Squancher" if target == "squancher" else "WoW Chat"
                started_ok = await self._game_sink.start(
                    sample_rate=frame.sample_rate,
                    num_channels=frame.num_channels,
                    media_name=media_name,
                )
                if not started_ok:
                    if not current_reply():
                        return False
                    logger.warning("game-sink pw-cat start failed; falling back to desk audio")
                    self._side_fallback = True
                    use_side = False
            if use_side:
                side_idle_ns = time.monotonic_ns() - self._side_last_write_ns
                start = time.monotonic()
                if await self._game_sink.write(frame.audio):
                    written = True
                elif not current_reply():
                    return False
                else:
                    logger.warning("game-sink pw-cat write failed; falling back to desk audio")
                    self._side_fallback = True
                    use_side = False
        if not use_side:
            idle_ns = time.monotonic_ns() - self._last_write_ns
            start = time.monotonic()
            self._writing = True
            try:
                written = await super().write_audio_frame(frame)
            except Exception:
                if is_cue:
                    if self._cue_binding is cue_marker:
                        self._cue_failed = True
                    if (cue_marker.cue_name == "follow_up"
                            and self._playback._turn_taking is not None):
                        self._playback._turn_taking.close_follow_up(
                            "cue_failed", reply=(cue_marker.generation, cue_marker.epoch))
                else:
                    self._reply_failed = True
                if not is_cue and current_reply():
                    self._playback.cancel_cues()
                if not is_cue:
                    self._output_level("idle", 0.0)
                raise
            finally:
                self._writing = False
        if is_cue and (self._cue_binding is not cue_marker or not self._playback.cue_current(cue_marker)):
            return written
        if written:
            dur = len(frame.audio) / (2 * frame.sample_rate * frame.num_channels)
            if use_side:
                self._gaps_note(frame, side_idle_ns)
                self._side_last_write_ns = time.monotonic_ns()
                self._side_play_end = max(self._side_play_end, start) + dur
            else:
                self._gaps_note(frame, idle_ns)
                self._last_write_ns = time.monotonic_ns()
                self._play_end = max(self._play_end, start) + dur
        if not written:
            if is_cue:
                self._cue_failed = True
                if (cue_marker.cue_name == "follow_up"
                        and self._playback._turn_taking is not None):
                    self._playback._turn_taking.close_follow_up(
                        "cue_failed", reply=(cue_marker.generation, cue_marker.epoch))
            else:
                self._reply_failed = True
                if current_reply():
                    self._playback.cancel_cues()
        if is_cue:
            if written and not self._cue_wrote:
                marker = self._cue_binding
                self._cue_wrote = True
                emit("cue_started", name=marker.cue_name, generation=marker.generation, epoch=marker.epoch)
                if marker.cue_name == "follow_up" and self._playback._turn_taking is not None:
                    self._playback._turn_taking.open_follow_up((marker.generation, marker.epoch))
            return written
        if (written and not self._first_write and self._playback is not None
                and not isinstance(frame, SentencePauseFrame)):
            self._first_write = True
            self._playback.record_timing("first_output_write", timing, since="first_pcm_ns")
            if not use_side and self._out_stream is not None:
                self._playback.record_timing("output_latency", timing,
                                             duration_ms=self._out_stream.get_output_latency() * 1000)
            self._playback.chunk_audible(binding)
        if written and isinstance(frame, TTSAudioRawFrame):
            if not isinstance(frame, SentencePauseFrame):
                self._speech_end = self._side_play_end if use_side else self._play_end
                part, self._echo_part = self._echo_part, None
                if part is not None:
                    self._playback.echo_audible(part.binding, part.text)
                self._playback.echo_written(binding)
            samples = np.frombuffer(frame.audio, dtype="<i2").astype(np.float32)
            rms = float(np.sqrt(np.mean(samples * samples))) / 32768.0 if samples.size else 0.0
            self._output_level("speaking", min(1.0, 3.0 * rms ** 0.65))
        return written


def _same_reply(a, b) -> bool:
    return (isinstance(a, dict) and isinstance(b, dict)
            and all(a.get(key) == b.get(key) for key in ("generation", "epoch", "playback_id")))


_EMIT_QUEUE: queue.SimpleQueue = queue.SimpleQueue()
_EMIT_THREAD: threading.Thread | None = None
_EMIT_LOCK = threading.Lock()


def _emit_writer() -> None:
    while (line := _EMIT_QUEUE.get()) is not None:
        try:
            sys.stdout.write(line)
            sys.stdout.flush()
        except (OSError, ValueError):
            return


def _drain_emits() -> None:
    thread = _EMIT_THREAD
    if thread is not None and thread.is_alive():
        _EMIT_QUEUE.put(None)
        thread.join(2.0)


def emit(kind: str, **payload: Any) -> None:
    global _EMIT_THREAD
    if _EMIT_THREAD is None:
        with _EMIT_LOCK:
            if _EMIT_THREAD is None:
                _EMIT_THREAD = threading.Thread(target=_emit_writer, name="speech-events", daemon=True)
                _EMIT_THREAD.start()
                atexit.register(_drain_emits)
    _EMIT_QUEUE.put(json.dumps({"type": kind, **payload}, ensure_ascii=False) + "\n")


def phrase_file_lines(path) -> list[str]:
    """One phrase per line ('#' comments), whitespace-normalized; a missing file is empty."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines() if path else []
    except FileNotFoundError:
        lines = []
    phrases = []
    for line in lines:
        line = " ".join(line.split())
        if line and not line.startswith("#") and len(line) <= 80:
            phrases.append(line)
    return phrases


def _parse_desk_agents(raw_specs: list[str] | tuple[str, ...] | None) -> list[dict[str, Any]]:
    """Parse --desk-agent JSON specs for secondary desk wake identities."""
    agents: list[dict[str, Any]] = []
    for raw in raw_specs or ():
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        name = str(data.get("name") or "").strip().lower()
        wake_word = str(data.get("wake_word") or "").strip()
        if not name or name == "executive" or not wake_word:
            continue
        aliases = tuple(str(a).strip() for a in (data.get("wake_aliases") or ()) if str(a).strip())
        explicit_aliases = tuple(
            str(a).strip() for a in (data.get("wake_explicit_aliases") or ()) if str(a).strip()
        )
        agents.append({
            "name": name,
            "wake_word": wake_word,
            "wake_aliases": aliases,
            "wake_explicit_aliases": explicit_aliases,
        })
    return agents


def load_boost_phrases(path, wake_word: str, extra_phrases: tuple[str, ...] = ()) -> list[str]:
    """The wake word plus optional desk-agent names and a bounded, de-duplicated phrase file."""
    phrases = [wake_word, wake_word.lower(), *extra_phrases, *phrase_file_lines(path)]
    return list(dict.fromkeys(p for p in phrases if p))[:ASR_PHRASES_MAX]


def phrase_decoding(source, phrases: list[str], *, alpha: float = ASR_BOOST_ALPHA):
    """Greedy label-looping RNNT decoding (CUDA-graph decoder) with GPU-PB.

    Without phrases it is the same greedy search as NeMo's legacy decoder,
    batched on the GPU without per-symbol host synchronization. Per-frame
    alignment logits cost 3 ms per step here (0.5 ms without); StreamingASR
    reads token ids instead.
    """
    model = source.asr_model
    config = copy.deepcopy(model.decoding.cfg)
    with open_dict(config):
        config.preserve_alignments = False
        config.strategy = "greedy_batch"
        config.greedy.loop_labels = True
        config.greedy.use_cuda_graph_decoder = True
        config.greedy.enable_per_stream_biasing = False
        if phrases:
            config.greedy.boosting_tree = OmegaConf.structured(BoostingTreeModelConfig(
                key_phrases_list=list(phrases), use_triton=str(source.device).startswith("cuda"),
            ))
            config.greedy.boosting_tree_alpha = alpha
    decoding = RNNTBPEDecoding(config, model.decoder, model.joint, source.tokenizer)
    # NeMo's default "full_graph" mode captures the label loop as conditional
    # nodes whose bodies run on their own streams (with_conditional_node), so
    # the body temporaries are allocated outside the graph's memory pool, freed
    # right after capture and unmapped by the next capture's empty_cache (every
    # later phrase decoding, encoder graph or longer remainder). Replaying the
    # graph then writes to unmapped memory: Xid 31 and a dead CUDA context
    # (NVIDIA-NeMo/Speech #16325, #14727). Partial graphs capture each loop
    # stage on one stream and keep the GPU label loop; only the loop tests
    # synchronize with the host.
    decoding.decoding.decoding_computer.force_cuda_graphs_mode("no_while_loops")
    return decoding


class StreamingASR(NemoStreamingASRService):
    """NeMo's legacy cache-aware stream whose encoder may run in bfloat16.

    Encoder weights, caches and stored log-mel features share the encoder's
    dtype; the RNNT decoder and joint keep float32, so encoder output is cast
    at that boundary. ``phrase_decoding`` (shared, stateless between calls)
    replaces the legacy per-symbol greedy loop. Stream state is unchanged
    otherwise.
    """

    phrase_decoding = None

    def _reset_cache(self) -> None:
        dtype = next(self.asr_model.encoder.parameters()).dtype
        (self._cache_last_channel, self._cache_last_time,
         self._cache_last_channel_len) = self.asr_model.encoder.get_initial_cache_state(1, dtype=dtype)

    def new_feature_buffer(self) -> CacheFeatureBufferer:
        buffer = CacheFeatureBufferer(
            sample_rate=SAMPLE_RATE, buffer_size_in_secs=self.buffer_size_in_secs,
            chunk_size_in_secs=self.chunk_size_in_secs,
            preprocessor_cfg=self.asr_model.cfg.preprocessor, device=self.device,
        )
        # Features are computed in float32 and stored at encoder precision.
        buffer.feature_buffer = buffer.feature_buffer.to(next(self.asr_model.encoder.parameters()).dtype)
        return buffer

    def _get_best_hypothesis(self, encoded, encoded_len, partial_hypotheses=None):
        encoded = encoded.to(next(self.asr_model.joint.parameters()).dtype)
        if self.phrase_decoding is None:
            return super()._get_best_hypothesis(encoded, encoded_len, partial_hypotheses)
        # Batched NeMo merges continuation text, whereas the streaming adapter
        # consumes per-chunk alignments. Keep only recurrent predictor/boosting
        # state between chunks so neither words nor alignment history repeat.
        previous = [Hypothesis(score=0.0, y_sequence=[], timestamp=[], dec_state=hyp.dec_state)
                    for hyp in partial_hypotheses] if partial_hypotheses else None
        hypotheses = self.phrase_decoding.rnnt_decoder_predictions_tensor(
            encoded, encoded_len, return_hypotheses=True, partial_hypotheses=previous,
        )
        for hyp in hypotheses:
            # This chunk's token ids where transcribe() reads alignments.
            hyp.alignments = [[(None, int(token))] for token in hyp.y_sequence]
        return hypotheses

    def _get_tokens_and_probs_from_alignments(self, alignments):
        if self.phrase_decoding is None:
            return super()._get_tokens_and_probs_from_alignments(alignments)
        # Probabilities only scored EOU/EOB tokens, which this model never emits.
        tokens = [token for frame in alignments for _, token in frame if token != self.blank_id]
        return tokens, [1.0] * len(tokens)

    def transcribe_final(self, audio: bytes) -> ASRResult:
        """Decode an utterance's remaining audio in one encoder call.

        NeMo's final-chunk path (keep_all_outputs): the pre-encode cache and the
        pending lookahead frame from the feature buffer, then the remainder's
        features. Its text continues the hypothesis; the caller then resets.
        """
        started = time.time()
        buffer = self._audio_buffer
        samples = torch.from_numpy(np.frombuffer(audio, dtype=np.int16).astype(np.float32) / 32768.0)
        look_back = buffer.n_chunk_look_back
        frames = len(samples) // look_back
        # As CacheFeatureBufferer.update, for a longer chunk: drop the incomplete last frame.
        features = buffer.preprocess(torch.cat([buffer.sample_buffer.sample_buffer[-look_back:], samples]))
        features = features[:, :frames + 1][:, -frames:]
        keep = self.pre_encode_cache_size + buffer.feature_chunk_len
        signal = torch.cat([buffer.feature_buffer[:, -keep:], features.to(buffer.feature_buffer.dtype)], dim=1)
        with torch.no_grad():
            encoded, encoded_len, *_ = self.asr_model.encoder.cache_aware_stream_step(
                processed_signal=signal.unsqueeze(0),
                processed_signal_length=torch.tensor([signal.shape[1]], device=signal.device),
                cache_last_channel=self._cache_last_channel, cache_last_time=self._cache_last_time,
                cache_last_channel_len=self._cache_last_channel_len,
                keep_all_outputs=True, drop_extra_pre_encoded=self.drop_extra_pre_encoded,
            )
        best = self._get_best_hypothesis(encoded, encoded_len, partial_hypotheses=self._previous_hypotheses)
        tokens, _ = self._get_tokens_and_probs_from_alignments(best[0].alignments)
        return ASRResult(text=self.get_text_from_tokens(tokens), is_final=False,
                         processing_time=time.time() - started)


def fork_stream(source: StreamingASR) -> StreamingASR:
    """Copy one stream's mutable decoding state; weights and decoders stay shared."""
    result = copy.copy(source)
    buffer = result._audio_buffer = copy.copy(source._audio_buffer)
    buffer.sample_buffer = copy.copy(source._audio_buffer.sample_buffer)
    buffer.sample_buffer.sample_buffer = source._audio_buffer.sample_buffer.sample_buffer.clone()
    buffer.feature_buffer = source._audio_buffer.feature_buffer.clone()
    result._cache_last_channel = source._cache_last_channel.clone()
    result._cache_last_time = source._cache_last_time.clone()
    result._cache_last_channel_len = source._cache_last_channel_len.clone()
    # NeMo's legacy greedy decoder appends to a partial hypothesis's token list.
    result._previous_hypotheses = [
        Hypothesis(score=hyp.score, y_sequence=list(hyp.y_sequence), timestamp=list(hyp.timestamp),
                   dec_state=hyp.dec_state, last_token=hyp.last_token)
        for hyp in source._previous_hypotheses]
    return result


def final_batches(service: StreamingASR) -> int:
    """Batches in the longest end-of-turn remainder: pending frames plus the tail."""
    return int(ASR_TAIL_SECS / service.chunk_size_in_secs) + 2


def desktop_asr(model: str, *, device: str, dtype: str = "bfloat16",
                phrases: list[str] | None = None, boost_alpha: float = ASR_BOOST_ALPHA) -> StreamingASR:
    """Load, cast, place and warm the one shared ASR model before any capture.

    Restoring straight onto the GPU briefly held a second copy of the weights
    (4.7 GiB reserved on the RTX 4000 shared with Gemma), so restore on the
    CPU, cast the encoder, then move once. Encoder CUDA graphs are captured
    here before the first capture.
    """
    service = StreamingASR(model, [70, 1], device="cpu", decoder_type="rnnt", frame_len_in_secs=0.08)
    service.asr_model.encoder.to(ASR_DTYPES[dtype])
    if device != "cpu":
        service.asr_model.to(device)
        service.device = device
    service._audio_buffer = service.new_feature_buffer()
    service.phrase_decoding = (phrase_decoding(service, phrases, alpha=boost_alpha)
                               if phrases is not None else None)
    service.reset_state()  # Caches at the placed device and dtype.
    if device.startswith("cuda"):
        # Ada tensor cores for the float32 parts before graph capture.
        torch.backends.cuda.matmul.fp32_precision = "tf32"
        graphs = service.asr_model.encoder.set_streaming_cuda_graphs()
        silence = bytes(round(SAMPLE_RATE * service.chunk_size_in_secs) * 2)
        with torch.inference_mode():
            # Native capture follows three eager steps; include a later replay.
            # Silence also captures the decoder graphs, first chunk then continuation.
            for _ in range(graphs.warmup_steps + 2):
                service.transcribe(silence)
            # The longest end-of-turn remainder sizes the decoder's graphs once.
            service.transcribe_final(silence * final_batches(service))
        torch.cuda.synchronize(device)
    service.reset_state()
    return service


class UtteranceNeMoSTTService(NemoSTTService):
    """Start voiced utterances with fresh ASR context and their onset audio."""

    def __init__(self, *, reset_on_vad_onset: bool = True, silence_gate: bool = False,
                 asr_dtype: str = "bfloat16", boost_phrases: list[str] | None = None,
                 early_final: bool = False, **kwargs: Any) -> None:
        # Read by _load_model during NeMo's constructor.
        self._asr_dtype, self._boost_phrases = asr_dtype, boost_phrases
        super().__init__(**kwargs)
        self._reset_on_vad_onset = reset_on_vad_onset
        self._early_final = early_final
        # The gate relies on the onset reset and pre-roll replay below.
        self._silence_gate = silence_gate and reset_on_vad_onset
        self._asr_hold_until = 0.0
        self._asr_gated = False
        self._preroll = bytearray()
        self._recognized_since_stop = False

    async def _run_model(self, call, *args):
        # NemoSTTService._transcribe's lock and native-work drain, for other stream calls.
        async with self._model_lock:
            inference = asyncio.create_task(asyncio.to_thread(call, *args))
            try:
                return await asyncio.shield(inference)
            except asyncio.CancelledError:
                while not inference.done():
                    try:
                        await asyncio.shield(inference)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if not inference.cancelled():
                    inference.exception()  # Retrieve an error without replacing cancellation.
                raise

    async def _push_transcript(self, text: str) -> None:
        # As NemoSTTService.run_stt pushes a step's text.
        if text:
            language = self._params.language
            await self.push_frame(InterimTranscriptionFrame(
                text, "", time_now_iso8601(), language, result={"text": text}))
            await self._handle_transcription(transcript=text, is_final=False, language=language)

    def _load_model(self) -> None:
        self._model = desktop_asr(self._model_name, device=self._device, dtype=self._asr_dtype,
                                  phrases=self._boost_phrases)

    async def _handle_transcription(self, transcript, is_final, language=None):
        if transcript.strip():
            self._recognized_since_stop = True
            self._asr_hold_until = time.monotonic() + ASR_SILENCE_HOLD_SECS
        await super()._handle_transcription(transcript, is_final, language)

    async def process_audio_frame(self, frame, direction) -> None:
        if self._reset_on_vad_onset and not self._is_vad_active:
            # 320 ms of mono s16/16 kHz, including the first 100 ms before
            # Silero confirms onset. Never retain an unbounded idle recording.
            self._preroll.extend(frame.audio)
            del self._preroll[:-10_240]
            if self._silence_gate and time.monotonic() >= self._asr_hold_until:
                # Sustained silence: the pre-roll alone feeds the next onset.
                self._asr_gated = True
                return
        # Preserve recognition when quiet speech falls below VAD confidence.
        self._asr_gated = False
        await super().process_audio_frame(frame, direction)

    async def _flush_early(self, last_voiced_ns: int, direction: FrameDirection) -> None:
        # The end-of-turn tail on a copy: the live stream keeps its audio and state.
        elapsed = (time.monotonic_ns() - last_voiced_ns) / 1e9
        tail = max(0, round((ASR_TAIL_SECS - elapsed) / 0.02))
        tail += -(len(self.audio_buffer) + tail) % self._params.buffer_size
        remainder = b"".join(self.audio_buffer) + b"\0" * (640 * tail)
        started = time.perf_counter()
        result = await self._run_model(lambda: fork_stream(self._model).transcribe_final(remainder))
        await self.push_frame(SpeechEarlyFinalFrame(
            result.text, round((time.perf_counter() - started) * 1000, 1)), direction)

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        if isinstance(frame, SpeechPauseFrame):
            if self._early_final and self._is_vad_active and type(frame.last_voiced_ns) is int:
                await self._flush_early(frame.last_voiced_ns, direction)
            return
        if isinstance(frame, VADUserStartedSpeakingFrame):
            preroll = bytes(self._preroll)
            self._preroll.clear()
            # Long silence suppresses short words in this streaming model.
            # Reset at actual onset, but never replay text already recognized
            # before VAD: that existing unvoiced path owns the utterance. Gated
            # silence broke the decoder's audio continuity and outlasted the
            # pre-roll, so it always starts fresh.
            reset = (self._reset_on_vad_onset and not self._is_vad_active
                     and (not self._recognized_since_stop or self._asr_gated))
            if reset:
                async with self._model_lock:
                    self._model.reset_state()
                self.audio_buffer.clear()
                self._recognized_since_stop = False
            await super().process_frame(frame, direction)
            if reset:
                # Keep NeMo's existing 4 x 20 ms batching and encoder shift.
                for offset in range(0, len(preroll), 640):
                    await super().process_audio_frame(
                        InputAudioRawFrame(preroll[offset:offset + 640], SAMPLE_RATE, 1),
                        direction,
                    )
            return
        if isinstance(frame, VADUserStoppedSpeakingFrame):
            tail = frame.metadata.get("obsidience_asr_tail_frames", 0)
            if tail > 0:
                # Complete whole 80 ms batches so every silent frame is decoded,
                # then decode pending frames and silence in one encoder call.
                tail += -(len(self.audio_buffer) + tail) % self._params.buffer_size
                remainder = b"".join(self.audio_buffer) + b"\0" * (640 * tail)
                self.audio_buffer.clear()
                result = await self._run_model(self._model.transcribe_final, remainder)
                await self._push_transcript(result.text)
        await super().process_frame(frame, direction)
        if isinstance(frame, VADUserStoppedSpeakingFrame):
            # NeMo resets its caches on this same edge. Partial batches belong
            # to that finished utterance, never to the next one.
            self.audio_buffer.clear()
            self._recognized_since_stop = False
            self._asr_hold_until = time.monotonic() + ASR_SILENCE_HOLD_SECS
        if isinstance(frame, (VADUserStoppedSpeakingFrame, ListeningModeFrame,
                              EndFrame, CancelFrame)):
            self._preroll.clear()


class ObsidienceNeMoTurnTakingService(NeMoTurnTakingService):
    """Close recognized and empty VAD turns without leaving speech latched."""

    _segment_start_only = True

    def __init__(self, *, timing: SpeechInputTiming | None = None,
                 playback: PlaybackCommands | None = None,
                 mode: str = "realtime", mode_revision: int = 0,
                 wake_word: str = "Computer", wake_aliases: tuple[str, ...] = (), wake_anchor: bool = False,
                 smart_turn: bool = False, semantic_turns: bool = False, event_sink=None,
                 wake_spotter=None,
                 wake_explicit_aliases: tuple[str, ...] = (),
                 desk_agents: tuple[dict[str, Any], ...] = (), **kwargs: Any) -> None:
        super().__init__(enable_direct_mode=True, **kwargs)
        self._timing = timing
        self._emit = event_sink or emit
        self._playback = playback
        self._smart_turn = smart_turn
        self._semantic_turns = semantic_turns
        self._semantic_text = ""
        self._semantic_timing: dict | None = None
        self._segment_readdress = False
        self._semantic_readdressed = False
        self._candidate_revision = 0
        self._candidate_sequence = 0
        self._candidate_ready = False
        self._transcript_timeout: asyncio.Task[None] | None = None
        self.mode = mode
        self.mode_revision = mode_revision
        self._wake_pattern, self._wake_explicit_pattern = wake_patterns(
            wake_word, wake_aliases, wake_anchor, wake_explicit_aliases)
        self._desk_agents: list[tuple[str, re.Pattern, re.Pattern]] = [
            (
                agent["name"],
                *wake_patterns(
                    agent["wake_word"],
                    agent.get("wake_aliases", ()),
                    False,
                    agent.get("wake_explicit_aliases", ()),
                ),
            )
            for agent in desk_agents
            if isinstance(agent, dict) and agent.get("name") and agent.get("wake_word")
        ]
        self._desk_agent_prefix_tails: dict[str, list[tuple[str, str]]] = {}
        for agent in desk_agents:
            if not (isinstance(agent, dict) and agent.get("name") and agent.get("wake_word")):
                continue
            canon = str(agent["wake_word"]).strip()
            canon_low = canon.casefold()
            pairs: list[tuple[str, str]] = []
            for alias in (*(agent.get("wake_aliases") or ()), *(agent.get("wake_explicit_aliases") or ())):
                al = str(alias).strip()
                if al and len(al) < len(canon) and canon_low.startswith(al.casefold()):
                    tail = canon[len(al):].strip()
                    if tail:
                        pairs.append((al.casefold(), tail))
            if pairs:
                self._desk_agent_prefix_tails[agent["name"]] = pairs
        self._wake_tail_re: re.Pattern | None = None
        self._wake_tail_until: float = 0.0
        self._wake_target = "executive"
        self._pending_wake_target = "executive"
        self._wake_prefix = ""
        self._wake_prefix_truncated = False
        self._wake_address: int | None = 0
        self._wake_scanned = 0
        self._wake_pending = False
        self._wake_heard_at: float | None = None
        self._wake_confirm: asyncio.Task[None] | None = None
        self._wake_open = False
        self._wake_opened_at = 0.0
        self._semantic_segments = 0
        self._wake_timeout: asyncio.Task[None] | None = None
        self._mode_waiting_for_stop = False
        self._wake_cue_eligible = False
        self._wake_cue_offered = False
        self._wake_cue_name = "ready"
        self._wake_spotter = wake_spotter
        self._wake_spot_score: float | None = None
        self._wake_spotted = False
        self._segment_onset_at = 0.0
        self._completed_pushed = False
        self._desktop_barge_in = False
        self._desktop_onset_reply: tuple[int, int] | None = None
        self._desktop_input_generation: int | None = None
        self._desktop_interrupted_reply: dict = {}
        self._follow_up_reply: tuple[int, int] | None = None
        self._follow_up_until = 0.0
        self._follow_up_wait_secs = float(WAKE_COMMAND_WAIT_SECS)
        self._follow_up_question = ""
        self._follow_up_target = "executive"
        self._follow_up_open = False
        self._follow_up_opened_at = 0.0
        self._follow_up_mode_revision = mode_revision
        self._follow_up_timeout: asyncio.Task[None] | None = None
        self._desktop_echo_text = ""
        self._desktop_echo_reference: tuple[str, ...] = ()
        self._desktop_echo_binding: tuple[int, int] | None = None
        self._desktop_echo_decided = False
        self._desktop_echo_only = False
        self._desktop_echo_command_at: int | None = None

    def _reset_desktop_echo(self) -> None:
        self._desktop_echo_text = ""
        self._desktop_echo_reference = ()
        self._desktop_echo_binding = None
        self._desktop_echo_decided = False
        self._desktop_echo_only = False
        self._desktop_echo_command_at = None

    def _defer_desktop_echo(self, text: str) -> str | None:
        playback = self._playback
        if (playback is None or self._desktop_echo_decided
                or self._have_sent_user_started_speaking or self._semantic_text):
            return text
        binding = (playback.generation, playback.epoch)
        if self._desktop_echo_binding is not None and self._desktop_echo_binding != binding:
            self._reset_desktop_echo()
        candidate = self._desktop_echo_text + text
        if self._desktop_echo_text:
            boundary = (self._desktop_echo_command_at if self._desktop_echo_command_at is not None
                        else len(self._desktop_echo_text))
            suffix = candidate[boundary:].lstrip(WAKE_STRIP)
            addressed, _, _, _ = classify_wake(suffix, None, 0, self._wake_explicit_pattern,
                                                 segment_start_only=True)
            if self._stop_control(suffix, strip_address=False) or addressed in {"accept", "pending"}:
                self._desktop_echo_decided = True
                self._desktop_echo_only = False
                self._desktop_echo_text = ""
                return suffix
        decision, _, _, _ = classify_wake(candidate, 0, 0, self._wake_explicit_pattern,
                                           segment_start_only=True)
        words = _echo_words(candidate)
        references = playback.echo_references()
        if self._desktop_echo_binding == binding and self._desktop_echo_reference:
            references.append(self._desktop_echo_reference)
        question = _echo_words(self._follow_up_question)
        if (words and self._fresh_question_answer()
                and not any(_echo_prefix(words, ref[:len(words)]) for ref in [*references, question])):
            self._desktop_echo_decided = True
            self._desktop_echo_only = False
            self._desktop_echo_text = ""
            return candidate
        reference = next((ref for ref in references if _echo_prefix(words, ref)), None)
        if reference is not None and decision not in {"accept", "pending"} and not self._stop_control(candidate):
            self._desktop_echo_text = candidate
            self._desktop_echo_reference = reference
            self._desktop_echo_binding = binding
            self._desktop_echo_command_at = None
            self._desktop_echo_only = True
            playback.end_barge_in("echo")
            return None
        if self._desktop_echo_text:
            suffix_words = " ".join(_echo_words(suffix))
            if suffix_words and any(control.startswith(suffix_words + " ") for control in STOP_CONTROLS):
                self._desktop_echo_command_at = boundary
                self._desktop_echo_text = candidate
                self._desktop_echo_only = True
                playback.end_barge_in("echo")
                return None
        self._desktop_echo_text = ""
        self._desktop_echo_command_at = None
        self._desktop_echo_decided = True
        self._desktop_echo_only = False
        return candidate

    def _desktop_floor_open(self) -> bool:
        playback = self._playback
        return bool(playback is not None and (
            playback._reply_active
            or self._desktop_onset_reply == (playback.generation, playback.epoch)
            or (self._follow_up_reply == (playback.generation, playback.epoch)
                and time.monotonic() < self._follow_up_until)))

    def waiting_for_wake(self) -> bool:
        return (self.mode == "wake" and not self._wake_open and not self._wake_spotted
                and not self._semantic_text and not self._desktop_floor_open())

    def _stop_control(self, text: str, *, strip_address: bool = True) -> bool:
        if self._playback is None:
            return False
        text = text.removesuffix(self.eou_string).removesuffix(self.eob_string)
        if strip_address:
            decision, end, _, _ = classify_wake(text, 0, 0, self._wake_explicit_pattern,
                                                final=True, segment_start_only=True)
            if decision == "accept":
                text = text[end:]
        words = " ".join(re.findall(r"[\w']+", text.casefold().replace("’", "'")))
        words = re.sub(r"^(?:(?:uh huh|mm hmm|u+h+|u+m+|erm?|hm+|oh|hey|ok(?:ay)?|yeah) ){1,2}", "", words)
        return words in STOP_CONTROLS

    def _invalidate_candidate(self) -> None:
        if not self._semantic_turns:
            return
        self._candidate_revision += 1
        if self._candidate_ready:
            self._candidate_ready = False
            self._emit("speech_candidate_invalidated", speech_sequence=self._candidate_sequence,
                 candidate_revision=self._candidate_revision, mode_revision=self.mode_revision)

    def _clear_semantic(self) -> None:
        self._candidate_revision += 1
        self._candidate_ready = False
        self._semantic_text = ""
        self._semantic_timing = None
        self._semantic_segments = 0
        self._segment_readdress = False
        self._semantic_readdressed = False
        self._candidate_sequence = 0

    async def _admit_speech(self, frame: SpeechAdmissionFrame) -> None:
        accepted = (self._semantic_turns and self._candidate_ready
                    and frame.mode_revision == self.mode_revision
                    and frame.speech_sequence == self._candidate_sequence
                    and frame.candidate_revision == self._candidate_revision
                    and not self._vad_user_speaking
                    and not self._user_speaking_buffer.strip())
        if accepted:
            self._clear_semantic()
            if self._timing is not None:
                self._timing.discard()
            await self._close_wake()
        self._emit("speech_admission", action=frame.action, accepted=accepted,
             speech_sequence=frame.speech_sequence,
             candidate_revision=frame.candidate_revision,
             mode_revision=frame.mode_revision)

    async def _reset_wake_scan(self, *, segment_start: bool) -> None:
        confirm, self._wake_confirm = self._wake_confirm, None
        if confirm is not None and confirm is not asyncio.current_task():
            await self.cancel_task(confirm)
        self._wake_prefix = ""
        self._wake_prefix_truncated = False
        self._wake_scanned = 0
        self._wake_pending = False
        self._wake_spot_score = None
        if getattr(self, "_wake_pending_visual_target", None) is not None:
            prev_visual = self._wake_pending_visual_target
            self._wake_pending_visual_target = None
            if not self._wake_open:
                self._emit("wake_pending_cancelled", target=prev_visual, mode_revision=self.mode_revision)
        if segment_start or (not self._segment_start_only and self._wake_heard_at is None):
            self._wake_address, self._wake_heard_at = 0, None
        else:
            self._wake_address = None

    def _classify_wake(self, *, final: bool = False) -> str | None:
        decision, end, self._wake_scanned, rejected = classify_wake(
            self._wake_prefix, self._wake_address, self._wake_scanned,
            self._wake_explicit_pattern, final=final,
            segment_start_only=self._segment_start_only,
        )
        for reason in rejected:
            self._wake_spot_score = None
            self._emit("wake_rejected", reason=reason, mode_revision=self.mode_revision)
        if decision in ("accept", "auto"):
            self._wake_target = "executive"
            self._pending_wake_target = "executive"
            self._wake_pending = False
            return self._wake_prefix[end:]
        if decision == "pending":
            self._pending_wake_target = "executive"
            self._wake_pending = True
            return None
        for target_name, _, target_explicit in self._desk_agents:
            d2, end2, _, _ = classify_wake(
                self._wake_prefix, self._wake_address, 0,
                target_explicit, final=final,
                segment_start_only=self._segment_start_only,
            )
            if d2 == "accept":
                self._wake_target = target_name
                self._pending_wake_target = target_name
                self._wake_pending = False
                self._wake_pending_visual_target = None
                remainder = self._wake_prefix[end2:]
                self._wake_tail_re = None
                self._wake_tail_until = 0.0
                if not remainder.strip(WAKE_STRIP):
                    matched_head = self._wake_prefix[:end2].rstrip(WAKE_STRIP).casefold()
                    for prefix_low, tail_str in self._desk_agent_prefix_tails.get(target_name, ()):
                        if matched_head.endswith(prefix_low):
                            self._wake_tail_re = re.compile(
                                rf"^[\W_]*{re.escape(tail_str)}(?![A-Za-z])[\s,:;.!?—-]*",
                                re.IGNORECASE,
                            )
                            self._wake_tail_until = time.monotonic() + 1.0
                            break
                return remainder
            if d2 == "pending":
                self._pending_wake_target = target_name
                self._wake_pending = True
                if (not final and target_name == "squancher"
                        and getattr(self, "_wake_pending_visual_target", None) != target_name):
                    self._wake_pending_visual_target = target_name
                    self._emit("wake_pending", target=target_name, mode_revision=self.mode_revision)
                return None
        if getattr(self, "_wake_pending_visual_target", None) is not None:
            prev_visual = self._wake_pending_visual_target
            self._wake_pending_visual_target = None
            self._emit("wake_pending_cancelled", target=prev_visual, mode_revision=self.mode_revision)
        self._wake_pending = False
        return None

    async def _confirm_wake(self) -> None:
        try:
            pending_target = getattr(self, "_pending_wake_target", None)
            prefix_low = (self._wake_prefix or "").rstrip(WAKE_STRIP).casefold()
            is_short_prefix = any(
                prefix_low.endswith(p)
                for p, _ in self._desk_agent_prefix_tails.get(pending_target or "", ())
            )
            confirm_wait = (
                SQUANCHER_WAKE_CONFIRM_SECS
                if pending_target == "squancher" and not is_short_prefix
                else WAKE_CONFIRM_SECS
            )
            await asyncio.sleep(confirm_wait)
            self._wake_confirm = None
            if (self.mode == "wake" and not self._wake_open and self._wake_pending
                    and not self._mode_waiting_for_stop):
                text = self._classify_wake(final=True)
                if text is not None:
                    opened = await self._open_wake(text)
                    if opened.strip():
                        await self._handle_transcription(
                            InterimTranscriptionFrame(text=opened, user_id="", timestamp=""),
                            FrameDirection.DOWNSTREAM)
        finally:
            if self._wake_confirm is asyncio.current_task():
                self._wake_confirm = None

    async def _open_wake(self, text: str, *, cue_name: str = "ready", quiet: bool = False,
                         target: str | None = None) -> str:
        if target is not None:
            self._wake_target = target
        elif quiet:
            self._wake_target = "executive"
        if not quiet and self._wake_target == "executive":
            await self._confirm_wake_spot()
        else:
            self._wake_spot_score = None
        spotted, self._wake_spotted = self._wake_spotted, False
        text = text.lstrip(WAKE_STRIP)
        self._wake_cue_name = cue_name
        self._wake_open = True
        self._wake_opened_at = time.monotonic()
        self.close_follow_up("answered")
        await self._reset_wake_scan(segment_start=False)
        if self._timing is not None:
            self._timing.onset()
        self._emit("wake_detected", mode_revision=self.mode_revision,
             speech_sequence=self._timing.sequence if self._timing else 0,
             target=self._wake_target)
        self._wake_timeout = self.create_task(self._expire_wake(), name="wake-command-window")
        if self._wake_target == "squancher":
            self._wake_cue_eligible = False
            self._wake_cue_offered = False
        elif not spotted:
            self._wake_cue_eligible = not quiet and self._wake_cue_choice()
            self._wake_cue_offered = False
        if not self._have_sent_user_started_speaking:
            await self._handle_user_interruption(UserStartedSpeakingFrame())
            self._have_sent_user_started_speaking = True
        return text

    def _wake_cue_choice(self) -> bool:
        reply_active = (self._playback._reply_active if self._playback is not None
                        else self._bot_speaking)
        return not reply_active

    def _spot_wake(self, score: float | None = None) -> None:
        if (self.mode != "wake" or self._wake_open or self._wake_spotted
                or self._mode_waiting_for_stop or not self._vad_user_speaking):
            return
        self._wake_spot_score = (
            float(score) if score is not None
            else getattr(self._wake_spotter, "score", 0.0)
        )

    async def _confirm_wake_spot(self) -> None:
        score, self._wake_spot_score = self._wake_spot_score, None
        if score is None or self._wake_spotted:
            return
        self._wake_spotted = True
        self._wake_cue_name = "ready"
        self._wake_cue_eligible = self._wake_cue_choice()
        self._wake_cue_offered = False
        self._emit("wake_spotted", mode_revision=self.mode_revision,
                   score=round(score, 3))
        if not self._have_sent_user_started_speaking:
            await self._handle_user_interruption(UserStartedSpeakingFrame())
            self._have_sent_user_started_speaking = True

    async def _wake_delta(self, text: str) -> str | None:
        now = time.monotonic()
        words = any(c.isalnum() for c in text)
        if self._wake_pending:
            confirm, self._wake_confirm = self._wake_confirm, None
            if confirm is not None:
                await self.cancel_task(confirm)
        if (not self._segment_start_only and words and self._wake_heard_at is not None
                and now - self._wake_heard_at >= WAKE_PAUSE_SECS):
            if self._wake_pending:
                command = self._classify_wake(final=True)
                if command is not None:
                    return command + text
            address = len(self._wake_prefix)
            if self._wake_prefix[-1:].isalnum() and text[:1].isalnum():
                word = re.search(r"\w+$", self._wake_prefix)
                if (word is not None and self._wake_address is not None
                        and _WAKE_LEAD.fullmatch(self._wake_prefix,
                                                self._wake_address, word.start())):
                    address = self._wake_address
            self._wake_address = address
        if words:
            self._wake_heard_at = now
        self._wake_prefix += text
        if len(self._wake_prefix) > 512:
            self._wake_prefix_truncated = True
            dropped = len(self._wake_prefix) - 512
            clipped_word = re.fullmatch(r"\w\w", self._wake_prefix[dropped - 1:dropped + 1])
            self._wake_prefix = self._wake_prefix[dropped:]
            if self._segment_start_only and clipped_word:
                self._wake_prefix = "_" + self._wake_prefix[1:]
            self._wake_scanned = max(0, self._wake_scanned - dropped)
            if self._wake_address is not None:
                self._wake_address = (self._wake_address - dropped
                                      if self._wake_address >= dropped else None)
        command = self._classify_wake()
        if self._wake_pending:
            self._wake_confirm = self.create_task(self._confirm_wake(), name="wake-confirm")
        return command

    def _readdressed_command(self, text: str, *, final: bool = False, update_target: bool = False) -> str | None:
        if not self._segment_readdress or not self._semantic_text:
            return None
        text = text.removesuffix(self.eou_string).removesuffix(self.eob_string)
        patterns: list[tuple[str, re.Pattern]] = [("executive", self._wake_explicit_pattern)]
        patterns.extend((name, exp_pat) for name, _, exp_pat in self._desk_agents)
        for target_name, pat in patterns:
            match = pat.search(text)
            if match is None or text[:match.start()].strip().rstrip(",").strip().casefold() not in {"", "hey", "hay"}:
                continue
            after = text[match.end():]
            if after.lstrip().startswith(WAKE_QUOTES):
                continue
            decision, end, _, _ = classify_wake(text, 0, 0, pat,
                                                final=final, segment_start_only=self._segment_start_only)
            if end == match.end() and decision in {"accept", "pending"}:
                if update_target:
                    self._wake_target = target_name
                return after.lstrip(WAKE_STRIP)
        return None

    def _segment_candidate_text(self, text: str) -> str:
        if not self._semantic_turns:
            return text
        command = self._readdressed_command(text)
        return self._semantic_text + " " + text if command is None else command

    def _unadmitted_floor_text(self) -> str:
        if (self.mode == "wake" and not self._wake_open and not self._wake_pending
                and not self._desktop_echo_only and not self._mode_waiting_for_stop
                and self._desktop_floor_open() and not self._wake_prefix_truncated):
            return self._wake_prefix
        return ""

    def turn_pending(self) -> bool:
        text = self._unadmitted_floor_text() or self._segment_candidate_text(self._user_speaking_buffer)
        address = self._wake_pattern.sub("", text)
        lead = _DESKTOP_WAKE_LEAD if self._segment_start_only else _WAKE_LEAD
        return turn_text_pending(text) or (address != text and lead.fullmatch(address) is not None)

    def turn_short_reply(self) -> bool:
        floor = self._unadmitted_floor_text()
        if floor:
            if self._stop_control(floor) or turn_text_short_reply(floor):
                return True
            if len(floor.split()) >= 3 and self._desktop_natural_command(final=True) is None:
                return True
        text = self._segment_candidate_text(self._user_speaking_buffer)
        return turn_text_short_reply(self._wake_pattern.sub(" ", text))

    def _reply_playing(self) -> bool:
        return self._bot_speaking or bool(self._playback is not None and self._playback._reply_active)

    def is_backchannel(self, text: str) -> bool:
        return self.mode == "realtime" and self._reply_playing() and super().is_backchannel(text)

    def _backchannel_prefix(self, text: str) -> bool:
        cleaned = self.clean_text(text)
        if self._playback is None:
            return bool(cleaned) and any(phrase.startswith(cleaned) for phrase in self.backchannel_phrases_nopc)
        cleaned = cleaned.replace(" ", "")
        return bool(cleaned) and any(phrase.replace(" ", "").startswith(cleaned)
                                     for phrase in self.backchannel_phrases_nopc)

    async def _close_wake(self) -> None:
        self.close_follow_up("reset")
        timeout, self._wake_timeout = self._wake_timeout, None
        if timeout is not None and timeout is not asyncio.current_task():
            await self.cancel_task(timeout)
        await self._reset_wake_scan(segment_start=not self._vad_user_speaking)
        self._wake_open = False
        self._wake_opened_at = 0.0
        self._wake_tail_re = None
        self._wake_tail_until = 0.0
        self._wake_spotted = False
        self._wake_target = "executive"
        self._pending_wake_target = "executive"
        self._desktop_barge_in = False
        self._desktop_onset_reply = None
        self._desktop_input_generation = None
        self._desktop_interrupted_reply = {}
        self._reset_desktop_echo()
        self._wake_cue_eligible = False
        self._segment_readdress = self._semantic_readdressed = False

    async def _abort_runaway_wake(self, reason: str) -> None:
        self._clear_semantic()
        await self._cancel_transcript_timeout()
        self._user_speaking_buffer = ""
        waiting = self._vad_user_speaking
        had_started = self._have_sent_user_started_speaking
        await self._close_wake()
        self._mode_waiting_for_stop = waiting
        if self._timing is not None:
            self._timing.discard()
        if had_started:
            await self._handle_user_interruption(UserStoppedSpeakingFrame())
            self._have_sent_user_started_speaking = False
        self._emit("wake_idle", reason=reason, mode_revision=self.mode_revision)

    async def _expire_wake(self) -> None:
        try:
            await asyncio.sleep(WAKE_COMMAND_WAIT_SECS)
            if not self._user_speaking_buffer.strip():
                await self._close_wake()
                if self._have_sent_user_started_speaking and not self._vad_user_speaking:
                    await self._handle_user_interruption(UserStoppedSpeakingFrame())
                    self._have_sent_user_started_speaking = False
                self._emit("wake_idle", mode_revision=self.mode_revision)
        finally:
            if self._wake_timeout is asyncio.current_task():
                self._wake_timeout = None

    def follow_up(self, reply: tuple[int, int], *, quiet: bool = False,
                  target: str = "executive", question: str | None = None,
                  wait_secs: float | None = None) -> bool:
        playback = self._playback
        if (self.mode != "wake" or self._wake_open or self._mode_waiting_for_stop
                or playback is None or (playback.generation, playback.epoch) != reply):
            return False
        self.close_follow_up("superseded")
        resolved_target = str(target or "executive").strip().lower() or "executive"
        resolved_wait = (
            float(wait_secs)
            if wait_secs is not None and float(wait_secs) > 0.0
            else (SQUANCHER_FOLLOW_UP_SECS if resolved_target == "squancher" else float(WAKE_COMMAND_WAIT_SECS))
        )
        self._follow_up_reply = reply
        self._follow_up_wait_secs = resolved_wait
        self._follow_up_until = time.monotonic() + resolved_wait
        self._follow_up_target = resolved_target
        if question is not None:
            self._follow_up_question = str(question)
        else:
            self._follow_up_question = (
                "" if (quiet and resolved_target == "executive") else playback._last_text
            )
        self._follow_up_mode_revision = self.mode_revision
        return True

    def close_follow_up(self, reason: str, *, reply: tuple[int, int] | None = None) -> None:
        if reply is not None and self._follow_up_reply != reply:
            return
        reply, opened = self._follow_up_reply, self._follow_up_open
        revision, target = self._follow_up_mode_revision, self._follow_up_target
        self._follow_up_reply, self._follow_up_until = None, 0.0
        self._follow_up_wait_secs = float(WAKE_COMMAND_WAIT_SECS)
        self._follow_up_question, self._follow_up_open = "", False
        self._follow_up_target = "executive"
        self._follow_up_opened_at = 0.0
        timeout, self._follow_up_timeout = self._follow_up_timeout, None
        if timeout is not None and timeout is not asyncio.current_task():
            timeout.cancel()
        if opened and reply is not None:
            self._emit("follow_up_closed", generation=reply[0], epoch=reply[1],
                       mode_revision=revision, reason=reason, target=target)

    def open_follow_up(self, reply: tuple[int, int], *, finished: bool = False) -> None:
        playback = self._playback
        if (self.mode != "wake" or self._wake_open or self._mode_waiting_for_stop
                or not self._follow_up_question or self._follow_up_reply != reply
                or self._follow_up_mode_revision != self.mode_revision
                or playback is None or (playback.generation, playback.epoch) != reply):
            return
        if not self._follow_up_open:
            self._follow_up_open = True
            self._follow_up_opened_at = time.monotonic()
            self._emit("follow_up_open", generation=reply[0], epoch=reply[1],
                       mode_revision=self.mode_revision, playback_id=playback._playing,
                       target=self._follow_up_target)
        elif not finished:
            return
        self._follow_up_until = time.monotonic() + self._follow_up_wait_secs
        timeout = self._follow_up_timeout
        if timeout is not None:
            timeout.cancel()
        self._follow_up_timeout = self.create_task(
            self._expire_follow_up(reply), name="question-answer-window")

    def _question_answer_open(self) -> bool:
        playback = self._playback
        reply = self._follow_up_reply
        if (not self._follow_up_open or reply is None or self.mode != "wake"
                or self._follow_up_mode_revision != self.mode_revision
                or playback is None or reply != (playback.generation, playback.epoch)):
            return False
        now = time.monotonic()
        return now < self._follow_up_until or (
            self._desktop_onset_reply == reply
            and self._segment_onset_at <= self._follow_up_until
            and now < self._follow_up_until + SMART_TURN_PENDING_SECS)

    def _fresh_question_answer(self) -> bool:
        return (self._question_answer_open() and self._vad_user_speaking
                and self._desktop_onset_reply == self._follow_up_reply
                and self._segment_onset_at >= self._follow_up_opened_at)

    async def _expire_follow_up(self, reply: tuple[int, int]) -> None:
        try:
            await asyncio.sleep(max(0.0, self._follow_up_until - time.monotonic()))
            if self._follow_up_reply != reply:
                return
            if self._vad_user_speaking and self._question_answer_open():
                await asyncio.sleep(max(0.0, self._follow_up_until
                                        + SMART_TURN_PENDING_SECS - time.monotonic()))
            if self._follow_up_reply == reply:
                self.close_follow_up("expired")
        finally:
            if self._follow_up_timeout is asyncio.current_task():
                self._follow_up_timeout = None

    def _desktop_natural_command(self, *, final: bool = False) -> str | None:
        if self._playback is None or self._wake_prefix_truncated:
            return None
        text = self._wake_prefix.lstrip(WAKE_STRIP)
        if not self._desktop_floor_open():
            if final and re.fullmatch(r"open (?:wow|ow)[.!]?", " ".join(self._wake_prefix.casefold().split())):
                return "open WoW"
            return None
        if self._stop_control(text):
            return text if final else None
        if self._question_answer_open():
            opened_floor = self._follow_up_opened_at - (
                EXTERNAL_FOLLOW_UP_ONSET_GRACE_SECS
                if self._follow_up_target != "executive"
                else 0.0
            )
            if ((not self._vad_user_speaking or self._segment_onset_at >= opened_floor)
                    and any(character.isalnum() for character in text)):
                return text
        normalized = _turn_words(text)
        normalized = re.sub(r"^(?:(?:uh|um|erm|er|hmm|hm) ){1,2}", "", normalized)
        words = normalized.split()
        if not final and text[-1:].isalnum():
            words = words[:-1]
        directed = " ".join(words)
        if len(words) >= (2 if final else 3) and _DIRECTED_REQUEST.match(directed):
            return text
        if not final:
            return None
        if normalized in {"why not", "how so", "what time", "what happened", "what next"}:
            return text
        return None

    async def _handle_transcription(self, frame, direction) -> None:
        if self._mode_waiting_for_stop:
            return
        text = self._defer_desktop_echo(frame.text)
        if text is None:
            return
        frame.text = text
        if self._playback is not None and self._desktop_input_generation is None:
            self._desktop_input_generation = self._playback.generation
            self._desktop_interrupted_reply = self._playback.interrupted_reply()
        if self.mode == "wake" and not self._wake_open:
            command = await self._wake_delta(frame.text)
            natural_command = (
                self._desktop_natural_command()
                if command is None and not self._wake_pending else None
            )
            natural = natural_command is not None
            if natural:
                command = natural_command
                if (not self._question_answer_open()
                        and (self._desktop_barge_in or self._playback._reply_active)
                        and self._backchannel_prefix(command)):
                    return
                if not any(character.isalnum() for character in command):
                    return
            if command is None:
                return
            follow_up_target = self._follow_up_target if self._question_answer_open() else None
            frame.text = (await self._open_wake(command, quiet=True, target=follow_up_target) if natural
                          else await self._open_wake(command))
        if (self._wake_open and not self._user_speaking_buffer.strip()
                and not (self._segment_readdress and frame.text.lstrip().startswith(WAKE_QUOTES))):
            if self._wake_tail_re is not None:
                if time.monotonic() <= self._wake_tail_until:
                    stripped_tail = self._wake_tail_re.sub("", frame.text, count=1)
                    if stripped_tail != frame.text:
                        frame.text = stripped_tail
                        self._wake_tail_re = None
                        self._wake_tail_until = 0.0
                    elif any(ch.isalnum() for ch in frame.text):
                        self._wake_tail_re = None
                        self._wake_tail_until = 0.0
                else:
                    self._wake_tail_re = None
                    self._wake_tail_until = 0.0
            frame.text = frame.text.lstrip(WAKE_STRIP)
        if self._wake_open and any(character.isalnum() for character in frame.text):
            timeout, self._wake_timeout = self._wake_timeout, None
            if timeout is not None:
                await self.cancel_task(timeout)
        if frame.text.strip():
            self._invalidate_candidate()
            await super()._handle_transcription(frame, direction)

    async def _handle_completed_text(self, completed_text, direction, is_final=True):
        if is_final and self._stop_control(completed_text):
            self._completed_pushed = True
            self._emit("conversation_interrupt", action="stop",
                       generation=(self._desktop_input_generation
                                   if self._desktop_input_generation is not None
                                   else self._playback.generation),
                       mode_revision=self.mode_revision,
                       speech_sequence=self._timing.sequence if self._timing else 0,
                       **self._desktop_interrupted_reply)
            self._clear_semantic()
            self._desktop_barge_in = False
            await self._close_wake()
            return
        if is_final:
            command = self._readdressed_command(completed_text, final=True, update_target=True)
            if command is not None:
                self._clear_semantic()
                self._semantic_readdressed = True
                completed_text = command
                if not command:
                    self._completed_pushed = True
                    if self._wake_timeout is None:
                        self._wake_timeout = self.create_task(self._expire_wake(), name="wake-command-window")
        if not any(character.isalnum() for character in completed_text):
            return
        self._completed_pushed = True
        await super()._handle_completed_text(completed_text, direction, is_final)
        if is_final and self.mode == "wake" and not self._semantic_turns:
            await self._close_wake()

    async def push_frame(self, frame: Frame, direction=FrameDirection.DOWNSTREAM) -> None:
        if isinstance(frame, (UserStartedSpeakingFrame, UserStoppedSpeakingFrame,
                              StartInterruptionFrame, TranscriptionFrame)):
            frame.metadata["obsidience_mode_revision"] = self.mode_revision
            if self._wake_target != "executive":
                frame.metadata["obsidience_wake_target"] = self._wake_target
        if (self._timing is not None and self._timing.sequence > 0
                and isinstance(frame, (UserStartedSpeakingFrame, UserStoppedSpeakingFrame, StartInterruptionFrame))):
            frame.metadata["obsidience_speech_sequence"] = self._timing.sequence
        if (self._timing is not None and direction is FrameDirection.DOWNSTREAM
                and isinstance(frame, TranscriptionFrame) and frame.text.strip()
                and not (frame.text.startswith("(") and frame.text.endswith(")"))):
            frame.metadata["obsidience_speech_timing"] = self._timing.finish()
        if (self._semantic_turns and direction is FrameDirection.DOWNSTREAM
                and isinstance(frame, TranscriptionFrame) and frame.text.strip()
                and not (frame.text.startswith("(") and frame.text.endswith(")"))):
            text = " ".join((self._semantic_text + " " + frame.text).split())
            self._semantic_segments += 1
            wake_expired = (
                self.mode == "wake" and self._wake_open
                and (
                    len(text) > SEMANTIC_TEXT_MAX_CHARS
                    or self._semantic_segments > SEMANTIC_MAX_SEGMENTS
                    or (self._wake_opened_at > 0.0
                        and time.monotonic() - self._wake_opened_at > WAKE_WINDOW_MAX_SECS)
                )
            )
            if wake_expired:
                await self._abort_runaway_wake("runaway_limit")
                return
            if len(text) > SEMANTIC_TEXT_MAX_CHARS:
                self._clear_semantic()
                await self._close_wake()
                self._emit("speech_candidate_failed", code="text_limit", mode_revision=self.mode_revision)
                return
            self._semantic_text = text
            timing = frame.metadata.get("obsidience_speech_timing")
            if timing is not None:
                self._semantic_timing = timing
            self._candidate_revision += 1
            self._candidate_sequence = self._timing.sequence if self._timing else 0
            self._candidate_ready = True
            self._wake_cue_eligible = False
            frame.text = self._semantic_text
            frame.metadata["obsidience_candidate_revision"] = self._candidate_revision
            frame.metadata["obsidience_speech_sequence"] = self._candidate_sequence
            if self._semantic_readdressed:
                frame.metadata["obsidience_readdressed"] = True
                self._semantic_readdressed = False
        if isinstance(frame, StartInterruptionFrame):
            frame.metadata["obsidience_wake_ready"] = self._wake_cue_eligible and not self._wake_cue_offered
            self._wake_cue_offered |= self._wake_cue_eligible
        await super().push_frame(frame, direction)

    async def _handle_vad_user_started_speaking(
        self,
        frame: VADUserStartedSpeakingFrame,
        direction: FrameDirection,
    ) -> None:
        self._vad_user_speaking = True
        self._reset_desktop_echo()
        self._desktop_barge_in = bool(self._playback is not None and self._playback._reply_active)
        playback = self._playback
        reply = (playback.generation, playback.epoch) if playback is not None else None
        onset_ns = frame.metadata.get("obsidience_onset_ns") if self._follow_up_question else None
        self._segment_onset_at = (onset_ns / 1e9 if type(onset_ns) is int and onset_ns > 0
                                  else time.monotonic())
        self._desktop_onset_reply = (reply if self._desktop_barge_in or (
            reply is not None and self._follow_up_reply == reply
            and self._segment_onset_at < self._follow_up_until) else None)
        self._desktop_input_generation = (self._playback.generation if self._playback is not None else None)
        self._desktop_interrupted_reply = (self._playback.interrupted_reply() if self._playback is not None else {})
        if not self._user_speaking_buffer.strip():
            self._segment_readdress = self.mode == "wake" and self._wake_open and bool(self._semantic_text)
        self._invalidate_candidate()
        if self._timing is not None:
            self._timing.onset(frame.metadata.get("obsidience_onset_ns"))
        await self.push_frame(frame, direction)

    async def _cancel_transcript_timeout(self) -> None:
        timeout = self._transcript_timeout
        self._transcript_timeout = None
        if timeout is not None and timeout is not asyncio.current_task():
            await self.cancel_task(timeout)

    async def _close_unvoiced_transcript(self, direction: FrameDirection) -> None:
        try:
            await asyncio.sleep(TRANSCRIPT_IDLE_SECS)
            if self._smart_turn and self.turn_pending():
                await asyncio.sleep(SMART_TURN_PENDING_SECS - TRANSCRIPT_IDLE_SECS)
            if self._user_speaking_buffer.strip() and not self._vad_user_speaking:
                self._transcript_timeout = None
                await self.push_frame(
                    VADUserStoppedSpeakingFrame(), direction=FrameDirection.UPSTREAM,
                )
                stop = VADUserStoppedSpeakingFrame()
                stop.metadata["obsidience_endpoint_ns"] = time.monotonic_ns()
                await self.queue_frame(stop, direction)
        except asyncio.CancelledError:
            return
        finally:
            if self._transcript_timeout is asyncio.current_task():
                self._transcript_timeout = None

    async def _early_final(self, frame: SpeechEarlyFinalFrame) -> None:
        if self._mode_waiting_for_stop:
            return
        if self._wake_open and self._wake_target != "executive":
            return
        if self._playback is not None and self._desktop_echo_only:
            return
        if self.mode == "wake" and not self._wake_open:
            heard = self._wake_prefix + frame.text
            decision, end, _, _ = classify_wake(heard, self._wake_address, self._wake_scanned,
                                                self._wake_pattern, final=True,
                                                segment_start_only=self._segment_start_only)
            if decision != "accept":
                return
            await self._confirm_wake_spot()
            command = heard[end:]
        else:
            command = self._user_speaking_buffer + frame.text
            if (self.mode == "realtime" and not self._have_sent_user_started_speaking
                    and self._reply_playing() and self._backchannel_prefix(" ".join(command.split()))):
                return
        text = self._readdressed_command(command, final=True)
        if text is None:
            command = command.lstrip(WAKE_STRIP)
            if not any(character.isalnum() for character in command):
                return
            text = self._semantic_text + " " + command if self._semantic_turns else command
        if not any(character.isalnum() for character in text) or self._stop_control(text):
            return
        self._emit("speech_early_final", text=" ".join(text.split())[:SEMANTIC_TEXT_MAX_CHARS],
                   speech_sequence=self._timing.sequence if self._timing else 0,
                   candidate_revision=self._candidate_revision, mode_revision=self.mode_revision,
                   flush_ms=frame.flush_ms)

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        if (isinstance(frame, InputAudioRawFrame) and self._wake_spotter is not None
                and self.mode == "wake" and self._wake_spotter.process(frame.audio)):
            self._spot_wake()
        if isinstance(frame, SpeechAdmissionFrame):
            await self._admit_speech(frame)
            return
        if isinstance(frame, SpeechEarlyFinalFrame):
            await self._early_final(frame)
            return
        if isinstance(frame, SpeechResetFrame):
            self.close_follow_up("reset")
            if not self._semantic_turns:
                return
            self._clear_semantic()
            await self._cancel_transcript_timeout()
            waiting = self._vad_user_speaking
            self.reset()
            self._mode_waiting_for_stop = waiting
            if self._timing is not None:
                self._timing.discard()
            await self._close_wake()
            return
        if isinstance(frame, ListeningModeFrame):
            self._clear_semantic()
            waiting = self._vad_user_speaking
            await self._cancel_transcript_timeout()
            await self._close_wake()
            self.reset()
            self._mode_waiting_for_stop = waiting
            self.mode, self.mode_revision = frame.mode, frame.revision
            if self._timing is not None:
                self._timing.discard()
            self._emit("mode_applied", mode=self.mode, mode_revision=self.mode_revision)
            return
        if isinstance(frame, (EndFrame, CancelFrame)):
            self._clear_semantic()
            await self._close_wake()
        refresh_candidate = (self._semantic_turns and self._semantic_text
                             and isinstance(frame, VADUserStoppedSpeakingFrame)
                             and not self._user_speaking_buffer.strip()
                             and not self._mode_waiting_for_stop)
        if refresh_candidate and self._timing is not None:
            self._timing.discard()
        if (isinstance(frame, VADUserStoppedSpeakingFrame) and self._smart_turn
                and frame.metadata.get("obsidience_asr_tail_frames", 0) > 0
                and any(c.isalnum() for c in self._user_speaking_buffer) and self.turn_pending()):
            self._vad_user_speaking = False
            await self._cancel_transcript_timeout()
            await self.push_frame(frame, direction)
            self._transcript_timeout = self.create_task(
                self._close_unvoiced_transcript(direction), name="nemo-transcript-endpoint",
            )
            return
        if isinstance(frame, VADUserStoppedSpeakingFrame):
            if self._desktop_echo_only and self._fresh_question_answer():
                held = self._desktop_echo_text
                words = _echo_words(held)
                references = self._playback.echo_references() + [self._desktop_echo_reference]
                if (words and words != _echo_words(self._playback._last_text)
                        and all(words != ref for ref in references)):
                    self._desktop_echo_decided = True
                    self._desktop_echo_only = False
                    self._desktop_echo_text = ""
                    await self._handle_transcription(
                        InterimTranscriptionFrame(held, "", time_now_iso8601()), direction)
            if (self.mode == "wake" and not self._wake_open and not self._wake_pending
                    and not self._desktop_echo_only and not self._mode_waiting_for_stop):
                command = self._desktop_natural_command(final=True)
                if command is not None:
                    follow_up_target = self._follow_up_target if self._question_answer_open() else None
                    opened = await self._open_wake(command, quiet=True, target=follow_up_target)
                    await self._handle_transcription(
                        InterimTranscriptionFrame(opened, "", time_now_iso8601()), direction)
            if self._desktop_echo_command_at is not None:
                suffix = self._desktop_echo_text[self._desktop_echo_command_at:].lstrip(WAKE_STRIP)
                self._desktop_echo_decided = True
                self._desktop_echo_only = False
                self._desktop_echo_command_at = None
                self._desktop_echo_text = ""
                if suffix:
                    await self._handle_transcription(
                        InterimTranscriptionFrame(suffix, "", time_now_iso8601()), direction)
            if self.mode == "wake" and not self._wake_open and self._wake_pending:
                command = self._classify_wake(final=True)
                if command is not None:
                    opened = await self._open_wake(command)
                    if opened.strip():
                        await self._handle_completed_text(opened, direction)
            if self._wake_spotted and not self._wake_open:
                self._wake_spotted = False
                self._wake_cue_eligible = False
                self._emit("wake_spot_dropped", mode_revision=self.mode_revision)
            await self._reset_wake_scan(segment_start=True)
            self._mode_waiting_for_stop = False
            if self._timing is not None and self._user_speaking_buffer.strip():
                self._timing.endpoint(frame.metadata.get("obsidience_last_voiced_ns"),
                                      frame.metadata.get("obsidience_endpoint_ns"))
        if (self._timing is not None and (
                isinstance(frame, (EndFrame, CancelFrame)) or (
                    isinstance(frame, VADUserStoppedSpeakingFrame)
                    and not self._user_speaking_buffer.strip()))):
            self._timing.discard()
        empty_vad_stop = (
            isinstance(frame, VADUserStoppedSpeakingFrame)
            and self._have_sent_user_started_speaking
            and not self._user_speaking_buffer.strip()
        )
        if isinstance(
            frame,
            (VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame, EndFrame, CancelFrame),
        ):
            await self._cancel_transcript_timeout()
        had_words = any(character.isalnum() for character in self._user_speaking_buffer)
        had_sent = self._have_sent_user_started_speaking
        self._completed_pushed = False

        await super().process_frame(frame, direction)
        if isinstance(frame, VADUserStoppedSpeakingFrame):
            self._segment_readdress = False
            self._desktop_barge_in = False
            self._desktop_onset_reply = None
            if self._follow_up_open and time.monotonic() >= self._follow_up_until:
                self.close_follow_up("expired")
            self._desktop_input_generation = None
            self._desktop_interrupted_reply = {}
            self._reset_desktop_echo()

        if refresh_candidate and self._semantic_text and not self._vad_user_speaking:
            self._candidate_revision += 1
            self._candidate_sequence = self._timing.sequence if self._timing else 0
            self._candidate_ready = True
            self._emit("speech_candidate", text=self._semantic_text,
                 speech_sequence=self._candidate_sequence,
                 candidate_revision=self._candidate_revision, mode_revision=self.mode_revision,
                 refreshed=True,
                 **({"target": self._wake_target} if self._wake_target != "executive" else {}),
                 **({"speech_timing": {**self._semantic_timing,
                       "speech_sequence": self._candidate_sequence}}
                    if self._semantic_timing else {}))

        if empty_vad_stop and self._have_sent_user_started_speaking:
            await self._handle_user_interruption(UserStoppedSpeakingFrame())
            self._have_sent_user_started_speaking = False
        if had_words and not self._user_speaking_buffer.strip() and not self._completed_pushed:
            if self._timing is not None:
                self._timing.discard()
            if had_sent and not self._have_sent_user_started_speaking:
                await self._handle_user_interruption(UserStoppedSpeakingFrame())

        if not isinstance(frame, (InterimTranscriptionFrame, TranscriptionFrame)):
            return
        transcript = " ".join(self._user_speaking_buffer.split())
        if not transcript or not any(character.isalnum() for character in transcript):
            return
        if (not self._have_sent_user_started_speaking and self._reply_playing()
                and self.mode == "realtime" and self._backchannel_prefix(transcript)):
            return
        if self._timing is not None:
            self._timing.partial()
        if not self._have_sent_user_started_speaking:
            await self._handle_user_interruption(UserStartedSpeakingFrame())
            self._have_sent_user_started_speaking = True
        partial = " ".join(self._segment_candidate_text(transcript).split())
        if (self.mode == "wake" and self._wake_open
                and (len(partial) > SEMANTIC_TEXT_MAX_CHARS
                     or (self._wake_opened_at > 0.0
                         and time.monotonic() - self._wake_opened_at > WAKE_WINDOW_MAX_SECS))):
            await self._abort_runaway_wake("runaway_limit")
            return
        if partial:
            self._emit("transcript_partial", text=partial,
                 mode_revision=self.mode_revision,
                 **({"speech_sequence": self._timing.sequence} if self._timing else {}))
        await self._cancel_transcript_timeout()
        self._transcript_timeout = self.create_task(
            self._close_unvoiced_transcript(direction),
            name="nemo-transcript-endpoint",
        )


@dataclass
class RenderedSpeechFrame(Frame):
    """One native Pocket text chunk, ordered immediately before its PCM."""

    text: str
    binding: dict | None


class SentencePauseFrame(TTSAudioRawFrame):
    """Silence between two sentences of one reply; discarded like its reply's audio."""


_TTS_CLAUSE_START = re.compile(
    r"^(?:and|but|or|because|although|while|when|which|that|who|"
    r"(?:can|could|may|might|will|would|should|must) also)\b", re.IGNORECASE,
)


def _desktop_tts_parts(model: TTSModel, text: str) -> list[str]:
    """Split only desktop prompts that Pocket's punctuation splitter cannot fit."""
    tokenizer = model.flow_lm.conditioner.tokenizer
    options = (model.pad_with_spaces_for_short_inputs, model.remove_semicolons,
               model.append_terminal_punctuation, model.capitalize_first_letter,
               model.replace_characters)

    def fits(part: str) -> bool:
        prepared, _ = prepare_text_prompt(part, *options)
        return len(tokenizer.encode(prepared.strip())) <= MAX_TOKEN_PER_CHUNK

    if fits(text) or all(fits(part) for part in split_into_best_sentences(
        tokenizer, text, MAX_TOKEN_PER_CHUNK, *options,
    )):
        return [text]

    words = text.split()
    parts = []
    start = 0
    while start < len(words):
        end = start + 1
        while end < len(words) and fits(" ".join(words[start:end + 1])):
            end += 1
        if end < len(words):
            for boundary in range(end, start + (end - start) // 2, -1):
                if (words[boundary - 1].endswith((",", ";", ":", ".", "!", "?", "…", "—"))
                        or _TTS_CLAUSE_START.match(" ".join(words[boundary:boundary + 2]))):
                    end = boundary
                    break
        parts.append(" ".join(words[start:end]))
        start = end
    return parts


# Pocket may hold a vowel or drone instead of reaching EOS. Stop a chunk
# through its native stop event after twice its expected duration, fading the
# final 20 ms. These bounds were calibrated on saved external-voice synthesis;
# they remain delivery guards, never evidence that the text was fully spoken.
TTS_SECS_PER_WORD = 0.3
TTS_BASE_SECS = 0.6
TTS_MIN_SECS = 1.2
TTS_RUNAWAY_FACTOR = 2.0
_RUNAWAY_FADE_SAMPLES = TTS_SAMPLE_RATE // 50


def _tts_expected_secs(text: str) -> float:
    return max(TTS_MIN_SECS, TTS_SECS_PER_WORD * len(text.split()) + TTS_BASE_SECS)


# Detect a sustained voiced sound with a steady level-normalized mel envelope:
# 16 bands over 100-4000 Hz in 80 ms blocks, ignoring pauses and quiet dips.
TTS_DRONE_SECS = 2.24
TTS_DRONE_CHANGE_DB = 3.5
TTS_DRONE_GATE_DB = 20.0
TTS_DRONE_FLOOR_DBFS = -70.0
_DRONE_BLOCK = TTS_SAMPLE_RATE * 2 // 25
_DRONE_WINDOW = np.hanning(_DRONE_BLOCK // 4).astype(np.float32)
_DRONE_NFFT = 512
_DRONE_FLOOR = 10.0 ** (TTS_DRONE_FLOOR_DBFS / 10.0)
_DRONE_GATE = 10.0 ** (-TTS_DRONE_GATE_DB / 10.0)


def _drone_bands() -> np.ndarray:
    freqs = np.fft.rfftfreq(_DRONE_NFFT, 1.0 / TTS_SAMPLE_RATE)
    mel = np.linspace(2595 * np.log10(1 + 100 / 700), 2595 * np.log10(1 + 4000 / 700), 17)
    edges = 700 * (10 ** (mel / 2595) - 1)
    low, high = edges[:-1, None], edges[1:, None]
    mid = (low + high) / 2
    return np.clip(np.minimum((freqs - low) / (mid - low), (high - freqs) / (high - mid)), 0, None).T.astype(np.float32)


_DRONE_BANDS = _drone_bands()


class DroneGuard:
    """Streaming held-drone detector for one Pocket chunk (see TTS_DRONE_SECS)."""

    def __init__(self) -> None:
        self._pending = np.zeros(0, dtype=np.float32)
        self._envelope: np.ndarray | None = None
        self._peak = 0.0
        self._run = 0

    def feed(self, samples: np.ndarray) -> bool:
        """Consume Pocket samples; True once a steady voiced run reaches TTS_DRONE_SECS."""
        pending = np.concatenate((self._pending, samples)) if self._pending.size else samples
        whole = pending.size - pending.size % _DRONE_BLOCK
        self._pending = pending[whole:].astype(np.float32, copy=True)
        drone = False
        for start in range(0, whole, _DRONE_BLOCK):
            drone = self._block(pending[start:start + _DRONE_BLOCK]) or drone
        return drone

    def _block(self, block: np.ndarray) -> bool:
        power = float(np.mean(block * block))
        self._peak = max(self._peak, power)
        spectrum = np.abs(np.fft.rfft(block.reshape(4, -1) * _DRONE_WINDOW, _DRONE_NFFT)) ** 2
        envelope = 10.0 * np.log10(spectrum.mean(axis=0) @ _DRONE_BANDS + 1e-12)
        envelope -= envelope.mean()
        previous, self._envelope = self._envelope, envelope
        steady = (previous is not None and power > max(_DRONE_FLOOR, self._peak * _DRONE_GATE)
                  and float(np.mean(np.abs(envelope - previous))) < TTS_DRONE_CHANGE_DB)
        self._run = self._run + 1 if steady else 0
        return self._run * _DRONE_BLOCK >= TTS_DRONE_SECS * TTS_SAMPLE_RATE


def _bounded_tts_samples(stream, text: str, halt: threading.Event, on_cut):
    """Bound one Pocket chunk while draining its native work after a stop."""
    bound = round(TTS_RUNAWAY_FACTOR * _tts_expected_secs(text) * TTS_SAMPLE_RATE)
    produced = 0
    drone = DroneGuard()
    for chunk in stream:
        if halt.is_set():
            continue  # Draining lets Pocket join its decoder before releasing the lock.
        samples = chunk.detach().float().cpu().numpy().reshape(-1)
        kind = "length" if produced + samples.size > bound else "acoustic" if drone.feed(samples) else None
        if kind is not None:
            samples = samples[:max(0, min(samples.size, bound - produced))].copy()
            fade = min(samples.size, _RUNAWAY_FADE_SAMPLES)
            if fade:
                samples[samples.size - fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)
            halt.set()
            on_cut(kind, produced + samples.size)
        produced += samples.size
        if samples.size:
            yield samples


async def _join_tts_worker(worker: threading.Thread) -> None:
    """Drain native work before propagating cancellation received during cleanup."""
    join = asyncio.create_task(asyncio.to_thread(worker.join))
    cancelled = False
    while not join.done():
        try:
            await asyncio.shield(join)
        except asyncio.CancelledError:
            cancelled = True
    join.result()
    if cancelled:
        raise asyncio.CancelledError



class _PrioritySynthesisLock:
    """Mutual exclusion for PocketTTS that prioritizes waiting foreground desktop utterances."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._held = False
        self._desktop_waiting = 0

    def acquire(self, *, priority: bool = False, timeout: float | None = None,
                cancel: threading.Event | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        acquired = False
        with self._cond:
            if priority:
                self._desktop_waiting += 1
            try:
                while self._held or (not priority and self._desktop_waiting > 0):
                    if cancel is not None and cancel.is_set():
                        return False
                    wait_for = 0.1 if cancel is not None else None
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            return False
                        wait_for = remaining if wait_for is None else min(wait_for, remaining)
                    self._cond.wait(wait_for)
                if cancel is not None and cancel.is_set():
                    return False
                self._held = True
                acquired = True
                return True
            finally:
                if priority:
                    self._desktop_waiting -= 1
                    if not acquired and not self._held and self._desktop_waiting == 0:
                        self._cond.notify_all()

    def release(self) -> None:
        with self._cond:
            if not self._held:
                raise RuntimeError("release unlocked synthesis lock")
            self._held = False
            self._cond.notify_all()

    def __enter__(self) -> "_PrioritySynthesisLock":
        self.acquire()
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


class PocketTTSService(TTSService):
    """Pocket TTS as a normal Pipecat streaming TTS service."""

    def __init__(self, *, root: Path, voice: str, playback=None) -> None:
        super().__init__(sample_rate=TTS_SAMPLE_RATE)
        self._playback = playback
        self._timing = None
        self._output_binding = None
        self._chunk_voice = voice
        # The previous chunk's reply identity and whether it ended a sentence.
        self._previous_chunk: tuple | None = None
        config = root / "english.yaml"
        self._voices_root = root / "voices"
        voice_path = voice_state_path(root, voice)
        if not config.is_file():
            raise FileNotFoundError("Pocket TTS config is missing")
        # Small streaming batches start sooner without a 16-thread CPU pool.
        # Four threads also preserve the GPU ASR's measured batch latency.
        torch.set_num_threads(max(1, min(4, (os.cpu_count() or 8) // 2)))
        from obsidience.harness.config import CONFIG

        self._model = TTSModel.load_model(
            config=config,
            temp=0.3,
            sampler_decode_steps=1,
            # Pocket's dynamic int8 for the FlowLM transformer's attention and FFN.
            quantize=CONFIG.extras.get("realtime_tts_quantize", False) is True,
        )
        self._model.to("cpu")
        state = self._model.get_state_for_audio_prompt(voice_path)
        if not state:
            raise ValueError("Pocket voice state is empty")
        self._startup_voice = voice
        self._desktop_voices = {voice: state}
        self._synthesis_lock = _PrioritySynthesisLock()

    async def load_desktop_voice(self, voice: str) -> None:
        """Load a local voice while leaving selection and active synthesis alone."""
        path = voice_state_path(self._voices_root.parent, voice)
        if voice in self._desktop_voices:
            return
        # Loading a safetensors path only reads CPU tensors. Pocket's shared
        # model state and synthesis settings are untouched by this import.
        state = await asyncio.to_thread(self._model.get_state_for_audio_prompt, path)
        reference = self._desktop_voices[self._startup_voice]
        if not state or state.keys() != reference.keys():
            raise ValueError("Incompatible Pocket voice state")
        for name, tensors in reference.items():
            candidate = state[name]
            if candidate.keys() != tensors.keys():
                raise ValueError("Incompatible Pocket voice state")
            for key, tensor in tensors.items():
                value = candidate[key]
                # Reference duration changes the cache's sequence dimension.
                shape = value.shape[:2] + value.shape[3:] if key == "cache" else value.shape
                expected = tensor.shape[:2] + tensor.shape[3:] if key == "cache" else tensor.shape
                if value.ndim != tensor.ndim or value.dtype != tensor.dtype or shape != expected:
                    raise ValueError("Incompatible Pocket voice state")
        self._desktop_voices[voice] = state

    def has_desktop_voice(self, voice: object) -> bool:
        return isinstance(voice, str) and voice in self._desktop_voices

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        if isinstance(frame, TTSSpeakFrame):
            if self._playback is not None and not self._playback.accepts(frame):
                return  # A superseded chunk queued behind synthesis is never voiced.
            self._timing = frame.metadata.get("obsidience_timing")
            self._output_binding = frame.metadata.get("obsidience_output")
            self._chunk_voice = frame.metadata.get("obsidience_voice") or self._startup_voice
        await super().process_frame(frame, direction)

    async def run_tts(self, text: str) -> AsyncGenerator[Frame, None]:
        clean = " ".join(text.split())
        if not clean:
            return

        voice = self._chunk_voice
        voice_state = self._desktop_voices[voice]
        gain = HAL_TTS_GAIN if voice.casefold() == "hal" else TTS_GAIN
        timing = self._timing
        output_binding = dict(self._output_binding) if isinstance(self._output_binding, dict) else None
        if timing is not None:
            timing["tts_started_ns"] = time.monotonic_ns()
        # Chunks are synthesized in order, so the previous run is the previous
        # chunk; a reply's first chunk never waits.
        reply = (tuple(output_binding.get(key) for key in ("generation", "epoch", "playback_id"))
                 if output_binding is not None else None)
        pause = reply is not None and self._previous_chunk == (reply, True)
        self._previous_chunk = (reply, _SENTENCE_END.search(clean) is not None)
        first_pcm = True
        successful = True
        pcm_bytes = 0

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[bytes | tuple[str, dict | None] | BaseException | None] = asyncio.Queue(maxsize=8)
        cancelled = threading.Event()
        halt = threading.Event()
        truncated = threading.Event()

        def note_cut(kind: str, samples: int) -> None:
            truncated.set()
            logger.warning("speech-speak DRONE kind={} chunk_words={} expected_ms={} cut_ms={}",
                           kind, len(clean.split()), round(_tts_expected_secs(clean) * 1000),
                           round(samples * 1000 / TTS_SAMPLE_RATE))

        def put(item) -> bool:
            future = asyncio.run_coroutine_threadsafe(queue.put(item), loop)
            while not cancelled.is_set():
                try:
                    future.result(timeout=0.1)
                    return True
                except TimeoutError:
                    continue
            future.cancel()
            return False

        def synthesize() -> None:
            try:
                if not self._synthesis_lock.acquire(priority=True, cancel=cancelled):
                    return
                decode_steps = self._model.sampler_decode_steps
                orig_temp = getattr(self._model, "temp", 0.3)
                try:
                    if cancelled.is_set():
                        return
                    # Stop cooperatively and drain the generator so Pocket joins
                    # its decoder before another consumer acquires this model.
                    vc = voice.casefold()
                    self._model.sampler_decode_steps = 5 if vc == "starfleet" else (2 if vc == "squancher" else 1)
                    if vc == "squancher" and hasattr(self._model, "temp"):
                        self._model.temp = 0.45
                    for part in _desktop_tts_parts(self._model, clean):
                        # The native generator splits these same chunks and
                        # copies voice state for each. Expose that boundary so
                        # queued future sentences cannot suppress owner speech.
                        native_parts = split_into_best_sentences(
                            self._model.flow_lm.conditioner.tokenizer, part, MAX_TOKEN_PER_CHUNK,
                            self._model.pad_with_spaces_for_short_inputs,
                            remove_semicolons=self._model.remove_semicolons,
                            append_terminal_punctuation=self._model.append_terminal_punctuation,
                            capitalize_first_letter=self._model.capitalize_first_letter,
                            replace_characters=self._model.replace_characters,
                        )
                        for rendered in native_parts:
                            if cancelled.is_set() or halt.is_set():
                                break
                            if not put((rendered, output_binding)):
                                break
                            stream = self._model.generate_audio_stream(voice_state, rendered, stop=halt)
                            produced = False
                            for samples in _bounded_tts_samples(stream, rendered, halt, note_cut):
                                produced = True
                                if not cancelled.is_set():
                                    put(_speech_pcm(samples, gain=gain))
                            if not produced and not halt.is_set():
                                raise RuntimeError("Pocket TTS generated no speech for a text part")
                        if cancelled.is_set() or halt.is_set():
                            break
                finally:
                    self._model.sampler_decode_steps = decode_steps
                    if hasattr(self._model, "temp"):
                        self._model.temp = orig_temp
                    self._synthesis_lock.release()
                if truncated.is_set() and not cancelled.is_set():
                    # A cut is a delivery failure, never a fully spoken reply or
                    # an invitation to open a question follow-up.
                    put(RuntimeError("Pocket TTS speech delivery was truncated"))
            except BaseException:
                if not cancelled.is_set():
                    put(RuntimeError("Pocket TTS speech delivery failed"))
            finally:
                if not cancelled.is_set():
                    put(None)

        worker = threading.Thread(target=synthesize, name="pocket-tts", daemon=False)
        worker.start()
        started = TTSStartedFrame()
        started.metadata["obsidience_timing"] = timing
        started.metadata["obsidience_output"] = output_binding
        try:
            yield started
            if pause:
                # Queued behind the previous sentence's audio while this one
                # synthesizes; interruption discards it with the reply.
                pause_frame = SentencePauseFrame(_SENTENCE_PAUSE_PCM, TTS_SAMPLE_RATE, 1)
                if output_binding is not None:
                    pause_frame.metadata["obsidience_output"] = output_binding
                yield pause_frame
            while True:
                item = await queue.get()
                if item is None:
                    break
                if isinstance(item, tuple):
                    yield RenderedSpeechFrame(*item)
                    continue
                if isinstance(item, BaseException):
                    # Exception text can contain owner text or private paths.
                    # Preserve only this synthesis's exact playback identity.
                    successful = False
                    error = ErrorFrame(error="Pocket TTS speech delivery failed")
                    error.metadata["obsidience_playback_error"] = output_binding
                    yield error
                    break
                if first_pcm and self._playback is not None:
                    first_pcm = False
                    self._playback.record_timing("first_pcm", timing, since="tts_started_ns")
                pcm_bytes += len(item)
                audio_frame = TTSAudioRawFrame(item, TTS_SAMPLE_RATE, 1)
                if output_binding is not None:
                    audio_frame.metadata["obsidience_output"] = output_binding
                yield audio_frame
        finally:
            cancelled.set()
            halt.set()
            # Cancellation retains ownership until Pocket's native work drains,
            # including repeated cancellation while waiting for its join.
            await _join_tts_worker(worker)
        if pcm_bytes % CHUNK_BYTES:
            pad_frame = TTSAudioRawFrame(b"\0" * (-pcm_bytes % CHUNK_BYTES), TTS_SAMPLE_RATE, 1)
            if output_binding is not None:
                pad_frame.metadata["obsidience_output"] = output_binding
            yield pad_frame
        yield TTSStoppedFrame()
        if output_binding is not None:
            yield ReplyFinished(output_binding, successful and pcm_bytes > 0)


WOW_TTS_DEFAULT_PORT = 8766
WOW_TTS_MAX_BODY_BYTES = 16_384
WOW_TTS_MAX_HEADER_BYTES = 8_192
WOW_TTS_MAX_TEXT_CHARS = 1_200
WOW_TTS_CACHE_MAX_ENTRIES = 24
WOW_TTS_CACHE_TTL_SECS = 45.0
WOW_TTS_PREWARM_MAX_SEGMENTS = 6
WOW_TTS_PREWARM_MAX_SEGMENT_CHARS = 1_200
WOW_TTS_ALLOWED_SAMPLE_RATES = frozenset({16_000, 22_050, 24_000, 32_000, 44_100, 48_000})
WOW_TTS_STREAM_CHUNK_BYTES = 32_768
WOW_TTS_PREBUFFER_SECS = 5.0  # 240,000 bytes @ 24 kHz mono (~150 ms warm ONNX synth)


def _resolve_wow_sample_rate(raw: object, default: int = TTS_SAMPLE_RATE) -> int:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        sr = int(raw)
        if sr in WOW_TTS_ALLOWED_SAMPLE_RATES:
            return sr
    elif isinstance(raw, str) and raw.strip().isdigit():
        sr = int(raw.strip())
        if sr in WOW_TTS_ALLOWED_SAMPLE_RATES:
            return sr
    return default


def _resolve_wow_tts_port(port: int | None = None) -> int:
    if port is not None:
        return int(port)
    raw = os.environ.get("OBSIDIENCE_WOW_TTS_PORT", "").strip()
    if raw:
        try:
            parsed = int(raw)
            if 0 <= parsed <= 65535:
                return parsed
        except ValueError:
            pass
    return WOW_TTS_DEFAULT_PORT


class _PcmCacheEntry:
    """In-flight or completed PCM synthesis buffer shared across readers."""

    def __init__(self, key: tuple[str, str, int], *, from_prewarm: bool = False) -> None:
        self.key = key
        self.from_prewarm = from_prewarm
        self.chunks: list[bytes] = []
        self.done = False
        self.error: str | None = None
        self.created_at = time.monotonic()
        self.readers = 0
        self.cancelled = threading.Event()
        self.halt = threading.Event()
        self._waiters: set[asyncio.Event] = set()

    def _notify(self) -> None:
        for waiter in list(self._waiters):
            waiter.set()

    def append_chunk(self, chunk: bytes) -> None:
        self.chunks.append(chunk)
        self._notify()

    def finish(self, error: str | None = None) -> None:
        self.error = error
        self.done = True
        self._notify()

    async def wait_for_update(
        self,
        seen_chunks: int,
        disconnected: asyncio.Event | None = None,
    ) -> bool:
        """Wait until new PCM arrives, synthesis finishes, or client disconnects."""
        if len(self.chunks) > seen_chunks or self.done:
            return True
        if disconnected is not None and disconnected.is_set():
            return False
        waiter = asyncio.Event()
        self._waiters.add(waiter)
        try:
            if len(self.chunks) > seen_chunks or self.done:
                return True
            if disconnected is None:
                await waiter.wait()
                return True
            if disconnected.is_set():
                return False
            wait_task = asyncio.create_task(waiter.wait())
            disc_task = asyncio.create_task(disconnected.wait())
            done, pending = await asyncio.wait(
                {wait_task, disc_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for pending_task in pending:
                pending_task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            return not (disc_task in done or disconnected.is_set())
        finally:
            self._waiters.discard(waiter)


class LoopbackTTSHttpServer:
    """Loopback HTTP/1.0 streaming Spoken Players ONNX TTS server for in-WoW SAPI playback."""

    def __init__(self, *, port: int | None = None) -> None:
        self._requested_port = _resolve_wow_tts_port(port)
        self._server: asyncio.AbstractServer | None = None
        self._clients: set[asyncio.Task[Any]] = set()
        self._preload_task: asyncio.Task[Any] | None = None
        self._pcm_cache: dict[tuple[str, str, int], _PcmCacheEntry] = {}
        self._prewarm_pending: dict[tuple[str, int], tuple[object, list[str], int]] = {}
        self._prewarm_wakeup = asyncio.Event()
        self._prewarm_task: asyncio.Task[Any] | None = None
        self._active_prewarm_entry: _PcmCacheEntry | None = None
        self._last_pcm_sample_rate: int = TTS_SAMPLE_RATE
        self._closing = False
        self.spatial_engine: Any = None
        self._spoken_onnx: Any = None
        try:
            from .spoken_onnx import SpokenOnnxTTS

            spoken = SpokenOnnxTTS()
            if spoken.available:
                self._spoken_onnx = spoken
                logger.info(
                    "wow-tts Spoken Players ONNX backend ready ({} voices)",
                    len(spoken.status().get("supported_voices") or ()),
                )
        except Exception as exc:
            logger.warning("wow-tts Spoken Players ONNX unavailable: {}", type(exc).__name__)

    def _uses_spoken_onnx(self, voice: str | None) -> bool:
        return bool(self._spoken_onnx is not None and self._spoken_onnx.supports(voice))

    @property
    def port(self) -> int | None:
        if self._server is None or not self._server.sockets:
            return None
        return int(self._server.sockets[0].getsockname()[1])

    async def start(self) -> bool:
        try:
            self._closing = False
            self._server = await asyncio.start_server(
                self._handle_client,
                host="127.0.0.1",
                port=self._requested_port,
                reuse_address=True,
                limit=65_536,
            )
            if self._preload_task is None or self._preload_task.done():
                self._preload_task = asyncio.create_task(
                    self._preload_wow_voices(),
                    name="wow-tts-voice-preload",
                )
            return True
        except OSError as exc:
            logger.warning(
                "wow-tts loopback HTTP server failed to bind 127.0.0.1:{}: {}",
                self._requested_port, exc,
            )
            self._server = None
            return False

    async def close(self) -> None:
        self._closing = True
        self._prewarm_pending.clear()
        server, self._server = self._server, None
        if server is not None:
            server.close()

        preload_task, self._preload_task = self._preload_task, None
        if preload_task is not None:
            preload_task.cancel()

        active_prewarm = self._active_prewarm_entry
        if active_prewarm is not None:
            active_prewarm.cancelled.set()
            active_prewarm.halt.set()

        prewarm_task, self._prewarm_task = self._prewarm_task, None
        if prewarm_task is not None:
            prewarm_task.cancel()

        clients = list(self._clients)
        for task in clients:
            task.cancel()

        tasks = [t for t in (preload_task, prewarm_task, *clients) if t is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        self._pcm_cache.clear()
        if server is not None:
            await server.wait_closed()

    async def stop(self) -> None:
        await self.close()

    async def _preload_wow_voices(self) -> None:
        if self._spoken_onnx is not None and not self._closing:
            try:
                await asyncio.to_thread(self._spoken_onnx.preload, "wow_orc_male")
            except Exception as exc:
                logger.warning("wow-tts ONNX preload failed: {}", type(exc).__name__)

    def _prune_pcm_cache(self, now: float | None = None) -> None:
        if now is None:
            now = time.monotonic()
        expired = [
            key for key, entry in self._pcm_cache.items()
            if entry.done and (now - entry.created_at) >= WOW_TTS_CACHE_TTL_SECS
        ]
        for key in expired:
            self._pcm_cache.pop(key, None)
        while len(self._pcm_cache) > WOW_TTS_CACHE_MAX_ENTRIES:
            victim = next((key for key, entry in self._pcm_cache.items() if entry.done), None)
            if victim is None:
                break
            self._pcm_cache.pop(victim, None)

    def _get_cache_entry(self, key: tuple[str, str, int]) -> _PcmCacheEntry | None:
        self._prune_pcm_cache()
        entry = self._pcm_cache.get(key)
        if entry is None:
            return None
        if entry.done and entry.error is not None:
            self._pcm_cache.pop(key, None)
            return None
        return entry

    def _put_cache_entry(self, entry: _PcmCacheEntry) -> None:
        self._pcm_cache.pop(entry.key, None)
        self._pcm_cache[entry.key] = entry
        self._prune_pcm_cache()

    def _available_voices(self) -> list[str]:
        if self._spoken_onnx is None:
            return []
        return sorted(self._spoken_onnx.status().get("supported_voices") or ())

    def _predict_voice_key(self, requested: object) -> str | None:
        if self._spoken_onnx is None:
            return None
        raw = requested.strip() if isinstance(requested, str) else ""
        if raw and self._uses_spoken_onnx(raw):
            return raw.casefold()
        return self._spoken_onnx.default_voice()

    async def _resolve_voice(self, requested: object) -> str | None:
        return self._predict_voice_key(requested)

    def _enqueue_prewarm(
        self,
        requested_voice: object,
        segments: list[str],
        *,
        sample_rate: int | None = None,
    ) -> int:
        voice_key = self._predict_voice_key(requested_voice)
        if not voice_key:
            return 0
        sr = _resolve_wow_sample_rate(sample_rate, default=self._last_pcm_sample_rate)
        requested_set = set(segments)
        to_queue = [
            seg for seg in segments
            if self._get_cache_entry((voice_key, seg, sr)) is None
        ]
        pending_key = (voice_key, sr)

        # Replace any older unstarted prewarm queue for this voice/rate without
        # disturbing an active POST /pcm stream.
        if to_queue:
            self._prewarm_pending[pending_key] = (requested_voice, to_queue, sr)
        else:
            self._prewarm_pending.pop(pending_key, None)

        active = self._active_prewarm_entry
        if (
            active is not None
            and active.key[0] == voice_key
            and active.key[2] == sr
            and active.readers == 0
            and active.key[1] not in requested_set
        ):
            if self._pcm_cache.get(active.key) is active:
                self._pcm_cache.pop(active.key, None)
            active.cancelled.set()
            active.halt.set()

        if to_queue and not self._closing:
            if self._prewarm_task is None or self._prewarm_task.done():
                self._prewarm_task = asyncio.create_task(
                    self._prewarm_loop(),
                    name="wow-tts-prewarm",
                )
            self._prewarm_wakeup.set()
        return len(to_queue)

    def _pop_next_prewarm_item(self) -> tuple[object, str, int] | None:
        while self._prewarm_pending:
            pending_key, (requested_voice, segments, sr) = next(iter(self._prewarm_pending.items()))
            if not segments:
                self._prewarm_pending.pop(pending_key, None)
                continue
            text = segments.pop(0)
            if not segments:
                self._prewarm_pending.pop(pending_key, None)
            return requested_voice, text, sr
        return None

    async def _prewarm_loop(self) -> None:
        try:
            while not self._closing:
                next_item = self._pop_next_prewarm_item()
                if next_item is None:
                    self._prewarm_wakeup.clear()
                    if not self._prewarm_pending:
                        await self._prewarm_wakeup.wait()
                    continue
                requested_voice, text, sr = next_item
                voice = await self._resolve_voice(requested_voice)
                if not voice:
                    continue
                key = (voice, text, sr)
                if self._get_cache_entry(key) is not None:
                    continue
                entry = _PcmCacheEntry(key, from_prewarm=True)
                self._put_cache_entry(entry)
                self._active_prewarm_entry = entry
                try:
                    await self._synthesize_into_entry(entry)
                finally:
                    if self._active_prewarm_entry is entry:
                        self._active_prewarm_entry = None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("wow-tts prewarm loop error: {}", type(exc).__name__)

    async def _synthesize_into_entry(self, entry: _PcmCacheEntry) -> None:
        voice, clean, sample_rate = entry.key
        loop = asyncio.get_running_loop()
        cancelled = entry.cancelled
        halt = entry.halt
        error_box: list[str] = []

        def synthesize() -> None:
            try:
                if self._spoken_onnx is None or not self._spoken_onnx.supports(voice):
                    error_box.append("spoken_onnx_unavailable")
                    return
                for pcm in self._spoken_onnx.iter_pcm_chunks(
                    voice, clean, cancelled=cancelled, sample_rate=sample_rate
                ):
                    if cancelled.is_set() or halt.is_set():
                        break
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(entry.append_chunk, pcm)
            except BaseException as exc:
                if not cancelled.is_set():
                    error_box.append(type(exc).__name__)

        worker = threading.Thread(target=synthesize, name="wow-onnx-prewarm", daemon=False)
        worker.start()
        try:
            await _join_tts_worker(worker)
        except asyncio.CancelledError:
            cancelled.set()
            halt.set()
            await _join_tts_worker(worker)
            if self._pcm_cache.get(entry.key) is entry:
                self._pcm_cache.pop(entry.key, None)
            entry.finish("cancelled")
            raise

        if cancelled.is_set() or error_box or not entry.chunks:
            if self._pcm_cache.get(entry.key) is entry:
                self._pcm_cache.pop(entry.key, None)
            reason = (
                error_box[0] if error_box
                else "cancelled" if cancelled.is_set()
                else "empty"
            )
            if error_box:
                logger.warning("wow-tts prewarm synthesis failed: {}", reason)
            entry.finish(reason)
            return

        entry.created_at = time.monotonic()
        entry.finish(None)

    @staticmethod
    async def _send_json(writer: asyncio.StreamWriter, status: str, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        writer.write(
            f"HTTP/1.0 {status}\r\n"
            "Content-Type: application/json\r\n"
            "Connection: close\r\n"
            "\r\n".encode("ascii") + body
        )
        await writer.drain()

    async def _read_json_payload(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        headers: dict[str, str],
    ) -> dict[str, Any] | None:
        raw_length = headers.get("content-length")
        if raw_length is None:
            await self._send_json(writer, "400 Bad Request", {"error": "missing_content_length"})
            return None
        try:
            content_length = int(raw_length)
        except ValueError:
            await self._send_json(writer, "400 Bad Request", {"error": "invalid_content_length"})
            return None
        if content_length < 0:
            await self._send_json(writer, "400 Bad Request", {"error": "invalid_content_length"})
            return None
        if content_length > WOW_TTS_MAX_BODY_BYTES:
            await self._send_json(writer, "413 Payload Too Large", {"error": "body_too_large"})
            return None

        try:
            raw_body = (
                await asyncio.wait_for(reader.readexactly(content_length), timeout=5.0)
                if content_length else b""
            )
        except (TimeoutError, asyncio.IncompleteReadError, OSError):
            await self._send_json(writer, "400 Bad Request", {"error": "incomplete_body"})
            return None

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            await self._send_json(writer, "400 Bad Request", {"error": "invalid_json"})
            return None
        if not isinstance(payload, dict):
            await self._send_json(writer, "400 Bad Request", {"error": "invalid_payload"})
            return None
        return payload

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._clients.add(task)
        try:
            sock = writer.get_extra_info("socket")
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

            try:
                raw_request = await asyncio.wait_for(reader.readline(), timeout=5.0)
            except (TimeoutError, asyncio.LimitOverrunError, OSError):
                return
            if not raw_request:
                return
            header_bytes = len(raw_request)
            try:
                request_line = raw_request.decode("ascii").strip()
            except UnicodeDecodeError:
                await self._send_json(writer, "400 Bad Request", {"error": "invalid_request_line"})
                return
            parts = request_line.split()
            if len(parts) != 3 or parts[2] not in {"HTTP/1.0", "HTTP/1.1"}:
                await self._send_json(writer, "400 Bad Request", {"error": "invalid_request_line"})
                return
            method, target = parts[0].upper(), parts[1].split("?", 1)[0]

            headers: dict[str, str] = {}
            for _ in range(64):
                try:
                    raw_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
                except (TimeoutError, asyncio.LimitOverrunError, OSError):
                    return
                if not raw_line or raw_line in {b"\r\n", b"\n"}:
                    break
                header_bytes += len(raw_line)
                if header_bytes > WOW_TTS_MAX_HEADER_BYTES:
                    await self._send_json(writer, "431 Request Header Fields Too Large", {"error": "headers_too_large"})
                    return
                try:
                    line = raw_line.decode("latin-1").strip()
                except UnicodeDecodeError:
                    await self._send_json(writer, "400 Bad Request", {"error": "invalid_header"})
                    return
                if ":" in line:
                    key, value = line.split(":", 1)
                    headers[key.strip().lower()] = value.strip()

            if target == "/health":
                if method != "GET":
                    await self._send_json(writer, "405 Method Not Allowed", {"error": "method_not_allowed"})
                    return
                self._prune_pcm_cache()
                await self._send_json(writer, "200 OK", {
                    "ok": True,
                    "backend": "spoken_onnx",
                    "sample_rate": TTS_SAMPLE_RATE,
                    "voices": self._available_voices(),
                    "cache_entries": len(self._pcm_cache),
                    "spoken_onnx": self._spoken_onnx.status() if self._spoken_onnx is not None else None,
                    "spatial": self.spatial_engine.status() if self.spatial_engine is not None else None,
                })
                return

            if target == "/prewarm":
                if method != "POST":
                    await self._send_json(writer, "405 Method Not Allowed", {"error": "method_not_allowed"})
                    return
                payload = await self._read_json_payload(reader, writer, headers)
                if payload is None:
                    return
                segments: list[str] = []
                if "segments" in payload:
                    raw_segments = payload.get("segments")
                    if not isinstance(raw_segments, list):
                        await self._send_json(writer, "400 Bad Request", {"error": "invalid_segments"})
                        return
                    seen: set[str] = set()
                    for item in raw_segments:
                        if not isinstance(item, str):
                            continue
                        clean_seg = " ".join(item.split()).strip()
                        if (
                            not clean_seg
                            or len(clean_seg) > WOW_TTS_PREWARM_MAX_SEGMENT_CHARS
                            or clean_seg in seen
                        ):
                            continue
                        seen.add(clean_seg)
                        segments.append(clean_seg)
                        if len(segments) >= WOW_TTS_PREWARM_MAX_SEGMENTS:
                            break
                elif "text" in payload:
                    raw_text = payload.get("text")
                    if not isinstance(raw_text, str):
                        await self._send_json(writer, "400 Bad Request", {"error": "invalid_text"})
                        return
                    clean_seg = " ".join(raw_text.split()).strip()
                    if clean_seg and len(clean_seg) <= WOW_TTS_PREWARM_MAX_SEGMENT_CHARS:
                        segments.append(clean_seg)
                else:
                    await self._send_json(writer, "400 Bad Request", {"error": "missing_segments"})
                    return

                queued = self._enqueue_prewarm(
                    payload.get("voice"),
                    segments,
                    sample_rate=payload.get("sample_rate"),
                )
                await self._send_json(writer, "200 OK", {"ok": True, "queued": queued})
                return

            if target != "/pcm":
                await self._send_json(writer, "404 Not Found", {"error": "not_found"})
                return
            if method != "POST":
                await self._send_json(writer, "405 Method Not Allowed", {"error": "method_not_allowed"})
                return

            payload = await self._read_json_payload(reader, writer, headers)
            if payload is None:
                return

            raw_text = payload.get("text")
            if not isinstance(raw_text, str):
                await self._send_json(writer, "400 Bad Request", {"error": "missing_text"})
                return
            clean = " ".join(raw_text.split())[:WOW_TTS_MAX_TEXT_CHARS].strip()
            if not clean:
                await self._send_json(writer, "400 Bad Request", {"error": "empty_text"})
                return

            voice = await self._resolve_voice(payload.get("voice"))
            if not voice:
                await self._send_json(writer, "503 Service Unavailable", {"error": "spoken_onnx_unavailable"})
                return
            sample_rate = _resolve_wow_sample_rate(payload.get("sample_rate"), default=TTS_SAMPLE_RATE)
            self._last_pcm_sample_rate = sample_rate
            pcm_hdr = (
                "HTTP/1.0 200 OK\r\n"
                "Content-Type: application/octet-stream\r\n"
                f"X-Sample-Rate: {sample_rate}\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode("ascii")
            cache_key = (voice, clean, sample_rate)
            entry = self._get_cache_entry(cache_key)
            if entry is not None and entry.done and entry.error is None:
                writer.write(pcm_hdr)
                pending_buf = bytearray()
                for chunk in entry.chunks:
                    pending_buf.extend(chunk)
                    if len(pending_buf) >= WOW_TTS_STREAM_CHUNK_BYTES:
                        await self._flush_pending_pcm(writer, pending_buf, flush_all=False)
                if pending_buf:
                    await self._flush_pending_pcm(writer, pending_buf, flush_all=True)
                elif not entry.chunks:
                    await writer.drain()
                return

            if entry is not None and not entry.done:
                await self._stream_from_entry(
                    reader, writer, entry, pcm_hdr=pcm_hdr, sample_rate=sample_rate
                )
                return

            # Drop this utterance from any unstarted prewarm queue to avoid duplicate work,
            # and cancel any stale-rate unattached in-flight prewarm for the same text.
            pending_key = (voice, sample_rate)
            pending = self._prewarm_pending.get(pending_key)
            if pending is not None and clean in pending[1]:
                pending[1][:] = [seg for seg in pending[1] if seg != clean]
                if not pending[1]:
                    self._prewarm_pending.pop(pending_key, None)
            for (c_voice, c_text, c_rate), c_entry in list(self._pcm_cache.items()):
                if c_voice == voice and c_text == clean and c_rate != sample_rate and not c_entry.done and c_entry.readers == 0:
                    c_entry.cancelled.set()

            await self._stream_pcm(
                reader, writer, voice, clean, sample_rate=sample_rate, pcm_hdr=pcm_hdr
            )
        except (ConnectionResetError, BrokenPipeError, OSError):
            pass
        finally:
            try:
                if not writer.is_closing():
                    writer.close()
                with contextlib.suppress(OSError, ConnectionError):
                    await writer.wait_closed()
            finally:
                if task is not None:
                    self._clients.discard(task)

    @staticmethod
    def _prebuffer_target_bytes(sample_rate: int) -> int:
        # Pre-buffer up to 5.0 s of mono s16le audio (240,000 B @ 24 kHz) or EOF before
        # sending HTTP/1.0 200 OK so short/medium lines land in one smooth burst and long
        # utterances start with a 5 s runway.
        return max(WOW_TTS_STREAM_CHUNK_BYTES, int(sample_rate * 2 * WOW_TTS_PREBUFFER_SECS))

    @staticmethod
    async def _flush_pending_pcm(
        writer: asyncio.StreamWriter,
        pending: bytearray,
        *,
        flush_all: bool = False,
        chunk_size: int = WOW_TTS_STREAM_CHUNK_BYTES,
    ) -> None:
        while len(pending) >= chunk_size or (flush_all and pending):
            if writer.is_closing():
                return
            take = min(len(pending), chunk_size)
            writer.write(bytes(pending[:take]))
            del pending[:take]
            await writer.drain()

    async def _stream_from_entry(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        entry: _PcmCacheEntry,
        *,
        pcm_hdr: bytes = b"",
        sample_rate: int = TTS_SAMPLE_RATE,
    ) -> None:
        disconnected = asyncio.Event()
        prebuf_target = self._prebuffer_target_bytes(sample_rate)
        headers_sent = not bool(pcm_hdr)
        pending = bytearray()

        def _on_writer_closed(fut: asyncio.Future[Any]) -> None:
            if not fut.cancelled():
                with contextlib.suppress(BaseException):
                    fut.exception()
                disconnected.set()

        async def _watch_peer_eof() -> None:
            try:
                while not disconnected.is_set():
                    data = await reader.read(1)
                    if not data:
                        break
            except asyncio.CancelledError:
                return
            except (ConnectionError, OSError):
                pass
            disconnected.set()

        close_watcher = asyncio.create_task(writer.wait_closed())
        close_watcher.add_done_callback(_on_writer_closed)
        eof_watcher = asyncio.create_task(_watch_peer_eof())
        entry.readers += 1
        idx = 0
        try:
            while not disconnected.is_set():
                while idx < len(entry.chunks):
                    pending.extend(entry.chunks[idx])
                    idx += 1

                if not headers_sent:
                    if entry.done and entry.error is not None and not pending:
                        logger.warning("wow-tts prewarm stream failed: {}", entry.error)
                        if not writer.is_closing() and not disconnected.is_set():
                            await self._send_json(
                                writer, "503 Service Unavailable", {"error": "tts_synthesis_failed"}
                            )
                        return
                    if len(pending) >= prebuf_target or entry.done:
                        if writer.is_closing() or disconnected.is_set():
                            return
                        writer.write(pcm_hdr)
                        headers_sent = True
                        if pending:
                            await self._flush_pending_pcm(writer, pending, flush_all=entry.done)
                        else:
                            await writer.drain()
                elif pending:
                    await self._flush_pending_pcm(writer, pending, flush_all=entry.done)

                if idx < len(entry.chunks):
                    continue
                if entry.done:
                    if pending and not writer.is_closing() and not disconnected.is_set():
                        await self._flush_pending_pcm(writer, pending, flush_all=True)
                    if entry.error is not None:
                        logger.warning("wow-tts prewarm stream failed: {}", entry.error)
                    break
                if not await entry.wait_for_update(idx, disconnected):
                    break
        except (ConnectionResetError, BrokenPipeError, OSError):
            pass
        finally:
            entry.readers -= 1
            for watcher in (eof_watcher, close_watcher):
                if not watcher.done():
                    watcher.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await watcher

    async def _stream_pcm(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        voice: str,
        clean: str,
        *,
        sample_rate: int = TTS_SAMPLE_RATE,
        pcm_hdr: bytes = b"",
    ) -> None:
        loop = asyncio.get_running_loop()
        pcm_queue: asyncio.Queue[bytes | BaseException | None] = asyncio.Queue(maxsize=16)
        cancelled = threading.Event()
        halt = threading.Event()
        disconnected = asyncio.Event()
        collected: list[bytes] = []
        pending = bytearray()
        prebuf_target = self._prebuffer_target_bytes(sample_rate)
        headers_sent = not bool(pcm_hdr)
        clean_finish = False

        def _on_writer_closed(fut: asyncio.Future[Any]) -> None:
            if not fut.cancelled():
                with contextlib.suppress(BaseException):
                    fut.exception()
                cancelled.set()
                halt.set()
                disconnected.set()

        async def _watch_peer_eof() -> None:
            try:
                while not disconnected.is_set():
                    data = await reader.read(1)
                    if not data:
                        break
            except asyncio.CancelledError:
                return
            except (ConnectionError, OSError):
                pass
            cancelled.set()
            halt.set()
            disconnected.set()

        def put(item: bytes | BaseException | None) -> bool:
            future = asyncio.run_coroutine_threadsafe(pcm_queue.put(item), loop)
            while not cancelled.is_set():
                try:
                    future.result(timeout=0.05)
                    return True
                except TimeoutError:
                    continue
            future.cancel()
            return False

        def synthesize() -> None:
            try:
                if self._spoken_onnx is None or not self._spoken_onnx.supports(voice):
                    if not cancelled.is_set():
                        put(RuntimeError("Spoken Players ONNX TTS unavailable"))
                    return
                for pcm in self._spoken_onnx.iter_pcm_chunks(
                    voice, clean, cancelled=cancelled, sample_rate=sample_rate
                ):
                    if cancelled.is_set() or halt.is_set():
                        break
                    if not put(pcm):
                        halt.set()
                        break
            except BaseException:
                if not cancelled.is_set():
                    put(RuntimeError("Spoken Players ONNX loopback speech delivery failed"))
            finally:
                if not cancelled.is_set():
                    put(None)

        close_watcher = asyncio.create_task(writer.wait_closed())
        close_watcher.add_done_callback(_on_writer_closed)
        eof_watcher = asyncio.create_task(_watch_peer_eof())
        worker = threading.Thread(target=synthesize, name="wow-onnx-tts", daemon=False)
        worker.start()
        try:
            while not disconnected.is_set():
                if not pcm_queue.empty():
                    item = pcm_queue.get_nowait()
                else:
                    get_task = asyncio.create_task(pcm_queue.get())
                    disc_task = asyncio.create_task(disconnected.wait())
                    done, pending_tasks = await asyncio.wait(
                        {get_task, disc_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for pending_task in pending_tasks:
                        pending_task.cancel()
                    if pending_tasks:
                        await asyncio.gather(*pending_tasks, return_exceptions=True)
                    if disc_task in done or disconnected.is_set():
                        break
                    item = get_task.result()
                if item is None:
                    if not disconnected.is_set() and not writer.is_closing():
                        if not headers_sent:
                            writer.write(pcm_hdr)
                            headers_sent = True
                            if pending:
                                await self._flush_pending_pcm(writer, pending, flush_all=True)
                            else:
                                await writer.drain()
                        elif pending:
                            await self._flush_pending_pcm(writer, pending, flush_all=True)
                    clean_finish = not disconnected.is_set() and not writer.is_closing()
                    break
                if isinstance(item, BaseException):
                    logger.warning("wow-tts synthesis failed: {}", type(item).__name__)
                    if not headers_sent and not disconnected.is_set() and not writer.is_closing():
                        await self._send_json(
                            writer, "503 Service Unavailable", {"error": "tts_synthesis_failed"}
                        )
                        headers_sent = True
                    break
                if writer.is_closing() or disconnected.is_set():
                    cancelled.set()
                    halt.set()
                    break
                collected.append(item)
                pending.extend(item)
                if not headers_sent:
                    if len(pending) >= prebuf_target:
                        writer.write(pcm_hdr)
                        headers_sent = True
                        await self._flush_pending_pcm(writer, pending, flush_all=False)
                elif len(pending) >= WOW_TTS_STREAM_CHUNK_BYTES:
                    await self._flush_pending_pcm(writer, pending, flush_all=False)
        except (ConnectionResetError, BrokenPipeError, OSError):
            cancelled.set()
            halt.set()
        finally:
            cancelled.set()
            halt.set()
            await _join_tts_worker(worker)
            for watcher in (eof_watcher, close_watcher):
                if not watcher.done():
                    watcher.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await watcher

        if clean_finish and collected and not self._closing:
            key = (voice, clean, sample_rate)
            existing = self._pcm_cache.get(key)
            if existing is None or existing.done:
                cached = _PcmCacheEntry(key, from_prewarm=False)
                cached.chunks = collected
                cached.done = True
                cached.created_at = time.monotonic()
                self._put_cache_entry(cached)

    async def synthesize_spatial_pcm(
        self,
        requested_voice: object,
        text: str,
        on_chunk: Any,
        cancelled: threading.Event,
        halt: threading.Event,
        *,
        sample_rate: int = 48_000,
    ) -> bool:
        """Synthesize mono s16le PCM off the render thread for 3D spatial playback."""
        clean = " ".join(text.split())[:WOW_TTS_MAX_TEXT_CHARS].strip()
        if not clean or cancelled.is_set() or self._closing:
            return False

        voice = await self._resolve_voice(requested_voice)
        if not voice or cancelled.is_set() or self._closing:
            return False

        sr = _resolve_wow_sample_rate(sample_rate, default=48_000)
        cached = self._get_cache_entry((voice, clean, sr))
        if cached is not None and cached.done and cached.error is None and cached.chunks:
            for chunk in cached.chunks:
                if cancelled.is_set():
                    return False
                on_chunk(chunk)
            return True

        produced = False
        error_box: list[str] = []

        def synthesize() -> None:
            nonlocal produced
            try:
                if self._spoken_onnx is None or not self._spoken_onnx.supports(voice):
                    error_box.append("spoken_onnx_unavailable")
                    return
                for pcm in self._spoken_onnx.iter_pcm_chunks(
                    voice, clean, cancelled=cancelled, sample_rate=sr, flush_marker=True
                ):
                    if cancelled.is_set() or halt.is_set():
                        break
                    on_chunk(pcm)
                    if pcm:
                        produced = True
            except BaseException as exc:
                if not cancelled.is_set():
                    error_box.append(type(exc).__name__)

        worker = threading.Thread(target=synthesize, name="wow-onnx-spatial", daemon=False)
        worker.start()
        try:
            await _join_tts_worker(worker)
        except asyncio.CancelledError:
            cancelled.set()
            halt.set()
            await _join_tts_worker(worker)
            raise

        if error_box:
            logger.warning("wow-spatial synthesis failed: {}", error_box[0])
            return False
        return produced and not cancelled.is_set()


# Barge-in (owner decision 2026-10-19), Realtime mode: a Silero onset over a
# reply ducks it at once, sustained speech holds it, recognized words commit the
# existing interruption, and quiet without them resumes it where it was held.
# LiveKit Agents pauses after 0.5 s and resumes false alarms; Voice-Light ducks -15 dB.
BARGE_IN_DUCK_GAIN = 10.0 ** (-15.0 / 20.0)
BARGE_IN_PAUSE_SECS = 0.5  # Owner speech this long holds the reply.
# Quiet this long without committed words resumes it. The first partial comes
# 0.7-0.95 s after onset, so up to ~0.5 s after a short burst's quiet edge.
BARGE_IN_RESUME_SECS = 1.5
BARGE_IN_MAX_HOLD_SECS = 4.0  # Word-less noise never holds a reply longer.
BARGE_IN_POLL_SECS = 0.02


class PlaybackCommands:
    """One pending Task reply, invalidated before preparation or synthesis.

    A reply opened with ``open`` accepts ``speak_append`` chunks under the same
    generation and epoch: they queue behind it for the one serialized Pocket
    producer, so playback continues without a gap or an interruption. Its
    outcome cue follows only the final chunk (see ``close_reply``).
    Owner speech over a reply ducks or holds its audio (``owner_voice``).
    """

    def __init__(self) -> None:
        self.generation = -1
        self.epoch = 0
        # FIFO of (generation, epoch, text, timing, playback_id, outcome, open, voice, is_progress).
        self._queued: list[tuple[int, int, str, dict | None, str, str | None, bool, object, bool]] = []
        # The open reply accepting appends, its unfinished chunks, a final
        # outcome waiting for the last chunk, and any unsuccessful chunk.
        self._reply: tuple[int, int, str] | None = None
        self._reply_voice = None
        self._reply_target = "executive"
        self._reply_open_follow_up = False
        self._chunks = 0
        self._closing: str | None = None
        self._chunk_failed = False
        self._last_text = ""  # The open or latest reply's last spoken chunk.
        self._preparing: asyncio.Task | None = None
        self._controller_ready = asyncio.Event()
        self._startup_pending = True
        self._cue_assets = load_assets(Path(__file__).resolve().parents[3] / "state/realtime-cues")
        self._ready_cue_binding: tuple[int, int] | None = None
        self._pending_ready_cue_binding: tuple[int, int] | None = None
        self._output = None
        self._turn_taking = None
        self._reply_active = False
        # The latest reply's playback id and how many of its chunks had begun
        # audible output; owner barge-in reports them before invalidation.
        self._playing: str | None = None
        self._audible = 0
        # Only chunks whose PCM reached output, never queued/future reply text.
        self._echo_chunks: list[dict] = []
        # Barge-in: enabled by run(); the owner-speech episode over a reply and
        # the gain last written, so every change ramps within one chunk.
        self.barge_in = False
        self._barge: dict | None = None
        self._duck = 1.0

    def owner_voice(self, speaking: bool) -> None:
        """One raw Silero edge from capture: start, extend or end a barge-in."""
        now = time.monotonic()
        barge = self._barge
        if barge is not None and barge["quiet"] is not None and now - barge["quiet"] >= BARGE_IN_RESUME_SECS:
            self.end_barge_in("released", barge["quiet"])
            barge = None
        if not speaking:
            if barge is not None and barge["quiet"] is None:
                barge["quiet"] = now
            return
        if barge is not None:
            barge["quiet"] = None  # Speech resumed within the window: the same barge-in.
            return
        turn = self._turn_taking
        if (self.barge_in and turn is not None and turn.mode == "realtime" and turn._reply_playing()
                and not turn._desktop_echo_only):
            self._barge = {"onset": now, "quiet": None, "paused": False, "ducked": False}

    def end_barge_in(self, outcome: str, at: float | None = None) -> None:
        """Close the barge-in: ``committed`` by words, ``released`` without them."""
        barge, self._barge = self._barge, None
        if barge is not None and barge["ducked"]:
            # Counts and durations only, to tune false alarms (residual echo, coughs).
            emit("barge_in", outcome=outcome, generation=self.generation, paused=barge["paused"],
                 speech_ms=round(max(0.0, (time.monotonic() if at is None else at) - barge["onset"]) * 1000))

    def _barge_in_level(self, now: float) -> tuple[float, bool]:
        """The reply gain and whether its audio is held, at ``now``."""
        barge = self._barge
        if barge is None:
            return 1.0, False
        quiet = barge["quiet"]
        if quiet is not None and now - quiet >= BARGE_IN_RESUME_SECS:
            self.end_barge_in("released", quiet)
            return 1.0, False
        spoken = (now if quiet is None else quiet) - barge["onset"]
        return BARGE_IN_DUCK_GAIN, (BARGE_IN_PAUSE_SECS <= spoken
                                    and now - barge["onset"] < BARGE_IN_MAX_HOLD_SECS)

    async def barge_in_audio(self, frame: TTSAudioRawFrame, on_hold) -> None:
        """Hold one reply chunk while the owner keeps speaking, then scale it.

        Holding stops writing, so the reply resumes at this exact sample; an
        interruption cancels the output task and with it this wait.
        """
        gain, hold = self._barge_in_level(time.monotonic())
        while hold:
            if not self._barge["paused"]:
                self._barge["paused"] = True
                on_hold()
            await asyncio.sleep(BARGE_IN_POLL_SECS)
            gain, hold = self._barge_in_level(time.monotonic())
        if gain < 1.0:
            self._barge["ducked"] = True
        start, self._duck = self._duck, gain
        if start == gain == 1.0 or not frame.audio:
            return
        samples = np.frombuffer(frame.audio, dtype="<i2").astype(np.float32)
        ramp = np.linspace(start, gain, samples.size, dtype=np.float32) if start != gain else gain
        frame.audio = np.clip(samples * ramp, -32768, 32767).astype("<i2").tobytes()

    def cancel_cues(self) -> None:
        self._ready_cue_binding = None
        self._pending_ready_cue_binding = None
        if self._turn_taking is not None:
            self._turn_taking.close_follow_up("cancelled")

    def cue_current(self, marker) -> bool:
        turn = self._turn_taking
        if marker.cue_name in OPENING_CUES and self._ready_cue_binding == (marker.generation, marker.epoch):
            return True
        if marker.cue_name == "follow_up" and turn is not None:
            return (bool(turn._follow_up_question) and turn._follow_up_target == "executive"
                    and not self._reply_active
                    and turn._follow_up_reply == (marker.generation, marker.epoch)
                    and (marker.generation, marker.epoch) == (self.generation, self.epoch)
                    and time.monotonic() < turn._follow_up_until)
        # Harness's natural-speech cancellation may arrive before the queued
        # marker. It must not delay this local acknowledgement. Command text
        # still suppresses an unstarted cue; explicit cancellation clears both
        # pending and started bindings.
        pending_ready = (marker.cue_name in OPENING_CUES
                         and self._pending_ready_cue_binding == (marker.generation, marker.epoch))
        return (((marker.generation, marker.epoch) == (self.generation, self.epoch) or pending_ready)
                and (marker.cue_name in OPENING_CUES or not (turn and turn._user_speaking_buffer.strip()))
                # A spotted name chirps before ASR text opens the window.
                and (marker.cue_name not in OPENING_CUES or (not self._reply_active and turn
                                                             and (turn._wake_open or turn._wake_spotted)
                                                             and turn._wake_cue_eligible)))

    async def queue_cue(self, name: str, generation: int) -> None:
        pcm = self._cue_assets.get(name) if isinstance(name, str) else None
        if not pcm or type(generation) is not int or generation != self.generation or self._output is None:
            return
        marker = CueMarker(name, generation, self.epoch)
        if not self.cue_current(marker):
            return
        if name in OPENING_CUES:
            self._pending_ready_cue_binding = (marker.generation, marker.epoch)
        # Admit ordinary frames to the existing output processor: TTS
        # synthesis gaps and zero-PCM failures must not hold cue delivery.
        for frame in (marker, CueAudioFrame(pcm, 24000, 1), CueMarker(name, generation, self.epoch, True)):
            await self._output.queue_frame(frame)

    async def cue(self, task: PipelineTask, command: dict) -> None:
        name, generation = command.get("name"), command.get("generation")
        await self.queue_cue(name, generation)

    def invalidate(self, generation: int | None = None, *, preserve_ready: bool = False) -> bool:
        if generation is not None and (
            type(generation) is not int or generation < self.generation
        ):
            return False
        if generation is None or self._controller_ready.is_set():
            self._startup_pending = False
        if self._turn_taking is not None:
            self._turn_taking.close_follow_up("cancelled")
        if not preserve_ready:
            self.cancel_cues()
        self._reply_active = False
        self.generation = self.generation + 1 if generation is None else generation
        self.epoch += 1
        self._queued = []
        self._reply, self._chunks, self._closing = None, 0, None
        self._reply_target = "executive"
        self._reply_open_follow_up = False
        self._playing, self._audible = None, 0
        self._echo_chunks.clear()
        self._barge, self._duck = None, 1.0  # The audio it governed is discarded.
        if self._output is not None and hasattr(self._output, "abort_side_sink"):
            self._output.abort_side_sink()
        if generation is not None:
            self._controller_ready.set()
        return True

    def accepts(self, frame: TTSSpeakFrame) -> bool:
        binding = frame.metadata.get("obsidience_playback")
        return binding is None or binding == (self.generation, self.epoch)

    def record_timing(self, stage: str, timing: dict | None, *, since: str = "",
                      duration_ms: float | None = None) -> None:
        if (not isinstance(timing, dict)
                or (timing.get("generation"), timing.get("epoch")) != (self.generation, self.epoch)):
            return
        now = time.monotonic_ns()
        payload = {key: timing[key] for key in ("generation", "speech_sequence", "turn_id", "run_id")}
        payload.update(stage=stage, monotonic_ns=now)
        if since and type(timing.get(since)) is int:
            payload["duration_ms"] = max(0, now - timing[since]) / 1_000_000
        elif duration_ms is not None:
            payload["duration_ms"] = duration_ms
        if stage == "first_pcm":
            timing["first_pcm_ns"] = now
        emit("speech_timing", **payload)

    def _timing_context(self, command: dict) -> dict | None:
        # Startup speech and malformed/unbound diagnostics have no Task identity.
        if (type(command.get("speech_sequence")) is not int
                or not 0 < command["speech_sequence"] < 2**31
                or any(not isinstance(command.get(key), str) or not command[key]
                       or len(command[key]) > 96 or not command[key].isascii()
                       or any(not (c.isalnum() or c in "-_:.") for c in command[key])
                       for key in ("turn_id", "run_id"))):
            return None
        return {key: command[key] for key in ("generation", "speech_sequence", "turn_id", "run_id")} | {
            "epoch": self.epoch, "received_ns": time.monotonic_ns(),
        }

    def speak(self, task: PipelineTask, command: dict) -> None:
        generation = command.get("generation")
        text = " ".join(str(command.get("text", "")).split())
        if type(generation) is not int or generation < self.generation or not text:
            return
        if self._turn_taking is not None:
            self._turn_taking.close_follow_up("superseded")
        if self._output is not None and hasattr(self._output, "abort_side_sink"):
            self._output.abort_side_sink()
        self._reply_active = True
        self._echo_chunks.clear()
        self._startup_pending = False
        self._controller_ready.set()
        self.generation = generation
        self.epoch += 1
        timing = self._timing_context(command)
        self.record_timing("speech_received", timing)
        playback_id = command.get("playback_id", "startup")
        opened = command.get("open") is True and isinstance(playback_id, str)
        self._reply = (generation, self.epoch, playback_id) if opened else None
        self._reply_voice = command.get("tts_voice")
        self._reply_target = str(command.get("target") or "executive").strip().lower() or "executive"
        self._reply_open_follow_up = bool(command.get("open_follow_up"))
        self._playing = playback_id if isinstance(playback_id, str) else None
        self._audible = 0
        self._chunks, self._closing, self._chunk_failed = 1, None, False
        self._last_text = text
        is_progress = bool(command.get("acknowledgement"))
        self._queued = [(generation, self.epoch, text, timing, playback_id,
                         None if opened else command.get("outcome"), opened, self._reply_voice, is_progress)]
        self._start_preparing(task)

    async def speak_append(self, task: PipelineTask, command: dict) -> None:
        """Queue one more chunk of the open reply, or report why it is ignored."""
        generation, playback_id = command.get("generation"), command.get("playback_id")
        text = " ".join(str(command.get("text", "")).split())
        opened = command.get("open") is True
        is_progress = bool(command.get("acknowledgement"))
        if self._reply is None or self._reply != (generation, self.epoch, playback_id):
            emit("speak_append_ignored",
                 generation=generation if type(generation) is int else None,
                 playback_id=(playback_id if isinstance(playback_id, str) and 0 < len(playback_id) <= 96
                              and all(c.isascii() and (c.isalnum() or c in "-_:.") for c in playback_id)
                              else None),
                 reason="closed" if self._reply is None else "superseded")
            return
        if not opened:
            self._reply = None  # The final chunk closes the reply.
        if not is_progress and self._queued:
            # Drop any unstarted progress milestone once real reply audio or close arrives.
            kept = [item for item in self._queued if not item[8]]
            dropped = len(self._queued) - len(kept)
            if dropped:
                self._queued = kept
                self._chunks = max(0, self._chunks - dropped)
        outcome = None if opened else command.get("outcome")
        if text:
            self._reply_active = True
            self._chunks += 1
            if not is_progress:
                self._last_text = text
            # Only the first words after a spoken acknowledgement carry timing.
            timing = self._timing_context(command)
            self.record_timing("speech_received", timing)
            self._queued.append((generation, self.epoch, text, timing, playback_id, outcome, opened,
                                 self._reply_voice, is_progress))
            self._start_preparing(task)
        elif not opened:
            # Nothing left to say: the outcome cue follows the last chunk.
            if self._chunks:
                self._closing = outcome
            else:
                await self.close_reply(self._closing_cue(outcome), generation)

    def _start_preparing(self, task: PipelineTask) -> None:
        if self._preparing is None or self._preparing.done():
            self._preparing = asyncio.create_task(
                self._prepare(task), name="speech-playback-prepare",
            )

    def _closing_cue(self, outcome) -> str | None:
        return ("error" if self._chunk_failed or outcome == "failed"
                else "complete" if outcome == "completed" else None)

    async def close_reply(self, name: str | None, generation: int) -> None:
        """Close the current reply, all of whose audio has been written.

        A completed question arms a bounded answer expectation and chirps without
        a speech/cancellation edge. Other replies leave a quiet directed follow-up.
        """
        turn = self._turn_taking
        if self._reply_target == "wow_chat":
            return
        if self._reply_target == "squancher":
            if (name == "complete" and turn is not None and generation == self.generation
                    and (_QUESTION_END.search(self._last_text) or self._reply_open_follow_up)
                    and turn.follow_up((self.generation, self.epoch), quiet=True, target="squancher")):
                turn.open_follow_up((self.generation, self.epoch), finished=True)
            return
        if (name == "complete" and turn is not None and generation == self.generation
                and _QUESTION_END.search(self._last_text)
                and turn.follow_up((self.generation, self.epoch))):
            if not self._cue_assets.get("follow_up"):
                # Missing local cue assets already fail open and stay silent.
                turn.open_follow_up((self.generation, self.epoch), finished=True)
                return
            await self.queue_cue("follow_up", generation)
            return
        if (name == "complete" and turn is not None and generation == self.generation):
            turn.follow_up((self.generation, self.epoch), quiet=True)
        if name:
            await self.queue_cue(name, generation)

    def chunk_audible(self, binding) -> None:
        """Count one real reply chunk of the current reply whose first PCM was written."""
        if (isinstance(binding, dict) and not binding.get("acknowledgement")
                and (binding.get("generation"), binding.get("epoch")) == (self.generation, self.epoch)):
            self._audible += 1

    def echo_audible(self, binding, text: str) -> None:
        if (isinstance(binding, dict)
                and (binding.get("generation"), binding.get("epoch")) == (self.generation, self.epoch)):
            words = _echo_words(text)
            if words:
                self._echo_chunks.append({"binding": (self.generation, self.epoch),
                                          "words": words, "written": time.monotonic()})
                self._echo_chunks = self._echo_chunks[-2:]

    def echo_written(self, binding) -> None:
        if (self._echo_chunks and isinstance(binding, dict)
                and self._echo_chunks[-1]["binding"] == (binding.get("generation"), binding.get("epoch"))
                == (self.generation, self.epoch)):
            self._echo_chunks[-1]["written"] = time.monotonic()

    def echo_references(self) -> list[tuple[str, ...]]:
        now = time.monotonic()
        chunks = [chunk["words"] for chunk in self._echo_chunks
                  if chunk["binding"] == (self.generation, self.epoch)
                  and now - chunk["written"] <= PLAYBACK_ECHO_TAIL_SECS]
        # Two actually started adjacent chunks also cover ASR delayed across a
        # sentence boundary; queued appends are absent from this reference.
        return [tuple(word for chunk in chunks for word in chunk)] if chunks else []

    def interrupted_reply(self) -> dict:
        """The unfinished reply that owner speech is cutting off, if any.

        ``heard_chunks`` counts its chunks (``speak`` then each ``speak_append``)
        whose audio had started; the rest was never played.
        """
        if self._playing is None or (self._reply is None and not self._chunks):
            return {}
        return {"playback_id": self._playing, "heard_chunks": self._audible}

    def reply_continues(self, binding) -> bool:
        """True while another chunk of this reply is queued behind it."""
        return (isinstance(binding, dict) and self._chunks > 1
                and (binding.get("generation"), binding.get("epoch")) == (self.generation, self.epoch))

    def reply_finished(self, binding: dict, successful: bool) -> str | None:
        """Account one played chunk of the current reply; return its closing cue."""
        if (binding.get("generation"), binding.get("epoch")) != (self.generation, self.epoch):
            return None
        self._chunk_failed |= not successful
        self._chunks = max(0, self._chunks - 1)
        if self._chunks:
            return None
        self._reply_active = False
        self.cancel_cues()
        if binding.get("open"):
            if self._closing is None:
                return None  # More text may still be appended.
            outcome, self._closing = self._closing, None
        else:
            outcome = binding.get("outcome")
        return self._closing_cue(outcome)

    async def startup(self, task: PipelineTask, text: str) -> None:
        # Speak once the pipeline starts. Reconnecting speech sends no initial
        # cancellation, so waiting for one deferred this announcement until a
        # later STOP or typed turn. A command received before start still sets
        # the generation; earlier user activity supersedes the announcement.
        if not text.strip():
            self._startup_pending = False
            return
        if self._startup_pending:
            self.speak(task, {"generation": self.generation, "text": text})

    async def _prepare(self, task: PipelineTask) -> None:
        try:
            while self._queued:
                generation, epoch, text, timing, playback_id, outcome, opened, voice, is_progress = self._queued.pop(0)
                # Capture already uses the resident AEC feed, including while
                # waiting for a wake word or hearing other speaker playback.
                if (generation, epoch) != (self.generation, self.epoch):
                    continue
                self.record_timing("aec_ready", timing, since="received_ns")
                frame = TTSSpeakFrame(text)
                frame.metadata["obsidience_playback"] = (generation, epoch)
                frame.metadata["obsidience_timing"] = timing
                frame.metadata["obsidience_voice"] = voice
                frame.metadata["obsidience_output"] = {
                    "generation": generation, "epoch": epoch, "playback_id": playback_id,
                    "outcome": outcome, "open": opened, "acknowledgement": is_progress,
                    "target": self._reply_target,
                }
                await task.queue_frame(frame)
        except Exception as exc:
            self.invalidate()
            emit("fatal", error=f"Task playback preparation failed: {exc}")
            await task.queue_frame(EndFrame())

    async def close(self) -> None:
        self.invalidate()
        self._controller_ready.set()
        if self._preparing is not None:
            await self._preparing


class ObsidienceTaskBridge(FrameProcessor):
    """The only Obsidience seam: transcripts out and Task replies back in."""

    def __init__(self, playback: PlaybackCommands | None = None) -> None:
        super().__init__()
        self.playback = playback or PlaybackCommands()

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        interrupted = {}
        if isinstance(frame, StartInterruptionFrame) and not frame.metadata.get("obsidience_playback_cancel"):
            # What owner speech cut off; invalidation forgets the reply.
            interrupted = self.playback.interrupted_reply()
            self.playback.end_barge_in("committed")
            self.playback.invalidate(preserve_ready=True)
        await super().process_frame(frame, direction)
        sequence = frame.metadata.get("obsidience_speech_sequence")
        correlation = {"speech_sequence": sequence} if type(sequence) is int and sequence > 0 else {}
        revision = frame.metadata.get("obsidience_mode_revision")
        if type(revision) is int:
            correlation["mode_revision"] = revision
        wake_target = frame.metadata.get("obsidience_wake_target")
        if isinstance(wake_target, str) and wake_target and wake_target != "executive":
            correlation["target"] = wake_target
        if isinstance(frame, TranscriptionFrame):
            text = " ".join(frame.text.split())
            if text and not (text.startswith("(") and text.endswith(")")):
                timing = frame.metadata.get("obsidience_speech_timing")
                candidate = frame.metadata.get("obsidience_candidate_revision")
                emit("speech_candidate" if type(candidate) is int else "transcript_final",
                     text=text, **correlation,
                     **({"candidate_revision": candidate} if type(candidate) is int else {}),
                     **({"readdressed": True} if frame.metadata.get("obsidience_readdressed") is True else {}),
                     **({"speech_timing": timing} if timing else {}))
        elif isinstance(frame, StartInterruptionFrame):
            if not frame.metadata.get("obsidience_playback_cancel"):
                emit("interruption", **correlation, **interrupted)
        elif isinstance(frame, TTSSpeakFrame) and not self.playback.accepts(frame):
            return
        elif isinstance(frame, UserStartedSpeakingFrame):
            emit("speech_detected", **correlation)
        elif isinstance(frame, UserStoppedSpeakingFrame):
            emit("speech_ended", **correlation)
        await self.push_frame(frame, direction)


async def command_loop(
    task: PipelineTask,
    playback: PlaybackCommands | None = None,
    *,
    tts: "PocketTTSService | None" = None,
) -> None:
    playback = playback or PlaybackCommands()
    try:
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                await playback.close()
                await task.queue_frame(EndFrame())
                return
            try:
                command = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(command, dict):
                continue
            kind = command.get("type")
            if kind == "cue":
                await playback.cue(task, command)
            elif kind == "open_follow_up":
                turn = playback._turn_taking
                target = str(command.get("target") or "squancher").strip().lower() or "squancher"
                gen = command.get("generation")
                if (turn is not None
                        and turn.mode == "wake"
                        and not turn._wake_open
                        and not turn._mode_waiting_for_stop
                        and not playback._reply_active
                        and not playback._chunks
                        and playback._reply is None):
                    if type(gen) is int:
                        if gen < playback.generation:
                            continue
                        playback.generation = gen
                    elif playback.generation < 0:
                        playback.generation = 0
                    playback._playing = None
                    reply = (playback.generation, playback.epoch)
                    raw_wait = command.get("wait_secs")
                    wait_secs = float(raw_wait) if isinstance(raw_wait, (int, float)) and raw_wait > 0 else None
                    if turn.follow_up(
                        reply,
                        quiet=True,
                        target=target,
                        question="squancher_panel",
                        wait_secs=wait_secs,
                    ):
                        turn.open_follow_up(reply, finished=True)
            elif kind == "close_listening":
                turn = playback._turn_taking
                target = str(command.get("target") or "").strip().lower()
                reason = str(command.get("reason") or "cancelled").strip().lower() or "cancelled"
                if turn is not None and turn.mode == "wake":
                    if turn._follow_up_reply is not None and (not target or turn._follow_up_target == target):
                        turn.close_follow_up(reason)
                    if turn._wake_open and (not target or turn._wake_target == target):
                        await turn._close_wake()
                        if turn._have_sent_user_started_speaking and not turn._vad_user_speaking:
                            await turn._handle_user_interruption(UserStoppedSpeakingFrame())
                            turn._have_sent_user_started_speaking = False
                        turn._emit("wake_idle", mode_revision=turn.mode_revision, reason=reason)
                    elif (
                        turn._wake_pending
                        and (not target or getattr(turn, "_pending_wake_target", None) == target)
                    ):
                        pending_target = getattr(turn, "_pending_wake_target", target or "executive")
                        await turn._close_wake()
                        turn._emit(
                            "wake_pending_cancelled",
                            mode_revision=turn.mode_revision,
                            target=pending_target,
                            reason=reason,
                        )
            elif kind == "speak":
                if tts is not None and "tts_voice" in command:
                    requested_voice = command["tts_voice"]
                    if not tts.has_desktop_voice(requested_voice):
                        if isinstance(requested_voice, str):
                            try:
                                await tts.load_desktop_voice(requested_voice)
                            except Exception as exc:
                                logger.warning(
                                    "desktop voice lazy-load failed for {!r}: {}",
                                    requested_voice, type(exc).__name__,
                                )
                                command.pop("tts_voice", None)
                        else:
                            command.pop("tts_voice", None)
                playback.speak(task, command)
            elif kind == "speak_append":
                await playback.speak_append(task, command)
            elif kind == "desktop_voice_load" and tts is not None:
                request_id, voice = command.get("request_id"), command.get("voice")
                if not isinstance(request_id, str) or re.fullmatch(r"[0-9a-f]{32}", request_id) is None:
                    continue
                if not isinstance(voice, str):
                    continue
                loaded = False
                try:
                    await tts.load_desktop_voice(voice)
                    loaded = True
                except Exception as exc:
                    logger.warning("desktop voice load failed: {}", type(exc).__name__)
                emit("desktop_voice_loaded", request_id=request_id, voice=voice, loaded=loaded)
            elif kind == "cancel":
                if not playback.invalidate(
                    command.get("generation"), preserve_ready=command.get("stop_playback", True) is False,
                ):
                    continue
                if command.get("stop_playback", True) is True:
                    await task.queue_frame(SpeechResetFrame())
                    frame = StartInterruptionFrame()
                    frame.metadata["obsidience_playback_cancel"] = True
                    await task.queue_frame(frame)
            elif kind == "speech_admission":
                if (command.get("action") in {"accept", "discard"}
                        and all(type(command.get(key)) is int and command[key] >= 0
                                for key in ("speech_sequence", "candidate_revision", "mode_revision"))):
                    await task.queue_frame(SpeechAdmissionFrame(
                        action=command["action"], speech_sequence=command["speech_sequence"],
                        candidate_revision=command["candidate_revision"], mode_revision=command["mode_revision"],
                    ))
            elif kind == "stop":
                await playback.close()
                await task.queue_frame(EndFrame())
                return
            elif kind == "mode" and command.get("mode") in {"wake", "realtime"}:
                revision = command.get("mode_revision")
                if type(revision) is int and revision >= 0:
                    playback.cancel_cues()
                    playback.epoch += 1
                    playback._turn_taking._wake_cue_eligible = False
                    await task.queue_frame(ListeningModeFrame(command["mode"], revision))
    finally:
        await playback.close()


def create_stt(args: argparse.Namespace):
    from obsidience.harness.config import CONFIG

    dtype = CONFIG.extras.get("realtime_asr_dtype", "bfloat16")
    if dtype not in ASR_DTYPES:
        raise ValueError("realtime_asr_dtype must be one of: " + ", ".join(ASR_DTYPES))
    phrases = CONFIG.extras.get("realtime_asr_phrases", str(ASR_PHRASES))
    extra_phrases: list[str] = []
    for agent in _parse_desk_agents(getattr(args, "desk_agent", ())):
        for term in (agent["wake_word"], *agent.get("wake_aliases", ())):
            extra_phrases.extend((term, term.lower()))
    return UtteranceNeMoSTTService(
        silence_gate=CONFIG.extras.get("realtime_asr_silence_gate", True) is not False,
        asr_dtype=dtype,
        boost_phrases=None if phrases is False else load_boost_phrases(
            phrases, args.wake_word, tuple(extra_phrases)
        ),
        early_final=CONFIG.extras.get("realtime_asr_early_final", False) is True,
        model=args.asr_model,
        device="cuda:0",
        sample_rate=SAMPLE_RATE,
        params=NeMoSTTInputParams(
            att_context_size=[70, 1],
            frame_len_in_secs=0.08,
            raw_audio_frame_len_in_secs=0.02,
            buffer_size=4,
        ),
        has_turn_taking=False,
        backend="legacy",
        decoder_type="rnnt",
        audio_passthrough=True,
    )


async def run(args: argparse.Namespace) -> None:
    probe = pyaudio.PyAudio()
    try:
        pulse_devices = [
            index
            for index in range(probe.get_device_count())
            if probe.get_device_info_by_index(index).get("name") == "pulse"
        ]
    finally:
        probe.terminate()
    if len(pulse_devices) != 1:
        raise RuntimeError("Pipecat could not resolve the local PulseAudio device")

    playback = PlaybackCommands()
    input_timing = SpeechInputTiming()
    from obsidience.harness.config import CONFIG

    # Provisional VAD must not pump reply volume; recognized speech still interrupts.
    playback.barge_in = CONFIG.extras.get("realtime_barge_in_ducking", False) is True
    short_replies = CONFIG.extras.get("realtime_short_replies", True) is not False
    # Read at each Silero pause, after the pipeline (and turn_taking) exists.
    model = str(CONFIG.extras.get("realtime_smart_turn_model", SMART_TURN_MODEL))
    turn_analyzer = (smart_turn_analyzer(lambda: turn_taking.turn_pending(),
                                         lambda: short_replies and turn_taking.turn_short_reply(),
                                         model_path=None if model == "bundled" else model)
                     if CONFIG.extras.get("realtime_smart_turn", True) is not False else None)
    desk_agents = tuple(_parse_desk_agents(getattr(args, "desk_agent", ())))
    wake_spotter = None
    if CONFIG.extras.get("realtime_wake_spotter", True) is not False:
        try:
            from .wakeword import WakeWordSpotter
            wake_spotter = WakeWordSpotter(WAKE_SPOTTER_MODEL)
            if wake_spotter.wake_word.strip().lower() != args.wake_word.strip().lower():
                raise ValueError("the spotter model was trained for another wake word")
        except Exception as exc:
            # A missing package or model keeps ASR-only wake detection.
            wake_spotter = None
            emit("wake_spotter_unavailable", error=type(exc).__name__)
    transport = NeMoLocalAudioTransport(
        LocalAudioTransportParams(
            input_device_index=pulse_devices[0],
            output_device_index=pulse_devices[0],
            audio_in_enabled=True,
            audio_in_channels=2 if args.input_channel == "left" else 1,
            audio_out_enabled=True,
            vad_analyzer=SileroVADAnalyzer(
                sample_rate=SAMPLE_RATE,
                params=VADParams(
                    confidence=0.2,
                    start_secs=0.10,
                    stop_secs=(SMART_TURN_VAD_STOP_SECS if turn_analyzer is not None
                               else TRANSCRIPT_IDLE_SECS),
                    min_volume=0.0,
                ),
            ),
            turn_analyzer=turn_analyzer,
            audio_in_sample_rate=SAMPLE_RATE,
            audio_out_sample_rate=TTS_SAMPLE_RATE,
            audio_out_10ms_chunks=4,
        ), playback=playback, input_channel=args.input_channel,
    )
    stt = create_stt(args)
    turn_taking = ObsidienceNeMoTurnTakingService(
        timing=input_timing,
        playback=playback,
        mode=args.mode,
        mode_revision=args.mode_revision,
        wake_word=args.wake_word,
        desk_agents=desk_agents,
        smart_turn=turn_analyzer is not None,
        semantic_turns=CONFIG.extras.get("realtime_semantic_turns", False) is True,
        wake_spotter=wake_spotter,
        use_vad=True,
        use_diar=False,
        max_buffer_size=2,
        bot_stop_delay=0.5,
        # Wake mode ignores them: is_backchannel() is Realtime-only.
        backchannel_phrases=list(BACKCHANNEL_PHRASES),
    )
    playback._turn_taking = turn_taking
    bridge = ObsidienceTaskBridge(playback)
    tts = PocketTTSService(root=Path(args.pocket_root), voice=args.voice, playback=playback)

    playback._output = transport.output()
    pipeline = Pipeline(
        [
            transport.input(),
            stt,
            turn_taking,
            bridge,
            tts,
            transport.output(),
        ]
    )
    task = PipelineTask(
        pipeline,
        params=PipelineParams(
            allow_interruptions=True,
            audio_in_sample_rate=SAMPLE_RATE,
            audio_out_sample_rate=TTS_SAMPLE_RATE,
            enable_metrics=False,
            enable_usage_metrics=False,
            idle_timeout=None,
        ),
        idle_timeout_secs=None,
        cancel_on_idle_timeout=False,
    )

    @task.event_handler("on_pipeline_error")
    async def on_pipeline_error(task: PipelineTask, frame: ErrorFrame) -> None:
        binding = frame.metadata.get("obsidience_playback_error")
        if (not isinstance(binding, dict)
                or type(binding.get("generation")) is not int
                or type(binding.get("epoch")) is not int
                or (binding["generation"], binding["epoch"])
                != (playback.generation, playback.epoch)
                or not isinstance(binding.get("playback_id"), str)
                or not 0 < len(binding["playback_id"]) <= 96
                or any(not (c.isascii() and (c.isalnum() or c in "-_:."))
                       for c in binding["playback_id"])):
            return
        emit("playback_error", generation=binding["generation"], epoch=binding["epoch"],
             playback_id=binding["playback_id"], code="pocket_tts_failed")

    @task.event_handler("on_pipeline_started")
    async def on_pipeline_started(task: PipelineTask, frame: Frame) -> None:
        emit("transport_ready", transport="pipecat.local")
        emit(
            "runtime_ready",
            mode=args.mode,
            mode_revision=args.mode_revision,
            semantic_turns=turn_taking._semantic_turns,
            asr="nvidia/nemotron-speech-streaming-en-0.6b",
            asr_chunk_ms=160,
            wake_spotter=wake_spotter is not None,
            tts="pocket-tts-3.3.0+9aa7a7f-cpu",
            voice=args.voice,
            cues=sorted(playback._cue_assets),
            desk_agents=[agent["name"] for agent in desk_agents],
        )
        await playback.startup(task, args.startup_confirmation)

    from .spatial_wow import WowSpatialAudioEngine

    wow_tts_server = LoopbackTTSHttpServer()
    wow_spatial_engine = WowSpatialAudioEngine(
        tts_server=wow_tts_server,
        sink_resolver=_resolve_wow_audio_sink,
    )
    wow_tts_server.spatial_engine = wow_spatial_engine
    await wow_tts_server.start()
    await wow_spatial_engine.start()

    commands = asyncio.create_task(
        command_loop(task, playback, tts=tts), name="speech-commands",
    )
    try:
        await PipelineRunner(handle_sigint=True, handle_sigterm=True).run(task)
    finally:
        await wow_spatial_engine.close()
        await wow_tts_server.close()
        commands.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await commands


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser()
    result.add_argument("--asr-model", required=True)
    result.add_argument("--pocket-root", required=True)
    result.add_argument("--voice", required=True)
    result.add_argument("--input-channel", choices=("mono", "left"), default="mono")
    result.add_argument("--startup-confirmation", default="Realtime active.")
    result.add_argument("--wake-word", default="Computer")
    result.add_argument("--desk-agent", action="append", default=[],
                        help="Secondary desk wake agent JSON spec (repeatable)")
    result.add_argument("--mode", choices=("wake", "realtime"), default="realtime")
    result.add_argument("--mode-revision", type=int, default=0)
    return result


def _pin_cpus() -> None:
    """Keep speech on OBSIDIENCE_SPEECH_CPUS when set, apart from background work."""
    spec = os.environ.get("OBSIDIENCE_SPEECH_CPUS", "").strip()
    if not spec:
        return
    cpus: set[int] = set()
    for part in spec.split(","):
        low, _, high = part.strip().partition("-")
        cpus.update(range(int(low), int(high or low) + 1))
    allowed = os.sched_getaffinity(0)
    if cpus & allowed:
        os.sched_setaffinity(0, cpus & allowed)


def main() -> None:
    _pin_cpus()
    from loguru import logger

    # NeMo/Pipecat DEBUG lines carry recognized words. Stderr is the Harness's
    # crash diagnostic tail, so keep only warnings and errors there.
    logger.remove()
    logger.add(sys.stderr, level="WARNING")
    try:
        asyncio.run(run(parser().parse_args()))
    except KeyboardInterrupt:
        pass
    except BaseException as exc:
        emit("fatal", error=f"{type(exc).__name__}: {exc}"[:1000])
        raise


if __name__ == "__main__":
    main()
