"""The review system: staged proposals -> approve/reject, git as the audit trail.

A proposal is a note in _staging/ whose frontmatter carries:
  proposal: true, action: create|update|archive, target: <vault-relative .md path>,
  agent, task, reason, review_class: article|link.
Approve applies it to the target (create fails if the target exists; update
replaces the body while preserving existing graph metadata; archive moves a
Knowledge Article to _archived/ only when no accepted article links to it) and commits.
Reject moves it to _staging/_rejected/.
Owner edits made directly in Obsidian never pass through here — the owner is
a trusted writer by design.
"""

from __future__ import annotations

import difflib
import hashlib
import re
import subprocess
import threading
import time
from collections import Counter
from pathlib import Path

import yaml

from ..config import CONFIG
from . import format as article_format
from .links import body_link_locations, body_links, canonical_body
from .tasks import task_triggers
from .vault import (
    Note,
    Resolver,
    NOTE_WRITE_LOCK,
    SOURCE_DIRS,
    SYSTEM_DIRS,
    iter_notes,
    load_note,
    mutate_note_metadata,
    normalize_article_body,
    resolver,
    write_note,
)

REVIEW_CLASSES = frozenset({"article", "link"})
MAX_PENDING_LINKS = 128
MAX_REVIEW_GROUP = 24
_GIT_COMMIT_LOCK = threading.Lock()


def validate_proposal_target(target: str, action: str) -> Note | None:
    """Use the same literal target and action checks at staging, display and approval."""
    if not target or target.startswith(("_", "/")) or ".." in target:
        raise ValueError(f"invalid target: {target}")
    if action not in ("create", "update", "archive"):
        raise ValueError(f"invalid action: {action}")
    existing = load_note(target)
    if action == "create" and existing:
        raise ValueError(f"target already exists: {target} (use action: update)")
    if action == "update" and not existing:
        raise ValueError(f"target does not exist: {target} (use action: create)")
    if action == "archive" and not existing:
        raise ValueError(f"target does not exist: {target}")
    return existing


