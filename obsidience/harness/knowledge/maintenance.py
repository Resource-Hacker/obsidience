"""Knowledge maintenance candidates and their accepted-input revisions.

Candidates are evidence leads for Curate's maintenance Tasks, never permission
to edit; a revision binds each commitment to the exact accepted inputs.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timezone
from pathlib import PurePosixPath

import numpy as np

from . import okf

_SEMANTIC_DUPLICATE_THRESHOLD = 0.88
_SEMANTIC_LINK_THRESHOLD = 0.80

_CURATION_TITLE_NOISE = frozenset({
    "agent", "article", "brain", "charter", "curator", "guardian", "identity",
    "index", "knowledge", "researcher", "role",
})
_CURATION_BODY_STOP = frozenset({
    "and", "are", "for", "from", "has", "have", "into", "its", "not", "one",
    "that", "the", "their", "this", "through", "uses", "with",
})


def _curation_words(value: str, *, title: bool = False) -> set[str]:
    words = {
        word
        for word in re.findall(r"[a-z0-9]+", value.casefold())
        if len(word) > 2 and word not in _CURATION_BODY_STOP
    }
    return words - _CURATION_TITLE_NOISE if title else words


def _candidate_identity(item: dict) -> tuple[str, ...]:
    refs = item.get("candidate_refs", item.get("refs"))
    if isinstance(refs, list):
        stable_refs = tuple(sorted({str(ref).strip() for ref in refs if str(ref).strip()}))
        if stable_refs:
            return ("refs", *stable_refs, str(item.get("candidate_revision", "")))
    candidate_key = str(item.get("candidate_key", ""))
    return ("key", candidate_key) if candidate_key else ()


def _completed_candidates() -> set[tuple[str, str, str]]:
    from obsidience.harness.knowledge.index import INDEX

    return INDEX.maintenance_no_change_keys()


def candidate_revision(notes: list) -> str:
    """Fingerprint the exact accepted input, including semantic frontmatter."""
    value = [(note.ref, note.title, note.meta, note.body)
             for note in sorted(notes, key=lambda note: note.ref)]
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def agent_structural_hub(note, res) -> bool:
    """Recognize a folder Article beneath an actual accepted Agent Article."""
    from obsidience.harness.knowledge.vault import folder_article_path, is_folder_article

    if note is None or note.kind != "knowledge" or not is_folder_article(note):
        return False
    for parent in PurePosixPath(note.ref).parents:
        if str(parent) == ".":
            continue
        owner = res.resolve(folder_article_path(str(parent)))
        if owner is not None and owner.kind == "agent":
            return True
    return False


def candidate_invalidation(task_ref: str, params: dict, res) -> dict | None:
    """Read current accepted inputs; never reinterpret or refresh a commitment."""
    from obsidience.harness.knowledge.system import is_system_article
    from obsidience.harness.knowledge.scope import knowledge_ancestry
    refs = params.get("candidate_refs")
    expected = params.get("candidate_revision")
    if (not isinstance(refs, list) or not refs
            or any(not isinstance(ref, str) or not ref for ref in refs)
            or not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected)):
        return None
    notes = [res.resolve(ref) for ref in refs]
    hierarchy = knowledge_ancestry(res) if task_ref == "Tasks/link" else {}
    allowed_kinds = (
        {"agent", "knowledge", "tool"}
        if task_ref == "Tasks/improve" and params.get("candidate_kind") == "tool_description_drift"
        else {"agent", "knowledge"}
    )
    if any(note is None or note.kind not in allowed_kinds
           or note.runtime_observation or is_system_article(note.ref) for note in notes):
        reason, current = "inputs_unavailable", None
    elif any(note.ref.startswith("Agents/") for note in notes):
        reason, current = "agent_maintenance_scope", candidate_revision(notes)
    elif task_ref == "Tasks/link" and any(
        set(hierarchy.get(note.ref, ())) & {other.ref for other in notes}
        for note in notes
    ):
        reason, current = "native_hierarchy_connection", candidate_revision(notes)
    elif task_ref == "Tasks/improve" and params.get("candidate_kind") == "index_coverage":
        # Native hierarchy already enumerates children. Retire old commitments
        # through the same receipt-bound invalidation path, even at equal bytes.
        reason, current = "native_hierarchy_coverage", candidate_revision(notes)
    elif (task_ref == "Tasks/merge" and params.get("candidate_kind") == "possible_duplicate"
          and any(agent_structural_hub(note, res) for note in notes)):
        reason, current = "agent_structural_hub", candidate_revision(notes)
    else:
        current = candidate_revision(notes)
        if current == expected:
            return None
        reason = "revision_changed"
    return {"disposition": "invalidated", "reason": reason, "candidate_refs": list(refs),
            "candidate_key": params.get("candidate_key"), "expected_revision": expected,
            "current_revision": current}


def _select_diverse_candidates(eligible: list[dict], limit: int = 8, per_kind: int = 2) -> list[dict]:
    """Select top candidates with a soft per-kind cap so one noisy class cannot starve others."""
    if len(eligible) <= limit:
        return list(eligible)
    selected: list[dict] = []
    overflow: list[dict] = []
    counts: dict[str, int] = {}
    for row in eligible:
        kind = str(row.get("kind", ""))
        if len(selected) < limit and counts.get(kind, 0) < per_kind:
            selected.append(row)
            counts[kind] = counts.get(kind, 0) + 1
        else:
            overflow.append(row)
    if len(selected) < limit:
        selected.extend(overflow[: limit - len(selected)])
    selected.sort(key=lambda row: (-row["score"], row["refs"]))
    return selected


def _semantic_similarity_pairs(
    note_index: dict[str, int],
    threshold: float,
) -> tuple[bool, dict[tuple[int, int], float]]:
    """Compute pairwise centroid cosines >= threshold via a single mat @ mat.T."""
    from obsidience.harness.knowledge.index import INDEX

    vec_refs, vec_mat, vec_starts, _vec_chunks = INDEX._vector_corpus("knowledge")
    if not vec_refs or not len(vec_mat):
        return False, {}
    centroid_note_indices: list[int] = []
    centroids: list[np.ndarray] = []
    total_rows = len(vec_mat)
    for idx, ref in enumerate(vec_refs):
        n_idx = note_index.get(ref)
        if n_idx is None:
            continue
        start = int(vec_starts[idx])
        end = int(vec_starts[idx + 1]) if idx + 1 < len(vec_starts) else total_rows
        vec = vec_mat[start] if end - start == 1 else vec_mat[start:end].mean(axis=0)
        norm = float(np.linalg.norm(vec))
        centroids.append(vec / max(norm, 1e-9))
        centroid_note_indices.append(n_idx)
    if len(centroids) < 2:
        return False, {}
    mat = np.stack(centroids).astype(np.float32, copy=False)
    sim_matrix = mat @ mat.T
    hits = np.argwhere(np.triu(sim_matrix, k=1) >= threshold)
    pair_cos: dict[tuple[int, int], float] = {}
    for a, b in hits:
        i = centroid_note_indices[int(a)]
        j = centroid_note_indices[int(b)]
        key = (i, j) if i < j else (j, i)
        pair_cos[key] = float(sim_matrix[int(a), int(b)])
    return True, pair_cos


def maintenance_candidates(context: dict | None = None) -> dict:
    from obsidience.harness.capabilities.registry import DESCRIPTIONS
    from obsidience.harness.knowledge.index import INDEX
    from obsidience.harness.knowledge.links import body_link_locations
    from obsidience.harness.knowledge.vault import Resolver, folder_article_path, is_folder_article, iter_notes
    from obsidience.harness.knowledge.system import is_system_article

    snapshot = iter_notes()
    res = Resolver(snapshot)
    from obsidience.harness.knowledge.scope import execution_scope, knowledge_ancestry
    caller_agent, allowed = (
        execution_scope(context, res) if context is not None else (None, {note.ref for note in snapshot})
    )
    notes = [
        note
        for note in snapshot
        if note.ref in allowed and note.kind == "knowledge" and not note.ref.startswith("Agents/")
        and not note.runtime_observation and not is_system_article(note.ref)
    ]
    note_index = {note.ref: idx for idx, note in enumerate(notes)}
    title_words = {
        note.ref: _curation_words(note.title, title=True)
        for note in notes
    }
    body_words = {note.ref: _curation_words(note.body) for note in notes}
    neighbors = {
        note.ref: {
            target.ref
            for raw in note.links
            if (target := res.resolve(raw)) is not None and target.ref != note.ref and target.ref in allowed
        }
        for note in notes
    }
    # Authored graph edges across all accepted non-system notes (used for orphan detection and inbound refs).
    authored_outbound: dict[str, set[str]] = {note.ref: set() for note in notes}
    authored_inbound: dict[str, set[str]] = {note.ref: set() for note in notes}
    for note in snapshot:
        if note.runtime_observation or is_system_article(note.ref):
            continue
        for raw in note.links:
            target = res.resolve(raw)
            if target is None or target.ref == note.ref:
                continue
            if note.ref in authored_outbound:
                authored_outbound[note.ref].add(target.ref)
            if target.ref in authored_inbound:
                authored_inbound[target.ref].add(note.ref)

    hierarchy = knowledge_ancestry(res)
    ancestors = {note.ref: [parent for parent in hierarchy[note.ref] if parent in allowed]
                 for note in notes}
    semantic_refs = set(neighbors)
    adjacency = {ref: set() for ref in semantic_refs}
    for ref, targets in neighbors.items():
        for target_ref in targets & semantic_refs:
            adjacency[ref].add(target_ref)
            adjacency[target_ref].add(ref)

    # Structural edges count as connectivity, but never as semantic evidence
    # for a new Link. Contract only missing/excluded intermediate folder hubs.
    for ref, parents in ancestors.items():
        parent = next((value for value in parents if value in semantic_refs), None)
        if parent is not None:
            adjacency[ref].add(parent)
            adjacency[parent].add(ref)

    component_by_ref: dict[str, int] = {}
    component_sizes: list[int] = []
    unseen = set(semantic_refs)
    while unseen:
        pending = [min(unseen)]
        component_id = len(component_sizes)
        size = 0
        while pending:
            ref = pending.pop()
            if ref not in unseen:
                continue
            unseen.remove(ref)
            component_by_ref[ref] = component_id
            size += 1
            pending.extend(adjacency[ref] & unseen)
        component_sizes.append(size)

    rows: list[dict] = []

    def add_lead(kind: str, task: str, selected: list, score: float, **evidence) -> None:
        refs = sorted(note.ref for note in selected)
        rows.append({
            "candidate_key": hashlib.sha256(json.dumps([kind, refs]).encode()).hexdigest()[:20],
            "kind": kind, "recommended_task": task, "refs": refs,
            "titles": [note.title for note in selected], "score": score,
            "signals": evidence,
        })

    superseded_sources: dict[str, dict] = {}
    for group in INDEX.changed_web_sources():
        for old_id in group["superseded_ids"]:
            superseded_sources[old_id] = group

    folders: dict[str, list] = {}
    now = datetime.now(timezone.utc)
    for note in notes:
        if note.kind != "knowledge":
            continue
        missing = sorted({raw for raw in note.links if res.resolve(raw) is None})
        if missing:
            add_lead("broken_reference", "Improve", [note], 1.0, missing_refs=missing[:8])
        parent = str(PurePosixPath(note.ref).parent)
        if parent != "." and not is_folder_article(note):
            folders.setdefault(parent, []).append(note)
        is_deprecated = note.meta.get("article_status") == "deprecated"
        if not is_folder_article(note) and not note.children and is_deprecated:
            add_lead("deprecated", "Archive", [note], 0.97,
                     archive_ref=note.ref, article_status="deprecated")
        stale_after = note.meta.get("stale_after")
        if okf.is_timestamp(stale_after) and okf.timestamp(stale_after) <= now:
            add_lead("stale_after", "Improve", [note], 0.96, stale_after=stale_after)
        review_due = note.meta.get("review_due")
        if review_due:
            try:
                due = date.fromisoformat(str(review_due)[:10])
            except ValueError:
                due = None
            if due is not None and due <= date.today():
                add_lead("review_due", "Improve", [note], 0.96, review_due=due.isoformat())
        successor = res.resolve(str(note.meta.get("superseded_by", "")))
        if successor and successor.ref != note.ref and successor.kind == "knowledge" and not successor.runtime_observation:
            add_lead("superseded", "Archive", [note, successor], 0.95,
                     archive_ref=note.ref, successor_ref=successor.ref)
        if superseded_sources and "source://" in note.body:
            cited = {
                ref[len("source://"):]
                for ref, _line, _excerpt in body_link_locations(note.body, note.path, include_sources=True)
                if ref.startswith("source://")
            }
            stale_ids = sorted(cited & superseded_sources.keys())
            if stale_ids:
                group = superseded_sources[stale_ids[0]]
                add_lead(
                    "source_drift", "Improve", [note], 0.94,
                    cited_source_ids=stale_ids[:6],
                    current_source_id=group["current_id"],
                    source_ref=group["source_ref"],
                    current_captured_at=group["current_captured_at"],
                )
        if not is_deprecated and "--placeholder" in note.path.casefold():
            add_lead("placeholder_slug", "Improve", [note], 0.93, path=note.path)
        if not is_folder_article(note) and not authored_inbound[note.ref] and not authored_outbound[note.ref]:
            add_lead("orphan_knowledge", "Improve", [note], 0.88, inbound_links=0, outbound_links=0)

    if caller_agent is None or caller_agent.meta.get("role") == "guardian":
        for tool in snapshot:
            if (
                tool.ref not in allowed
                or tool.kind != "tool"
                or tool.children
                or tool.runtime_observation
                or is_system_article(tool.ref)
            ):
                continue
            registered = DESCRIPTIONS.get(tool.title)
            current_desc = str(tool.meta.get("description") or "").strip()
            if registered is not None and current_desc != registered:
                add_lead(
                    "tool_description_drift", "Improve", [tool], 0.89,
                    tool=tool.title,
                    article_description=current_desc[:200],
                    registry_description=registered[:200],
                )

    for folder, children in folders.items():
        index_ref = folder_article_path(folder).removesuffix(".md")
        index_note = res.resolve(index_ref)
        if not index_note and len(children) >= 1:
            add_lead("missing_index", "Improve", children[:8], 0.92,
                     index_ref=index_ref, child_count=len(children))

    has_vectors, pair_cos = _semantic_similarity_pairs(note_index, _SEMANTIC_LINK_THRESHOLD)
    if has_vectors:
        by_title_words: dict[frozenset[str], list[int]] = {}
        for idx, note in enumerate(notes):
            words = title_words[note.ref]
            if words:
                by_title_words.setdefault(frozenset(words), []).append(idx)
        same_title_pairs: set[tuple[int, int]] = set()
        for indices in by_title_words.values():
            if len(indices) >= 2:
                for pos, i in enumerate(indices):
                    for j in indices[pos + 1:]:
                        same_title_pairs.add((i, j))
        candidate_pairs = sorted(pair_cos.keys() | same_title_pairs)
    else:
        candidate_pairs = [
            (i, j) for i in range(len(notes)) for j in range(i + 1, len(notes))
        ]

    for i_left, i_right in candidate_pairs:
        left, right = notes[i_left], notes[i_right]
        left_title = title_words[left.ref]
        right_title = title_words[right.ref]
        left_body = body_words[left.ref]
        right_body = body_words[right.ref]
        cos = pair_cos.get((i_left, i_right))
        common = left_body & right_body
        union = left_body | right_body
        jaccard = len(common) / len(union) if union else 0.0
        min_body = min(len(left_body), len(right_body))
        containment = len(common) / min_body if min_body else 0.0
        same_subject = bool(left_title and right_title and left_title == right_title)
        hierarchical = left.ref in ancestors[right.ref] or right.ref in ancestors[left.ref]
        lexical_eligible = bool(left_title and right_title and len(left_body) >= 20 and len(right_body) >= 20)
        strong_body_match = lexical_eligible and len(common) >= 28 and jaccard >= 0.58
        lexical_duplicate = lexical_eligible and ((same_subject and containment >= 0.34) or strong_body_match)
        semantic_duplicate = cos is not None and cos >= _SEMANTIC_DUPLICATE_THRESHOLD and not hierarchical

        refs = sorted((left.ref, right.ref))
        source = "\n".join(
            f"{note.ref}\n{note.title}\n{note.body}" for note in (left, right)
        )
        if (lexical_duplicate or semantic_duplicate) and not (
            agent_structural_hub(left, res) or agent_structural_hub(right, res)
        ):
            candidate_key = hashlib.sha256(source.encode()).hexdigest()[:20]
            inbound = {
                candidate_ref: sorted(authored_inbound.get(candidate_ref, set()) & semantic_refs)[:12]
                for candidate_ref in refs
            }
            lexical_score = (
                min(0.99, 0.55 + (0.25 if same_subject else 0.0) + jaccard * 0.2)
                if lexical_duplicate else 0.0
            )
            semantic_score = (
                min(0.98, 0.85 + (cos - _SEMANTIC_DUPLICATE_THRESHOLD) * 1.1 + (0.04 if same_subject else 0.0))
                if semantic_duplicate and cos is not None else 0.0
            )
            score = max(lexical_score, semantic_score)
            signals = {
                "same_normalized_subject": same_subject,
                "shared_terms": len(common),
                "body_containment": round(containment, 3),
                "body_jaccard": round(jaccard, 3),
            }
            if cos is not None:
                signals["semantic_cosine"] = round(cos, 3)
            rows.append({
                "candidate_key": candidate_key,
                "kind": "possible_duplicate",
                "recommended_task": "Merge",
                "refs": refs,
                "titles": [left.title, right.title],
                "confidence": "high" if (same_subject or (cos is not None and cos >= 0.90)) else "medium",
                "score": round(score, 3),
                "signals": signals,
                "inbound_refs": inbound,
            })
            continue

        directly_linked = (
            right.ref in neighbors[left.ref] or left.ref in neighbors[right.ref]
        )
        if directly_linked or same_subject or hierarchical:
            continue

        shared_neighbors = neighbors[left.ref] & neighbors[right.ref]
        same_parent = left.ref.rsplit("/", 1)[0] == right.ref.rsplit("/", 1)[0]
        separate_components = component_by_ref[left.ref] != component_by_ref[right.ref]

        if cos is not None and cos >= _SEMANTIC_LINK_THRESHOLD:
            score = min(
                0.95,
                0.76
                + (cos - _SEMANTIC_LINK_THRESHOLD) * 1.2
                + (0.04 if shared_neighbors else 0.0)
                + (0.03 if separate_components else 0.0),
            )
            signals = {
                "semantic_cosine": round(cos, 3),
                "shared_terms": len(common),
                "body_containment": round(containment, 3),
                "body_jaccard": round(jaccard, 3),
                "shared_neighbors": len(shared_neighbors),
                "separate_components": separate_components,
                "same_parent": same_parent,
            }
        else:
            if not lexical_eligible:
                continue
            left_title_hits = len(left_title & right_body)
            right_title_hits = len(right_title & left_body)
            title_bridge = max(left_title_hits, right_title_hits)
            title_coverage = max(
                left_title_hits / len(left_title),
                right_title_hits / len(right_title),
            )
            shared_title_terms = len(left_title & right_title)
            strong_context = len(common) >= 12 and (jaccard >= 0.14 or containment >= 0.26)
            semantic_anchor = (
                (title_bridge >= 2 and title_coverage >= 0.66)
                or (shared_title_terms >= 2 and len(common) >= 16)
                or (bool(shared_neighbors) and title_bridge >= 1 and title_coverage >= 0.5)
            )
            if not (strong_context and semantic_anchor):
                continue
            score = min(
                0.95,
                0.45
                + min(0.18, jaccard * 0.7)
                + min(0.14, title_coverage * 0.14)
                + (0.06 if same_parent else 0.0)
                + (0.07 if shared_neighbors else 0.0),
            )
            if score < 0.76:
                continue
            signals = {
                "shared_terms": len(common),
                "body_containment": round(containment, 3),
                "body_jaccard": round(jaccard, 3),
                "title_bridge_terms": title_bridge,
                "title_coverage": round(title_coverage, 3),
                "shared_neighbors": len(shared_neighbors),
                "same_parent": same_parent,
            }

        candidate_key = hashlib.sha256(f"missing_link\n{source}".encode()).hexdigest()[:20]
        semantic_shared_neighbors = adjacency[left.ref] & adjacency[right.ref]
        rows.append({
            "candidate_key": candidate_key,
            "kind": "missing_link",
            "recommended_task": "Link",
            "refs": refs,
            "titles": [left.title, right.title],
            "confidence": "high" if score >= 0.76 else "medium",
            "score": round(score, 3),
            "signals": signals,
            "connectivity": {
                "isolated_endpoint_refs": [
                    ref for ref in refs if not adjacency[ref]
                ],
                "separate_components": separate_components,
                "shared_neighbor_refs": sorted(semantic_shared_neighbors)[:4],
            },
        })
    for row in rows:
        row["candidate_revision"] = candidate_revision([res.resolve(ref) for ref in row["refs"]])
    rows.sort(key=lambda row: (-row["score"], row["refs"]))
    claimed_by_task: dict[str, set[str]] = {}
    for recommendation, task_ref in {
        "Merge": "Tasks/merge",
        "Link": "Tasks/link",
        "Improve": "Tasks/improve",
        "Archive": "Tasks/archive",
    }.items():
        destination = res.resolve(task_ref)
        if not destination:
            claimed_by_task[recommendation] = set()
            continue
        active = destination.meta.get("params")
        queued = destination.meta.get("event_queue")
        occurrences = [active] + (queued if isinstance(queued, list) else [])
        claimed_by_task[recommendation] = {
            identity
            for item in occurrences
            if isinstance(item, dict) and (identity := _candidate_identity(item))
        }
    completed = _completed_candidates()
    unclaimed = [
        row
        for row in rows
        if _candidate_identity(row)
        not in claimed_by_task.get(row["recommended_task"], set())
        and (*_candidate_identity(row)[:-1], "")
        not in claimed_by_task.get(row["recommended_task"], set())
    ]
    eligible = [row for row in unclaimed if (
        "Tasks/" + row["recommended_task"].lower(), row["candidate_key"], row["candidate_revision"]
    ) not in completed]
    selected = _select_diverse_candidates(eligible, limit=8)
    candidates = [
        {**row, "candidate_index": idx}
        for idx, row in enumerate(selected, start=1)
    ]
    return {
        "checked_articles": len(notes),
        "candidate_count": len(rows),
        "claimed_count": len(rows) - len(unclaimed),
        "unchanged_no_change_count": len(unclaimed) - len(eligible),
        "unclaimed_count": len(eligible),
        "candidates": candidates,
        "connectivity": {
            "component_count": len(component_sizes),
            "isolated_article_count": sum(not targets for targets in adjacency.values()),
            "largest_component_size": max(component_sizes, default=0),
        },
        "rule": (
            "Candidates are evidence leads. Curate may activate only the exact accepted "
            "Task named by its Runbook. Connectivity is descriptive; disconnectedness alone "
            "never creates or authorizes a Link. Merge confirms and consolidates identity; "
            "Native hierarchy already connects ancestors and descendants at every depth; "
            "Link is only for a missing useful non-hierarchical relationship. "
            "Shared hierarchy alone is not semantic evidence. No signal authorizes a change by itself."
        ),
    }
