"""Local Pocket TTS player-chat voice engine for World of Warcraft.

Reads live incoming player chat frames from ``WowLiveInbox``, maps each speaker's
Warcraft race and gender to an installed ``wow_<race>_<gender>`` Pocket TTS voice,
filters commands/spam/muted speakers, and plays lines politely through the shared
``realtime.RUNTIME`` worker without ever interrupting Computer or Squancher.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

from ..execution import activity
from ..realtime import devices as realtime_devices, runtime as realtime
from .live_inbox import LIVE_INBOX

log = logging.getLogger(__name__)

DEFAULT_CHANNELS: frozenset[str] = frozenset({
    "CHANNEL",
    "SAY",
    "YELL",
    "PARTY",
    "PARTY_LEADER",
    "RAID",
    "RAID_LEADER",
    "GUILD",
    "WHISPER",
    "EMOTE",
})
_ALWAYS_SKIP_CHANNELS: frozenset[str] = frozenset({
    "TEXT_EMOTE",
})

_MAX_QUEUE = 6
_MAX_ITEM_AGE_S = 20.0
_MAX_SPOKEN_CHARS = 240
_INTER_LINE_PAUSE_S = 0.25

_RACE_MAP: dict[str, str] = {
    "orc": "orc",
    "troll": "troll",
    "tauren": "tauren",
    "scourge": "scourge",
    "undead": "scourge",
    "forsaken": "scourge",
    "bloodelf": "bloodelf",
    "highelf": "bloodelf",
    "goblin": "goblin",
    "human": "human",
    "draenei": "human",
    "dwarf": "dwarf",
    "nightelf": "nightelf",
    "gnome": "gnome",
}

_FALLBACK_VOICES: tuple[str, ...] = (
    "wow_orc_male",
    "wow_troll_male",
    "wow_tauren_male",
    "wow_scourge_male",
    "wow_orc_female",
    "wow_bloodelf_female",
)

_SHORTHAND_MAP: dict[str, str] = {
    "omw": "on my way",
    "tyvm": "thank you very much",
    "ty": "thank you",
    "np": "no problem",
    "brb": "be right back",
    "afk": "away from keyboard",
    "gg": "good game",
    "gz": "congrats",
    "grats": "congrats",
    "inv": "invite",
    "oom": "out of mana",
    "rdy": "ready",
    "pls": "please",
    "plz": "please",
    "u": "you",
    "ur": "your",
}

_SHORTHAND_RE = re.compile(
    r"(?<![A-Za-z0-9'’])\b(" + "|".join(sorted(_SHORTHAND_MAP, key=len, reverse=True)) + r")\b(?![A-Za-z0-9'’])",
    re.IGNORECASE,
)
_WOW_LINK_RE = re.compile(r"\|H[^|]*\|h\[([^\]]*)\]\|h")
_WOW_COLOR_RE = re.compile(r"\|c[0-9a-fA-F]{8}|\|r|\|T[^|]*\|t")
_RAID_ICON_RE = re.compile(
    r"\{(?:rt[1-8]|star|circle|diamond|triangle|moon|square|cross|skull|x)\}",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"\b(?:https?://|www\.)\S+", re.IGNORECASE)
_REPETITIVE_SYMBOLS_RE = re.compile(r"([^\w\s])\1{4,}")
_BOOST_SPAM_RE = re.compile(r"\b(?:wts|wtb|lfg|lfm|boost(?:s|ing)?|carry|carries|gdkp)\b", re.IGNORECASE)
_BRACKET_MD_RE = re.compile(r"[\[\]<>{}*_`~#|]+")


def normalize_race(race: Any) -> str | None:
    if not isinstance(race, str):
        return None
    key = re.sub(r"[\s_-]+", "", race.strip().lower())
    return _RACE_MAP.get(key)


def normalize_sex(sex: Any) -> str | None:
    if isinstance(sex, bool):
        return None
    if isinstance(sex, int):
        return "male" if sex == 2 else ("female" if sex == 3 else None)
    if isinstance(sex, str):
        val = sex.strip().lower()
        if val in {"2", "male", "m"}:
            return "male"
        if val in {"3", "female", "f"}:
            return "female"
    return None


def _voice_installed(voice_id: str) -> bool:
    try:
        realtime_devices.voice_state_path(realtime_devices.POCKET_ROOT, voice_id)
        return True
    except (ValueError, OSError):
        return False


def available_wow_voices() -> list[str]:
    voices_dir = realtime_devices.POCKET_ROOT / "voices"
    if not voices_dir.is_dir():
        return []
    found: list[str] = []
    for path in sorted(voices_dir.glob("wow_*.safetensors")):
        stem = path.stem
        if _voice_installed(stem):
            found.append(stem)
    return found


def _deterministic_pick(candidates: list[str], seed: str) -> str | None:
    if not candidates:
        return None
    digest = hashlib.sha256((seed or "unknown").strip().lower().encode("utf-8")).digest()
    idx = int.from_bytes(digest[:4], "big") % len(candidates)
    return candidates[idx]


def select_voice(race: Any, sex: Any, sender: str = "") -> str | None:
    """Resolve a WoW player's race/sex (or sender fallback) to an installed ``wow_*`` Pocket voice."""
    norm_race = normalize_race(race)
    norm_gender = normalize_sex(sex)
    seed = (sender or "").split("-", 1)[0].strip().lower() or "player"

    if norm_race and norm_gender:
        exact = f"wow_{norm_race}_{norm_gender}"
        if _voice_installed(exact):
            return exact

    if norm_race:
        race_pool = [f"wow_{norm_race}_{g}" for g in ("male", "female") if _voice_installed(f"wow_{norm_race}_{g}")]
        picked = _deterministic_pick(race_pool, seed)
        if picked:
            return picked

    installed_fallbacks = [v for v in _FALLBACK_VOICES if _voice_installed(v)]
    if norm_gender:
        gender_fallbacks = [v for v in installed_fallbacks if v.endswith(f"_{norm_gender}")]
        if gender_fallbacks:
            return _deterministic_pick(gender_fallbacks, seed)
        all_gender = [v for v in available_wow_voices() if v.endswith(f"_{norm_gender}")]
        if all_gender:
            return _deterministic_pick(all_gender, seed)

    if installed_fallbacks:
        return _deterministic_pick(installed_fallbacks, seed)
    return _deterministic_pick(available_wow_voices(), seed)


