"""Capability safety core shared by every model loop.

One call's receipt lifecycle and the evidence rules no agent framework owns:
durable dispatch receipts, uncertain-effect handling (in-flight interruption
never replays; failed or uncertain effects leave only completion), the
completion authority, single-use observation witnesses, the model-lease
handoff around model-resource Tools, prerequisite and target checks,
knowledge-graph activity, AutoSaddler decision capture and continuation
handoff binding. It keeps no messages, step budget or model-loop state;
each loop renders the outcome for its own model protocol.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, field

from . import activity as knowledge_activity
from . import trace as action_trace
from ..knowledge.index import INDEX
from ..capabilities.registry import MODEL_RESOURCE_TOOLS, READ_ONLY_CAPABILITIES

PRIVATE_IMAGE_FIELD = "_private_image_png"
# Labelled frames one Tool result may attach for screen replay.
MAX_PRIVATE_FRAMES = 24
PRIVATE_OBSERVATION_FIELD = "_private_observation_lease"
OBSERVATION_CONTEXT_FIELD = "_computer_observation_lease"
INTERRUPTED = "Interrupted while the Tool was in flight; outcome is unknown. Do not replay."


def foreground_checkpoint(interruption_event: asyncio.Event | None, ctx: dict) -> None:
    if interruption_event is not None and interruption_event.is_set():
        ctx["interruption_reason"] = "foreground_admission"
        raise asyncio.CancelledError("foreground_admission")


def publish_working_progress(ctx: dict, status: str) -> None:
    if not ctx.get("_working_context_ref") or not ctx.get("_agent_ref"):
        return
    try:
        from ..conversation.context import project_activation_context
        project_activation_context(ctx["_agent_ref"], str(ctx["task"]), ctx["_activation_id"],
                                   ctx.get("params") or {}, ctx.get("trace") or [], status,
                                   objective=str(ctx.get("objective", "")), context_refs=ctx.get("_context_refs", []))
    except Exception as exc:
        action_trace.emit("error", "Working context projection unavailable", [type(exc).__name__])


def observation_text(observation: str, nudge: str = "") -> str:
    """The model-facing rendering of one Tool observation."""
    return f"Observation:\n{observation}{nudge}"


_QUALITY_STR_TO_INT = {
    "poor": 0, "common": 1, "uncommon": 2, "rare": 3, "epic": 4, "legendary": 5, "artifact": 6,
}


def _coerce_item_quality(raw: object) -> int:
    if isinstance(raw, int) and 0 <= raw <= 6:
        return raw
    if isinstance(raw, str):
        key = raw.strip().lower()
        if key.isdigit():
            val = int(key)
            if 0 <= val <= 6:
                return val
        return _QUALITY_STR_TO_INT.get(key, 1)
    return 1


def _extract_compact_items(payload: object, *, recommended_default: bool = False) -> list[dict]:
    """Pull up to 8 compact {id, name, quality, recommended} WoW item records from a tool payload."""
    if not isinstance(payload, dict):
        return []
    out: list[dict] = []
    seen_ids: set[int] = set()

    def _add(raw_id: object, raw_name: object, raw_quality: object, *, recommended: bool) -> None:
        if len(out) >= 8:
            return
        try:
            iid = int(raw_id)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return
        name_s = str(raw_name or "").strip()
        if iid <= 0 or not name_s or iid in seen_ids:
            return
        seen_ids.add(iid)
        out.append({
            "id": iid,
            "name": name_s[:80],
            "quality": _coerce_item_quality(raw_quality),
            "recommended": bool(recommended),
        })

    items_list = payload.get("items")
    if isinstance(items_list, list):
        for row in items_list[:8]:
            if isinstance(row, dict):
                _add(row.get("id") or row.get("item_id"), row.get("name"), row.get("quality"), recommended=True)

    results_list = payload.get("results")
    if isinstance(results_list, list):
        for row in results_list[:8]:
            if not isinstance(row, dict):
                continue
            cat = str(row.get("category") or row.get("entity_type") or row.get("type") or "").strip().lower()
            if cat in {"item", "items"} or (not cat and row.get("item_level")):
                _add(row.get("id") or row.get("entity_id"), row.get("name"), row.get("quality"), recommended=recommended_default)

    data_rec = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if isinstance(data_rec, dict):
        etype = str(
            data_rec.get("entity_type") or payload.get("entity_type")
            or data_rec.get("kind") or payload.get("kind") or ""
        ).strip().lower()
        if etype == "item" or (data_rec.get("itemLevel") and data_rec.get("id") and data_rec.get("name")):
            _add(
                data_rec.get("id") or data_rec.get("entity_id") or payload.get("entity_id"),
                data_rec.get("name") or payload.get("name"),
                data_rec.get("quality") if data_rec.get("quality") is not None else payload.get("quality"),
                recommended=recommended_default,
            )

    panel_obj = payload.get("panel") if isinstance(payload.get("panel"), dict) else payload
    if isinstance(panel_obj, dict) and isinstance(panel_obj.get("options"), list):
        for opt in panel_obj["options"][:8]:
            if isinstance(opt, dict) and opt.get("itemId"):
                _add(
                    opt.get("itemId"),
                    opt.get("itemName") or opt.get("label"),
                    opt.get("itemQuality"),
                    recommended=True,
                )

    return out


def _compact_stats_str(raw_stats: object, armor: object = None, stats_text: object = None) -> str:
    if isinstance(stats_text, str) and stats_text.strip():
        return stats_text.strip()[:48]
    parts: list[str] = []
    if isinstance(raw_stats, dict):
        abbr = {
            "agility": "Agi", "stamina": "Sta", "strength": "Str",
            "intellect": "Int", "spirit": "Spi", "attack power": "AP",
            "spell power": "SP", "extraarmor": "Armor", "armor": "Armor",
        }
        for k, v in raw_stats.items():
            if isinstance(v, (int, float)) and v:
                parts.append(f"+{int(v)} {abbr.get(str(k).strip().lower(), str(k).strip()[:8])}")
                if len(parts) >= 3:
                    break
    if not parts and isinstance(armor, (int, float)) and armor > 0:
        parts.append(f"{int(armor)} Armor")
    return ", ".join(parts)[:48]


def _compact_wp(raw_wp: object) -> dict | None:
    if not isinstance(raw_wp, dict):
        return None
    um = raw_wp.get("uiMapId") or raw_wp.get("ui_map_id")
    x = raw_wp.get("x")
    y = raw_wp.get("y")
    if um is None or x is None or y is None:
        return None
    try:
        out: dict = {"uiMapId": int(um), "x": round(float(x), 1), "y": round(float(y), 1)}
    except (TypeError, ValueError):
        return None
    if raw_wp.get("zone"):
        out["zone"] = str(raw_wp["zone"]).strip()[:48]
    if raw_wp.get("label"):
        out["label"] = str(raw_wp["label"]).strip()[:48]
    return out


def _extract_compact_catalog(payload: object, tool_name: str) -> dict | None:
    """Extract a rich AtlasLoot-style catalog dict from wowhead_loot_table or wowhead_gear_upgrades."""
    if not isinstance(payload, dict):
        return None
    raw_items = payload.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        return None

    is_loot = tool_name == "wowhead_loot_table" or bool(payload.get("catalog_kind"))
    is_upgrades = tool_name == "wowhead_gear_upgrades" or (bool(payload.get("slot")) and payload.get("level") is not None)
    if not is_loot and not is_upgrades:
        return None

    items_out: list[dict] = []
    seen_ids: set[int] = set()
    groups_seen: list[str] = []

    for row in raw_items[:18]:
        if not isinstance(row, dict):
            continue
        try:
            iid = int(row.get("id") or row.get("item_id") or 0)
        except (TypeError, ValueError):
            continue
        name_s = str(row.get("name") or "").strip()
        if iid <= 0 or not name_s or iid in seen_ids:
            continue
        seen_ids.add(iid)
        q = _coerce_item_quality(row.get("quality"))
        entry: dict = {"id": iid, "name": name_s[:64], "q": q}
        slot_s = str(row.get("slot") or "").strip()
        type_s = str(row.get("armor_type") or "").strip()
        if slot_s:
            entry["slot"] = slot_s[:24]
        if type_s:
            entry["type"] = type_s[:24]
        if isinstance(row.get("item_level"), int) and row["item_level"] > 0:
            entry["ilvl"] = row["item_level"]
        if isinstance(row.get("req_level"), int) and row["req_level"] > 0:
            entry["rlvl"] = row["req_level"]
        if isinstance(row.get("drop_rate"), (int, float)) and row["drop_rate"] > 0:
            entry["rate"] = round(float(row["drop_rate"]), 1)
        if row.get("equippable_now") is True:
            entry["now"] = True
        stats_s = _compact_stats_str(row.get("stats"), row.get("armor"), row.get("stats_text"))
        if stats_s:
            entry["stats"] = stats_s
        src_s = str(row.get("how_to_get") or row.get("source") or "").strip()
        if src_s:
            entry["src"] = src_s[:68]
        grp_s = str(row.get("group") or ("Equip Now" if row.get("equippable_now") else ("Near Upgrade" if is_upgrades else ""))).strip()
        if grp_s:
            entry["grp"] = grp_s[:32]
            if grp_s not in groups_seen:
                groups_seen.append(grp_s)
        item_wp = _compact_wp(row.get("waypoint"))
        if item_wp:
            entry["wp"] = item_wp
        items_out.append(entry)

    if not items_out:
        return None

    if is_loot:
        ckind = str(payload.get("catalog_kind") or "loot").strip().lower()[:20]
        title = str(payload.get("title") or "Loot Table").strip()[:64]
        subtitle = str(payload.get("subtitle") or f"{len(items_out)} items").strip()[:96]
        raw_groups = payload.get("groups") if isinstance(payload.get("groups"), list) else groups_seen
        groups = [str(g).strip()[:32] for g in raw_groups if isinstance(g, str) and g.strip()][:6]
        cat_wp = _compact_wp(payload.get("waypoint"))
    else:
        ckind = "upgrades"
        slot_lbl = str(payload.get("slot") or "Gear").strip().title()
        lvl = payload.get("level")
        cls_lbl = str(payload.get("class_name") or "").strip().title()
        arm_list = [str(a).title() for a in (payload.get("armor_types") or []) if isinstance(a, str) and a.strip()]
        title = f"{slot_lbl} Upgrades"
        sub_parts = []
        if lvl:
            sub_parts.append(f"Lv {lvl}")
        if cls_lbl:
            sub_parts.append(cls_lbl)
        if arm_list:
            sub_parts.append("/".join(arm_list[:2]))
        sub_parts.append(f"{len(items_out)} picks")
        subtitle = " · ".join(sub_parts)[:96]
        groups = groups_seen[:4]
        cat_wp = next((it["wp"] for it in items_out if it.get("wp")), None)

    out: dict = {
        "kind": ckind,
        "title": title,
        "subtitle": subtitle,
        "items": items_out,
    }
    if groups:
        out["groups"] = groups
    if cat_wp:
        out["waypoint"] = cat_wp
    return out


def _tool_activity_detail(name: str, public_args: dict, result: object = None) -> dict | None:
    """Build small public request/result metadata for live Action Trace operations."""
    try:
        args = public_args if isinstance(public_args, dict) else {}
        detail: dict = {}
        parsed_result: dict | None = None
        if isinstance(result, dict):
            parsed_result = result
        elif isinstance(result, str):
            stripped = result.strip()
            if stripped.startswith("{") and stripped.endswith("}"):
                try:
                    loaded = json.loads(stripped)
                    if isinstance(loaded, dict):
                        parsed_result = loaded
                except Exception:
                    parsed_result = None

        if name == "mcp.call":
            server = str(args.get("server") or "").strip()
            tool = str(args.get("tool") or "").strip()
            inner_args = args.get("arguments") if isinstance(args.get("arguments"), dict) else {}
            for _ in range(3):
                nested = inner_args.get("arguments")
                if isinstance(nested, dict) and (
                    inner_args.get("server") == server
                    or inner_args.get("tool") == tool
                    or set(inner_args.keys()) <= {"server", "tool", "arguments"}
                ):
                    inner_args = nested
                else:
                    break
            if server:
                detail["server"] = server[:40]
            if tool:
                detail["tool"] = tool[:64]
            for key in ("query", "slot", "class_name", "armor_type", "zone", "entity_type", "path"):
                val = inner_args.get(key)
                if isinstance(val, str) and val.strip():
                    detail[key] = val.strip()[:80]
            for key in ("level", "entity_id", "id"):
                val = inner_args.get(key)
                if isinstance(val, (int, float)) or (isinstance(val, str) and val.strip().isdigit()):
                    detail[key] = int(val)
            if isinstance(parsed_result, dict):
                if parsed_result.get("ok") is False:
                    detail["ok"] = False
                if parsed_result.get("error"):
                    detail["error"] = str(parsed_result["error"])[:80]
                inner_payload: dict | None = None
                if isinstance(parsed_result.get("structured"), dict):
                    inner_payload = parsed_result["structured"]
                elif isinstance(parsed_result.get("text"), str):
                    txt = parsed_result["text"].strip()
                    if txt.startswith("{") and txt.endswith("}"):
                        try:
                            loaded_inner = json.loads(txt)
                            if isinstance(loaded_inner, dict):
                                inner_payload = loaded_inner
                        except Exception:
                            inner_payload = None
                if isinstance(inner_payload, dict):
                    if inner_payload.get("error") and not detail.get("error"):
                        detail["error"] = str(inner_payload["error"])[:80]
                    if isinstance(inner_payload.get("count"), int):
                        detail["count"] = inner_payload["count"]
                    elif isinstance(inner_payload.get("items"), list):
                        detail["count"] = len(inner_payload["items"])
                    elif isinstance(inner_payload.get("results"), list):
                        detail["count"] = len(inner_payload["results"])
                    elif isinstance(inner_payload.get("entries"), list):
                        detail["count"] = len(inner_payload["entries"])
                    if inner_payload.get("name") and not detail.get("query"):
                        detail["entity_name"] = str(inner_payload["name"])[:64]
                    elif isinstance(inner_payload.get("data"), dict) and inner_payload["data"].get("name"):
                        detail["entity_name"] = str(inner_payload["data"]["name"])[:64]
                    items = _extract_compact_items(inner_payload, recommended_default=(tool == "wowhead_gear_upgrades"))
                    if items:
                        detail["items"] = items
                    catalog = _extract_compact_catalog(inner_payload, tool)
                    if catalog:
                        detail["catalog"] = catalog
        elif name == "wow.state":
            sec = str(args.get("section") or "summary").strip()
            detail["section"] = sec[:40]
        elif name == "wow.panel":
            act = str(args.get("action") or "show").strip().lower()
            detail["action"] = act[:24]
            if args.get("title"):
                detail["title"] = str(args["title"]).strip()[:64]
            opts = args.get("options")
            if isinstance(opts, list):
                detail["count"] = len(opts)
            if isinstance(parsed_result, dict):
                items = _extract_compact_items(parsed_result, recommended_default=True)
                if items:
                    detail["items"] = items
        elif name == "wow.waypoint":
            for key in ("action", "label", "query", "zone"):
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    detail[key] = val.strip()[:64]
        elif name == "wow.chat":
            for key in ("action", "target"):
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    detail[key] = val.strip()[:48]
        elif name in {"observations.recall", "observations.retain", "vault.search", "vault.read"}:
            for key in ("query", "topic", "ref", "path"):
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    detail[key] = val.strip()[:80]
            if isinstance(parsed_result, dict):
                for count_key in ("count", "total"):
                    if isinstance(parsed_result.get(count_key), int):
                        detail["count"] = parsed_result[count_key]
                        break
        return detail or None
    except Exception:
        return None


@dataclass
class CallOutcome:
    """What one call established, for the calling loop to render.

    kind: ``prerequisite`` (rejected before dispatch), ``completion_rejected``,
    ``completed`` (accepted task.complete), ``waiting`` (task.create continuation)
    or ``returned`` (every other result, including rejections and Tool errors).
    """

    kind: str
    observation: str = ""
    image_png: bytes | None = None
    # Labelled PNG frames in order (a screen replay); same privacy as image_png.
    frames: tuple[tuple[str, bytes], ...] = ()
    # Supplemental regions and OCR are ephemeral, like the source pixels.
    regional_frames: tuple[tuple[str, bytes], ...] = ()
    text_evidence: tuple[str, ...] = ()


@dataclass
class CapabilityExecution:
    """One activation's capability state; the ADK loop owns its own messages.

    ``allowed`` is the run's current dispatch policy: failed or uncertain
    effects narrow it to ``task.complete``. ``step`` numbers calls for receipts.
    """

    task: object
    model: object
    ctx: dict
    agent_name: str
    trace: list[dict]
    emit: object
    allowed: list[str]
    interruption_event: asyncio.Event | None = None
    steering: object = None
    active_lease: object = None
    step: int = 0
    visual_context_seen: bool = False
    decision_messages: list = field(default_factory=list)
    messages: list = field(default_factory=list)
    prompt_format: str = "native_wire"
    response_observation_lease: object = None
    response_completion_observation: object = None
    pending_observation_lease: object = None
    pending_response_observation: object = None
    latest_action_evidence: object = None
    status: str = "failed"
    summary: str = "No accepted completion"
    done: bool = False


def nested_caller(ex, parent: str, execute_async, scope_checkpoint):
    """One bounded call a running capability makes to another accepted capability.

    tv.control play registers an absent title through media.acquire inside its own
    call. The inner call is admitted like a model call (this run's grant and the
    current accepted procedure), takes the next step with its own durable receipt and
    trace entry, and a failed or uncertain registration ends this activation's effects
    exactly as a direct media.acquire call does. Available only while the parent runs.
    """
    async def call(name: str, args: dict):
        if name in (parent, "task.complete") or name not in ex.allowed:
            raise PermissionError(f"Tool '{name}' is not authorized for this task.")
        # Refused before dispatch, as the loop's own admission refuses a model call.
        if ex.interruption_event is not None and ex.interruption_event.is_set():
            raise PermissionError("interrupted by a foreground admission")
        if ex.steering is not None and ex.steering.pending:
            raise PermissionError("superseded by a current owner clarification")
        scope_checkpoint(ex.ctx, name)
        ex.step += 1  # The parent keeps its own step; its return advances past this one.
        step, run_id = ex.step + 1, ex.ctx.get("run_id")
        signature = f"{name}:sha256:" + hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest()
        covered = bool(ex.ctx.get("_receipt_covered"))
        started = time.perf_counter()
        if covered:
            tool_ref, tool_hash = ex.ctx["_tool_receipt_articles"].get(name, ("", ""))
            if not INDEX.begin_tool_call(run_id=run_id, call_id=f"{run_id}:{step}", step=step, tool=name,
                                         signature=signature, started=time.time(),
                                         tool_ref=tool_ref, tool_sha256=tool_hash):
                raise RuntimeError("Tool call already has a dispatch receipt; do not replay")
        status, result = "error", None
        fields = {"step": step, **({"call_id": f"{run_id}:{step}"} if run_id else {})}
        ex.emit("tool", f"{ex.agent_name} → {name} (within {parent})", [json.dumps(args, default=str)], {
            **fields, "payload": {"kind": "tool", "name": name, "phase": "start", "arguments": args}})
        try:
            result = await execute_async(name, args, ex.ctx)
            status = "returned"
            return result
        except asyncio.CancelledError:
            status, result = "interrupted", "Tool interrupted; outcome unknown; do not replay"
            raise
        except Exception as exc:
            result = f"Tool error: {exc}"
            raise
        finally:
            encoded = json.dumps(result, sort_keys=True, default=str)
            if covered:
                INDEX.finish_tool_call(
                    run_id=run_id, call_id=f"{run_id}:{step}", status=status, finished=time.time(),
                    duration_ms=(time.perf_counter() - started) * 1000,
                    result_sha256=hashlib.sha256(encoded.encode()).hexdigest(), result_chars=len(encoded.encode()))
            ex.trace.append({"tool": name, "args": args, "sig": signature, "within": parent,
                             "obs": (result if isinstance(result, str) else encoded)[:600]})
            ex.emit("result", f"{name} {status}", str(result).splitlines()[:12], {
                **fields, "payload": {"kind": "tool", "name": name, "phase": "result", "status": status,
                                      "duration_ms": round((time.perf_counter() - started) * 1_000, 3),
                                      "result": result}})
            if name == "media.acquire" and not (isinstance(result, dict) and result.get("status") == "completed"
                                                and result.get("delivery") == "verified"):
                ex.ctx["_media_acquire_failed"] = True
                ex.allowed = ["task.complete"]
    return call


async def run_capability(ex, name: str, args: dict, *, execute, execute_async, scope_checkpoint,
                         blocked: tuple[str, dict] | None = None, started=None) -> CallOutcome:
    """Run one call through the receipt and evidence boundary.

    ``ex`` is the activation's ``CapabilityExecution``. The loop
    passes the capability executors and scope checkpoint it is bound to, and an
    optional ``blocked`` observation (with extra trace fields) for a call its own
    policy refuses before dispatch. ``started`` runs once the call is announced.
    """
    from .completion import computer_completion_evidence, computer_request_target_error
    scope_checkpoint(ex.ctx, name)
    paired = ex.response_observation_lease
    window = getattr(paired.get("target"), "window", None) if isinstance(paired, dict) else None
    if (name == "computer.act" and isinstance(args, dict) and not {"application", "handle"} & args.keys()
            and getattr(window, "window_kind", None) == "application"):
        # The click goes to the window of the immediately paired observation.
        # Name it, so the controller binding, the adapter's exact-match check,
        # the receipt and the evidence all carry the identity actually used.
        args = {**args, "application": window.semantic_name}
    reflex_proposal = ex.ctx.pop("_reflex_proposal", None)
    if name != "task.complete":
        ex.ctx.pop("_reflex_command_verified", None)
        ex.ctx.pop("_reflex_command_result", None)
    from .optimization.incidents import snapshot, record as record_decision
    decision_sample = snapshot(ex, name, args)
    public_args = {key: value for key, value in args.items() if key not in {"point", "region"}}
    call_fields = {"step": ex.step + 1}
    if ex.ctx.get("run_id"):
        call_fields["call_id"] = f"{ex.ctx['run_id']}:{ex.step + 1}"
    call_started = time.perf_counter()
    receipt_started = False
    receipt_finished = False
    activity_refs: list[str] = []
    tool_ref = ex.ctx.get("_tool_receipt_articles", {}).get(name, ("", ""))[0]
    operation_id = "tool:" + str(call_fields.get("call_id", ""))

    def tool_activity(status: str, result: object = None) -> None:
        if not tool_ref or not ex.ctx.get("run_id"):
            return
        knowledge_activity.emit_operation(
            {"vault.read": "read", "vault.search": "search", "vault.list": "list"}.get(name, "tool"),
            "failed" if status == "error" else status, [tool_ref, *activity_refs],
            operation_id=operation_id, label=name, graph_id=ex.ctx.get("_graph_id", "main"),
            run_id=str(ex.ctx["run_id"]), detail=_tool_activity_detail(name, public_args, result),
        )
    call_sig = f"{name}:sha256:" + hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest()

    def begin_receipt() -> None:
        nonlocal receipt_started
        if not ex.ctx.get("_receipt_covered"):
            return
        tool_ref, tool_hash = ex.ctx["_tool_receipt_articles"].get(name, ("", ""))
        if not INDEX.begin_tool_call(
            run_id=ex.ctx["run_id"], call_id=call_fields["call_id"], step=ex.step + 1,
            tool=name, signature=call_sig, started=time.time(),
            read_only=name in READ_ONLY_CAPABILITIES and bool(tool_ref and tool_hash),
            tool_ref=tool_ref, tool_sha256=tool_hash,
        ):
            raise RuntimeError("Tool call already has a dispatch receipt; do not replay")
        receipt_started = True
        tool_activity("running")

    def finish_receipt(call_status: str, result: object) -> None:
        nonlocal receipt_finished
        if not receipt_started or receipt_finished:
            return
        encoded = json.dumps(result, sort_keys=True, default=str).encode()
        INDEX.finish_tool_call(
            run_id=ex.ctx["run_id"], call_id=call_fields["call_id"], status=call_status,
            finished=time.time(), duration_ms=(time.perf_counter() - call_started) * 1000,
            result_sha256=hashlib.sha256(encoded).hexdigest(), result_chars=len(encoded),
        )
        receipt_finished = True
        try:
            record_decision(decision_sample, ex.ctx['run_id'], call_fields["step"], result, call_status)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            ex.emit('error', 'AutoSaddler decision capture unavailable', [str(exc)[:300]])
    ex.emit("tool", f"{ex.agent_name} → {name}", [json.dumps(public_args, default=str)], {
        **call_fields, "payload": {"kind": "tool", "name": name, "phase": "start", "arguments": public_args},
    })
    if started is not None:
        started()

    def emit_tool_result(line: str, result: object, call_status: str = "returned", channel: str = "result") -> None:
        operation_status = call_status
        if call_status == "returned":
            # An inspection's subject status is not failure of the Tool.
            if isinstance(result, dict) and name != "harness.status":
                outcome = result.get("observation", result) if name == "computer.observe" else result
                if isinstance(outcome, dict):
                    reported = outcome.get("status", outcome.get("state"))
                    if isinstance(reported, str) and reported in {"failed", "error", "unavailable", "blocked", "degraded"}:
                        operation_status = "failed"
                    elif reported == "rejected":
                        operation_status = "rejected"
            elif name == "vault.propose" and isinstance(result, str) and result.startswith("Proposal rejected:"):
                operation_status = "rejected"
        tool_activity(operation_status, result)
        ex.emit(channel, line, str(result).splitlines()[:12], {
            **call_fields, "payload": {"kind": "tool", "name": name, "phase": "result",
                "status": call_status,
                "duration_ms": round((time.perf_counter() - call_started) * 1_000, 3),
                "result": result},
        })
    from ..capabilities.source.read import precondition_error as source_precondition_error

    if source_error := source_precondition_error(name, args, ex.ctx):
        observation = "Tool prerequisite rejected: " + source_error
        ex.trace.append({"tool": name, "args": public_args, "obs": observation,
                         "sig": call_sig, "not_dispatched": True})
        emit_tool_result(f"{name} prerequisite rejected", observation, "rejected")
        ex.response_observation_lease = ex.response_completion_observation = None
        return CallOutcome("prerequisite", observation)
    if name != "computer.act":
        ex.response_observation_lease = None
    if name == "task.complete":
        if ex.steering is not None:
            ex.steering.close()
        # Only completion receives this single-response image witness.
        # Keep it out of shared context during provider or Tool work,
        # and consume it even when this completion is rejected.
        completion_context = {**ex.ctx, "task_note": ex.task}
        if ex.response_completion_observation is not None:
            completion_context["_computer_response_observation"] = ex.response_completion_observation
        ex.response_completion_observation = None
        try:
            begin_receipt()
            decision = await asyncio.to_thread(
                execute, name, args, completion_context,
            )
            finish_receipt("returned", decision)
        except asyncio.CancelledError:
            finish_receipt("interrupted", "Completion interrupted; outcome unknown")
            emit_tool_result("task.complete interrupted", "Completion interrupted; no accepted result was received.", "interrupted")
            raise
        except Exception as exc:
            finish_receipt("error", f"Tool error: {exc}")
            emit_tool_result("task.complete error", f"Tool error: {exc}", "error")
            raise
        finally:
            completion_context.pop("_computer_response_observation", None)
        if not isinstance(decision, dict) or not decision.get("accepted"):
            if ex.steering is not None:
                ex.steering.activate(ex.ctx["run_id"])
            error = (
                str(decision.get("error", "invalid completion result"))
                if isinstance(decision, dict)
                else "invalid completion result"
            )
            observation = f"Completion rejected: {error}."
            ex.trace.append({
                "tool": "task.complete",
                "args": public_args,
                "obs": observation,
                "completion_rejected": True,
            })
            emit_tool_result("task.complete rejected", observation, "rejected")
            return CallOutcome("completion_rejected", observation)
        ex.status = str(decision["status"])
        ex.summary = str(decision["summary"])
        completion_args = {
            "status": ex.status,
            "summary": ex.summary,
            "outcome": str(decision.get("outcome", "")),
            "evidence": list(decision.get("evidence") or []),
        }
        if isinstance(decision.get("verification"), dict):
            completion_args["verification"] = dict(decision["verification"])
        ex.ctx["completion"] = completion_args
        ex.trace.append({
            "tool": "task.complete",
            "args": completion_args,
            "accepted": True,
        })
        emit_tool_result(f"{ex.agent_name} completion accepted: {ex.status}" if ex.task.kind == "agent"
                         else f"{ex.agent_name} completion accepted for {ex.task.title}: {ex.status}",
                         completion_args, channel="status")
        ex.done = True
        return CallOutcome("completed")
    ex.response_completion_observation = None
    private_image_png: bytes | None = None
    private_frames: tuple[tuple[str, bytes], ...] = ()
    regional_frames: tuple[tuple[str, bytes], ...] = ()
    text_evidence: tuple[str, ...] = ()
    private_observation_lease = None
    result_object: dict | None = None
    call_status = "rejected"
    if blocked is not None:
        observation = blocked[0]
    elif name in {"application.launch", "session.unlock"} and any(
            row.get("tool") == name and row.get("args") == public_args
            and row.get("not_dispatched") is not True for row in ex.trace):
        observation = "This operation was already dispatched in this run; use its receipt and never repeat it."
    elif name not in ex.allowed:
        observation = f"Tool '{name}' is not authorized for this task."
    elif target_error := computer_request_target_error(name, args, ex.ctx):
        result_object = {
            "status": "rejected",
            "delivery": "not_dispatched",
            "failure": {"code": "controller_target_mismatch", "message": target_error},
            # Nothing was dispatched; the message names the corrected target.
            "correction_allowed": True,
        }
        observation = json.dumps(result_object, sort_keys=True)
    elif ((name in {"camera.observe", "computer.observe", "computer.act", "computer.replay"}
           or name == "tv.control" and args.get("action") not in {
               "on", "off", "find", "volume", "volume_up", "volume_down", "mute", "unmute", "pause", "resume",
               "notice", "stop", "vod"})
          and "vision" not in ex.model.capabilities):
        observation = json.dumps({
            "observation": {
                "status": "unavailable",
                "failure": {
                    "code": "model_has_no_vision",
                    "message": "The Task-selected model cannot receive visual evidence.",
                    "retryable": False,
                },
                "action_authorized": False,
            }
        }, sort_keys=True)
    else:
        call_status = "returned"
        if name in MODEL_RESOURCE_TOOLS and ex.active_lease is not None:
            lease = ex.active_lease
            ex.active_lease = None
            await lease.__aexit__(None, None, None)
        try:
            # asyncio cancellation does not stop a to_thread worker.
            # The current action reads this event before dispatch and
            # closes its owning Shell socket if STOP arrives in flight.
            capability_cancel = threading.Event()
            ex.ctx["_capability_cancel_event"] = capability_cancel
            if name in {"computer.observe", "computer.replay"}:
                from ..computer import reading
                ex.ctx["_regional_ocr_owner"] = reading.reader()
            if name == "computer.act" and ex.response_observation_lease is not None:
                ex.ctx[OBSERVATION_CONTEXT_FIELD] = ex.response_observation_lease
            begin_receipt()
            if name == "tv.control":
                ex.ctx["_nested_capability"] = nested_caller(ex, name, execute_async, scope_checkpoint)
            result = await execute_async(name, args, ex.ctx)
            if isinstance(result, dict):
                result = dict(result)
                private_observation_lease = result.pop(PRIVATE_OBSERVATION_FIELD, None)
                private_value = result.pop(PRIVATE_IMAGE_FIELD, None)
                # Extract before receipts, JSON conversion or activity publication.
                regions = result.pop("_private_regional_evidence", [])
                readings = result.pop("_private_text_evidence", [])
                if not isinstance(regions, list) or len(regions) > MAX_PRIVATE_FRAMES:
                    raise ValueError("Invalid regional evidence")
                regional = []
                for region in regions:
                    raw = region.get("image_png") if isinstance(region, dict) else None
                    if (not isinstance(raw, bytes) or not raw.startswith(b"\x89PNG\r\n\x1a\n")
                            or len(raw) > 64 * 1024 * 1024
                            or not isinstance(region.get("source"), dict)):
                        raise ValueError("Invalid regional image")
                    label = json.dumps({"label": region.get("label", "Source-native region"),
                                        "source": region["source"], "action_authorized": False})
                    if len(label) > 4096:
                        raise ValueError("Regional source metadata exceeds limit")
                    regional.append((label, raw))
                regional_frames = tuple(regional)
                if (not isinstance(readings, list) or len(readings) > MAX_PRIVATE_FRAMES
                        or not all(isinstance(row, dict) for row in readings)):
                    raise ValueError("Invalid text evidence")
                text_evidence = tuple(json.dumps(row, ensure_ascii=False, allow_nan=False) for row in readings)
                if sum(len(row) for row in text_evidence) > 24_000:
                    raise ValueError("Text evidence exceeds limit")
                if private_value is not None:
                    if isinstance(private_value, bytes):
                        private_image_png = private_value
                    elif (isinstance(private_value, list) and 0 < len(private_value) <= MAX_PRIVATE_FRAMES and all(
                            isinstance(frame, tuple) and len(frame) == 2 and isinstance(frame[0], str)
                            and isinstance(frame[1], bytes) for frame in private_value)):
                        private_frames = tuple(private_value)
                    else:
                        regional_frames, text_evidence = (), ()
                        private_observation_lease = None
                        result = {
                            "observation": {
                                "status": "unavailable",
                                "failure": {
                                    "code": "invalid_visual_evidence",
                                    "message": "The private visual evidence was invalid.",
                                    "retryable": False,
                                },
                                "action_authorized": False,
                            }
                        }
                private_value = None
                if len(private_frames) + len(regional_frames) + bool(private_image_png) > MAX_PRIVATE_FRAMES:
                    raise ValueError("Visual evidence exceeds frame limit")
            finish_receipt("returned", result)
            if isinstance(result, dict):
                result_object = result
            elif isinstance(result, str):
                try:
                    parsed_result = json.loads(result)
                except (TypeError, ValueError):
                    parsed_result = None
                if isinstance(parsed_result, dict):
                    result_object = parsed_result
            if name == "vault.maintenance" and result_object is not None:
                ex.ctx["_maintenance_snapshot"] = result_object
            if name == "source.handoff":
                source_id = str(ex.ctx.get("handoff_source_id", ""))
                if not source_id and isinstance(result, str):
                    match = re.search(
                        r"source://([0-9a-fA-F-]{36})(?![0-9a-fA-F-])",
                        result,
                    )
                    source_id = match.group(1).lower() if match else ""
                caller_run_id = str(
                    (ex.ctx.get("params") or {}).get("created_by_run_id", "")
                    if isinstance(ex.ctx.get("params"), dict)
                    else ""
                )
                if source_id:
                    ex.ctx["handoff_source_id"] = source_id
                    if caller_run_id:
                        INDEX.bind_continuation_handoff(caller_run_id, source_id)
            observation = (
                result
                if isinstance(result, str)
                else json.dumps(result, sort_keys=True, default=str)
            )
        except asyncio.CancelledError:
            capability_cancel.set()
            finish_receipt("interrupted", "Tool interrupted; outcome unknown; do not replay")
            ex.trace.append({
                "tool": name, "args": public_args, "sig": call_sig,
                "obs": INTERRUPTED, "interrupted": True, "must_not_replay": True,
            })
            emit_tool_result(f"{name} interrupted", INTERRUPTED, "interrupted")
            raise
        except Exception as exc:  # noqa: BLE001
            private_image_png, private_frames = None, ()
            regional_frames, text_evidence = (), ()
            private_observation_lease = None
            # Failed receipt persistence must end the activation. It
            # cannot be converted into a model-retryable Tool error.
            if ex.ctx.get("_receipt_covered") and (not receipt_started or not receipt_finished):
                if receipt_started:
                    finish_receipt("error", f"Tool error: {exc}")
                raise
            observation = f"Tool error: {exc}"
            call_status = "error"
        finally:
            ex.ctx.pop("_regional_ocr_owner", None)
            ex.ctx.pop(OBSERVATION_CONTEXT_FIELD, None)
            ex.ctx.pop("_nested_capability", None)
    ex.response_observation_lease = None
    entry = {"tool": name, "args": public_args, "obs": observation[:600], "sig": call_sig}
    if blocked is not None:
        entry.update(blocked[1])
    if name == "vault.propose":
        required = ex.ctx.pop("_proposal_read_prerequisite", None)
        if call_status == "returned" and required:
            entry["proposal_read_prerequisite"] = required
    completion_evidence = computer_completion_evidence(
        name, result_object, image_attached=bool(private_image_png),
    )
    if completion_evidence is not None:
        entry["completion_evidence"] = completion_evidence
    if (ex.ctx.get("_receipt_covered") and receipt_finished and call_status == "returned"
            and reflex_proposal == {"name": name, "args": args}):
        # Only the actual receipt-bound result can silence a command reply.
        # Informational reflexes and failed/uncertain effects remain spoken.
        verified = (
            isinstance(result_object, dict) and result_object.get("status") == "completed"
            and result_object.get("delivery") == "verified"
            if name in {"lights.set", "tv.control"} else
            name in {"media.pause", "application.launch", "session.unlock"}
            and (completion_evidence or {}).get("verified") is True
        )
        if verified:
            ex.ctx["_reflex_command_verified"] = True
            # The command reply reports this exact readback (e.g. TV volume).
            ex.ctx["_reflex_command_result"] = result_object
            callback = ex.ctx.get("_verified_command")
            if callback is not None and not asyncio.current_task().cancelling():
                foreground_checkpoint(ex.interruption_event, ex.ctx)
                await callback(name, ex.ctx["run_id"])
    if name == "computer.observe" and isinstance(result_object, dict):
        observed = result_object.get("observation") or {}
        failure = observed.get("failure") if isinstance(observed, dict) else None
        if (isinstance(failure, dict) and failure.get("code") == "target_ambiguous"
                and ex.task.kind != "agent"):
            # The owner must identify one window. Rewording this same
            # observation or inspecting an unrelated pane cannot do so.
            # Retain the real failure and finish with the clarification.
            # The native Executive may resolve the ambiguity in its next
            # step; read-only failure dispatched no input to preserve.
            ex.allowed = ["task.complete"]
    if name == "tv.control" and (not isinstance(result_object, dict)
                                 or (result_object.get("status") == "failed"
                                     and result_object.get("correction_allowed") is not True)):
        # The TV adapter has already exhausted its bounded transport/read
        # attempt. Preserve the failure and end this turn's effects.
        ex.ctx["_tv_control_failed"] = True
        ex.allowed = ["task.complete"]
    if name == "media.acquire" and (not isinstance(result_object, dict)
                                    or result_object.get("status") != "completed"
                                    or result_object.get("delivery") != "verified"):
        # Registration can persist before transport loss. The adapter reconciles
        # once; a failed/unknown receipt ends this activation's effects.
        ex.ctx["_media_acquire_failed"] = True
        ex.allowed = ["task.complete"]
    if name in {"application.launch", "media.pause"} and not (completion_evidence or {}).get("verified"):
        # The capability owns its bounded wait. Failure or uncertainty ends
        # effects; a verified launch may continue the owner's procedure.
        ex.allowed = ["task.complete"]
    if name in {"computer.act", "window.activate", "window.place", "session.unlock"}:
        if (result_object is not None and result_object.get("status") != "completed"
                and result_object.get("correction_allowed") is not True):
            # A terminal input failure cannot become another attempted
            # click or a different outcome. Preserve the actual error for
            # the final public response instead of inviting more Tools.
            ex.allowed = ["task.complete"]
    if name == "computer.act" or (name == "application.launch" and args.get("url")):
        # Execution-local state excludes imported or prior-run traces.
        # A later failed action invalidates the earlier action basis.
        ex.latest_action_evidence = (
            completion_evidence
            if isinstance(completion_evidence, dict)
            and completion_evidence.get("verified") is True
            else None
        )
    if (name in {"computer.act", "computer.observe"} and private_image_png
            and isinstance(completion_evidence, dict)
            and completion_evidence.get("verified") is True
            and ex.latest_action_evidence is not None
            and completion_evidence.get("target") == ex.latest_action_evidence.get("target")):
        ex.pending_response_observation = completion_evidence
    if (
        name == "computer.observe" and private_image_png
        and isinstance(completion_evidence, dict)
        and completion_evidence.get("verified") is True
        and completion_evidence.get("target", {}).get("kind") == "application"
        and isinstance(private_observation_lease, dict)
        and getattr(private_observation_lease.get("capture"), "image_png", None) == private_image_png
    ):
        ex.pending_observation_lease = private_observation_lease
    private_observation_lease = None
    ex.trace.append(entry)
    context_refs = ex.ctx.pop("_last_context_refs", []) if name in {"vault.read", "vault.search"} else []
    activity_refs = [*context_refs, *ex.ctx.pop("_last_activity_refs", [])]
    ex.ctx.setdefault("_context_refs", []).extend(ref for ref in context_refs if ref not in ex.ctx.get("_context_refs", []))
    publish_working_progress(ex.ctx, "running")
    emit_tool_result(f"{name} returned", result_object if result_object is not None else observation, call_status)
    if ex.ctx.pop("_capability_cancelled_after_commit", False) or asyncio.current_task().cancelling():
        raise asyncio.CancelledError("Tool outcome retained after cancellation")
    if (
        name == "task.create"
        and result_object is not None
        and result_object.get("waiting_for_result") is True
        and result_object.get("continuation_id")
    ):
        ex.status = "waiting"
        ex.summary = (
            "Waiting for the source-backed result of "
            f"[[{result_object.get('task', '')}]]."
        )
        ex.trace[-1]["continuation_id"] = str(result_object["continuation_id"])
        ex.trace[-1]["wait_boundary"] = True
        ex.done = True
        return CallOutcome("waiting", observation)
    foreground_checkpoint(ex.interruption_event, ex.ctx)
    return CallOutcome("returned", observation, private_image_png, private_frames, regional_frames, text_evidence)