def merge_archive_blocker(meta: dict, *, ignoring_staging: set[str] | None = None) -> str:
    """A Merge may retire redundancy, never its canonical retained copy."""
    if meta.get("task") != "Tasks/merge" or meta.get("action") != "archive":
        return ""
    binding = meta.get("merge_retained")
    if not isinstance(binding, dict):
        return "Merge archive lacks retained-Article evidence; reject this proposal and rerun Merge."
    target, digest = binding.get("target"), binding.get("body_sha256")
    if (not isinstance(target, str) or not target.endswith(".md") or target.startswith(("_", "/"))
            or ".." in target or target == meta.get("target")
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        return "Merge archive has invalid retained-Article evidence."
    retained = load_note(target)
    if retained is None:
        return "Merge retained Article is no longer accepted; do not archive its duplicate."
    for path in CONFIG.staging_dir.glob("*.md"):
        if ignoring_staging and path.name in ignoring_staging:
            continue
        pending, _ = article_format.loads(path.read_text(encoding="utf-8"))
        if pending.get("target") == target:
            return "Decide the retained Article's pending proposal before approving this Merge archive."
    if hashlib.sha256(retained.body.strip().encode()).hexdigest() != digest:
        return "Merge retained content is not the accepted canonical union; approve its update or reject this archive."
    return ""


def _archive_destination(target: str) -> Path:
    """Retain every historical retirement, including a returning Article."""
    original = CONFIG.vault_dir / target
    base = CONFIG.vault_dir / "_archived" / target
    if not base.exists():
        return base
    revision = hashlib.sha256(original.read_bytes()).hexdigest()[:16]
    for number in range(1, 129):
        suffix = "" if number == 1 else f"-{number}"
        candidate = base.with_name(f"{base.stem}--{revision}{suffix}.md")
        if not candidate.exists():
            return candidate
    raise ValueError("archive revision history exceeded its bounded collision range")


def _record_review_decision(
    proposal_id: str,
    meta: dict,
    target: str,
    decision: str,
) -> dict:
    """Persist the exact owner/controller disposition before releasing its Task."""
    run_id = str(meta.get("run_id", ""))
    if not run_id:
        return {
            "run_id": "",
            "approved_count": 0,
            "rejected_count": 0,
            "approved_targets": [],
            "rejected_targets": [],
        }
    from .index import INDEX

    return INDEX.record_review_decision(
        proposal_id=proposal_id,
        run_id=run_id,
        task_ref=str(meta.get("task", "")),
        target=target,
        decision=decision,
    )


def notify_link_review(proposal_id: str, meta: dict, state: str, *, links: list[dict] | None = None) -> None:
    """Notify presentation after the existing Review owner changed its state."""
    review_class = meta.get("review_class") or review_class_for_task(str(meta.get("task", "")))
    from ..execution import activity
    from .index import INDEX

    run_id = str(meta.get("run_id", ""))
    if state == "pending":
        with NOTE_WRITE_LOCK:
            # A concurrent owner decision may finish between staging and this
            # invalidation; never announce a removed proposal as pending.
            if (CONFIG.staging_dir / proposal_id).is_file() and INDEX.review_decision(proposal_id) is None:
                activity.emit_operation("review", "pending",
                    [str(meta.get("target", "")).removesuffix(".md"), str(meta.get("task", ""))],
                    operation_id="review:" + proposal_id, label="Article change awaiting Review",
                    run_id=run_id, refresh=True)
                if review_class == "link":
                    activity.emit_review_change(proposal_id, run_id, state)
        return
    decision = INDEX.review_decision(proposal_id)
    if run_id and (not decision or decision["decision"] != state
            or any(decision[key] != str(meta.get(field, "")) for key, field in (
                ("run_id", "run_id"), ("task_ref", "task"), ("target", "target")))):
        return
    activity.emit_operation("review", state, [str(meta.get("target", "")).removesuffix(".md")],
        operation_id="review:" + proposal_id, label="Article change " + state,
        run_id=run_id, refresh=True)
    if review_class == "link" and decision:
        activity.emit_review_change(proposal_id, run_id, state,
                                    decided_at=decision["decided_at"], links=links)


def review_class_for_task(task_ref: str, accepted_resolver: Resolver | None = None) -> str:
    """Derive review semantics from the accepted Task, never model-authored input."""
    clean_ref = str(task_ref).strip().strip("[]").split("|", 1)[0].split("#", 1)[0]
    res = accepted_resolver or resolver()
    task = res.resolve(clean_ref) if clean_ref else None
    return (
        "link"
        if task and task.kind == "task"
        and str(task.meta.get("taxonomy_path", "")) == "wiki/link"
        else "article"
    )


def _resolved_body_links(body: str, accepted_resolver: Resolver, path: str = "") -> set[str]:
    refs: set[str] = set()
    for raw in body_links(body, path):
        target = accepted_resolver.resolve(raw)
        refs.add(target.ref if target else raw.strip())
    return refs


def link_evidence(existing, body: str, accepted_resolver: Resolver) -> list[dict]:
    """Locate changed Article links; syntax is not semantic approval."""
    from .scope import knowledge_ancestry

    if not existing or existing.kind not in {"knowledge", "agent"} or existing.runtime_observation:
        raise ValueError("Link requires an accepted non-runtime Knowledge or Agent Article")
    before = _resolved_body_links(existing.body, accepted_resolver, existing.path)
    after = _resolved_body_links(body, accepted_resolver, existing.path)
    ancestors = knowledge_ancestry(accepted_resolver)
    evidence = []
    for change, refs, text in (
        ("added", after - before, body),
        ("removed", before - after, existing.body),
    ):
        for ref in sorted(refs):
            endpoint = accepted_resolver.resolve(ref)
            if change == "added" and (
                not endpoint or endpoint.ref == existing.ref
                or endpoint.kind not in {"knowledge", "agent"} or endpoint.runtime_observation
            ):
                raise ValueError(f"Link endpoint must be a distinct accepted Knowledge or Agent Article: {ref}")
            if change == "added" and (endpoint.ref in ancestors[existing.ref]
                                      or existing.ref in ancestors[endpoint.ref]):
                raise ValueError(
                    f"Link endpoints are already connected by native hierarchy: {existing.ref} and {ref}"
                )
            try:
                endpoint_sha256 = hashlib.sha256(
                    (CONFIG.vault_dir / endpoint.path).read_bytes(),
                ).hexdigest() if endpoint else ""
            except OSError as exc:
                raise ValueError(f"Link endpoint is unavailable: {ref}") from exc
            for raw, number, line in body_link_locations(text, existing.path):
                located = accepted_resolver.resolve(raw)
                if ref == (located.ref if located else raw.strip()):
                    evidence.append({
                        "ref": ref,
                        "change": change,
                        "derivation": "proposed_wikilink" if change == "added" else "accepted_wikilink",
                        "body_line": number,
                        "excerpt": line.strip()[:400],
                        "endpoint_sha256": endpoint_sha256,
                    })
                    break
    from ..memory.hindsight import observation_links

    before_memories = {row["ref"]: row for row in observation_links(existing.body, existing.path)}
    after_memories = {row["ref"]: row for row in observation_links(body, existing.path)}
    for change, current, other in (("added", after_memories, before_memories),
                                   ("removed", before_memories, after_memories)):
        for ref in sorted(current.keys() - other.keys()):
            row = current[ref]
            evidence.append({**row, "change": change,
                             "derivation": "proposed_source_citation" if change == "added" else "accepted_source_citation"})
    if not evidence:
        raise ValueError("Link proposal contains no relationship change")
    return evidence


def _contains_line_subsequence(haystack: list[str], needle: list[str]) -> bool:
    if not needle:
        return True
    span = len(needle)
    limit = len(haystack) - span + 1
    if limit <= 0:
        return False
    first = needle[0]
    for index in range(limit):
        if haystack[index] == first and haystack[index:index + span] == needle:
            return True
    return False


def _resolve_proposal_body(
    meta: dict,
    existing: Note | None,
    staged_body: str,
    accepted_resolver: Resolver,
    review_class: str,
) -> tuple[str, bool]:
    """Return ``(effective_body, rebased)``; fail closed on overlapping or non-unique drift."""
    target = str(meta.get("target", "")).strip()
    base_sha256 = str(meta.get("base_sha256", ""))
    accepted_path = CONFIG.vault_dir / target
    if not base_sha256 or not accepted_path.is_file():
        return staged_body, False
    current_sha256 = hashlib.sha256(accepted_path.read_bytes()).hexdigest()
    if current_sha256 == base_sha256:
        return staged_body, False
    base_edits = meta.get("base_edits")
    if (meta.get("action") != "update" or existing is None
            or meta.get("optimization") or not isinstance(base_edits, list) or not base_edits):
        raise ValueError(
            "accepted Article changed after this proposal was drafted; reject it and rerun the Task"
        )
    from ..capabilities.vault.read import ARTICLE_BODY_END, INBOUND_REFERENCES_HEADING
    from .proposals import apply_body_edits

    try:
        rebased_raw, _ = apply_body_edits(existing.body, base_edits)
    except ValueError as exc:
        raise ValueError(
            f"accepted Article changed after this proposal was drafted; rebase failed: {exc}"
        ) from exc
    if any(line.strip() in {ARTICLE_BODY_END, INBOUND_REFERENCES_HEADING}
           for line in rebased_raw.splitlines()):
        raise ValueError("rebased body contains generated vault.read context")
    title = str(meta.get("title") or existing.title or Path(target).stem)
    accepted_refs = (
        [note.ref for note in accepted_resolver.by_ref.values()]
        if review_class == "link" else None
    )
    existing_canon = canonical_body(
        normalize_article_body(existing.body, title).strip(),
        target,
        accepted_refs=accepted_refs,
    )
    rebased_body = canonical_body(
        normalize_article_body(rebased_raw, title).strip(),
        target,
        accepted_refs=accepted_refs,
    )
    if not rebased_body.strip():
        raise ValueError(
            "accepted Article changed after this proposal was drafted; rebase produced an empty body"
        )
    rebased_body += "\n"
    if len(rebased_body) > 128 * 1024:
        raise ValueError(
            "accepted Article changed after this proposal was drafted; rebased body exceeds size limit"
        )
    staged_lines = normalize_article_body(staged_body, title).splitlines()
    existing_lines = existing_canon.splitlines()
    rebased_lines = rebased_body.splitlines()
    matcher = difflib.SequenceMatcher(None, existing_lines, rebased_lines, autojunk=False)
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "insert"):
            block = rebased_lines[j1:j2]
            if block and not _contains_line_subsequence(staged_lines, block):
                raise ValueError(
                    "accepted Article changed in an overlapping section after this proposal was drafted; "
                    "reject it and rerun the Task"
                )
    return rebased_body, True


