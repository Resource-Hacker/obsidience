---
type: task
title: Curate
obsidience:
  assignee: '[[Agents/Alexandria/Alexandria]]'
  model: auto
  reasoning_effort: medium
  runbook: '[[Runbooks/curate]]'
  schedule: 0 4 * * *
  taxonomy_path: wiki/curate
  triggers:
  - observations.memory.ready
---

Compare one changed Hindsight mental-model page from its exact Source event with
accepted Knowledge, or inspect one bounded wiki-maintenance snapshot on the
ordinary schedule. Use the existing maintenance Tasks for scheduled work, and
keep durable wiki recommendations in owner Review. Activation records
causal provenance in the run ledger without changing either Task's hierarchy.
