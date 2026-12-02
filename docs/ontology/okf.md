# Document format (OKF)

Every Obsidience Article is one plain Markdown file with YAML frontmatter in the
[Open Knowledge Format](https://github.com/open-knowledge-format/open-knowledge-format)
(OKF). The Vault is an OKF *bundle*: a directory of such files that any OKF
reader, Markdown editor or Git tool can open without Obsidience.

OKF supplies the portable **document contract**. Obsidience adds an **Article
profile** on top: six Article types, an `obsidience` namespace for application
fields, and the rule that Task execution state never lives in an Article. OKF is
not an agent runtime here, and nothing in a document grants trust or authority.

| | |
| --- | --- |
| Specification | [OKF v0.3 `SPEC.md`](https://github.com/open-knowledge-format/open-knowledge-format/blob/527e81aff55992be21507e97004286789126f88c/SPEC.md) |
| Pinned revision | `527e81aff55992be21507e97004286789126f88c` (2026-11-18) |
| License | Apache-2.0, notice in [`LICENSES/OpenKnowledgeFormat-Apache-2.0.txt`](https://github.com/Resource-Hacker/obsidience/blob/main/LICENSES/OpenKnowledgeFormat-Apache-2.0.txt) |
| Recorded in | [`artifacts.lock.json`](https://github.com/Resource-Hacker/obsidience/blob/main/artifacts.lock.json) (`open_knowledge_format`) |

## How Obsidience uses OKF

Two Harness modules divide the work, and every reader and writer goes through them.

| Module | Owns |
| --- | --- |
| [`harness/knowledge/okf.py`](https://github.com/Resource-Hacker/obsidience/blob/main/obsidience/harness/knowledge/okf.py) | The OKF contract: parsing and serializing frontmatter documents, reserved `index.md`/`log.md` names, bundle-relative link resolution, timestamp and actor rules, and conformance checks derived from the specification. It knows nothing about Article types. |
| [`harness/knowledge/format.py`](https://github.com/Resource-Hacker/obsidience/blob/main/obsidience/harness/knowledge/format.py) | The Article profile: the six types, the `obsidience` namespace, the flat view the Harness works with, Task-ledger separation, lifecycle freshness and Article admission (`validate_profile`). |

The Vault reader and writer (`knowledge/vault.py`), Review, proposals, the
scheduler, the System inventory publisher and `vault.validate` all call these
two modules; there is no other frontmatter parser for Articles. Body links are
read by one CommonMark parser in `knowledge/links.py`, which resolves paths with
the same OKF rule.

Upstream publishes no package, validator or JSON Schema for OKF, so the small
reference codec (`src/reference_agent/bundle/document.py`) is vendored with
attribution rather than installed. Obsidience's copy keeps CRLF bodies byte for
byte and rejects frontmatter that is not a mapping.

## The six Article types on OKF

OKF requires one field, `type`, and lets producers choose its values. Obsidience
admits exactly six:

| `type` | Meaning | Usual place | Typical `obsidience` fields |
| --- | --- | --- | --- |
| `knowledge` | Useful context; the default | anywhere | `context_role`, `review_due`, `required_context`, `auto_curate` |
| `agent` | One accountable executor | `Agents/<Name>/<Name>.md` | `role`, `tasks`, `knowledge`, `exclude_knowledge`, `skills` |
| `task` | A reusable outcome and its acceptance condition | `Tasks/` | `assignee`, `runbook`, `triggers`, `subtasks`, `acceptance` |
| `runbook` | Ordered or branching operating instructions | `Runbooks/` | `task`, `for_agent`, `skills`, `subrunbooks` |
| `skill` | How to use exactly one Tool | `Skills/` | `tool`, `requires` |
| `tool` | One registered executable interface | `Tools/` | `binding`, `source` |

Placement is a convention; the type alone decides meaning. A parent's Article
uses its folder's name, such as `Projects/Projects.md`: it becomes an index by
having children, never by being called `index.md`. See the
[ontology overview](index.md) for what each type may do.

## Frontmatter reference

### Root fields (OKF)

Fields the specification defines stay at the root with their upstream shapes.

| Field | Shape | Obsidience use |
| --- | --- | --- |
| `type` | string, required | One of the six Article types. |
| `title` | string | Display name; the file name is the fallback. |
| `description` | string | One sentence. For a Tool it must equal the registered Tool description (`vault.validate` reports drift). |
| `resource` | path or URI | The asset an Article describes, when there is one. |
| `tags` | list of strings | Cross-cutting labels. |
| `sources` | list of mappings | Provenance; see [Sources](#sources). |
| `generated` | `{by, at}` | Who or what produced the current content. |
| `verified` | `{by, at}` or a list of them | Imported confirmation events. Kept as data; never Review approval or authority. |
| `status` | `draft`, `stable` or `deprecated` | Document lifecycle only; absent means `stable`. Never Task progress. |
| `superseded_by` | path or URI | Standard OKF v0.3 successor pointer when `status: deprecated` (legacy `obsidience.superseded_by` on older archived Articles is still accepted on read). |
| `stale_after` | timestamp | The Article is stale from this instant; maintenance proposes an update. |
| `usage_window` | `{from, to}` | Frames `sources[].usage_count`. |

OKF's Attested Computation fields (`runtime`, `parameters`, `computation`,
`executor`, `attester`) are reserved at the root as well; no Obsidience Article
type uses them.

Every OKF v0.3 timestamp is either an RFC 3339 date-time **with an offset**
(for example `2026-11-30T08:30:00Z`) or a `YYYY-MM-DD` full-date (for example
`2026-11-30`, treated as UTC midnight when compared). Actors in `generated.by`,
`verified[].by` and `sources[].author` follow the OKF v0.3 grammar: any
`<scheme>:<id>` (such as `human:<id>`, `team:<id>`, `process:<id>` — the System
inventory writes `process:obsidience-system-inventory` — or a producer-defined
scheme) or `<producer>/<version>`. `okf.trust_tier()` computes OKF v0.3's
advisory trust tier (`unverified`, `machine-confirmed` or `human-reviewed`) from
current `verified` events only (`verified[].at >= generated.at`), ignoring
historical verifications that predate regeneration.

### The `obsidience` namespace

Application fields live in one mapping named `obsidience`, so other OKF readers
can ignore them safely. Typed edges in it name exact Articles, usually as
`'[[Folder/Article]]'` strings; they are application data, not OKF links.
Writing a known application field at the root, or a root OKF field other than
`status` inside the namespace, is an admission error. Unknown fields are kept where they were
written.

Task execution state (`status`, `params`, `event_queue`, `last_run`, `summary`,
`blocked_reason` and the other runtime fields) lives only in the SQLite
execution ledger. It is never written into a Task Article, and a Task Article
that carries it fails validation.

### Examples

A Knowledge Article:

```markdown
---
type: knowledge
title: Golden ontology
sources:
- resource: obsidience/harness/knowledge/okf.py
- resource: DESIGN.md
---

# Golden ontology

Obsidience classifies an object by what it does ...
```

A Tool and its one Skill:

```markdown
---
type: tool
title: vault.validate
description: Run deterministic validation of Article formats and load-bearing references.
obsidience:
  binding: capability:vault.validate
  source: obsidience/harness/capabilities/vault/validate.py
---
```

```markdown
---
type: skill
title: Using vault.validate
description: Use validation for structural integrity.
obsidience:
  tool: '[[Tools/vault.validate]]'
---
```

A Task, its Runbook and its Agent (abridged):

```markdown
---
type: task
title: Ingest
obsidience:
  assignee: '[[Agents/Alexandria/Alexandria]]'
  runbook: '[[Runbooks/ingest-sources]]'
  reasoning_effort: medium
  triggers:
  - source.inbox
---
```

```markdown
---
type: runbook
title: Ingest procedure
obsidience:
  task: '[[Tasks/ingest]]'
  for_agent: '[[Agents/Alexandria/Alexandria]]'
  skills:
  - '[[Skills/source.read]]'
  - '[[Skills/vault.propose]]'
---
```

```markdown
---
type: agent
title: Alexandria
obsidience:
  role: curator
  tasks:
  - '[[Tasks/ingest]]'
  knowledge:
  - '[[Projects/Projects]]'
---
```

## Links

Body links are ordinary Markdown links to exact Article files. The
bundle-relative form, starting with `/`, is recommended because it survives
moving the linking Article:

```markdown
See the [Golden ontology](/Architecture/Harness/action-ontology.md).
See the [neighbouring Article](./other.md).
```

Links that point outside the Vault, images, code examples and web URLs are not
graph edges. A link to an Article that does not exist yet is allowed. Obsidian-style
`[[wikilinks]]` in a body are not OKF links: the Harness rewrites them to
bundle-relative Markdown links whenever it writes an Article, and
`vault.validate` lists any that remain as advisories.

## Sources

`sources` records what an Article was derived from. Each entry needs a
`resource`; `id`, `title`, `author`, `usage_count` and `last_modified` are
optional. Obsidience writes three kinds of resource:

- a web URL;
- `source://<uuid>`, a citation of immutable evidence in the Source store;
- a path without a scheme, which names a file **in the Obsidience checkout**
  (for example `obsidience/harness/knowledge/okf.py`). This is an Obsidience
  convention: such files sit outside the Vault bundle, so other OKF readers see
  an unresolvable path, which the format tolerates.

To attribute one claim, give the entry an `id` and cite it with a footnote whose
label is that `id`:

```markdown
---
type: knowledge
title: Example
sources:
- id: design
  resource: DESIGN.md
---

Parent Articles use their folder's name.[^design]

[^design]: Obsidience design notes
```

Write the footnote text as a title, not a bare file name: CommonMark reads
`[^design]: DESIGN.md` as a link definition rather than a footnote.

Sources are documentary provenance. They never bind code: a Tool's executable
entry point is the singular `obsidience.source`, which must match the
registered Capability exactly.

## Reserved documents

OKF reserves `index.md` (a directory listing) and `log.md` (an update history)
at every level. In the Vault they are never Articles: the Harness never reads
them as Articles, refuses to write an Article under those names (in any letter
case), and leaves them out of the graph. If you add one by hand, it must follow
OKF v0.3: a bundle-root `index.md` may carry `okf_version`, `title`,
`description` and `license` (plus extension keys, never `type`), subdirectory
`index.md` and `log.md` carry no frontmatter, and `log.md` groups entries under
`## YYYY-MM-DD` headings. `vault.validate` checks both.

## Validation

`vault.validate` checks the Vault in this order:

1. **OKF conformance** of every document (errors fail validation): parseable
   frontmatter and reserved-document structure. Under OKF v0.3, plain Markdown
   files without YAML frontmatter or without a non-empty `type` produce
   conformance `warning` findings (consumers skip them without marking the
   bundle non-conformant).
2. **Article profile** of every Article (errors fail validation): strict
   admission requiring YAML frontmatter, one of the six types, valid field
   shapes, namespace placement, Task-ledger separation and exact references.
3. **Load-bearing edges**: every `runbook`, `skills`, `tool`, `subtasks` and
   similar edge resolves to the right type, with one Skill per Tool.

OKF *SHOULD* guidance that a document departs from (a plain Markdown file
lacking frontmatter or `type`, a non-actor `generated.by`, a malformed
timestamp, `superseded_by` without `status: deprecated`, a body wikilink, a
footnote without a matching source) is listed on one advisory line and does not
fail OKF conformance; Article admission still enforces the strict Obsidience
profile.

To check any directory as an OKF bundle, including a hand-authored one, call
the conformance checker directly:

```python
from pathlib import Path
from obsidience.harness.knowledge import okf

for finding in okf.check_bundle(Path("obsidience/defaults/vault")):
    print(finding.level, finding.rule, finding.path, finding.message)
```

`error` breaks OKF conformance, `warning` departs from SHOULD guidance, and
`info` is a condition readers must tolerate, such as a not-yet-written link
target or a checkout-relative source. The starter Vault (164 Articles) has no
errors or warnings; its infos are the checkout-relative sources and the absent
`okf_version` declaration.

## Proposals, targeted edits and group Review

Agents stage Article changes through `vault.propose` (or `POST /api/proposals`
for external agents, which records accurate caller provenance: `antigravity`,
`claude-code`, `codex` or `external`):

- **Safe OKF v0.3 documentary metadata.** Proposals may set safe documentary
  fields—`tags`, `context_role`, `review_due`, `stale_after`, `superseded_by`
  and `verified`—without widening authority; Auto-curate admits the safe
  documentary subset (`description`, `tags`, `context_role`, `stale_after`,
  `review_due`). `verified` remains advisory documentary metadata, never Review
  approval.
- **Targeted edits and 3-way rebase.** `vault.propose` with `action: update`
  accepts targeted `edits: [{"find", "replace"}]` (mutually exclusive with full
  `body`). If the accepted Article changes in a non-overlapping section before
  approval, `review.py` transparently rebases the targeted edits onto the
  current accepted text while failing closed on any overlapping conflict.
- **Atomic group Review.** Related proposals (such as a canonical update,
  inbound link redirects and dependent archive) can be approved atomically via
  `POST /api/reviews/approve-group` (`approve_review_group()` and
  `INDEX.record_review_decisions()`).

## Writing an Article by hand

1. Pick the type from what the object does, then the folder: `Tools/`,
   `Skills/`, `Tasks/`, `Runbooks/`, `Agents/<Name>/` or a Knowledge folder.
   Never name the file `index.md` or `log.md`.
2. Start the file with `---`, the frontmatter, and a closing `---`. Write `type`
   and `title`; add a one-sentence `description`.
3. Put OKF fields at the root and application fields under `obsidience`. Leave
   out Task status and other runtime state.
4. Write timestamps with an offset and actors as `human:<you>`.
5. Link other Articles with Markdown links such as
   `[Ingest](/Tasks/ingest.md)`, and record provenance in `sources`.
6. Run `vault.validate` and fix every error. Reconcile advisories when you can.

When the Harness rewrites an Article it serializes
the frontmatter in its canonical YAML style (keys in order, long strings
folded); values, the body and its line endings are kept exactly.

## Where Obsidience departs from OKF

- `okf.trust_tier()` computes OKF v0.3's advisory trust tier from current
  `verified` events, but Obsidience never uses `trust_tier()` or `verified` as
  Review approval or access control. Review owns acceptance.
- Unknown `type` values and plain Markdown files without frontmatter or `type`
  are tolerated by OKF v0.3 readers, but Obsidience's Vault profile admits only
  the six Article types.
- Checkout-relative `sources` resources, as described above.
- Typed relationships live in the `obsidience` namespace; body links stay
  untyped as in OKF.
- The Vault does not declare `okf_version` in a root `index.md`.