def _validate_link_evidence(
    meta: dict,
    existing,
    body: str,
    accepted_resolver: Resolver,
    *,
    rebased: bool = False,
    staged_body: str | None = None,
) -> str:
    from .proposals import PROPOSAL_METADATA_FIELDS

    if meta.get("action") != "update":
        raise ValueError("Link proposals update existing Articles")
    if "authored_fields" in meta:
        forbidden = (PROPOSAL_METADATA_FIELDS - {"kind", "type", "obsidience"}) & meta.keys()
        if meta["authored_fields"] != [] or forbidden or meta.get("kind", "knowledge") != "knowledge":
            raise ValueError("Link updates an existing Article body, not its authority metadata")
    elif PROPOSAL_METADATA_FIELDS & meta.keys():
        raise ValueError("Link updates an existing Article body, not its authority metadata")
    body_for_hash = staged_body if rebased and staged_body is not None else body
    current = link_evidence(existing, body, accepted_resolver)
    captured = meta.get("link_evidence")
    if not isinstance(captured, list) or len(captured) != len(current) or (
        meta.get("proposal_body_sha256") != hashlib.sha256(body_for_hash.encode()).hexdigest()
    ):
        raise ValueError("Link evidence changed or is missing. Reject this proposal and rerun Link.")
    ignored_keys = {"endpoint_sha256", "body_line"} if rebased else {"endpoint_sha256"}
    changed = []
    for before, after in zip(captured, current):
        if not isinstance(before, dict) or any(
            before.get(key) != value for key, value in after.items() if key not in ignored_keys
        ):
            raise ValueError("Link evidence changed or is missing. Reject this proposal and rerun Link.")
        if before.get("endpoint_sha256") != after["endpoint_sha256"]:
            changed.append(after["ref"])
    # An Article may legitimately gain a reciprocal link while a companion
    # proposal awaits review. Expose revision drift, never silently rebase or
    # invalidate that other proposal merely because its endpoint was edited.
    return ("Linked Articles changed since this suggestion; inspect their current text: "
            + ", ".join(changed)) if changed else ""


def git_commit(message: str, rel_paths: list[str]) -> None:
    # Never walk upward into the application's publishable repository. The
    # live Vault may opt into its own local audit repository, created by init.
    root = CONFIG.vault_dir.resolve()
    if not CONFIG.git_commit or not rel_paths or not (root / ".git").is_dir():
        return
    with _GIT_COMMIT_LOCK:
        try:
            added = subprocess.run(["git", "-C", str(root), "add", "--", *rel_paths],
                           check=False, capture_output=True, timeout=15)
            if added.returncode:
                return
            subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", message,
                            "--author", "Obsidience Harness <harness@obsidience.local>",
                            "--only", "--", *rel_paths],
                           check=False, capture_output=True, timeout=15)
        except Exception:  # noqa: BLE001 — audit trail must never break the run
            pass


def list_proposals() -> list[dict]:
    with NOTE_WRITE_LOCK:
        return _list_proposals()


def list_reviews() -> list[dict]:
    """One Review surface for Article decisions and controller notifications."""
    from .index import INDEX

    return INDEX.review_notifications() + list_proposals()


def sync_health_notifications(findings: list[dict]) -> None:
    """A blocked recovery is operational evidence, never a Knowledge proposal."""
    from .index import INDEX

    rows = []
    for finding in findings:
        task, reason = finding.get("task", ""), str(finding["reason"])[:1000]
        title = finding.get("title") or task.rsplit("/", 1)[-1].replace("-", " ").title() or "Source integrity"
        rows.append({
            "file": "health-" + finding["key"], "review_class": "health", "action": "attention",
            "title": title + " needs attention", "target": task, "task": task,
            "agent": "Heimdall", "run_id": finding.get("run_id", ""),
            "reason": reason, "approvable": False, "blocked_reason": "",
            "body_preview": (reason + "\n\n" + str(finding.get("detail", ""))[:2000]
                             + "\n\n" + str(finding.get("recovery_guidance") or
                             "Automatic recovery cannot proceed with the current evidence.") + " "
                             "Acknowledging this notification leaves the warning and original receipts intact. "
                             "Recovery is reconsidered when the underlying state or repair definition changes."),
            "link_changes": None, "link_evidence": [], "evidence_warning": "",
        })
    INDEX.sync_review_notifications("health", rows)


_SOURCE_CHANGE_SIG: tuple | None = None


def sync_source_change_notifications(notes: list[Note]) -> None:
    """Flag accepted Articles whose cited web Source has a newer captured version.

    A citation pins ``source://<id>`` (one content version). When that URL is
    re-fetched with changed content a new Source id supersedes it, yet the
    Article still cites the stale version. Surface each such Article for the
    owner's Review until it is re-reviewed against the current capture; the older
    evidence is retained. System Articles are excluded (their publisher refreshes
    them). Items clear automatically once the citation is updated or removed.
    """
    from .index import INDEX
    global _SOURCE_CHANGE_SIG

    superseded: dict[str, dict] = {}
    for group in INDEX.changed_web_sources():
        for old_id in group["superseded_ids"]:
            superseded[old_id] = group
    # Changed web Sources are always present (polled feeds historically), so gate
    # the Article-body parse on a cheap signature; recompute only when the
    # superseded set or a note actually changed since the last successful sync.
    signature = (frozenset((old, group["current_id"]) for old, group in superseded.items()),
                 tuple((note.path, note.mtime) for note in notes))
    if signature == _SOURCE_CHANGE_SIG:
        return
    rows = []
    if superseded:
        for note in notes:
            parts = note.path.split("/")
            if parts[0] in (*SYSTEM_DIRS, *SOURCE_DIRS) or any(part.startswith(".") for part in parts):
                continue
            cited = {ref[len("source://"):]
                     for ref, _line, _excerpt in body_link_locations(note.body, note.path, include_sources=True)
                     if ref.startswith("source://")}
            for old_id in sorted(cited & superseded.keys()):
                group = superseded[old_id]
                rows.append({
                    "file": f"source-changed:{note.path}:{old_id}",
                    "review_class": "source-changed", "action": "attention",
                    "title": note.title + " cites a changed source",
                    "target": note.path, "task": "", "agent": "Heimdall", "run_id": "",
                    "reason": f"This Article cites {group['source_ref']}, whose captured content has since changed.",
                    "approvable": False, "blocked_reason": "",
                    "body_preview": (
                        f"[{note.title}]({note.path}) cites `source://{old_id}` ({group['source_ref']}). "
                        f"That page was re-fetched and its content changed; the current capture is "
                        f"`source://{group['current_id']}` (captured {group['current_captured_at']}). "
                        "Re-review the Article against the current version and update or reaffirm the "
                        "citation. The older evidence is retained."),
                    "cited_source_id": old_id, "current_source_id": group["current_id"],
                    "source_ref": group["source_ref"],
                    "link_changes": None, "link_evidence": [], "evidence_warning": "",
                })
    INDEX.sync_review_notifications("source-changed", rows)
    _SOURCE_CHANGE_SIG = signature


