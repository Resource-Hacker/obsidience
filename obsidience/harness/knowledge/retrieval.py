"""Fast hybrid retrieval shared by every Obsidience activation.

FTS and dense-vector ranks fuse deterministically, then a small allowance of
direct graph neighbors enriches the strongest accepted Knowledge matches.
There is no generative expansion, cross-encoder, or elapsed-time deadline.
Edges dispatch; retrieval only supplies context and may nominate a Task.
"""

from __future__ import annotations

import math
import time
import re
from datetime import datetime, timezone

from ..config import CONFIG
from .format import ARTICLE_TYPES, lifecycle_metadata
from .index import INDEX, embedding_chunks, section_heading_at
from .vault import SOURCE_DIRS, SYSTEM_DIRS, Note, Resolver, iter_notes, load_note

RRF_ORIGINAL_WEIGHT = 2.0
FAST_CONTEXT_LIMIT = 5
FAST_CONTEXT_DIRECT_FLOOR = 3
FAST_CONTEXT_GRAPH_LIMIT = 2
FAST_CONTEXT_ACCOUNTING_LIMIT = 32
# RRF is rank-only, so it nominates Articles even when nothing is relevant.
# Interactive fast context applies the cosine floor strictly to dense hits,
# keeps strong non-folder-index BM25 hits (including lexical-only degradation
# when the embeddings service is unavailable), and drops folder-index hubs.
# Recalibrated 2026-10-09 for EmbeddingGemma 2 (768-d, task prefixes, best
# 1,600-char chunk) on 684 owner utterances and 39 labeled knowledge questions.
FAST_CONTEXT_MIN_SIMILARITY = 0.75
FAST_CONTEXT_MIN_BM25 = 0.1
FAST_CONTEXT_LEXICAL_RATIO = 0.5
PREWARM_QUERY = "Obsidience activation knowledge"

# Bounded additive authority/freshness priors (max total ~0.12 so they break
# ties and elevate authoritative/verified/central/recent Articles without ever
# overriding a strong semantic relevance gap).
_CONTEXT_ROLE_BOOST: dict[str, float] = {
    "constraint": 0.045,
    "decision": 0.040,
    "reference": 0.020,
    "inventory": 0.015,
    "working": 0.0,
}
_VERIFIED_BOOST = 0.025
_CENTRALITY_MAX_BOOST = 0.030
_CENTRALITY_SCALE = 0.010
_RECENCY_MAX_BOOST = 0.020
_RECENCY_HALF_LIFE_DAYS = 30.0

_PASSAGE_STOPWORDS = frozenset({
    "the", "this", "that", "with", "from", "what", "which", "please", "about", "would", "could",
})
_DEDUP_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "been", "being", "by", "for", "from",
    "had", "has", "have", "in", "into", "is", "it", "its", "of", "on", "or",
    "that", "the", "their", "this", "to", "was", "were", "with",
})
_MD_HEADING_LINE = re.compile(r"^\s*#{1,6}\s+\S")
_MD_FENCE_LINE = re.compile(r"^\s*(`{3,}|~{3,})")

# ---------- fusion ----------

def rrf_fuse(lanes: list[tuple[float, list[tuple]]], k: int | None = None) -> list[str]:
    """Weighted reciprocal-rank fusion: lanes are (weight, results)."""
    k = k or CONFIG.rrf_k
    scores: dict[str, float] = {}
    for weight, lane in lanes:
        for rank, (ref, *_score) in enumerate(lane):
            scores[ref] = scores.get(ref, 0.0) + weight / (k + rank + 1)
    return [r for r, _ in sorted(scores.items(), key=lambda kv: -kv[1])]


def _is_verified(meta: dict) -> bool:
    verified = meta.get("verified")
    if isinstance(verified, dict):
        return bool(verified.get("by"))
    if isinstance(verified, list):
        return any(isinstance(item, dict) and item.get("by") for item in verified)
    return bool(verified)


