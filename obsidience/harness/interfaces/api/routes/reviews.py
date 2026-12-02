"""Owner Review: staged proposals and their decisions."""

from __future__ import annotations

import threading

from fastapi import APIRouter, HTTPException

from ....knowledge import review

router = APIRouter()
_REVIEW_LOCK = threading.RLock()
_PROPOSAL_PROVENANCE = {
    "antigravity": ("Antigravity", "antigravity:knowledge-handoff"),
    "claude-code": ("Claude Code", "claude-code:knowledge-handoff"),
    "codex": ("Codex", "codex:knowledge-handoff"),
    "external": ("External", "external:knowledge-handoff"),
}


@router.post("/api/proposals")
def stage_proposal(payload: dict):
    """Local agent boundary for one ordinary owner-review proposal."""
    from ....knowledge.proposals import stage_proposal as stage

    if not isinstance(payload, dict):
        raise HTTPException(400, "proposal payload must be an object")
    body = dict(payload)
    raw_source = body.pop("source", None)
    if raw_source is None or raw_source == "":
        agent, task = _PROPOSAL_PROVENANCE["codex"]
    elif isinstance(raw_source, str) and raw_source.strip().lower() in _PROPOSAL_PROVENANCE:
        agent, task = _PROPOSAL_PROVENANCE[raw_source.strip().lower()]
    else:
        raise HTTPException(
            400,
            "invalid proposal source; expected one of: "
            + ", ".join(sorted(_PROPOSAL_PROVENANCE)),
        )
    try:
        return stage(body, {"agent": agent, "task": task})
    except ValueError as cause:
        raise HTTPException(400, str(cause)) from cause


@router.get("/api/reviews")
def reviews():
    with _REVIEW_LOCK:
        return review.list_reviews()


@router.post("/api/reviews/approve-group")
def approve_group(payload: dict):
    names = payload.get("names") if isinstance(payload, dict) else None
    if not isinstance(names, list) or not names or any(
        not isinstance(name, str) or not name.strip() for name in names
    ):
        raise HTTPException(400, "names must be a nonempty list of proposal filenames")
    try:
        with _REVIEW_LOCK:
            return review.approve_review_group([name.strip() for name in names])
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/api/reviews/{name}/acknowledge")
def acknowledge_review(name: str):
    try:
        with _REVIEW_LOCK:
            return review.acknowledge_notification(name)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/api/reviews/{name}/approve")
def approve(name: str):
    try:
        with _REVIEW_LOCK:
            return review.approve(name)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/api/reviews/{name}/reject")
def reject(name: str, reason: str = ""):
    try:
        with _REVIEW_LOCK:
            return review.reject(name, reason)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
