"""Obsidience supervisor for the fixed Pipecat/NeMo speech runtime."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import re
import signal
import subprocess
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Literal

from ..config import CONFIG
from ..conversation import runtime as conversation_runtime
from ..conversation.selection import EXECUTIVE_REF
from ..knowledge.vault import resolver
from ..execution import activity, trace
from ..models import runtime as model_runtime
from . import devices as media_runtime

log = logging.getLogger(__name__)

RealtimePhase = Literal["off", "starting", "wake", "command", "proactive", "suspended", "stopping", "error"]
READY_PHASES = {"wake", "command", "proactive"}

PROJECT_ROOT = Path(__file__).resolve().parents[3]
REALTIME_PYTHON = Path("/var/lib/ai/venvs/obsidience-speech/bin/python")
RUNTIME_ROOT = Path(f"/run/user/{os.getuid()}/obsidience-realtime")
POCKET_ROOT = media_runtime.POCKET_ROOT
NEMOTRON_MODEL = Path(
    "/var/lib/ai/models/obsidience-nemotron-speech-streaming-en-0.6b/"
    "nemotron-speech-streaming-en-0.6b.nemo"
)
MAX_EVENT_TEXT = 512
# Root-owned copy of obsidience/scripts/uma8-power-cycle (installation fact).
UMA8_POWER_CYCLE = "/usr/local/libexec/obsidience-uma8-power-cycle"
# Only hubs verified to cleanly re-enumerate on USB port power cycling (0bda:5411 dropped UMA-8 on 2026-12-29).
UMA8_APPROVED_POWER_HUBS = frozenset({("2109", "2822")})
UMA8_POWER_CYCLE_SECS = 600.0
AUDIO_RECOVERY_BACKOFF_SECS = (5.0, 15.0, 30.0, 60.0)
MAX_EVENTS = 80
MAX_WORKER_EVENT_BYTES = 16_384
RUNTIME_LEASE_OWNER = "obsidience-realtime"
REALTIME_CONFIRMATION = "Realtime active."
DESKTOP_VOICE_LOAD_SECS = 3.0
STDERR_TAIL_LINES = 40
# One automatic recovery per crash window; a repeat within it stays in error.
CRASH_RESTART_DELAY_SECS = 2.0
CRASH_RESTART_WINDOW_SECS = 300.0
AUDIO_MONITOR_BACKOFF_SECS = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)
PULSE_SOCKET = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "pulse" / "native"


_input_speech_timing = trace.input_speech_timing

# Nemotron Streaming ASR regularly transcribes spoken "start WoW" as "start while"
# or "start wall". Normalize only unambiguous whole-utterance game commands so
# ordinary phrases like "wait a while" or "paint the wall" are never altered.
_SPOKEN_WOW_HOMOPHONE = re.compile(
    r"^(?P<prefix>(?:(?:hey|ok(?:ay)?)[,\s]+)?(?:computer[,\s]+)?"
    r"(?:(?:can|could|would)\s+you\s+|please\s+|let['’]?s\s+)*"
    r"(?:go\s+ahead\s+and\s+)?(?:start|launch|open|play|update|patch|close|quit|kill|exit|restart)\s+)"
    r"(?:while|wall)"
    r"(?P<suffix>(?:\s+(?:forever|classic|retail|beta|ptr))?(?:\s+please)?[.!?]*)$",
    re.I,
)


def _normalize_spoken_command(text: str) -> str:
    match = _SPOKEN_WOW_HOMOPHONE.match(text)
    if match is None:
        return text
    return f"{match.group('prefix')}WoW{match.group('suffix')}"

_MD_FENCE = re.compile(r"^[ \t]*(?:```|~~~)[^\n]*(?:\n|$)", re.MULTILINE)
_MD_HEADING = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+(.*?)[ \t#]*$", re.MULTILINE)
_MD_BULLET = re.compile(r"^[ \t]*[-*+•][ \t]+(.*?)[ \t]*$", re.MULTILINE)
_MD_LINK = re.compile(r"!?\[([^\]\n]*)\]\(([^()\s]+)(?:[ \t]+\"[^\"\n]*\")?\)")
_MD_AUTOLINK = re.compile(r"<((?:https?://|www\.)[^>\s]+)>", re.IGNORECASE)
_MD_EMPHASIS = re.compile(
    r"(\*\*|__|~~)(?=\S)(.+?)(?<=\S)\1"
    r"|(?<![\w*])\*(?=[^\s*])([^*\n]*?[^\s*])\*(?![\w*])"
    r"|(?<![\w_])_(?=[^\s_])([^_\n]*?[^\s_])_(?![\w_])"
)
_MD_CODE = re.compile(r"`+([^`\n]*?)`+")
_URL = re.compile(r"\b(?:https?://|www\.)[^\s<>()\[\]{}\"]+", re.IGNORECASE)


def _sentence(match: re.Match) -> str:
    text = match.group(1)
    # A list item or heading ends a spoken phrase once newlines collapse.
    return text if not text or text[-1] in ".!?:;," else text + "."


def _url_host(match: re.Match) -> str:
    url, trail = match.group(0), ""
    while url and url[-1] in ".,;:!?'":
        url, trail = url[:-1], url[-1] + trail
    host = re.sub(r"^(?:https?://)?(?:www\.)?", "", url, flags=re.IGNORECASE)
    host = re.split(r"[/?#]", host, maxsplit=1)[0].rsplit("@", 1)[-1].split(":", 1)[0]
    return (host or url) + trail


def speakable_text(text: str) -> str:
    """Speak Markdown replies as prose; ordinary text passes through unchanged."""
    spoken = _MD_FENCE.sub("", text)
    spoken = _MD_HEADING.sub(_sentence, spoken)
    spoken = _MD_BULLET.sub(_sentence, spoken)
    spoken = _MD_LINK.sub(lambda match: match.group(1) or match.group(2), spoken)
    spoken = _MD_AUTOLINK.sub(r"\1", spoken)
    spoken = _URL.sub(_url_host, spoken)
    spoken = _MD_EMPHASIS.sub(lambda match: match.group(2) or match.group(3) or match.group(4), spoken)
    spoken = _MD_CODE.sub(r"\1", spoken)
    return spoken if spoken.strip() else text


# A spoken phrase ends at terminal punctuation (and closing marks) followed by
# whitespace, or at a line end; a Markdown item or heading is its own phrase.
_SPOKEN_BOUNDARY = re.compile(r"[.!?…][\"'”’)\]*_]*(?=\s)|\n")
_TOOL_TEXT = re.compile(r"\s*(?:\{|[\w.]+\{)")
MAX_PROVISIONAL_CHARS = 2000  # The completion authority's public summary bound.
ACKNOWLEDGEMENT = "On it."  # Spoken once while a slow Tool runs (owner, 2026-10-19).


class ProvisionalReply:
    """Owner-approved early speech for one Executive voice run (2026-10-08).

    A complete sentence from a model step that has emitted no Tool call is
    voiced before completion acceptance, but only after the completion
    authority's own unsupported-claim check passes for it. A later Tool call
    or rejected completion stops the audio through the ordinary playback
    cancellation; acceptance then voices only the unspoken remainder.
    The first sentence opens one worker reply; later sentences and the
    remainder are appended to it, so playback continues without a gap.
    A slow Tool may first open that reply with a short acknowledgement
    (``acknowledge``); everything after it queues behind those words.
    Nothing here is persisted, published as Chat text or used as evidence.
    """

    def __init__(self, speech: "RealtimeSessionManager", generation: int,
                 timing: dict[str, Any], claim_error) -> None:
        self._speech = speech
        self.generation = generation
        self.timing = timing
        self._claim_error = claim_error
        self.halted = False  # Set for the turn by a failed claim or rejection.
        self._live = False
        self._advertised = ()
        self._text = ""
        self._offered = 0
        self.progressive = None  # Shared sentence filter for a staged evidence reply.
        # Raw text handed to the worker and the open worker reply's playback.
        self.sent = ""
        self.playback_id: str | None = None
        # The acknowledgement is spoken at most once per run; the first words
        # after it, not the acknowledgement, carry the turn's speech timing.
        self.acknowledged = False
        self.timed = False

    def begin_step(self, *, eligible: bool, advertised=()) -> None:
        self._live = eligible and not self.halted
        self._advertised = tuple(advertised)
        self._text, self._offered = "", 0


    async def acknowledge(self) -> bool:
        """Say "On it." while a slow Tool runs: once per run, before any reply audio.

        Owner decision 2026-10-19. It is never part of the reply text, Chat,
        memory or evidence; the Tool's caller decides when a Tool is slow.
        """
        if self.acknowledged or self.halted or self.playback_id is not None:
            return False
        self.acknowledged = True
        return await self._speech._provisional_acknowledge(self)

    async def feed(self, event: dict) -> None:
        """Observe one native model stream event of the current step."""
        if not self._live:
            return
        try:
            kind = event.get("type")
            if kind == "tool-call-delta" or (kind == "block-start" and event.get("blockType") == "tool-call"):
                await self.retract()
            elif kind == "text-delta":
                delta = str(event.get("text") or "")
                self._text += delta if self._text else delta.lstrip()
                await self._offer(final=False)
            elif kind == "finish":
                if event.get("reason") == "stop":
                    await self._offer(final=True)
                self._live = False
        except Exception as exc:  # Early speech never fails the model step.
            self.halted, self._live = True, False
            trace.emit("error", f"Early reply speech stopped: {type(exc).__name__}")

    async def retract(self, *, halt: bool = False) -> None:
        """Stop early audio; an accepted reply is then voiced in full."""
        self.halted |= halt
        self._live = False
        await self._speech._provisional_retract(self)

    async def _offer(self, *, final: bool) -> None:
        text, position = self._text, self._offered
        if not position and _TOOL_TEXT.match(text):
            self._live = False  # A textual Tool imitation is never voiced.
            return
        from ..execution.native_turn import imitates_tool, tool_text_start
        if imitates_tool(text, self._advertised):
            self._live = False
            return
        # Prose may precede an invocation. Hold its earliest possible start,
        # including names split across deltas, while earlier sentences can speak.
        held = None if final else tool_text_start(text, self._advertised, partial=True)
        ends = [match.start() if match.group() == "\n" else match.end()
                for match in _SPOKEN_BOUNDARY.finditer(text, position)]
        if final:
            ends.append(len(text))
        for end in ends:
            if held is not None and end > held:
                break
            chunk = text[position:end].rstrip()
            next_position = position + len(chunk)
            if self.progressive is not None:
                selected = self.progressive.select(chunk)
                if not selected:
                    position = self._offered = next_position
                    continue  # SKIP or an exact sentence from an earlier evidence stage.
                chunk = (' ' if self.sent else '') + selected
            if not any(character.isalpha() for character in chunk):
                continue  # Join list numbers and blank lines to the next phrase.
            if position + len(chunk) > MAX_PROVISIONAL_CHARS:
                self._live = False
                return
            if self._claim_error(chunk.strip()):
                # The full completion check decides; nothing more is early.
                self.halted, self._live = True, False
                return
            if not await self._speech._provisional_say(self, chunk):
                self._live = False
                return
            if self.progressive is not None:
                self.progressive.record_spoken(chunk)
            position = self._offered = next_position


def _exit_description(returncode: int) -> str:
    if returncode < 0:
        with contextlib.suppress(ValueError):
            return f"signal {signal.Signals(-returncode).name}"
        return f"signal {-returncode}"
    return f"code {returncode}"


class RealtimeSessionManager:
    def __init__(self, conversation=None, *, requested_state_path: Path | None = None) -> None:
        self._requested_state_path = requested_state_path
        self._lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None
        self._monitor: asyncio.Task[None] | None = None
        self._stderr_drain: asyncio.Task[None] | None = None
        self._restart_task: asyncio.Task[None] | None = None
        self._crash_restart_at: float | None = None
        self._last_exit: dict[str, Any] | None = None
        self._audio_monitor: asyncio.Task[None] | None = None
        self._audio_reconnect_pending = False
        self._audio_reconnect_attempt: tuple | None = None
        self._audio_recovery_task: asyncio.Task[None] | None = None
        self._audio_recovery_attempts = 0
        self._stall_task: asyncio.Task | None = None
        self._uma8_power_cycled_at = -UMA8_POWER_CYCLE_SECS
        self._transport_ready = False
        self._phase: RealtimePhase = "off"
        self._mode = "wake"
        self._desired_mode = "off"
        self._mode_revision = 0
        self._wake_open = False
        self._wake_accepted_cued = False
        self._wake_target = "executive"
        self._desk_agents: list[str] = []
        self._squancher_tasks: set[asyncio.Task] = set()
        self._follow_up_window: tuple[int, int] | None = None
        # The worker's keyword spotter heard the name; ASR text has not opened the window yet.
        self._wake_spotted = False
        self._wake_word = "Computer"
        self._paused_for_work = False
        self._standby_event = asyncio.Event()
        self._standby_task: asyncio.Task | None = None
        self._unsubscribe_activity = None
        self._closed = False
        self._deferred_reply: dict | None = None
        self._requested_proactive = False
        self._started_ns: int | None = None
        self._last_error: str | None = None
        self._vision_source: str | None = None
        self._audio_source = media_runtime.DEFAULT_MICROPHONE
        self._audio_sink = media_runtime.DEFAULT_SPEAKER
        self._input_level = 0.0
        self._capture_active = False
        self._user_speaking = False
        self._speech_sequence = 0
        self._speech_handoff_task: asyncio.Task | None = None
        self._semantic_enabled = CONFIG.extras.get("realtime_semantic_turns", False) is True
        self._semantic_binding: tuple[int, int, int, int] | None = None
        self._semantic_task: asyncio.Task | None = None
        self._semantic_expiry: asyncio.Task | None = None
        self._semantic_ack: tuple[str, asyncio.Future] | None = None
        self._semantic_state = "idle"
        self._semantic_seen: tuple[int, int, int] = (0, 0, 0)
        self._live_transcript: dict[str, Any] | None = None
        self._squancher_live_turn_id: str = ""
        self._squancher_last_partial_text: str = ""
        self._squancher_last_partial_push_at: float = 0.0
        self._squancher_follow_up_active: bool = False
        self._squancher_wake_onset_ns: int = 0
        self._aec_active = False
        self._tts_voice = media_runtime.settings()["tts_voice"]
        self._voice_lock = asyncio.Lock()
        self._voice_ack: tuple[str, str, asyncio.Future[bool]] | None = None
        self._cue_names: list[str] = []
        self._wake_spotter_loaded = False
        self._wake_rejected = {"mid_sentence": 0, "possessive": 0}
        self._events: deque[dict[str, Any]] = deque(maxlen=MAX_EVENTS)
        self._recent_log: deque[str] = deque(maxlen=8)
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._operation = 0
        self._hardware_leased = False
        self._playback_timing_binding: tuple | None = None
        self._playback_timing_stages: set[str] = set()
        self._playback_id: str | None = None
        self._playback_run_id = ""
        # The current playback's id and the text of each chunk the worker
        # received (``speak`` then each ``speak_append``), as it counts them.
        self._spoken: tuple[str, list[str]] | None = None
        self._provisional: ProvisionalReply | None = None
        self.conversation = conversation or conversation_runtime.RUNTIME


    def _awaiting_follow_up(self) -> bool:
        return (self._phase in READY_PHASES and self._mode == "wake"
                and self._follow_up_window is not None
                and self._follow_up_window[0] == self.conversation._generation)

    def scheduler_paused(self) -> bool:
        # Reserve the floor for an invited answer or a confirmed command.
        # Passive room VAD and idle listening do not pause background work.
        return (self._phase in {"starting", "stopping"} or self._wake_open or self._awaiting_follow_up()
                or self._user_speaking or self._semantic_binding is not None
                or (self._speech_handoff_task is not None
                                          and not self._speech_handoff_task.done()))

    async def _prioritize_speech_capture(self) -> None:
        from ..execution.scheduler import foreground_admission

        # Signal through the existing scheduler; each executor joins its own
        # cancellation. Its admission count is transient; capture state above
        # prevents another autonomous run from starting before final dispatch.
        async with foreground_admission("speech.capture"):
            pass

    def _speech_handoff_done(self, task: asyncio.Task) -> None:
        if self._speech_handoff_task is task:
            self._speech_handoff_task = None
        from ..execution.scheduler import wake_scheduler
        wake_scheduler()

    def snapshot(self) -> dict[str, Any]:
        process = self._process
        aec_backend = (media_runtime.realtime_aec_backend()
                       if not self._audio_reconnect_pending else "none")
        return {
            "schema_version": 1,
            "phase": self._phase,
            "mode": self._desired_mode,
            "wake_word": self._wake_word,
            "command_open": self._desired_mode != "off" and (
                self._wake_open or self._awaiting_follow_up() or self._mode == "realtime"),
            "awaiting_follow_up": self._awaiting_follow_up(),
            "executive": self.conversation.readiness(),
            "enabled": self._phase not in {"off", "error"},
            "ready": self._phase in READY_PHASES,
            "transport_ready": self._transport_ready,
            "proactive": self._phase == "proactive",
            "requested_proactive": self._requested_proactive,
            "pid": None if process is None or process.returncode is not None else process.pid,
            "started_monotonic_ns": self._started_ns,
            "last_error": self._last_error,
            "last_exit": self._last_exit,
            "vision_source": self._vision_source,
            "audio_source": self._audio_source,
            "audio_sink": self._audio_sink,
            "input_level": self._input_level,
            "playback": activity.playback(),
            "capture_active": self._capture_active,
            "user_speaking": self._user_speaking,
            "live_transcript": self._live_transcript,
            "acoustic_echo_cancellation": self._aec_active and aec_backend != "none",
            "echo_cancellation_backend": aec_backend,
            "speech": {
                "input_channel": "left" if self._audio_source == media_runtime.UMA8_SOURCE else "mono",
                "transport": "Pipecat LocalAudioTransport 0.0.98",
                "turn_taking": "NVIDIA NeMo Voice Agent",
                "asr": "Nemotron Speech Streaming EN 0.6B",
                "asr_device": model_runtime.DEVICE_LABELS[media_runtime.ASR_DEVICE],
                "asr_chunk_ms": 160,
                "tts": "Pocket TTS 3.3.0+9aa7a7f",
                "tts_device": "CPU",
                "voice": self._tts_voice,
                "cues": list(self._cue_names),
                "wake_spotter": self._wake_spotter_loaded and self._phase in READY_PHASES,
                "wake_rejected": dict(self._wake_rejected),
                "desk_agents": list(self._desk_agents),
                "semantic_turns": self._semantic_enabled,
                "turn_admission": self._semantic_state,
            },
            "scheduler_paused": self.scheduler_paused(),
            "recent_log": list(self._recent_log),
        }

    async def _publish(self, kind: str, **payload: Any) -> None:
        queued_reply = self._deferred_reply and self._phase in {"suspended", "starting"}
        if kind == "state" and self._phase not in READY_PHASES and not queued_reply:
            self._clear_playback()
        state = self.snapshot()
        if state["last_exit"] is not None:
            # Streamed state stays small; GET /api/realtime keeps the tail.
            state["last_exit"] = {key: value for key, value in state["last_exit"].items()
                                  if key != "stderr_tail"}
        event = {
            "type": kind,
            "monotonic_ns": time.monotonic_ns(),
            "state": state,
            **payload,
        }
        self._events.append(event)
        for queue in tuple(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=16)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    async def publish_readiness(self) -> None:
        await self._publish("state", reason="executive_readiness")


    def _model_activity(self, busy: bool) -> None:
        if busy:
            self.conversation.invalidate_readiness()
        self._standby_event.set()

    async def _audio_devices_changed(self) -> None:
        async with self._lock:
            if (self._closed or self._desired_mode == "off"
                    or self._audio_source != media_runtime.UMA8_SOURCE):
                return
            if not self._aec_active and not self._audio_reconnect_pending:
                return
            intact, generation = await asyncio.to_thread(
                media_runtime.uma8_reference_state, self._audio_sink,
            )
            if intact and not self._audio_reconnect_pending:
                return
            lost = self._aec_active
            if lost:
                self._audio_reconnect_pending = True
                self._audio_reconnect_attempt = None
                self._phase = "error"
                self._transport_ready = False
                self._last_error = "Selected UMA-8 audio disconnected; waiting for its capture and hardware reference."
                await self._publish("state", reason="audio_disconnected")
        if lost:
            # Drain the same capture/reference owner; never replay interrupted
            # speech or silently retain a stream on a fallback microphone.
            await self.stop(preserve_requested=True, audio_lost=True)
        async with self._lock:
            if self._closed or self._desired_mode == "off" or not self._audio_reconnect_pending:
                return
            self._phase = "error"
            await self._publish("state", reason="waiting_for_audio")
            if generation is None or generation == self._audio_reconnect_attempt:
                return
            self._audio_reconnect_attempt = generation
            mode, operation = self._desired_mode, self._operation
            if mode == "wake" and model_runtime.RUNTIME.work_requested:
                self._paused_for_work = True
                self._audio_reconnect_pending = False
                self._phase = "suspended"
                self._standby_event.set()
                return
        try:
            await self._start_admitted(mode=mode, audio_reconnect_operation=operation)
        except (OSError, RuntimeError, ValueError) as exc:
            async with self._lock:
                self._last_error = f"Audio reconnection failed: {exc}"[:MAX_EVENT_TEXT]
                if self._audio_reconnect_pending:
                    self._schedule_audio_recovery_retry_locked()
                await self._publish("state", reason="audio_reconnect_failed")

    def _cancel_audio_recovery_locked(self) -> None:
        task, self._audio_recovery_task = self._audio_recovery_task, None
        self._audio_recovery_attempts = 0
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _schedule_audio_recovery_retry_locked(self) -> None:
        if self._closed or self._desired_mode == "off" or not self._audio_reconnect_pending:
            return
        if self._audio_recovery_task is not None and not self._audio_recovery_task.done():
            return
        self._audio_recovery_task = asyncio.create_task(
            self._audio_recovery_loop(),
            name="obsidience-audio-recovery",
        )

    async def _audio_recovery_loop(self) -> None:
        try:
            while True:
                async with self._lock:
                    if self._closed or self._desired_mode == "off" or not self._audio_reconnect_pending:
                        return
                    if self._process is not None and self._process.returncode is None:
                        return
                    attempt = self._audio_recovery_attempts
                    delay = AUDIO_RECOVERY_BACKOFF_SECS[min(attempt, len(AUDIO_RECOVERY_BACKOFF_SECS) - 1)]
                    self._audio_recovery_attempts += 1
                await asyncio.sleep(delay)
                async with self._lock:
                    if self._closed or self._desired_mode == "off" or not self._audio_reconnect_pending:
                        return
                    if self._process is not None and self._process.returncode is None:
                        return
                    if self._audio_source != media_runtime.UMA8_SOURCE:
                        return
                    intact, generation = await asyncio.to_thread(
                        media_runtime.uma8_reference_state, self._audio_sink,
                    )
                    if not intact or generation is None:
                        continue
                    if self._desired_mode == "wake" and model_runtime.RUNTIME.work_requested:
                        self._paused_for_work = True
                        self._audio_reconnect_pending = False
                        self._phase = "suspended"
                        self._standby_event.set()
                        return
                    self._audio_reconnect_attempt = generation
                    mode, operation = self._desired_mode, self._operation
                reset_details = await asyncio.to_thread(media_runtime.reset_uma8_pipewire_streams)
                trace.emit("event", "UMA-8 PipeWire stream recovery reset", reset_details)
                try:
                    await self._start_admitted(mode=mode, audio_reconnect_operation=operation)
                    return
                except (OSError, RuntimeError, ValueError) as exc:
                    async with self._lock:
                        if self._audio_reconnect_pending:
                            self._phase = "error"
                            self._last_error = f"Audio recovery retry failed (attempt {attempt + 1}): {exc}"[:MAX_EVENT_TEXT]
                            trace.emit("error", "Audio recovery retry failed", [self._last_error])
                            await self._publish("state", reason="audio_reconnect_failed")
        except asyncio.CancelledError:
            return
        finally:
            if self._audio_recovery_task is asyncio.current_task():
                self._audio_recovery_task = None

    async def _capture_stalled(self, seconds: Any) -> None:
        """The worker's capture delivered no frames: recover PipeWire streams first."""
        async with self._lock:
            if self._closed or self._desired_mode == "off":
                return
            uma8 = self._audio_source == media_runtime.UMA8_SOURCE
            generation = None
            if uma8:
                _intact, generation = await asyncio.to_thread(
                    media_runtime.uma8_reference_state, self._audio_sink,
                )
                self._audio_reconnect_pending = True
                self._audio_reconnect_attempt = generation
            self._phase = "error"
            self._transport_ready = False
            self._last_error = (
                f"The microphone stopped delivering audio ({seconds} s without frames)"
                + ("; resetting UMA-8 capture stream." if uma8 else ".")
            )[:MAX_EVENT_TEXT]
            details = [self._last_error]
            if uma8:
                details.extend(await asyncio.to_thread(media_runtime.uma8_stall_evidence))
            trace.emit("error", "Microphone capture stalled", details)
            await self._publish("state", reason="audio_stalled")
        await self.stop(preserve_requested=True, audio_lost=True)
        if not uma8:
            return
        # Soft-reset PipeWire ALSA handles before any USB-level hub cycle:
        # zero-headroom XRUNs wedge the PCM state while USB stays healthy.
        reset_details = await asyncio.to_thread(media_runtime.reset_uma8_pipewire_streams)
        trace.emit("event", "UMA-8 PipeWire stream soft reset", reset_details)
        soft_operation = None
        async with self._lock:
            if not self._closed and self._desired_mode != "off" and self._audio_reconnect_pending:
                intact, generation = await asyncio.to_thread(
                    media_runtime.uma8_reference_state, self._audio_sink,
                )
                if intact and generation is not None:
                    self._audio_reconnect_attempt = generation
                    soft_mode, soft_operation = self._desired_mode, self._operation
        if soft_operation is not None:
            try:
                await self._start_admitted(mode=soft_mode, audio_reconnect_operation=soft_operation)
                return
            except (OSError, RuntimeError, ValueError) as exc:
                trace.emit("error", "UMA-8 soft reset restart failed", [str(exc)[:200]])
        hub = await asyncio.to_thread(media_runtime.uma8_hub_vid_pid)
        now = time.monotonic()
        recent = now - self._uma8_power_cycled_at < UMA8_POWER_CYCLE_SECS
        if hub in UMA8_APPROVED_POWER_HUBS and not recent:
            self._uma8_power_cycled_at = now
            result = await asyncio.to_thread(
                subprocess.run, ("/usr/bin/sudo", "-n", UMA8_POWER_CYCLE),
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
            )
            detail = (result.stdout or result.stderr).strip()[:200]
            trace.emit("error" if result.returncode else "event", "UMA-8 power cycle", [detail])
            if result.returncode == 0:
                return
        async with self._lock:
            if self._audio_reconnect_pending:
                self._last_error = (
                    "The UMA-8 capture path stopped; automatic PipeWire recovery retries are scheduled."
                    if hub not in UMA8_APPROVED_POWER_HUBS
                    else (
                        "The UMA-8 capture path stopped again shortly after a power-cycle attempt; automatic recovery retries are scheduled."
                        if recent else
                        "The UMA-8 capture path stopped and power-cycling failed; automatic recovery retries are scheduled."
                    )
                )
                self._schedule_audio_recovery_retry_locked()
                await self._publish("state", reason="audio_stalled")

    def _ensure_audio_monitor(self) -> None:
        if self._audio_monitor is None or self._audio_monitor.done():
            self._audio_monitor = asyncio.create_task(
                self._watch_audio_devices(), name="obsidience-audio-hotplug",
            )

    async def _watch_audio_devices(self) -> None:
        """One device subscription while voice is wanted, recreated after Pulse restarts."""
        attempt = 0
        while not self._closed:
            started = time.monotonic()
            await self._subscribe_audio_devices(restored=attempt > 0)
            if time.monotonic() - started >= 60:
                attempt = 0
            # Bounded backoff, never a tight loop. While voice is off, start()
            # recreates this watcher instead.
            while not self._closed and self._desired_mode != "off":
                await asyncio.sleep(AUDIO_MONITOR_BACKOFF_SECS[
                    min(attempt, len(AUDIO_MONITOR_BACKOFF_SECS) - 1)])
                attempt += 1
                if PULSE_SOCKET.exists():
                    break
            if self._closed or self._desired_mode == "off":
                return

    async def _subscribe_audio_devices(self, *, restored: bool = False) -> None:
        subscription = None
        try:
            subscription = await asyncio.create_subprocess_exec(
                "/usr/bin/pactl", "subscribe", stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, env={**os.environ, "LC_ALL": "C"},
            )
            assert subscription.stdout is not None
            if restored and (self._last_error or "").startswith("Audio hotplug monitor failed"):
                self._last_error = None
                await self._publish("state", reason="audio_monitor_restored")
            await self._audio_devices_changed()
            while line := await subscription.stdout.readline():
                if self._closed:
                    return
                if (b" on source #" in line or b" on sink #" in line) and (
                    b"'new'" in line or b"'remove'" in line
                    or (self._audio_reconnect_pending and b"'change'" in line)
                ):
                    await self._audio_devices_changed()
            raise RuntimeError("the audio-device subscription closed")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._closed:
                self._last_error = f"Audio hotplug monitor failed: {exc}"[:MAX_EVENT_TEXT]
                await self._publish("state", reason="audio_monitor_failed")
        finally:
            if subscription is not None and subscription.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    subscription.terminate()
                try:
                    await asyncio.wait_for(subscription.wait(), timeout=2)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        subscription.kill()
                    await subscription.wait()

    async def _standby(self) -> None:
        while not self._closed:
            await self._standby_event.wait()
            self._standby_event.clear()
            if self._closed:
                return
            if not model_runtime.RUNTIME.work_requested:
                if self._paused_for_work and self._desired_mode == "wake":
                    try:
                        await self._start_admitted(mode="wake", only_if_requested=True)
                    except (OSError, RuntimeError, ValueError):
                        # A new owner may have claimed the GPU on this edge.
                        # Another work boundary can resume it; never retry-loop.
                        if model_runtime.RUNTIME.work_requested:
                            self._phase = "suspended"
                            self._last_error = None
                # Speech admission releases the model before its turn starts. A
                # standby warm in that gap only replaced the admitted request's
                # cached tail, which the turn's next step reuses; the turn (or
                # this candidate's end) prepares standby afterwards.
                if self._semantic_task is None or self._semantic_task.done():
                    self.conversation.prepare_idle()
            await self.publish_readiness()

    async def _yield_for_model(self) -> None:
        if self._desired_mode == "wake":
            self._paused_for_work = True
            # A cancelled model request must still finish the speech handoff;
            # otherwise a stopped worker can retain an unreleasable GPU lease.
            draining = asyncio.create_task(
                self.stop(preserve_requested=True, for_work=True), name="obsidience-speech-yield",
            )
            cancelled = False
            while True:
                try:
                    await asyncio.shield(draining)
                    break
                except asyncio.CancelledError:
                    cancelled = True
                    if draining.done():
                        break
            if cancelled:
                raise asyncio.CancelledError

    async def speak(self, payload: dict) -> None:
        reply, self._provisional = self._provisional, None
        if reply is not None and reply.playback_id is not None:
            text, heard = str(payload.get("text", "")), reply.sent
            if (payload.get("generation") == reply.generation == self.conversation._generation
                    and payload.get("run_id") == reply.timing["run_id"]
                    and text.startswith(heard) and self._phase in READY_PHASES):
                # The accepted reply continues the early audio: append only the
                # unspoken remainder, then its ordinary outcome cue.
                await self._provisional_send(reply, text[len(heard):],
                                             outcome=str(payload.get("outcome") or ""))
                return
            # Different public text supersedes the early audio (new worker epoch).
        payload = {**payload, "text": speakable_text(str(payload.get("text", "")))}
        if self._paused_for_work and self._desired_mode == "wake" and self._phase not in READY_PHASES:
            # One accepted public reply may wait for the same speech owner to
            # regain hardware. Generation changes and Stop discard it.
            self._deferred_reply = self._prepare_playback(payload)
            return
        if self._phase in READY_PHASES:
            await self._send_worker(payload)

    async def speak_text(
        self,
        text: str,
        *,
        outcome: str = "completed",
        voice: str | None = None,
        target: str = "executive",
        open_follow_up: bool = False,
    ) -> bool:
        cleaned = " ".join((text or "").split()).strip()
        if not cleaned or not speakable_text(cleaned):
            return False
        can_defer = self._paused_for_work and self._desired_mode == "wake" and self._phase not in READY_PHASES
        can_send = (
            self._phase in READY_PHASES
            and self._process is not None
            and self._process.returncode is None
            and self._process.stdin is not None
        )
        if not (can_send or can_defer):
            return False
        payload: dict[str, Any] = {
            "type": "speak",
            "text": cleaned,
            "generation": self.conversation._generation,
            "outcome": outcome,
        }
        voice_id = voice.strip() if isinstance(voice, str) else ""
        if voice_id:
            payload["tts_voice"] = voice_id
        target_id = target.strip().lower() if isinstance(target, str) and target.strip() else "executive"
        if target_id != "executive":
            payload["target"] = target_id
        if open_follow_up:
            payload["open_follow_up"] = True
        await self.speak(payload)
        return True

    async def open_silent_follow_up(self, *, target: str = "squancher", wait_secs: float | None = None) -> bool:
        """Open a silent wake follow-up window after external (in-WoW) speech."""
        if self._phase not in READY_PHASES or self._mode != "wake" or self._wake_open:
            return False
        process = self._process
        if process is None or process.returncode is not None or process.stdin is None:
            return False
        target_id = str(target or "squancher").strip().lower() or "squancher"
        payload: dict[str, Any] = {
            "type": "open_follow_up",
            "target": target_id,
            "generation": self.conversation._generation,
        }
        if wait_secs is not None and wait_secs > 0:
            payload["wait_secs"] = float(wait_secs)
        try:
            await self._send_worker(payload)
        except (OSError, RuntimeError):
            return False
        return True

    async def close_listening(self, *, target: str = "squancher", reason: str = "combat") -> bool:
        """Immediately close any open wake or follow-up listening window for a target."""
        if self._phase not in READY_PHASES or self._mode != "wake":
            return False
        process = self._process
        if process is None or process.returncode is not None or process.stdin is None:
            return False
        target_id = str(target or "squancher").strip().lower() or "squancher"
        payload: dict[str, Any] = {
            "type": "close_listening",
            "target": target_id,
            "reason": str(reason or "cancelled").strip().lower() or "cancelled",
        }
        try:
            await self._send_worker(payload)
        except (OSError, RuntimeError):
            return False
        return True

    @staticmethod
    def _desk_agents_config() -> list[dict[str, Any]]:
        wow_cfg = CONFIG.extras.get("wow")
        sq_cfg = wow_cfg.get("squancher") if isinstance(wow_cfg, dict) else None
        if not isinstance(sq_cfg, dict) or sq_cfg.get("enabled", True) is False:
            return []
        wake_word = str(sq_cfg.get("wake_word") or "Squancher").strip() or "Squancher"
        aliases = [str(a).strip() for a in (sq_cfg.get("wake_aliases") or ()) if str(a).strip()]
        explicit = [str(a).strip() for a in (sq_cfg.get("wake_explicit_aliases") or ()) if str(a).strip()]
        return [{
            "name": "squancher",
            "wake_word": wake_word,
            "wake_aliases": aliases,
            "wake_explicit_aliases": explicit,
        }]

    def _strip_desk_agent_prefix(self, text: str) -> tuple[str, str] | None:
        """In realtime (always-on) mode, route utterances addressed to a desk sub-agent."""
        cleaned = " ".join((text or "").split()).strip()
        if not cleaned:
            return None
        for agent in self._desk_agents_config():
            names = [agent["wake_word"], *agent.get("wake_aliases", ()), *agent.get("wake_explicit_aliases", ())]
            forms = [r"[\W_]*".join(map(re.escape, n.split())) for n in names if n]
            if not forms:
                continue
            pat = re.compile(
                rf"^(?:(?:hey|hay|yo|ok(?:ay)?)[,\s]+)?(?:{'|'.join(forms)})(?![\w'’])[\s,:;.!?-]+(.+)$",
                re.IGNORECASE,
            )
            m = pat.match(cleaned)
            if m and m.group(1).strip():
                return agent["name"], m.group(1).strip()
        return None

    def _notify_wow_squancher_state(self, state: str, *, force: bool = False) -> None:
        """Light up or clear SquanchOn's center yellow reticle compass off-loop."""
        async def _send() -> None:
            try:
                from ..wow.bridge import notify_companion_voice_state
                res = await asyncio.to_thread(
                    notify_companion_voice_state,
                    state,
                    active_only=True,
                    allow_if_visible=True,
                    force=force,
                )
                if isinstance(res, dict) and not res.get("ok"):
                    log.debug(
                        "WoW Squancher reticle state=%s skipped/failed: %s",
                        state,
                        res.get("reason") or res,
                    )
            except Exception as exc:
                log.debug("WoW Squancher reticle state=%s error: %s", state, exc)

        task = asyncio.create_task(_send(), name=f"obsidience-wow-reticle-{state}")
        self._squancher_tasks.add(task)
        task.add_done_callback(self._squancher_tasks.discard)

    def _reset_squancher_live_heard(self, *, new_turn: bool = False, follow_up: bool | None = None) -> None:
        if new_turn:
            self._squancher_live_turn_id = f"listen-{uuid.uuid4().hex[:8]}"
            self._squancher_last_partial_text = ""
            self._squancher_last_partial_push_at = 0.0
            if self._squancher_wake_onset_ns <= 0:
                self._squancher_wake_onset_ns = time.monotonic_ns()
        else:
            self._squancher_live_turn_id = ""
            self._squancher_last_partial_text = ""
            self._squancher_last_partial_push_at = 0.0
            self._squancher_wake_onset_ns = 0
        if follow_up is not None:
            self._squancher_follow_up_active = follow_up

    def _push_wow_squancher_live_heard(self, text: str) -> None:
        """Stream live partial heard words to SquanchOn's Action Trace as soon as words populate."""
        cleaned = " ".join(str(text or "").split()).strip()
        if not cleaned:
            return
        prefixed = self._strip_desk_agent_prefix(cleaned)
        if prefixed is not None:
            _, cleaned = prefixed
            cleaned = cleaned.strip()
        if not cleaned or cleaned.lower() in {"squancher", "squanch"}:
            return
        if cleaned == self._squancher_last_partial_text:
            return
        now = time.monotonic()
        is_first = not self._squancher_last_partial_text
        if not is_first and (now - self._squancher_last_partial_push_at) < 0.28:
            return
        if not self._squancher_live_turn_id:
            self._squancher_live_turn_id = f"listen-{uuid.uuid4().hex[:8]}"
        self._squancher_last_partial_text = cleaned
        self._squancher_last_partial_push_at = now
        turn_id = self._squancher_live_turn_id

        async def _send() -> None:
            try:
                from ..wow.squancher import _push_companion_activity
                await asyncio.to_thread(
                    _push_companion_activity,
                    {
                        "status": "listening",
                        "phase": "listening",
                        "turnId": turn_id,
                        "source": "voice",
                        "prompt": cleaned[:200],
                        "partial": True,
                        "steps": [],
                    },
                    active_only=True,
                    allow_if_visible=False,
                )
            except Exception:
                pass

        task = asyncio.create_task(_send(), name="obsidience-wow-live-heard")
        self._squancher_tasks.add(task)
        task.add_done_callback(self._squancher_tasks.discard)

    def _dispatch_squancher_voice(
        self,
        command: str,
        *,
        speech_timing: dict[str, Any] | None = None,
    ) -> None:
        onset_ns: int | None = None
        if isinstance(speech_timing, dict):
            stages = speech_timing.get("stages") if isinstance(speech_timing.get("stages"), dict) else speech_timing
            raw_onset = stages.get("speech_onset") or stages.get("first_partial")
            if isinstance(raw_onset, int) and raw_onset > 0:
                onset_ns = raw_onset
        if onset_ns is None and self._squancher_wake_onset_ns > 0:
            onset_ns = self._squancher_wake_onset_ns
        self._reset_squancher_live_heard(new_turn=False, follow_up=False)
        self._notify_wow_squancher_state("thinking", force=True)

        async def _run() -> None:
            receipt: Any = None
            try:
                from ..wow.squancher import SQUANCHER_RUNTIME
                receipt = await SQUANCHER_RUNTIME.handle_command(
                    command,
                    source="voice",
                    realtime_runtime=self,
                    speech_onset_ns=onset_ns,
                )
            except Exception as exc:
                trace.emit("error", f"Squancher voice turn failed: {type(exc).__name__}", [str(exc)[:300]])
                self._notify_wow_squancher_state("idle", force=True)
                return
            if isinstance(receipt, dict):
                if receipt.get("spoke_in_game") or receipt.get("want_follow_up"):
                    return
                if receipt.get("ok") and not receipt.get("suppressed"):
                    self._notify_wow_squancher_state("answered", force=True)
                    return
            self._notify_wow_squancher_state("idle", force=True)

        task = asyncio.create_task(_run(), name="obsidience-squancher-voice")
        self._squancher_tasks.add(task)
        task.add_done_callback(self._squancher_tasks.discard)

    async def cue(self, name: str) -> None:
        """Nonverbal feedback uses the same generation-bound speech transport."""
        reply = self._provisional
        if (name == "complete" and reply is not None and reply.playback_id is not None
                and reply.generation == self.conversation._generation and self._phase in READY_PHASES):
            # A cue-only command closes the reply its acknowledgement opened, so
            # the chirp follows those words instead of interleaving with them.
            await self._provisional_send(reply, "", outcome="completed")
            return
        if self._phase in READY_PHASES and name in self._cue_names:
            try:
                await self._send_worker({
                    "type": "cue", "name": name,
                    "generation": self.conversation._generation,
                })
            except (OSError, RuntimeError):
                trace.emit("error", f"Computer cue delivery failed: {name}")

    def provisional_reply(self, run_id: str, claim_error) -> ProvisionalReply | None:
        """Bind early reply speech to the current turn's exact generation."""
        identity = trace.turn_identity()
        process = self._process
        if (identity.get("generation") != self.conversation._generation
                or type(identity.get("generation")) is not int or not identity.get("turn_id")
                or self._phase not in READY_PHASES or process is None or process.returncode is not None):
            return None
        timing = {"turn_id": identity["turn_id"], "run_id": run_id}
        if type(identity.get("speech_sequence")) is int:
            timing["speech_sequence"] = identity["speech_sequence"]
        self._provisional = ProvisionalReply(self, identity["generation"], timing, claim_error)
        return self._provisional

    async def _provisional_say(self, reply: ProvisionalReply, chunk: str) -> bool:
        if (reply is not self._provisional or reply.generation != self.conversation._generation
                or self._phase not in READY_PHASES):
            return False
        await self._provisional_send(reply, chunk)
        return reply is self._provisional

    async def _provisional_send(self, reply: ProvisionalReply, text: str, *,
                                outcome: str | None = None) -> None:
        """Hand one early chunk to the worker; ``outcome`` closes the reply.

        The first chunk opens a worker reply (``speak`` with ``open``); later
        chunks and the accepted remainder are ``speak_append`` under the same
        worker epoch, queued behind the audio already playing. Early chunks
        carry no outcome; only the accepted remainder's closes with its cue.
        """
        if reply.generation != self.conversation._generation:
            return
        final = outcome is not None
        if final and self._provisional is reply:
            self._provisional = None  # The worker's ordinary completion owns the rest.
        spoken = speakable_text(text) if text.strip() else ""
        if reply.playback_id is None:
            # Only the first chunk carries the turn's speech timing identity.
            payload = self._prepare_playback({
                "type": "speak", "generation": reply.generation, "text": spoken,
                "outcome": outcome or "", **({} if final else {"open": True}), **reply.timing,
            })
            reply.playback_id = payload["playback_id"]
            reply.timed = True
        else:
            payload = {"type": "speak_append", "generation": reply.generation,
                       "playback_id": reply.playback_id, "text": spoken,
                       "outcome": outcome or "", **({} if final else {"open": True})}
            if spoken and not reply.timed:
                # The acknowledgement opened this reply: its first words are timed.
                payload.update(reply.timing)
                reply.timed = True
        reply.sent += text
        try:
            await self._send_worker(payload, provisional=True)
        except Exception as exc:
            if self._provisional is reply:
                self._provisional = None
            message = f"Speech playback failed: {type(exc).__name__}"
            self._last_error = message
            trace.emit("error", message, [str(exc)[:MAX_EVENT_TEXT]])

    async def _provisional_acknowledge(self, reply: ProvisionalReply) -> bool:
        """Open the run's worker reply with the acknowledgement, never over the owner."""
        if (reply is not self._provisional or reply.generation != self.conversation._generation
                or self._phase not in READY_PHASES or self._user_speaking or self._capture_active):
            return False
        # Untimed: the turn's first-audio latency stays the reply's own words.
        payload = self._prepare_playback({
            "type": "speak", "generation": reply.generation, "text": ACKNOWLEDGEMENT,
            "outcome": "", "open": True, "run_id": reply.timing["run_id"], "acknowledgement": True,
        })
        reply.playback_id = payload["playback_id"]
        try:
            await self._send_worker(payload, provisional=True)
        except Exception as exc:
            if self._provisional is reply:
                self._provisional = None
            trace.emit("error", f"Speech acknowledgement failed: {type(exc).__name__}",
                       [str(exc)[:MAX_EVENT_TEXT]])
            return False
        trace.emit("speech", "Spoken acknowledgement while a Tool runs", [json.dumps({
            "event": "speech.acknowledged", "run_id": reply.timing["run_id"],
            "generation": reply.generation,
        }, sort_keys=True)], {"run_id": reply.timing["run_id"]})
        return True

    async def _provisional_retract(self, reply: ProvisionalReply) -> None:
        if not reply.sent:
            return  # No reply words to retract; an acknowledgement's reply stays open.
        playing = reply.playback_id is not None
        reply.sent, reply.playback_id, reply.timed = "", None, False
        if playing and reply is self._provisional and reply.generation == self.conversation._generation:
            try:
                await self._send_worker({"type": "cancel", "generation": reply.generation,
                                         "stop_playback": True}, provisional=True)
            except Exception as exc:
                trace.emit("error", f"Speech cancellation delivery failed: {type(exc).__name__}",
                           [str(exc)[:MAX_EVENT_TEXT]])

    def _prepare_playback(self, payload: dict) -> dict:
        """Publish queued speech at acceptance, including a deferred worker handoff."""
        self._follow_up_window = None
        self._playback_id = uuid.uuid4().hex
        self._playback_run_id = str(payload.get("run_id") or "")[:128]
        activity.emit_playback("pending", run_id=self._playback_run_id,
                              playback_id=self._playback_id)
        return {**payload, "playback_id": self._playback_id}

    def _trace_speech_boundary(self, event_type: str) -> None:
        """Correlate speech edges without copying words or acoustic data."""
        transcript = self._live_transcript
        boundary = event_type.removeprefix("speech_")
        metadata = {
            "event": f"speech.{boundary}",
            "conversation_id": str(self.conversation._conversation.conversation_id)[:96],
            "generation": int(getattr(self.conversation, "_generation", 0)),
            "speech_sequence": self._speech_sequence,
            "user_speaking": self._user_speaking,
            # This describes the latest observed transcript, not an acoustic
            # confidence or proof that a VAD onset was intentional speech.
            "latest_transcript_state": (
                "final" if transcript and transcript.get("final") is True
                else "partial" if transcript else "none"
            ),
        }
        trace.emit(
            "speech", f"Speech {boundary.replace('_', ' ')}",
            [json.dumps(metadata, sort_keys=True)],
        )

    def _command(self) -> tuple[str, ...]:
        command = (
            str(REALTIME_PYTHON),
            "-m",
            "obsidience.harness.realtime.speech.worker",
            "--asr-model",
            str(NEMOTRON_MODEL),
            "--pocket-root",
            str(POCKET_ROOT),
            "--voice",
            self._tts_voice,
            "--input-channel", "left" if media_runtime.realtime_aec_backend() == "uma8" else "mono",
            "--wake-word", self._wake_word,
            "--mode", self._mode,
            "--mode-revision", str(self._mode_revision),
            "--startup-confirmation",
            REALTIME_CONFIRMATION if self._mode == "realtime" else "",
        )
        for agent in self._desk_agents_config():
            command += ("--desk-agent", json.dumps(agent, ensure_ascii=False))
        return command

    async def set_voice(self, requested: object) -> dict[str, Any]:
        """Select the desktop voice for the live worker or its next activation."""
        async with self._voice_lock:
            voice = media_runtime.resolve_voice(requested)
            applied = self._phase in READY_PHASES and self._transport_ready
            if not applied and self._desired_mode != "off":
                raise RuntimeError("Desktop speech is enabled but its worker is not ready")
            if self._closed:
                raise RuntimeError("Desktop speech is shutting down")
            if applied:
                process, operation = self._process, self._operation
                if process is None or process.returncode is not None or process.stdin is None:
                    raise RuntimeError("Desktop speech worker is unavailable")
                request_id = uuid.uuid4().hex
                ack = asyncio.get_running_loop().create_future()
                self._voice_ack = (request_id, voice, ack)
                try:
                    async with asyncio.timeout(DESKTOP_VOICE_LOAD_SECS):
                        await self._send_worker({"type": "desktop_voice_load", "voice": voice,
                                                 "request_id": request_id})
                        loaded = await ack
                except TimeoutError as exc:
                    raise RuntimeError("Desktop speech worker did not confirm the voice load") from exc
                finally:
                    self._voice_ack = None
                if not loaded:
                    raise RuntimeError("Desktop speech worker rejected the installed voice")
                if (self._process is not process or self._operation != operation
                        or process.returncode is not None or self._phase not in READY_PHASES):
                    raise RuntimeError("Desktop speech worker changed during the voice load")

            media_runtime.set_voice(voice)
            self._tts_voice = voice
            await self._publish("runtime", reason="desktop_voice_selected", applied=applied)
            return {**media_runtime.speech_runtime(), "applied": applied}


    async def _send_worker(self, payload: dict[str, Any], *, provisional: bool = False) -> None:
        # provisional: early reply speech; its cancel retracts only that audio.
        if payload.get("type") in {"cancel", "stop"}:
            if not provisional and asyncio.current_task() is not self._semantic_task:
                await self._cancel_speech_candidate()
            if not provisional:
                if payload.get("type") == "stop" or payload.get("stop_playback", True):
                    self._wake_open = self._capture_active = self._user_speaking = False
                    self._wake_accepted_cued = False
                    self._wake_target = "executive"
                self._provisional = None
            self._deferred_reply = None
            self._clear_playback()
        process = self._process
        if process is None or process.returncode is not None or process.stdin is None:
            return
        kind = payload.get("type")
        if kind == "speak":
            payload = {**payload, "tts_voice": payload.get("tts_voice") or self._tts_voice}
        # An appended chunk (speak_append) keeps the open reply's playback and
        # timing, except the timed first words after a spoken acknowledgement.
        timed_append = payload.get("type") == "speak_append" and "turn_id" in payload
        if payload.get("type") in {"speak", "cancel", "stop"} or timed_append:
            if payload["type"] == "speak":
                if not payload.get("playback_id") or payload["playback_id"] != self._playback_id:
                    payload = self._prepare_playback(payload)
            self._playback_timing_binding = (
                tuple(payload.get(key) for key in ("generation", "speech_sequence", "turn_id", "run_id"))
                if payload["type"] in {"speak", "speak_append"} else None
            )
            self._playback_timing_stages.clear()
            if payload["type"] in {"speak", "speak_append"} and not payload.get("acknowledgement"):
                # Separates Harness handoff delay from the worker's receipt.
                trace.latency("speech_sent", **{
                    key: payload[key] for key in ("generation", "speech_sequence", "turn_id", "run_id")
                    if key in payload
                })
        try:
            process.stdin.write((json.dumps(payload) + "\n").encode())
            await process.stdin.drain()
        except Exception:
            if kind != "desktop_voice_load":
                self._clear_playback()
            raise
        # The worker voices a chunk only when its normalized text is nonempty.
        # Keep progress/acknowledgement chunks out of _spoken so heard_chunks aligns
        # strictly with real reply chunks (and never leaks progress cues on barge-in).
        text = " ".join(str(payload.get("text", "")).split())
        is_progress = bool(payload.get("acknowledgement"))
        if payload.get("type") == "speak":
            self._spoken = (str(payload.get("playback_id") or ""), [] if is_progress else ([text] if text else []))
        elif (payload.get("type") == "speak_append" and text and not is_progress and self._spoken is not None
              and self._spoken[0] == payload.get("playback_id")):
            self._spoken[1].append(text)

    async def _cancel_speech_candidate(self) -> None:
        """Join owned inference/waits before replacing a candidate or worker."""
        self._semantic_binding, self._semantic_state = None, "idle"
        ack, self._semantic_ack = self._semantic_ack, None
        if ack is not None and not ack[1].done():
            ack[1].cancel()
        tasks = (self._semantic_task, self._semantic_expiry)
        self._semantic_task = self._semantic_expiry = None
        owned = [task for task in tasks if task is not None
                 and task is not asyncio.current_task() and not task.done()]
        for task in owned:
            task.cancel()
        if owned:
            await asyncio.gather(*owned, return_exceptions=True)

    async def _stop_conversation_speech(self, event: dict[str, Any], *,
                                        interrupted_binding: tuple[int, int, int] | None = None) -> bool:
        """A worker-confirmed stop ends the reply without admitting another turn."""
        sequence = event.get("speech_sequence")
        async with self._lock:
            generation = event.get("generation")
            current = self.conversation._generation
            interrupted = (interrupted_binding is not None
                           and (sequence, generation, current) == interrupted_binding)
            if (self._phase not in READY_PHASES or self._mode not in {"wake", "realtime"}
                    or event.get("action") != "stop"
                    or event.get("mode_revision") != self._mode_revision
                    or type(generation) is not int
                    or (generation != current and not interrupted)
                    or type(sequence) is not int or not 0 < sequence < 2**31
                    or sequence < self._speech_sequence):
                return False
            self._speech_sequence = sequence
            heard, binding = self._heard_reply(event), self._playback_timing_binding
            if heard is not None and binding is not None:
                await self.conversation.note_speech_interruption(
                    self._playback_run_id, heard, turn_id=binding[2], generation=binding[0])
                if self.conversation._generation != current:
                    return False
            await self.conversation.cancel(reason="speech.stop")
            self._wake_spotted = False
            self._live_transcript, self._input_level = None, 0.0
            trace.emit("speech", "Executive speech stopped by the owner", [json.dumps({
                "event": "speech.stop", "speech_sequence": sequence,
            }, sort_keys=True)])
            await self._publish("runtime", reason="speech_stop")
            return True

    def _candidate_current(self, binding: tuple) -> bool:
        return (binding == self._semantic_binding and binding[:2] == (
            self._operation, self._mode_revision) and self._phase in READY_PHASES)

    async def _candidate_verdict(self, binding: tuple, action: str) -> bool:
        if not self._candidate_current(binding):
            return False
        future = asyncio.get_running_loop().create_future()
        self._semantic_ack = (action, future)
        try:
            await self._send_worker({"type": "speech_admission", "action": action,
                                     "mode_revision": binding[1], "speech_sequence": binding[2],
                                     "candidate_revision": binding[3]})
            accepted = await asyncio.wait_for(future, timeout=2)
            return accepted and self._candidate_current(binding)
        finally:
            if self._semantic_ack is not None and self._semantic_ack[1] is future:
                self._semantic_ack = None

    async def _speech_candidate_notice(self, message: str, cue: str) -> None:
        self._semantic_binding, self._semantic_state = None, "idle"
        self._wake_open = self._capture_active = self._user_speaking = False
        self._wake_accepted_cued = False
        self._live_transcript, self._input_level = None, 0.0
        self.conversation._conversation.publish({"type": "error", "text": message})
        if self._phase in READY_PHASES and self._transport_ready:
            await self._send_worker({"type": "speak", "text": "I'm here. Could you say that again?",
                                     "generation": self.conversation._generation, "outcome": "completed"})
        else:
            await self.cue(cue)
        await self._publish("runtime", reason="speech_admission_closed", line=message)

    async def _expire_speech_candidate(self, binding: tuple) -> None:
        try:
            # Expiry discards; silence never authorizes an unfinished request.
            await asyncio.sleep(30)
            discarded = await self._candidate_verdict(binding, "discard")
            if self._candidate_current(binding):
                if not discarded:
                    await self._send_worker({"type": "cancel", "stop_playback": True,
                                             "generation": self.conversation._generation})
                await self._speech_candidate_notice(
                    "The unfinished request expired without an action. Please start again.", "cancel")
        except TimeoutError:
            if self._candidate_current(binding):
                await self._send_worker({"type": "cancel", "stop_playback": True,
                                         "generation": self.conversation._generation})
                await self._speech_candidate_notice(
                    "Speech capture did not confirm the unfinished request was cleared. No action ran.", "error")
        finally:
            if self._semantic_expiry is asyncio.current_task():
                self._semantic_expiry = None

    async def _prepare_speech_candidate(self, binding: tuple, text: str, timing: dict | None,
                                        *, readdressed: bool = False) -> None:
        started = time.monotonic()
        try:
            from ..execution.commands import recognize_command
            # A full-grammar HassIL command is complete by definition; it takes
            # the runner's reflex route with no model admission or request.
            prepared = None
            if recognize_command(text, ["lights.set", "tv.control", "media.pause", "task.complete"]) is None:
                prepared = await self.conversation.prepare_speech_turn(text)
            if not self._candidate_current(binding):
                return
            decision = "command" if prepared is None else prepared.decision
            trace.emit("speech", "Executive speech admission", [json.dumps({
                "event": "speech.admission", "decision": decision,
                "speech_sequence": binding[2], "candidate_revision": binding[3],
                "duration_ms": round((time.monotonic() - started) * 1000, 3),
            }, sort_keys=True)])
            if decision not in {"complete", "command"}:
                if readdressed and await self._candidate_verdict(binding, "discard"):
                    await self._speech_candidate_notice("I couldn't make out the repeated request.", "error")
                    return
                if not self._candidate_current(binding):
                    return
                self._semantic_state = "waiting"
                self._semantic_expiry = asyncio.create_task(
                    self._expire_speech_candidate(binding), name="obsidience-speech-expiry")
                await self._publish("runtime", reason="speech_incomplete")
                return
            if not await self._candidate_verdict(binding, "accept"):
                if self._candidate_current(binding):
                    # The worker has newer capture that has not reached stdout
                    # yet. Keep a bounded expiry until its replacement arrives.
                    self._semantic_state = "waiting"
                    self._semantic_expiry = asyncio.create_task(
                        self._expire_speech_candidate(binding), name="obsidience-speech-expiry")
                return
            async with self._lock:
                if not self._candidate_current(binding):
                    return
                await self.conversation.submit(
                    text, source="realtime", wait=False, prepared_speech=prepared,
                    **({"speech_timing": timing} if timing is not None else {}))
                self._speech_handoff_task = self.conversation._turn_task
                if self._speech_handoff_task is not None:
                    self._speech_handoff_task.add_done_callback(self._speech_handoff_done)
                self._semantic_binding, self._semantic_state = None, "idle"
                self._live_transcript = {"text": text, "final": True}
                if self._mode == "wake":
                    self._wake_open = self._capture_active = False
                    self._wake_accepted_cued = False
                    self._input_level = 0.0
                await self._publish("runtime", reason="speech_admitted")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._candidate_current(binding):
                with contextlib.suppress(Exception):
                    await self._candidate_verdict(binding, "discard")
                if self._candidate_current(binding):
                    await self._send_worker({"type": "cancel", "stop_playback": True,
                                             "generation": self.conversation._generation})
                    trace.emit("error", "Speech admission failed: " + type(exc).__name__)
                    await self._speech_candidate_notice(
                        "I could not determine whether that request was finished. No action ran; please repeat it.",
                        "error")
        finally:
            if self._semantic_task is asyncio.current_task():
                self._semantic_task = None
                # Standby skipped while this candidate was admitted (_standby).
                self._standby_event.set()

    async def _speech_candidate_event(self, event: dict, operation: int) -> None:
        if (not self._semantic_enabled or self._phase not in READY_PHASES
                or event.get("mode_revision") != self._mode_revision):
            return
        kind = event["type"]
        revision = event.get("candidate_revision")
        if kind == "speech_candidate_invalidated":
            if type(revision) is not int or revision <= 0:
                return
            seen = (operation, self._mode_revision, revision)
            if seen <= self._semantic_seen:
                return
            self._semantic_seen = seen
            if self._semantic_binding is not None:
                trace.emit("speech", "Speech candidate invalidated by new capture", [json.dumps({
                    "event": "speech.candidate_invalidated", "candidate_revision": revision,
                    "speech_sequence": self._semantic_binding[2],
                }, sort_keys=True)])
            await self._cancel_speech_candidate()
            return
        if kind == "speech_candidate_failed":
            await self._cancel_speech_candidate()
            await self._speech_candidate_notice(
                "That unfinished request exceeded the speech limit. No action ran; please start again.", "error")
            return
        binding = (operation, self._mode_revision, event.get("speech_sequence"),
                   event.get("candidate_revision"))
        if kind == "speech_admission":
            ack = self._semantic_ack
            if (self._candidate_current(binding) and ack is not None
                    and ack[0] == event.get("action") and not ack[1].done()):
                ack[1].set_result(event.get("accepted") is True)
            return
        if self._mode == "wake" and not self._wake_open:
            return
        raw = event.get("text")
        if (not isinstance(raw, str) or any(type(value) is not int or value <= 0
                                           for value in binding[2:])):
            return
        raw_text = " ".join(raw.split())
        target = str(event.get("target") or self._wake_target or "executive").strip().lower() or "executive"
        if target == "executive" and self._mode == "realtime":
            prefixed = self._strip_desk_agent_prefix(raw_text)
            if prefixed is not None:
                target, raw_text = prefixed
        text = _normalize_spoken_command(raw_text)
        seen = (operation, self._mode_revision, binding[3])
        if not 0 < len(text) <= 2000 or seen <= self._semantic_seen:
            return
        self._semantic_seen = seen
        await self._cancel_speech_candidate()
        if target == "squancher":
            self._speech_sequence = binding[2]
            await self._send_worker({
                "type": "speech_admission",
                "action": "accept",
                "speech_sequence": binding[2],
                "candidate_revision": binding[3],
                "mode_revision": self._mode_revision,
            })
            trace.emit("speech", f"Squancher command: {raw_text[:180]}", [json.dumps({
                "event": "speech.squancher_command",
                "text": raw_text,
                "speech_sequence": binding[2],
                "candidate_revision": binding[3],
            }, sort_keys=True)])
            self._live_transcript = {"text": f"[Squancher] {raw_text}", "final": True}
            if self._mode == "wake":
                self._wake_open = False
                self._capture_active = False
                self._input_level = 0.0
            self._wake_target = "executive"
            sq_timing = _input_speech_timing(event.get("speech_timing"))
            self._dispatch_squancher_voice(raw_text, speech_timing=sq_timing)
            await self._publish("runtime", reason="squancher_admitted")
            return
        self._semantic_binding, self._semantic_state = binding, "considering"
        self._speech_sequence = binding[2]
        self._live_transcript = {"text": text, "final": False}
        timing = _input_speech_timing(event.get("speech_timing"))
        heard_line = f"Heard: {text[:180]}" + (f" (raw: {raw_text[:100]})" if text != raw_text else "")
        trace.emit("speech", heard_line, [json.dumps({
            "event": "speech.candidate", "text": text,
            **({"raw_text": raw_text} if text != raw_text else {}),
            "speech_sequence": binding[2],
            "candidate_revision": binding[3], "refreshed": event.get("refreshed") is True,
            "readdressed": event.get("readdressed") is True,
            "stages": timing["stages"] if timing else [],
        }, sort_keys=True)])
        self._semantic_task = asyncio.create_task(
            self._prepare_speech_candidate(binding, text, timing, readdressed=event.get("readdressed") is True),
            name="obsidience-speech-admission")
        # Owner choice (2026-10-19): acknowledge at end of turn, as before semantic
        # admission. The verdict decides in the background; an unfinished request
        # keeps listening without another cue.
        if event.get("refreshed") is not True and not self._wake_accepted_cued:
            self._wake_accepted_cued = True
            await self.cue("accepted")
        await self._publish("runtime", reason="speech_candidate")

    def _heard_reply(self, event: dict[str, Any]) -> list[str] | None:
        """Chunks of the playing reply whose audio had started at owner barge-in.

        An opened or spotted wake address can interrupt the same reply too.
        """
        spoken, heard = self._spoken, event.get("heard_chunks")
        binding = self._playback_timing_binding
        if (self._mode not in {"realtime", "wake"}
                or (self._mode == "wake" and not (self._wake_open or self._wake_spotted))
                or binding is None or type(binding[0]) is not int
                or binding[0] != self.conversation._generation or not binding[2]
                or binding[3] != self._playback_run_id
                or spoken is None or not self._playback_run_id
                or not spoken[0] or spoken[0] != self._playback_id
                or event.get("playback_id") != spoken[0]
                or type(heard) is not int or not 0 <= heard <= len(spoken[1])):
            return None
        return spoken[1][:heard]

    def _clear_playback(self) -> None:
        self._follow_up_window = None
        self._playback_id = None
        self._playback_run_id = ""
        self._spoken = None
        if activity.playback()["status"] != "idle":
            activity.emit_playback("idle")

    def _record_output_audio(self, event: dict[str, Any]) -> None:
        playback_id = event.get("playback_id")
        if (type(event.get("generation")) is not int
                or event["generation"] != self.conversation._generation
                or not isinstance(playback_id, str)
                or not (playback_id == self._playback_id
                        or (playback_id == "startup" and self._playback_id is None))
                or event.get("status") not in {"speaking", "idle"}
                or type(event.get("level")) not in {int, float}
                or not math.isfinite(event["level"])):
            return
        activity.emit_playback(
            event["status"], level=max(0.0, min(1.0, event["level"]))
            if event["status"] == "speaking" else 0.0,
            run_id=self._playback_run_id, playback_id=playback_id,
        )

    def _record_playback_timing(self, event: dict[str, Any]) -> None:
        stage = event.get("stage")
        if (not isinstance(stage, str)
                or stage not in {"speech_received", "aec_ready", "first_pcm", "first_output_write",
                                 "output_latency"}
                or stage in self._playback_timing_stages
                or self._playback_timing_binding is None
                or tuple(event.get(key) for key in ("generation", "speech_sequence", "turn_id", "run_id"))
                != self._playback_timing_binding
                or type(event.get("generation")) is not int
                or type(event.get("speech_sequence")) is not int
                or event["generation"] != self.conversation._generation):
            return
        instant = event.get("monotonic_ns")
        duration = event.get("duration_ms")
        if (type(instant) is not int or not 0 < instant <= time.monotonic_ns()
                or (duration is not None and (type(duration) not in {int, float}
                    or not 0 <= duration <= 86_400_000))):
            return
        self._playback_timing_stages.add(stage)
        trace.latency(stage, monotonic_ns=instant, duration_ms=duration, **{
            key: event[key] for key in ("generation", "speech_sequence", "turn_id", "run_id")
        })


    async def start(self, *, mode: str = "realtime") -> dict[str, Any]:
        from ..execution.scheduler import foreground_admission

        if self._process is not None:
            return await self.set_listening_mode(mode)
        if self._unsubscribe_activity is not None:
            # restore() owns the device watcher; it ends while voice is off.
            self._ensure_audio_monitor()
        if mode == "wake":
            # Arming passive listening is not foreground work. If another
            # agent owns the model, its release event starts this same worker.
            if not model_runtime.RUNTIME.work_requested:
                try:
                    return await self._start_admitted(mode=mode)
                except RuntimeError:
                    if not model_runtime.RUNTIME.work_requested:
                        raise
            async with self._lock:
                self._mode = self._desired_mode = "wake"
                self._paused_for_work = True
                self._phase = "error" if self._audio_reconnect_pending else "suspended"
                if not self._audio_reconnect_pending:
                    self._last_error = None
                if self._requested_state_path is not None:
                    media_runtime._atomic_json(self._requested_state_path, {"mode": "wake"})
                self._standby_event.set()
                await self._publish("state", reason="waiting_for_work")
                return self.snapshot()
        async with foreground_admission("realtime.start"):
            return await self._start_admitted(mode=mode)

    async def restore(self) -> dict[str, Any]:
        """Wake-by-name is the default; retain explicit same-login mute/mode."""
        path = self._requested_state_path
        if path is None:
            return self.snapshot()
        self._closed = False
        if self._unsubscribe_activity is None:
            self._unsubscribe_activity = model_runtime.RUNTIME.subscribe_activity(self._model_activity)
            self._standby_task = asyncio.create_task(self._standby(), name="obsidience-voice-standby")
        try:
            requested = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            requested = {"mode": "wake"}
        if not isinstance(requested, dict):
            requested = {}
        mode = requested.get("mode", "wake")
        if mode == "off":
            return self.snapshot()
        if mode not in {"wake", "realtime"}:
            mode = "wake"
        self._ensure_audio_monitor()
        try:
            return await self.start(mode=mode)
        except (OSError, RuntimeError, ValueError) as exc:
            self._phase = "error"
            self._last_error = f"{type(exc).__name__}: {exc}"[:MAX_EVENT_TEXT]
            await self._publish("state", reason="restore_failed")
            return self.snapshot()

    async def _start_admitted(self, *, mode: str = "realtime",
                             only_if_requested: bool = False,
                             audio_reconnect_operation: int | None = None) -> dict[str, Any]:
        if mode not in {"wake", "realtime"}:
            raise ValueError("Voice mode must be wake or realtime")
        async with self._lock:
            if audio_reconnect_operation is not None and (
                self._closed or self._desired_mode != mode
                or not self._audio_reconnect_pending or self._operation != audio_reconnect_operation
            ):
                return self.snapshot()
            if only_if_requested and (self._closed or self._desired_mode != mode
                                      or not self._paused_for_work):
                return self.snapshot()
            if self._process is not None:
                return self.snapshot()
            # Bind the worker and its status to the accepted Executive identity.
            executive = resolver(include_system=False).resolve(EXECUTIVE_REF)
            self._wake_word = executive.title.strip() if executive is not None else "Computer"
            self._wake_word = self._wake_word or "Computer"
            if not REALTIME_PYTHON.is_file() or not REALTIME_PYTHON.resolve().is_file():
                raise RuntimeError("the pinned Obsidience Realtime Python is unavailable")
            if not NEMOTRON_MODEL.is_file():
                raise RuntimeError("the pinned Nemotron streaming ASR model is unavailable")
            self._operation += 1
            self._mode = self._desired_mode = mode
            self._wake_open = False
            self._wake_accepted_cued = False
            operation = self._operation
            self._phase = "starting"
            self._wake_spotter_loaded = False
            self._transport_ready = False
            self._requested_proactive = False
            self._started_ns = time.monotonic_ns()
            self._last_error = None
            self._input_level = 0.0
            self._capture_active = False
            self._user_speaking = False
            self._speech_sequence = 0
            self._live_transcript = None
            self._aec_active = False
            self._recent_log.clear()
            try:
                if self._requested_state_path is not None:
                    media_runtime._atomic_json(self._requested_state_path, {"mode": mode})
                media = await asyncio.to_thread(media_runtime.settings)
                self._audio_source = media["microphone"]
                self._audio_sink = media["speaker"]
                self._tts_voice = media["tts_voice"]
                await asyncio.to_thread(
                    media_runtime.prepare_microphone, self._audio_source,
                )
                aec_source, playback_sink = await asyncio.to_thread(
                    media_runtime.start_realtime_aec,
                    self._audio_source,
                    self._audio_sink,
                )
                self._aec_active = True
                await model_runtime.reserve_devices(
                    RUNTIME_LEASE_OWNER, (model_runtime.RTX_4080_DEVICE,),
                    yield_when_needed=self._yield_for_model if mode == "wake" else None,
                )
                self._hardware_leased = True
                RUNTIME_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
                interface_rows = await asyncio.to_thread(media_runtime.interface_catalog)
                for row in interface_rows:
                    if row["id"] == "camera":
                        continue
                    option = next(
                        (item for item in row["options"] if item["id"] == media[row["id"]]),
                        None,
                    )
                    if option is None or not option["available"]:
                        raise RuntimeError(f"selected {row['id']} is not currently available")
                self._vision_source = None
                self._process = await asyncio.create_subprocess_exec(
                    *self._command(),
                    cwd=str(PROJECT_ROOT),
                    env={
                        **os.environ,
                        "PYTHONPATH": ":".join((
                            str(PROJECT_ROOT),
                            "/var/lib/ai/src/obsidience-nemo-speech",
                        )),
                        "CUDA_DEVICE_ORDER": "PCI_BUS_ID",
                        # ASR shares the chipset RTX 4000 with the model (owner, 2026-10-18); the 4080
                        # reservation above still keeps models off the desktop GPU while speech runs.
                        "CUDA_VISIBLE_DEVICES": model_runtime.GPU_UUIDS[
                            media_runtime.ASR_DEVICE
                        ],
                        "HF_HUB_OFFLINE": "1",
                        "HF_HUB_DISABLE_TELEMETRY": "1",
                        "TRANSFORMERS_OFFLINE": "1",
                        "PYTHONUNBUFFERED": "1",
                        "PULSE_SOURCE": aec_source,
                        "PULSE_SINK": playback_sink,
                        "PULSE_PROP": "node.dont-fallback=true node.linger=true",
                    },
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    # Its own pipe: stdout carries only bounded JSON events.
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                )
                model_runtime.RUNTIME.set_reservation_process(RUNTIME_LEASE_OWNER, self._process.pid)
                self.conversation.speech = self
                # Reconnecting speech preserves the one selected conversation.
                # Only the explicit Conversation control creates a new identity.
                self._audio_reconnect_pending = False
                if audio_reconnect_operation is None:
                    self._cancel_audio_recovery_locked()
            except BaseException as exc:
                process, self._process = self._process, None
                if process is not None and process.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    await process.wait()
                if self.conversation.speech is self:
                    self.conversation.speech = None
                if self._aec_active:
                    await asyncio.to_thread(media_runtime.stop_realtime_aec)
                    self._aec_active = False
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        media_runtime.set_realtime_camera_active, self._audio_source, False,
                    )
                self._phase = "error"
                self._last_error = f"{type(exc).__name__}: {exc}"[:MAX_EVENT_TEXT]
                if self._hardware_leased:
                    await model_runtime.release_devices(RUNTIME_LEASE_OWNER)
                    self._hardware_leased = False
                if self._audio_source == media_runtime.UMA8_SOURCE and not isinstance(exc, asyncio.CancelledError):
                    # A missing or hung UMA-8 cannot start now; the requested mode
                    # stays, and the device watcher starts voice once a new endpoint
                    # generation appears (a replug or power cycle), as after a stall.
                    with contextlib.suppress(Exception):
                        _intact, generation = await asyncio.to_thread(
                            media_runtime.uma8_reference_state, self._audio_sink,
                        )
                        self._audio_reconnect_attempt = generation
                        self._audio_reconnect_pending = True
                        self._standby_event.set()
                raise
            self._monitor = asyncio.create_task(
                self._monitor_process(self._process, operation),
                name="obsidience-realtime-monitor",
            )
            await self._publish("state", reason="start_requested")
            return self.snapshot()

    async def set_listening_mode(self, mode: str) -> dict[str, Any]:
        if mode == "off":
            return await self.stop()
        if mode not in {"wake", "realtime"}:
            raise ValueError("Voice mode must be wake, realtime or off")
        if self._process is not None and self._process.returncode is not None:
            await self.stop(preserve_requested=True)
        if self._process is None:
            return await self.start(mode=mode)
        async with self._lock:
            if mode == self._mode and self._phase in READY_PHASES:
                return self.snapshot()
            await self.conversation.cancel(reason="voice.mode_changed")
            self._mode = self._desired_mode = mode
            self._mode_revision += 1
            self._wake_open = False
            self._wake_accepted_cued = False
            self._wake_target = "executive"
            self._requested_proactive = False
            self._live_transcript = None
            self._capture_active = self._user_speaking = False
            self._input_level = 0.0
            self._phase = "starting"
            model_runtime.RUNTIME.set_reservation_yielder(
                RUNTIME_LEASE_OWNER, self._yield_for_model if mode == "wake" else None,
            )
            await self._send_worker({"type": "mode", "mode": mode, "mode_revision": self._mode_revision})
            if self._requested_state_path is not None:
                media_runtime._atomic_json(self._requested_state_path, {"mode": mode})
            await self._publish("state", reason="mode_requested")
            return self.snapshot()

    async def set_proactive(self, enabled: bool) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise TypeError("proactive must be bool")
        async with self._lock:
            process = self._process
            if process is None or process.returncode is not None:
                raise RuntimeError("real-time mode is not running")
            if self._phase not in {"command", "proactive"}:
                raise RuntimeError("real-time mode is not ready")
            self._requested_proactive = enabled
            self._phase = "proactive" if enabled else "command"
            await self._publish("state", reason="mode_applied")
            return self.snapshot()

    async def stop(self, *, preserve_requested: bool = False, for_work: bool = False,
                   audio_lost: bool = False) -> dict[str, Any]:
        finalize_observations = False
        intent_error = None

        def stopped_snapshot():
            if intent_error is not None:
                raise RuntimeError("Realtime stopped, but its restart intent could not be cleared") from intent_error
            return self.snapshot()

        async with self._lock:
            if not preserve_requested:
                self._desired_mode = "off"
                self._paused_for_work = False
                self._audio_reconnect_pending = False
                self._audio_reconnect_attempt = None
                self._cancel_audio_recovery_locked()
            self._wake_open = False
            self._wake_target = "executive"
            if not preserve_requested and self._requested_state_path is not None:
                try:
                    media_runtime._atomic_json(self._requested_state_path, {"mode": "off"})
                except OSError as exc:
                    intent_error = exc
            process = self._process
            operation = self._operation
            if process is None or process.returncode is not None:
                if self.conversation.speech is self and not for_work:
                    await self.conversation.cancel()
                finalize_observations = bool(
                    self._phase not in {"off", "error"}
                    or self.conversation._ledger().deferred_observation_finalizations()
                )
                await asyncio.to_thread(media_runtime.stop_realtime_aec)
                self._aec_active = False
                # An unplugged source cannot resolve; release must still finish.
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        media_runtime.set_realtime_camera_active, self._audio_source, False,
                    )
                self._phase = "error" if self._audio_reconnect_pending else "off"
                self._transport_ready = False
                self._input_level = 0.0
                self._capture_active = False
                self._user_speaking = False
                self._live_transcript = None
                self._requested_proactive = False
                self._process = None
                release_hardware = self._hardware_leased
                self._hardware_leased = False
                if release_hardware:
                    await model_runtime.release_devices(RUNTIME_LEASE_OWNER)
                if self.conversation.speech is self and not for_work:
                    self.conversation.speech = None
                if for_work and not self._audio_reconnect_pending:
                    self._phase = "suspended"
                result = self.snapshot()
            else:
                result = None
            if result is None and self._phase != "stopping":
                self._phase = "stopping"
                self._requested_proactive = False
                if not for_work:
                    await self.conversation.cancel()
                await self._send_worker({"type": "stop"})
                await self._publish("state", reason="stop_requested")
                with contextlib.suppress(ProcessLookupError):
                    # PortAudio cleanup can block in stop_stream after its
                    # device vanishes. The stateless worker cannot drain that
                    # dead input; cancellation is already owned by the parent.
                    os.killpg(process.pid, signal.SIGTERM if audio_lost else signal.SIGINT)
        if result is not None:
            if finalize_observations and not for_work:
                await self.conversation.finalize_pending(
                    "",
                    session_boundary="realtime.stopped",
                )
            return stopped_snapshot()
        try:
            await asyncio.wait_for(process.wait(), timeout=5 if audio_lost else 60)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL if audio_lost else signal.SIGTERM)
            try:
                await asyncio.wait_for(process.wait(), timeout=15)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
        async with self._lock:
            if self._process is not process or self._operation != operation:
                return stopped_snapshot()
            if self._aec_active:
                await asyncio.to_thread(media_runtime.stop_realtime_aec)
                self._aec_active = False
            if self._hardware_leased:
                await model_runtime.release_devices(RUNTIME_LEASE_OWNER)
                self._hardware_leased = False
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    media_runtime.set_realtime_camera_active, self._audio_source, False,
                )
            if self.conversation.speech is self and not for_work:
                self.conversation.speech = None
            self._process = None
            self._phase = ("error" if self._audio_reconnect_pending
                           else "suspended" if for_work else "off")
            self._transport_ready = False
            self._input_level = 0.0
            self._capture_active = False
            self._user_speaking = False
            self._live_transcript = None
            self._started_ns = None
            self._vision_source = None
            await self._publish("state", reason="stopped")
        if not for_work:
            await self.conversation.finalize_pending("", session_boundary="realtime.stopped")
        return stopped_snapshot()

    async def _monitor_process(
        self,
        process: asyncio.subprocess.Process,
        operation: int,
    ) -> None:
        assert process.stdout is not None
        pending_partial: tuple[int, str] | None = None
        prepared_sequence = 0
        stopped_sequence = 0
        interrupted_binding: tuple[int, int, int] | None = None
        stderr_tail: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
        stderr = getattr(process, "stderr", None)
        if stderr is not None:
            # Drain until EOF so a chatty worker can never block on its pipe.
            self._stderr_drain = asyncio.create_task(
                self._drain_stderr(stderr, stderr_tail), name="obsidience-speech-stderr",
            )
        try:
            while True:
                raw = await process.stdout.readline()
                if not raw:
                    break
                if operation != self._operation or self._process is not process:
                    return
                # Keep draining a stopping worker, but admit no late state or
                # work. Stop owns cleanup until it releases this exact process.
                if self._phase in {"stopping", "off", "error"}:
                    continue
                if len(raw) > MAX_WORKER_EVENT_BYTES:
                    continue
                # Parse the complete bounded record before trimming display text.
                # Trimming JSON would drop valid final transcripts with timings.
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    worker_event = json.loads(line)
                except (json.JSONDecodeError, TypeError):
                    worker_event = None
                event_type = (
                    str(worker_event.get("type", ""))
                    if isinstance(worker_event, dict)
                    else ""
                )
                if event_type == "speech_early_final":
                    # The ASR worker's early final at Silero's pause carries the
                    # transcript_partial fields; it is the transcript_pause edge.
                    event_type = "transcript_pause"
                if self._mode == "wake" and not isinstance(worker_event, dict):
                    # Upstream diagnostic text may include raw ASR tokens.
                    # Ambient recognition is never a retained public log.
                    continue
                if event_type == "desktop_voice_loaded":
                    pending = self._voice_ack
                    if (pending is not None and not pending[2].done()
                            and (worker_event.get("request_id"), worker_event.get("voice")) == pending[:2]):
                        pending[2].set_result(worker_event.get("loaded") is True)
                    continue
                if event_type == "conversation_interrupt":
                    if await self._stop_conversation_speech(
                            worker_event, interrupted_binding=interrupted_binding):
                        stopped_sequence = worker_event["speech_sequence"]
                        pending_partial = None
                        prepared_sequence = 0
                        interrupted_binding = None
                    continue
                if event_type in {"speech_candidate", "speech_detected", "speech_ended", "interruption",
                                  "transcript_partial", "transcript_pause", "transcript_final"}:
                    sequence = worker_event.get("speech_sequence")
                    if type(sequence) is int and 0 < sequence <= stopped_sequence:
                        continue
                if event_type in {"speech_candidate", "speech_candidate_invalidated",
                                  "speech_candidate_failed", "speech_admission"}:
                    await self._speech_candidate_event(worker_event, operation)
                    continue
                if event_type == "transcript_final" and self._semantic_enabled:
                    continue  # A legacy worker cannot bypass contextual admission.
                if event_type in {"wake_spotted", "wake_spot_dropped"}:
                    # A spot interrupts before ASR text opens the window. Its speech
                    # edge and interruption must reach this owner as a wake's do:
                    # dropped, the worker kept a generation ahead of the conversation
                    # and discarded the "accepted" chirp (2026-10-19, 21:22:08).
                    self._wake_spotted = (event_type == "wake_spotted" and self._mode == "wake"
                                          and self._phase in READY_PHASES
                                          and worker_event.get("mode_revision", 0) == self._mode_revision)
                    continue
                if event_type in {"follow_up_open", "follow_up_closed"}:
                    generation, epoch = worker_event.get("generation"), worker_event.get("epoch")
                    if (self._mode != "wake" or self._phase not in READY_PHASES
                            or worker_event.get("mode_revision") != self._mode_revision
                            or type(generation) is not int or generation != self.conversation._generation
                            or type(epoch) is not int or epoch < 0):
                        continue
                    if event_type == "follow_up_open":
                        external_target = (
                            worker_event.get("target") not in {None, "", "executive"}
                            and worker_event.get("playback_id") is None
                        )
                        if (self._wake_open or (not external_target and (
                                not self._playback_id
                                or worker_event.get("playback_id") != self._playback_id))):
                            continue
                        self._follow_up_window = (generation, epoch)
                        self._live_transcript = None
                        if worker_event.get("target") == "squancher":
                            trace.emit("speech", "Squancher follow-up open (no wake word needed)", [json.dumps({
                                "event": "speech.follow_up_open",
                                "target": "squancher",
                                "generation": generation,
                                "epoch": epoch,
                            }, sort_keys=True)])
                            self._reset_squancher_live_heard(new_turn=True, follow_up=True)
                            self._notify_wow_squancher_state("listening")
                    elif self._follow_up_window == (generation, epoch):
                        if worker_event.get("reason") == "answered":
                            continue
                        self._follow_up_window = None
                        if worker_event.get("target") == "squancher":
                            self._reset_squancher_live_heard(new_turn=False, follow_up=False)
                            if worker_event.get("reason") != "combat":
                                self._notify_wow_squancher_state("idle")
                        elif (worker_event.get("reason") == "expired"
                                and not self._wake_open):
                            await self.cue("cancel")
                        self._standby_event.set()
                        from ..execution.scheduler import wake_scheduler
                        wake_scheduler()
                    else:
                        continue
                    await self._publish("runtime", reason=event_type)
                    continue
                if event_type == "wake_pending":
                    if (self._mode == "wake" and self._phase in READY_PHASES
                            and worker_event.get("mode_revision", 0) == self._mode_revision
                            and worker_event.get("target") == "squancher"):
                        if worker_event.get("source") == "spotter":
                            trace.emit("speech", f"Squancher wake spotter hit (score={worker_event.get('score')})", [
                                json.dumps({
                                    "event": "speech.squancher_wake_spotted",
                                    "score": worker_event.get("score"),
                                }, sort_keys=True),
                            ])
                        self._reset_squancher_live_heard(new_turn=True)
                        self._notify_wow_squancher_state("listening", force=True)
                    continue
                if event_type == "wake_pending_cancelled":
                    if (worker_event.get("mode_revision", 0) == self._mode_revision
                            and worker_event.get("target") == "squancher"
                            and not self._wake_open
                            and worker_event.get("reason") != "combat"):
                        self._reset_squancher_live_heard(new_turn=False, follow_up=False)
                        self._notify_wow_squancher_state("idle", force=True)
                    continue
                if event_type == "wake_detected":
                    self._wake_spotted = False
                    if (self._mode != "wake" or self._phase not in READY_PHASES
                            or worker_event.get("mode_revision", 0) != self._mode_revision):
                        continue
                    self._wake_open = True
                    self._wake_accepted_cued = False
                    target = str(worker_event.get("target") or "executive").strip().lower() or "executive"
                    self._wake_target = target
                    self._follow_up_window = None
                    self._capture_active = True
                    self._live_transcript = None
                    if target == "squancher":
                        if not self._squancher_live_turn_id:
                            self._reset_squancher_live_heard(new_turn=True)
                        self._notify_wow_squancher_state("listening")
                    await self._prioritize_speech_capture()
                    await self._publish("runtime", reason="wake_detected")
                    continue
                if event_type == "wake_rejected":
                    reason = worker_event.get("reason")
                    if (reason in self._wake_rejected
                            and worker_event.get("mode_revision", 0) == self._mode_revision):
                        # Counts only; the rejected words never leave the worker.
                        self._wake_rejected[reason] += 1
                        trace.emit("speech", "Wake detector rejected an address candidate", [json.dumps({
                            "event": "speech.wake_rejected", "reason": reason,
                            "count": self._wake_rejected[reason],
                        }, sort_keys=True)])
                    continue
                if event_type == "wake_idle":
                    self._wake_spotted = False
                    if worker_event.get("mode_revision", 0) == self._mode_revision:
                        await self._cancel_speech_candidate()
                        if self._wake_open and self._wake_target == "squancher":
                            if worker_event.get("reason") != "combat":
                                self._notify_wow_squancher_state("idle", force=True)
                        elif self._wake_open and self._wake_target != "squancher":
                            await self.cue("cancel")
                        self._wake_open = False
                        self._wake_accepted_cued = False
                        self._wake_target = "executive"
                        self._capture_active = False
                        self._user_speaking = False
                        self._live_transcript = None
                        self._input_level = 0.0
                        self._standby_event.set()
                        from ..execution.scheduler import wake_scheduler
                        wake_scheduler()
                        await self._publish("runtime", reason="wake_idle")
                    continue
                if event_type in {"cue_started", "cue_finished"}:
                    name = worker_event.get("name")
                    generation = worker_event.get("generation")
                    if (name in self._cue_names and type(generation) is int
                            and (generation == self.conversation._generation
                                 or (name in {"ready", "follow_up"} and 0 <= generation < self.conversation._generation))):
                        # A started opening chirp can finish after natural speech
                        # advances the turn. These events attest actual writes only.
                        trace.emit("speech", f"Computer cue: {name} ({event_type[4:]})", [
                            json.dumps({"event": "speech." + event_type, "name": name,
                                        "generation": worker_event["generation"]}, sort_keys=True),
                        ])
                        await self._publish("runtime", reason=event_type, cue=name)
                    continue
                if event_type == "playback_gaps":
                    count, frames = worker_event.get("count"), worker_event.get("frames")
                    unit, name = worker_event.get("unit"), worker_event.get("name")
                    if (unit in {"cue", "reply"} and (unit == "reply" or name in self._cue_names)
                            and all(type(worker_event.get(key)) is int and 0 <= worker_event[key] <= 1_000_000
                                    for key in ("count", "frames", "writer_late"))
                            and all(type(worker_event.get(key)) in {int, float}
                                    and 0 <= worker_event[key] <= 600_000 for key in ("gap_ms", "max_ms"))):
                        # Underruns inside one cue or reply: counts and durations only.
                        trace.emit("speech", f"Playback gaps: {count} in {unit}", [json.dumps({
                            "event": "speech.playback_gaps", "unit": unit, "name": name if unit == "cue" else "",
                            "frames": frames, "count": count, "gap_ms": worker_event["gap_ms"],
                            "max_ms": worker_event["max_ms"], "writer_late": worker_event["writer_late"],
                        }, sort_keys=True)])
                    continue
                if event_type == "barge_in":
                    outcome, speech_ms = worker_event.get("outcome"), worker_event.get("speech_ms")
                    if (outcome in {"committed", "released"} and type(speech_ms) is int
                            and 0 <= speech_ms <= 600_000 and type(worker_event.get("paused")) is bool):
                        # Owner speech ducked or held a reply; committed by words or
                        # released without them. Counts and durations only.
                        trace.emit("speech", f"Barge-in {outcome}", [json.dumps({
                            "event": "speech.barge_in", "outcome": outcome, "speech_ms": speech_ms,
                            "paused": worker_event["paused"],
                        }, sort_keys=True)])
                    continue
                if event_type in {"speech_detected", "speech_ended", "interruption",
                                  "transcript_partial", "transcript_pause", "transcript_final"}:
                    if worker_event.get("mode_revision", 0) != self._mode_revision:
                        continue
                    if (self._mode == "wake" and not (self._wake_open or self._wake_spotted)
                            and event_type != "speech_ended"):
                        continue
                if event_type == "speech_timing":
                    self._record_playback_timing(worker_event)
                    continue
                if event_type == "output_audio":
                    self._record_output_audio(worker_event)
                    continue
                if event_type == "speak_append_ignored":
                    # The worker's reply was superseded (interruption, mode change)
                    # or closed; an accepted reply is then voiced in full.
                    reply = self._provisional
                    if reply is not None and reply.playback_id == worker_event.get("playback_id"):
                        self._provisional = None
                    trace.emit("speech", "Early reply chunk ignored by the speech worker", [json.dumps({
                        "event": "speech.append_ignored",
                        "generation": worker_event.get("generation"),
                        "reason": str(worker_event.get("reason") or "")[:32],
                    }, sort_keys=True)])
                    continue
                if event_type == "playback_error":
                    if (type(worker_event.get("generation")) is not int
                            or worker_event["generation"] != self.conversation._generation
                            or type(worker_event.get("epoch")) is not int
                            or worker_event["epoch"] < 0
                            or self._playback_id is None
                            or worker_event.get("playback_id") != self._playback_id
                            or worker_event.get("code") != "pocket_tts_failed"):
                        continue
                    message = "Pocket TTS speech delivery failed."
                    self._last_error = message
                    trace.emit("error", message, [json.dumps({
                        "event": "speech.delivery_failed",
                        "generation": worker_event["generation"],
                        "epoch": worker_event["epoch"],
                        "playback_id": self._playback_id,
                        "run_id": self._playback_run_id,
                        "code": "pocket_tts_failed",
                    }, sort_keys=True)], {"run_id": self._playback_run_id})
                    if (self._provisional is not None
                            and self._provisional.playback_id == worker_event.get("playback_id")):
                        self._provisional = None  # An accepted reply is then voiced in full.
                    self._clear_playback()
                    await self._publish("runtime", reason="playback_error", line=message)
                    continue
                if event_type == "input_capture":
                    if self._mode == "wake" and not self._wake_open:
                        continue
                    active = worker_event.get("active")
                    if isinstance(active, bool) and active != self._capture_active:
                        # This provisional VAD hint is presentation only. NeMo's
                        # recognized speech owns interruption and final admission.
                        self._capture_active = active
                        if (active and self._live_transcript
                                and self._live_transcript.get("final") is True):
                            self._live_transcript = None
                        if (not active and self._semantic_enabled and self._user_speaking
                                and self._wake_target == "executive"
                                and pending_partial and pending_partial[0] == prepared_sequence
                                and self._phase in READY_PHASES):
                            # A VAD pause (0.2 s of silence) is a pause edge: the
                            # latest words get their speculative admission now.
                            self.conversation.prepare_speech_prefix(
                                pending_partial[1], prepared_sequence, edge=True)
                        await self._publish("runtime", reason="capture_active")
                    continue
                if event_type == "input_stalled":
                    if self._stall_task is None or self._stall_task.done():
                        self._stall_task = asyncio.create_task(
                            self._capture_stalled(worker_event.get("seconds")), name="obsidience-capture-stall")
                    continue
                if event_type == "input_level":
                    if self._mode == "wake" and not self._wake_open:
                        continue
                    level = worker_event.get("level")
                    if isinstance(level, (int, float)) and not isinstance(level, bool):
                        numeric_level = float(level)
                        if math.isfinite(numeric_level):
                            self._input_level = max(0.0, min(1.0, numeric_level))
                            await self._publish("runtime", reason="input_level")
                    continue
                sequence = worker_event.get("speech_sequence") if isinstance(worker_event, dict) else None
                exact_sequence = type(sequence) is int and 0 < sequence < 2**31
                if exact_sequence and event_type in {"speech_detected", "speech_ended", "interruption"}:
                    self._speech_sequence = sequence
                if event_type == "speech_detected":
                    if not exact_sequence and not self._user_speaking:
                        self._speech_sequence += 1
                    self._user_speaking = True
                    await self._prioritize_speech_capture()
                    if self._live_transcript and self._live_transcript.get("final") is True:
                        self._live_transcript = None
                elif event_type == "speech_ended":
                    self._user_speaking = False
                elif event_type in {"transcript_partial", "transcript_pause", "transcript_final"}:
                    raw_transcript = " ".join(
                        str(worker_event.get("text", "")).split()
                    )[:2000 if self._semantic_enabled else MAX_EVENT_TEXT]
                    transcript_text = (
                        _normalize_spoken_command(raw_transcript)
                        if event_type in {"transcript_pause", "transcript_final"} and raw_transcript
                        else raw_transcript
                    )
                    if transcript_text:
                        self._live_transcript = {
                            "text": transcript_text,
                            "final": event_type == "transcript_final",
                        }
                        if event_type in {"transcript_partial", "transcript_pause"}:
                            ev_tgt = str(worker_event.get("target") or "").strip().lower()
                            if (
                                ev_tgt == "squancher"
                                or self._wake_target == "squancher"
                                or self._squancher_follow_up_active
                                or (self._mode == "realtime" and self._strip_desk_agent_prefix(transcript_text) is not None)
                            ):
                                self._push_wow_squancher_live_heard(transcript_text)
                if event_type in {"speech_detected", "speech_ended"}:
                    self._trace_speech_boundary(event_type)
                display_line = line
                if event_type == "transport_ready":
                    display_line = "[pipecat-local-audio-ready]"
                elif event_type == "runtime_ready":
                    display_line = "[obsidience-realtime-ready]"
                elif event_type == "speech_detected":
                    display_line = "[listening: speech detected]"
                elif event_type == "speech_ended":
                    display_line = "[listening: speech ended]"
                elif event_type in {"transcript_partial", "transcript_pause"}:
                    display_line = f"[partial] {transcript_text}"
                elif event_type == "transcript_final":
                    display_line = f"[heard] {transcript_text}"
                elif event_type == "interruption":
                    display_line = "[playback interrupted]"
                elif event_type == "speech_started":
                    display_line = "[playback started]"
                elif event_type == "speech_stopped":
                    display_line = "[playback stopped]"
                elif event_type == "fatal":
                    display_line = f"[worker fatal: {worker_event.get('error')}]"
                elif event_type == "summary":
                    display_line = "[realtime session summary]"
                self._recent_log.append(display_line[:MAX_EVENT_TEXT])
                if event_type == "transport_ready":
                    self._transport_ready = True
                    await self._publish("state", reason="transport_ready")
                elif event_type in {"runtime_ready", "mode_applied"}:
                    if event_type == "runtime_ready":
                        if worker_event.get("semantic_turns", False) is not self._semantic_enabled:
                            raise RuntimeError("Speech worker semantic-admission configuration does not match")
                        self._wake_spotter_loaded = worker_event.get("wake_spotter") is True
                        _known_cues = {"ready", "follow_up", "accepted", "complete", "cancel", "error"}
                        self._cue_names = [name for name in worker_event.get("cues", [])
                                           if name in _known_cues]
                        self._desk_agents = [str(name) for name in worker_event.get("desk_agents", [])
                                             if isinstance(name, str) and name]
                    if self._phase != "starting":
                        continue
                    if worker_event.get("mode_revision", 0) != self._mode_revision:
                        continue
                    self._phase = "wake" if self._mode == "wake" else "command"
                    self._paused_for_work = False
                    self._audio_recovery_attempts = 0
                    reply, self._deferred_reply = self._deferred_reply, None
                    if reply and reply.get("generation") == self.conversation._generation:
                        await self._send_worker(reply)
                    self.conversation.prepare_idle()
                    await self._publish("state", reason="runtime_ready")
                elif event_type == "transcript_final":
                    pending_partial = None
                    prepared_sequence = 0
                    async with self._lock:
                        if (operation != self._operation or self._process is not process
                                or self._phase not in READY_PHASES):
                            continue
                        target = str(worker_event.get("target") or self._wake_target or "executive").strip().lower() or "executive"
                        final_raw = raw_transcript
                        if target == "executive" and self._mode == "realtime":
                            prefixed = self._strip_desk_agent_prefix(final_raw)
                            if prefixed is not None:
                                target, final_raw = prefixed
                        if target == "squancher":
                            trace.emit("speech", f"Squancher command: {final_raw[:180]}", [json.dumps({
                                "event": "speech.squancher_command",
                                "text": final_raw,
                                "speech_sequence": self._speech_sequence,
                            }, sort_keys=True)])
                            self._live_transcript = {"text": f"[Squancher] {final_raw}", "final": True}
                            if self._mode == "wake":
                                self._wake_open = False
                                self._capture_active = False
                                self._input_level = 0.0
                            self._wake_target = "executive"
                            sq_timing = _input_speech_timing(worker_event.get("speech_timing"))
                            self._dispatch_squancher_voice(final_raw, speech_timing=sq_timing)
                            await self._publish("runtime", line=f"[squancher] {final_raw}")
                            continue
                        timing = _input_speech_timing(worker_event.get("speech_timing"))
                        if timing is not None:
                            self._speech_sequence = timing["speech_sequence"]
                        self._trace_speech_boundary(event_type)
                        await self.conversation.submit(
                            transcript_text, source="realtime", wait=False,
                            **({"speech_timing": timing} if timing is not None else {}),
                        )
                        # submit(wait=False) schedules final admission. Bridge
                        # that scheduling edge without releasing capture early.
                        self._speech_handoff_task = self.conversation._turn_task
                        if self._speech_handoff_task is not None:
                            self._speech_handoff_task.add_done_callback(self._speech_handoff_done)
                        await self.cue("accepted")
                        if self._mode == "wake":
                            self._wake_open = False
                            self._capture_active = False
                            self._input_level = 0.0
                        self._wake_target = "executive"
                    await self._publish("runtime", line=display_line)
                elif event_type in {"transcript_partial", "transcript_pause"}:
                    # transcript_pause: the ASR worker's early final, its words
                    # flushed at a VAD pause; a pause edge for speculation.
                    if exact_sequence and self._wake_target == "executive":
                        pending_partial = (sequence, transcript_text)
                        if (sequence == prepared_sequence and self._user_speaking
                                and self._phase in READY_PHASES):
                            self.conversation.prepare_speech_prefix(
                                transcript_text, sequence, edge=event_type == "transcript_pause")
                    await self._publish("runtime", line=display_line)
                elif event_type == "interruption":
                    async with self._lock:
                        if (operation != self._operation or self._process is not process
                                or self._phase not in READY_PHASES):
                            continue
                        if (worker_event.get("playback_id")
                                and worker_event["playback_id"] != self._playback_id):
                            continue  # A delayed cut of superseded playback.
                        self._trace_speech_boundary(event_type)
                        # Bind delivery before cancellation clears playback and the
                        # active turn. Neither a stale worker nor a Task reply can
                        # turn unfinished speech into an accepted assistant row.
                        heard, run_id = self._heard_reply(worker_event), self._playback_run_id
                        binding = self._playback_timing_binding
                        keep_interruption = False
                        if heard is not None and binding is not None:
                            keep_interruption = await self.conversation.note_speech_interruption(
                                run_id, heard, turn_id=binding[2], generation=binding[0])
                        interrupted_generation = self.conversation._generation
                        await self.conversation.cancel(
                            reason="speech.interruption", stop_playback=False,
                            keep_interruption=keep_interruption,
                        )
                        interrupted_binding = (self._speech_sequence, interrupted_generation,
                                               interrupted_generation + 1) if exact_sequence else None
                        # Pipecat queues the interruption frames independently
                        # of partial text. Admit the exact pending prefix only
                        # after its own interruption has drained previous work.
                        prepared_sequence = self._speech_sequence
                        if (self._wake_target == "executive"
                                and pending_partial and pending_partial[0] == prepared_sequence):
                            self.conversation.prepare_speech_prefix(pending_partial[1], prepared_sequence)
                    await self._publish("runtime", line=display_line)
                elif event_type == "fatal":
                    self._clear_playback()
                    self._last_error = display_line[:MAX_EVENT_TEXT]
                    await self._publish("runtime", line=display_line)
                elif event_type in {
                    "transport_ready", "speech_detected", "speech_ended",
                    "speech_started", "speech_stopped", "playback_started",
                    "playback_stopped",
                }:
                    await self._publish("runtime", line=display_line)
            returncode = await process.wait()
            drain = self._stderr_drain
            if stderr is not None and drain is not None and not drain.done():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(drain), timeout=1)
            restart = False
            async with self._lock:
                if operation != self._operation or self._process is not process:
                    return
                if self._phase == "stopping":
                    return
                self._phase = "stopping"
                self._wake_open = self._capture_active = self._user_speaking = False
                self._wake_target = "executive"
                await self.conversation.cancel()
                if self._aec_active:
                    await asyncio.to_thread(media_runtime.stop_realtime_aec)
                    self._aec_active = False
                if self._hardware_leased:
                    await model_runtime.release_devices(RUNTIME_LEASE_OWNER)
                    self._hardware_leased = False
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        media_runtime.set_realtime_camera_active, self._audio_source, False,
                    )
                if self.conversation.speech is self:
                    self.conversation.speech = None
                self._process = None
                self._started_ns = None
                self._requested_proactive = False
                self._transport_ready = False
                self._input_level = 0.0
                self._capture_active = False
                self._user_speaking = False
                self._live_transcript = None
                self._vision_source = None
                if returncode in {0, -signal.SIGINT}:
                    self._phase = "off"
                else:
                    self._phase = "error"
                    self._transport_ready = False
                    exited = f"Speech worker exited with {_exit_description(returncode)}"
                    self._last_error = (self._last_error or (
                        exited + (f": {stderr_tail[-1]}" if stderr_tail else "")
                    ))[:MAX_EVENT_TEXT]
                    now = time.monotonic()
                    # One automatic recovery; a second exit within the window
                    # stays in error. Stops and audio loss never reach here.
                    restart = (not self._closed and self._desired_mode in {"wake", "realtime"}
                               and (self._crash_restart_at is None
                                    or now - self._crash_restart_at > CRASH_RESTART_WINDOW_SECS))
                    self._last_exit = {
                        "returncode": returncode,
                        "description": _exit_description(returncode),
                        "monotonic_ns": time.monotonic_ns(),
                        "stderr_tail": list(stderr_tail),
                        "automatic_restart": restart,
                    }
                    trace.emit("error", exited, [json.dumps({
                        "event": "speech.worker_exited", "returncode": returncode,
                        "automatic_restart": restart,
                    }, sort_keys=True)])
                await self._publish("state", reason="process_exited", returncode=returncode)
                if restart:
                    self._restart_task = asyncio.create_task(
                        self._restart_after_exit(operation), name="obsidience-speech-restart",
                    )
            await self.conversation.finalize_pending(
                "",
                session_boundary="realtime.runtime_exited",
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            async with self._lock:
                if operation == self._operation and self._process is process:
                    if self._phase == "stopping":
                        return
                    self._phase = "error"
                    self._wake_open = self._capture_active = self._user_speaking = False
                    self._last_error = f"{type(exc).__name__}: {exc}"[:MAX_EVENT_TEXT]
                    await self._publish("state", reason="monitor_failed")
                    # A failed monitor cannot release a live worker's GPU or
                    # another operation's lease. Stop retains exact ownership.
        finally:
            if operation == self._operation:
                await self._cancel_speech_candidate()

    @staticmethod
    async def _drain_stderr(stream: asyncio.StreamReader, tail: deque[str]) -> None:
        while True:
            try:
                line = await stream.readline()
            except ValueError:
                tail.append("[stderr line exceeded the pipe buffer]")
                continue
            except Exception:
                return
            if not line:
                return
            text = line.decode("utf-8", errors="replace").rstrip()
            if text:
                tail.append(text[:300])

    async def _restart_after_exit(self, operation: int) -> None:
        try:
            await asyncio.sleep(CRASH_RESTART_DELAY_SECS)
            if (self._closed or self._process is not None or self._operation != operation
                    or self._phase != "error" or self._audio_reconnect_pending
                    or self._desired_mode not in {"wake", "realtime"}):
                return
            self._crash_restart_at = time.monotonic()
            trace.emit("speech", "Speech worker restarting after an unexpected exit")
            await self.start(mode=self._desired_mode)
        except Exception as exc:  # noqa: BLE001 - the failure stays visible, never retried
            self._phase = "error"
            self._last_error = f"Automatic speech restart failed: {type(exc).__name__}: {exc}"[:MAX_EVENT_TEXT]
            await self._publish("state", reason="restart_failed")
        finally:
            if self._restart_task is asyncio.current_task():
                self._restart_task = None

    async def shutdown(self) -> None:
        self._closed = True
        if self._restart_task is not None:
            self._restart_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._restart_task
            self._restart_task = None
        if self._audio_monitor is not None:
            self._audio_monitor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._audio_monitor
            self._audio_monitor = None
        if self._unsubscribe_activity is not None:
            self._unsubscribe_activity()
            self._unsubscribe_activity = None
        if self._standby_task is not None:
            self._standby_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._standby_task
            self._standby_task = None
        await self.stop(preserve_requested=True)
        monitor = self._monitor
        if monitor is not None and monitor is not asyncio.current_task():
            with contextlib.suppress(asyncio.CancelledError):
                await monitor
        self._monitor = None


RUNTIME = RealtimeSessionManager(requested_state_path=RUNTIME_ROOT / "requested.json")