def _speaker_keys(speaker: Any = None, guid: Any = None) -> set[str]:
    keys: set[str] = set()
    if isinstance(speaker, str) and speaker.strip():
        full = speaker.strip().lower()
        keys.add(full)
        short = full.split("-", 1)[0].strip()
        if short:
            keys.add(short)
    if isinstance(guid, str) and guid.strip():
        keys.add(guid.strip().lower())
    return keys


def is_spam_or_command(raw_text: str) -> bool:
    """Return True if raw WoW chat should be skipped (commands, pure URLs, boost/symbol spam)."""
    stripped = (raw_text or "").strip()
    if not stripped:
        return True
    if stripped[0] in {"!", "/"}:
        return True
    without_urls = _URL_RE.sub("", stripped).strip()
    if not any(ch.isalnum() for ch in without_urls):
        return True
    if _REPETITIVE_SYMBOLS_RE.search(stripped):
        return True
    if len(stripped) > 220 and _BOOST_SPAM_RE.search(stripped):
        return True
    if len(stripped) > 40:
        non_alnum = sum(1 for ch in stripped if not ch.isalnum() and not ch.isspace())
        if (non_alnum / len(stripped)) > 0.35 and (_BOOST_SPAM_RE.search(stripped) or non_alnum >= 24):
            return True
    return False


def normalize_chat_text(raw_text: str) -> str:
    """Clean WoW chat text for natural Pocket TTS speech."""
    text = str(raw_text or "")
    text = _WOW_LINK_RE.sub(r"\1", text)
    text = _WOW_COLOR_RE.sub("", text)
    text = _RAID_ICON_RE.sub(" ", text)
    text = _URL_RE.sub(" ", text)
    text = _SHORTHAND_RE.sub(lambda m: _SHORTHAND_MAP[m.group(1).lower()], text)
    text = _BRACKET_MD_RE.sub(" ", text)
    text = " ".join(text.split()).strip()
    if not any(ch.isalnum() for ch in text):
        return ""
    if len(text) > _MAX_SPOKEN_CHARS:
        cut = text[:_MAX_SPOKEN_CHARS]
        if " " in cut[160:]:
            cut = cut.rsplit(" ", 1)[0]
        text = cut.rstrip(" ,;:-") + "."
    return text


