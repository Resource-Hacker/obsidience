# Open Knowledge Format

Every Obsidience Article is one native
[Open Knowledge Format](https://github.com/open-knowledge-format/open-knowledge-format)
(OKF) Markdown file: YAML framing with a required `type`, common document fields
at the root, and Obsidience bindings, triggers and permission metadata under an
`obsidience` key. OKF supplies the portable document contract only, not an
agent runtime.

| | |
| --- | --- |
| Upstream | [open-knowledge-format/open-knowledge-format](https://github.com/open-knowledge-format/open-knowledge-format) |
| Pinned | OKF 0.3, revision `527e81aff559` |
| License | Apache-2.0 (notice in `LICENSES/OpenKnowledgeFormat-Apache-2.0.txt`) |
| What is adapted | The small YAML framing and timestamp-preserving loader from the reference codec, plus OKF v0.3 conformance rules (`superseded_by`, current-event trust tiers, bundle-root `index.md` metadata, plain-Markdown skip warnings) |
| What is not used | The reference agent runtime, its ADK or Gemini services, or a second knowledge store |
| Upstream checked 2026-11-30 | Updated from OKF 0.2 (`GoogleCloudPlatform/open-knowledge-format@ad30107c`) to OKF 0.3 (`open-knowledge-format/open-knowledge-format@527e81aff559`) |

```mermaid
flowchart LR
  file["Article file<br/>OKF Markdown"] --> loader["OKF loader and writer<br/>(Harness knowledge format)"]
  loader --> index["Knowledge index<br/>search, links, graph"]
  loader --> writer["Article writer<br/>Review, Vault audit history"]
  writer --> file
```

`harness/knowledge/okf.py` owns the portable OKF v0.3 codec and conformance checker,
while `harness/knowledge/format.py` layers the Obsidience Article profile on top.
Proposals (`vault.propose`) support safe OKF v0.3 documentary metadata (`tags`,
`context_role`, `review_due`, `stale_after`, `superseded_by`, `verified`, with
safe documentary fields also eligible in Auto-curate), targeted
`edits: [{"find", "replace"}]` updates with transparent non-overlapping 3-way
rebase in `review.py`, and atomic batch approval via
`POST /api/reviews/approve-group`. The [document format page](../ontology/okf.md)
describes the fields, types and link rules in full, and the lock file entry
`open_knowledge_format` records the pin.
