# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
While the major version is 0, any release may change interfaces.

Entries are grouped by Module (Harness, Shell, Media, Home), and Harness entries
by the concepts of the [Golden ontology](obsidience/defaults/vault/Architecture/Harness/action-ontology.md).

## [Unreleased]

## [0.3.0] - 2026-12-01

Single-shot cloud Knowledge synthesis via Google AI Ultra (`agy`), explicit
subagent delegation and self-healing repair, decoupled Hindsight curation with
high-proof observation promotion and hardened external turn bridges, upgraded
6-column BM25 + score-aware hybrid/graph/memory retrieval and semantic
maintenance, OKF v0.3 documentary metadata, targeted edits with 3-way rebase
and atomic group review, Harness2 holdout gating fixes, and Voice, Camera,
Lights, Media and TV reliability improvements.

### Added

#### Harness

- **Autonomous Knowledge engine and cloud synthesis (`knowledge/cloud_synthesis.py`).**
  Added single-shot, tool-less cloud Knowledge synthesis via `models/cloud.py`
  (`antigravity:gemini-4-neon`, 1M context, strict JSON schema, zero local GPU
  contention, dry-run validation before staging and fail-closed fallback to
  local Gemma) supporting `Tasks/curate` (`observations.memory.ready`),
  `Tasks/ingest`, `Tasks/improve`, `Tasks/merge` and `Tasks/link`. Extended
  cloud session model routing in `GET/PATCH /api/tasks` beyond `Tasks/audit` to
  all 8 cloud-capable Knowledge and Research Tasks (`Tasks/audit`,
  `Tasks/curate`, `Tasks/ingest`, `Tasks/improve`, `Tasks/merge`, `Tasks/link`,
  `Tasks/research/question` and `Tasks/research/learn`).
- **Subagent delegation and specialist queries.** Made delegatable specialist
  Tasks (`Tasks/research/{question,learn}`, `Tasks/{improve,link,merge,archive}`)
  explicitly discoverable to the Executive through a KV-cached
  `delegatable_tasks` catalog in `context_bindings.py`, updated `task.create`
  schema and `Executive.md`. Enabled specialist `Tasks/query` invocation via a
  validated optional `agent_ref` on `POST /api/tasks/{ref}/run`, synchronized
  `TASK_TRIGGERS`, and removed the broken `task.create` trigger from
  `Tasks/generate/runbook`.
- **OKF v0.3 documentary metadata, targeted edits and atomic group review.**
  Enabled safe OKF v0.3 documentary metadata (`tags`, `context_role`,
  `review_due`, `stale_after`, `superseded_by`, `verified`) in proposals and
  safe documentary fields in Auto-curate. Added targeted
  `edits: [{"find", "replace"}]` on `vault.propose` (`action: update`) with
  transparent non-overlapping 3-way rebase in `review.py` when an accepted
  Article changes in another section. Added atomic batch review approval
  (`POST /api/reviews/approve-group` via `approve_review_group()` and
  `INDEX.record_review_decisions()`).
- **Deterministic high-proof observation promotion (`memory/hindsight.py`).**
  Added deterministic, zero-LLM promotion of newly accumulated high-proof
  consolidated observations (`proof_count >= 3`, 6-hour cadence) into
  `observations.memory.ready` Curate handoffs, always routed through owner
  Review.
- **External turn-bridge retry spools and proposal provenance.** Hardened
  Antigravity, Codex and Claude Code completed-turn bridges with owner-only
  (`0o600`) local retry spools, and added accurate caller provenance
  (`antigravity`, `claude-code`, `codex`) on `POST /api/proposals`.

### Changed

#### Harness