@dataclass(slots=True)
class _QueuedChat:
    text: str
    voice: str
    sender: str
    guid: str
    channel: str
    enqueued_at: float


class WowChatTTS:
    """Polite async FIFO player-chat TTS queue backed by Pocket TTS race×gender voices."""

    def __init__(self, *, realtime_runtime: Any | None = None) -> None:
        self._lock = threading.RLock()
        self._rt_override = realtime_runtime
        self._enabled: bool = True
        self._channels: set[str] = set(DEFAULT_CHANNELS)
        self._muted_speakers: set[str] = set()
        self._queue: deque[_QueuedChat] = deque(maxlen=_MAX_QUEUE)
        self._speaking: bool = False
        self._active_item: _QueuedChat | None = None
        self._active_playback_id: str | None = None
        self._spoken_count: int = 0
        self._generation: int = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wakeup: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None
        self._running: bool = False

    def _runtime(self) -> Any:
        return self._rt_override if self._rt_override is not None else realtime.RUNTIME

    def _notify_loop(self) -> None:
        loop, ev = self._loop, self._wakeup
        if loop is None or ev is None or loop.is_closed():
            return
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is loop:
            ev.set()
        else:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(ev.set)

    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        with self._lock:
            if self._running and self._task is not None and not self._task.done():
                return
            target_loop = loop or asyncio.get_running_loop()
            self._loop = target_loop
            self._wakeup = asyncio.Event()
            self._running = True
            self._task = target_loop.create_task(self._worker_loop(), name="obsidience-wow-chat-tts")

    async def stop(self) -> None:
        with self._lock:
            self._running = False
            self._generation += 1
            self._queue.clear()
            task, self._task = self._task, None
            pb_id = self._active_playback_id
            self._notify_loop()
        if pb_id:
            await self._cancel_active_if_owned(self._runtime(), pb_id)
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        with self._lock:
            self._loop = None
            self._wakeup = None
            self._speaking = False
            self._active_item = None
            self._active_playback_id = None

    def _is_muted_locked(self, sender: str, guid: str) -> bool:
        if not self._muted_speakers:
            return False
        return bool(_speaker_keys(sender, guid) & self._muted_speakers)

    def should_speak(self, entry: dict[str, Any]) -> tuple[bool, str]:
        """Validate channel, self flag, mute state, and spam filters."""
        if not isinstance(entry, dict):
            return False, "invalid_entry"
        is_self = entry.get("isSelf") is True
        if is_self:
            rp = LIVE_INBOX.roleplay_settings()
            if not rp.get("roleplayActive", True) or rp.get("narrateSelfChat", True) is False:
                return False, "self"
        raw_chan = str(entry.get("channel") or "").strip().upper()
        if raw_chan.startswith("CHAT_MSG_"):
            raw_chan = raw_chan[9:]
        if raw_chan in {"WHISPER_INFORM", "WHISPER_OUT"}:
            raw_chan = "WHISPER"
        if not raw_chan or raw_chan in _ALWAYS_SKIP_CHANNELS or raw_chan.startswith("MONSTER_"):
            return False, "skipped_channel"
        if raw_chan == "CHANNEL":
            idx = entry.get("channelIndex")
            cname = str(entry.get("channelName") or "").strip().lower()
            is_general = (isinstance(idx, (int, float)) and int(idx) == 1) or cname.startswith("general")
            if not is_general:
                return False, "channel_disabled"
        with self._lock:
            if not self._enabled:
                return False, "disabled"
            if raw_chan not in self._channels:
                return False, "channel_disabled"
            sender = str(entry.get("sender") or "").strip()
            guid = str(entry.get("guid") or "").strip()
            if not is_self and self._is_muted_locked(sender, guid):
                return False, "muted"
        raw_text = str(entry.get("text") or "")
        if is_spam_or_command(raw_text):
            return False, "spam_or_command"
        if not normalize_chat_text(raw_text):
            return False, "empty"
        return True, "ok"

    def enqueue_chat(self, entry: dict[str, Any]) -> bool:
        """Accept one live WoW chat dict (thread-safe); returns True if queued."""
        if LIVE_INBOX.native_voice_ready():
            return False
        ok, _ = self.should_speak(entry)
        if not ok:
            return False
        clean_text = normalize_chat_text(str(entry.get("text") or ""))
        if not clean_text:
            return False
        sender = str(entry.get("sender") or "").strip()
        guid = str(entry.get("guid") or "").strip()
        channel = str(entry.get("channel") or "SAY").strip().upper()
        if channel.startswith("CHAT_MSG_"):
            channel = channel[9:]
        voice_override = entry.get("voice")
        voice = (
            str(voice_override).strip()
            if isinstance(voice_override, str) and voice_override.strip() and _voice_installed(voice_override.strip())
            else select_voice(entry.get("race"), entry.get("sex"), sender)
        )
        if not voice:
            return False

        item = _QueuedChat(
            text=clean_text,
            voice=voice,
            sender=sender,
            guid=guid,
            channel=channel,
            enqueued_at=time.monotonic(),
        )
        with self._lock:
            if not self._enabled or self._is_muted_locked(sender, guid):
                return False
            self._queue.append(item)
            self._notify_loop()
        return True

    def handle_control(self, event: dict[str, Any]) -> dict[str, Any]:
        """Handle live WoW addon or HTTP voice control commands (thread-safe)."""
        if not isinstance(event, dict):
            return {"ok": False, "error": "invalid_event"}
        action = str(event.get("action") or event.get("cmd") or "").strip().lower()
        if action == "skip":
            with self._lock:
                self._generation += 1
                self._notify_loop()
            return {"ok": True, "action": "skip", **self.status()}

        if action == "stop_all":
            with self._lock:
                self._queue.clear()
                self._generation += 1
                self._notify_loop()
            return {"ok": True, "action": "stop_all", **self.status()}

        if action == "mute_speaker":
            speaker = event.get("speaker") or event.get("sender") or event.get("name") or ""
            guid = event.get("guid") or ""
            keys = _speaker_keys(speaker, guid)
            if not keys:
                return {"ok": False, "action": "mute_speaker", "error": "missing_speaker_or_guid"}
            with self._lock:
                self._muted_speakers.update(keys)
                kept = [item for item in self._queue if not self._is_muted_locked(item.sender, item.guid)]
                self._queue.clear()
                self._queue.extend(kept)
                active = self._active_item
                if active is not None and self._is_muted_locked(active.sender, active.guid):
                    self._generation += 1
                    self._notify_loop()
            return {"ok": True, "action": "mute_speaker", "muted": sorted(keys), **self.status()}

        if action == "unmute_all":
            with self._lock:
                self._muted_speakers.clear()
            return {"ok": True, "action": "unmute_all", **self.status()}

        if action == "toggle":
            with self._lock:
                raw_enabled = event.get("enabled")
                self._enabled = (not self._enabled) if raw_enabled is None else bool(raw_enabled)
                if not self._enabled:
                    self._queue.clear()
                    self._generation += 1
                    self._notify_loop()
            return {"ok": True, "action": "toggle", **self.status()}

        if action == "set_channels":
            raw_channels = event.get("channels")
            if not isinstance(raw_channels, (list, tuple, set, frozenset)):
                return {"ok": False, "action": "set_channels", "error": "channels_must_be_list"}
            normalized = set()
            for ch in raw_channels:
                name = str(ch or "").strip().upper()
                if name.startswith("CHAT_MSG_"):
                    name = name[9:]
                if name and name not in _ALWAYS_SKIP_CHANNELS and not name.startswith("MONSTER_"):
                    normalized.add(name)
            with self._lock:
                self._channels = normalized
            return {"ok": True, "action": "set_channels", **self.status()}

        if action == "speak_test":
            text = str(event.get("text") or "Lok'tar ogar! Testing player chat voice.").strip()
            sender = str(event.get("sender") or "Testplayer").strip()
            channel = str(event.get("channel") or "SAY").strip().upper()
            synthetic = {
                "text": text,
                "sender": sender,
                "channel": channel,
                "race": event.get("race"),
                "sex": event.get("sex"),
                "voice": event.get("voice"),
                "isSelf": False,
            }
            clean_text = normalize_chat_text(text)
            voice = (
                str(event["voice"]).strip()
                if isinstance(event.get("voice"), str) and _voice_installed(str(event["voice"]).strip())
                else select_voice(event.get("race"), event.get("sex"), sender)
            )
            queued = self.enqueue_chat(synthetic)
            return {
                "ok": queued,
                "action": "speak_test",
                "voice": voice,
                "text": clean_text,
                **self.status(),
            }

        return {"ok": False, "error": f"unknown_action:{action}"}

    def status(self) -> dict[str, Any]:
        native_ready = LIVE_INBOX.native_voice_ready()
        with self._lock:
            active = self._active_item
            return {
                "enabled": self._enabled,
                "running": self._running,
                "mode": "in_wow_sapi" if native_ready else "pipewire_fallback",
                "available_voices": available_wow_voices(),
                "queued": len(self._queue),
                "speaking": self._speaking,
                "active_speaker": active.sender if active is not None else None,
                "active_voice": active.voice if active is not None else None,
                "spoken_count": self._spoken_count,
                "muted_speakers": sorted(self._muted_speakers),
                "channels": sorted(self._channels),
            }

    @staticmethod
    def _realtime_ready(rt: Any) -> bool:
        if rt is None or getattr(rt, "_desktop_disabled", False):
            return False
        if getattr(rt, "_phase", "off") not in realtime.READY_PHASES:
            return False
        proc = getattr(rt, "_process", None)
        if proc is None or getattr(proc, "returncode", 1) is not None or getattr(proc, "stdin", None) is None:
            return False
        return True

    @staticmethod
    def _realtime_busy(rt: Any) -> bool:
        """True while Computer, Squancher, or the owner holds the voice floor."""
        if rt is None:
            return True
        if getattr(rt, "_reply_active", False):
            return True
        if getattr(rt, "_wake_open", False) or getattr(rt, "_wake_spotted", False):
            return True
        if getattr(rt, "_user_speaking", False) or getattr(rt, "_capture_active", False):
            return True
        if getattr(rt, "_provisional", None) is not None or getattr(rt, "_deferred_reply", None) is not None:
            return True
        if getattr(rt, "_semantic_binding", None) is not None:
            return True
        handoff = getattr(rt, "_speech_handoff_task", None)
        if handoff is not None and not handoff.done():
            return True
        if getattr(rt, "_squancher_tasks", None):
            return True
        awaiting_fn = getattr(rt, "_awaiting_follow_up", None)
        if callable(awaiting_fn) and awaiting_fn():
            return True
        pb = activity.playback()
        if pb.get("status", "idle") != "idle":
            return True
        return False

    @staticmethod
    async def _cancel_active_if_owned(rt: Any, pb_id: str | None) -> bool:
        """Cancel active playback ONLY if this exact ``wow_chat`` utterance still owns it."""
        if not pb_id or rt is None:
            return False
        if getattr(rt, "_playback_id", None) != pb_id:
            return False
        if getattr(rt, "_provisional", None) is not None:
            return False
        if getattr(rt, "_wake_open", False) or getattr(rt, "_user_speaking", False):
            return False
        if getattr(rt, "_squancher_tasks", None):
            return False
        send_worker = getattr(rt, "_send_worker", None)
        if not callable(send_worker):
            return False
        conv = getattr(rt, "conversation", None)
        generation = getattr(conv, "_generation", 0)
        try:
            await send_worker(
                {"type": "cancel", "generation": generation, "stop_playback": True},
                provisional=True,
            )
            return True
        except Exception as exc:
            log.debug("WoW chat TTS cancel failed: %s", exc)
            return False

    async def _sleep_or_wake(self, seconds: float) -> bool:
        ev = self._wakeup
        if ev is None:
            await asyncio.sleep(seconds)
            return False
        try:
            await asyncio.wait_for(ev.wait(), timeout=seconds)
            ev.clear()
            return True
        except TimeoutError:
            return False

    async def _worker_loop(self) -> None:
        while self._running:
            item: _QueuedChat | None = None
            wait_gen = 0
            with self._lock:
                while self._queue:
                    cand = self._queue.popleft()
                    if (time.monotonic() - cand.enqueued_at) > _MAX_ITEM_AGE_S:
                        continue
                    if not self._enabled or self._is_muted_locked(cand.sender, cand.guid):
                        continue
                    item = cand
                    wait_gen = self._generation
                    break

            if item is None:
                ev = self._wakeup
                if ev is None:
                    await asyncio.sleep(0.2)
                    continue
                ev.clear()
                with self._lock:
                    if self._queue or not self._running:
                        continue
                await ev.wait()
                continue

            # Wait politely for Computer/Squancher/owner silence, dropping stale chat.
            rt = self._runtime()
            dropped = False
            while self._running:
                if (time.monotonic() - item.enqueued_at) > _MAX_ITEM_AGE_S:
                    dropped = True
                    break
                with self._lock:
                    if (
                        not self._enabled
                        or self._generation != wait_gen
                        or self._is_muted_locked(item.sender, item.guid)
                    ):
                        dropped = True
                        break
                if self._realtime_ready(rt) and not self._realtime_busy(rt):
                    break
                await self._sleep_or_wake(0.15)
                rt = self._runtime()

            if dropped or not self._running:
                continue

            with self._lock:
                if (
                    not self._enabled
                    or self._generation != wait_gen
                    or self._is_muted_locked(item.sender, item.guid)
                ):
                    continue
                gen = self._generation
                self._speaking = True
                self._active_item = item
                self._active_playback_id = None

            pb_id: str | None = None
            try:
                spoke = await rt.speak_text(
                    item.text,
                    outcome="",
                    voice=item.voice,
                    target="wow_chat",
                    open_follow_up=False,
                )
                if not spoke:
                    continue
                pb_id = getattr(rt, "_playback_id", None)
                with self._lock:
                    self._active_playback_id = pb_id
                    self._spoken_count += 1

                # Wait gently for playback to finish, supersede, or be skipped/stopped.
                max_wait_s = max(8.0, min(30.0, len(item.text) * 0.14 + 5.0))
                started = time.monotonic()
                saw_speaking = False
                while self._running and (time.monotonic() - started) < max_wait_s:
                    with self._lock:
                        cancelled = self._generation != gen or not self._enabled
                    if cancelled:
                        await self._cancel_active_if_owned(rt, pb_id)
                        break
                    if pb_id and getattr(rt, "_playback_id", None) != pb_id:
                        break
                    pb = activity.playback()
                    status = pb.get("status", "idle")
                    if pb_id and pb.get("playback_id") == pb_id:
                        if status == "speaking":
                            saw_speaking = True
                        elif status == "idle":
                            break
                    elif status == "idle" and (saw_speaking or (time.monotonic() - started) > 1.5):
                        break
                    await self._sleep_or_wake(0.1)
            except asyncio.CancelledError:
                if pb_id:
                    await self._cancel_active_if_owned(rt, pb_id)
                raise
            except Exception as exc:
                log.debug("WoW chat TTS dispatch failed: %s", exc)
            finally:
                with self._lock:
                    self._speaking = False
                    self._active_item = None
                    if self._active_playback_id == pb_id:
                        self._active_playback_id = None

            if self._running and self._queue:
                await self._sleep_or_wake(_INTER_LINE_PAUSE_S)


WOW_CHAT_TTS = WowChatTTS()


async def open_lifecycle() -> None:
    from .live_inbox import LIVE_INBOX

    loop = asyncio.get_running_loop()
    WOW_CHAT_TTS.start(loop)
    LIVE_INBOX.set_chat_callback(WOW_CHAT_TTS.enqueue_chat)
    LIVE_INBOX.set_voice_control_callback(WOW_CHAT_TTS.handle_control)


async def close_lifecycle() -> None:
    from .live_inbox import LIVE_INBOX

    LIVE_INBOX.set_chat_callback(None)
    LIVE_INBOX.set_voice_control_callback(None)
    await WOW_CHAT_TTS.stop()
