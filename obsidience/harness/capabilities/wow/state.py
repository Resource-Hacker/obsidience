"""Read-only adapter for ``wow.state`` — inspect WoW Forever character data exported by the Obsidience addon.

Reads ``WTF/Account/<account>/SavedVariables/Obsidience.lua`` without touching
or reloading the live game client, and always returns explicit snapshot
freshness metadata (``last_exported_iso``, ``age_seconds``, ``stale``).
"""

from __future__ import annotations

import asyncio
import json

from ...wow.savedvars import extract_section, load_obsidience_db


async def execute(args: dict, context: dict) -> str:
    del context
    args = args or {}
    section = str(args.get("section") or "summary").strip().lower()
    character = str(args.get("character") or "").strip()
    db = await asyncio.to_thread(load_obsidience_db)
    result = extract_section(db, section=section, character=character)
    return json.dumps(result, ensure_ascii=False)