def acknowledge_notification(identity: str) -> dict:
    from .index import INDEX

    return INDEX.acknowledge_review_notification(identity)


def _list_proposals(accepted: list[Note] | None = None) -> list[dict]:
    from ..execution.optimization.admission import review_blocker
    from .system import assert_system_article_writable

    accepted = iter_notes() if accepted is None else accepted
    accepted_resolver = Resolver(accepted)
    out = []
    for p in sorted(CONFIG.staging_dir.glob("*.md")):
        meta, body = article_format.loads(p.read_text(encoding="utf-8"))
        title = str(meta.get("title") or p.stem)
        task_ref = str(meta.get("task", ""))
        stored_class = str(meta.get("review_class", ""))
        review_class = (
            stored_class
            if stored_class in REVIEW_CLASSES
            else review_class_for_task(task_ref, accepted_resolver)
        )
        target = str(meta.get("target", ""))
        existing = load_note(target)
        effective_body = body
        rebased = False
        rebase_block = ""
        try:
            effective_body, rebased = _resolve_proposal_body(
                meta, existing, body, accepted_resolver, review_class,
            )
        except ValueError as exc:
            rebase_block = str(exc)
        link_changes = None
        if review_class == "link":
            before = _resolved_body_links(existing.body, accepted_resolver, target) if existing else set()
            after = _resolved_body_links(effective_body, accepted_resolver, target)
            link_changes = {
                "added": sorted(after - before),
                "removed": sorted(before - after),
            }
            for item in meta.get("link_evidence", []):
                if item.get("source_citation") and item.get("change") in link_changes:
                    link_changes[item["change"]].append(item["ref"])
        evidence_warning = (
            "Accepted Article changed in another section; edits rebase cleanly onto the current text."
            if rebased else ""
        )
        out.append({
            "file": p.name, "title": title, "review_class": review_class,
            "link_changes": link_changes,
            "link_evidence": meta.get("link_evidence", []) if review_class == "link" else [],
            "evidence_warning": evidence_warning,
            "action": meta.get("action", "create"), "target": target,
            "agent": meta.get("agent", "?"), "task": task_ref,
            "run_id": meta.get("run_id", ""),
            "reason": meta.get("reason", ""), "proposed_at": meta.get("proposed_at", ""),
            "body_preview": normalize_article_body(effective_body, title)[:12_000],
            "_rebase_block": rebase_block,
        })
        if blocker := review_blocker(Note(str(p.relative_to(CONFIG.vault_dir)), title, meta, body),
                                     accepted_resolver=accepted_resolver):
            out[-1]["blocked_reason"] = blocker
        try:
            assert_system_article_writable(target)
            validate_proposal_target(target, str(meta.get("action", "create")))
        except ValueError as exc:
            out[-1]["blocked_reason"] = str(exc)
        if review_class == "link":
            try:
                if stored_class and stored_class != review_class_for_task(task_ref, accepted_resolver):
                    raise ValueError("proposal review class does not match its accepted Task")
                link_warning = _validate_link_evidence(
                    meta, existing, effective_body, accepted_resolver,
                    rebased=rebased, staged_body=body,
                )
                if link_warning:
                    out[-1]["evidence_warning"] = (
                        f"{out[-1]['evidence_warning']}; {link_warning}"
                        if out[-1]["evidence_warning"] else link_warning
                    )
            except ValueError as exc:
                out[-1]["blocked_reason"] = str(exc)

    target_counts = Counter(str(row["target"]) for row in out)
    by_target: dict[str, list[dict]] = {}
    for row in out:
        by_target.setdefault(str(row["target"]), []).append(row)

    for row in out:
        target = str(row["target"])
        block = str(row.get("blocked_reason", ""))
        if target_counts[target] > 1:
            block = "Multiple pending proposals target this Article. Reject stale copies first."
        if not block and row.get("_rebase_block"):
            block = str(row["_rebase_block"])
        if not block and row["action"] == "archive":
            _, proposal_meta, _ = _load_proposal(row["file"])
            block = merge_archive_blocker(proposal_meta)
        if not block and row["action"] == "archive":
            prerequisite_updates = [
                candidate for candidate in out
                if candidate["action"] == "update"
                and candidate["task"] == row["task"]
            ]
            existing = load_note(target)
            inbound = []
            if existing:
                for note in accepted:
                    if note.ref == existing.ref:
                        continue
                    if any(
                        (resolved := accepted_resolver.resolve(raw)) is not None
                        and resolved.ref == existing.ref
                        for raw in note.links
                    ):
                        inbound.append(note)
            covered = [note for note in inbound if note.path in by_target]
            missing = [note.ref for note in inbound if note.path not in by_target]
            if missing:
                block = "Merge is incomplete; no redirect proposal exists for: " + ", ".join(missing[:6])
            elif prerequisite_updates:
                block = (
                    f"Approve {len(prerequisite_updates)} prerequisite update "
                    "proposal(s) before archiving this Article."
                )
            elif covered:
                block = f"Approve {len(covered)} redirect proposal(s) before archiving this Article."
        row["approvable"] = not block
        row["blocked_reason"] = block
        row.pop("_rebase_block", None)

    priority = {"update": 0, "create": 1, "archive": 2}
    out.sort(key=lambda row: (
        0 if row["approvable"] else 1,
        priority.get(str(row["action"]), 3),
        str(row["proposed_at"]),
        str(row["file"]),
    ))
    return out


