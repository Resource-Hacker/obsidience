# Harness

The Harness is Obsidience's Python runtime in `obsidience/harness/`. One API
lifetime owns the executor, scheduler, accepted-knowledge index, model runtime,
conversation lane and speech connection. These are subsystems of one Harness,
not independent Agents or Modules. The Harness owns conversation, knowledge,
model resources, capability validation, Review and execution receipts.

## Package map

Packages stay shallow: one level of subsystems, explicit imports and
`capabilities/` mirroring Tool ids.

| Package | Owns |
| --- | --- |
| `interfaces/api/`, `interfaces/cli/` | The FastAPI app (one router per resource in `routes/`) and the `obsidience` CLI |
| `conversation/` | The Executive conversation owner, context projection and selection |
| `execution/` | Executor, scheduler, capability core, completion authority, ledger, trace, activity, speech admission and the ADK loop (`execution/adk/`) |
| `capabilities/` | One Capability per Tool, plus the static registry |
| `knowledge/` | Vault parsing and writing, retrieval index, scope, Review, Source, intake, maintenance and System inventory |
| `memory/` | The Hindsight port |
| `models/` | Model catalog, leases, residency, benchmarks and the model client |
| `realtime/` | The speech connection, devices, camera and the speech worker (`realtime/speech/`) |
| `graphs/` | Activity and refresh for the Memory and Code views |
| `shell_port/` | The Harness side of the Shell Scene and command boundary |
| `web/`, `media/`, `tv/`, `host/` | Web lookup, media and TV clients, host inventory |

## The Executive loop

Chat and final speech enter the Executive's one
[Google ADK](../../integrations/google-adk.md) conversation. The model route is
a thin ADK model that streams from the local
[llama.cpp](../../integrations/llama-cpp.md) server (`adk_model_client =
"local"`); ADK's official LiteLLM route is the rollback.

- **One session per conversation** in `state/adk-sessions.sqlite3`; only New
  Conversation rotates it. Speech lifetime is not conversation lifetime. The
  user turn is stored before execution; an assistant turn only for a current,
  completed, nonempty reply. `sessions.refresh()` caches reads by file stat and
  write generation.
- **Window, not compaction.** Each conversation keeps its own window anchor that
  moves only at idle edges, with unanchored sessions bounded at 200 events
  ([Memory](../../memory.md#flow)).
- **Compacted prompt and KV stability.** The Executive system prompt and all 27
  Tool schemas are compacted (~45% token reduction, ~15.4K → ~8.5K Gemma 4
  tokens) with zero dynamic per-turn tool filtering so the KV prefix cache stays
  warm, paired with small-model alias normalization and structured argument
  diagnostics. Specialist Tasks keep Turn-0 tool JSON schemas stable across
  steps 1+ (gating schema tightening to the final step or post-strike while
  Python admission checks enforce every constraint on each call).
- **Finite lanes.** A zero-LLM HassIL grammar lane executes complete simple
  commands — lights (power, brightness percentages, dim/brighten, color presets),
  TV (power, playback, volume level/step, mute/unmute), media pause/stop and
  local time — as one exact dispatch with no model call. A one-token scorer can
  choose among schema-valid proposals for a few registered operations;
  everything else uses native generation. These are provider modes, never a
  router.
- **Hybrid retrieval and authoring checks.** Interactive retrieval applies the
  dense-similarity floor (`>= 0.75`) to dense hits only, preserving exact BM25
  lexical hits and lexical-only fallback when embeddings degrade; passage
  extraction (`hit_passage()`) runs lazily on final top-K refs. The executor
  warns when an Agent Article places `##` sections outside `## Runtime` or
  `## Reference`.
- **Interpretation rules.** Health questions use `harness.status`; visible
  content needs fresh `computer.observe`; physical surroundings need fresh
  camera evidence. Quoted examples, hypotheticals and bare application names
  authorize nothing; an unclear target gets one concise clarification.
- **Lookup.** Missing public facts are looked up in the conversation with
  `web.search` (leads) and `web.fetch` (evidence). Explicit research is
  delegated to Darwin as a bounded Question or Learn.
- **Completion checks.** Claims of opening, unlocking or pausing need this
  Run's matching verified receipt; ungrounded claims return to the loop.

Specialist Tasks run on the same loop and capability core; background scheduler
ticks (20 s) and post-turn `INDEX.sync()` run off the event loop, with batched
`INDEX.all_task_runtime()` reads and cached tool-article hashes. See
[Tasks](../../articles/tasks.md#how-tasks-run).

## Context accounting

Before every inference the actual templated request (with images) is counted.
The model server must acknowledge the exact input ceiling for every step, or
the adapter fails closed. Under pressure only older pageable read bodies with
exact reread paths may be projected; the packet, Objective, receipts and latest
observation stay complete. Streams require a finish state and are never
reconnected or replayed. Reasoning stays private.

## Models and hardware residency

- Hardware is a set of independent component slots coordinated by a
  writer-preferring `_ResidencyRWLock`, per-lane `lane_lock()` held only across
  HTTP SSE generation (released across Tool I/O) and a 3 s cached `_probe()`.
  Persisted owner selections beat code fallbacks. A Task's model lease
  displaces only overlapping components and restores the saved selection
  afterwards. When `voice_staged_reasoning = true`, a third warm slot
  (`EXECUTIVE_THINK_LANE`) runs staged Phase 2 reasoning without evicting
  `TASK_LANE`.
- Models are never substituted, and context, precision or resources are never
  reduced to make one fit; layers do not spill to CPU unless an owner-approved
  profile allows it.
- `model.added` activates Heimdall's Model Task: inspect, record the immutable
  source manifest, benchmark (same prompt, 256-token ceiling, one discarded
  warmup, three samples) and apply the smallest measured configuration change.
- **Settings → AI & Voice** owns residency and the microphone, speaker, camera
  and voice choices; hardware monitoring is read-only. Optional owner camera
  tracking (`realtime/owner_tracking.py`) uses `framestep=3` (5 fps preserving
  V4L2 PTS), 640×360 YuNet with ×2 scaling, static-scene 1 Hz motion
  throttling, face-absent ONNX person-detector gating, 1 Hz SFace
  re-verification and an event-driven parked motor loop (~41% → ~11% live CPU).

## In this section

- [Realtime voice](voice.md): the speech pipeline from wake word to speaker.
- [Progressive perception](progressive-perception.md): early visual answers, background
  replay preparation, and the boundary between staged images and native video.
- [Self-improvement](self-improvement.md): Heimdall's Audit and Harness2.

The authoritative statement of these rules is
[DESIGN.md](https://github.com/Resource-Hacker/obsidience/blob/main/DESIGN.md#execution).