- **Indexing and hybrid, graph and memory retrieval.** Upgraded `notes_fts` to
  6-column weighted BM25 (`ref UNINDEXED`, plus weighted `title`, `tags`,
  `description`, `ref_text`, `body`) with stopword stripping, AND-then-OR
  fallback and automatic in-place migration. Added Markdown heading breadcrumbs
  (`[Title > H2 > H3]`) to continuation chunks, score-aware hybrid fusion with
  bounded `context_role`, `verified`, inbound-centrality and recency priors,
  semantic chunk passage recovery, bidirectional similarity-ranked 1-hop graph
  expansion, Vault contextual follow-up expansion and Vault↔Hindsight memory
  deduplication. Upgraded `GET /api/search` with `kind`, `current_only`,
  `limit`, `include_memory` and relevance scores.
- **Semantic maintenance and indexing concurrency.** Upgraded `vault.maintenance`
  to EmbeddingGemma 2 matrix cosine (`mat @ mat.T`) for semantic duplicates and
  missing links, plus `source_drift`, `orphan_knowledge`, `placeholder_slug`,
  `missing_index` (`>= 1` child) and guardian-only `tool_description_drift`.
  Eliminated manual hex-hash transcription in `Curate -> task.create`:
  `vault.maintenance` now emits a 1-based `candidate_index`, and `task.create`
  resolves `candidate_index` or unique hex prefixes directly from the controller
  snapshot. Added an indexed `maintenance_dispositions` table (replacing full
  30 MB `runs` JSON scans), lifted the 500-row cap in `source.list_sources()`,
  locked `source_evidence` reads and released `NOTE_WRITE_LOCK` across
  `git_commit()` and HTTP embedding requests.
- **Hindsight mental-model curation and owner preferences.** Decoupled
  Hindsight mental-model polling and `observations.memory.ready` Curate handoffs
  from `memory_summary = false`, restoring the documented contract in
  `obsidience/harness/memory/README.md`. Made `_curation_busy()`
  per-mental-model with a bounded cap of 3 outstanding memory handoffs so one
  pending model cannot block others. Allowed Alexandria to check out
  `Agents/Executive/Preferences/` and stage strictly owner-reviewed preference
  proposals from Hindsight's `owner-preferences` mental model while keeping
  executable `Agents/*` definitions strictly blocked.
- **Instruction improvement (Harness2).** Added `min_controls = 2` for rare
  specialist Tasks (`Tasks/merge`, `Tasks/improve`, `Tasks/archive`,
  `Tasks/link`) in `incidents.py`, and scoped case invalidation in
  `admission.py` to subject-relevant implementation files and dependency
  Articles instead of unrelated files or Tool/Skill Articles.

### Fixed

#### Harness

- **Cloud CLI parsing (`models/cloud.py`).** Fixed `agy 1.5.21` `stream-json`
  `step_update` parsing so tool-call rejection remains strictly fail-closed.
- **Self-healing repair and scheduling (`execution/repair.py`, `scheduler.py`,
  `routes/tasks.py`).** Recognized cleanly rejected `vault.propose` calls (zero
  staging files written) as uncommitted effects in `repair.py` and
  `scheduler.py`, automatically resolving the 40-day `Tasks/link` deadlock.
  Fixed cron scheduling in `scheduler.py` and `routes/tasks.py` to evaluate in
  the local timezone instead of UTC.
- **Instruction improvement holdout gating (`execution/optimization/scenario.py`).**
  Switched holdout control gating to relative non-regression plus a
  healthy-control floor (baseline-healthy controls `>= 0.80` must stay
  `>= max(0.75, baseline - 0.05)` and overall holdout mean must not drop below
  `min(0.75, baseline)`), so broken-at-baseline hidden controls no longer make
  valid fixes unpassable.
- **External turn bridges and Knowledge validation.** Fixed Claude Code's
  `missing_prompt_id` fallback from the transcript tail, fixed Codex's
  empty-turn guard, and fixed dead validation indentation in `format.py`.
- **Voice, session refresh and camera guard.** Fixed the `sessions.refresh()`
  TOCTOU view-cache race on concurrent window rebases, added graceful
  `SpeechPreparationError` fallback in `adk/plugin.py`, fixed the Executive
  camera refusal guard (`_camera_inability_error`), and improved voice-switch
  ASR alias handling.

#### Shell

