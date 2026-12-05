"""Loopback API routes for WoW addon state inspection, Knowledge sync, and Squancher RP."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Body, Query

from ....wow.bridge import pull_live_context
from ....wow.chat_memory import ingest_chat_entries
from ....wow.chat_tts import WOW_CHAT_TTS
from ....wow.darwin_strategy import maybe_schedule_strategy_research, strategy_status
from ....wow.knowledge_sync import sync_status, sync_wow_knowledge
from ....wow.live_inbox import LIVE_INBOX
from ....wow.proactive import SQUANCHER_PROACTIVE
from ....wow.savedvars import extract_section, load_obsidience_db
from ....wow.squancher import SQUANCHER_RUNTIME

router = APIRouter(prefix="/api/wow", tags=["wow"])


@router.get("/state")
async def get_wow_state(
    section: str = Query("summary"),
    character: str = Query(""),
) -> dict:
    db = await asyncio.to_thread(load_obsidience_db)
    return extract_section(db, section=section, character=character)


@router.get("/sync/status")
async def get_wow_sync_status() -> dict:
    return sync_status()


@router.post("/sync")
async def trigger_wow_sync() -> dict:
    return await asyncio.to_thread(sync_wow_knowledge, sync_index=True)


@router.get("/live-context")
async def get_wow_live_context(force_copy: bool = Query(False)) -> dict:
    await asyncio.to_thread(LIVE_INBOX.drain_now)
    if not force_copy:
        sapi = LIVE_INBOX.fresh_context(max_age_s=120.0)
        if sapi is not None:
            return {"ok": True, "source": "sapi_push", "context": sapi, "sapi_inbox": LIVE_INBOX.status()}
    return await asyncio.to_thread(pull_live_context)


@router.post("/chat/sync")
async def trigger_wow_chat_sync() -> dict:
    drained = await asyncio.to_thread(LIVE_INBOX.drain_now)
    if drained.get("chat_ingested", 0) > 0:
        return {"ok": True, "source": "sapi_push", **drained}
    live = await asyncio.to_thread(pull_live_context)
    if live.get("ok") and isinstance(live.get("context"), dict):
        ctx = live["context"]
        pl = ctx.get("player") if isinstance(ctx.get("player"), dict) else {}
        res = await asyncio.to_thread(
            ingest_chat_entries,
            ctx.get("recentChat") or [],
            realm=str(pl.get("realm") or "forever"),
            default_zone=str(pl.get("zone") or ""),
        )
        return {"ok": True, "source": "live_context", **res}
    db = await asyncio.to_thread(load_obsidience_db)
    if not db.get("available"):
        return {"ok": False, "reason": "no_live_or_saved_chat"}
    res = await asyncio.to_thread(ingest_chat_entries, db.get("chat_log") or [])
    return {"ok": True, "source": "savedvars", **res}


@router.get("/squancher/status")
async def get_squancher_status() -> dict:
    return {
        **SQUANCHER_RUNTIME.status(),
        "chat_tts": WOW_CHAT_TTS.status(),
        "proactive": SQUANCHER_PROACTIVE.status(),
    }


@router.get("/proactive/status")
async def get_wow_proactive_status() -> dict:
    return SQUANCHER_PROACTIVE.status()


@router.get("/strategy")
async def get_wow_strategy_status() -> dict:
    return await asyncio.to_thread(strategy_status)


@router.post("/strategy/refresh")
async def trigger_wow_strategy_refresh(payload: dict = Body(default={})) -> dict:
    reason = str((payload or {}).get("reason") or "api_manual").strip() or "api_manual"
    force = bool((payload or {}).get("force", True))
    return await asyncio.to_thread(maybe_schedule_strategy_research, reason=reason, force=force)


@router.post("/proactive/control")
async def control_wow_proactive(payload: dict = Body(...)) -> dict:
    return await SQUANCHER_PROACTIVE.configure(payload)


@router.get("/chat-tts/status")
async def get_wow_chat_tts_status() -> dict:
    return WOW_CHAT_TTS.status()


@router.post("/chat-tts/control")
async def control_wow_chat_tts(payload: dict = Body(...)) -> dict:
    return WOW_CHAT_TTS.handle_control(payload)


@router.post("/squancher/turn")
async def run_squancher_turn(payload: dict = Body(...)) -> dict:
    text = str(payload.get("text") or payload.get("request") or "").strip()
    source = str(payload.get("source") or "api").strip() or "api"
    include_frame = payload.get("include_frame")
    pull_context = payload.get("pull_context", True) is not False
    return await SQUANCHER_RUNTIME.handle_command(
        text,
        source=source,
        include_frame=include_frame if isinstance(include_frame, bool) else None,
        pull_context=pull_context,
    )