def _inbound_link_graph(notes: list[Note], res: Resolver) -> tuple[dict[str, set[str]], dict[str, int]]:
    """Compute inbound backlink adjacency and unique inbound link counts once."""
    backlinks: dict[str, set[str]] = {}
    inbound_counts: dict[str, int] = {}
    for note in notes:
        seen_targets: set[str] = set()
        for raw in note.links:
            target = res.resolve(raw)
            if target and target.ref != note.ref and target.ref not in seen_targets:
                seen_targets.add(target.ref)
                backlinks.setdefault(target.ref, set()).add(note.ref)
                inbound_counts[target.ref] = inbound_counts.get(target.ref, 0) + 1
    return backlinks, inbound_counts


def hybrid_fuse(
    lexical: list[tuple],
    dense: list[tuple],
    *,
    weight: float = RRF_ORIGINAL_WEIGHT,
    k: int | None = None,
    notes_by_ref: dict[str, Note] | None = None,
    inbound_counts: dict[str, int] | None = None,
    now: datetime | None = None,
) -> list[tuple[str, float]]:
    """Score-aware hybrid fusion: normalized cosine + normalized BM25 + RRF consensus + bounded priors."""
    if not lexical and not dense:
        return []
    rrf_k = k or CONFIG.rrf_k
    lexical_scores: dict[str, float] = {}
    dense_scores: dict[str, float] = {}
    rrf_scores: dict[str, float] = {}

    for rank, hit in enumerate(lexical):
        ref = hit[0]
        score = max(0.0, float(hit[1]))
        lexical_scores[ref] = max(lexical_scores.get(ref, 0.0), score)
        rrf_scores[ref] = rrf_scores.get(ref, 0.0) + weight / (rrf_k + rank + 1)

    for rank, hit in enumerate(dense):
        ref = hit[0]
        score = max(0.0, min(1.0, float(hit[1])))
        dense_scores[ref] = max(dense_scores.get(ref, 0.0), score)
        rrf_scores[ref] = rrf_scores.get(ref, 0.0) + weight / (rrf_k + rank + 1)

    max_bm25 = max(lexical_scores.values(), default=0.0)
    max_cos = max(dense_scores.values(), default=0.0)
    active_lanes = int(bool(lexical)) + int(bool(dense))
    max_rrf = active_lanes * (weight / (rrf_k + 1))
    now_ts = (now or datetime.now(timezone.utc)).timestamp()

    fused: list[tuple[str, float]] = []
    for ref in lexical_scores.keys() | dense_scores.keys():
        cos = dense_scores.get(ref, 0.0)
        dense_norm = (0.6 * cos + 0.4 * (cos / max_cos)) if (cos > 0.0 and max_cos > 0.0) else 0.0
        bm25 = lexical_scores.get(ref, 0.0)
        bm25_norm = (
            (bm25 / max_bm25) * (bm25 / (bm25 + 0.5))
            if (bm25 > 0.0 and max_bm25 > 0.0)
            else 0.0
        )
        rrf_norm = (rrf_scores.get(ref, 0.0) / max_rrf) if max_rrf > 0.0 else 0.0

        if dense and lexical:
            base = 0.50 * dense_norm + 0.30 * bm25_norm + 0.20 * rrf_norm
        elif dense:
            base = 0.80 * dense_norm + 0.20 * rrf_norm
        else:
            base = 0.70 * bm25_norm + 0.30 * rrf_norm

        boost = 0.0
        note = notes_by_ref.get(ref) if notes_by_ref is not None else None
        if note is not None:
            role = str(note.meta.get("context_role") or "").strip().lower()
            boost += _CONTEXT_ROLE_BOOST.get(role, 0.0)
            if _is_verified(note.meta):
                boost += _VERIFIED_BOOST
            if note.mtime and note.mtime > 0:
                age_days = max(0.0, (now_ts - note.mtime) / 86400.0)
                boost += _RECENCY_MAX_BOOST / (1.0 + age_days / _RECENCY_HALF_LIFE_DAYS)
        if inbound_counts:
            inbound = inbound_counts.get(ref, 0)
            if inbound > 0:
                boost += min(_CENTRALITY_MAX_BOOST, _CENTRALITY_SCALE * math.log1p(inbound))

        fused.append((ref, base + boost))

    fused.sort(key=lambda item: (-item[1], item[0]))
    return fused