def link_proposals(accepted: list[Note] | None = None) -> dict:
    """Pending additions are presentation evidence, never accepted graph links."""
    from ..execution.activity import MAX_REVIEW_REF_CHARS

    with NOTE_WRITE_LOCK:
        accepted = iter_notes() if accepted is None else accepted
        res = Resolver(accepted)
        by_path = {note.path: note for note in accepted}
        by_ref = {note.ref: note for note in accepted}
        entries, truncated = [], False
        try:
            proposals = _list_proposals(accepted)
        except (ValueError, OSError, yaml.YAMLError):
            # Malformed or disappearing staging data must not take down the
            # accepted graph. Omit the overlay when its completeness is unknown.
            return {"entries": [], "truncated": True}
        for row in proposals:
            if (row["review_class"] != "link" or not row["approvable"] or row["action"] != "update"
                    or review_class_for_task(row["task"], res) != "link"):
                continue
            source = by_path.get(row["target"])
            if not source or source.kind not in {"knowledge", "agent"} or source.runtime_observation:
                continue
            for target_ref in row["link_changes"]["added"]:
                target = by_ref.get(target_ref)
                memory = next((item for item in row["link_evidence"] if item.get("source_citation")
                               and item["ref"] == target_ref and item["change"] == "added"), None)
                if not memory and (not target or target.kind not in {"knowledge", "agent"} or target.runtime_observation):
                    continue
                if (len(entries) == MAX_PENDING_LINKS or len(source.ref) > MAX_REVIEW_REF_CHARS
                        or len(target_ref) > MAX_REVIEW_REF_CHARS or len(row["file"]) > 512
                        or not isinstance(row["run_id"], str) or len(row["run_id"]) > 80):
                    truncated = True
                    continue
                entries.append({"proposal_id": row["file"], "run_id": row["run_id"],
                                "source": source.ref, "target": target_ref})
        return {"entries": entries, "truncated": truncated}


def _load_proposal(name: str) -> tuple[Path, dict, str]:
    p = CONFIG.staging_dir / name
    if not p.exists() or p.parent != CONFIG.staging_dir:
        raise FileNotFoundError(name)
    meta, body = article_format.loads(p.read_text(encoding="utf-8"))
    return p, meta, body


def _pending_skill_pairs(tool_ref: str) -> list[Path]:
    """Return pending leaf Skill proposals paired to one exact Tool ref."""
    matches: list[Path] = []
    for path in CONFIG.staging_dir.glob("*.md"):
        meta, _ = article_format.loads(path.read_text(encoding="utf-8"))
        raw_tool = str(meta.get("tool", "")).strip().strip("[]").split("|", 1)[0].removesuffix(".md").lstrip("/")
        if (
            str(meta.get("kind", "")).strip().lower() == "skill"
            and not meta.get("subskills")
            and str(meta.get("action", "create")) in {"create", "update"}
            and raw_tool == tool_ref
        ):
            matches.append(path)
    return sorted(matches)


