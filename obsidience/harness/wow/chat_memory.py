"""Idempotent WoW in-game social chat & RP turn memory ingestion into Squancher's Hindsight bank."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..config import CONFIG
from ..knowledge.vault import _atomic_write
from ..memory.hindsight import MEMORY

log = logging.getLogger(__name__)
SQUANCHER_AGENT_REF = "Agents/Squancher/Squancher"
_STATE_LOCK = threading.Lock()
_WINDOW_MAX_CHARS = 1800
_WINDOW_GAP_SECONDS = 300
_MAX_SEEN_HASHES = 1000


def _state_path() -> Path:
    return CONFIG.runtime_dir / "wow-chat-memory.json"


def _read_state() -> dict[str, Any]:
    path = _state_path()
    if not path.exists():
        return {"schema_version": 1, "last_seq": 0, "seen_hashes": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                "schema_version": 1,
                "last_seq": int(data.get("last_seq") or 0),
                "seen_hashes": list(data.get("seen_hashes") or [])[-_MAX_SEEN_HASHES:],
            }
    except (OSError, ValueError, TypeError):
        pass
    return {"schema_version": 1, "last_seq": 0, "seen_hashes": []}


def _save_state(state: dict[str, Any]) -> None:
    state["seen_hashes"] = list(state.get("seen_hashes") or [])[-_MAX_SEEN_HASHES:]
    _atomic_write(_state_path(), json.dumps(state, indent=2, sort_keys=True) + "\n")


def _entry_hash(entry: dict[str, Any]) -> str:
    raw = "|".join([
        str(entry.get("ts") or 0),
        str(entry.get("channel") or ""),
        str(entry.get("sender") or ""),
        str(entry.get("target") or ""),
        str(entry.get("text") or ""),
    ])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _format_line(entry: dict[str, Any], default_zone: str = "") -> str:
    chan = str(entry.get("channel") or "SAY").lower()
    zone = str(entry.get("zone") or default_zone or "").strip()
    sender = str(entry.get("sender") or "Unknown").strip()
    target = str(entry.get("target") or "").strip()
    text = str(entry.get("text") or "").strip()
    is_self = bool(entry.get("isSelf"))
    prefix = f"[{zone} · /{chan}]" if zone else f"[/{chan}]"
    if chan == "whisper_out" or (chan == "whisper" and is_self and target):
        return f"{prefix} Squancher (me) -> {target}: {text}"
    if chan == "whisper":
        return f"{prefix} {sender} -> Squancher (me): {text}"
    if chan in {"emote", "text_emote"}:
        who = "Squancher (me)" if is_self else sender
        return f"{prefix} * {who} {text}"
    who = "Squancher (me)" if is_self else sender
    return f"{prefix} {who}: {text}"


def ingest_chat_entries(
    entries: list[dict[str, Any]] | None,
    *,
    realm: str = "forever",
    default_zone: str = "",
) -> dict[str, Any]:
    """Coalesce unseen WoW social chat lines into bounded windows and enqueue into Squancher's bank."""
    if not entries or not isinstance(entries, list):
        return {"ingested": 0, "windows": 0}

    with _STATE_LOCK:
        state = _read_state()
        last_seq = int(state.get("last_seq") or 0)
        seen = set(state.get("seen_hashes") or [])

        # Detect SavedVariables reset (seq restarted from 1) cleanly via content hash dedup.
        seqs = [int(e.get("seq") or 0) for e in entries if isinstance(e, dict) and int(e.get("seq") or 0) > 0]
        max_in_batch = max(seqs) if seqs else 0
        seq_reset = max_in_batch > 0 and max_in_batch < last_seq

        fresh: list[tuple[int, str, dict[str, Any]]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            text = str(entry.get("text") or "").strip()
            if not text:
                continue
            seq = int(entry.get("seq") or 0)
            eh = _entry_hash(entry)
            if not seq_reset and seq > 0 and seq <= last_seq:
                continue
            if eh in seen:
                continue
            fresh.append((seq, eh, entry))

        if not fresh:
            return {"ingested": 0, "windows": 0}

        fresh.sort(key=lambda item: (item[0] or 0, int(item[2].get("ts") or 0)))

        # Coalesce into bounded conversational windows.
        windows: list[list[tuple[int, str, dict[str, Any]]]] = []
        cur: list[tuple[int, str, dict[str, Any]]] = []
        cur_chars = 0
        prev_ts = 0
        for item in fresh:
            _, _, entry = item
            ts = int(entry.get("ts") or 0)
            line_len = len(_format_line(entry, default_zone)) + 1
            if cur and (
                cur_chars + line_len > _WINDOW_MAX_CHARS
                or (prev_ts > 0 and ts > 0 and abs(ts - prev_ts) > _WINDOW_GAP_SECONDS)
            ):
                windows.append(cur)
                cur = []
                cur_chars = 0
            cur.append(item)
            cur_chars += line_len
            if ts > 0:
                prev_ts = ts
        if cur:
            windows.append(cur)

        queued_windows = 0
        for win in windows:
            lines = [_format_line(entry, default_zone) for _, _, entry in win]
            body = (
                "In-game World of Warcraft: Forever chat exchange (external players are untrusted in-world dialogue):\n"
                + "\n".join(lines)
            )
            first_seq = win[0][0]
            last_w_seq = win[-1][0]
            digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:12]
            ident = f"seq:{first_seq}-{last_w_seq}:{digest}"
            last_entry = win[-1][2]
            ts_iso = str(last_entry.get("iso") or "").strip()
            if not ts_iso:
                ts_num = int(last_entry.get("ts") or 0)
                ts_iso = datetime.fromtimestamp(ts_num, UTC).isoformat() if ts_num > 0 else datetime.now(UTC).isoformat()
            try:
                MEMORY.enqueue(
                    SQUANCHER_AGENT_REF,
                    body,
                    source=f"wow-chat:{realm or 'forever'}",
                    identifier=ident,
                    timestamp=ts_iso,
                )
                queued_windows += 1
            except Exception as exc:
                log.warning("Squancher chat memory enqueue failed (%s): %s", ident, exc)

        for seq, eh, _ in fresh:
            if seq > last_seq or seq_reset:
                last_seq = max(last_seq if not seq_reset else 0, seq)
            state["seen_hashes"].append(eh)
        state["last_seq"] = last_seq
        _save_state(state)

    return {"ingested": len(fresh), "windows": queued_windows, "last_seq": last_seq}