def _lanes_for(
    query: str,
    weight: float,
    k: int,
    kind: str | None = None,
    *,
    eligible_refs: set[str] | None = None,
    relevant_only: bool = False,
    all_scores: dict[str, float] | None = None,
) -> list[tuple[float, list[tuple]]]:
    """Lexical (ref, bm25) and dense (ref, best chunk cosine, best chunk) lanes."""
    filters = {"eligible_refs": eligible_refs} if eligible_refs is not None else {}
    lexical = INDEX.fts(query, k, kind, **filters)
    best_chunks: dict[str, int] = {}
    dense = INDEX.vector(query, k, kind, **filters, best_chunks=best_chunks, all_scores=all_scores)
    if relevant_only:
        dense = [hit for hit in dense
                 if hit[1] >= FAST_CONTEXT_MIN_SIMILARITY and not _folder_index(hit[0])]
        dense_refs = {ref for ref, _score in dense}
        lexical = [hit for hit in lexical
                   if hit[1] >= FAST_CONTEXT_MIN_BM25 and not _folder_index(hit[0])]
        if lexical:
            lexical_floor = max(FAST_CONTEXT_MIN_BM25, lexical[0][1] * FAST_CONTEXT_LEXICAL_RATIO)
            lexical = [hit for hit in lexical
                       if hit[0] in dense_refs or hit[1] >= lexical_floor]
    dense = [(ref, score, best_chunks[ref]) if ref in best_chunks else (ref, score)
             for ref, score in dense]
    return [(weight, lexical), (weight, dense)]


def _best_chunks(lanes: list[tuple[float, list[tuple]]]) -> dict[str, int]:
    return {hit[0]: hit[2] for _weight, lane in lanes for hit in lane if len(hit) > 2}


def _folder_index(ref: str) -> bool:
    """A folder's own Article, e.g. ``Websites/Reddit/Reddit``."""
    parts = ref.split("/")
    return len(parts) >= 2 and parts[-1] == parts[-2]


def normalize_search_scope(value: object) -> dict:
    """Validate optional retrieval restrictions; these grant no Article authority."""
    if not isinstance(value, dict) or set(value) - {"kind", "current_only", "exclude_subtrees"}:
        raise ValueError("scope accepts only kind, current_only and exclude_subtrees")
    kind = value.get("kind")
    if "kind" in value and (not isinstance(kind, str) or kind not in ARTICLE_TYPES):
        raise ValueError("scope.kind must be an existing Article kind")
    current = value.get("current_only", False)
    if type(current) is not bool:
        raise ValueError("scope.current_only must be a boolean")
    roots = value.get("exclude_subtrees", [])
    if not isinstance(roots, list) or len(roots) > 10:
        raise ValueError("scope.exclude_subtrees requires at most 10 canonical roots")
    for root in roots:
        if (not isinstance(root, str) or not 1 <= len(root) <= 300 or root.endswith(".md")
                or any(char in root for char in "\\[]#|") or any(ord(char) < 32 or ord(char) == 127 for char in root)
                or any(part in {"", ".", ".."} or part != part.strip() for part in root.split("/"))):
            raise ValueError("scope.exclude_subtrees requires canonical vault-relative roots without .md")
    if len(set(roots)) != len(roots):
        raise ValueError("scope.exclude_subtrees cannot repeat a root")
    return {**({"kind": kind} if kind is not None else {}),
            "current_only": current, "exclude_subtrees": sorted(roots)}


def _matches_search_scope(note: Note, scope: dict, now: datetime) -> bool:
    if scope.get("kind") is not None and note.kind != scope["kind"]:
        return False
    if any(note.ref == root or note.ref.startswith(root + "/") for root in scope["exclude_subtrees"]):
        return False
    if scope["current_only"] and (
        note.runtime_observation or note.meta.get("retrieval", True) is False
        or lifecycle_metadata(note.meta, now)["freshness"] != "current"
    ):
        return False
    return True