def reconcile_origin_review_task(origin_ref: str) -> str:
    """Release one Task after all of its proposals are decided.

    A review decision may arrive while the originating execution is still
    running.  Calling this again immediately after execution writes ``review``
    makes proposal decision and Task finalization order-independent.
    """
    clean_ref = origin_ref.strip().strip("[]").split("|", 1)[0]
    origin = resolver().resolve(clean_ref) if clean_ref else None
    conversational = (origin is not None and origin.kind == "agent"
                      and origin.ref == "Agents/Executive/Executive" and origin.meta.get("skills"))
    if not origin or (origin.kind != "task" and not conversational):
        return ""
    if conversational:
        from dataclasses import replace
        from .index import INDEX
        origin = replace(origin, meta={**origin.meta, **(INDEX.task_runtime(origin.ref) or {})})
    status = str(origin.meta.get("status", ""))
    pending_run_ids = set()
    for pending in CONFIG.staging_dir.glob("*.md"):
        pending_meta, _ = article_format.loads(pending.read_text(encoding="utf-8"))
        pending_origin = resolver().resolve(str(pending_meta.get("task", "")))
        if pending_origin and pending_origin.ref == origin.ref:
            pending_run_ids.add(str(pending_meta.get("run_id", "")))
    from .index import INDEX
    INDEX.complete_review_occurrences(origin.ref, pending_run_ids)
    if str(origin.meta.get("last_run", "")) in pending_run_ids or "" in pending_run_ids:
        return status
    if status != "review":
        return status

    def complete(meta: dict) -> None:
        if str(meta.get("status")) != "review":
            return
        meta["status"] = "completed"
        meta["status_updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        meta.pop("blocked_reason", None)

    if conversational:
        INDEX.mutate_task_runtime(origin.ref, complete)
    else:
        mutate_note_metadata(origin, complete)
    run_id = str(origin.meta.get("last_run", ""))
    if origin.ref == "Tasks/ingest" and run_id:
        from .index import INDEX

        INDEX.resolve_ingest_review(run_id)
    refreshed = load_note(origin.path)
    if refreshed and refreshed.meta.get("event_queue"):
        # A reviewed event Task may now admit its next durable activation.
        # Import lazily to keep the review and scheduler modules acyclic.
        from ..execution.scheduler import advance_event_queue

        advance_event_queue(refreshed)
    return "completed"


def _validate_capability_metadata(target: str, meta: dict) -> None:
    """Fail closed before accepting a Tool or its one-to-one Skill."""
    kind = str(meta.get("kind", "")).strip().lower()
    if kind == "agent":
        from .proposals import validate_agent_definition
        validate_agent_definition(target, meta, Resolver(iter_notes()))
    if kind == "tool":
        # OKF sources are documentary provenance, never executable bindings.
        # The singular application source still supplies the exact contract.
        if meta.get("subtools"):
            if meta.get("binding") or meta.get("source"):
                raise ValueError(
                    "Tool index Articles cannot carry executable binding or source metadata"
                )
        else:
            from ..capabilities.registry import contract_error

            error = contract_error(meta.get("title"), meta.get("binding"), meta.get("source"))
            if error:
                raise ValueError(f"Tool proposal is not executable: {error}")
            accepted = iter_notes()
            accepted_resolver = Resolver(accepted)
            accepted_pairs = []
            for skill in (
                note for note in accepted if note.kind == "skill" and not note.children
            ):
                paired = accepted_resolver.resolve(str(skill.meta.get("tool", "")))
                if paired and paired.ref == target.removesuffix(".md"):
                    accepted_pairs.append(skill.ref)
            pending_pairs = _pending_skill_pairs(target.removesuffix(".md"))
            if not (
                (len(accepted_pairs) == 1 and len(pending_pairs) <= 1)
                or (not accepted_pairs and len(pending_pairs) == 1)
            ):
                raise ValueError(
                    "Tool proposal requires exactly one accepted or pending paired Skill"
                )
    if kind != "skill":
        return
    if meta.get("tools"):
        raise ValueError("Skill proposal must use one singular tool field")
    if meta.get("subskills"):
        if meta.get("tool"):
            raise ValueError("Skill index Articles cannot carry a Tool pairing")
        return
    accepted = iter_notes()
    res = Resolver(accepted)
    tool = res.resolve(str(meta.get("tool", "")))
    if not tool or tool.kind != "tool" or tool.children:
        raise ValueError("Skill proposal must name exactly one accepted leaf Tool")
    for skill in (note for note in accepted if note.kind == "skill" and note.path != target):
        paired = res.resolve(str(skill.meta.get("tool", "")))
        if paired and paired.ref == tool.ref:
            raise ValueError(f"Tool already has a Skill: {skill.ref}")


def _rollback_mutations(
    backups: list[tuple[Path, bytes | None]],
    moved_archives: list[tuple[Path, Path, bytes]],
) -> None:
    """Restore every mutated or archived Article byte-for-byte under NOTE_WRITE_LOCK."""
    for original, destination, original_bytes in reversed(moved_archives):
        try:
            destination.unlink(missing_ok=True)
        except OSError:
            pass
        original.parent.mkdir(parents=True, exist_ok=True)
        original.write_bytes(original_bytes)
    for target_path, original_bytes in reversed(backups):
        if original_bytes is None:
            target_path.unlink(missing_ok=True)
        else:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_bytes(original_bytes)


def _finalize_generated_origin(item: dict) -> None:
    origin = item.get("generated_origin")
    generation_params = item.get("generation_params")
    if not origin or not generation_params:
        return
    target = item["target"]

    def complete_matching_event(origin_meta: dict) -> None:
        if origin_meta.get("params") != generation_params:
            return
        origin_meta["status"] = "completed"
        origin_meta["generated_runbook"] = f"[[{target[:-3]}]]"
        origin_meta["status_updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")

    mutate_note_metadata(origin, complete_matching_event)


def _record_optimizer_published(item: dict) -> None:
    meta = item["meta"]
    if not meta.get("optimization"):
        return
    # Publication has committed. Failure to retain optional optimizer
    # evidence must never turn this approval into a replayable failure.
    try:
        from ..execution.optimization.experience import published
        published(meta["optimization"], item["name"])
    except Exception as exc:
        warning = str(item["result"].get("evidence_warning", ""))
        item["result"]["evidence_warning"] = (warning + "; " if warning else "") + (
            "Instructions approved; optimizer lesson was not retained: " + str(exc)[:300]
        )


def _apply_proposal_locked(
    path: Path,
    meta: dict,
    body: str,
    *,
    ignoring_staging: set[str],
    ignoring_archive_targets: set[str],
    allow_paired_skill_auto: bool,
    backups: list[tuple[Path, bytes | None]],
    moved_archives: list[tuple[Path, Path, bytes]],
) -> dict:
    """Validate and apply one proposal's file mutation under NOTE_WRITE_LOCK."""
    from ..execution.optimization.admission import review_blocker
    from .system import assert_system_article_writable

    if blocker := review_blocker(Note(str(path.relative_to(CONFIG.vault_dir)), str(meta.get("title") or path.stem), meta, body)):
        raise ValueError(blocker)
    target = str(meta.get("target", "")).strip()
    assert_system_article_writable(target)
    action = meta.get("action", "create")
    existing = validate_proposal_target(target, action)
    accepted = iter_notes()
    accepted_resolver = Resolver(accepted)
    expected_review_class = review_class_for_task(str(meta.get("task", "")), accepted_resolver)
    review_class = str(meta.get("review_class") or expected_review_class)
    if review_class not in REVIEW_CLASSES or review_class != expected_review_class:
        raise ValueError("proposal review class does not match its accepted Task")
    if existing and existing.runtime_observation:
        raise ValueError("runtime Observations are lifecycle-owned, not wiki proposals")
    conflicts = []
    for pending in CONFIG.staging_dir.glob("*.md"):
        if pending.name in ignoring_staging:
            continue
        pending_meta, _ = article_format.loads(pending.read_text(encoding="utf-8"))
        if str(pending_meta.get("target", "")) == target:
            conflicts.append(pending.name)
    if conflicts:
        raise ValueError(
            "multiple pending proposals target this Article; reject stale copies first"
        )
    effective_body, rebased = _resolve_proposal_body(
        meta, existing, body, accepted_resolver, review_class,
    )
    evidence_warning = (
        "Accepted Article changed in another section; edits rebased cleanly onto the current text."
        if rebased else ""
    )
    approved_links = []
    if review_class == "link":
        link_warning = _validate_link_evidence(
            meta, existing, effective_body, accepted_resolver,
            rebased=rebased, staged_body=body,
        )
        if link_warning:
            evidence_warning = f"{evidence_warning}; {link_warning}" if evidence_warning else link_warning
        approved_links = [{"source": existing.ref, "target": evidence["ref"]}
                          for evidence in meta["link_evidence"] if evidence["change"] == "added"]
    if action == "archive":
        if blocker := merge_archive_blocker(meta, ignoring_staging=ignoring_staging):
            raise ValueError(blocker)
        if existing.kind != "knowledge":
            raise ValueError("only ordinary Knowledge Articles may be archived")
        inbound = []
        for note in accepted:
            if note.ref == existing.ref or note.path in ignoring_archive_targets:
                continue
            if any(
                (resolved := accepted_resolver.resolve(raw)) is not None
                and resolved.ref == existing.ref
                for raw in note.links
            ):
                inbound.append(note.ref)
        if inbound:
            raise ValueError(
                "archive target still has accepted inbound links: " + ", ".join(inbound[:12])
            )
        destination = _archive_destination(target)
        original = CONFIG.vault_dir / target
        original_bytes = original.read_bytes()
        destination.parent.mkdir(parents=True, exist_ok=True)
        original.rename(destination)
        moved_archives.append((original, destination, original_bytes))
        archived = load_note(str(destination.relative_to(CONFIG.vault_dir)))
        if archived is None:
            raise ValueError("archived Article could not be read")
        mutate_note_metadata(archived, lambda fields: fields.update({
            "article_status": "deprecated",
            "archived_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "archive_reason": str(meta.get("reason", ""))[:400],
        }))
        moved_rel = str(destination.relative_to(CONFIG.vault_dir))
        return {
            "name": path.name,
            "path": path,
            "meta": meta,
            "target": target,
            "action": "archive",
            "review_class": review_class,
            "approved_links": [],
            "commit_paths": [target, moved_rel],
            "companions": [],
            "result": {
                "archived": target,
                "moved_to": moved_rel,
            },
            "generated_origin": None,
            "generation_params": None,
        }

    origin_ref = str(meta.get("task", "")).strip().strip("[]")
    origin = resolver().resolve(origin_ref) if origin_ref else None
    proposal_context = meta.get("event_context", {})
    generation_params = (
        proposal_context
        if origin and "task.assigned" in task_triggers(origin.meta)
        and isinstance(proposal_context, dict)
        else {}
    )
    generated = bool(
        isinstance(generation_params, dict)
        and target == generation_params.get("output_runbook")
        and target.startswith("Runbooks/")
    )
    if generated:
        from .proposals import validate_generated_runbook
        from ..execution.assignments import library_candidates
        from .dependencies import dependency_resolver

        validate_generated_runbook(target, effective_body, generation_params, meta.get("skills"))
        dep_resolver = dependency_resolver(resolver())
        current_catalog = library_candidates(dep_resolver)
        # The event catalog is a candidate set, not a durable grant. Recheck the
        # accepted 1:1 pairs at publication after any intervening Library edits.
        validate_generated_runbook(target, effective_body, {**generation_params, **current_catalog}, meta["skills"])
        for raw in meta["skills"]:
            skill = dep_resolver.resolve(raw)
            tool = dep_resolver.resolve(str(skill.meta.get("tool", ""))) if skill else None
            if not tool or tool.ref != skill.ref.replace("Skills/", "Tools/", 1):
                raise ValueError("generated Runbook Skill-to-Tool pair changed before approval")

    # An update changes authored content, not the note's graph identity. Start
    # from accepted metadata so task edges, assignments, source citations, and
    # other fields cannot disappear merely because vault.propose carries only
    # the common proposal envelope.
    note_meta = dict(existing.meta) if action == "update" and existing else {}
    if "authored_fields" in meta:
        from .proposals import PROPOSAL_METADATA_FIELDS

        authored_fields = meta["authored_fields"]
        if not isinstance(authored_fields, list) or any(
            not isinstance(key, str) or key not in PROPOSAL_METADATA_FIELDS
            or key in {"type", "obsidience"} for key in authored_fields
        ):
            raise ValueError("invalid proposal authored metadata fields")
        note_meta.update({key: meta[key] for key in authored_fields if key in meta})
        note_meta["title"] = meta.get("title")
    else:
        note_meta.update({k: v for k, v in meta.items()
                          if k not in ("proposal", "action", "target", "reason", "proposed_at",
                                       "agent", "task", "run_id", "base_sha256", "base_edits",
                                       "event_context", "review_class", "link_evidence",
                                       "proposal_body_sha256", "refinement", "optimization")})
    if generated:
        note_meta["kind"] = "runbook"
        note_meta["task"] = f"[[{generation_params['target_task']}]]"
        note_meta["for_agent"] = f"[[{generation_params['target_agent']}]]"
        note_meta["skills"] = list(meta["skills"])
        note_meta["generated_by"] = "[[Runbooks/create-a-runbook]]"
    note_meta.setdefault("title", meta.get("title"))
    note_meta["approved_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    note_meta["provenance"] = f"proposed by {meta.get('agent', '?')} (task {meta.get('task', '-')})"
    _validate_capability_metadata(target, note_meta)
    final_body = normalize_article_body(effective_body, str(note_meta.get("title") or Path(target).stem))
    accepted_path = CONFIG.vault_dir / target
    backups.append((accepted_path, accepted_path.read_bytes() if accepted_path.is_file() else None))
    write_note(target, note_meta, final_body)

    companions = (
        _pending_skill_pairs(target.removesuffix(".md"))
        if str(note_meta.get("kind", "")).lower() == "tool"
        else []
    )
    if companions and not allow_paired_skill_auto and companions[0].name not in ignoring_staging:
        raise ValueError(
            f"Tool proposal requires including its paired pending Skill in the group: {companions[0].name}"
        )
    return {
        "name": path.name,
        "path": path,
        "meta": meta,
        "target": target,
        "action": action,
        "review_class": review_class,
        "approved_links": approved_links,
        "commit_paths": [target],
        "companions": companions,
        "result": {
            "approved": target,
            "paired_skill": None,
            "for_agent": generation_params.get("target_agent") if generated else None,
            "evidence_warning": evidence_warning,
        },
        "generated_origin": origin if generated and origin else None,
        "generation_params": generation_params if generated else None,
    }


def approve(name: str) -> dict:
    from .index import INDEX

    backups: list[tuple[Path, bytes | None]] = []
    moved_archives: list[tuple[Path, Path, bytes]] = []
    applied: list[dict] = []
    with NOTE_WRITE_LOCK:
        path, meta, body = _load_proposal(name)
        try:
            primary = _apply_proposal_locked(
                path, meta, body,
                ignoring_staging={path.name},
                ignoring_archive_targets=set(),
                allow_paired_skill_auto=True,
                backups=backups,
                moved_archives=moved_archives,
            )
            applied.append(primary)
            companions = primary.get("companions") or []
            if companions:
                try:
                    skill_path, skill_meta, skill_body = _load_proposal(companions[0].name)
                    paired = _apply_proposal_locked(
                        skill_path, skill_meta, skill_body,
                        ignoring_staging={path.name, skill_path.name},
                        ignoring_archive_targets=set(),
                        allow_paired_skill_auto=False,
                        backups=backups,
                        moved_archives=moved_archives,
                    )
                except Exception as exc:
                    raise ValueError(f"paired Skill approval failed: {exc}") from exc
                applied.append(paired)
                primary["result"]["paired_skill"] = str(paired["target"])
            decisions = [
                {
                    "proposal_id": item["name"],
                    "run_id": str(item["meta"].get("run_id", "")),
                    "task_ref": str(item["meta"].get("task", "")),
                    "target": item["target"],
                    "decision": "approved",
                }
                for item in applied
                if str(item["meta"].get("run_id", ""))
            ]
            if decisions:
                INDEX.record_review_decisions(decisions)
        except Exception:
            _rollback_mutations(backups, moved_archives)
            raise
        for item in applied:
            _finalize_generated_origin(item)
            item["path"].unlink()
        for task_ref in dict.fromkeys(str(item["meta"].get("task", "")) for item in applied):
            if task_ref:
                reconcile_origin_review_task(task_ref)

    # Release NOTE_WRITE_LOCK before git subprocesses and HTTP embedding sync.
    commit_paths = list(dict.fromkeys(p for item in applied for p in item["commit_paths"]))
    action_label = "archive" if primary["action"] == "archive" else "approve"
    git_commit(
        f"[review] {action_label}: {primary['target']} (from {primary['meta'].get('agent', '?')})",
        commit_paths,
    )
    INDEX.sync()
    for item in applied:
        _record_optimizer_published(item)
        notify_link_review(
            item["name"],
            {**item["meta"], "review_class": item["review_class"]},
            "approved",
            links=item["approved_links"] if item["action"] != "archive" else None,
        )
    primary_run_id = str(primary["meta"].get("run_id", ""))
    primary["result"]["review_outcome"] = (
        INDEX.review_outcome(primary_run_id)
        if primary_run_id
        else {
            "run_id": "",
            "approved_count": 0,
            "rejected_count": 0,
            "approved_targets": [],
            "rejected_targets": [],
        }
    )
    return primary["result"]


def approve_review_group(names: list[str]) -> dict:
    """Atomically validate and publish a group of proposals (e.g. a Merge bundle).

    Creates/updates run before archives so inbound-link and Merge retained-content
    checks observe the updated graph. Any failure rolls back all file mutations
    before releasing ``NOTE_WRITE_LOCK``. Decisions are recorded in one SQLite
    transaction, followed by one git commit and one index sync outside the lock.
    """
    from .index import INDEX

    if (not isinstance(names, list) or not 1 <= len(names) <= MAX_REVIEW_GROUP
            or any(not isinstance(name, str) or not name.strip() for name in names)):
        raise ValueError(f"group approval requires 1-{MAX_REVIEW_GROUP} proposal filenames")
    clean_names = [name.strip() for name in names]
    if len(set(clean_names)) != len(clean_names):
        raise ValueError("group approval contains duplicate proposal names")

    backups: list[tuple[Path, bytes | None]] = []
    moved_archives: list[tuple[Path, Path, bytes]] = []
    applied: list[dict] = []
    decisions: list[dict] = []
    with NOTE_WRITE_LOCK:
        loaded = [_load_proposal(name) for name in clean_names]
        targets = [str(meta.get("target", "")).strip() for _path, meta, _body in loaded]
        if len(set(targets)) != len(targets):
            raise ValueError("group approval cannot contain multiple proposals targeting the same Article")
        group_names = {path.name for path, _meta, _body in loaded}
        group_archive_targets = {
            str(meta.get("target", "")).strip()
            for _path, meta, _body in loaded
            if meta.get("action", "create") == "archive"
        }

        def _order(entry: tuple[int, tuple[Path, dict, str]]) -> tuple[int, int, int]:
            idx, (_path, meta, _body) = entry
            action = str(meta.get("action", "create"))
            kind = str(meta.get("kind", "")).strip().lower()
            action_rank = 1 if action == "archive" else 0
            kind_rank = 0 if kind == "tool" else 2 if kind == "skill" else 1
            return (action_rank, kind_rank, idx)

        ordered = [item for _idx, item in sorted(enumerate(loaded), key=_order)]
        try:
            for path, meta, body in ordered:
                item = _apply_proposal_locked(
                    path, meta, body,
                    ignoring_staging=group_names,
                    ignoring_archive_targets=group_archive_targets,
                    allow_paired_skill_auto=False,
                    backups=backups,
                    moved_archives=moved_archives,
                )
                applied.append(item)
            decisions = [
                {
                    "proposal_id": item["name"],
                    "run_id": str(item["meta"].get("run_id", "")),
                    "task_ref": str(item["meta"].get("task", "")),
                    "target": item["target"],
                    "decision": "approved",
                }
                for item in applied
                if str(item["meta"].get("run_id", ""))
            ]
            if decisions:
                INDEX.record_review_decisions(decisions)
        except Exception:
            _rollback_mutations(backups, moved_archives)
            raise
        for item in applied:
            _finalize_generated_origin(item)
            item["path"].unlink()
        for task_ref in dict.fromkeys(str(item["meta"].get("task", "")) for item in applied):
            if task_ref:
                reconcile_origin_review_task(task_ref)

    # Release NOTE_WRITE_LOCK before git subprocesses and HTTP embedding sync.
    commit_paths = list(dict.fromkeys(p for item in applied for p in item["commit_paths"]))
    git_commit(f"[review] approve group ({len(applied)} proposals)", commit_paths)
    INDEX.sync()
    for item in applied:
        _record_optimizer_published(item)
        notify_link_review(
            item["name"],
            {**item["meta"], "review_class": item["review_class"]},
            "approved",
            links=item["approved_links"] if item["action"] != "archive" else None,
        )
    review_outcomes = {
        run_id: INDEX.review_outcome(run_id)
        for run_id in dict.fromkeys(d["run_id"] for d in decisions)
    }
    return {
        "approved": [item["result"] for item in applied],
        "count": len(applied),
        "targets": [item["target"] for item in applied],
        "review_outcomes": review_outcomes,
    }


def reject(name: str, reason: str = "") -> dict:
    with NOTE_WRITE_LOCK:
        return _reject(name, reason)


def _reject(name: str, reason: str = "") -> dict:
    path, meta, body = _load_proposal(name)
    meta["rejected_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    meta["rejected_reason"] = reason[:400]
    dest = f"_staging/_rejected/{path.name}"
    write_note(dest, meta, body)
    review_outcome = _record_review_decision(path.name, meta, str(meta.get("target", "")), "rejected")
    path.unlink()
    reconcile_origin_review_task(str(meta.get("task", "")))
    notify_link_review(path.name, meta, "rejected")
    return {
        "rejected": path.name,
        "moved_to": dest,
        "review_outcome": review_outcome,
    }