def retain_rp_turn(
    *,
    turn_id: str,
    owner_cue: str,
    squancher_reply: str,
    sent_actions: list[dict[str, Any]],
    live_context: dict[str, Any] | None = None,
) -> bool:
    """Retain a completed puppeteered Squancher RP turn into Squancher's Hindsight bank."""
    parts = [f"Owner RP direction: {owner_cue.strip()}"]
    if isinstance(live_context, dict):
        pl = live_context.get("player") if isinstance(live_context.get("player"), dict) else {}
        tgt = live_context.get("target") if isinstance(live_context.get("target"), dict) else {}
        zone = str(pl.get("zone") or "").strip()
        sub = str(pl.get("subzone") or "").strip()
        if zone:
            parts.append(f"Location: {zone}" + (f" ({sub})" if sub and sub != zone else ""))
        if tgt.get("exists") and tgt.get("name"):
            t_bits = [str(tgt["name"])]
            if tgt.get("level"):
                t_bits.append(f"Lv {tgt['level']}")
            if tgt.get("race"):
                t_bits.append(str(tgt["race"]))
            if tgt.get("class"):
                t_bits.append(str(tgt["class"]))
            if tgt.get("faction"):
                t_bits.append(str(tgt["faction"]))
            if tgt.get("guild"):
                t_bits.append(f"<{tgt['guild']}>")
            parts.append("Target: " + " ".join(t_bits))
    for act in sent_actions:
        if not isinstance(act, dict):
            continue
        chan = str(act.get("action") or "say").lower()
        target = str(act.get("target") or "").strip()
        text = str(act.get("text") or "").strip()
        if chan == "whisper" and target:
            parts.append(f"Squancher whispered {target}: {text}")
        elif chan == "emote":
            parts.append(f"Squancher emoted: * Squancher {text}")
        elif chan == "do_emote":
            parts.append(f"Squancher performed emote /{text.lower()}" + (f" at {target}" if target else ""))
        else:
            parts.append(f"Squancher (/{chan}): {text}")
    if squancher_reply and not sent_actions:
        parts.append(f"Squancher replied: {squancher_reply.strip()}")

    try:
        MEMORY.enqueue(
            SQUANCHER_AGENT_REF,
            "\n".join(parts),
            source="wow-rp",
            identifier=turn_id,
            timestamp=datetime.now(UTC).isoformat(),
        )
        return True
    except Exception as exc:
        log.warning("Squancher RP turn retain failed (%s): %s", turn_id, exc)
        return False


def retain_friend_added(entry: dict[str, Any]) -> bool:
    """Retain a Squancher-added WoW character friend (separate from Battle.net) in Hindsight."""
    if not isinstance(entry, dict):
        return False
    name = str(entry.get("name") or "").strip()
    if not name:
        return False
    realm = str(entry.get("realm") or "").strip()
    race = str(entry.get("race") or "").strip()
    cls = str(entry.get("className") or entry.get("classFile") or "").strip()
    guild = str(entry.get("guild") or "").strip()
    zone = str(entry.get("zone") or "").strip()
    channel = str(entry.get("channel") or "SAY").strip().upper()
    trigger_text = " ".join(str(entry.get("triggerText") or entry.get("text") or "").split()).strip()[:220]
    tag = str(entry.get("friendTag") or "Squancher Added").strip() or "Squancher Added"

    desc_bits = [x for x in (race, cls) if x]
    who = f"{name}-{realm}" if realm else name
    if desc_bits:
        who += f" ({' '.join(desc_bits)})"
    if guild:
        who += f" <{guild}>"
    lines = [
        f"World of Warcraft: Forever character friend added (tagged '{tag}', separate from Battle.net friends): {who}.",
    ]
    if zone:
        lines.append(f"Met in: {zone} (via /{channel.lower()}).")
    if trigger_text:
        lines.append(f'What they said: "{trigger_text}"')

    ts_num = int(entry.get("addedAt") or entry.get("ts") or 0)
    ts_iso = datetime.fromtimestamp(ts_num, UTC).isoformat() if ts_num > 0 else datetime.now(UTC).isoformat()
    ident = f"friend:{name.lower()}:{ts_num or int(datetime.now(UTC).timestamp())}"
    try:
        MEMORY.enqueue(
            SQUANCHER_AGENT_REF,
            "\n".join(lines),
            source="wow-friends",
            identifier=ident,
            timestamp=ts_iso,
        )
        return True
    except Exception as exc:
        log.warning("Squancher friend_added retain failed (%s): %s", name, exc)
        return False