def search(
    query: str,
    k: int | None = None,
    *,
    scope: dict | None = None,
    snapshot: list[Note] | None = None,
    allowed_refs: set[str] | None = None,
    limit: int | None = None,
) -> list[dict]:
    """Fast interactive search: score-aware hybrid fusion + authority/freshness priors."""
    result_limit = 12 if limit is None else max(1, limit)
    k = max(k or CONFIG.search_k, result_limit)
    now = datetime.now(timezone.utc)
    all_notes = snapshot if snapshot is not None else iter_notes()
    notes_by_ref = {note.ref: note for note in all_notes}
    _backlinks, inbound_counts = _inbound_link_graph(all_notes, Resolver(all_notes))
    if scope is None and allowed_refs is None:
        lanes = _lanes_for(query, RRF_ORIGINAL_WEIGHT, k)
        accepted = None
    else:
        scope = normalize_search_scope(scope or {})
        # A batch reuses one fresh accepted-Article snapshot, never a persistent
        # policy cache. Time-based freshness is still evaluated for each query.
        accepted = {
            note.ref: note for note in all_notes
            if _matches_search_scope(note, scope, now)
            and (allowed_refs is None or note.ref in allowed_refs)
        }
        if not accepted:
            return []
        lanes = _lanes_for(query, RRF_ORIGINAL_WEIGHT, k, scope.get("kind"),
                           eligible_refs=set(accepted))
    lexical, dense = lanes[0][1], lanes[1][1]
    ranked = hybrid_fuse(
        lexical,
        dense,
        weight=RRF_ORIGINAL_WEIGHT,
        notes_by_ref=accepted if accepted is not None else notes_by_ref,
        inbound_counts=inbound_counts,
        now=now,
    )[:k]
    best_chunks = _best_chunks(lanes)
    out = []
    for ref, score in ranked[:result_limit]:
        note = accepted.get(ref) if accepted is not None else (notes_by_ref.get(ref) or load_note(ref + ".md"))
        if note:
            span = hit_passage(note.body, query, best_chunks.get(ref), 280)
            snippet = note.body[slice(*span)]
            if span[0] > 0 and snippet and not _MD_HEADING_LINE.match(snippet):
                headings = section_heading_at(note.body, span[0])
                if headings:
                    prefix = f"[{' > '.join(headings[-2:])}] "
                    if len(prefix) < 120:
                        snippet = prefix + snippet[: max(40, 280 - len(prefix))].rstrip()
            raw_tags = note.meta.get("tags")
            tags = [str(tag) for tag in raw_tags] if isinstance(raw_tags, list) else []
            out.append({
                "ref": ref,
                "title": note.title,
                "kind": note.kind,
                "score": round(score, 4),
                "tags": tags,
                "context_role": note.meta.get("context_role"),
                "snippet": snippet,
            })
    return out


def _heading_offsets(body: str) -> list[int]:
    """Return character offsets of Markdown headings in ``body``, skipping fenced code."""
    offsets: list[int] = []
    fence_char = ""
    fence_len = 0
    pos = 0
    for line in body.splitlines(keepends=True):
        stripped = line.strip()
        line_start = pos + len(line) - len(line.lstrip())
        pos += len(line)
        fence_match = _MD_FENCE_LINE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not fence_char:
                fence_char, fence_len = marker[0], len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and stripped == marker:
                fence_char, fence_len = "", 0
            continue
        if not fence_char and _MD_HEADING_LINE.match(line):
            offsets.append(line_start)
    return offsets


def _query_terms(query: str) -> set[str]:
    terms = {word.casefold() for word in re.findall(r"[^\W_]+", query) if len(word) > 2}
    return terms - _PASSAGE_STOPWORDS


def _window_end(body: str, spans: list[tuple[int, int]], start: int, maximum: int) -> int:
    end = min(start + maximum, len(body))
    complete = [stop for a, stop in spans if a >= start and stop <= end]
    if complete:
        best_stop = max(complete)
        # Never truncate right after a lone short heading when the following
        # paragraph exceeds the remaining budget.
        if best_stop - start >= maximum // 2 or best_stop == len(body):
            return best_stop
    if end < len(body):
        boundary = body.rfind(" ", start, end)
        if boundary > start:
            return boundary
    return end


