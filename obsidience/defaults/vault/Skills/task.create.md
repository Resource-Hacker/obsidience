---
type: skill
title: Using task.create
description: Select an existing accepted outcome, not a new task name.
obsidience:
  tool: '[[Tools/task.create]]'
---

## Runtime

Select an existing accepted specialist Task that explicitly accepts task.create, not a new task name (callable refs: Tasks/research/question, Tasks/research/learn, Tasks/improve, Tasks/link, Tasks/merge, Tasks/archive). Executive Chat and voice are Agent-owned conversation, not a Task; choose Executive's direct Tools instead of delegating routine computer operations. Pass one bounded objective and required bindings (for vault.maintenance candidates, pass params.candidate_index or params.candidate_key). Question/Learn may use wait_for_result:true (plus await_publication:true to wait for durable wiki publication); waiting for research does not transfer its Tools to the caller. Causal delegation does not create taxonomy children or authorize repeating earlier effects.

## Reference

Use `task.create` to activate one exact accepted specialist Task from an
authorized active execution.

- Pass `{"task": str, "params": object optional, "wait_for_result": boolean optional, "await_publication": boolean optional}`.
  `task` is one exact accepted Task ref that explicitly accepts `task.create`
  (callable specialist refs: `Tasks/research/question`, `Tasks/research/learn`,
  `Tasks/improve`, `Tasks/link`, `Tasks/merge`, `Tasks/archive`). `params` may
  contain at most eight bounded instance fields; reserved provenance fields are
  ignored.
- For same-run `vault.maintenance` candidates, pass `params.candidate_index`
  (1-based integer matching a controller maintenance candidate) or
  `params.candidate_key` (8–64 lowercase hexadecimal exact key or unique
  prefix). The controller automatically resolves and binds exact
  `candidate_key`, `candidate_revision`, `candidate_refs`, `candidate_kind`, and
  `candidate_signals` from the snapshot; never invent evidence or infer it from
  a title. Outside maintenance scans, an optional `candidate_key` of 8–64
  lowercase hex characters makes repeated activation idempotent.
- Success returns `state: started|queued|deferred|processed`, the exact target
  ref, destination status, reason, unchanged hierarchy, creator ref, queue
  position, `waiting_for_result`, and `await_publication`. `processed` means the
  same activation key already reached its current recorded state; `deferred`
  creates no new activation.
- The Tool activates an existing definition; it never changes that definition,
  its hierarchy, or its authored execution settings.
- Interactive Executive conversation may delegate `Tasks/research/question` or
  `Tasks/research/learn` (or Alexandria maintenance Tasks) from its direct Skill
  catalog when a separately queueable specialist outcome is warranted. The
  controller derives interactive provenance from the active execution; never
  supply a field to bypass a scheduling pause.
- For an exact Research Question or Learn needed before the current user turn
  can continue, add top-level `"wait_for_result": true`. The controller keeps a
  durable causal continuation and resumes once Darwin completes the research
  without repeating already completed effects. Add `"await_publication": true`
  (only together with `"wait_for_result": true`) to additionally wait for
  durable wiki publication via Alexandria Ingest before resuming. This is not a
  parent/child Task relationship or a new Task definition.
- Stop on `Task activation rejected`, a missing or wrong-kind target, an
  unsupported activation event, oversized or invalid params, invalid candidate
  index or key, or incomplete caller context. Do not substitute a similar ref
  or invent missing definition fields.