- **Application recognition (`computer/applications.py`).** Fixed Edge YouTube
  PWA class (`msedge-www.youtube.com__watch-default`) recognition.

#### Media and Home

- **TV and lights reliability.** Fixed TV power-on default view, 550 ms Snapcast
  voice sync and fast-turn `accepted` cue preemption, plus the WiZ 2200K warm
  light preset and HassIL `warm` reflex recognition.

## [0.2.0] - 2026-11-30

Local inference rebase onto `llama.cpp v1.1.0` (`b12774`), Open Knowledge Format
v0.3 migration, Harness2 and Antigravity (`agy`) integration, Harness concurrency
and prompt/KV-cache efficiency improvements, full-detail VLM transport, lower-CPU
owner tracking, progressive voice replay, and Media/Home boundary refinements.

### Added

#### Harness

- **Local inference (`llama.cpp v1.1.0` / `b12774`).** Rebased the Executive
  `llama.cpp` server build from `b11509` onto upstream `v1.1.0` (`b12774`, commit
  `1715275`), bringing upstream Gemma 4 vision MMA72 attention, tanh-GELU
  activation, `PAD_NONE` reference resize and masked NextN, with a tracked
  5-patch series in `obsidience/scripts/patches/llama-cpp-v1.1.0/`:
  - `0001`: exact `input_token_limit` admission guard with
    `X-LLAMA-Input-Tokens` response headers, Gemma 4 Tool-argument grammar
    primitive/enum/const constraints, `LLAMA_SWA_SLACK`, BPE word cache,
    2-render generation prompt and `/slots` `n_cached_tokens`.
  - `0002`: tensor-parallel and MTP patches (even 32-wide FFN split for Gemma 4's
    704-wide experts, vocab-split tied head, mirrored MTP assistant head with
    `LLAMA_MTP_HEAD_SPLIT`, internal AllReduce pool depth 8, `hybrid` AR mode,
    `LLAMA_TP_PRESELECT_K=64`, merged FFN AR for `ub <= 64`, per-backend static
    KV views, 600 s idle CUDA graphs and `LLAMA_STATE_THREADS` parallel state IO).
  - `0003`: SWA checkpoint recycling (skip `n-4` prompt-end checkpoint, recycle
    up to 4 buffers) and `cudaHostRegister` pinned SWA checkpoint host buffers
    (`LLAMA_CKPT_NO_PIN=1` toggle), cutting 200 MiB checkpoint save/restore from
    41.8–80.2 ms to 16.7–17.5 ms (2.5–4.5× faster).
  - `0004`: split-phase async `cur_mlp` AllReduce overlapped behind `cur_moe`
    compute on the copy-engine stream during prefill (`ub > 64`,
    `GGML_CUDA_AR_ASYNC_OVERLAP=1`, bit-identical, +3.2–3.5% prefill) plus
    env-gated 128-element block-scaled FP8 E4M3 wire compression
    (`GGML_CUDA_AR_FP8=1`) for large F32 copy-engine AllReduces (`ne >= 32768`;
    decode stays unquantized).
  - `0005`: `KV_min` leading-masked-tile skip in CUDA FlashAttention
    (`fattn-vec`, `fattn-tile`, `fattn-mma-f16`, `GGML_CUDA_FA_NO_KV_MIN=1`
    toggle) skipping leading `-inf` SWA cells during decode and verification.
  - Measured on dual RTX 4000 Ada GPUs (3 slots, `UDmerge-Q4_K_XXL` +
    `mmproj-F16` + `MTP2`): cold 8.2K Executive prefill rose from 3,134.5 to
    4,385.9 tok/s (+39.9%, 2,610 → 1,865 ms), 13.4K prefill from 3,343.5 to
    4,461.3 tok/s (+33.4%, 4,011 → 3,006 ms), and warm decode from 170.1 to
    186.7 tok/s at 8.2K (`13.67 → 12.77 ms/step`) and 209.0 to 216.9 tok/s at
    13.4K (`13.22 → 12.73 ms/step`), with top-5 logprob KLD `0.000217`, 12K PPL
    `116.63` vs `117.19`, and bit-identical Vision OCR (`318.5 → 276.9 ms`).
    `scripts/embed.sh` stays on `b11509` (`llama_cpp_executive_admission`).
