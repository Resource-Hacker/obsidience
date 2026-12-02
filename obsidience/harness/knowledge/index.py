"""SQLite index: notes table + FTS5 + embeddings (brute-force cosine, fine at vault scale).

Embeddings come from the local EmbeddingGemma 2 service (one resident model,
shared with Hindsight); this module applies the model's task prefixes.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import re
import sqlite3
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timezone
from functools import cache
from pathlib import Path

import numpy as np

from ..config import CONFIG
from .format import TASK_RUNTIME_FIELDS
from .links import metadata_ref
from .tasks import (
    CANONICAL_TASK_BY_PATH,
    TASK_TAXONOMY_BY_PATH,
    TASK_TAXONOMY_NODES,
    child_ids,
    node_id,
    task_triggers,
)
from .vault import Note, Resolver, expand_primitive, iter_notes

_SCHEMA = """
CREATE TABLE IF NOT EXISTS owner_commands(
  request_id TEXT PRIMARY KEY, digest TEXT NOT NULL, turn_id TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL DEFAULT 'admitted', run_id TEXT, summary TEXT
);
CREATE TABLE IF NOT EXISTS memory_deliveries(
  id TEXT PRIMARY KEY, bank TEXT NOT NULL, content_hash TEXT NOT NULL,
  payload TEXT NOT NULL, state TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_promotions(
  bank TEXT NOT NULL, memory_id TEXT NOT NULL, content_hash TEXT NOT NULL,
  PRIMARY KEY(bank,memory_id)
);
CREATE TABLE IF NOT EXISTS memory_handoffs(
  source_ref TEXT PRIMARY KEY, content_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_retries(
  operation_id TEXT PRIMARY KEY, attempted_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS notes(
  ref TEXT PRIMARY KEY, path TEXT, title TEXT, kind TEXT, mtime REAL,
  hash TEXT, meta TEXT, links TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
  ref UNINDEXED, title, tags, description, ref_text, body, tokenize='porter unicode61'
);
CREATE TABLE IF NOT EXISTS embeddings(
  ref TEXT NOT NULL, chunk INTEGER NOT NULL DEFAULT 0, hash TEXT, dim INTEGER, vec BLOB,
  PRIMARY KEY(ref,chunk)
);
CREATE TABLE IF NOT EXISTS runs(
  id TEXT PRIMARY KEY, task_ref TEXT, objective TEXT NOT NULL DEFAULT '',
  agent TEXT, started REAL, finished REAL,
  status TEXT, summary TEXT, trace TEXT,
  runbook_ref TEXT, runbook_sha256 TEXT, reasoning_effort TEXT, model TEXT, activation_id TEXT
);
CREATE INDEX IF NOT EXISTS runs_started_order ON runs(started DESC,id DESC);
CREATE INDEX IF NOT EXISTS runs_activation_finished ON runs(activation_id,task_ref,finished);
CREATE TABLE IF NOT EXISTS review_notifications(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('pending','acknowledged','resolved')),
  created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS task_runtime(
  task_ref TEXT PRIMARY KEY,
  state TEXT NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS task_activations(
  id TEXT PRIMARY KEY, task_ref TEXT NOT NULL, activation_key TEXT NOT NULL,
  state TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
  UNIQUE(task_ref,activation_key)
);
CREATE INDEX IF NOT EXISTS task_activations_task ON task_activations(task_ref,created_at);
CREATE TABLE IF NOT EXISTS tool_receipt_runs(
  run_id TEXT PRIMARY KEY, task_ref TEXT NOT NULL, params_sha256 TEXT NOT NULL,
  started REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tool_receipts(
  run_id TEXT NOT NULL REFERENCES tool_receipt_runs(run_id), call_id TEXT NOT NULL,
  step INTEGER NOT NULL, tool TEXT NOT NULL, signature TEXT NOT NULL,
  read_only INTEGER NOT NULL CHECK(read_only IN (0,1)),
  tool_ref TEXT NOT NULL, tool_sha256 TEXT NOT NULL,
  status TEXT NOT NULL, started REAL NOT NULL, finished REAL,
  duration_ms REAL, result_sha256 TEXT NOT NULL DEFAULT '',
  result_chars INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(run_id,call_id), UNIQUE(run_id,step)
);
CREATE INDEX IF NOT EXISTS tool_receipts_started_order ON tool_receipts(started DESC,run_id,step);
CREATE TABLE IF NOT EXISTS trace_events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, entry TEXT NOT NULL,
  encoded_bytes INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS source_evidence(
  id TEXT PRIMARY KEY, path TEXT UNIQUE NOT NULL, source_type TEXT NOT NULL,
  source_ref TEXT NOT NULL, media_type TEXT NOT NULL, captured_at TEXT NOT NULL,
  content_sha256 TEXT NOT NULL, material_sha256 TEXT UNIQUE NOT NULL,
  material BLOB NOT NULL, created_at REAL NOT NULL,
  event_key TEXT, event_dispatched_at REAL,
  origin_source_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS source_event_receipts ON source_evidence(event_key,event_dispatched_at);
CREATE INDEX IF NOT EXISTS source_ref_versions ON source_evidence(source_ref,created_at);
CREATE TABLE IF NOT EXISTS conversations(
  id TEXT PRIMARY KEY, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS conversation_state(
  key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conversation_turns(
  id TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL REFERENCES conversations(id),
  sequence INTEGER NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
  source TEXT NOT NULL CHECK(source IN ('text', 'realtime')),
  text TEXT NOT NULL,
  run_id TEXT,
  reply_to TEXT,
  state TEXT NOT NULL CHECK(state IN ('final', 'failed', 'interrupted')),
  created_at REAL NOT NULL,
  UNIQUE(conversation_id, sequence)
);
CREATE INDEX IF NOT EXISTS conversation_turns_order
  ON conversation_turns(conversation_id, sequence);
CREATE TABLE IF NOT EXISTS task_continuations(
  id TEXT PRIMARY KEY,
  caller_task_ref TEXT NOT NULL,
  caller_run_id TEXT NOT NULL UNIQUE,
  target_task_ref TEXT NOT NULL,
  target_activation_key TEXT NOT NULL,
  objective TEXT NOT NULL,
  conversation_id TEXT NOT NULL DEFAULT '',
  reply_to_turn_id TEXT NOT NULL DEFAULT '',
  reply_source TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL,
  handoff_source_id TEXT NOT NULL DEFAULT '',
  ingest_run_id TEXT NOT NULL DEFAULT '',
  result TEXT NOT NULL DEFAULT '{}',
  resumed_run_id TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  await_publication INTEGER NOT NULL DEFAULT 1,
  UNIQUE(target_task_ref, target_activation_key)
);
CREATE INDEX IF NOT EXISTS task_continuations_ready
  ON task_continuations(status, created_at);
CREATE TABLE IF NOT EXISTS review_decisions(
  proposal_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  task_ref TEXT NOT NULL,
  target TEXT NOT NULL,
  decision TEXT NOT NULL CHECK(decision IN ('approved', 'rejected')),
  decided_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS review_decisions_run
  ON review_decisions(run_id, decided_at);
CREATE TABLE IF NOT EXISTS deferred_observation_finalizations(
  conversation_id TEXT PRIMARY KEY,
  session_boundary TEXT NOT NULL,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  last_error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS maintenance_dispositions(
  task_ref TEXT,
  candidate_key TEXT,
  candidate_revision TEXT,
  run_id TEXT,
  updated_at TEXT,
  PRIMARY KEY(task_ref, candidate_key, candidate_revision)
);
"""

_embed_client = None
_embed_lock = threading.Lock()


def namespace_title(segment: str) -> str:
    """Human title for a generated Tool namespace index; callable leaves stay exact."""
    return segment[:1].upper() + segment[1:]


def callable_namespace(name: str) -> str:
    """Library grouping, independent of the callable's exact stable identity."""
    return name.rsplit(".", 1)[0]


def _meta_links(value) -> list[str]:
    if not value:
        return []
    return [str(item) for item in (value if isinstance(value, list) else [value])]


class _BindingResolver(Resolver):
    """Binding presentation accepts only unique full Article paths."""

    def __init__(self, notes: list[Note]):
        super().__init__(notes)
        counts = Counter(note.ref.casefold() for note in notes)
        self.ambiguous = {ref for ref, count in counts.items() if count > 1}

    def resolve(self, target: str) -> Note | None:
        ref = metadata_ref(target)
        if "/" not in ref or ref.startswith("@") or ref.casefold() in self.ambiguous:
            return None
        note = super().resolve(ref)
        return note if note and note.ref.casefold() == ref.casefold() else None


def _binding_shortcuts(notes: list[Note], direct_links: list[dict]) -> list[dict]:
    """Explain typed binding paths without altering stored links or authority."""
    from ..capabilities.registry import ALWAYS_ALLOWED, contract_error
    from .dependencies import agent_dependencies, resolve_dependencies, select_runbook

    res = _BindingResolver(notes)
    direct = {(link["source"], link["target"]) for link in direct_links}
    shortcuts: dict[tuple[str, str, str], dict] = {}

    def exact(value, kind: str) -> Note | None:
        refs = _meta_links(value)
        note = res.resolve(refs[0]) if len(refs) == 1 else None
        return note if note and note.kind == kind else None

    def scope(value) -> str | None:
        agent = exact(value, "agent")
        return agent.ref if agent else None

    def add(source: str, target: str, relation: str, via: list[str], agent: str | None) -> None:
        if source == target or (source, target) in direct:
            return
        edge = {"source": source, "target": target, "derived": True,
                "relation": relation, "via": via, **({"for_agent": agent} if agent else {})}
        key = (source, target, agent or "")
        previous = shortcuts.get(key)
        if previous is None or (len(via), via, relation) < (
            len(previous["via"]), previous["via"], previous["relation"],
        ):
            shortcuts[key] = edge

    paired: dict[str, Note] = {}
    pair_counts: Counter[str] = Counter()
    for skill in notes:
        if skill.kind != "skill" or skill.children or skill.meta.get("tools"):
            continue
        tool = exact(skill.meta.get("tool"), "tool")
        if tool and not tool.children:
            paired[skill.ref] = tool
            pair_counts[tool.ref] += 1
    paired = {skill: tool for skill, tool in paired.items() if pair_counts[tool.ref] == 1}

    # Paths are supplied by the same pure hierarchy expansion used at execution.
    # Ancestors supply shared guidance, but their unselected siblings never do.
    bindings: dict[str, list[tuple[Note, Note, list[str]]]] = {}
    runbooks = [note for note in notes if note.kind == "runbook"]
    for runbook in runbooks:
        agent = scope(runbook.meta.get("for_agent"))
        if runbook.meta.get("for_agent") and not agent:
            continue
        paths: dict[str, list[str]] = {}
        parts, error = expand_primitive(runbook, res, "runbook", paths=paths)
        if error or any(part.meta.get("tools") for part in parts):
            continue
        bindings[runbook.ref] = []
        for part in parts:
            for raw in _meta_links(part.meta.get("skills")):
                skill = exact(raw, "skill")
                if not skill:
                    continue
                skill_paths: dict[str, list[str]] = {}
                skills, error = expand_primitive(skill, res, "skill", paths=skill_paths)
                if error:
                    continue
                for leaf in skills:
                    tool = paired.get(leaf.ref)
                    if not tool:
                        continue
                    path = paths[part.ref] + skill_paths[leaf.ref]
                    bindings[runbook.ref].append((leaf, tool, path))
                    add(runbook.ref, tool.ref, "uses_tool", path[1:], agent)

    def task_bindings(task: Note, runbook: Note, agent: str | None) -> None:
        add(task.ref, runbook.ref, "governed_by", [], agent)
        for skill, tool, path in bindings.get(runbook.ref, []):
            add(task.ref, skill.ref, "requires_skill", path[:-1], agent)
            add(task.ref, tool.ref, "uses_tool", path, agent)
        declared_tools = {tool.ref for _skill, tool, _path in bindings.get(runbook.ref, [])}
        for skill_ref, tool in paired.items():
            if (tool.title not in ALWAYS_ALLOWED or tool.ref in declared_tools
                    or contract_error(tool.title, tool.meta.get("binding"), tool.meta.get("source"))):
                continue
            # This floor belongs to the interpreter, not the authored Runbook.
            add(task.ref, skill_ref, "requires_skill", [], agent)
            add(task.ref, tool.ref, "uses_tool", [skill_ref], agent)

    assigned_scopes: dict[str, set[str]] = {}
    for agent in (note for note in notes if note.kind == "agent"):
        for task_ref in agent_dependencies(agent, res)["tasks"]:
            assigned_scopes.setdefault(task_ref, set()).add(agent.ref)
        if agent.meta.get("skills"):
            dependency = resolve_dependencies(agent, res)
            if not dependency.get("error"):
                for skill in dependency["skills"]:
                    add(agent.ref, skill.ref, "requires_skill", [], agent.ref)
                    if tool := paired.get(skill.ref):
                        add(agent.ref, tool.ref, "uses_tool", [skill.ref], agent.ref)
    for task in (note for note in notes if note.kind == "task"):
        agent = scope(task.meta.get("assignee"))
        scopes = {agent} if not task.meta.get("assignee") or agent else set()
        scopes.update(assigned_scopes.get(task.ref, ()))
        scopes.update(scope(book.meta.get("for_agent")) for book in runbooks
                      if exact(book.meta.get("task"), "task") is task
                      and scope(book.meta.get("for_agent")))
        for agent in sorted(scopes, key=lambda value: value or ""):
            runbook, error = select_runbook(task, res, agent_ref=agent)
            if runbook and not error and runbook.ref in bindings:
                task_bindings(task, runbook, agent)
    return [shortcuts[key] for key in sorted(shortcuts)]


def _embedder():
    global _embed_client
    with _embed_lock:
        if _embed_client is None:
            import httpx
            from ..models.runtime import model_auth_headers
            _embed_client = httpx.Client(base_url=CONFIG.embed_url, timeout=120, trust_env=False,
                                         headers=model_auth_headers())
    return _embed_client


# Texts per request. The CPU service embeds a request whole, so small requests
# keep an interactive query from queueing behind a long re-embed (<=0.6 s at 8).
_EMBED_BATCH = 8


def embed_texts(texts: list[str], *, timeout: float | None = None) -> np.ndarray:
    """Unit vectors for exactly these texts (already carrying their task prefix)."""
    rows: list[list[float]] = []
    kwargs = {"timeout": timeout} if timeout is not None else {}
    for start in range(0, len(texts), _EMBED_BATCH):
        response = _embedder().post("/v1/embeddings", json={"input": texts[start:start + _EMBED_BATCH]}, **kwargs)
        response.raise_for_status()
        rows += [item["embedding"] for item in sorted(response.json()["data"], key=lambda item: item["index"])]
    vecs = np.array(rows, dtype=np.float32)
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    return vecs / np.clip(norms, 1e-9, None)


@cache
def _embedding_model_hash() -> str:
    """Fingerprint the served model once per process.

    The service alias names the exact GGUF (its SHA256 prefix); the metadata
    adds its parameter count, type and size. The serving context is not identity.
    """
    response = _embedder().get("/v1/models")
    response.raise_for_status()
    served = [{"id": model.get("id"), "meta": {key: value for key, value in (model.get("meta") or {}).items()
                                               if key != "n_ctx"}}
              for model in response.json()["data"]]
    return hashlib.sha256(json.dumps(served, sort_keys=True).encode()).hexdigest()


# EmbeddingGemma 2 task prefixes (model card): Articles are titled search
# documents, searches are retrieval queries.
def _embedding_text(title: str, text: str) -> str:
    return f"title: {title} | text: {text}"


def query_embedding_text(query: str) -> str:
    return f"task: search result | query: {query}"


# 1,600 characters is at most ~770 EmbeddingGemma 2 tokens (median 260) on the
# 2026-10-09 Vault, well inside its 8K window. Larger units ranked worse there
# (search MRR 0.892 at 1,600, 0.872 at 3,200, whole Articles lower still).
_CHUNK_CHARS = 1_600
_CHUNK_OVERLAP_CHARS = 240  # a short trailing paragraph repeats in the next chunk
_HEADING = re.compile(r"#{1,6}\s")
_HEADING_LEVEL = re.compile(r"^(#{1,3})\s+(.+?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")

_FTS_COLUMNS = ("ref", "title", "tags", "description", "ref_text", "body")
_FTS_BM25 = "bm25(notes_fts, 0.0, 4.0, 2.5, 2.0, 1.5, 1.0)"
_FTS_STRIP_EDGE = ".,!?;:()[]{}<>\"'`~*"
_FTS_STOPWORDS = frozenset({
    "a", "about", "am", "an", "and", "any", "are", "as", "at",
    "be", "been", "being", "but", "by",
    "can", "could", "did", "do", "does", "doing", "done",
    "for", "from", "had", "has", "have", "having", "he", "her", "here", "hers", "him", "his", "how",
    "i", "if", "in", "into", "is", "it", "its",
    "just", "me", "might", "more", "most", "my",
    "no", "nor", "not", "now", "of", "off", "on", "once", "only", "or", "other", "our", "ours", "out", "over",
    "please", "re", "s", "same", "shall", "she", "should", "so", "some", "such",
    "t", "than", "that", "the", "their", "theirs", "them", "then", "there", "these", "they", "this", "those", "through", "to", "too",
    "under", "until", "up", "us", "very",
    "was", "we", "were", "what", "when", "where", "which", "while", "who", "whom", "why", "will", "with", "would",
    "you", "your", "yours",
})
_MAINTENANCE_TASK_REFS = frozenset({
    "Tasks/merge", "Tasks/link", "Tasks/improve", "Tasks/archive",
})


def _fts_fields(ref: str, title: str, meta: dict | None, body: str) -> tuple[str, str, str, str, str]:
    """Build the 5 indexed FTS5 text columns: (title, tags, description, ref_text, body)."""
    raw_tags = meta.get("tags") if isinstance(meta, dict) else None
    if isinstance(raw_tags, str):
        tags = raw_tags.strip()
    elif isinstance(raw_tags, (list, tuple)):
        tags = " ".join(str(tag).strip() for tag in raw_tags if isinstance(tag, str) and tag.strip())
    else:
        tags = ""
    description = str(meta.get("description") or "").strip() if isinstance(meta, dict) else ""
    ref_text = re.sub(r"[/_\-]+", " ", str(ref)).strip()
    return str(title or ""), tags, description, ref_text, str(body or "")


def fts_query_terms(query: str) -> list[str]:
    """Extract literal FTS5 query terms with stopword filtering and raw fallback."""
    raw_terms: list[str] = []
    seen_raw: set[str] = set()
    for token in query.split():
        cleaned = token.strip(_FTS_STRIP_EDGE)
        if not cleaned or not any(ch.isalnum() for ch in cleaned):
            continue
        if len(cleaned) < 2 and not (cleaned.isdigit() or cleaned.isupper()):
            continue
        folded = cleaned.casefold()
        if folded in seen_raw:
            continue
        seen_raw.add(folded)
        raw_terms.append(cleaned)
    filtered = [term for term in raw_terms if term.casefold() not in _FTS_STOPWORDS]
    chosen = filtered if filtered else raw_terms
    return [term.replace('"', '""') for term in chosen]


def _scan_markdown_headings(body: str) -> list[tuple[int, tuple[str, ...]]]:
    """Track active Markdown H1/H2/H3 heading stacks across ``body``, skipping code fences."""
    events: list[tuple[int, tuple[str, ...]]] = []
    stack: list[tuple[int, str]] = []
    fence_char = ""
    fence_len = 0
    offset = 0
    for line in body.splitlines(keepends=True):
        stripped = line.strip()
        line_start = offset + len(line) - len(line.lstrip())
        offset += len(line)
        fence_match = _FENCE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not fence_char:
                fence_char, fence_len = marker[0], len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and stripped == marker:
                fence_char, fence_len = "", 0
            continue
        if fence_char:
            continue
        heading_match = _HEADING_LEVEL.match(stripped)
        if heading_match:
            level = len(heading_match.group(1))
            text = " ".join(heading_match.group(2).split())
            if not text:
                continue
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, text))
            events.append((line_start, tuple(item[1] for item in stack)))
    return events


def section_heading_at(body: str, offset: int) -> tuple[str, ...]:
    """Return the active H1/H2/H3 heading path at character ``offset``."""
    active: tuple[str, ...] = ()
    for heading_offset, path in _scan_markdown_headings(body):
        if heading_offset <= offset:
            active = path
        else:
            break
    return active


def embedding_chunks(body: str) -> list[tuple[int, int]]:
    """Markdown-aware chunk spans of ``body`` (character offsets, end exclusive).

    A body that fits one chunk is embedded whole, exactly as before chunking.
    Longer bodies break at headings and paragraphs; an oversized paragraph
    breaks at lines, then words. Chunk vectors are max-pooled per Article.
    """
    if len(body) <= _CHUNK_CHARS:
        return [(0, len(body))]
    blocks: list[list] = []  # [start, end, starts with a heading]
    current = None
    fence_char = ""
    fence_len = 0
    offset = 0
    for line in body.splitlines(keepends=True):
        text = line.strip()
        line_start, line_end = offset + len(line) - len(line.lstrip()), offset + len(line.rstrip())
        offset += len(line)
        fence_match = _FENCE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not fence_char:
                fence_char, fence_len = marker[0], len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and text == marker:
                fence_char, fence_len = "", 0
        is_heading = (not fence_char) and bool(_HEADING.match(text))
        if not text:
            current = None
        elif current is None or is_heading:
            current = [line_start, line_end, is_heading]
            blocks.append(current)
        else:
            current[1] = line_end
    if not blocks:
        return [(0, len(body))]
    pieces: list[tuple[int, int, bool]] = []
    for start, end, heading in blocks:
        while end - start > _CHUNK_CHARS:
            cut = body.rfind("\n", start + 1, start + _CHUNK_CHARS)
            if cut <= start:
                cut = body.rfind(" ", start + 1, start + _CHUNK_CHARS)
            if cut <= start:
                cut = start + _CHUNK_CHARS
            pieces.append((start, cut, heading))
            start, heading = cut, False
            while start < end and body[start].isspace():
                start += 1
        pieces.append((start, end, heading))
    spans: list[tuple[int, int]] = []
    start, end, last = pieces[0][0], pieces[0][1], pieces[0][0]
    for piece_start, piece_end, heading in pieces[1:]:
        if piece_end - start <= _CHUNK_CHARS and not (
            heading and end - start >= _CHUNK_CHARS // 2
        ):
            end, last = piece_end, piece_start
            continue
        spans.append((start, end))
        overlap = (not heading and last > start and end - last <= _CHUNK_OVERLAP_CHARS
                   and piece_end - last <= _CHUNK_CHARS)
        start = last if overlap else piece_start
        end, last = piece_end, piece_start
    spans.append((start, end))
    return spans


def embedding_chunk_breadcrumbs(
    title: str,
    body: str,
    spans: list[tuple[int, int]] | None = None,
) -> list[str]:
    """Return section breadcrumb prefixes (``[Title > H2 > H3]``) for continuation chunks."""
    if spans is None:
        spans = embedding_chunks(body)
    if len(spans) <= 1:
        return ["" for _ in spans]
    headings = _scan_markdown_headings(body)
    clean_title = " ".join(str(title or "").split())
    title_fold = clean_title.casefold()
    breadcrumbs: list[str] = [""]
    event_idx = 0
    active: tuple[str, ...] = ()
    for start, _end in spans[1:]:
        while event_idx < len(headings) and headings[event_idx][0] <= start:
            active = headings[event_idx][1]
            event_idx += 1
        parts: list[str] = []
        if clean_title:
            parts.append(clean_title)
        for heading in active:
            if not parts or heading.casefold() != parts[-1].casefold():
                if not (len(parts) == 1 and heading.casefold() == title_fold):
                    parts.append(heading)
        breadcrumbs.append(f"[{' > '.join(parts)}]" if parts else "")
    return breadcrumbs


def _embedding_texts(title: str, body: str) -> list[str]:
    spans = embedding_chunks(body)
    breadcrumbs = embedding_chunk_breadcrumbs(title, body, spans)
    return [
        _embedding_text(title, f"{crumb}\n{body[start:end]}" if crumb else body[start:end])
        for (start, end), crumb in zip(spans, breadcrumbs, strict=True)
    ]


from contextvars import ContextVar

_ACTIVE_OCCURRENCE: ContextVar[tuple[str, str] | None] = ContextVar("obsidience_activation", default=None)


class Index:
    def __init__(self):
        self.db_path = str(CONFIG.db_path)
        # SQLite serializes native connection calls, but CPython's shared
        # statement cache can reuse a statement across concurrent cursors
        # (python/cpython#118172), producing mixed rows or SQLITE_MISUSE.
        if sqlite3.threadsafety != 3:
            raise RuntimeError("The shared ledger requires serialized SQLite support")
        self.db = sqlite3.connect(self.db_path, check_same_thread=False, cached_statements=0)
        # Keep receipts durable before dispatch, normally one WAL sync per commit
        # instead of rollback-journal/directory/main-file synchronization.
        # Live backups must use SQLite backup, including committed WAL state.
        if self.db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise RuntimeError("The shared ledger requires SQLite WAL support")
        self.db.execute("PRAGMA synchronous=FULL")
        self.lock = threading.RLock()
        self._maintenance_dispositions_backfilled = False
        self.db.executescript(_SCHEMA)
        with self.lock:
            self._ensure_fts_schema_locked()
        self._vector_revision = 0
        self._vector_cache: dict[
            str | None,
            tuple[tuple[int, int], tuple[str, ...], np.ndarray, np.ndarray, np.ndarray],
        ] = {}

    def _ensure_fts_schema_locked(self) -> bool:
        """Detect legacy 3-column ``notes_fts`` and rebuild in place with 6 columns."""
        cols = tuple(row[1] for row in self.db.execute("PRAGMA table_info(notes_fts)").fetchall())
        if cols == _FTS_COLUMNS:
            return False
        old_rows = (
            self.db.execute("SELECT ref, title, body FROM notes_fts").fetchall()
            if {"ref", "title", "body"} <= set(cols)
            else []
        )
        meta_by_ref: dict[str, tuple[str, dict]] = {}
        for ref, title, raw_meta in self.db.execute("SELECT ref, title, meta FROM notes").fetchall():
            try:
                meta = json.loads(raw_meta or "{}")
            except (TypeError, ValueError):
                meta = {}
            meta_by_ref[str(ref)] = (str(title or ""), meta if isinstance(meta, dict) else {})
        rebuilt = []
        for ref, old_title, old_body in old_rows:
            note_title, meta = meta_by_ref.get(str(ref), (str(old_title or ""), {}))
            rebuilt.append((str(ref), *_fts_fields(str(ref), str(old_title or note_title), meta, str(old_body or ""))))
        with self.db:
            self.db.execute("DROP TABLE IF EXISTS notes_fts")
            self.db.execute(
                "CREATE VIRTUAL TABLE notes_fts USING fts5("
                "ref UNINDEXED, title, tags, description, ref_text, body, tokenize='porter unicode61')"
            )
            if rebuilt:
                self.db.executemany(
                    "INSERT INTO notes_fts(ref,title,tags,description,ref_text,body) VALUES(?,?,?,?,?,?)",
                    rebuilt,
                )
        return True

    def _invalidate_vector_cache_locked(self) -> None:
        self._vector_revision += 1
        self._vector_cache.clear()


    # ---------- sync ----------

    @staticmethod
    def _note_authored_meta(note: Note) -> dict:
        if note.kind == "task":
            return {key: value for key, value in note.meta.items() if key not in TASK_RUNTIME_FIELDS}
        return note.meta

    @staticmethod
    def _note_hash(authored: dict, body: str) -> str:
        return hashlib.sha256(
            (json.dumps(authored, sort_keys=True, default=str) + body).encode()
        ).hexdigest()

    def sync(self, embed: bool = True) -> dict:
        # Phase 1 snapshots note texts/hashes under NOTE_WRITE_LOCK, Phase 2 runs
        # HTTP embed_texts() WITHOUT holding NOTE_WRITE_LOCK or self.lock, and
        # Phase 3 reacquires NOTE_WRITE_LOCK -> sync.lock -> self.lock for the
        # brief SQLite commit (preserving the global lock order and skipping any
        # note whose hash changed during encoding).
        from .vault import NOTE_WRITE_LOCK

        snapshot_hashes: dict[str, str] = {}
        vector_hashes: dict[str, tuple[str, ...]] = {}
        vectors: dict[str, np.ndarray] = {}
        if embed:
            with NOTE_WRITE_LOCK:
                snap_notes = iter_notes()
            snap_retrievable = {
                n.ref for n in snap_notes
                if n.meta.get("retrieval", True) is not False
                and n.meta.get("temporary") is not True
            }
            if snap_retrievable:
                snapshot_hashes = {
                    n.ref: self._note_hash(self._note_authored_meta(n), n.body)
                    for n in snap_notes
                }
                with self.lock:
                    stored_vectors: dict[str, tuple[str, ...]] = {}
                    for ref, chunk_hash in self.db.execute(
                        "SELECT ref, hash FROM embeddings ORDER BY ref, chunk"
                    ):
                        stored_vectors[ref] = (*stored_vectors.get(ref, ()), chunk_hash)
                model_hash = _embedding_model_hash()
                chunk_texts = {
                    n.ref: _embedding_texts(n.title, n.body)
                    for n in snap_notes if n.ref in snap_retrievable
                }
                vector_hashes = {
                    ref: tuple(
                        hashlib.sha256(f"{model_hash}\0{text}".encode()).hexdigest()
                        for text in texts
                    )
                    for ref, texts in chunk_texts.items()
                }
                to_embed = [
                    n.ref for n in snap_notes if n.ref in snap_retrievable
                    and stored_vectors.get(n.ref) != vector_hashes[n.ref]
                ]
                if to_embed:
                    encoded = embed_texts([text for ref in to_embed for text in chunk_texts[ref]])
                    offset = 0
                    for ref in to_embed:
                        vectors[ref] = encoded[offset:offset + len(chunk_texts[ref])]
                        offset += len(chunk_texts[ref])

        with NOTE_WRITE_LOCK, Path(self.db_path + ".sync.lock").open("a") as lockfile:
            fcntl.flock(lockfile, fcntl.LOCK_EX)
            return self._sync_write(embed, snapshot_hashes, vector_hashes, vectors)

    def _sync_write(
        self,
        embed: bool,
        snapshot_hashes: dict[str, str],
        vector_hashes: dict[str, tuple[str, ...]],
        vectors: dict[str, np.ndarray],
    ) -> dict:
        notes = iter_notes()
        with self.lock:
            self._ensure_fts_schema_locked()
            existing = {
                ref: (stored_hash, stored_kind)
                for ref, stored_hash, stored_kind in self.db.execute("SELECT ref, hash, kind FROM notes")
            }
            indexed_text = {
                ref: (title, tags, description, ref_text, body)
                for ref, title, tags, description, ref_text, body in self.db.execute(
                    "SELECT ref, title, tags, description, ref_text, body FROM notes_fts"
                )
            }
            stored_vectors: dict[str, tuple[str, ...]] = {}
            for ref, chunk_hash in self.db.execute(
                "SELECT ref, hash FROM embeddings ORDER BY ref, chunk"
            ):
                stored_vectors[ref] = (*stored_vectors.get(ref, ()), chunk_hash)

        retrievable = {
            n.ref for n in notes
            if n.meta.get("retrieval", True) is not False
            and n.meta.get("temporary") is not True
        }
        authored_meta = {n.ref: self._note_authored_meta(n) for n in notes}
        hashes = {n.ref: self._note_hash(authored_meta[n.ref], n.body) for n in notes}
        changed = {
            n.ref for n in notes if existing.get(n.ref) != (hashes[n.ref], n.kind)
        }
        desired_refs = {n.ref for n in notes}
        removed = (existing.keys() | indexed_text.keys() | stored_vectors.keys()) - desired_refs

        # Only persist precomputed embeddings for notes whose content hash is
        # still identical to the snapshot taken before HTTP encoding.
        valid_vectors = {
            ref: vecs
            for ref, vecs in vectors.items()
            if ref in retrievable and snapshot_hashes.get(ref) == hashes.get(ref)
        }

        # Publish the complete replacement once. Searches retain the previous
        # complete index during encoding; an encoder failure changes no rows.
        vectors_changed = bool(valid_vectors) or bool(removed & stored_vectors.keys())
        with self.lock, self.db:
            for ref in removed:
                self.db.execute("DELETE FROM notes WHERE ref=?", (ref,))
                self.db.execute("DELETE FROM notes_fts WHERE ref=?", (ref,))
                self.db.execute("DELETE FROM embeddings WHERE ref=?", (ref,))
            for n in notes:
                if n.ref in changed:
                    self.db.execute(
                        "INSERT OR REPLACE INTO notes(ref,path,title,kind,mtime,hash,meta,links) VALUES(?,?,?,?,?,?,?,?)",
                        (n.ref, n.path, n.title, n.kind, n.mtime, hashes[n.ref],
                         json.dumps(authored_meta[n.ref], default=str), json.dumps(n.links)),
                    )
                    if n.ref in stored_vectors and existing.get(n.ref, (None, None))[1] != n.kind:
                        vectors_changed = True
                old_text = indexed_text.get(n.ref)
                new_text = _fts_fields(n.ref, n.title, authored_meta[n.ref], n.body) if n.ref in retrievable else None
                if old_text != new_text:
                    self.db.execute("DELETE FROM notes_fts WHERE ref=?", (n.ref,))
                    if new_text is not None:
                        self.db.execute(
                            "INSERT INTO notes_fts(ref,title,tags,description,ref_text,body) VALUES(?,?,?,?,?,?)",
                            (n.ref, *new_text),
                        )
                if n.ref in valid_vectors:
                    self.db.execute("DELETE FROM embeddings WHERE ref=?", (n.ref,))
                    self.db.executemany(
                        "INSERT INTO embeddings(ref,chunk,hash,dim,vec) VALUES(?,?,?,?,?)",
                        [(n.ref, chunk, chunk_hash, len(v), v.tobytes())
                         for chunk, (chunk_hash, v) in enumerate(
                             zip(vector_hashes[n.ref], valid_vectors[n.ref], strict=True))],
                    )
                elif n.ref in stored_vectors and (
                    new_text is None
                    or ((not embed or snapshot_hashes.get(n.ref) != hashes[n.ref]) and (
                        old_text is None
                        or _embedding_texts(old_text[0], old_text[4]) != _embedding_texts(n.title, n.body)
                    ))
                ):
                    self.db.execute("DELETE FROM embeddings WHERE ref=?", (n.ref,))
                    vectors_changed = True
            # The connection context commits before the next reader acquires
            # this lock. Invalidating on a rollback is harmless (a cache miss).
            if vectors_changed:
                self._invalidate_vector_cache_locked()
        return {
            "total": len(notes), "added": len(changed - existing.keys()),
            "updated": len(changed & existing.keys()), "removed": len(removed & existing.keys()),
        }

    # ---------- search lanes ----------

    def fts(
        self,
        query: str,
        k: int,
        kind: str | None = None,
        *,
        eligible_refs: set[str] | None = None,
    ) -> list[tuple[str, float]]:
        # User text is literal FTS text, including dotted Tools and DP-4 names.
        terms = fts_query_terms(query)
        if not terms or k < 1 or eligible_refs == set():
            return []
        predicates = ""
        filter_params: list = []
        if kind is not None:
            predicates += "AND notes.kind=? "
            filter_params.append(kind)
        if eligible_refs is not None:
            # One bounded-by-vault JSON parameter avoids SQLite's host-variable
            # limit while filtering the candidate corpus before lexical top-k.
            predicates += "AND notes.ref IN (SELECT value FROM json_each(?)) "
            filter_params.append(json.dumps(sorted(eligible_refs)))
        sql = (
            f"SELECT notes_fts.ref, {_FTS_BM25} FROM notes_fts "
            "JOIN notes ON notes.ref=notes_fts.ref "
            "WHERE notes_fts MATCH ? "
            + predicates
            + f"ORDER BY {_FTS_BM25} LIMIT ?"
        )

        def _run(fts_expr: str, limit: int) -> list[tuple[str, float]]:
            rows = self.db.execute(sql, [fts_expr, *filter_params, limit]).fetchall()
            return [(str(r[0]), max(0.0, float(-r[1]))) for r in rows]

        try:
            with self.lock:
                self._ensure_fts_schema_locked()
                if 2 <= len(terms) <= 6:
                    and_expr = " AND ".join(f'"{term}"' for term in terms)
                    and_hits = _run(and_expr, k)
                    if len(and_hits) >= k:
                        return and_hits[:k]
                    or_expr = " OR ".join(f'"{term}"' for term in terms)
                    or_hits = _run(or_expr, k + len(and_hits))
                    seen = {ref for ref, _score in and_hits}
                    or_only = [(ref, score) for ref, score in or_hits if ref not in seen]
                    if and_hits and or_only:
                        min_and = min(score for _ref, score in and_hits)
                        max_or = max(score for _ref, score in or_only)
                        # Keep exact multi-term AND matches strictly above OR-only noise.
                        cap = min_and * 0.9
                        if max_or > 0.0 and max_or >= cap:
                            scale = cap / max_or
                            or_only = [(ref, score * scale) for ref, score in or_only]
                    return [*and_hits, *or_only][:k]
                or_expr = " OR ".join(f'"{term}"' for term in terms)
                return _run(or_expr, k)
        except sqlite3.OperationalError:
            return []

    def _vector_corpus(
        self,
        kind: str | None,
    ) -> tuple[tuple[str, ...], np.ndarray, np.ndarray, np.ndarray]:
        """Article refs, chunk matrix, each Article's first row, and chunk numbers."""
        with self.lock:
            # data_version detects other connections; local changes explicitly
            # invalidate the cache. This token is private, not a graph revision.
            data_version = int(self.db.execute("PRAGMA data_version").fetchone()[0])
            revision = (self._vector_revision, data_version)
            cached = self._vector_cache.get(kind)
            if cached and cached[0] == revision:
                return cached[1:]
            rows = self.db.execute(
                "SELECT embeddings.ref, embeddings.chunk, embeddings.vec FROM embeddings "
                "JOIN notes ON notes.ref=embeddings.ref "
                + ("WHERE notes.kind=? " if kind is not None else "")
                + "ORDER BY embeddings.ref, embeddings.chunk",
                (kind,) if kind is not None else (),
            ).fetchall()
            first = [i for i, row in enumerate(rows) if i == 0 or row[0] != rows[i - 1][0]]
            refs = tuple(rows[i][0] for i in first)
            starts = np.array(first, dtype=np.intp)
            chunks = np.array([row[1] for row in rows], dtype=np.intp)
            matrix = (
                np.stack([np.frombuffer(row[2], dtype=np.float32) for row in rows])
                if rows
                else np.empty((0, 0), dtype=np.float32)
            )
            for array in (matrix, starts, chunks):
                array.setflags(write=False)
            self._vector_cache[kind] = (revision, refs, matrix, starts, chunks)
            return refs, matrix, starts, chunks

    def vector(
        self,
        query: str,
        k: int,
        kind: str | None = None,
        *,
        eligible_refs: set[str] | None = None,
        best_chunks: dict[str, int] | None = None,
        all_scores: dict[str, float] | None = None,
    ) -> list[tuple[str, float]]:
        """Rank Articles by their best chunk cosine (max-pooling).

        ``best_chunks``, when given, receives each returned Article's best chunk
        number (an index into ``embedding_chunks`` of the indexed body).
        ``all_scores``, when given, receives max-pooled cosine similarity for
        every Article in the corpus (used for graph-neighbor ranking without a
        second embedding call).
        """
        refs, mat, starts, chunks = self._vector_corpus(kind)
        if not refs:
            return []
        eligible = None
        if eligible_refs is not None:
            eligible = np.array([i for i, ref in enumerate(refs) if ref in eligible_refs], dtype=np.intp)
            if not len(eligible):
                return []
        try:
            qv = embed_texts([query_embedding_text(query)], timeout=10.0)[0]
        except Exception as exc:
            # Degrade gracefully to lexical retrieval when the embeddings service is restarting/unavailable.
            print(f"[knowledge] embeddings query degraded to lexical-only: {type(exc).__name__}: {exc}")
            return []
        chunk_sims = mat @ qv
        sims = np.maximum.reduceat(chunk_sims, starts)
        if all_scores is not None:
            for i, ref in enumerate(refs):
                all_scores[ref] = float(sims[i])
        order = (np.argsort(-sims)[:k] if eligible is None
                 else eligible[np.argsort(-sims[eligible])[:k]])
        if best_chunks is not None:
            ends = (*starts[1:], len(chunk_sims))
            for i in order:
                row = starts[i] + int(np.argmax(chunk_sims[starts[i]:ends[i]]))
                best_chunks[refs[i]] = int(chunks[row])
        return [(refs[i], float(sims[i])) for i in order]

    # ---------- graph ----------

    def graph(self) -> dict:
        nodes, links = [], []
        with self.lock:
            rows = self.db.execute("SELECT ref, title, kind, meta, links FROM notes").fetchall()
            runtime_states = {
                ref: self._hydrate_occurrence(ref, json.loads(state))
                for ref, state in self.db.execute("SELECT task_ref,state FROM task_runtime")
            }
        known = {r[0] for r in rows}
        from .source import article_refs_for_trees, normalize_source_tree, SourceError
        from .vault import Resolver, Note as _N
        from .dependencies import DependencyResolver, agent_dependencies

        stubs = [_N(path=ref + ".md", title=title,
                    meta={**json.loads(meta), **(runtime_states.get(ref, {}) if kind == "task" else {})}, body="")
                 for ref, title, kind, meta, _links in rows]
        resolver = Resolver(stubs)
        dependencies = DependencyResolver(stubs)
        for ref, title, kind, meta, link_json in rows:
            m = json.loads(meta)
            raw_scopes = _meta_links(m.get("source_trees")) if kind == "agent" else []
            source_scopes = []
            for raw_scope in raw_scopes:
                try:
                    scope = normalize_source_tree(raw_scope)
                except SourceError:
                    continue
                if scope not in source_scopes:
                    source_scopes.append(scope)
            child_refs = [metadata_ref(str(item)) for item in _N(
                path=ref + ".md", title=title, meta=m, body="").children]
            nodes.append({"id": ref, "title": title, "kind": kind,
                          "status": (
                              runtime_states.get(ref, {}).get("status", "draft")
                              if kind == "task" else m.get("article_status")
                          ), "assignee": metadata_ref(str(m["assignee"])) if m.get("assignee") else None,
                          "triggers": list(task_triggers(m)) if kind == "task" else [],
                          "children": child_refs,
                          "dependencies": agent_dependencies(dependencies.resolve(ref), dependencies)
                          if kind == "agent" and dependencies.resolve(ref) else {},
                          "source_scopes": source_scopes,
                          "source_scope_refs": article_refs_for_trees(source_scopes),
                          "tags": m.get("tags") or []})
            for target in dict.fromkeys(json.loads(link_json)):
                t = resolver.resolve(target)
                if t and t.ref in known and t.ref != ref:
                    links.append({"source": ref, "target": t.ref})

        # Shared Library grouping supplies the expandable Tool hierarchy;
        # callable identity is independent of its displayed parent.
        tool_rows = [(ref, json.loads(meta)) for ref, _title, kind, meta, _links in rows
                     if kind == "tool"]
        explicit_children = set()
        for _ref, meta in tool_rows:
            for raw in _meta_links(meta.get("subtools")):
                target = resolver.resolve(metadata_ref(raw))
                if target:
                    explicit_children.add(target.ref)
        tool_parts = {
            ref: [*callable_namespace(ref.rsplit("/", 1)[-1]).split("."), ref.rsplit(".", 1)[-1]]
            for ref, _meta in tool_rows if ref not in explicit_children and "." in ref.rsplit("/", 1)[-1]
        }
        namespaces = sorted({
            ".".join(parts[:depth])
            for parts in tool_parts.values() for depth in range(1, len(parts))
        })
        namespace_set = set(namespaces)
        for namespace in namespaces:
            prefix = namespace.split(".")
            child_namespaces = sorted(
                child for child in namespace_set
                if child.startswith(namespace + ".") and len(child.split(".")) == len(prefix) + 1
            )
            child_tools = sorted(
                ref for ref, parts in tool_parts.items()
                if parts[:len(prefix)] == prefix and len(parts) == len(prefix) + 1
            )
            nodes.append({
                "id": f"@library/Tools/{namespace}",
                "title": namespace_title(prefix[-1]),
                "kind": "tool",
                "status": None,
                "assignee": None,
                "children": [*(f"@library/Tools/{child}" for child in child_namespaces), *child_tools],
                "tags": ["tool-namespace"],
                "synthetic": True,
            })

        links.extend(_binding_shortcuts(stubs, links))

        # One Task article tree: semantic kind says what a node is, while its
        # direct children alone determine whether it presents as an index.
        # Canonical Task notes absorb their matching generated article identity.
        by_id = {node["id"]: node for node in nodes}
        for taxonomy_order, taxonomy_node in enumerate(TASK_TAXONOMY_NODES):
            projected_id = node_id(taxonomy_node.path, known)
            projected_children = child_ids(taxonomy_node.path, known)
            existing = by_id.get(projected_id)
            if existing:
                existing["title"] = taxonomy_node.title
                existing["kind"] = taxonomy_node.kind
                existing["children"] = projected_children
                existing["tags"] = list(dict.fromkeys([
                    *existing.get("tags", []), "task-taxonomy",
                ]))
                existing["order"] = taxonomy_order
                if taxonomy_node.triggers:
                    existing["triggers"] = list(taxonomy_node.triggers)
                    existing["tags"] = [*existing.get("tags", []), "event-triggered"]
                continue
            projected = {
                "id": projected_id,
                "title": taxonomy_node.title,
                "kind": taxonomy_node.kind,
                "status": None,
                "assignee": None,
                "children": projected_children,
                "tags": ["task-taxonomy"],
                "synthetic": True,
                "order": taxonomy_order,
            }
            if taxonomy_node.triggers:
                projected["triggers"] = list(taxonomy_node.triggers)
                projected["tags"].append("event-triggered")
            nodes.append(projected)
            by_id[projected_id] = projected

        # Auto-curation and future generated Tasks declare presentation-only
        # placement without becoming operational subtasks of the taxonomy.
        for node in list(nodes):
            if node.get("kind") != "task" or node.get("synthetic"):
                continue
            row = next((row for row in rows if row[0] == node["id"]), None)
            meta = json.loads(row[3]) if row else {}
            taxonomy_path = str(meta.get("taxonomy_path", ""))
            if CANONICAL_TASK_BY_PATH.get(taxonomy_path) == node["id"]:
                # This real note already absorbed the taxonomy article at the
                # same identity. Treating that path as a placement parent would
                # make the canonical leaf its own child.
                continue
            parent_id = node_id(taxonomy_path, known) if taxonomy_path in TASK_TAXONOMY_BY_PATH else None
            parent = by_id.get(parent_id) if parent_id else None
            if parent and node["id"] not in parent["children"]:
                parent["children"].append(node["id"])
        return {"nodes": nodes, "links": links}

    # ---------- activation occurrences and compatible Task projection ----------

    @staticmethod
    def _occurrence_key(task_ref: str, params: dict, last_run: str = "") -> str:
        if params.get("activation_key"):
            return "event:" + str(params["activation_key"])
        if params.get("reply_to_turn_id"):
            return "turn:" + str(params["reply_to_turn_id"])
        if last_run:
            return "run:" + last_run
        return "legacy:" + hashlib.sha256(json.dumps(
            [task_ref, params], sort_keys=True, default=str).encode()).hexdigest()

    def _persist_occurrences(self, task_ref: str, state: dict) -> dict:
        """Atomic normalization behind the legacy Task-status/FIFO projection."""
        state = dict(state)
        if not state.get("params") and not state.get("last_run") and not state.get("activation_id") and not state.get("event_queue"):
            return state
        now = time.time()
        params = state.get("params") if isinstance(state.get("params"), dict) else {}
        existing = self.db.execute("SELECT task_ref,activation_key,state FROM task_activations WHERE id=?",
            (state.get("activation_id", ""),)).fetchone()
        same = bool(existing and existing[0] == task_ref and ("params" not in state or json.loads(existing[2]).get("params", {}) == params))
        key = existing[1] if same else self._occurrence_key(task_ref, params, str(state.get("last_run", "")))
        identifier = state["activation_id"] if same else "activation-" + hashlib.sha256(
            (task_ref + "\0" + key).encode()).hexdigest()[:24]
        state["activation_id"] = identifier
        active = {k: v for k, v in state.items() if k not in {"event_queue", "_queue_ids", "_params_hidden"}}
        if "params" in state:
            active["params"] = params
            state.pop("_params_hidden", None)
        elif same and "params" in json.loads(existing[2]):
            active["params"] = json.loads(existing[2])["params"]
            state["_params_hidden"] = True
        self.db.execute("INSERT INTO task_activations(id,task_ref,activation_key,state,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state,updated_at=excluded.updated_at",
            (identifier, task_ref, key, json.dumps(active, sort_keys=True, default=str), now, now))
        queue_ids = []
        for waiting in state.get("event_queue", []):
            key = self._occurrence_key(task_ref, waiting)
            queue_id = "activation-" + hashlib.sha256((task_ref + "\0" + key).encode()).hexdigest()[:24]
            if queue_id == identifier or queue_id in queue_ids:
                continue
            queue_ids.append(queue_id)
            queued = {"activation_id": queue_id, "status": "pending", "params": waiting}
            self.db.execute("INSERT OR IGNORE INTO task_activations(id,task_ref,activation_key,state,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?)", (queue_id, task_ref, key, json.dumps(queued, sort_keys=True, default=str), now, now))
        if queue_ids:
            state["_queue_ids"] = queue_ids
        else:
            state.pop("_queue_ids", None)
        return state

    def _hydrate_occurrence(self, task_ref: str, projection: dict) -> dict:
        binding = _ACTIVE_OCCURRENCE.get()
        identifier = binding[1] if binding and binding[0] == task_ref else projection.get("activation_id")
        if not identifier:
            return projection
        row = self.db.execute("SELECT state FROM task_activations WHERE id=? AND task_ref=?", (identifier, task_ref)).fetchone()
        if row is None:
            raise ValueError("Task projection lost its authoritative activation")
        state = json.loads(row[0])
        queue = []
        if identifier == projection.get("activation_id"):
            for queue_id in projection.get("_queue_ids", []):
                item = self.db.execute("SELECT state FROM task_activations WHERE id=? AND task_ref=?", (queue_id, task_ref)).fetchone()
                if item is None:
                    raise ValueError("Task queue lost an activation")
                queue.append(json.loads(item[0])["params"])
        if queue or identifier == projection.get("activation_id") and "event_queue" in projection:
            state["event_queue"] = queue
        if identifier == projection.get("activation_id") and projection.get("_params_hidden"):
            state.pop("params", None)
        return state

    def begin_activation(self, task_ref: str, params: dict, run_id: str, *, queued: bool = False) -> tuple[str, object]:
        """Bind this attempt to one immutable occurrence identity in the same DB."""
        clean = {key: value for key, value in params.items() if key not in {"activation_id", "_activation_id"}}
        key = self._occurrence_key(task_ref, clean, "" if queued else run_id)
        identifier = "activation-" + hashlib.sha256((task_ref + "\0" + key).encode()).hexdigest()[:24]
        with self.lock, self.db:
            row = self.db.execute("SELECT state FROM task_activations WHERE id=?", (identifier,)).fetchone()
            prior = json.loads(row[0]) if row else {}
            if prior.get("status") == "running" and prior.get("last_run") != run_id:
                raise ValueError("This exact activation already has a running attempt")
            if prior.get("status") == "completed":
                raise ValueError("This activation already completed; it cannot be implicitly replayed")
            if prior.get("params", {}).get("request") not in {None, clean.get("request")}:
                raise ValueError("An activation cannot change its original objective")
            state = {**prior, "activation_id": identifier, "params": clean,
                     "status": "running", "last_run": run_id}
            now = time.time()
            self.db.execute("INSERT INTO task_activations(id,task_ref,activation_key,state,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state,updated_at=excluded.updated_at",
                (identifier, task_ref, key, json.dumps(state, sort_keys=True, default=str), now, now))
            head = self.db.execute("SELECT state FROM task_runtime WHERE task_ref=?", (task_ref,)).fetchone()
            projected = json.loads(head[0]) if head else {}
            # A scheduled claim keeps its FIFO; a direct user occurrence does
            # not consume unrelated queued events from this reusable Task.
            for field in ("event_queue", "_queue_ids"):
                if field in projected:
                    state[field] = projected[field]
            self.db.execute("INSERT INTO task_runtime(task_ref,state,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(task_ref) DO UPDATE SET state=excluded.state,updated_at=excluded.updated_at",
                (task_ref, json.dumps(state, sort_keys=True, default=str), now))
        return identifier, _ACTIVE_OCCURRENCE.set((task_ref, identifier))

    @staticmethod
    def reset_activation(token) -> None:
        _ACTIVE_OCCURRENCE.reset(token)

    def activation(self, identifier: str) -> dict | None:
        with self.lock:
            row = self.db.execute("SELECT id,task_ref,activation_key,state,created_at,updated_at "
                "FROM task_activations WHERE id=?", (identifier,)).fetchone()
        return {"id":row[0],"task_ref":row[1],"activation_key":row[2],
                **json.loads(row[3]),"created_at":row[4],"updated_at":row[5]} if row else None

    def activation_id_for(self, task_ref: str, params: dict) -> str:
        """Resolve this admitted occurrence, not the Task's possibly different head."""
        key = self._occurrence_key(task_ref, params)
        with self.lock:
            row = self.db.execute("SELECT id FROM task_activations WHERE task_ref=? AND activation_key=?",
                                  (task_ref, key)).fetchone()
        return str(row[0]) if row else ""

    def activations(self, task_ref: str, limit: int = 50) -> list[dict]:
        if not 1 <= limit <= 200:
            raise ValueError("Activation history is bounded to 200 occurrences")
        with self.lock:
            rows = self.db.execute("SELECT id FROM task_activations WHERE task_ref=? ORDER BY created_at DESC,id DESC LIMIT ?",
                (task_ref, limit)).fetchall()
        return [self.activation(row[0]) for row in rows]

    def complete_review_occurrences(self, task_ref: str, pending_run_ids: set[str]) -> None:
        """Publication decisions settle their exact occurrences, not a newer head."""
        with self.lock, self.db:
            for identifier, material in self.db.execute("SELECT id,state FROM task_activations WHERE task_ref=?", (task_ref,)).fetchall():
                state = json.loads(material)
                if state.get("status") == "review" and state.get("last_run") not in pending_run_ids:
                    state.update(status="completed", publication_disposition="review_resolved")
                    self.db.execute("UPDATE task_activations SET state=?,updated_at=? WHERE id=?",
                        (json.dumps(state, sort_keys=True, default=str),time.time(),identifier))


    # ---------- current Task execution state ----------

    @staticmethod
    def _runtime_fields(meta: dict) -> dict:
        return {key: value for key, value in meta.items() if key in TASK_RUNTIME_FIELDS}

    def task_runtime(self, task_ref: str) -> dict | None:
        with self.lock:
            row = self.db.execute(
                "SELECT state FROM task_runtime WHERE task_ref=?", (task_ref,),
            ).fetchone()
        with self.lock:
            return self._hydrate_occurrence(task_ref, json.loads(row[0])) if row else None

    def seed_task_runtime(self, task_ref: str, legacy_meta: dict) -> dict:
        """Import an explicit initial state once; replay never overwrites live work."""
        state = self._runtime_fields(legacy_meta)
        state.setdefault("status", "draft")
        payload = json.dumps(state, sort_keys=True, separators=(",", ":"), default=str)
        with self.lock, self.db:
            if self.db.execute("SELECT 1 FROM task_runtime WHERE task_ref=?", (task_ref,)).fetchone() is None:
                state = self._persist_occurrences(task_ref, state)
                payload = json.dumps(state, sort_keys=True, separators=(",", ":"), default=str)
            self.db.execute(
                "INSERT OR IGNORE INTO task_runtime(task_ref,state,updated_at) VALUES(?,?,?)",
                (task_ref, payload, time.time()),
            )
            row = self.db.execute(
                "SELECT state FROM task_runtime WHERE task_ref=?", (task_ref,),
            ).fetchone()
        with self.lock:
            return self._hydrate_occurrence(task_ref, json.loads(row[0]))

    def all_task_runtime(self) -> dict[str, dict]:
        """Load every persisted Task runtime projection in one SQLite round-trip."""
        with self.lock:
            rows = self.db.execute("SELECT task_ref, state FROM task_runtime").fetchall()
            return {
                str(task_ref): self._hydrate_occurrence(str(task_ref), json.loads(state))
                for task_ref, state in rows
            }

    def project_task_runtime(self, task_ref: str, meta: dict, *,
                             runtimes: dict[str, dict] | None = None) -> dict:
        """Project current work without importing state from Article reads."""
        authored = {key: value for key, value in meta.items() if key not in TASK_RUNTIME_FIELDS}
        runtime = (runtimes.get(task_ref) if runtimes is not None else self.task_runtime(task_ref)) or {}
        return {**authored, "status": "draft", **runtime}

    def mutate_task_runtime(
        self,
        task_ref: str,
        mutate: Callable[[dict], None],
        *,
        initial: dict | None = None,
        source_event: tuple[str, str] | None = None,
    ) -> dict:
        """Serialize one Task state/FIFO mutation in the existing execution ledger."""
        with self.lock:
            try:
                self.db.execute("BEGIN IMMEDIATE")
                row = self.db.execute(
                    "SELECT state FROM task_runtime WHERE task_ref=?", (task_ref,),
                ).fetchone()
                projection = json.loads(row[0]) if row else self._runtime_fields(initial or {})
                state = self._hydrate_occurrence(task_ref, projection) if row else projection
                state.setdefault("status", "draft")
                if source_event is not None:
                    source_id, event_key = source_event
                    source = self.db.execute(
                        "SELECT event_key,event_dispatched_at FROM source_evidence WHERE id=?",
                        (source_id,),
                    ).fetchone()
                    if not source or not event_key or source[0] != event_key:
                        raise ValueError("Source event admission identity changed")
                    receipt = self.db.execute(
                        "SELECT event_dispatched_at FROM source_evidence "
                        "WHERE event_key=? AND event_dispatched_at IS NOT NULL LIMIT 1",
                        (event_key,),
                    ).fetchone()
                    if receipt is not None:
                        # A completed occurrence may no longer be in params or
                        # the FIFO. Captures from the same research activation
                        # also share that logical event's existing receipt.
                        if source[1] is None:
                            self.db.execute(
                                "UPDATE source_evidence SET event_dispatched_at=? WHERE id=?",
                                (receipt[0], source_id),
                            )
                        self.db.commit()
                        return state
                mutate(state)
                state = self._persist_occurrences(task_ref, self._runtime_fields(state))
                payload = json.dumps(state, sort_keys=True, separators=(",", ":"), default=str)
                binding = _ACTIVE_OCCURRENCE.get()
                is_head = not binding or binding[0] != task_ref or binding[1] == projection.get("activation_id")
                if is_head and (row is None or row[0] != payload):
                    self.db.execute(
                        "INSERT INTO task_runtime(task_ref,state,updated_at) VALUES(?,?,?) "
                        "ON CONFLICT(task_ref) DO UPDATE SET state=excluded.state,updated_at=excluded.updated_at",
                        (task_ref, payload, time.time()),
                    )
                if source_event is not None:
                    occurrences = [state.get("params"), *(state.get("event_queue") or [])]
                    if not any(
                        isinstance(item, dict)
                        and item.get("activation_key") == event_key
                        and (
                            item.get("source_id") == source_id
                            or self.db.execute(
                                "SELECT 1 FROM source_evidence WHERE id=? AND event_key=?",
                                (item.get("source_id"), event_key),
                            ).fetchone() is not None
                        )
                        for item in occurrences
                    ):
                        raise ValueError("Source event was not admitted to its Task")
                    # The receipt and its only subscriber's FIFO commit together.
                    # A failure rolls both back; replay can never resurrect work
                    # that was admitted and subsequently completed.
                    self.db.execute(
                        "UPDATE source_evidence SET event_dispatched_at=? WHERE id=?",
                        (time.time(), source_id),
                    )
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise
        return json.loads(payload)

    # ---------- execution receipts and public trace ----------

    @staticmethod
    def tool_params_sha256(params: dict) -> str:
        if not isinstance(params, dict):
            raise ValueError("Tool receipt parameters must be an object")
        return hashlib.sha256(json.dumps(
            params, sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode()).hexdigest()

    @staticmethod
    def _receipt_time(value: float) -> bool:
        return type(value) in (int, float) and math.isfinite(value) and value >= 0

    def begin_tool_run(self, *, run_id: str, task_ref: str, params: dict, started: float) -> None:
        """Attest that every subsequent Tool dispatch uses this receipt protocol."""
        if (not isinstance(run_id, str) or not 0 < len(run_id) <= 128
                or not isinstance(task_ref, str) or not 0 < len(task_ref) <= 1024
                or not self._receipt_time(started)):
            raise ValueError("Invalid Tool receipt run identity")
        values = (task_ref, self.tool_params_sha256(params), started)
        with self.lock:
            previous = self.db.execute(
                "SELECT task_ref,params_sha256,started FROM tool_receipt_runs WHERE run_id=?", (run_id,),
            ).fetchone()
            if previous is not None:
                if previous != values:
                    raise ValueError("Tool receipt run identity changed")
                return
            if self.db.in_transaction:
                raise ValueError("Tool receipt must commit outside another owner transaction")
            self.db.execute("INSERT INTO tool_receipt_runs VALUES(?,?,?,?)", (run_id, *values))
            self.db.commit()

    def begin_tool_call(
        self, *, run_id: str, call_id: str, step: int, tool: str, signature: str,
        started: float, read_only: bool = False, tool_ref: str = "", tool_sha256: str = "",
    ) -> bool:
        """Commit exact intent before dispatch; a missing completion is uncertainty."""
        from ..capabilities.registry import READ_ONLY_CAPABILITIES

        if (not isinstance(call_id, str) or not 0 < len(call_id) <= 256
                or type(step) is not int or not 1 <= step <= 4096
                or not isinstance(tool, str) or not 0 < len(tool) <= 256
                or not isinstance(signature, str) or not 0 < len(signature) <= 512
                or type(read_only) is not bool or not self._receipt_time(started)
                or not isinstance(tool_ref, str) or len(tool_ref) > 1024
                or not isinstance(tool_sha256, str)
                or (tool_sha256 and (len(tool_sha256) != 64 or any(c not in "0123456789abcdef" for c in tool_sha256)))
                or (read_only and (tool not in READ_ONLY_CAPABILITIES or not tool_ref or not tool_sha256))):
            raise ValueError("Invalid Tool call receipt")
        values = (step, tool, signature, int(read_only), tool_ref, tool_sha256, started)
        with self.lock:
            if not self.db.execute("SELECT 1 FROM tool_receipt_runs WHERE run_id=?", (run_id,)).fetchone():
                raise ValueError("Tool call has no covered execution")
            previous = self.db.execute(
                "SELECT step,tool,signature,read_only,tool_ref,tool_sha256,started "
                "FROM tool_receipts WHERE run_id=? AND call_id=?", (run_id, call_id),
            ).fetchone()
            if previous is not None:
                if previous != values:
                    raise ValueError("Tool call receipt identity changed")
                return False
            if self.db.in_transaction:
                raise ValueError("Tool receipt must commit outside another owner transaction")
            try:
                self.db.execute(
                    "INSERT INTO tool_receipts(run_id,call_id,step,tool,signature,read_only,"
                    "tool_ref,tool_sha256,started,status) VALUES(?,?,?,?,?,?,?,?,?,'started')",
                    (run_id, call_id, *values),
                )
                self.db.commit()
                return True
            except sqlite3.IntegrityError as exc:
                self.db.rollback()
                raise ValueError("Tool step already has an exact call identity") from exc

    def finish_tool_call(
        self, *, run_id: str, call_id: str, status: str, finished: float,
        duration_ms: float, result_sha256: str = "", result_chars: int = 0,
    ) -> None:
        """Finish once; exact duplicate acknowledgements cannot rewrite evidence."""
        if (not isinstance(status, str) or status not in {"returned", "error", "rejected", "interrupted", "undispatched"}
                or not self._receipt_time(finished) or not self._receipt_time(duration_ms)
                or type(result_chars) is not int or result_chars < 0
                or not isinstance(result_sha256, str)
                or (result_sha256 and (len(result_sha256) != 64 or any(c not in "0123456789abcdef" for c in result_sha256)))):
            raise ValueError("Invalid Tool completion receipt")
        values = (status, finished, duration_ms, result_sha256, result_chars)
        with self.lock:
            previous = self.db.execute(
                "SELECT status,finished,duration_ms,result_sha256,result_chars,started "
                "FROM tool_receipts WHERE run_id=? AND call_id=?", (run_id, call_id),
            ).fetchone()
            if previous is None or finished < previous[5]:
                raise ValueError("Tool completion has no matching started call")
            if previous[0] != "started":
                if previous[:5] != values:
                    raise ValueError("Tool completion receipt cannot be changed")
                return
            if self.db.in_transaction:
                raise ValueError("Tool receipt must commit outside another owner transaction")
            self.db.execute(
                "UPDATE tool_receipts SET status=?,finished=?,duration_ms=?,result_sha256=?,result_chars=? "
                "WHERE run_id=? AND call_id=? AND status='started'", (*values, run_id, call_id),
            )
            self.db.commit()

    def tool_run_receipts(self, run_id: str) -> dict | None:
        """Read bounded metadata, never arguments, pixels, or Tool result bodies."""
        with self.lock:
            run = self.db.execute(
                "SELECT run_id,task_ref,params_sha256,started FROM tool_receipt_runs WHERE run_id=?", (run_id,),
            ).fetchone()
            if run is None:
                return None
            columns = "call_id,step,tool,signature,read_only,tool_ref,tool_sha256,status,started,finished,duration_ms,result_sha256,result_chars"
            rows = self.db.execute(
                f"SELECT {columns} FROM tool_receipts WHERE run_id=? ORDER BY step", (run_id,),
            ).fetchall()
        result = dict(zip(("run_id", "task_ref", "params_sha256", "started"), run))
        result["calls"] = [dict(zip(columns.split(","), row)) for row in rows]
        for call in result["calls"]:
            call["read_only"] = bool(call["read_only"])
        return result

    def append_trace(self, entry: dict, *, max_events: int = 500, max_chars: int = 2_097_152) -> int:
        """Journal an already-sanitized display event; never execution authority."""
        if (not isinstance(entry, dict) or type(max_events) is not int or not 1 <= max_events <= 500
                or type(max_chars) is not int or not 1 <= max_chars <= 2_097_152):
            raise ValueError("Invalid public trace bounds")
        # Validate before opening a transaction; bytes/opaque objects are forbidden.
        json.dumps(entry, allow_nan=False)
        with self.lock:
            if self.db.in_transaction:
                raise ValueError("Public trace must commit outside another owner transaction")
            try:
                cursor = self.db.execute("INSERT INTO trace_events(entry,encoded_bytes) VALUES('',0)")
                seq = cursor.lastrowid
                payload = json.dumps({**entry, "seq": seq}, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
                size = len(payload.encode("utf-8"))
                if size > max_chars:
                    raise ValueError("Public trace event exceeds retained byte budget")
                self.db.execute("UPDATE trace_events SET entry=?,encoded_bytes=? WHERE seq=?", (payload, size, seq))
                # Drop everything at and below the newest event that exceeds the
                # count or byte budget, in one statement: every fetched row would
                # release and retake the GIL on the event-loop thread.
                self.db.execute(
                    "DELETE FROM trace_events WHERE seq<=(SELECT MAX(seq) FROM (SELECT seq,"
                    "ROW_NUMBER() OVER newest AS retained,SUM(encoded_bytes) OVER newest AS total "
                    "FROM trace_events WINDOW newest AS (ORDER BY seq DESC)) WHERE retained>? OR total>?)",
                    (max_events, max_chars),
                )
                self.db.commit()
                return seq
            except Exception:
                self.db.rollback()
                raise

    def trace_snapshot(self, after_seq: int | None = None) -> dict:
        if after_seq is not None and (type(after_seq) is not int or after_seq < 0):
            raise ValueError("Invalid public trace cursor")
        with self.lock:
            oldest, latest = self.db.execute("SELECT MIN(seq),MAX(seq) FROM trace_events").fetchone()
            rows = self.db.execute(
                "SELECT entry FROM trace_events WHERE seq>? ORDER BY seq", (-1 if after_seq is None else after_seq,),
            ).fetchall()
        return {"oldest_seq": oldest, "latest_seq": latest, "events": [json.loads(row[0]) for row in rows]}

    def trace_history(self, after_seq: int | None = None) -> list[dict]:
        return self.trace_snapshot(after_seq)["events"]

    def trace_bounds(self) -> dict:
        with self.lock:
            oldest, latest = self.db.execute("SELECT MIN(seq),MAX(seq) FROM trace_events").fetchone()
        return {"oldest_seq": oldest, "latest_seq": latest}

    # ---------- runs ----------

    def record_run(self, *, overwrite: bool = True, commit: bool = True, **kw) -> None:
        values = {
            "objective": "",
            "activation_id": (_ACTIVE_OCCURRENCE.get() or ("", ""))[1]
                if (_ACTIVE_OCCURRENCE.get() or ("", ""))[0] == kw.get("task_ref") else "",
            "runbook_ref": "",
            "runbook_sha256": "",
            "reasoning_effort": "",
            "model": "",
            **kw,
        }
        task_ref = str(values.get("task_ref") or "")
        status = str(values.get("status") or "")
        agent = str(values.get("agent") or "")
        disposition_key = (
            self._extract_maintenance_no_change_key(
                str(values.get("id") or ""), task_ref, status, agent, values.get("trace"),
            )
            if task_ref in _MAINTENANCE_TASK_REFS
            and (status == "completed" or (status == "settled" and agent == "scheduler"))
            else None
        )
        with self.lock:
            if not commit and not self.db.in_transaction:
                raise ValueError("controller receipt requires an active owner transaction")
            self.db.execute(
                f"INSERT OR {'REPLACE' if overwrite else 'IGNORE'} INTO runs("
                "id,task_ref,objective,agent,started,finished,status,summary,trace,"
                "runbook_ref,runbook_sha256,reasoning_effort,model,activation_id) VALUES("
                ":id,:task_ref,:objective,:agent,:started,:finished,:status,:summary,:trace,"
                ":runbook_ref,:runbook_sha256,:reasoning_effort,:model,:activation_id)", values)
            if disposition_key is not None:
                self._ensure_maintenance_dispositions_backfilled_locked(commit=False)
                finished = values.get("finished")
                updated_at = (
                    datetime.fromtimestamp(float(finished), timezone.utc).isoformat()
                    if isinstance(finished, (int, float))
                    else datetime.now(timezone.utc).isoformat()
                )
                self.db.execute(
                    f"INSERT OR {'REPLACE' if overwrite else 'IGNORE'} INTO maintenance_dispositions("
                    "task_ref,candidate_key,candidate_revision,run_id,updated_at) VALUES(?,?,?,?,?)",
                    (*disposition_key, str(values.get("id") or ""), updated_at),
                )
            if commit:
                self.db.commit()
                if disposition_key is not None:
                    self._maintenance_dispositions_backfilled = True

    def runs(self, limit: int = 50) -> list[dict]:
        cols = [
            "id", "task_ref", "objective", "agent", "started", "finished", "status", "summary",
            "runbook_ref", "runbook_sha256", "reasoning_effort", "model", "activation_id",
        ]
        with self.lock:
            rows = self.db.execute(
                f"SELECT {','.join(cols)} FROM runs ORDER BY started DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(zip(cols, r)) for r in rows]

    def run_history_sample(self, *, since: float, until: float, limit: int = 200) -> dict:
        """Read one bounded diagnostic window without objectives or trace bodies."""
        if (not self._receipt_time(since) or not self._receipt_time(until) or since > until
                or type(limit) is not int or not 1 <= limit <= 200):
            raise ValueError("Invalid run history sample bounds")
        columns = "id,task_ref,started,finished,status,runbook_ref,runbook_sha256"
        with self.lock:
            rows = self.db.execute(
                f"SELECT {columns} FROM runs WHERE started>=? AND started<=? "
                "ORDER BY started DESC,id DESC LIMIT ?", (since, until, limit + 1),
            ).fetchall()
        return {"runs": [dict(zip(columns.split(","), row)) for row in rows[:limit]],
                "scan_complete": len(rows) <= limit}

    def tool_history_sample(self, *, since: float, until: float, limit: int = 400) -> dict:
        """Read bounded controller receipt metadata, including unfinished calls."""
        if (not self._receipt_time(since) or not self._receipt_time(until) or since > until
                or type(limit) is not int or not 1 <= limit <= 400):
            raise ValueError("Invalid Tool history sample bounds")
        columns = ("run_id", "task_ref", "call_id", "tool", "tool_ref", "tool_sha256", "started",
                   "finished", "status", "duration_ms")
        with self.lock:
            rows = self.db.execute(
                "SELECT t.run_id,r.task_ref,t.call_id,t.tool,t.tool_ref,t.tool_sha256,t.started,"
                "t.finished,t.status,t.duration_ms FROM tool_receipts t JOIN tool_receipt_runs r "
                "ON r.run_id=t.run_id WHERE t.started>=? AND t.started<=? "
                "ORDER BY t.started DESC,t.run_id,t.step LIMIT ?", (since, until, limit + 1),
            ).fetchall()
        return {"calls": [dict(zip(columns, row)) for row in rows[:limit]],
                "scan_complete": len(rows) <= limit}

    _RUN_COLUMNS = (
        "id", "task_ref", "objective", "agent", "started", "finished",
        "status", "summary", "trace", "runbook_ref", "runbook_sha256",
        "reasoning_effort", "model", "activation_id",
    )

    def run(self, run_id: str) -> dict | None:
        """Return one exact run row without interpreting its evidence."""
        with self.lock:
            row = self.db.execute(
                f"SELECT {','.join(self._RUN_COLUMNS)} FROM runs WHERE id=?",
                (run_id,),
            ).fetchone()
        return dict(zip(self._RUN_COLUMNS, row)) if row else None

    @staticmethod
    def _owner_maintenance_no_change_key(
        run_id: str, task_ref: str, trace: list,
    ) -> tuple[str, str, str] | None:
        """Read an explicit owner disposition without implying model execution."""
        if len(trace) != 1 or not isinstance(trace[0], dict) or set(trace[0]) != {"controller_disposition"}:
            return None
        receipt = trace[0]["controller_disposition"]
        if not isinstance(receipt, dict):
            return None

        def digest(value, length=64):
            return isinstance(value, str) and len(value) == length and all(char in "0123456789abcdef" for char in value)

        def exact_ref(value):
            return (isinstance(value, str) and 0 < len(value) <= 1024
                    and metadata_ref(value) == value and "\\" not in value
                    and not any(ord(char) < 32 for char in value)
                    and all(part and not part.startswith((".", "_")) for part in value.split("/")))

        params = receipt.get("candidate_params")
        fields = {"candidate_key", "candidate_revision", "candidate_refs", "candidate_kind", "candidate_signals",
                  "event", "target_task", "created_by_task_ref", "created_by_run_id", "activation_key"}
        if (receipt.get("kind") != "owner_maintenance_resolution"
                or receipt.get("disposition") != "no_change"
                or receipt.get("authorization") != "explicit_owner_request"
                or receipt.get("reviewed_by") != "Codex"
                or receipt.get("effect_applied") is not False or receipt.get("tools_executed") is not False
                or not isinstance(receipt.get("reason"), str) or not receipt["reason"].strip()
                or not exact_ref(task_ref) or not task_ref.startswith("Tasks/")
                or receipt.get("target_task") != task_ref
                or not isinstance(params, dict) or set(params) != fields
                or params.get("event") != "task.create" or params.get("target_task") != task_ref
                or params.get("created_by_task_ref") != "Tasks/curate"
                or not isinstance(params.get("created_by_run_id"), str) or not params["created_by_run_id"].strip()
                or not isinstance(params.get("candidate_kind"), str) or not params["candidate_kind"].strip()
                or not isinstance(params.get("candidate_signals"), dict)
                or not digest(params.get("candidate_key"), 20)
                or not digest(receipt.get("reviewed_candidate_key"), 20)
                or not digest(params.get("candidate_revision")) or not digest(receipt.get("reviewed_revision"))):
            return None
        refs = params.get("candidate_refs")
        articles = receipt.get("reviewed_articles")
        if (not isinstance(refs, list) or len(refs) != 2 or not all(exact_ref(ref) for ref in refs)
                or len({ref.casefold() for ref in refs}) != 2
                or not isinstance(articles, list) or len(articles) != 2
                or any(not isinstance(article, dict) or set(article) != {"ref", "sha256"}
                       or not exact_ref(article.get("ref")) or not digest(article.get("sha256")) for article in articles)
                or {article["ref"] for article in articles} != set(refs)):
            return None
        revision_key = hashlib.sha256(json.dumps(
            [task_ref, params["candidate_key"], params["candidate_revision"]], sort_keys=True,
        ).encode()).hexdigest()[:20]
        activation_key = params.get("activation_key")
        if (not isinstance(activation_key, str)
                or activation_key not in {params["candidate_key"], revision_key}
                or receipt.get("activation_key") != activation_key):
            return None
        try:
            params_hash = hashlib.sha256(json.dumps(params, sort_keys=True, allow_nan=False).encode()).hexdigest()
        except (TypeError, ValueError):
            return None
        expected_id = "settled-" + hashlib.sha256(
            (task_ref + "\0" + activation_key + "\0" + params_hash).encode()
        ).hexdigest()[:32]
        if receipt.get("params_sha256") != params_hash or run_id != expected_id:
            return None
        return task_ref, receipt["reviewed_candidate_key"], receipt["reviewed_revision"]

    @classmethod
    def _extract_maintenance_no_change_key(
        cls,
        run_id: str,
        task_ref: str,
        status: str,
        agent: str,
        raw_trace,
    ) -> tuple[str, str, str] | None:
        """Extract one controller-bound maintenance no-change key from a run row."""
        if task_ref not in _MAINTENANCE_TASK_REFS:
            return None
        if status == "settled":
            if agent != "scheduler" or not isinstance(raw_trace, str) or len(raw_trace.encode()) > 32_000:
                return None
        elif status != "completed":
            return None
        try:
            trace = json.loads(raw_trace or "[]") if isinstance(raw_trace, str) else raw_trace
        except (TypeError, ValueError, RecursionError):
            return None
        if not isinstance(trace, list):
            return None
        if status == "settled":
            return cls._owner_maintenance_no_change_key(run_id, task_ref, trace)
        activation = next(
            (
                item.get("maintenance_candidate")
                for item in trace
                if isinstance(item, dict)
                and isinstance(item.get("maintenance_candidate"), dict)
            ),
            None,
        )
        terminal = next(
            (
                item
                for item in reversed(trace)
                if isinstance(item, dict) and item.get("tool") == "task.complete"
            ),
            None,
        )
        if not activation or not terminal or terminal.get("accepted") is not True:
            return None
        args = terminal.get("args")
        evidence = args.get("evidence") if isinstance(args, dict) else None
        if not (
            isinstance(args, dict)
            and args.get("status") == "completed"
            and args.get("outcome") == "no_change"
            and isinstance(evidence, list)
            and any(isinstance(item, str) and item.strip() for item in evidence)
        ):
            return None
        candidate_key = str(activation.get("candidate_key", ""))
        candidate_revision = str(activation.get("candidate_revision", ""))
        candidate_refs = activation.get("candidate_refs")
        if not (
            str(task_ref).startswith("Tasks/")
            and activation.get("target_task") == task_ref
            and candidate_key
            and candidate_revision
            and isinstance(candidate_refs, list)
            and candidate_refs
        ):
            return None
        return str(task_ref), candidate_key, candidate_revision

    def _ensure_maintenance_dispositions_backfilled_locked(self, *, commit: bool = True) -> None:
        """Lazily backfill ``maintenance_dispositions`` once if empty while ``runs`` has rows."""
        if self._maintenance_dispositions_backfilled:
            return
        if self.db.execute("SELECT 1 FROM maintenance_dispositions LIMIT 1").fetchone() is not None:
            self._maintenance_dispositions_backfilled = True
            return
        if self.db.execute("SELECT 1 FROM runs LIMIT 1").fetchone() is None:
            if commit:
                self._maintenance_dispositions_backfilled = True
            return
        rows = self.db.execute(
            "SELECT id,task_ref,status,agent,trace,finished FROM runs "
            "WHERE task_ref IN ('Tasks/merge','Tasks/link','Tasks/improve','Tasks/archive') "
            "AND (status='completed' OR (status='settled' AND agent='scheduler'))"
        ).fetchall()
        records: list[tuple[str, str, str, str, str]] = []
        for run_id, task_ref, status, agent, raw_trace, finished in rows:
            key = self._extract_maintenance_no_change_key(
                str(run_id or ""), str(task_ref or ""), str(status or ""), str(agent or ""), raw_trace,
            )
            if key is None:
                continue
            updated_at = (
                datetime.fromtimestamp(float(finished), timezone.utc).isoformat()
                if isinstance(finished, (int, float))
                else datetime.now(timezone.utc).isoformat()
            )
            records.append((*key, str(run_id or ""), updated_at))
        if records:
            self.db.executemany(
                "INSERT OR IGNORE INTO maintenance_dispositions("
                "task_ref,candidate_key,candidate_revision,run_id,updated_at) VALUES(?,?,?,?,?)",
                records,
            )
            if commit:
                self.db.commit()
        if commit:
            self._maintenance_dispositions_backfilled = True

    def maintenance_no_change_keys(self) -> set[tuple[str, str, str]]:
        """Return only controller-bound, evidenced maintenance no-change results."""
        with self.lock:
            self._ensure_maintenance_dispositions_backfilled_locked(commit=True)
            rows = self.db.execute(
                "SELECT task_ref,candidate_key,candidate_revision FROM maintenance_dispositions"
            ).fetchall()
        return {
            (str(task_ref), str(candidate_key), str(candidate_revision))
            for task_ref, candidate_key, candidate_revision in rows
        }

    # ---------- durable peer continuations ----------

    _CONTINUATION_COLUMNS = (
        "id", "caller_task_ref", "caller_run_id", "target_task_ref",
        "target_activation_key", "objective", "conversation_id",
        "reply_to_turn_id", "reply_source", "status", "handoff_source_id",
        "ingest_run_id", "result", "resumed_run_id", "created_at", "updated_at", "await_publication",
    )

    def _continuation_row(self, row) -> dict | None:
        return dict(zip(self._CONTINUATION_COLUMNS, row)) if row else None

    @staticmethod
    def _continuation_result(value: dict) -> str:
        payload = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
        if len(payload) > 16_000:
            raise ValueError("continuation result exceeds its durable bound")
        return payload

    def create_continuation(
        self,
        *,
        caller_task_ref: str,
        caller_run_id: str,
        target_task_ref: str,
        target_activation_key: str,
        objective: str,
        conversation_id: str = "",
        reply_to_turn_id: str = "",
        reply_source: str = "",
        await_publication: bool = False,
    ) -> dict:
        """Create one immutable causal wait, idempotently by caller run."""
        continuation_id = "continuation-" + hashlib.sha256(
            "\0".join((caller_run_id, target_task_ref, target_activation_key)).encode()
        ).hexdigest()[:24]
        now = time.time()
        values = {
            "id": continuation_id,
            "caller_task_ref": caller_task_ref,
            "caller_run_id": caller_run_id,
            "target_task_ref": target_task_ref,
            "target_activation_key": target_activation_key,
            "objective": objective,
            "conversation_id": conversation_id,
            "reply_to_turn_id": reply_to_turn_id,
            "reply_source": reply_source,
            "await_publication": int(await_publication),
            "status": "waiting",
            "handoff_source_id": "",
            "ingest_run_id": "",
            "result": "{}",
            "resumed_run_id": "",
            "created_at": now,
            "updated_at": now,
        }
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                existing = self.db.execute(
                    f"SELECT {','.join(self._CONTINUATION_COLUMNS)} "
                    "FROM task_continuations WHERE caller_run_id=?",
                    (caller_run_id,),
                ).fetchone()
                if existing:
                    row = self._continuation_row(existing)
                    immutable = {
                        "caller_task_ref": caller_task_ref,
                        "target_task_ref": target_task_ref,
                        "target_activation_key": target_activation_key,
                        "objective": objective,
                        "conversation_id": conversation_id,
                        "reply_to_turn_id": reply_to_turn_id,
                        "reply_source": reply_source,
                        "await_publication": int(await_publication),
                    }
                    if any(row[key] != value for key, value in immutable.items()):
                        raise ValueError("caller run is already bound to a different continuation")
                    self.db.commit()
                    return row
                self.db.execute(
                    "INSERT INTO task_continuations("
                    + ",".join(self._CONTINUATION_COLUMNS)
                    + ") VALUES("
                    + ",".join(f":{name}" for name in self._CONTINUATION_COLUMNS)
                    + ")",
                    values,
                )
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
        return values

    def continuation_for_caller(self, caller_run_id: str) -> dict | None:
        with self.lock:
            row = self.db.execute(
                f"SELECT {','.join(self._CONTINUATION_COLUMNS)} "
                "FROM task_continuations WHERE caller_run_id=?",
                (caller_run_id,),
            ).fetchone()
        return self._continuation_row(row)

    def bind_continuation_handoff(self, caller_run_id: str, source_id: str) -> dict | None:
        """Bind Darwin's exact handoff Source to its waiting caller."""
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                row = self.db.execute(
                    f"SELECT {','.join(self._CONTINUATION_COLUMNS)} "
                    "FROM task_continuations WHERE caller_run_id=?",
                    (caller_run_id,),
                ).fetchone()
                current = self._continuation_row(row)
                if current is None:
                    self.db.commit()
                    return None
                if current["handoff_source_id"] and current["handoff_source_id"] != source_id:
                    raise ValueError("continuation is already bound to another handoff Source")
                self.db.execute(
                    "UPDATE task_continuations SET handoff_source_id=?,status='ingesting',"
                    "updated_at=? WHERE id=? AND status IN ('waiting','ingesting')",
                    (source_id, time.time(), current["id"]),
                )
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
        return self.continuation_for_caller(caller_run_id)

    def bind_continuation_ingest(self, source_id: str, ingest_run_id: str) -> dict | None:
        """Bind Alexandria's exact Ingest run before proposals can be decided."""
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                row = self.db.execute(
                    f"SELECT {','.join(self._CONTINUATION_COLUMNS)} "
                    "FROM task_continuations WHERE handoff_source_id=?",
                    (source_id,),
                ).fetchone()
                current = self._continuation_row(row)
                if current is None:
                    self.db.commit()
                    return None
                if not current["await_publication"]:
                    self.db.commit()
                    return current
                if current["ingest_run_id"] and current["ingest_run_id"] != ingest_run_id:
                    raise ValueError("continuation is already bound to another Ingest run")
                self.db.execute(
                    "UPDATE task_continuations SET ingest_run_id=?,status='ingesting',"
                    "updated_at=? WHERE id=? AND status IN ('ingesting','waiting')",
                    (ingest_run_id, time.time(), current["id"]),
                )
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
        return self.continuation_for_caller(current["caller_run_id"])

    def _ready_continuation(self, continuation_id: str, result: dict) -> None:
        payload = self._continuation_result(result)
        with self.lock:
            self.db.execute(
                "UPDATE task_continuations SET status='ready',result=?,updated_at=? "
                "WHERE id=? AND status IN ('waiting','ingesting')",
                (payload, time.time(), continuation_id),
            )
            self.db.commit()

    def resolve_research_finding(self, caller_run_id: str, research_run_id: str, source: dict) -> bool:
        """Resume from an attested finding, without falsely claiming publication."""
        row = self.continuation_for_caller(caller_run_id)
        run = self.run(research_run_id)
        if not row or row["await_publication"] or row["status"] not in {"waiting", "ingesting"}:
            return False
        if (not run or run.get("status") != "completed" or run.get("task_ref") != row["target_task_ref"]
                or source.get("id") != row["handoff_source_id"] or source.get("immutable") is not True
                or source.get("citation") != "source://" + str(source.get("id"))):
            raise ValueError("Research finding lacks its exact completed run and immutable handoff")
        content = source.get("content")
        if not isinstance(content, str) or source.get("content_sha256") != "sha256:" + hashlib.sha256(content.encode()).hexdigest():
            raise ValueError("Research finding content does not match its attested Source hash")
        self._ready_continuation(row["id"], {
            "disposition": "evidenced_finding", "publication": "not_required_for_reply",
            "accepted_knowledge": False, "research_run_id": research_run_id,
            "source_id": source["id"], "source_citation": source["citation"],
            "content_sha256": source["content_sha256"], "captured_at": source.get("captured_at"),
            "finding": content[:10000], "finding_truncated": len(content) > 10000,
        })
        return True

    def resolve_research_failure(self, caller_run_id: str, research_run_id: str) -> bool:
        row = self.continuation_for_caller(caller_run_id)
        run = self.run(research_run_id)
        if not row or not run or run.get("task_ref") != row["target_task_ref"] or run.get("status") not in {"failed", "blocked"}:
            return False
        self._ready_continuation(row["id"], {"disposition": "research_failed", "accepted_knowledge": False,
            "research_run_id": research_run_id, "summary": str(run.get("summary", ""))[:2000],
            "rule": "Report the exact blocker; no successful research or publication was established."})
        return True

    def resolve_research_no_change(
        self,
        caller_run_id: str,
        research_run_id: str,
        evidence: dict,
    ) -> bool:
        row = self.continuation_for_caller(caller_run_id)
        if not row or row["handoff_source_id"]:
            return False
        self._ready_continuation(row["id"], {
            "disposition": "no_change",
            "research_run_id": research_run_id,
            **evidence,
        })
        return True

    def resolve_ingest_no_change(
        self,
        source_id: str,
        ingest_run_id: str,
        evidence: dict,
    ) -> bool:
        with self.lock:
            row = self.db.execute(
                f"SELECT {','.join(self._CONTINUATION_COLUMNS)} "
                "FROM task_continuations WHERE handoff_source_id=? AND ingest_run_id=?",
                (source_id, ingest_run_id),
            ).fetchone()
        continuation = self._continuation_row(row)
        if continuation is None:
            return False
        self._ready_continuation(continuation["id"], {
            "disposition": "no_change",
            "source_id": source_id,
            "ingest_run_id": ingest_run_id,
            **evidence,
        })
        return True

    def sync_review_notifications(self, kind: str, items: list[dict]) -> None:
        """Reconcile controller notifications; acknowledgement never clears health."""
        if kind not in ("health", "source-changed") or any(
                not isinstance(item.get("file"), str) for item in items):
            raise ValueError("invalid Review notification")
        desired = {item["file"]: json.dumps(item, sort_keys=True) for item in items}
        with self.lock:
            try:
                self.db.execute("BEGIN IMMEDIATE")
                existing = {row[0]: row[1:] for row in self.db.execute(
                    "SELECT id,payload,state FROM review_notifications WHERE kind=?", (kind,))}
                now = time.time()
                for identity, payload in desired.items():
                    old = existing.get(identity)
                    if old and old[0] == payload and old[1] != "resolved":
                        continue
                    self.db.execute(
                        "INSERT INTO review_notifications VALUES(?,?,?,'pending',?,?) "
                        "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, "
                        "state=CASE WHEN review_notifications.state='resolved' THEN 'pending' "
                        "ELSE review_notifications.state END,updated_at=excluded.updated_at",
                        (identity, kind, payload, now, now))
                for identity, (_, state) in existing.items():
                    if identity not in desired and state != "resolved":
                        self.db.execute("UPDATE review_notifications SET state='resolved',updated_at=? WHERE id=?",
                                        (now, identity))
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise

    def review_notifications(self) -> list[dict]:
        with self.lock:
            return [{**json.loads(payload), "proposed_at": created_at}
                    for payload, created_at in self.db.execute(
                        "SELECT payload,created_at FROM review_notifications WHERE state='pending' "
                        "ORDER BY created_at,id")]

    def acknowledge_review_notification(self, identity: str) -> dict:
        with self.lock:
            row = self.db.execute("SELECT state FROM review_notifications WHERE id=?", (identity,)).fetchone()
            if row is None:
                raise FileNotFoundError("Review notification not found")
            if row[0] == "pending":
                self.db.execute("UPDATE review_notifications SET state='acknowledged',updated_at=? WHERE id=?",
                                (time.time(), identity))
                self.db.commit()
            return {"notification": identity, "status": "acknowledged" if row[0] != "resolved" else "resolved",
                    "health_changed": False}

    def record_review_decision(
        self,
        *,
        proposal_id: str,
        run_id: str,
        task_ref: str,
        target: str,
        decision: str,
    ) -> dict:
        self.record_review_decisions([dict(
            proposal_id=proposal_id, run_id=run_id, task_ref=task_ref,
            target=target, decision=decision,
        )])
        return self.review_outcome(run_id)

    def record_review_decisions(self, decisions: list[dict], *, commit: bool = True) -> None:
        """Record one bounded Review disposition, optionally in its owner's transaction."""
        if not isinstance(decisions, list) or not 1 <= len(decisions) <= 24:
            raise ValueError("a review disposition requires 1-24 decisions")
        if any(row.get("decision") not in {"approved", "rejected"} for row in decisions):
            raise ValueError("invalid review decision")
        with self.lock:
            if commit:
                self.db.execute("BEGIN IMMEDIATE")
            elif not self.db.in_transaction:
                raise ValueError("group review requires an active owner transaction")
            try:
                for row in decisions:
                    values = tuple(row[key] for key in (
                        "proposal_id", "run_id", "task_ref", "target", "decision",
                    )) + (time.time(),)
                    existing = self.db.execute(
                        "SELECT run_id,task_ref,target,decision,decided_at "
                        "FROM review_decisions WHERE proposal_id=?", (values[0],),
                    ).fetchone()
                    if existing and existing[:4] != values[1:5]:
                        raise ValueError("proposal already has a different review decision")
                    if not existing:
                        self.db.execute(
                            "INSERT INTO review_decisions("
                            "proposal_id,run_id,task_ref,target,decision,decided_at"
                            ") VALUES(?,?,?,?,?,?)", values,
                        )
                if commit:
                    self.db.commit()
            except Exception:
                if commit:
                    self.db.rollback()
                raise

    def review_outcome(self, run_id: str) -> dict:
        with self.lock:
            rows = self.db.execute(
                "SELECT decision,target FROM review_decisions "
                "WHERE run_id=? ORDER BY decided_at,proposal_id",
                (run_id,),
            ).fetchall()
        approved = [target for decision, target in rows if decision == "approved"]
        rejected = [target for decision, target in rows if decision == "rejected"]
        return {
            "run_id": run_id,
            "approved_count": len(approved),
            "rejected_count": len(rejected),
            "approved_targets": approved,
            "rejected_targets": rejected,
        }

    def review_decision(self, proposal_id: str) -> dict | None:
        columns = ("proposal_id", "run_id", "task_ref", "target", "decision", "decided_at")
        with self.lock:
            row = self.db.execute(
                "SELECT " + ",".join(columns)
                + " FROM review_decisions WHERE proposal_id=?",
                (proposal_id,),
            ).fetchone()
        return dict(zip(columns, row)) if row else None

    def resolve_ingest_review(self, ingest_run_id: str) -> str:
        outcome = self.review_outcome(ingest_run_id)
        with self.lock:
            row = self.db.execute(
                f"SELECT {','.join(self._CONTINUATION_COLUMNS)} "
                "FROM task_continuations WHERE ingest_run_id=?",
                (ingest_run_id,),
            ).fetchone()
        continuation = self._continuation_row(row)
        if continuation is None:
            return ""
        if outcome["approved_count"]:
            self._ready_continuation(continuation["id"], {
                "disposition": "approved",
                "source_id": continuation["handoff_source_id"],
                "ingest_run_id": ingest_run_id,
                "review": outcome,
            })
            return "ready"
        if outcome["rejected_count"]:
            payload = self._continuation_result({
                "disposition": "rejected",
                "source_id": continuation["handoff_source_id"],
                "ingest_run_id": ingest_run_id,
                "review": outcome,
            })
            with self.lock:
                self.db.execute(
                    "UPDATE task_continuations SET status='rejected',result=?,updated_at=? "
                    "WHERE id=? AND status IN ('waiting','ingesting')",
                    (payload, time.time(), continuation["id"]),
                )
                self.db.commit()
            return "rejected"
        return ""

    def ready_continuations(self, limit: int = 20) -> list[dict]:
        with self.lock:
            rows = self.db.execute(
                f"SELECT {','.join(self._CONTINUATION_COLUMNS)} "
                "FROM task_continuations WHERE status='ready' "
                "ORDER BY created_at LIMIT ?",
                (max(0, limit),),
            ).fetchall()
        return [self._continuation_row(row) for row in rows]

    def claim_continuation(self, continuation_id: str) -> dict | None:
        """Claim at most once; a crash never automatically replays the resumed Task."""
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                changed = self.db.execute(
                    "UPDATE task_continuations SET status='claimed',updated_at=? "
                    "WHERE id=? AND status='ready'",
                    (time.time(), continuation_id),
                ).rowcount
                row = self.db.execute(
                    f"SELECT {','.join(self._CONTINUATION_COLUMNS)} "
                    "FROM task_continuations WHERE id=?",
                    (continuation_id,),
                ).fetchone()
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
        return self._continuation_row(row) if changed else None

    def finish_continuation(
        self,
        continuation_id: str,
        *,
        resumed_run_id: str,
        completed: bool,
    ) -> None:
        with self.lock:
            self.db.execute(
                "UPDATE task_continuations SET status=?,resumed_run_id=?,updated_at=? "
                "WHERE id=? AND status='claimed'",
                (
                    "resumed" if completed else "resume_failed",
                    resumed_run_id,
                    time.time(),
                    continuation_id,
                ),
            )
            self.db.commit()

    # ---------- deferred observation finalization ----------

    def defer_observation_finalization(
        self,
        conversation_id: str,
        session_boundary: str,
        *,
        error: str = "",
    ) -> None:
        now = time.time()
        with self.lock:
            self.db.execute(
                "INSERT INTO deferred_observation_finalizations("
                "conversation_id,session_boundary,created_at,updated_at,last_error"
                ") VALUES(?,?,?,?,?) ON CONFLICT(conversation_id) DO UPDATE SET "
                "session_boundary=excluded.session_boundary,updated_at=excluded.updated_at,"
                "last_error=excluded.last_error",
                (conversation_id, session_boundary, now, now, error[:1000]),
            )
            self.db.commit()

    def deferred_observation_finalizations(self) -> list[dict]:
        with self.lock:
            rows = self.db.execute(
                "SELECT conversation_id,session_boundary,created_at,updated_at,last_error "
                "FROM deferred_observation_finalizations ORDER BY created_at"
            ).fetchall()
        columns = ("conversation_id", "session_boundary", "created_at", "updated_at", "last_error")
        return [dict(zip(columns, row)) for row in rows]

    def complete_observation_finalization(self, conversation_id: str) -> None:
        with self.lock:
            self.db.execute(
                "DELETE FROM deferred_observation_finalizations WHERE conversation_id=?",
                (conversation_id,),
            )
            self.db.commit()

    # ---------- Executive conversation ----------

    _CONVERSATION_TURN_COLUMNS = (
        "id", "conversation_id", "sequence", "role", "source", "text",
        "run_id", "reply_to", "state", "created_at",
    )

    def active_conversation_id(self) -> str:
        """Return the persisted Executive conversation, creating it once."""
        with self.lock:
            row = self.db.execute(
                "SELECT value FROM conversation_state WHERE key='executive.active'"
            ).fetchone()
            if row:
                return str(row[0])

            conversation_id = f"conversation-{uuid.uuid4().hex}"
            self.db.execute("BEGIN IMMEDIATE")
            try:
                row = self.db.execute(
                    "SELECT value FROM conversation_state WHERE key='executive.active'"
                ).fetchone()
                if row:
                    self.db.commit()
                    return str(row[0])
                self.db.execute(
                    "INSERT INTO conversations(id,created_at) VALUES(?,?)",
                    (conversation_id, time.time()),
                )
                self.db.execute(
                    "INSERT INTO conversation_state(key,value) VALUES('executive.active',?)",
                    (conversation_id,),
                )
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
            return conversation_id

    def new_conversation(self) -> str:
        """Select a fresh Executive conversation without deleting older turns."""
        conversation_id = f"conversation-{uuid.uuid4().hex}"
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute(
                    "INSERT INTO conversations(id,created_at) VALUES(?,?)",
                    (conversation_id, time.time()),
                )
                self.db.execute(
                    "INSERT INTO conversation_state(key,value) VALUES('executive.active',?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (conversation_id,),
                )
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
        return conversation_id

    def append_conversation_turn(
        self,
        *,
        conversation_id: str,
        role: str,
        source: str,
        text: str,
        run_id: str | None,
        reply_to: str | None,
        state: str,
        owner_request: tuple[str, str] | None = None,
    ) -> dict:
        """Atomically append the next ordered turn to one conversation."""
        if state != "final":
            raise ValueError("only final public conversation turns may be persisted")
        if role == "user" and reply_to is not None:
            raise ValueError("a user turn cannot reply to another turn")
        if role == "assistant" and reply_to is None:
            raise ValueError("an assistant turn must reply to one exact user turn")
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                known = self.db.execute(
                    "SELECT 1 FROM conversations WHERE id=?", (conversation_id,)
                ).fetchone()
                if not known:
                    raise ValueError(f"unknown conversation: {conversation_id}")
                if reply_to is not None:
                    parent = self.db.execute(
                        "SELECT conversation_id,role FROM conversation_turns WHERE id=?",
                        (reply_to,),
                    ).fetchone()
                    if not parent or parent != (conversation_id, "user"):
                        raise ValueError("reply_to must name a user turn in this conversation")
                    if state == "final" and self.db.execute(
                        "SELECT 1 FROM conversation_turns WHERE reply_to=? "
                        "AND role='assistant' AND state IN ('final','interrupted')",
                        (reply_to,),
                    ).fetchone():
                        raise ValueError("user turn already has a final assistant reply")
                sequence = int(self.db.execute(
                    "SELECT COALESCE(MAX(sequence),0)+1 FROM conversation_turns "
                    "WHERE conversation_id=?",
                    (conversation_id,),
                ).fetchone()[0])
                row = {
                    "id": f"turn-{uuid.uuid4().hex}",
                    "conversation_id": conversation_id,
                    "sequence": sequence,
                    "role": role,
                    "source": source,
                    "text": text,
                    "run_id": run_id,
                    "reply_to": reply_to,
                    "state": state,
                    "created_at": time.time(),
                }
                self.db.execute(
                    "INSERT INTO conversation_turns("
                    + ",".join(self._CONVERSATION_TURN_COLUMNS)
                    + ") VALUES("
                    + ",".join(f":{name}" for name in self._CONVERSATION_TURN_COLUMNS)
                    + ")",
                    row,
                )
                if owner_request is not None:
                    self.db.execute("INSERT INTO owner_commands(request_id,digest,turn_id) VALUES(?,?,?)",
                                    (*owner_request, row["id"]))
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
        return row

    def owner_command_request(self, request_id: str, digest: str | None = None) -> dict | None:
        with self.lock:
            row = self.db.execute("SELECT digest,turn_id,status,run_id,summary FROM owner_commands WHERE request_id=?",
                                  (request_id,)).fetchone()
        if row is None:
            return None
        if digest is not None and row[0] != digest:
            raise ValueError("Request UUID was already used for different command bytes")
        turn = self.conversation_turn(row[1])
        return {**turn, "command_status": row[2], "command_run_id": row[3], "command_summary": row[4]} if turn else None

    def finish_owner_command(self, request_id: str, status: str, run_id: str | None, summary: str):
        with self.lock:
            self.db.execute("UPDATE owner_commands SET status=?,run_id=?,summary=? "
                            "WHERE request_id=? AND status='admitted'",
                            (status, run_id, summary[:2000], request_id))
            self.db.commit()

    def conversation_turns(
        self,
        conversation_id: str,
        *,
        before_sequence: int | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        """Read turns in chronological order, optionally selecting the newest N."""
        where = "conversation_id=?"
        params: list[object] = [conversation_id]
        if before_sequence is not None:
            where += " AND sequence<?"
            params.append(before_sequence)
        columns = ",".join(self._CONVERSATION_TURN_COLUMNS)
        if limit is None:
            query = f"SELECT {columns} FROM conversation_turns WHERE {where} ORDER BY sequence"
        else:
            query = (
                f"SELECT {columns} FROM (SELECT {columns} FROM conversation_turns "
                f"WHERE {where} ORDER BY sequence DESC LIMIT ?) ORDER BY sequence"
            )
            params.append(max(0, limit))
        with self.lock:
            rows = self.db.execute(query, params).fetchall()
        return [dict(zip(self._CONVERSATION_TURN_COLUMNS, row)) for row in rows]

    def conversation_turn(self, turn_id: str) -> dict | None:
        with self.lock:
            row = self.db.execute(
                "SELECT " + ",".join(self._CONVERSATION_TURN_COLUMNS)
                + " FROM conversation_turns WHERE id=?",
                (turn_id,),
            ).fetchone()
        return dict(zip(self._CONVERSATION_TURN_COLUMNS, row)) if row else None

    def assistant_reply_for(self, user_turn_id: str) -> dict | None:
        with self.lock:
            row = self.db.execute(
                "SELECT " + ",".join(self._CONVERSATION_TURN_COLUMNS)
                + " FROM conversation_turns WHERE reply_to=? AND role='assistant' "
                "AND state IN ('final','interrupted') ORDER BY sequence LIMIT 1",
                (user_turn_id,),
            ).fetchone()
        return dict(zip(self._CONVERSATION_TURN_COLUMNS, row)) if row else None

    def mark_conversation_turn_interrupted(self, turn_id: str) -> dict | None:
        """Owner speech cut off this accepted spoken reply; its text stays.

        An interrupted reply is still the turn's one accepted reply for every
        reader; only its delivery was partial.
        """
        with self.lock, self.db:
            changed = self.db.execute(
                "UPDATE conversation_turns SET state='interrupted' "
                "WHERE id=? AND role='assistant' AND state='final'",
                (turn_id,),
            ).rowcount
        return self.conversation_turn(turn_id) if changed else None


    _SOURCE_COLUMNS = (
        "id", "path", "source_type", "source_ref", "media_type", "captured_at",
        "content_sha256", "material_sha256", "material", "created_at",
        "event_key", "event_dispatched_at", "origin_source_id",
    )

    def record_source(self, **kw) -> bool:
        with self.lock:
            try:
                self.db.execute("BEGIN IMMEDIATE")
                self.db.execute(
                    "INSERT INTO source_evidence(" + ",".join(self._SOURCE_COLUMNS)
                    + ") VALUES(" + ",".join(f":{name}" for name in self._SOURCE_COLUMNS) + ")",
                    {"origin_source_id": "", **kw},
                )
                self.db.commit()
                return True
            except BaseException:
                self.db.rollback()
                raise

    def _source_row(self, row) -> dict | None:
        return dict(zip(self._SOURCE_COLUMNS, row)) if row else None

    def source(self, source_id: str) -> dict | None:
        with self.lock:
            row = self.db.execute(
                f"SELECT {','.join(self._SOURCE_COLUMNS)} FROM source_evidence WHERE id=?",
                (source_id,),
            ).fetchone()
        return self._source_row(row)

    def source_by_material(self, material_sha256: str) -> dict | None:
        with self.lock:
            row = self.db.execute(
                f"SELECT {','.join(self._SOURCE_COLUMNS)} FROM source_evidence "
                "WHERE material_sha256=?",
                (material_sha256,),
            ).fetchone()
        return self._source_row(row)

    def source_by_fingerprint(
        self, lane: str, source_type: str, source_ref: str,
        media_type: str, content_sha256: str,
    ) -> dict | None:
        with self.lock:
            row = self.db.execute(
                f"SELECT {','.join(self._SOURCE_COLUMNS)} FROM source_evidence WHERE "
                "source_type=? AND source_ref=? AND media_type=? AND content_sha256=? "
                "AND path LIKE ? "
                "ORDER BY created_at LIMIT 1",
                (source_type, source_ref, media_type, content_sha256, f"{lane}/%"),
            ).fetchone()
        return self._source_row(row)

    def source_paths(self) -> set[str]:
        """Return every registered Source path under the ledger lock."""
        with self.lock:
            rows = self.db.execute("SELECT path FROM source_evidence").fetchall()
        return {str(row[0]) for row in rows}

    def changed_web_sources(self) -> list[dict]:
        """External web Sources (http[s] source_ref) captured in more than one
        content version, each with its current version and superseded older ids.

        A Knowledge citation pins ``source://<id>`` (one content version); when
        the same URL is re-fetched with changed bytes, dedup misses and a new id
        supersedes it. This lets the Review owner find Articles that still cite a
        stale version. System evidence is excluded (its publisher refreshes it).
        """
        with self.lock:
            rows = self.db.execute(
                "SELECT id,source_ref,content_sha256,captured_at,created_at FROM source_evidence "
                "WHERE path NOT LIKE 'system/%' "
                "AND (source_ref LIKE 'http://%' OR source_ref LIKE 'https://%') "
                "ORDER BY source_ref,created_at"
            ).fetchall()
        groups: dict[str, list] = {}
        for sid, ref, sha, captured_at, created_at in rows:
            groups.setdefault(ref, []).append((sid, sha, captured_at))
        changed = []
        for ref, versions in groups.items():
            # Same-sha re-fetches never create a new row (dedup by fingerprint),
            # so more than one distinct sha for a ref means the page changed.
            if len({sha for _id, sha, _c in versions}) < 2:
                continue
            current_id, current_sha, current_captured = versions[-1]
            superseded = [sid for sid, sha, _c in versions[:-1] if sha != current_sha]
            if superseded:
                changed.append({
                    "source_ref": ref, "current_id": current_id,
                    "current_sha256": current_sha, "current_captured_at": current_captured,
                    "superseded_ids": superseded,
                })
        return changed

    def pending_source_events(self, limit: int = 100) -> list[dict]:
        with self.lock:
            rows = self.db.execute(
                f"SELECT {','.join(self._SOURCE_COLUMNS)} FROM source_evidence "
                "WHERE event_key IS NOT NULL AND event_dispatched_at IS NULL "
                "ORDER BY created_at LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._source_row(row) for row in rows]

    def mark_source_event_dispatched(self, source_id: str, dispatched_at: float) -> None:
        with self.lock:
            self.db.execute(
                "UPDATE source_evidence SET event_dispatched_at=? "
                "WHERE id=? AND event_key IS NOT NULL AND event_dispatched_at IS NULL",
                (dispatched_at, source_id),
            )
            self.db.commit()

    def sources(self, limit: int = 500) -> list[dict]:
        with self.lock:
            rows = self.db.execute(
                f"SELECT {','.join(self._SOURCE_COLUMNS)} FROM source_evidence "
                "ORDER BY captured_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._source_row(row) for row in rows]


INDEX = Index()
