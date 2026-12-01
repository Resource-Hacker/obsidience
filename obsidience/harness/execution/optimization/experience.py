"""Bounded training lessons, committed only after the existing Review/Audit gate.

These internal optimizer artifacts are neither Knowledge nor Hindsight. A case
embeds its exact experience snapshot; resuming never reads newer lessons.
"""
from __future__ import annotations

import json

from ...config import CONFIG
from ...knowledge.index import INDEX
from ...knowledge.vault import Resolver, resolver
from . import AUDITOR, cases, store

MAX_LESSONS = 6
# Bump only on a breaking change to the evaluator contract, never on minor code edits.
EVALUATOR_MAJOR = 2


def failure_category(document: dict) -> str:
    """Coarse failure family for durable lesson transfer across minor article/code edits."""
    mode = str(document.get('evaluation_mode') or 'frozen')
    train_cases = [c for c in (document.get('suite') or {}).get('cases', []) if c.get('split') == 'train']
    if mode == 'contract' and train_cases:
        sample = train_cases[0].get('sample')
        if isinstance(sample, dict):
            tool = str(sample.get('tool') or 'unknown')
            allowed = set(sample.get('allowed') or ())
            result = sample.get('result')
            if sample.get('refused') is True:
                if tool not in allowed:
                    return f'contract:unavailable_boundary:{tool}'
                return f'contract:invalid_arguments:{tool}'
            if isinstance(result, str) and result.startswith('Tool prerequisite rejected:'):
                return f'contract:prerequisite:{tool}'
            if isinstance(result, str) and result.startswith('Proposal rejected:'):
                return f'contract:proposal_rejected:{tool}'
            if tool == 'task.complete':
                return 'contract:completion_rejected'
            return f'contract:rejected:{tool}'
    return f'{mode}:{document.get("task") or "executive"}'


def scope_key(document: dict) -> dict:
    """Durable scope identity: (target_ref, failure_category, evaluator_major)."""
    from .admission import subject_ref
    return {
        'target_ref': subject_ref(document),
        'failure_category': failure_category(document),
        'evaluator_major': EVALUATOR_MAJOR,
    }


def _legacy_scope(document: dict) -> str:
    """v1 exact-snapshot scope hash retained for backwards-compatible reads."""
    from .admission import subject_ref
    subject = subject_ref(document)
    return store.sha256(store.canonical_json({'subject': subject,
        'task': document.get('task'), 'agent': document['agent'],
        'model': document['model_contract'], 'optimizer': document['optimizer_contract'],
        'backend': document['backend_contract'],
        'implementation': document['evaluator_revision'],
        'frozen_articles': document['articles']}).encode())


def scope(document: dict) -> str:
    return store.sha256(store.canonical_json(scope_key(document)).encode())


def freeze(document):
    """Capture only compatible, already-published lessons at case preparation."""
    if document['backend_contract']['name'] != 'harness2':
        return []
    key = scope(document)
    key_tuple = scope_key(document)
    try:
        legacy = _legacy_scope(document)
    except (KeyError, TypeError, ValueError):
        legacy = ''
    found, seen_lessons = [], set()
    directory = store.root() / 'executive/experience'
    if not directory.is_dir():
        return []
    paths = sorted(directory.glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)[:64]
    for path in paths:
        try:
            row = store.load('executive/experience', path.stem)
        except (ValueError, OSError, KeyError, TypeError):
            continue
        matched = (row.get('scope') == key
                   or row.get('scope_key') == key_tuple
                   or (legacy and row.get('scope') == legacy))
        if not matched or not isinstance(row.get('lessons'), list):
            continue
        for item in row['lessons']:
            text = item.get('lesson') if isinstance(item, dict) else None
            if isinstance(text, str) and text not in seen_lessons:
                seen_lessons.add(text)
                found.append(item)
            if len(found) >= MAX_LESSONS:
                return found[:MAX_LESSONS]
    return found[:MAX_LESSONS]


def published(marker: dict | None, proposal_id: str) -> None:
    """Call only after Review has committed approval and synced the accepted body.

    The durable Review row, accepted bytes, independent result and exact returned
    Audit receipt are all checked again. This routine performs no model calls.
    """
    if marker is None:
        return
    from . import admission, backend
    from .scenario import comparison
    if not isinstance(marker, dict) or set(marker) != {'case_id', 'report_id'}:
        raise ValueError('Published optimizer lesson lost its exact binding')
    report = store.load('executive/reports', marker['report_id'])
    if report.get('backend_contract', {}).get('name') != 'harness2' or not report.get('pending_lessons'):
        return
    document = store.load('executive/cases', marker['case_id'])
    admission.validate_report_backend(document, report)
    decision = INDEX.review_decision(proposal_id)
    run = INDEX.run(report['audit_run_id'])
    subject = Resolver(cases.frozen_notes(document)).resolve(admission.subject_ref(document))
    accepted = resolver(include_system=False).resolve(subject.ref)
    if (not decision or decision.get('decision') != 'approved'
            or decision.get('run_id') != report['audit_run_id'] or decision.get('target') != subject.path
            or decision.get('task_ref') != AUDITOR or not run or run.get('status') not in {'completed', 'review'}
            or accepted is None or accepted.body.strip() != report['candidate_body'].strip()
            or report['case_id'] != marker['case_id'] or report['verdict'] != 'passed'
            or report.get('optimizer_failures') or document['backend_contract'] != backend.contract()
            or document['evaluator_revision'] != admission.implementation_revision()
            or comparison(document, report['observations'], report['seed_id'], report['selected_id'],
                          report.get('search_observations')) != report['comparison']
            or report['comparison']['verdict'] != 'passed'):
        raise ValueError('Published optimizer lesson lacks its committed approval and independent result')
    receipts = INDEX.tool_run_receipts(report['audit_run_id']) or {}
    result = {**admission.report_result(marker['report_id'], report), 'proposal': proposal_id}
    expected = store.sha256(json.dumps(json.dumps(result, sort_keys=True), sort_keys=True).encode())
    if not any(call.get('tool') == 'harness.optimize' and call.get('status') == 'returned'
               and call.get('result_sha256') == expected for call in receipts.get('calls', [])):
        raise ValueError('Published optimizer lesson lacks its exact Audit receipt')
    train = {row['id'] for row in document['suite']['cases'] if row['split'] == 'train'}
    lessons = report['pending_lessons']
    if not isinstance(lessons, list) or len(lessons) > 3:
        raise ValueError('Optimizer lessons exceed their bound')
    for row in lessons:
        if (not isinstance(row, dict) or set(row) != {'lesson', 'evidence_case_ids'}
                or not isinstance(row['lesson'], str) or not 1 <= len(row['lesson']) <= 1000
                or not isinstance(row['evidence_case_ids'], list) or not row['evidence_case_ids']
                or not set(row['evidence_case_ids']) <= train):
            raise ValueError('Optimizer lesson is not grounded solely in training')
    # Scope durably to (target_ref, failure_category, evaluator_major) so lessons survive
    # unrelated article edits and minor code updates.
    store.save('executive/experience', {'schema_version': 2, 'scope': scope(document),
        'scope_key': scope_key(document), 'case_id': marker['case_id'],
        'report_id': marker['report_id'], 'proposal_id': proposal_id, 'lessons': lessons})
