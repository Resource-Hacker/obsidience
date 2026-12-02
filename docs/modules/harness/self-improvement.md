# Self-improvement

Obsidience improves its own **instructions**, not its code. Heimdall's
**Audit** Task (`Tasks/audit`) is the single improvement path: when a Run is
rejected or fails, Audit can search for a better Agent identity or Runbook
instruction body, measure it against the incumbent and stage it for Review.
The Tool is `harness.optimize`.

Audit uses Google Research **Harness2**'s pinned Propose–Probe–Compose method
as its search backend; **AutoSaddler** V2 retains immutable candidates, parent
lineage, durable attempts and an explicit rollback backend. Google ADK still
executes each isolated trial. How both are pinned, patched and installed is in
[Harness2 and AutoSaddler](../../integrations/harness2.md); the
[Harness2 integration notes](../../harness2.md) record the upstream review
behind this integration.

## How a job runs

```mermaid
flowchart LR
    F["Rejected or failed Run<br/>(receipt-attested)"] --> CASE["Private case:<br/>captured decision inputs"]
    CASE --> SUITE["Suite: 1 rejection + 4 controls<br/>(min 2 rare Tasks) × 5 reps"]
    SUITE --> H2["Harness2 step<br/>baseline → general → task-specific → composed"]
    H2 --> TRIAL["ADK trials<br/>isolated, no effects"]
    TRIAL --> CMP{"Independent<br/>baseline/candidate<br/>comparison"}
    CMP -->|qualifies| REV["Review<br/>(or owner-enabled auto-apply<br/>for bodies only)"]
    CMP -->|"not improved"| KEEP["Incumbent instructions stay"]
```

- **Cases.** Bounded decision inputs are captured after the actual receipt
  commits. Cases are private evaluation Sources with exact receipt-attested
  inputs; they are never a full replay. Automatic suites pair the rejection with
  four accepted controls for high-volume Tasks or `min_controls = 2` for rare
  specialist Knowledge Tasks (`Tasks/merge`, `Tasks/improve`, `Tasks/archive`,
  `Tasks/link`). Case invalidation in `admission.py` is scoped to
  subject-relevant implementation files and dependency Articles (plus the target
  instruction Article itself), rather than invalidating on unrelated files or
  Tool/Skill Articles. A run that ended in a Tool-contract dead end is recorded
  as an implementation finding and admits no job.
- **One step, one worker.** The default performs one sequential refinement
  step: baseline, a general candidate, a task-specific candidate, then a
  composed candidate. The existing model owner handles every local proposal and
  trial; when `Tasks/audit` explicitly selects a `codex:*`, `claude:*` or
  `antigravity:*` cloud model, proposal, composition and reflection sessions run
  tool-less through that signed-in CLI while trials still run on the affected
  Agent's local model. No provider server or second scheduler starts.
- **Trials dispatch no effect.** Each call is answered by frozen results or
  the contract validator. A captured decision may first take up to four
  read-only steps (Source and Article reads, search, `vault.validate`),
  answered from the current Vault. Executive trials run in an isolated
  in-memory session with no Hindsight recall or writeback.
- **Scope of edits.** Proposal sessions receive structured failing-boundary
  diagnostics (`allowed_tools`, narrowed boundary, failing call, prior steps and
  editable scope). Candidates change only the bound Agent identity or Runbook
  instruction body by replacing or adding whole paragraphs or list items (up to
  `UNIT_TEXT_LIMIT = 12_000` characters per unit; `edits: []` keeps the base
  instructions). Links, metadata, grants, model configuration and code stay out
  of scope.

## Acceptance

Harness2's preference for a final candidate is not acceptance. The composed
candidate receives independent, full baseline/candidate measurements:

- it must show a genuine net training gain of at least `TRAIN_MARGIN = 2` passes
  above the baseline rate across the job, reaching at least
  `TRAIN_PASS_FLOOR = 0.80` pass rate on single-case train (or strict
  non-regressing multi-case net gain with at least 50% overall pass rate or an
  improved case reaching 80%);
- held-out controls use relative non-regression plus a healthy-control floor:
  every control healthy at baseline (`>= 80%`) must stay
  `>= max(75%, baseline - 5%)`, overall holdout mean must never drop below
  `baseline` or `min(75%, baseline)` (so already-broken baseline controls do not
  block valid fixes), and no passing control may average over half a Tool call
  more;
- for the Executive at reasoning `none`, a latency bound applies.

Missing evidence and execution errors never become success; the incumbent
instructions remain when no candidate qualifies. Only training evidence
reaches proposals, composition or lesson extraction; control cases stay
private.

## Publication

Publication revalidates inputs, code, model and the returned receipt. The
owner-set `optimization_auto_apply` field on `Tasks/audit` (default **off**)
may publish validated instruction bodies automatically; metadata, grants,
model configuration and code always keep Review. Retained lessons are bounded
private optimizer evidence, not accepted Knowledge or Hindsight memory, scoped
by `(target_ref, failure_category, evaluator_major)` so validated lessons carry
across unrelated Article edits and minor code updates.

## Backend selection and rollback

`OBSIDIENCE_OPTIMIZER_BACKEND=autosaddler` selects the retained original engine
(default `harness2`). Changing backend invalidates prepared cases; failed
Harness2 work never silently switches engines, and existing reports keep their
original backend identity.

## Related: Repair

Audit improves instructions; **Repair** recovers execution. Repair responds
automatically to degraded status (`harness.degraded`), selects one supported
`harness.repair` operation from fresh `harness.status` evidence and preserves
original Runs, committed effects and waiting queues. See
[Sources and Capabilities](../../sources-and-capabilities.md#receipts-and-no-replay).
