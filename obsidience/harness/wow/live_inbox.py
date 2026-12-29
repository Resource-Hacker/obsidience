"""Real-time WoW -> Obsidience telemetry inbox fed by the silent SAPI5 voice bridge.

The ``Obsidience`` WoW addon pushes live chat events and debounced state snapshots
(player, target, party/raid) via ``C_VoiceChat.SpeakText`` on the silent
``Obsidience Telemetry`` SAPI5 voice (``obsidience_sapi_bridge.dll``). The DLL
writes atomic ``.obs`` files into the Proton prefix's
``AppData/Local/ObsidienceWowInbox`` folder, which this watcher drains continuously:

- Updates an in-memory live RP context snapshot so Squancher voice turns need zero
  ``ALT-F12`` clipboard/focus round-trips while live push is active.
- Streams every captured in-game chat message straight into Squancher's Hindsight
  memory bank in real time without waiting for ``/reload`` or logout.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .bridge import wow_config
from .chat_memory import ingest_chat_entries

log = logging.getLogger(__name__)

DEFAULT_INBOX_DIR = Path(
    "/mnt/wow-drive/WoWForeverPrefix/drive_c/users/steamuser/AppData/Local/ObsidienceWowInbox"
)
_POLL_INTERVAL_S = 0.10
_RECENT_CHAT_MAX = 30
_RECENT_LOCAL_CHAT_MAX = 30
_RECENT_PUBLIC_CHAT_MAX = 16
_PER_CHANNEL_BUFFER_MAX = 15
_PER_CHANNEL_CONTEXT_LIMITS: dict[str, int] = {
    "SAY": 8,
    "WHISPER": 6,
    "PARTY": 8,
    "RAID": 8,
    "GUILD": 5,
    "YELL": 4,
    "EMOTE": 4,
    "MONSTER": 4,
    "CHANNEL:1": 4,
    "CHANNEL:2": 4,
}
_DEFAULT_CHANNEL_CONTEXT_LIMIT = 3
_MAX_FILE_BYTES = 131_072
_CHUNK_TTL_S = 30.0
_PERSIST_PATH = Path.home() / ".local" / "state" / "obsidience-wow-inbox" / "snapshot.json"
_PERSIST_MAX_AGE_S = 1800.0
_PERSIST_MIN_INTERVAL_S = 1.0
_PUBLIC_CHAT_CHANNELS = frozenset({"CHANNEL"})
_CHAT_MAX_AGE_S = 900.0
_CHAT_EDITBOX_MAX_AGE_S = 45.0
_ZONE_SCOPED_CHAT_CHANNELS = frozenset({
    "SAY",
    "YELL",
    "EMOTE",
    "TEXT_EMOTE",
    "MONSTER",
    "MONSTER_SAY",
    "MONSTER_YELL",
    "MONSTER_EMOTE",
    "CHANNEL",
    "CHANNEL:1",
    "CHANNEL:2",
    "CHANNEL:3",
})


def _as_quest_id(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        qid = int(raw)
    except (TypeError, ValueError):
        return None
    return qid if qid > 0 else None


def _chat_channel_bucket(entry: dict[str, Any]) -> str:
    """Normalize a WoW chat entry into a dedicated per-channel ring-buffer key."""
    ch = str(entry.get("channel") or "OTHER").strip().upper() or "OTHER"
    if ch == "TEXT_EMOTE":
        return "EMOTE"
    if ch in {"MONSTER_SAY", "MONSTER_YELL", "MONSTER_EMOTE"}:
        return "MONSTER"
    if ch == "CHANNEL":
        idx = entry.get("channelIndex")
        if isinstance(idx, (int, float)) and int(idx) > 0:
            return f"CHANNEL:{int(idx)}"
        cname = str(entry.get("channelName") or "").strip()
        if cname:
            base = cname.split("-", 1)[0].strip().lower()
            if base == "general":
                return "CHANNEL:1"
            if base == "trade":
                return "CHANNEL:2"
            if base:
                return f"CHANNEL:{base}"
        return "CHANNEL:other"
    return ch


def chat_entry_is_fresh(
    entry: Any,
    *,
    current_zone: str = "",
    now: float | None = None,
    max_age_s: float = _CHAT_MAX_AGE_S,
) -> bool:
    """Return True if a WoW chat entry is within ``max_age_s`` and matches ``current_zone`` for zone-scoped channels."""
    if not isinstance(entry, dict):
        return False
    raw_ts = entry.get("ts")
    ts: float | None = None
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) and float(raw_ts) > 0:
        ts = float(raw_ts)
    else:
        raw_iso = entry.get("iso")
        if isinstance(raw_iso, str) and raw_iso.strip():
            try:
                ts = datetime.fromisoformat(raw_iso.strip().replace("Z", "+00:00")).timestamp()
            except ValueError:
                ts = None
    if ts is None:
        return False
    cur_now = time.time() if now is None else float(now)
    if (cur_now - ts) > max_age_s:
        return False
    cur_zone = str(current_zone or "").strip().casefold()
    entry_zone = str(entry.get("zone") or "").strip().casefold()
    if cur_zone and entry_zone and entry_zone != cur_zone:
        raw_ch = str(entry.get("channel") or "").strip().upper()
        bucket = _chat_channel_bucket(entry)
        if raw_ch in _ZONE_SCOPED_CHAT_CHANNELS or bucket in _ZONE_SCOPED_CHAT_CHANNELS:
            return False
    return True
_DEFAULT_ROLEPLAY_SETTINGS: dict[str, Any] = {
    "roleplayActive": True,
    "narrateSelfChat": True,
    "lookingForGuild": False,
    "guildDeclineStyle": "firm",
    "guildNote": "",
    "trackPeople": True,
    "readerChatButton": True,
    "rpStatus": "ic",
    "rpCurrently": "",
    "rpMapScanVisible": True,
}
_VALID_DECLINE_STYLES = frozenset({"firm", "casual", "brief"})
_VALID_RP_STATUSES = frozenset({"ic", "lfc", "ooc"})


def _normalize_roleplay_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
    merged = dict(_DEFAULT_ROLEPLAY_SETTINGS)
    if isinstance(raw, dict):
        if "roleplayActive" in raw and raw["roleplayActive"] is not None:
            merged["roleplayActive"] = bool(raw["roleplayActive"])
        if "narrateSelfChat" in raw and raw["narrateSelfChat"] is not None:
            merged["narrateSelfChat"] = bool(raw["narrateSelfChat"])
        if "lookingForGuild" in raw and raw["lookingForGuild"] is not None:
            merged["lookingForGuild"] = bool(raw["lookingForGuild"])
        style = str(raw.get("guildDeclineStyle") or "").strip().lower()
        if style in _VALID_DECLINE_STYLES:
            merged["guildDeclineStyle"] = style
        if "guildNote" in raw and raw["guildNote"] is not None:
            merged["guildNote"] = " ".join(str(raw["guildNote"]).split()).strip()[:200]
        if "trackPeople" in raw and raw["trackPeople"] is not None:
            merged["trackPeople"] = bool(raw["trackPeople"])
        if "readerChatButton" in raw and raw["readerChatButton"] is not None:
            merged["readerChatButton"] = bool(raw["readerChatButton"])
        rp_status = str(raw.get("rpStatus") or "").strip().lower()
        if rp_status in _VALID_RP_STATUSES:
            merged["rpStatus"] = rp_status
        if "rpCurrently" in raw and raw["rpCurrently"] is not None:
            merged["rpCurrently"] = " ".join(str(raw["rpCurrently"]).split()).strip()[:160]
        if "rpMapScanVisible" in raw and raw["rpMapScanVisible"] is not None:
            merged["rpMapScanVisible"] = bool(raw["rpMapScanVisible"])
    return merged


def sapi_inbox_dir() -> Path:
    raw = str(wow_config().get("sapi_inbox_dir") or "").strip()
    return Path(raw) if raw else DEFAULT_INBOX_DIR


class WowLiveInbox:
    """Thread-safe drained cache of real-time SAPI5 WoW telemetry."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._running = False
        self._latest_player: dict[str, Any] = {}
        self._latest_target: dict[str, Any] = {"exists": False}
        self._latest_pet: dict[str, Any] | None = None
        self._latest_group: dict[str, Any] = {"inRaid": False, "size": 0, "members": []}
        self._latest_quests: list[dict[str, Any]] | None = None
        self._latest_professions: dict[str, Any] = {}
        self._latest_roleplay: dict[str, Any] = {}
        self._latest_reader_open: bool = False
        self._spoken_speaking: bool = False
        self._spoken_speaking_since: float = 0.0
        self._chat_editbox_open: bool = False
        self._chat_editbox_updated_mono: float = 0.0
        self._latest_people: list[dict[str, Any]] = []
        self._latest_nearby_rp: list[dict[str, Any]] = []
        self._latest_self_rp: dict[str, Any] = {}
        self._recent_kills: deque[dict[str, Any]] = deque(maxlen=6)
        self._last_living_enemy: dict[str, Any] | None = None
        self._was_in_combat: bool = False
        self._last_ui_roleplay_active: bool | None = None
        self._recent_chat: deque[dict[str, Any]] = deque(maxlen=_RECENT_CHAT_MAX)
        self._recent_local_chat: deque[dict[str, Any]] = deque(maxlen=_RECENT_LOCAL_CHAT_MAX)
        self._recent_public_chat: deque[dict[str, Any]] = deque(maxlen=_RECENT_PUBLIC_CHAT_MAX)
        self._chat_by_channel: dict[str, deque[dict[str, Any]]] = {}
        self._seen_seqs: set[int] = set()
        self._chunks: dict[str, dict[str, Any]] = {}
        self._last_rx_mono: float = 0.0
        self._last_rx_iso: str | None = None
        self._last_persist_mono: float = 0.0
        self._persist_dirty: bool = False
        self._messages_received: int = 0
        self._chat_pushed: int = 0
        self._state_pushed: int = 0
        self._panel_events: int = 0
        self._voice_control_events: int = 0
        self._tts_finished_events: int = 0
        self._game_events: int = 0
        self._parse_errors: int = 0
        self._native_voice_ready: bool = False
        self._panel_callback: Callable[[dict[str, Any]], Any] | None = None
        self._chat_callback: Callable[[dict[str, Any]], Any] | None = None
        self._extra_chat_callbacks: list[Callable[[dict[str, Any]], Any]] = []
        self._voice_control_callback: Callable[[dict[str, Any]], Any] | None = None
        self._tts_finished_callback: Callable[[dict[str, Any]], Any] | None = None
        self._game_event_callback: Callable[[dict[str, Any]], Any] | None = None
        self._state_callback: Callable[[dict[str, Any]], Any] | None = None
        self._roleplay_active_callback: Callable[[bool], Any] | None = None
        self._combat_start_callback: Callable[[dict[str, Any]], Any] | None = None
        self._spoken_state_callback: Callable[[bool], Any] | None = None

    def set_panel_callback(self, fn: Callable[[dict[str, Any]], Any] | None) -> None:
        """Register an optional callback invoked when a ``kind == 'panel_select'`` frame arrives."""
        with self._lock:
            self._panel_callback = fn

    def set_chat_callback(self, fn: Callable[[dict[str, Any]], Any] | None) -> None:
        """Register the primary callback invoked for each newly arrived live ``kind == 'chat'`` entry."""
        with self._lock:
            self._chat_callback = fn

    def add_chat_callback(self, fn: Callable[[dict[str, Any]], Any]) -> None:
        """Add an auxiliary listener for newly arrived live ``kind == 'chat'`` entries without overwriting primary."""
        with self._lock:
            if fn not in self._extra_chat_callbacks:
                self._extra_chat_callbacks.append(fn)

    def remove_chat_callback(self, fn: Callable[[dict[str, Any]], Any]) -> None:
        """Remove an auxiliary ``kind == 'chat'`` listener."""
        with self._lock:
            self._extra_chat_callbacks = [cb for cb in self._extra_chat_callbacks if cb is not fn]

    def set_voice_control_callback(self, fn: Callable[[dict[str, Any]], Any] | None) -> None:
        """Register an optional callback invoked when a ``kind == 'voice_control'`` frame arrives."""
        with self._lock:
            self._voice_control_callback = fn

    def set_tts_finished_callback(self, fn: Callable[[dict[str, Any]], Any] | None) -> None:
        """Register an optional callback invoked when a ``kind == 'tts_finished'`` frame arrives."""
        with self._lock:
            self._tts_finished_callback = fn

    def set_game_event_callback(self, fn: Callable[[dict[str, Any]], Any] | None) -> None:
        """Register an optional callback invoked when a ``kind == 'game_event'`` frame arrives."""
        with self._lock:
            self._game_event_callback = fn

    def set_state_callback(self, fn: Callable[[dict[str, Any]], Any] | None) -> None:
        """Register an optional callback invoked whenever a fresh ``kind == 'state'`` snapshot arrives."""
        with self._lock:
            self._state_callback = fn

    def set_roleplay_active_callback(self, fn: Callable[[bool], Any] | None) -> None:
        """Register a callback invoked when WoW UI's ``roleplay.roleplayActive`` flips."""
        with self._lock:
            self._roleplay_active_callback = fn

    def set_combat_start_callback(self, fn: Callable[[dict[str, Any]], Any] | None) -> None:
        """Register a callback invoked immediately when WoW pushes a ``combat_start`` frame."""
        with self._lock:
            self._combat_start_callback = fn

    def set_spoken_state_callback(self, fn: Callable[[bool], Any] | None) -> None:
        """Register a callback invoked when WoW's Spoken/SpokenPlayers speaking state flips."""
        with self._lock:
            self._spoken_state_callback = fn

    def spoken_speaking(self, *, max_age_s: float = 180.0) -> bool:
        """Return True when WoW's Spoken addon is actively voicing a line."""
        with self._lock:
            if not self._spoken_speaking:
                return False
            if max_age_s > 0 and self._spoken_speaking_since > 0.0:
                if (time.monotonic() - self._spoken_speaking_since) > max_age_s:
                    self._spoken_speaking = False
                    return False
            return True

    def chat_editbox_open(self, *, max_age_s: float = _CHAT_EDITBOX_MAX_AGE_S) -> bool:
        """Return True when WoW recently reported a chat EditBox has focus."""
        with self._lock:
            if not self._chat_editbox_open:
                return False
            if max_age_s > 0 and self._chat_editbox_updated_mono > 0.0:
                if (time.monotonic() - self._chat_editbox_updated_mono) > max_age_s:
                    self._chat_editbox_open = False
                    self._chat_editbox_updated_mono = 0.0
                    return False
            return True

    def in_combat(self, *, max_age_s: float = 120.0) -> bool:
        """Return True when fresh WoW telemetry reports the player is in combat."""
        with self._lock:
            if self._last_rx_mono <= 0.0:
                return False
            if max_age_s > 0 and (time.monotonic() - self._last_rx_mono) > max_age_s:
                return False
            return bool(self._latest_player.get("inCombat"))

    def has_active_waypoint(self, *, max_age_s: float = 300.0) -> bool:
        """Return True when fresh WoW telemetry reports an active user waypoint."""
        with self._lock:
            if self._last_rx_mono <= 0.0:
                return False
            if max_age_s > 0 and (time.monotonic() - self._last_rx_mono) > max_age_s:
                return False
            return bool(
                self._latest_player.get("hasWaypoint")
                or isinstance(self._latest_player.get("waypoint"), dict)
            )

    def native_voice_ready(self) -> bool:
        """Return True when WoW reported the native in-game SAPI5 voice is available."""
        with self._lock:
            return self._native_voice_ready

    def reader_open(self, max_age_s: float = 300.0) -> bool:
        """Return True when WoW recently reported the in-game Knowledge Reader is open."""
        with self._lock:
            if self._last_rx_mono <= 0.0:
                return False
            if max_age_s > 0 and (time.monotonic() - self._last_rx_mono) > max_age_s:
                return False
            return bool(self._latest_reader_open)

    def roleplay_settings(self) -> dict[str, Any]:
        """Return normalized live Roleplay Settings merged with safe defaults."""
        with self._lock:
            return _normalize_roleplay_settings(self._latest_roleplay)

    def people_talked_to(self, limit: int = 12, *, max_age_s: float = 300.0) -> list[dict[str, Any]]:
        """Return recently talked-to WoW players pushed from ``SquanchOn``."""
        with self._lock:
            if self._last_rx_mono <= 0.0:
                return []
            if max_age_s > 0 and (time.monotonic() - self._last_rx_mono) > max_age_s:
                return []
            bound = max(0, int(limit))
            return [dict(item) for item in self._latest_people[:bound]]

    def nearby_roleplayers(self, limit: int = 8, *, max_age_s: float = 300.0) -> list[dict[str, Any]]:
        """Return recently observed nearby MSP/TRP3 roleplayers pushed from ``SquanchOn``."""
        with self._lock:
            if self._last_rx_mono <= 0.0:
                return []
            if max_age_s > 0 and (time.monotonic() - self._last_rx_mono) > max_age_s:
                return []
            bound = max(0, int(limit))
            return [dict(item) for item in self._latest_nearby_rp[:bound]]

    def event_loop(self) -> asyncio.AbstractEventLoop | None:
        return self._loop

    def inbox_path(self) -> Path:
        return sapi_inbox_dir()

    def status(self) -> dict[str, Any]:
        with self._lock:
            now_mono = time.monotonic()
            age_s = round(now_mono - self._last_rx_mono, 1) if self._last_rx_mono > 0 else None
            has_waypoint = bool(
                self._last_rx_mono > 0.0
                and (now_mono - self._last_rx_mono) <= 300.0
                and (
                    self._latest_player.get("hasWaypoint")
                    or isinstance(self._latest_player.get("waypoint"), dict)
                )
            )
            return {
                "inbox_dir": str(self.inbox_path()),
                "inbox_exists": self.inbox_path().is_dir(),
                "watcher_running": self._running,
                "native_voice_ready": self._native_voice_ready,
                "messages_received": self._messages_received,
                "chat_pushed": self._chat_pushed,
                "state_pushed": self._state_pushed,
                "panel_events": self._panel_events,
                "voice_control_events": self._voice_control_events,
                "tts_finished_events": self._tts_finished_events,
                "game_events": self._game_events,
                "parse_errors": self._parse_errors,
                "last_received_at": self._last_rx_iso,
                "age_seconds": age_s,
                "recent_chat_buffered": len(self._recent_chat),
                "has_live_player": bool(self._latest_player),
                "has_waypoint": has_waypoint,
                "reader_open": bool(self._latest_reader_open),
                "spoken_speaking": bool(self._spoken_speaking),
                "chat_editbox_open": bool(
                    self._chat_editbox_open
                    and (
                        self._chat_editbox_updated_mono <= 0.0
                        or (now_mono - self._chat_editbox_updated_mono) <= _CHAT_EDITBOX_MAX_AGE_S
                    )
                ),
                "roleplay": _normalize_roleplay_settings(self._latest_roleplay),
            }

    def _per_channel_chat_locked(self) -> dict[str, list[dict[str, Any]]]:
        """Return the last X rows of each active chat channel independently."""
        out: dict[str, list[dict[str, Any]]] = {}
        for bucket, buf in self._chat_by_channel.items():
            if not buf:
                continue
            lim = _PER_CHANNEL_CONTEXT_LIMITS.get(bucket, _DEFAULT_CHANNEL_CONTEXT_LIMIT)
            out[bucket] = [dict(e) for e in list(buf)[-lim:]]
        return out

    def _merged_recent_chat_locked(self) -> list[dict[str, Any]]:
        """Merge all per-channel context slices chronologically (deduped by seq)."""
        merged: list[dict[str, Any]] = []
        seen_keys: set[tuple[Any, ...]] = set()
        for entries in self._per_channel_chat_locked().values():
            for item in entries:
                seq = item.get("seq")
                key = ("seq", seq) if isinstance(seq, int) and seq > 0 else (
                    "txt",
                    item.get("ts"),
                    item.get("channel"),
                    item.get("sender"),
                    item.get("text"),
                )
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                merged.append(dict(item))
        merged.sort(key=lambda e: (int(e.get("seq") or 0), float(e.get("ts") or 0)))
        return merged

    def _build_context_locked(self, iso: str | None) -> dict[str, Any]:
        by_channel = self._per_channel_chat_locked()
        ctx: dict[str, Any] = {
            "schema": "obsidience.live-context.v1",
            "source": "sapi_push",
            "iso": iso,
            "player": dict(self._latest_player),
            "target": dict(self._latest_target),
            "group": {
                "inRaid": bool(self._latest_group.get("inRaid")),
                "size": int(self._latest_group.get("size") or 0),
                "members": list(self._latest_group.get("members") or []),
            },
            "recentChatByChannel": by_channel,
            "recentLocalChat": [dict(e) for e in list(self._recent_local_chat)[-16:]],
            "recentChat": self._merged_recent_chat_locked(),
            "roleplay": _normalize_roleplay_settings(self._latest_roleplay),
            "readerOpen": bool(self._latest_reader_open),
            "spokenSpeaking": bool(self._spoken_speaking),
        }
        if isinstance(self._latest_pet, dict):
            ctx["pet"] = dict(self._latest_pet)
        if self._latest_quests is not None:
            ctx["quests"] = [dict(q) for q in self._latest_quests]
        if self._latest_professions:
            ctx["professions"] = {
                "primary": [dict(p) for p in (self._latest_professions.get("primary") or []) if isinstance(p, dict)],
                "secondary": [dict(p) for p in (self._latest_professions.get("secondary") or []) if isinstance(p, dict)],
            }
        if self._latest_people:
            ctx["peopleTalkedTo"] = [dict(p) for p in self._latest_people[:12]]
        if self._latest_nearby_rp:
            ctx["nearbyRoleplayers"] = [dict(p) for p in self._latest_nearby_rp[:12]]
        if self._latest_self_rp:
            ctx["selfRp"] = dict(self._latest_self_rp)
        now_m = time.monotonic()
        kills_out: list[dict[str, Any]] = []
        for k in reversed(self._recent_kills):
            age = now_m - float(k.get("mono") or 0.0)
            if age <= 300.0:
                kills_out.append({
                    "name": k.get("name"),
                    "level": k.get("level"),
                    "creatureType": k.get("creatureType"),
                    "zone": k.get("zone"),
                    "ageSeconds": round(age, 1),
                })
                if len(kills_out) >= 4:
                    break
        if kills_out:
            ctx["recentKills"] = kills_out
        return ctx

    def _ingest_companion_meta_locked(self, ctx: dict[str, Any]) -> bool | None:
        if "readerOpen" in ctx:
            self._latest_reader_open = bool(ctx.get("readerOpen"))
        if isinstance(ctx.get("peopleTalkedTo"), list):
            self._latest_people = [dict(p) for p in ctx["peopleTalkedTo"] if isinstance(p, dict) and p.get("name")][:24]
        if isinstance(ctx.get("nearbyRoleplayers"), list):
            self._latest_nearby_rp = [
                dict(p)
                for p in ctx["nearbyRoleplayers"]
                if isinstance(p, dict) and (p.get("name") or p.get("rpName") or p.get("shortName") or p.get("fullName"))
            ][:12]
        if isinstance(ctx.get("selfRp"), dict):
            self._latest_self_rp = dict(ctx["selfRp"])
        rp = ctx.get("roleplay")
        if isinstance(rp, dict):
            self._latest_roleplay = dict(rp)
            if "roleplayActive" in rp and isinstance(rp.get("roleplayActive"), bool):
                ui_active = bool(rp["roleplayActive"])
                if self._last_ui_roleplay_active is None:
                    self._last_ui_roleplay_active = ui_active
                elif ui_active != self._last_ui_roleplay_active:
                    self._last_ui_roleplay_active = ui_active
                    return ui_active
        return None

    def fresh_context(self, *, max_age_s: float = 120.0) -> dict[str, Any] | None:
        """Return the live SAPI-pushed RP context if recently updated, else None."""
        with self._lock:
            if self._last_rx_mono <= 0.0 or not self._latest_player:
                return None
            if (time.monotonic() - self._last_rx_mono) > max_age_s:
                return None
            return self._build_context_locked(self._last_rx_iso)

    def _consume_payload_text(self, raw_text: str) -> list[dict[str, Any]]:
        """Parse one ``OBSTEL:...`` frame; return any newly arrived chat entries."""
        text = raw_text.lstrip()
        if not text.startswith("OBSTEL:"):
            return []
        body = text[7:]

        # Optional chunk header: OBSTEL:<id>:<part>/<parts>:<data>
        if not body.startswith("{"):
            parts = body.split(":", 2)
            if len(parts) == 3 and "/" in parts[1] and not parts[1].startswith("{"):
                msg_id, frac, chunk = parts
                try:
                    idx_s, total_s = frac.split("/", 1)
                    idx, total = int(idx_s), int(total_s)
                except ValueError:
                    with self._lock:
                        self._parse_errors += 1
                    return []
                if total < 1 or total > 16 or idx < 1 or idx > total:
                    return []
                now = time.monotonic()
                with self._lock:
                    for k in [k for k, v in self._chunks.items() if now - v["ts"] > _CHUNK_TTL_S]:
                        del self._chunks[k]
                    slot = self._chunks.setdefault(msg_id, {"total": total, "parts": {}, "ts": now})
                    slot["parts"][idx] = chunk
                    if len(slot["parts"]) < total:
                        return []
                    body = "".join(slot["parts"][i] for i in range(1, total + 1))
                    del self._chunks[msg_id]
            else:
                # Support OBSTEL:1:{...} versioned single-frame prefix.
                colon = body.find("{")
                if colon < 0:
                    with self._lock:
                        self._parse_errors += 1
                    return []
                body = body[colon:]

        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            with self._lock:
                self._parse_errors += 1
            return []
        if not isinstance(data, dict):
            return []

        now_mono = time.monotonic()
        now_iso = datetime.now(UTC).isoformat()
        new_chat: list[dict[str, Any]] = []
        live_chat_entries: list[dict[str, Any]] = []
        chat_cbs: list[Callable[[dict[str, Any]], Any]] = []
        panel_event: dict[str, Any] | None = None
        panel_cb: Callable[[dict[str, Any]], Any] | None = None
        voice_control_event: dict[str, Any] | None = None
        voice_control_cb: Callable[[dict[str, Any]], Any] | None = None
        tts_finished_event: dict[str, Any] | None = None
        tts_finished_cb: Callable[[dict[str, Any]], Any] | None = None
        game_event: dict[str, Any] | None = None
        game_event_cb: Callable[[dict[str, Any]], Any] | None = None
        state_snapshot: dict[str, Any] | None = None
        state_cb: Callable[[dict[str, Any]], Any] | None = None
        roleplay_flipped: bool | None = None
        roleplay_cb: Callable[[bool], Any] | None = None
        combat_start_event: dict[str, Any] | None = None
        combat_start_cb: Callable[[dict[str, Any]], Any] | None = None
        spoken_flipped: bool | None = None
        spoken_cb: Callable[[bool], Any] | None = None
        friend_added_event: dict[str, Any] | None = None
        kind = str(data.get("kind") or "").strip().lower()

        with self._lock:
            self._messages_received += 1
            self._last_rx_mono = now_mono
            self._last_rx_iso = now_iso

            if kind == "state":
                ctx = data.get("context") if isinstance(data.get("context"), dict) else data
                if "nativeVoiceReady" in data:
                    self._native_voice_ready = bool(data.get("nativeVoiceReady"))
                elif isinstance(ctx, dict) and "nativeVoiceReady" in ctx:
                    self._native_voice_ready = bool(ctx.get("nativeVoiceReady"))
                prev_tgt = self._latest_target
                if isinstance(ctx.get("player"), dict) and ctx["player"]:
                    self._latest_player = dict(ctx["player"])
                if isinstance(ctx.get("target"), dict):
                    self._latest_target = dict(ctx["target"])
                if "pet" in ctx:
                    self._latest_pet = dict(ctx["pet"]) if isinstance(ctx.get("pet"), dict) else None
                if isinstance(ctx.get("quests"), list):
                    self._latest_quests = [dict(q) for q in ctx["quests"] if isinstance(q, dict)][:30]
                if isinstance(ctx.get("professions"), dict) and (
                    ctx["professions"].get("primary") or ctx["professions"].get("secondary")
                ):
                    self._latest_professions = dict(ctx["professions"])
                # Track recent kills from enemy target death or combat end after targeting a living enemy.
                cur_tgt = self._latest_target if isinstance(self._latest_target, dict) else {}
                cur_pl = self._latest_player if isinstance(self._latest_player, dict) else {}
                cur_combat = bool(cur_pl.get("inCombat"))
                cur_zone = str(cur_pl.get("zone") or "")
                def _record_kill(t_rec: dict[str, Any]) -> None:
                    nm = str(t_rec.get("name") or "").strip()
                    if not nm:
                        return
                    if self._recent_kills:
                        last_k = self._recent_kills[-1]
                        if last_k.get("name") == nm and (now_mono - float(last_k.get("mono") or 0.0)) < 5.0:
                            return
                    self._recent_kills.append({
                        "name": nm,
                        "level": t_rec.get("level"),
                        "creatureType": t_rec.get("creatureType") or t_rec.get("class") or "",
                        "zone": cur_zone,
                        "mono": now_mono,
                    })
                if cur_tgt.get("exists") and cur_tgt.get("isEnemy") and cur_tgt.get("name"):
                    if cur_tgt.get("isDead"):
                        if not (isinstance(prev_tgt, dict) and prev_tgt.get("name") == cur_tgt.get("name") and prev_tgt.get("isDead")):
                            _record_kill(cur_tgt)
                        self._last_living_enemy = None
                    else:
                        self._last_living_enemy = {
                            "name": cur_tgt.get("name"),
                            "level": cur_tgt.get("level"),
                            "creatureType": cur_tgt.get("creatureType") or cur_tgt.get("class") or "",
                            "mono": now_mono,
                        }
                if self._was_in_combat and not cur_combat and self._last_living_enemy is not None:
                    if (now_mono - float(self._last_living_enemy.get("mono") or 0.0)) <= 15.0:
                        _record_kill(self._last_living_enemy)
                    self._last_living_enemy = None
                self._was_in_combat = cur_combat
                if isinstance(ctx.get("group"), dict):
                    self._latest_group = dict(ctx["group"])
                if isinstance(ctx.get("recentChat"), list):
                    for entry in ctx["recentChat"]:
                        if self._record_chat_locked(entry):
                            new_chat.append(entry)
                if isinstance(ctx, dict):
                    if "spokenSpeaking" in ctx:
                        new_sp = bool(ctx.get("spokenSpeaking"))
                        if new_sp != self._spoken_speaking:
                            self._spoken_speaking = new_sp
                            self._spoken_speaking_since = now_mono if new_sp else 0.0
                            spoken_flipped = new_sp
                            spoken_cb = self._spoken_state_callback
                        elif new_sp:
                            self._spoken_speaking_since = now_mono
                    roleplay_flipped = self._ingest_companion_meta_locked(ctx)
                    if roleplay_flipped is not None:
                        roleplay_cb = self._roleplay_active_callback
                self._state_pushed += 1
                if self._state_callback is not None and self._latest_player:
                    state_snapshot = self._build_context_locked(now_iso)
                    state_cb = self._state_callback
            elif kind == "chat":
                if isinstance(data.get("player"), dict) and data["player"]:
                    self._latest_player = dict(data["player"])
                entry = data.get("entry")
                if isinstance(entry, dict) and self._record_chat_locked(entry):
                    entry_copy = dict(entry)
                    new_chat.append(entry_copy)
                    live_chat_entries.append(entry_copy)
                    chat_cbs = [
                        cb
                        for cb in (self._chat_callback, *self._extra_chat_callbacks)
                        if cb is not None
                    ]
                self._chat_pushed += 1
            elif kind == "game_event":
                self._game_events += 1
                ev_name = str(data.get("event") or "").strip().lower()
                if ev_name in {"quest_turned_in", "quest_removed", "quest_abandoned"} and self._latest_quests is not None:
                    qid = _as_quest_id(data.get("questId"))
                    if qid is not None:
                        before_len = len(self._latest_quests)
                        self._latest_quests = [
                            q for q in self._latest_quests
                            if not (isinstance(q, dict) and _as_quest_id(q.get("questId")) == qid)
                        ]
                        if len(self._latest_quests) != before_len:
                            self._persist_dirty = True
                game_event = dict(data)
                game_event_cb = self._game_event_callback
            elif kind == "panel_select":
                self._panel_events += 1
                panel_event = dict(data)
                panel_cb = self._panel_callback
            elif kind == "voice_control":
                self._voice_control_events += 1
                voice_control_event = dict(data)
                voice_control_cb = self._voice_control_callback
            elif kind == "tts_finished":
                self._tts_finished_events += 1
                tts_finished_event = dict(data)
                tts_finished_cb = self._tts_finished_callback
            elif kind == "combat_start":
                self._latest_player["inCombat"] = True
                combat_start_event = dict(data)
                combat_start_cb = self._combat_start_callback
            elif kind == "spoken_state":
                new_sp = bool(data.get("speaking"))
                if new_sp != self._spoken_speaking:
                    self._spoken_speaking = new_sp
                    self._spoken_speaking_since = now_mono if new_sp else 0.0
                    spoken_flipped = new_sp
                    spoken_cb = self._spoken_state_callback
                elif new_sp:
                    self._spoken_speaking_since = now_mono
            elif kind == "editbox_state":
                is_open = bool(data.get("open"))
                self._chat_editbox_open = is_open
                self._chat_editbox_updated_mono = now_mono if is_open else 0.0
            elif kind == "friend_added":
                friend_added_event = dict(data)
            elif isinstance(data.get("player"), dict):
                # Direct live-context.v1 payload without wrapper.
                if "nativeVoiceReady" in data:
                    self._native_voice_ready = bool(data.get("nativeVoiceReady"))
                self._latest_player = dict(data["player"])
                if isinstance(data.get("target"), dict):
                    self._latest_target = dict(data["target"])
                if "pet" in data:
                    self._latest_pet = dict(data["pet"]) if isinstance(data.get("pet"), dict) else None
                if isinstance(data.get("quests"), list):
                    self._latest_quests = [dict(q) for q in data["quests"] if isinstance(q, dict)][:30]
                if isinstance(data.get("professions"), dict) and (
                    data["professions"].get("primary") or data["professions"].get("secondary")
                ):
                    self._latest_professions = dict(data["professions"])
                if isinstance(data.get("group"), dict):
                    self._latest_group = dict(data["group"])
                if isinstance(data.get("recentChat"), list):
                    for entry in data["recentChat"]:
                        if self._record_chat_locked(entry):
                            new_chat.append(entry)
                roleplay_flipped = self._ingest_companion_meta_locked(data)
                if roleplay_flipped is not None:
                    roleplay_cb = self._roleplay_active_callback
                self._state_pushed += 1
                if self._state_callback is not None and self._latest_player:
                    state_snapshot = self._build_context_locked(now_iso)
                    state_cb = self._state_callback

        if roleplay_flipped is not None and roleplay_cb is not None:
            try:
                roleplay_cb(roleplay_flipped)
            except Exception as exc:
                log.warning("Live WoW roleplayActive callback failed: %s", exc)

        if state_snapshot is not None and state_cb is not None:
            try:
                state_cb(state_snapshot)
            except Exception as exc:
                log.warning("Live WoW state callback failed: %s", exc)

        if game_event is not None and game_event_cb is not None:
            try:
                game_event_cb(game_event)
            except Exception as exc:
                log.warning("Live WoW game_event callback failed: %s", exc)

        if panel_event is not None and panel_cb is not None:
            try:
                panel_cb(panel_event)
            except Exception as exc:
                log.warning("Live WoW panel_select callback failed: %s", exc)

        if voice_control_event is not None and voice_control_cb is not None:
            try:
                voice_control_cb(voice_control_event)
            except Exception as exc:
                log.warning("Live WoW voice_control callback failed: %s", exc)

        if tts_finished_event is not None and tts_finished_cb is not None:
            try:
                tts_finished_cb(tts_finished_event)
            except Exception as exc:
                log.warning("Live WoW tts_finished callback failed: %s", exc)

        if combat_start_event is not None and combat_start_cb is not None:
            try:
                combat_start_cb(combat_start_event)
            except Exception as exc:
                log.warning("Live WoW combat_start callback failed: %s", exc)

        if spoken_flipped is not None and spoken_cb is not None:
            try:
                spoken_cb(spoken_flipped)
            except Exception as exc:
                log.warning("Live WoW spoken_state callback failed: %s", exc)

        if friend_added_event is not None:
            try:
                from .chat_memory import retain_friend_added
                retain_friend_added(friend_added_event)
            except Exception as exc:
                log.warning("Live WoW friend_added Hindsight retain failed: %s", exc)

        if live_chat_entries and chat_cbs:
            for entry_copy in live_chat_entries:
                for cb in chat_cbs:
                    try:
                        cb(entry_copy)
                    except Exception as exc:
                        log.warning("Live WoW chat callback failed: %s", exc)

        return new_chat

    def _record_chat_locked(self, entry: Any) -> bool:
        if not isinstance(entry, dict) or not entry.get("text"):
            return False
        seq = entry.get("seq")
        if isinstance(seq, int) and seq > 0:
            if seq in self._seen_seqs:
                return False
            self._seen_seqs.add(seq)
            if len(self._seen_seqs) > 512:
                oldest = sorted(self._seen_seqs)[:-256]
                self._seen_seqs.difference_update(oldest)
        item = dict(entry)
        self._recent_chat.append(item)
        chan = str(item.get("channel") or "").strip().upper()
        if chan in _PUBLIC_CHAT_CHANNELS:
            self._recent_public_chat.append(item)
        else:
            self._recent_local_chat.append(item)
        bucket = _chat_channel_bucket(item)
        ch_buf = self._chat_by_channel.get(bucket)
        if ch_buf is None:
            ch_buf = deque(maxlen=_PER_CHANNEL_BUFFER_MAX)
            self._chat_by_channel[bucket] = ch_buf
        ch_buf.append(item)
        self._persist_dirty = True
        return True

    def _save_persisted_state(self, *, force: bool = False) -> None:
        now_m = time.monotonic()
        with self._lock:
            if not self._latest_player and not self._chat_by_channel:
                return
            if not force and not self._persist_dirty and (now_m - self._last_persist_mono) < _PERSIST_MIN_INTERVAL_S:
                return
            if not force and (now_m - self._last_persist_mono) < _PERSIST_MIN_INTERVAL_S:
                return
            payload: dict[str, Any] = {
                "saved_at_epoch": time.time(),
                "last_rx_iso": self._last_rx_iso,
                "native_voice_ready": self._native_voice_ready,
                "player": dict(self._latest_player),
                "target": dict(self._latest_target),
                "pet": dict(self._latest_pet) if isinstance(self._latest_pet, dict) else None,
                "group": dict(self._latest_group),
                "quests": [dict(q) for q in self._latest_quests] if self._latest_quests is not None else None,
                "professions": dict(self._latest_professions),
                "roleplay": dict(self._latest_roleplay),
                "reader_open": self._latest_reader_open,
                "people": [dict(p) for p in self._latest_people[:24]],
                "nearby_roleplayers": [dict(p) for p in self._latest_nearby_rp[:12]],
                "self_rp": dict(self._latest_self_rp),
                "chat_by_channel": {
                    b: [dict(e) for e in buf]
                    for b, buf in self._chat_by_channel.items()
                    if buf
                },
            }
            self._last_persist_mono = now_m
            self._persist_dirty = False
        try:
            _PERSIST_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = _PERSIST_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, _PERSIST_PATH)
        except OSError:
            pass

    def _load_persisted_state(self) -> bool:
        """Restore recent live chat and player state across harness restarts."""
        if not _PERSIST_PATH.is_file():
            return False
        try:
            data = json.loads(_PERSIST_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(data, dict):
            return False
        saved_at = float(data.get("saved_at_epoch") or 0.0)
        age_s = max(0.0, time.time() - saved_at)
        if saved_at <= 0.0 or age_s > _PERSIST_MAX_AGE_S:
            return False
        with self._lock:
            if self._last_rx_mono > 0.0:
                return False
            if isinstance(data.get("player"), dict) and data["player"]:
                self._latest_player = dict(data["player"])
                self._last_rx_mono = max(0.1, time.monotonic() - min(age_s, 30.0))
                self._last_rx_iso = str(data.get("last_rx_iso") or "") or None
            if isinstance(data.get("target"), dict):
                self._latest_target = dict(data["target"])
            if isinstance(data.get("pet"), dict):
                self._latest_pet = dict(data["pet"])
            if isinstance(data.get("group"), dict):
                self._latest_group = dict(data["group"])
            if isinstance(data.get("quests"), list):
                self._latest_quests = [dict(q) for q in data["quests"] if isinstance(q, dict)][:30]
            if isinstance(data.get("professions"), dict):
                self._latest_professions = dict(data["professions"])
            if isinstance(data.get("roleplay"), dict):
                self._latest_roleplay = dict(data["roleplay"])
            if "reader_open" in data:
                self._latest_reader_open = bool(data.get("reader_open"))
            if "native_voice_ready" in data:
                self._native_voice_ready = bool(data.get("native_voice_ready"))
            if isinstance(data.get("people"), list):
                self._latest_people = [dict(p) for p in data["people"] if isinstance(p, dict) and p.get("name")][:24]
            raw_nearby_rp = (
                data.get("nearby_roleplayers")
                if isinstance(data.get("nearby_roleplayers"), list)
                else data.get("nearbyRoleplayers")
            )
            if isinstance(raw_nearby_rp, list):
                self._latest_nearby_rp = [
                    dict(p)
                    for p in raw_nearby_rp
                    if isinstance(p, dict) and (p.get("name") or p.get("rpName") or p.get("shortName") or p.get("fullName"))
                ][:12]
            raw_self_rp = (
                data.get("self_rp")
                if isinstance(data.get("self_rp"), dict)
                else data.get("selfRp")
            )
            if isinstance(raw_self_rp, dict):
                self._latest_self_rp = dict(raw_self_rp)
            restored_entries: list[dict[str, Any]] = []
            by_chan = data.get("chat_by_channel")
            if isinstance(by_chan, dict):
                for entries in by_chan.values():
                    if isinstance(entries, list):
                        restored_entries.extend(e for e in entries if isinstance(e, dict))
            else:
                for bucket_key in ("recent_local_chat", "recent_public_chat"):
                    entries = data.get(bucket_key)
                    if isinstance(entries, list):
                        restored_entries.extend(e for e in entries if isinstance(e, dict))
            restored_entries.sort(key=lambda e: (int(e.get("seq") or 0), float(e.get("ts") or 0)))
            for e in restored_entries:
                self._record_chat_locked(e)
            self._persist_dirty = False
        return True

    def drain_now(self) -> dict[str, Any]:
        """Synchronously drain all pending ``.obs`` telemetry files and retain new chat."""
        inbox = self.inbox_path()
        if not inbox.is_dir():
            return {"drained": 0, "chat_ingested": 0}

        files: list[Path] = []
        try:
            with os.scandir(inbox) as it:
                for entry in it:
                    if entry.is_file() and entry.name.endswith(".obs"):
                        files.append(Path(entry.path))
        except OSError:
            return {"drained": 0, "chat_ingested": 0}

        if not files:
            return {"drained": 0, "chat_ingested": 0}

        files.sort(key=lambda p: p.name)
        drained = 0
        pending_chat: list[dict[str, Any]] = []
        for path in files:
            try:
                size = path.stat().st_size
                if size <= 0 or size > _MAX_FILE_BYTES:
                    path.unlink(missing_ok=True)
                    continue
                raw = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            drained += 1
            pending_chat.extend(self._consume_payload_text(raw))

        ingested_count = 0
        if pending_chat:
            with self._lock:
                realm = str(self._latest_player.get("realm") or "forever")
                zone = str(self._latest_player.get("zone") or "")
            try:
                res = ingest_chat_entries(pending_chat, realm=realm, default_zone=zone)
                ingested_count = int(res.get("ingested") or 0)
            except Exception as exc:
                log.warning("Live WoW chat Hindsight ingest failed: %s", exc)

        if drained > 0:
            with self._lock:
                self._persist_dirty = True
            self._save_persisted_state(force=False)

        return {"drained": drained, "chat_ingested": ingested_count}

    async def _watch_loop(self) -> None:
        while self._running:
            try:
                await asyncio.to_thread(self.drain_now)
            except Exception as exc:
                log.debug("WoW live inbox poll error: %s", exc)
            await asyncio.sleep(_POLL_INTERVAL_S)

    async def open_lifecycle(self) -> None:
        if self._running:
            return
        self._load_persisted_state()
        self._loop = asyncio.get_running_loop()
        self._running = True
        self._task = asyncio.create_task(self._watch_loop(), name="obsidience-wow-sapi-inbox")

    async def close_lifecycle(self) -> None:
        self._save_persisted_state(force=True)
        self._running = False
        self._loop = None
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


LIVE_INBOX = WowLiveInbox()


async def open_lifecycle() -> None:
    await LIVE_INBOX.open_lifecycle()


async def close_lifecycle() -> None:
    await LIVE_INBOX.close_lifecycle()