- **Instruction improvement (`antigravity:*` cloud proposer).** Added the
  `antigravity` cloud provider in `models/cloud.py` through the unmodified
  signed-in Antigravity CLI (`agy`) using headless `stream-json` with
  `--json-schema`, `--disable-slash-commands`, deny-all tool settings,
  `OBSIDIENCE_SKIP_TURN_BRIDGE=1` (preventing turn-handoff recursion) and
  fail-closed rejection of any tool step; exposes `antigravity:default` and
  discovered models (such as `antigravity:gemini-4-neon`) alongside `codex:*`
  and `claude:*` for Audit proposer sessions.
- **Voice and progressive perception.** Progressive voice replay (`computer.replay`
  and regional `computer.observe` OCR): an endpoint snapshot arrives before
  background history preparation, followed by a temporal overview and selected
  detailed frames from the same frozen window. Shared continuation ownership,
  exact sentence filtering, cancellation and cleanup stay in the existing Agent
  loop. Added optional two-phase staged voice reasoning
  (`voice_staged_reasoning = true`) leasing a dedicated 3rd warm slot
  (`EXECUTIVE_THINK_LANE`, alongside `executive` and `task`) with full Phase 2
  usage telemetry (`body_lane`, `body_reasoning_tokens`, prompt/cached tokens).
- **Voice reflexes.** Expanded zero-LLM HassIL reflexes for lights (brightness
  percentages, dim/brighten, color presets) and TV playback and audio controls.
- **Code graph and turn intake.** Extended `graphs/agent_activity.py` and
  `POST /api/turns/complete` to ingest public Antigravity (`agy`) tool receipts
  and completed-turn handoffs alongside Codex and Claude Code.
- **Agent validation.** Added an orphan-section warning in `execution/executor.py`
  when an Agent Article places `##` sections outside `## Runtime` / `## Reference`.

#### Hardware

- Added hardware inspection and bounded UVC camera recovery tooling.

### Changed

#### Harness

- **Open Knowledge Format (OKF v0.3).** Migrated from the deprecated
  `GoogleCloudPlatform/open-knowledge-format` (OKF 0.2) repository to
  `open-knowledge-format/open-knowledge-format` (OKF 0.3, revision
  `527e81aff559`). Added standard root `superseded_by`, bundle-root `index.md`
  metadata (`title`, `description`, `license`, `okf_version`), current-event
  `trust_tier()`, RFC 3339 date-only timestamps, general `<scheme>:<id>` actors
  and plain-Markdown skip warnings while keeping Obsidience Article admission
  strict.
- **Instruction improvement (Harness2).** Removed the `keep_base` schema trap
  (`edits: []` keeps base), injected failing-boundary diagnostics
  (`allowed_tools`, narrowed boundary, failing call, prior steps, editable scope)
  into proposal sessions, updated the acceptance gate (`TRAIN_MARGIN = 2`,
  `TRAIN_PASS_FLOOR = 0.80`, zero per-case control regression, strict net gain,
  `UNIT_TEXT_LIMIT = 12_000`) and decoupled `experience.py` lesson scope keys to
  `(target_ref, failure_category, evaluator_major)`.
- **Concurrency, slots and caching.** Replaced the coarse global runtime lock
  with a writer-preferring `_ResidencyRWLock`, per-lane `lane_lock()` held only
  across HTTP SSE generation (released during Tool I/O) and a 3 s cached
  `_probe()`. Leased independent warm slots for Executive conversation, optional
  staged Phase 2 reasoning and background Tasks with prompt-cache preservation
  across restarts. Stopped mutating Turn-0 specialist Task tool JSON schemas on
  steps 1+ (gating tightening to the final step or post-strike while Python
  admission enforces constraints on every call). Added per-conversation ADK
  window anchors and a bounded 200-event unanchored window, stat/write-gen cached
  `sessions.refresh()`, thread-offloaded 20 s scheduler tick and post-turn
  `INDEX.sync()`, batched `INDEX.all_task_runtime()`, cached tool-article hashes
  and `PreparedSpeechTurn.activation` reuse.
