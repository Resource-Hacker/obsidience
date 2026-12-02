"""Single-shot cloud Knowledge synthesizer for Alexandria and Darwin Tasks.

Runs one tool-less, schema-constrained cloud session (via ``models.cloud``) when
a Knowledge Task selects a cloud session model. Every proposed change is validated
locally and routed exclusively through ``proposals.stage_proposal()`` +
``vault.validate()`` + owner Review; this module never writes Vault Markdown.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import json
from pathlib import PurePosixPath
import re

from ..models import cloud, runtime
from . import okf, proposals
from .links import metadata_ref
from .scope import assert_proposal_scope, execution_scope, knowledge_ancestry
from .source import SourceError, get_source
from .vault import Resolver, iter_notes, load_note

SUPPORTED_TASKS = frozenset({
    "Tasks/curate", "Tasks/improve", "Tasks/merge", "Tasks/link", "Tasks/ingest",
})
_SOURCE_URI_RE = re.compile(r"source://[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_MAX_CANDIDATE_ARTICLES = 10
_MAX_ARTICLE_CHARS = 24_000
_MAX_SOURCE_CHARS = 40_000


def _proposal_schema(max_proposals: int, allowed_actions: list[str]) -> dict:
    edit_item = {
        "type": "object",
        "properties": {"find": {"type": "string"}, "replace": {"type": "string"}},
        "required": ["find", "replace"],
        "additionalProperties": False,
    }
    meta_props = {
        "description": {"type": "string", "maxLength": 500},
        "status": {"type": "string", "enum": ["draft", "stable", "deprecated"]},
        "stale_after": {"type": "string", "maxLength": 64},
        "review_due": {"type": "string", "maxLength": 32},
        "context_role": {"type": "string", "enum": ["constraint", "decision", "inventory", "reference", "working"]},
        "tags": {"type": "array", "maxItems": 12, "items": {"type": "string", "maxLength": 64}},
    }
    proposal_item = {
        "type": "object",
        "properties": {
            "target": {"type": "string", "maxLength": 300},
            "action": {"type": "string", "enum": allowed_actions},
            "title": {"type": "string", "maxLength": 200},
            "body": {"type": "string"},
            "edits": {"type": "array", "maxItems": 12, "items": edit_item},
            "reason": {"type": "string", "maxLength": 400},
            "metadata": {"type": "object", "properties": meta_props, "additionalProperties": False},
        },
        "required": ["target", "action", "title", "body", "edits", "reason", "metadata"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "decision": {"type": "string", "enum": ["propose", "no_change"]},
            "summary": {"type": "string", "maxLength": 1600},
            "evidence": {"type": "array", "maxItems": 8, "items": {"type": "string", "maxLength": 450}},
            "proposals": {"type": "array", "maxItems": max_proposals, "items": proposal_item},
        },
        "required": ["decision", "summary", "evidence", "proposals"],
        "additionalProperties": False,
    }


async def _run_session(system: str, payload: dict, schema: dict, spec, effort: str) -> dict:
    reply = await cloud.session(
        spec, system, json.dumps(payload, ensure_ascii=False, sort_keys=True), schema, effort,
    )
    if reply.finish_reason != "stop":
        raise cloud.CloudSessionError("Cloud synthesis session did not finish cleanly")
    try:
        parsed = json.loads(reply.content)
    except ValueError as exc:
        raise cloud.CloudSessionError("Cloud synthesis returned invalid JSON") from exc
    if not isinstance(parsed, dict) or parsed.get("decision") not in {"propose", "no_change"}:
        raise cloud.CloudSessionError("Cloud synthesis output missing required decision")
    return {
        "decision": parsed["decision"],
        "summary": str(parsed.get("summary") or "").strip()[:1600],
        "evidence": [str(item).strip()[:450] for item in (parsed.get("evidence") or [])
                     if isinstance(item, str) and item.strip()][:8],
        "proposals": list(parsed.get("proposals") or []),
        "cloud_metrics": dict(reply.provider_metrics),
    }


async def curate_memory_handoff(
    source: dict,
    candidate_articles: list[dict],
    allowed_roots: list[str],
    spec,
    effort: str = "medium",
) -> dict:
    """Compare a Hindsight mental-model/observation Source against existing Vault Articles."""
    system = (
        "You are Alexandria curating one immutable Hindsight Source against existing Obsidience Knowledge Articles.\n"
        "Decide `no_change` OR return 1 to 3 minimal, well-placed proposals.\n"
        "Rules:\n"
        "- Target ONLY paths inside `allowed_roots` (exact vault-relative `.md` paths, never `index.md`, `log.md`, or `_staging/`).\n"
        "- Place durable standing owner preferences in `Agents/Executive/Preferences/` when that root is in `allowed_roots`; candidate articles marked `read_only: true` are reference context only so you do not duplicate them or write outside `allowed_roots`.\n"
        "- NEVER dump unrelated items into historical log files, dated incident logs, or create one Article per page item.\n"
        "- Prefer minimal `update` proposals using exact targeted `edits` (`find`/`replace`) on existing Articles over creating duplicates; preserve existing facts, qualifiers, dates, and links.\n"
        "- Cite the exact bound `source.citation` (`source://uuid`) verbatim in the proposed body or reason; do not invent or introduce foreign `source://` URIs.\n"
        "- Populate documentary `metadata` (`tags`, `context_role`, `stale_after`, `review_due`, `description`) only when supported; use `{}` when unchanged.\n"
        "- Skip transient narration, routine confirmations, greetings, credentials, and Agent/Harness runtime internals. Return `no_change` when nothing durable warrants a Knowledge edit."
    )
    payload = {
        "workflow": "curate_memory_handoff", "source": source,
        "allowed_roots": allowed_roots, "candidate_articles": candidate_articles,
    }
    return await _run_session(system, payload, _proposal_schema(3, ["create", "update"]), spec, effort)


async def draft_maintenance(
    kind: str,
    refs: list[str],
    articles: list[dict],
    signals: dict,
    inbound_refs: dict,
    sources: list[dict],
    spec,
    effort: str = "medium",
) -> dict:
    """Draft bounded maintenance proposals for Improve, Merge, or Link."""
    mode = (kind or "improve").strip().lower()
    if mode in {"merge", "possible_duplicate"}:
        actions, max_items = ["update", "archive"], 16
        specific = (
            "Workflow: Merge duplicate ordinary Knowledge Articles.\n"
            "- Confirm the candidates truly cover the same subject; if distinct, return `no_change`.\n"
            "- Pick ONE canonical retained Article and output its complete consolidated `update` (full `body`, preserving every unique accepted fact, date, qualifier, link, and `source://` citation).\n"
            "- For EVERY accepted referring Article in `inbound_refs` pointing to a redundant candidate, emit a minimal `update` using `edits` (`find`/`replace`) redirecting its links to the retained ref.\n"
            "- Emit `action: archive` (empty `body`, `edits: []`) ONLY for distinct redundant candidate(s), NEVER for the retained ref or any candidate with out-of-scope inbound refs.\n"
            "- Never invent facts missing from the candidates."
        )
    elif mode in {"link", "missing_link", "observation_link"}:
        actions, max_items = ["update"], 2
        specific = (
            "Workflow: Link — decide whether a genuine, specific, non-hierarchical semantic/evidence relationship exists.\n"
            "- If endpoints are ancestor/descendant, already directly linked, redundant, or only loosely related by shared words, return `no_change`.\n"
            "- Otherwise emit the smallest directional `update` using exact `edits` (`find`/`replace`) adding one concise contextual sentence with `[[Exact/Article/Ref]]` (or `[Historical observation](source://uuid)` for `observation_link`).\n"
            "- Preserve all existing prose, qualifiers, and links; keep `metadata: {}`."
        )
    else:
        actions, max_items = ["create", "update"], 3
        specific = (
            f"Workflow: Improve (`kind={mode}`).\n"
            "- Handle `source_drift` (reconcile against cited `sources`), `orphan_knowledge` (improve clarity/contextual links), `placeholder_slug` (clean title/prose), `tool_description_drift` (align `metadata.description` with exact registered description in `signals`), `missing_index` (create `signals.index_ref` condensing only supplied accepted children without fake child TOC lists), `broken_reference` (repair only with evidence), and `stale_after`/`review_due` (grounded freshness update without inventing facts).\n"
            "- Choose the smallest coherent edit; prefer exact `edits` (`find`/`replace`) for `update` and full `body` for `create`. Return `no_change` if no grounded fix is warranted."
        )
    system = (
        "You are Alexandria performing one bounded Obsidience Knowledge maintenance task.\n"
        + specific
        + "\n- Never target `index.md`, `log.md`, or `_staging/`. Preserve exact provenance and valid `source://` citations."
    )
    payload = {
        "workflow": "draft_maintenance", "kind": mode, "refs": refs,
        "signals": signals, "inbound_refs": inbound_refs, "articles": articles, "sources": sources,
    }
    return await _run_session(system, payload, _proposal_schema(max_items, actions), spec, effort)


async def draft_ingest(
    handoff_source: dict,
    candidate_articles: list[dict],
    allowed_roots: list[str],
    spec,
    effort: str = "medium",
) -> dict:
    """Transform a Darwin `source.inbox` handoff into minimal coherent Vault Article proposals."""
    system = (
        "You are Alexandria ingesting one immutable Darwin Source Inbox handoff into Obsidience Knowledge.\n"
        "Return `no_change` (if already fully covered) OR 1 to 3 minimal `create`/`update` proposals.\n"
        "Rules:\n"
        "- Target ONLY exact vault-relative `.md` paths inside `allowed_roots` (never `index.md`, `log.md`, or `archive`).\n"
        "- Preserve Darwin's findings, dates, qualifiers, and exact `source://uuid` citations verbatim — never shorten or invent citations or unsupported facts.\n"
        "- Prefer updating an existing relevant Article (using exact `edits` or full `body`) over creating duplicates.\n"
        "- Supply concise human-readable `title` and documentary OKF `metadata` (`description`, `status`, `stale_after`, `tags`, `context_role`, `review_due`) where helpful."
    )
    payload = {
        "workflow": "draft_ingest", "handoff_source": handoff_source,
        "allowed_roots": allowed_roots, "candidate_articles": candidate_articles,
    }
    return await _run_session(system, payload, _proposal_schema(3, ["create", "update"]), spec, effort)


def _read_source_full(citation: str, context: dict) -> dict | None:
    """Read an immutable Source completely through `source.read` so receipts stay attested."""
    from ..capabilities.source.read import execute as source_read

    try:
        doc = get_source(citation)
    except (SourceError, OSError):
        return None
    total = len(doc.get("content") or "")
    offset = 0
    while offset < total or total == 0:
        out = source_read({"source": doc["citation"], "offset": offset, "limit": 12000}, context)
        if out.startswith(("Source unavailable:", "Source read rejected:", "Source is outside", "Invalid ")):
            return None
        offset += 12000
        if total == 0:
            break
    content = str(doc.get("content") or "")
    return {
        "citation": doc["citation"], "source_type": doc.get("source_type", ""),
        "source_ref": doc.get("source_ref", ""), "captured_at": doc.get("captured_at", ""),
        "content_sha256": doc.get("content_sha256", ""), "content": content[:_MAX_SOURCE_CHARS],
        **({"truncated_at": _MAX_SOURCE_CHARS} if len(content) > _MAX_SOURCE_CHARS else {}),
    }


def _read_article_full(ref: str, context: dict, inbound: list[str] | None = None) -> dict | None:
    """Read an accepted Article completely through `vault.read`, recording full receipts."""
    from ..capabilities.vault.read import execute as vault_read

    note = load_note(metadata_ref(ref) + ".md")
    if note is None:
        return None
    out = vault_read({"ref": note.ref}, context)
    if out.startswith(("Note not found", "Invalid ", "Agent scope", "Article read cancelled")):
        return None
    for _ in range(32):
        receipt = (context.get("_article_reads") or {}).get(note.ref, {})
        if receipt.get("complete") is True:
            break
        ranges, view_sha = receipt.get("ranges") or [], receipt.get("view_sha256")
        if not ranges or not view_sha:
            break
        if vault_read({"ref": note.ref, "offset": ranges[0][1], "expected_sha256": view_sha}, context).startswith(
            ("Article view changed", "Invalid ", "Note not found")
        ):
            return None
    return {
        "ref": note.ref, "path": note.path, "title": note.title, "kind": note.kind,
        "meta": {k: v for k, v in note.meta.items() if k in {
            "description", "article_status", "stale_after", "review_due", "tags", "context_role",
        }},
        "body": note.body[:_MAX_ARTICLE_CHARS],
        **({"truncated_at": _MAX_ARTICLE_CHARS} if len(note.body) > _MAX_ARTICLE_CHARS else {}),
        **({"inbound_refs": list(inbound)} if inbound is not None else {}),
    }


def _allowed_roots(agent, *, exclude_agents: bool = False) -> list[str]:
    roots: list[str] = []
    for raw in (agent.meta.get("knowledge") or []) if agent else []:
        ref = metadata_ref(str(raw))
        if not ref:
            continue
        p = PurePosixPath(ref)
        folder = str(p.parent) if p.stem.casefold() == p.parent.name.casefold() else ref
        if folder and folder != "." and folder not in roots:
            roots.append(folder)
    if agent and not exclude_agents:
        own = agent.ref.rsplit("/", 1)[0]
        if own and own not in roots:
            roots.append(own)
    return roots


def _search_queries_from_text(title: str, content: str) -> list[str]:
    headings = [re.sub(r"\s+", " ", h).strip() for h in re.findall(r"(?m)^#{1,3}\s+(.+)$", content)]
    queries: list[str] = []
    for item in [title, *headings[:3]]:
        cleaned = re.sub(r"source://\S+|\[\[|\]\]", "", item).strip()[:160]
        if len(cleaned) >= 3 and cleaned not in queries:
            queries.append(cleaned)
    if not queries and (snippet := " ".join(content.split()[:18])[:160]):
        queries.append(snippet)
    return queries[:3]


def _search_and_read(title: str, content: str, context: dict, *, limit: int = _MAX_CANDIDATE_ARTICLES) -> list[dict]:
    from ..capabilities.vault.search import execute as vault_search

    hit_refs: list[str] = []
    for query in _search_queries_from_text(title, content):
        vault_search({"query": query}, context)
        for ref in (context.get("_vault_searches") or {}).get(query, {}).get("refs", []):
            if ref not in hit_refs:
                hit_refs.append(ref)
    articles: list[dict] = []
    for ref in hit_refs[:limit]:
        if (art := _read_article_full(ref, context)) is not None:
            articles.append(art)
    return articles


def _inbound_map(refs: list[str], res: Resolver, notes: list) -> dict[str, list[str]]:
    found: dict[str, set[str]] = {metadata_ref(r): set() for r in refs}
    for note in notes:
        if note.ref.startswith(("_", ".")):
            continue
        for raw in note.links:
            resolved = res.resolve(raw)
            if resolved and resolved.ref in found and resolved.ref != note.ref:
                found[resolved.ref].add(note.ref)
    return {key: sorted(val) for key, val in found.items()}


def _apply_edits(original: str, edits: list[dict]) -> str:
    body = original
    for edit in edits:
        if not isinstance(edit, dict):
            raise ValueError("edit entry must be an object")
        find, repl = edit.get("find"), edit.get("replace")
        if not isinstance(find, str) or not find or not isinstance(repl, str):
            raise ValueError("each edit requires nonempty find and string replace")
        hits = body.count(find)
        if hits != 1:
            raise ValueError(f"edit snippet matched {hits} times (expected exactly 1)")
        body = body.replace(find, repl, 1)
    return body


def _filter_metadata(raw_meta: object, task_ref: str, context: dict) -> dict:
    if not isinstance(raw_meta, dict) or not raw_meta or task_ref == "Tasks/link":
        return {}
    if context.get("event") == "observations.memory.ready":
        admitted = set(getattr(proposals, "MEMORY_PROMOTION_METADATA_FIELDS", frozenset())) - {"kind"}
    else:
        admitted = set(proposals.PROPOSAL_METADATA_FIELDS) - {"article_status"}
    return {
        key: value for key, value in raw_meta.items()
        if key in admitted and value not in (None, "", [])
        and (key != "stale_after" or okf.is_timestamp(value))
    }


def _prepare_stage_args(raw: dict, task_ref: str, context: dict) -> dict:
    target = metadata_ref(str(raw.get("target") or ""))
    if not target or target.startswith(("_", ".")) or ".." in target:
        raise ValueError(f"invalid proposal target: {target!r}")
    if not target.endswith(".md"):
        target += ".md"
    if okf.is_reserved(target):
        raise ValueError(f"reserved OKF document cannot be proposed as an Article: {target}")
    action = str(raw.get("action") or "").strip().lower()
    if action not in {"create", "update", "archive"} or (task_ref == "Tasks/ingest" and action == "archive"):
        raise ValueError(f"invalid action for {task_ref}: {action}")
    edits = raw.get("edits") if isinstance(raw.get("edits"), list) else []
    body = "" if action == "archive" else str(raw.get("body") or "")
    use_native_edits = False
    if action == "update":
        existing = load_note(target)
        if existing is None:
            raise ValueError(f"update target does not exist: {target}")
        if edits:
            # Verify locally before staging; pass native `edits` when proposals.apply_body_edits exists.
            patched = _apply_edits(existing.body, edits)
            if not patched.strip():
                raise ValueError(f"update proposal for {target} has empty body")
            if hasattr(proposals, "apply_body_edits"):
                use_native_edits = True
            else:
                body = patched
        elif not body.strip():
            raise ValueError(f"update proposal for {target} has empty body")
    elif action == "create" and not body.strip():
        raise ValueError(f"create proposal for {target} requires a nonempty body")
    args: dict = {"target": target, "action": action, "reason": str(raw.get("reason") or "")[:400]}
    if use_native_edits:
        args["edits"] = [{"find": e["find"], "replace": e["replace"]} for e in edits]
    elif action != "archive":
        args["body"] = body
    if title := str(raw.get("title") or "").strip():
        args["title"] = title[:200]
    if meta := _filter_metadata(raw.get("metadata"), task_ref, context):
        args["metadata"] = meta
    return args


def _stage_all_validated(raw_proposals: list[dict], task_ref: str, params: dict, context: dict,
                         res: Resolver, *, inbound_refs: dict[str, list[str]] | None = None) -> list[dict]:
    prepared = [_prepare_stage_args(item, task_ref, context) for item in raw_proposals]
    if task_ref == "Tasks/merge":
        candidates = {metadata_ref(ref) + ".md" for ref in (params.get("candidate_refs") or [])}
        prepared = [
            *[p for p in prepared if p["action"] == "update" and p["target"] in candidates],
            *[p for p in prepared if p["action"] == "update" and p["target"] not in candidates],
            *[p for p in prepared if p["action"] not in {"update", "archive"}],
            *[p for p in prepared if p["action"] == "archive"],
        ]
        updated = {p["target"] for p in prepared if p["action"] == "update"}
        archived = {p["target"] for p in prepared if p["action"] == "archive"}
        for item in prepared:
            if item["action"] != "archive":
                continue
            ref = item["target"].removesuffix(".md")
            missing = [src for src in (inbound_refs or {}).get(ref, [])
                       if (src + ".md") not in updated and (src + ".md") not in archived]
            if missing:
                raise ValueError(f"Merge archive for {ref} is missing redirect updates: {', '.join(missing)}")
    # Dry-run every proposal before touching `_staging/` so invalid drafts leave zero partial files.
    dry_ctx = deepcopy(context)
    for item in prepared:
        assert_proposal_scope(item["target"], dry_ctx, res)
        proposals.stage_proposal(item, dry_ctx, validate_only=True)
        if task_ref == "Tasks/merge" and item["action"] == "update":
            candidates = {metadata_ref(r) + ".md" for r in (params.get("candidate_refs") or [])}
            if item["target"] in candidates:
                final_body = (
                    _apply_edits(load_note(item["target"]).body, item["edits"])
                    if item.get("edits") else item.get("body", "")
                )
                dry_ctx.setdefault("_merge_retained_updates", {})[item["target"]] = hashlib.sha256(
                    final_body.strip().encode()
                ).hexdigest()
    staged: list[dict] = []
    for item in prepared:
        assert_proposal_scope(item["target"], context, res)
        staged.append(proposals.stage_proposal(item, context))
    return staged


async def run_cloud_knowledge_task(
    task_ref: str,
    params: dict,
    context: dict,
    spec,
    effort: str = "medium",
) -> dict | None:
    """Execute one supported Knowledge Task via cloud synthesis, or return None for local fallback."""
    if task_ref not in SUPPORTED_TASKS or not runtime.is_cloud(getattr(spec, "id", spec) if spec else ""):
        return None
    from ..capabilities.task.complete import execute as task_complete
    from ..capabilities.vault.validate import execute as vault_validate
    from ..execution.completion import staged_proposal_states

    params = dict(params or {})
    snapshot = iter_notes()
    res = Resolver(snapshot)
    try:
        agent, readable = execution_scope(context, res)
    except PermissionError:
        return None

    bound_citations: list[str] = []
    inbound: dict[str, list[str]] = {}
    draft: dict | None = None

    try:
        if task_ref == "Tasks/curate":
            if context.get("event") != "observations.memory.ready" and not params.get("source_citation"):
                return None  # Scheduled maintenance scan stays on deterministic vault.maintenance + task.create.
            source_doc = await asyncio.to_thread(_read_source_full, str(params.get("source_citation") or ""), context)
            if source_doc is None:
                return None
            bound_citations.append(source_doc["citation"])
            articles = await asyncio.to_thread(_search_and_read, source_doc.get("source_ref", ""), source_doc["content"], context)
            seen_curate = {art["ref"] for art in articles}
            for note in snapshot:
                if note.ref.startswith("Agents/Executive/Preferences/") and note.kind == "knowledge" and note.ref not in seen_curate:
                    if note.ref in readable:
                        if (pref_art := await asyncio.to_thread(_read_article_full, note.ref, context)) is not None:
                            articles.append(pref_art)
                    else:
                        articles.append({
                            "ref": note.ref, "path": note.path, "title": note.title,
                            "kind": note.kind, "body": note.body[:4000], "read_only": True,
                        })
            roots = _allowed_roots(agent, exclude_agents=context.get("event") == "observations.memory.ready")
            draft = await curate_memory_handoff(source_doc, articles, roots, spec, effort)

        elif task_ref == "Tasks/ingest":
            citation = str(params.get("source_citation") or params.get("source_id") or "")
            handoff = await asyncio.to_thread(_read_source_full, citation, context) if citation else None
            if handoff is None:
                return None
            bound_citations.append(handoff["citation"])
            articles = await asyncio.to_thread(_search_and_read, handoff.get("source_ref", ""), handoff["content"], context)
            draft = await draft_ingest(handoff, articles, _allowed_roots(agent), spec, effort)

        elif task_ref in {"Tasks/improve", "Tasks/merge", "Tasks/link"}:
            obs_source, article_ref = str(params.get("observation_source") or ""), str(params.get("article_ref") or "")
            if task_ref == "Tasks/link" and obs_source and article_ref:
                src_doc = await asyncio.to_thread(_read_source_full, obs_source, context)
                art = await asyncio.to_thread(_read_article_full, article_ref, context)
                if src_doc is None or art is None:
                    return None
                bound_citations.append(src_doc["citation"])
                draft = await draft_maintenance(
                    "observation_link", [art["ref"]], [art],
                    dict(params.get("candidate_signals") or {}), {}, [src_doc], spec, effort,
                )
            else:
                refs = [metadata_ref(str(r)) for r in (params.get("candidate_refs") or []) if str(r).strip()]
                if not refs and task_ref == "Tasks/improve":
                    if single := metadata_ref(str(params.get("target") or params.get("ref") or "")):
                        refs = [single]
                if not refs or (task_ref == "Tasks/merge" and len(refs) < 2) or any(r not in readable for r in refs):
                    return None
                if task_ref == "Tasks/link" and len(refs) == 2:
                    ancestors = knowledge_ancestry(res)
                    if refs[0] in ancestors.get(refs[1], ()) or refs[1] in ancestors.get(refs[0], ()):
                        for ref in refs:
                            await asyncio.to_thread(_read_article_full, ref, context)
                        draft = {
                            "decision": "no_change",
                            "summary": f"[[{refs[0]}]] and [[{refs[1]}]] are already connected by native hierarchy.",
                            "evidence": [f"[[{refs[0]}]]", f"[[{refs[1]}]]"], "proposals": [],
                            "cloud_metrics": {"short_circuited": "native_hierarchy"},
                        }
                if draft is None:
                    inbound = _inbound_map(refs, res, snapshot)
                    articles, seen_refs = [], set()
                    for ref in refs:
                        art = await asyncio.to_thread(_read_article_full, ref, context, inbound.get(ref, []))
                        if art is None:
                            return None
                        articles.append(art)
                        seen_refs.add(art["ref"])
                    signals = dict(params.get("candidate_signals") or {})
                    kind = str(params.get("candidate_kind") or task_ref.split("/", 1)[1])
                    if task_ref == "Tasks/merge":
                        out_of_scope = sorted({r for rs in inbound.values() for r in rs if r not in readable})
                        if out_of_scope:
                            signals["out_of_scope_inbound"] = out_of_scope
                        for ref in sorted({r for rs in inbound.values() for r in rs if r in readable and r not in seen_refs}):
                            if (art := await asyncio.to_thread(_read_article_full, ref, context)) is not None:
                                articles.append(art)
                                seen_refs.add(art["ref"])
                    elif task_ref == "Tasks/improve" and kind == "tool_description_drift":
                        from ..capabilities.registry import DESCRIPTIONS
                        signals["registered_descriptions"] = {
                            t: DESCRIPTIONS[t]
                            for ref in refs if ref.startswith("Tools/") and (t := ref.split("/", 1)[1]) in DESCRIPTIONS
                        }
                    elif task_ref == "Tasks/improve" and kind == "orphan_knowledge" and articles:
                        neighbors = await asyncio.to_thread(
                            _search_and_read, articles[0]["title"], articles[0]["body"], context, limit=4,
                        )
                        for art in neighbors:
                            if art["ref"] not in seen_refs:
                                articles.append({**art, "neighbor_context": True})
                                seen_refs.add(art["ref"])
                    cited_uris = list(dict.fromkeys(
                        uri for art in articles for uri in _SOURCE_URI_RE.findall(art.get("body", ""))
                    ))[:6]
                    sources = [doc for uri in cited_uris
                               if (doc := await asyncio.to_thread(_read_source_full, uri, context)) is not None]
                    draft = await draft_maintenance(kind, refs, articles, signals, inbound, sources, spec, effort)
    except (cloud.CloudSessionError, TimeoutError, asyncio.TimeoutError):
        return None

    if draft is None:
        return None
    staged: list[dict] = []
    if draft["decision"] == "propose" and draft["proposals"]:
        try:
            staged = await asyncio.to_thread(
                _stage_all_validated, draft["proposals"], task_ref, params, context, res, inbound_refs=inbound,
            )
        except (ValueError, PermissionError):
            return None  # Dry-run failed before mutating `_staging/`; fall back cleanly to local model.

    validation_summary = await asyncio.to_thread(vault_validate, {}, context)
    pending, approved, rejected = staged_proposal_states(context)
    status, outcome = (
        ("review", "changed") if pending else
        ("completed", "changed") if approved else
        ("failed", "") if rejected else
        ("completed", "no_change")
    )
    read_complete = {
        ref for ref, rec in (context.get("_article_reads") or {}).items()
        if isinstance(rec, dict) and rec.get("complete") is True
    }
    unread_search = {
        ref for row in (context.get("_vault_searches") or {}).values()
        for ref in (row.get("refs") or []) if ref not in read_complete
    }
    evidence = list(dict.fromkeys(bound_citations))
    for item in draft.get("evidence") or []:
        if ("[[" in item and not any(ref in item for ref in read_complete)) or any(r in item for r in unread_search):
            continue
        if item not in evidence and len(evidence) < 7:
            evidence.append(item[:450])
    if not evidence:
        evidence = [f"[[{ref}]]" for ref in sorted(read_complete)[:4]] or [f"Checked {task_ref}; {validation_summary[:200]}"]

    summary = draft.get("summary") or (
        f"Staged {len(staged)} proposal(s) via cloud synthesis." if staged else f"No change warranted for {task_ref}."
    )
    complete_args = {"status": status, "summary": summary[:2000], "evidence": evidence[:8],
                     **({"outcome": outcome} if outcome else {})}
    completion = await asyncio.to_thread(task_complete, complete_args, context)
    if not completion.get("accepted"):
        if not staged:
            return None
        status, outcome = "failed", ""
        summary = f"Cloud synthesis staged {len(staged)} proposal(s) but completion check failed: {completion.get('error')}"
    else:
        status, outcome = completion["status"], completion.get("outcome", outcome)
        summary, evidence = completion["summary"], list(completion.get("evidence") or evidence)
    context["completion"] = {"status": status, "outcome": outcome, "summary": summary, "evidence": evidence}
    return {
        "status": status, "outcome": outcome, "summary": summary,
        "proposals": staged, "evidence": evidence,
        "cloud_metrics": {**draft.get("cloud_metrics", {}), "validation": validation_summary[:400]},
    }
