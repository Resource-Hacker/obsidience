"""Adapter for ``wow.chat`` — send one in-character chat line or emote into WoW Forever via the Obsidience addon.

Uses ``OBSCMD~CHAT~...~END`` / ``OBSCMD~EMOTE~...~END`` delivered into the
Obsidience addon's hidden EditBox followed by a real hardware Enter keypress
(``press_enter=True``), satisfying Blizzard's hardware-event requirement for
SAY/YELL/EMOTE/WHISPER/PARTY/RAID/GUILD/CHANNEL with zero chat-box leak risk.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import re

from ...wow.bridge import deliver_payload, wow_config

# Set during Squancher proactive turns so autonomous chat/emote delivery never
# steals desktop focus if WoW loses focus mid-turn.
PROACTIVE_CHAT_ACTIVE_ONLY: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "wow_proactive_chat_active_only",
    default=False,
)

_ALLOWED_CHANNELS = {
    "say": "SAY",
    "yell": "YELL",
    "emote": "EMOTE",
    "party": "PARTY",
    "raid": "RAID",
    "guild": "GUILD",
    "whisper": "WHISPER",
    "channel": "CHANNEL",
    "general": "CHANNEL",
}
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_CTRL_KEEP_NL_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]+")
_LINE_MD_RE = re.compile(r"(?m)^[\t ]*(?:#{1,6}[\t ]+|-[\t ]+)")
_QUOTE_PAIRS = (('"', '"'), ("'", "'"), ("“", "”"))
_OOC_TAG_RE = re.compile(r"(?i)(?:\[\s*ooc\s*:?\s*\]|\(\s*ooc\s*:?\s*\))")
_OOC_PREFIX_RE = re.compile(r"(?i)^ooc\s*:\s*")
_AI_PREFIX_RE = re.compile(
    r"(?i)^as an ai\b(?:[^,.:;!?]*[,:;-]\s*|(?:\s+(?:language\s+)?model|\s+assistant)?\s*)"
)
_SPEAKER_PREFIX_RE = re.compile(r"(?i)^squanch(?:er|y)\s*:\s*")
_EMOTE_NAME_PREFIX_RE = re.compile(r"(?i)^squancher(?:\s+|\s*:\s*)")
_MD_BOLD_STAR_RE = re.compile(r"\*\*([^*\n]+?)\*\*")
_MD_BOLD_UNDER_RE = re.compile(r"__([^_\n]+?)__")
_MD_CODE_RE = re.compile(r"`([^`\n]+?)`")
_STAGE_DIR_RE = re.compile(r"\*[^*]+\*")
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([,.;!?])(?=\s|$)")


def _strip_wrapping_quotes(text: str) -> str:
    while len(text) >= 2 and (text[0], text[-1]) in _QUOTE_PAIRS:
        text = text[1:-1].strip()
    return text


def _trim_at_boundary(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    window = text[:limit]
    min_cut = int(limit * 0.6)
    best_idx = -1
    for idx in range(len(window) - 1, min_cut, -1):
        if window[idx] in ".!?;," and (idx + 1 == len(text) or text[idx + 1].isspace()):
            best_idx = idx
            break
    if best_idx > min_cut:
        if window[best_idx] in ".!?":
            return window[: best_idx + 1].rstrip()
        return window[:best_idx].rstrip(",;: ")
    if limit < len(text) and text[limit].isspace():
        trimmed = window
    else:
        space_idx = window.rfind(" ")
        trimmed = window[:space_idx] if space_idx > 0 else window
    return trimmed.rstrip(",;: ")


def _clean_chat_text(raw: str, *, channel: str = "SAY", max_chars: int = 220) -> str:
    ch = str(channel or "SAY").strip().upper()
    limit = min(max(1, int(max_chars)), 250)

    text = _CTRL_KEEP_NL_RE.sub(" ", str(raw or ""))
    text = _LINE_MD_RE.sub("", text)
    text = text.replace("\n", " ").replace("~", "-").replace("|", " ")
    text = _MD_BOLD_STAR_RE.sub(r"\1", text)
    text = _MD_BOLD_UNDER_RE.sub(r"\1", text)
    text = _MD_CODE_RE.sub(r"\1", text)
    text = re.sub(r"\s+", " ", text).strip()

    for _ in range(4):
        prev = text
        text = _strip_wrapping_quotes(text)
        text = _OOC_TAG_RE.sub(" ", text)
        text = re.sub(r"\s+", " ", text).strip()
        text = _OOC_PREFIX_RE.sub("", text).strip()
        text = _AI_PREFIX_RE.sub("", text).strip()
        if ch != "EMOTE":
            text = _SPEAKER_PREFIX_RE.sub("", text).strip()
        text = _LINE_MD_RE.sub("", text).strip()
        if text == prev:
            break

    if ch == "EMOTE":
        for _ in range(4):
            prev = text
            text = _strip_wrapping_quotes(text)
            if len(text) >= 2 and text.startswith("*") and text.endswith("*") and "*" not in text[1:-1]:
                text = text[1:-1].strip()
            text = _EMOTE_NAME_PREFIX_RE.sub("", text).strip()
            if text == prev:
                break
    else:
        text = _STAGE_DIR_RE.sub(" ", text)
        text = re.sub(r"\s+", " ", text).strip()
        text = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", text)
        text = _strip_wrapping_quotes(text)

    text = re.sub(r"\s+", " ", text).strip()
    return _trim_at_boundary(text, limit)


def _clean_target(raw: str) -> str:
    t = _CTRL_RE.sub("", str(raw or "")).replace("~", "").replace("|", "").strip()
    return t[:64] if t else "-"


async def execute(args: dict, context: dict) -> str:
    del context
    args = args or {}
    action = str(args.get("action") or "say").strip().lower()
    raw_text = str(args.get("text") or "").strip()
    target = _clean_target(str(args.get("target") or ""))

    cfg = wow_config()
    trigger_key = str(cfg.get("waypoint_trigger_key") or "F12").strip() or "F12"

    if action == "do_emote":
        token = re.sub(r"[^A-Za-z0-9_]", "", raw_text).upper()[:32]
        if not token:
            return json.dumps({"ok": False, "error": "do_emote requires an emote token like WAVE, TAUNT, LAUGH, RUDE, SALUTE"})
        payload = f"OBSCMD~EMOTE~{token}~{target}~END"
        delivery = await asyncio.to_thread(
            deliver_payload,
            payload,
            auto_paste=True,
            trigger_key=trigger_key,
            press_enter=True,
            active_only=PROACTIVE_CHAT_ACTIVE_ONLY.get(),
        )
        sent_ok = delivery.get("delivery") == "in_game_paste"
        res = {
            "ok": sent_ok,
            "action": "do_emote",
            "token": token,
            "target": None if target == "-" else target,
            "payload": payload,
            **delivery,
        }
        if sent_ok:
            res["note"] = "Emote already delivered in-game; do NOT call wow.chat again for this same action—finish by calling task.complete."
        return json.dumps(res, ensure_ascii=False)

    channel = _ALLOWED_CHANNELS.get(action)
    if not channel:
        return json.dumps({"ok": False, "error": f"Unsupported wow.chat action: {action!r}"})

    text = _clean_chat_text(raw_text, channel=channel)
    if not text:
        return json.dumps({"ok": False, "error": "text is required and cannot be empty"})

    if channel == "WHISPER" and target == "-":
        target = "@target"
    elif channel == "CHANNEL":
        if target == "-":
            target = "1"
        elif target.startswith("/") and target[1:].isdigit():
            target = target[1:]

    payload = f"OBSCMD~CHAT~{channel}~{target}~{text}~END"
    delivery = await asyncio.to_thread(
        deliver_payload,
        payload,
        auto_paste=True,
        trigger_key=trigger_key,
        press_enter=True,
        active_only=PROACTIVE_CHAT_ACTIVE_ONLY.get(),
    )
    sent_ok = delivery.get("delivery") == "in_game_paste"
    res = {
        "ok": sent_ok,
        "action": action,
        "channel": channel,
        "target": None if target == "-" else target,
        "text": text,
        "payload": payload,
        **delivery,
    }
    if sent_ok:
        res["note"] = "Chat already sent in-game; do NOT call wow.chat again for this same message—finish by calling task.complete."
    return json.dumps(res, ensure_ascii=False)