- **Executive prompt and Tool schemas.** Compacted the Executive system prompt
  and all 27 Tool schemas (~45% token reduction, ~15.4K → ~8.5K Gemma 4 tokens)
  with zero dynamic per-turn tool filtering (preserving KV prefix cache), paired
  with small-model alias normalization and structured argument diagnostics.
- **Vision and owner tracking.** Preserved full 1,120 Gemma 4 image tokens
  (`2,580,480` px) in JPEG q92 (`subsampling=0`) with single base64 encoding
  for VLM transport (`computer.observe`, `camera.observe`) while retaining
  lossless PNG for OCR and `computer.replay`. Reduced owner-tracking live CPU
  (~41% → ~11%) with `framestep=3` (5 fps preserving V4L2 PTS), 640×360 YuNet
  with ×2 scaling, static-scene 1 Hz motion throttling, face-absent ONNX
  person-detector gating, 1 Hz SFace re-verification and an event-driven parked
  motor loop.
- **Memory (Hindsight).** Made the second automatic recall query conditional on
  short, anaphoric or recent follow-up turns, skipped background mental-model
  and recall-digest loops when `memory_summary = false`, and switched bank
  `refresh()` to incremental `updated_at` watermark deltas.
- **Voice and speech synthesis.** Improved speech admission, wake handling and
  evidence requirements for action and playback claims; added
  `_PrioritySynthesisLock` prioritizing desktop Executive speech.
- **Code graph and dependencies.** Updated pinned `codebase-memory-mcp` from
  `0.10.8` to `0.12.1` and `watchdog` to `7.1.1`.
- **Starter Vault.** Tuned starter Task `reasoning_effort` defaults to balanced
  `medium` (routine maintenance, query, ingest, repair) and `high` (audit,
  improve, generate, research) levels while keeping `model: auto`.

#### Shell

- Added native GameMode observation for Steam and configured Battle.net
  installations, optional workstation CPU policies and display game placement.

#### Media and Home

- Follow connected viewing clients and resolve desktop mirrors by Surface.
- Expanded the Media module reference and delineated Home for lights and physical
  TV control. Media consumes the TV as an optional device; existing paths, unit
  names and the composed `tv.control` interface remain unchanged.

### Fixed

- **Harness (Retrieval).** Scoped the hybrid retrieval dense-similarity floor
  (`>= 0.75`) to dense hits only, preserving exact BM25 lexical hits and
  lexical-only fallback when embeddings degrade, and made `hit_passage()` lazy
  on the final top-K refs.
- **Harness (Code activity and intake).** Bound Code activity to exact project
  selectors so sibling and nested publication checkouts cannot impersonate the
  active project. Included Media and Home implementation files in Source and
  code-change notifications.
- **Harness (Conversation).** Removed obsolete external-session imports from
  public conversation context and recall after the excluded bot integration was
  removed.
- **Demo.** Restored the Code graph's project and folder hierarchy after
  filtering excluded source paths, preserved connected tour targets, linked
  folders to GitHub directories and exposed a back control when inspecting a
  file.

### Removed

- Discord bot services, personas, speech and game integrations, graph presentation,
  starter Articles, and deployment tooling from the public distribution. The
  interactive demo and dependency update configuration follow the same scope.

## [0.1.0] - 2026-10-20

The first public release of Obsidience, a graph-native, local-first agent
harness and Linux desktop shell. Everything below is new in this release.

### Added

#### Harness