def hit_passage(body: str, query: str, chunk: int | None, maximum: int = 1200) -> tuple[int, int]:
    """Choose a hit's passage inside its best embedding chunk when it has one."""
    spans = embedding_chunks(body)
    if chunk is None or not 0 <= chunk < len(spans):
        return passage_range(body, query, maximum)
    start, end = spans[chunk]
    chunk_text = body[start:end]
    terms = _query_terms(query)
    if start > 0 and not _MD_HEADING_LINE.match(chunk_text):
        has_lexical = bool(terms and terms.intersection(
            word.casefold() for word in re.findall(r"[^\W_]+", chunk_text)
        ))
        if not has_lexical:
            prior_headings = [offset for offset in _heading_offsets(body) if offset < start]
            if prior_headings and start - prior_headings[-1] <= max(120, maximum // 3):
                start = prior_headings[-1]
    first, last = passage_range(body[start:end], query, maximum)
    return start + first, start + last


def passage_range(body: str, query: str, maximum: int = 1200) -> tuple[int, int]:
    """Choose a contiguous evidence passage without rewriting its contents.

    Paragraph windows retain negations/context and exact character offsets.
    Long single paragraphs use overlapping word-boundary windows. When a dense
    hit has zero exact lexical overlap, return the heading + lead/center window
    instead of blindly slicing arbitrary offset 0 without heading context.
    """
    if not body or maximum < 1:
        return 0, 0
    if len(body) <= maximum:
        return len(body) - len(body.lstrip()), len(body.rstrip())
    terms = _query_terms(query)
    spans = [(match.start(), match.end()) for match in re.finditer(r"\S(?:[\s\S]*?)(?=\n\s*\n|\Z)", body)]
    starts = {0, *(start for start, _ in spans)}
    for start, end in spans:
        if end - start > maximum:
            for offset in range(start, end, max(1, maximum // 2)):
                boundary = body.find(" ", offset, min(end, offset + 80))
                starts.add(boundary + 1 if boundary >= 0 and offset != start else offset)
    best = (float("-inf"), 0, min(maximum, len(body)))
    for start in sorted(starts):
        end = _window_end(body, spans, start, maximum)
        text = body[start:end]
        words = [word.casefold() for word in re.findall(r"[^\W_]+", text)]
        hits = terms.intersection(words)
        score = len(hits) * 100 + sum(min(words.count(term), 3) for term in hits)
        # Prefer the first complete occurrence at equal relevance, not length.
        candidate = (score, -start)
        if candidate > (best[0], -best[1]):
            best = (score, start, end)
    best_score, start, end = best
    if best_score == 0:
        min_tail = min(maximum // 3, 120)
        headings = [offset for offset in _heading_offsets(body) if len(body) - offset >= min_tail]
        if headings:
            lead_headings = [offset for offset in headings if offset <= len(body) // 2]
            start = lead_headings[0] if lead_headings else headings[0]
            end = _window_end(body, spans, start, maximum)
        elif len(body) > int(maximum * 1.4):
            target = max(0, (len(body) - maximum) // 2)
            para_starts = [s for s, _e in spans if s <= len(body) - min_tail]
            if para_starts:
                start = min(para_starts, key=lambda s: abs(s - target))
            else:
                boundary = body.find(" ", target, min(len(body), target + 80))
                start = boundary + 1 if boundary >= 0 else target
            end = _window_end(body, spans, start, maximum)
    while start < end and body[start].isspace():
        start += 1
    while end > start and body[end - 1].isspace():
        end -= 1
    return start, end


def _dedup_signature(text: str) -> tuple[set[str], set[tuple[str, str]], set[str]]:
    words = [word.casefold() for word in re.findall(r"[a-z0-9]+", text)]
    content = [word for word in words if len(word) > 1 and word not in _DEDUP_STOPWORDS]
    tokens = set(content) if content else set(words)
    seq = content if len(content) >= 2 else words
    bigrams = {(seq[i], seq[i + 1]) for i in range(len(seq) - 1)}
    normalized = " ".join(words)
    trigrams = (
        {normalized[i:i + 3] for i in range(len(normalized) - 2)}
        if len(normalized) >= 3
        else ({normalized} if normalized else set())
    )
    return tokens, bigrams, trigrams


def deduplicate_memories_against_vault(
    memories: list[dict],
    vault_texts: list[str],
    threshold: float = 0.72,
) -> list[dict]:
    """Drop Hindsight snippets already covered by accepted Vault Articles.

    Uses per-article containment across content tokens, word bigrams, and
    normalized character trigrams so short snippets inside long Articles are
    detected reliably without dropping novel facts about the same entity.
    """
    if not memories or not vault_texts:
        return list(memories)
    vault_sigs = [
        sig for text in vault_texts if isinstance(text, str) and text.strip()
        for sig in (_dedup_signature(text),) if sig[0]
    ]
    if not vault_sigs:
        return list(memories)
    kept: list[dict] = []
    for memory in memories:
        raw_text = str(memory.get("text", "") if isinstance(memory, dict) else "").strip()
        if not raw_text:
            kept.append(memory)
            continue
        m_tokens, m_bigrams, m_trigrams = _dedup_signature(raw_text)
        if not m_tokens:
            kept.append(memory)
            continue
        max_overlap = 0.0
        for v_tokens, v_bigrams, v_trigrams in vault_sigs:
            tok_cov = len(m_tokens & v_tokens) / len(m_tokens)
            tri_cov = (len(m_trigrams & v_trigrams) / len(m_trigrams)) if m_trigrams else tok_cov
            if m_bigrams:
                bi_cov = len(m_bigrams & v_bigrams) / len(m_bigrams)
                overlap = 0.45 * tok_cov + 0.35 * bi_cov + 0.20 * tri_cov
            else:
                overlap = 0.70 * tok_cov + 0.30 * tri_cov
            if overlap > max_overlap:
                max_overlap = overlap
                if max_overlap >= threshold:
                    break
        if max_overlap < threshold:
            kept.append(memory)
    return kept


def _tokens(text: str) -> int:
    return max(1, len(text) // 4)  # cheap estimate


def _eligible_knowledge(note: Note | None, now: datetime) -> bool:
    """Admit current accepted Knowledge, without changing historical access."""

    if not (
        note
        and note.kind == "knowledge"
        and note.meta.get("retrieval", True) is not False
        and note.meta.get("temporary") is not True
    ):
        return False
    lifecycle = lifecycle_metadata(note.meta, now)
    return lifecycle["freshness"] == "current" and lifecycle.get("status") != "draft"


def fast_context_with_refs(
    query: str,
    exclude: set[str],
    budget: int = 1_200,
    limit: int = FAST_CONTEXT_LIMIT,
    preferred: set[str] | None = None,
    *,
    accepted_resolver: Resolver | None = None,
    diagnostics: dict | None = None,
    allowed_refs: set[str] | None = None,
    relevant_only: bool = False,
) -> tuple[str, list[str]]:
    """Deterministic no-timeout context for every Task activation.

    The original query enters lexical and dense lanes, interactive turns drop
    hits below the raw relevance floor, the remaining hits fuse with score-aware
    weights and bounded authority/freshness priors, and at most two bidirectional
    similarity-ranked graph neighbors enrich up to three direct hits.
    It deliberately has no LLM expansion, cross-encoder, or elapsed-time cap.
    """
    if diagnostics is not None:
        diagnostics.clear()
        diagnostics.update({
            "version": 1, "scope": "eligible_search_hits_and_seed_neighbors",
            "search_limit": max(CONFIG.search_k, limit), "article_limit": limit,
            "considered_count": 0, "included_count": 0, "omitted_count": 0,
            "entries_omitted": 0, "estimated_budget_tokens": budget,
            "estimated_used_tokens": 0, "estimate_method": "chunk_chars_div_4",
            "status": "empty_query" if not query.strip() else "disabled" if limit < 1 else "no_matches",
            "entries": [],
        })
    if not query.strip() or limit < 1:
        return "", []
    # The compiler may provide its fresh activation snapshot. Never retain it
    # between activations; freshness below is evaluated at this call's time.
    accepted_notes = (
        list(accepted_resolver.by_ref.values())
        if accepted_resolver is not None else iter_notes()
    )
    accepted_notes = [note for note in accepted_notes
                      if note.path.split("/")[0] not in (*SYSTEM_DIRS, *SOURCE_DIRS)
                      and not any(part.startswith(".") for part in note.path.split("/"))
                      and (allowed_refs is None or note.ref in allowed_refs)]
    now = datetime.now(timezone.utc)
    accepted_by_ref = {note.ref: note for note in accepted_notes}
    context_resolver = Resolver(accepted_notes)
    backlinks, inbound_counts = _inbound_link_graph(accepted_notes, context_resolver)
    k = max(CONFIG.search_k, limit)
    ranked: list[str] = []
    query_sims: dict[str, float] = {}
    lanes = _lanes_for(query, RRF_ORIGINAL_WEIGHT, k, "knowledge",
                       eligible_refs={ref for ref, note in accepted_by_ref.items()
                                      if ref not in exclude and _eligible_knowledge(note, now)},
                       relevant_only=relevant_only,
                       all_scores=query_sims)
    best_chunks = _best_chunks(lanes)
    lexical, dense = lanes[0][1], lanes[1][1]
    for ref, _score in hybrid_fuse(
        lexical,
        dense,
        weight=RRF_ORIGINAL_WEIGHT,
        notes_by_ref=accepted_by_ref,
        inbound_counts=inbound_counts,
        now=now,
    ):
        note = accepted_by_ref.get(ref)
        if ref not in exclude and _eligible_knowledge(note, now):
            ranked.append(ref)

    # A checked-out Source tree is a bounded retrieval preference, never an
    # authority edge or an unconditional prompt attachment.  Preserve the
    # fused search order inside both partitions.
    preferred_refs = preferred or set()
    if preferred_refs:
        ranked = [ref for ref in ranked if ref in preferred_refs] + [
            ref for ref in ranked if ref not in preferred_refs
        ]

    direct_floor = min(FAST_CONTEXT_DIRECT_FLOOR, limit, len(ranked))
    direct_seeds = ranked[:direct_floor]
    ranked_set = set(ranked)
    graph_budget = min(FAST_CONTEXT_GRAPH_LIMIT, max(0, limit - direct_floor))
    graph_refs: list[str] = []
    graph_origins: dict[str, str] = {}
    candidates_by_seed: list[list[str]] = []
    for ref in direct_seeds:
        note = accepted_by_ref.get(ref)
        outbound_refs: list[str] = []
        outbound_set: set[str] = set()
        for target in note.links if note else []:
            hit = context_resolver.resolve(target)
            if hit and hit.ref != ref and hit.ref not in outbound_set:
                outbound_set.add(hit.ref)
                outbound_refs.append(hit.ref)
        inbound_refs = [src for src in sorted(backlinks.get(ref, ())) if src not in outbound_set]
        candidates: list[str] = []
        for cand_ref in (*outbound_refs, *inbound_refs):
            hit = accepted_by_ref.get(cand_ref)
            if (
                hit
                and _eligible_knowledge(hit, now)
                and hit.ref not in exclude
                and hit.ref not in ranked_set
                and (not relevant_only or not _folder_index(hit.ref))
                and hit.ref not in candidates
            ):
                candidates.append(hit.ref)
                if diagnostics is not None:
                    graph_origins.setdefault(hit.ref, ref)
        if query_sims:
            candidates.sort(
                key=lambda cand_ref: (
                    -query_sims.get(cand_ref, -1.0),
                    0 if cand_ref in outbound_set else 1,
                    cand_ref,
                )
            )
        candidates_by_seed.append(candidates)

    # Round-robin across seeds so one high-degree article cannot consume the
    # complete graph allowance.
    while len(graph_refs) < graph_budget and any(candidates_by_seed):
        progressed = False
        for seed_ref, candidates in zip(direct_seeds, candidates_by_seed):
            while candidates and candidates[0] in graph_refs:
                candidates.pop(0)
            if candidates and len(graph_refs) < graph_budget:
                ref = candidates.pop(0)
                graph_refs.append(ref)
                if diagnostics is not None:
                    graph_origins[ref] = seed_ref
                progressed = True
        if not progressed:
            break

    direct_limit = max(0, limit - len(graph_refs))
    ordered = [*ranked[:direct_limit], *graph_refs]
    parts: list[str] = []
    included: list[str] = []
    packed: dict[str, tuple[str, int]] = {}
    budget_stop_ref: str | None = None
    # Compute hit_passage lazily only for the top-K refs actually evaluated for packing.
    passages: dict[str, tuple[int, int]] = {}
    used = 0
    for ref in ordered:
        note = accepted_by_ref.get(ref)
        if not note:
            continue
        span = hit_passage(note.body, query, best_chunks.get(ref))
        passages[ref] = span
        origin = "graph neighbor" if ref in graph_refs else "direct match"
        chunk = f"### [[{ref}]] — {note.title} ({origin})\n{note.body[slice(*span)]}\n"
        cost = _tokens(chunk)
        if used + cost > budget:
            if used > 0:
                budget_stop_ref = ref
                break
            chunk = chunk[: budget * 4]
            cost = budget
        parts.append(chunk)
        included.append(ref)
        used += cost
        if diagnostics is not None:
            packed[ref] = (chunk, cost)
    if diagnostics is not None:
        _record_fast_context(diagnostics, accepted_by_ref, ranked, graph_origins,
                             ordered, packed, preferred_refs, budget_stop_ref, used, passages)
    if not parts:
        return "", []
    return "\n".join(parts), included


def _record_fast_context(diagnostics: dict, notes: dict[str, Note], ranked: list[str],
                         graph_origins: dict[str, str], ordered: list[str],
                         packed: dict[str, tuple[str, int]], preferred: set[str],
                         budget_stop_ref: str | None, used: int,
                         passages: dict[str, tuple[int, int]] | None = None) -> None:
    """Explain this bounded nomination pass without changing prompt selection.

    Counts cover eligible lane hits and neighbors examined from the direct seeds,
    not the complete Vault. Body offsets are Unicode character offsets, end
    exclusive, into the accepted snapshot. Full means all non-whitespace body
    text was supplied; omitted_chars also counts trimmed boundary whitespace.
    Estimated usage retains the packer's existing per-chunk floor and first-item
    budget charge. It excludes joining separators and is not provider tokenization.
    """
    candidates = dict.fromkeys([*ordered, *ranked, *graph_origins])
    diagnostics.update({
        "considered_count": len(candidates), "included_count": len(packed),
        "omitted_count": len(candidates) - len(packed),
        "entries_omitted": max(0, len(candidates) - FAST_CONTEXT_ACCOUNTING_LIMIT),
        "estimated_used_tokens": used, "status": "selected" if packed else "no_matches",
    })
    entries = diagnostics["entries"]
    for ref in list(candidates)[:FAST_CONTEXT_ACCOUNTING_LIMIT]:
        note = notes[ref]
        graph = ref in graph_origins
        header = f"### [[{ref}]] — {note.title} ({'graph neighbor' if graph else 'direct match'})\n"
        span = (passages or {}).get(ref)
        if span is not None:
            body_start, body_stop = span
            excerpt = note.body[body_start:body_stop]
            estimated_tokens = _tokens(header + excerpt + "\n")
        else:
            body_start, body_stop = 0, 0
            excerpt = ""
            estimated_tokens = _tokens(header + note.body[:1200] + "\n")
        selected, charged = packed.get(ref, ("", 0))
        body_length = min(len(excerpt), max(0, len(selected) - len(header)))
        if ref in packed:
            reason = "selected"
        elif ref == budget_stop_ref:
            reason = "token_budget"
        elif ref in ordered:
            reason = "after_budget_stop"
        else:
            reason = "graph_limit" if graph else "article_limit"
        entries.append({
            "ref": ref, "title": note.title, "origin": "graph" if graph else "direct",
            "seed_ref": graph_origins.get(ref), "preferred": ref in preferred,
            "decision": "included" if ref in packed else "omitted", "reason": reason,
            "content": ("none" if ref not in packed or body_length == 0 and note.body.strip()
                        else "full" if body_length == len(note.body.strip()) else "excerpt"),
            "body_chars": len(note.body),
            "body_start": body_start if body_length else None,
            "body_end": body_start + body_length if body_length else None,
            "omitted_chars": len(note.body) - body_length,
            "estimated_tokens": estimated_tokens,
            "included_estimated_tokens": charged,
        })


def prewarm_fast_context() -> float:
    """Initialize the exact lexical+dense path before the first activation."""
    started = time.perf_counter()
    fast_context_with_refs(PREWARM_QUERY, set(), budget=128, limit=1)
    return (time.perf_counter() - started) * 1_000