- **Agents.** The Executive Agent runs typed chat and final speech transcripts
  through one Google ADK model/Tool loop. Its identity Article owns its standing
  instructions and its direct Skill catalog; there is no router and no
  preliminary model call. Three specialist Agents share the same loop: Darwin
  researches and hands off cited Sources, Alexandria curates and links
  Articles, and Heimdall checks evidence, performs receipt-safe recovery and
  onboards new models (inspect, source, benchmark, configure). The Executive
  runs on a local llama.cpp model (Gemma 4 26B-A4B in the reference setup)
  with recorded patches for exact input admission and Tool-argument grammar,
  MTP drafting, and a warm model slot saved and restored across restarts.
- **Tasks and Runbooks.** Independently queueable specialist work activates
  Task → Runbook → Skill → Tool from exact accepted graph edges. A scheduler
  and execution ledger record activations, runs and Tool receipts, support
  cancellation and recovery, verify completion, and never replay an uncertain
  effect. The starter library includes Archive, Audit, Curate, Generate,
  Improve, Ingest, Link, Merge, Query, Repair and Research Tasks with their
  Runbooks.
- **Skills, Tools and Capabilities.** Each Tool is a code-owned Capability
  contract under `obsidience/harness/capabilities/`, advertised to the model as
  a native function declaration, with one Tool Article and exactly one paired
  Skill. The capability core keeps argument validation, exact target binding,
  observation leases, model leases and receipts. Tools cover the Vault (list,
  search, read, propose, validate, maintenance), Sources and web research,
  memory recall and retention, Tasks, computer observation and input, window
  placement, a rolling screen replay, the camera, application launch, Media,
  the TV, models and the Harness itself.
- **Knowledge and Review.** Knowledge follows the LLM-wiki pattern: immutable
  Sources and an agent-maintained wiki of Open Knowledge Format Markdown
  Articles, every one a node of one graph. Agents stage proposals; accepted
  changes land through owner Review and a local Vault Git audit trail with no
  remote, then flow into retrieval and the graph. Activation builds the
  smallest complete context packet with explicit context accounting. A
  reviewed starter Vault ships in `obsidience/defaults/vault/`, and
  `obsidience init` installs it without ever overwriting an existing Vault.
  Open Knowledge Format is its own module (`knowledge/okf.py`: codec, reserved
  documents, links and a spec conformance check) under the Obsidience Article
  profile; every reader goes through it and the Vault validator checks the spec
  before the profile.
- **Memory.** Optional per-Agent Hindsight banks hold facts, experiences and
  consolidated observations with their original dates, kept separate from
  accepted Knowledge. Recall is bounded and starts at admission. The
  Executive's mental models feed at most three Curate recommendations at a
  time into owner Review. Hindsight 0.10.3 runs with recorded patches. Background memory work runs in
  upstream's dedicated worker process, so the request-only API that serves
  recall is never stalled by retain or consolidation.
- **Instruction improvement.** Heimdall's Audit improves Agent and Runbook
  instructions from captured failures with Google Research Harness2's
  Propose–Probe–Compose search and AutoSaddler V2 candidates, lineage and
  rollback. Trials run in isolated ADK sessions and dispatch no effects; a
  candidate is published only through Review after repeated baseline and
  control comparisons. Failed or refused Executive turns are captured too (the
  Executive's Runtime section is the editable unit), a stale or unreproduced
  case settles instead of blocking the queue, an interrupted Audit resumes its
  saved job, and Audit's proposal sessions may run on a cloud model through the
  official Codex or Claude Code CLI while trials keep the local model.
- **Voice.** Realtime speech on Pipecat's local transport: a CPU wake-word
  spotter with a ready chirp, NVIDIA NeMo Nemotron streaming recognition with
  early finals and a silence gate, and end-of-turn detection from Silero VAD
  and Smart Turn plus the Executive's own semantic verdict. That verdict is
  speculated at pauses together with the first response and memory recall, so
  answers start before the speaker finishes. Pocket TTS speaks sentence by
  sentence from the reply's control line, Markdown is spoken as prose, and
  talking over a reply ducks it. The speech stream stays fed between
  sounds so chirps and replies start without a dropout, a reply that ends in a
  question reopens the microphone for the answer, Pocket TTS can run with
  dynamic int8 weights, and the completion check rejects replies that only
  promise or decline to look instead of using the Tool.
- **Runtime.** A loopback API (port 8765) that admits only local clients, the
  `obsidience` CLI (`init`, `status`, `serve`, `index`), model catalog and
  hardware residency leases, and a deploy script that restarts only changed
  owners at an idle moment, verifies them and rolls back on failure.

#### Shell

- **Action Trace.** Each run reads in the ontology's terms (a conversation
  turn is not a Task); a Hindsight recall opens into memory cards with type,
  age, recorded date and timing, and the Code graph shows each coding-agent
  lookup as a card with its matched symbols.

- **Desktop shell.** Hyprland owns composition, focus, clipboard and window
  movement; one Quickshell host serves the native panes (Chat, Library, Tasks,
  Reviews, Reader, Knowledge, Graph, Source, Models, Hardware, Camera,
  Settings, Media, Applications, Terminal and more) across Surfaces on several
  monitors. Includes a patched `hyprland-obsidience` package recipe,
  xdg-desktop-portal-hyprland capture fixes, a secure session locker on
  ext-session-lock with PAM, the Obsidian Gold theme, a snipping tool and an
  optional agent canvas tab for a separately installed nodeterm.
- **Graph UI.** A React/Three.js bundle rendered in a QtWebEngine stage. The
  knowledge graph shows the Executive at the center with subjects and Articles
  in craters on layered glass shells and the specialist Agents orbiting as
  satellites. Thinking turns light exactly the Articles in the supplied
  context; a Memory view draws each Agent's Hindsight bank as a timeline tube
  and lights exactly the recalled memories; a Code view lays out a repository
  indexed by codebase-memory-mcp, with a Follow mode for saved files.
- **Edge Cast.** A browser extension and native messaging host that cast the
  YouTube video in Edge to the TV with one button.

#### Media

- An independent media catalogue built on Jellyfin, which owns delivery and
  per-user resume. Obsidience adds discovery, explicit acquisition through
  optional provider services, a native Media pane and the `media.library`,
  `media.acquire` and `media.pause` Tools. Media bytes never pass through the
  model or the Harness.

#### TV

- A PC-hosted television session: a headless sway compositor streamed by
  Sunshine to Moonlight on a Fire TV, an mpv player with a live-channel tuner,
  1080p on the integrated GPU by default and a 4K mode, and a separate Android
  TV instance in its own container. The Executive's spoken replies also play
  on the TV through Snapcast. A Fire TV agent and the remote control the
  session, and the Executive drives it through the `tv.control` Tool.

#### Other integrations

- An optional Matter lights controller with music visualization.

#### Project

- Apache-2.0 license and NOTICE; contributing, code of conduct, security and
  support guides; issue forms, a pull request template, a proposed label set,
  Dependabot configuration and GitHub Actions build checks (UI typecheck and
  build, Python byte-compile, Ruff).
- A documentation site on GitHub Pages organised by the ontology (each
  Article type, each Module, each upstream integration), with the real graph
  UI as an interactive demo on Obsidience's own knowledge, code and history.

### Milestones before 0.1.0

- 2026-08-20: first graph-native Harness development build.
- 2026-08-28: the modular Quickshell host.
- 2026-09-13: published as `main` with the reusable starter Vault.
- 2026-10-09: Google ADK became the only Executive and specialist loop.
- 2026-10-12 to 2026-10-13: the PC-hosted TV and the Media catalogue.
- 2026-10-15: project reorganization by Module and ontology; the automated test
  suite was removed in favor of direct validation.
- 2026-10-18 to 2026-10-19: Harness2 instruction improvement and speculative
  speech admission.

[Unreleased]: https://github.com/Resource-Hacker/obsidience/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/Resource-Hacker/obsidience/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/Resource-Hacker/obsidience/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/Resource-Hacker/obsidience/releases/tag/v0.1.0
