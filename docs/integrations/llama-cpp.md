# llama.cpp

All local inference runs on [llama.cpp](https://github.com/ggml-org/llama.cpp)'s
`llama-server`: the Executive model that every Agent shares, and the one
resident embedding model used by the Knowledge index and Hindsight.

| | |
| --- | --- |
| Upstream | [ggml-org/llama.cpp](https://github.com/ggml-org/llama.cpp) |
| Pinned | Executive (`scripts/llm.sh`): `v1.1.0` (`b12774`, revision `1715275`, 2026-11-30) with tracked 5-patch series; Embedding server (`scripts/embed.sh`): `b11509` (`1167d3f42c2b`, `llama_cpp_executive_admission`) |
| License | MIT |
| Companions | `llama-fit-params` from revision `b21e4de` for memory estimates; `nvidia-ml-py` 13.610.43 (BSD-3-Clause) for free-VRAM accounting; the EmbeddingGemma 2 text GGUF (Apache-2.0) |
| Upstream checked 2026-11-30 | Executive build rebased onto `v1.1.0` (`b12774`), which natively includes Gemma 4 vision MMA72 attention, tanh-GELU activation, `PAD_NONE` reference resize and masked NextN |

## Why llama.cpp

It serves quantized GGUF models on the workstation's own GPUs or CPU with an
OpenAI-compatible API, speculative decoding, several request slots, saved slot
state and an extensible server. Obsidience keeps the model local, measures
every change on the real hardware, and patches the server only where a
measured gap required it.

## The builds and patch series

| Build | Used by | Base & additions |
| --- | --- | --- |
| `llama_cpp_executive_admission` | Embedding service (`scripts/embed.sh`) | `b11509` + exact input-token admission (stays on `b11509`) |
| Executive `v1.1.0` (`b12774`) | Executive (`scripts/llm.sh`) | Upstream `v1.1.0` (`1715275`, including native Gemma 4 vision MMA72 attention, tanh-GELU, `PAD_NONE` reference resize and masked NextN) + tracked 5-patch series below |

The Executive patches are tracked in `obsidience/scripts/patches/llama-cpp-v1.1.0/`
(alongside `gemma4-template-linear-scans.patch` for the installed chat template):

| Patch | Owns |
| --- | --- |
| `0001` | Exact `input_token_limit` admission guard with `X-LLAMA-Input-Tokens` response headers, Gemma 4 Tool-argument grammar primitive/enum/const constraints, `LLAMA_SWA_SLACK`, BPE word cache, 2-render generation prompt and `/slots` `n_cached_tokens`. |
| `0002` | Tensor-parallel and MTP series: even 32-wide FFN split for Gemma 4's 704-wide experts, vocab-split tied head, mirrored MTP assistant head (`LLAMA_MTP_HEAD_SPLIT`), internal AllReduce pool depth 8 (`GGML_CUDA_ALLREDUCE=internal`), `hybrid` AR mode, `LLAMA_TP_PRESELECT_K=64`, merged FFN AR for `ub <= 64`, per-backend static KV views, 600 s idle CUDA graphs and `LLAMA_STATE_THREADS` parallel state IO. |
| `0003` | SWA checkpoint recycling (skip `n-4` prompt-end checkpoint, recycle up to 4 buffers) and `cudaHostRegister` pinned SWA checkpoint host buffers (`LLAMA_CKPT_NO_PIN=1` toggle), cutting 200 MiB checkpoint save/restore from 41.8–80.2 ms to 16.7–17.5 ms (2.5–4.5× faster). |
| `0004` | Split-phase async `cur_mlp` AllReduce overlapped behind `cur_moe` compute on the copy-engine stream during prefill (`ub > 64`, `GGML_CUDA_AR_ASYNC_OVERLAP=1`, bit-identical, +3.2–3.5% prefill) plus env-gated 128-element block-scaled FP8 E4M3 wire compression (`GGML_CUDA_AR_FP8=1`) for large F32 copy-engine AllReduces (`ne >= 32768`; decode stays unquantized). |
| `0005` | `KV_min` leading-masked-tile skip in CUDA FlashAttention (`fattn-vec`, `fattn-tile`, `fattn-mma-f16`, `GGML_CUDA_FA_NO_KV_MIN=1` toggle), skipping leading `-inf` SWA cells during decode and verification. |

## Measured performance

Measured on dual RTX 4000 Ada GPUs (3 warm slots, `UDmerge-Q4_K_XXL` +
`mmproj-F16` + `MTP2`) comparing the prior `b11509` build against `v1.1.0`
(`b12774`) with the 5-patch series:

| Workload | `b11509` | `v1.1.0` (`b12774`) | Change |
| --- | --- | --- | --- |
| Cold 8.2K Executive prefill | 3,134.5 tok/s (2,610 ms) | **4,385.9 tok/s (1,865 ms)** | +39.9% |
| Long 13.4K prefill | 3,343.5 tok/s (4,011 ms) | **4,461.3 tok/s (3,006 ms)** | +33.4% |
| Warm decode at 8.2K | 170.1 tok/s (13.67 ms/step) | **186.7 tok/s (12.77 ms/step)** | +9.8% |
| Warm decode at 13.4K | 209.0 tok/s (13.22 ms/step) | **216.9 tok/s (12.73 ms/step)** | +3.8% |
| SWA checkpoint save/restore (200 MiB) | 41.8–80.2 ms | **16.7–17.5 ms** | 2.5–4.5× faster |
| Vision OCR | 318.5 ms | **276.9 ms** | Bit-identical |

Parity against `b11509`: top-5 logprob KLD `0.000217`, 12K perplexity `116.63`
vs `117.19`, and bit-identical Vision OCR output.

## How the Executive server is used

```mermaid
flowchart LR
  hw["Hardware manager<br/>models/runtime.py<br/>(_ResidencyRWLock, lane_lock)"] -->|"writes launch profile:<br/>GPUs, context, split mode,<br/>MTP depth, slots"| profile[("state/model-launch<br/>launch profile")]
  profile --> launcher["scripts/llm.sh"]
  launcher --> server["llama-server (v1.1.0)<br/>Executive model"]
  subgraph Slots["Request slots"]
    s1["executive<br/>(Executive conversation)"]
    s2["executive_think<br/>(optional staged voice Phase 2)"]
    s3["task<br/>(Background Tasks and trials)"]
  end
  route["ADK model route<br/>execution/adk/model.py"] -->|"id_slot, exact<br/>input_token_limit"| server
  server --> Slots
  server -->|"acknowledged token count<br/>(response headers)"| route
  hw -->|"save / restore warm<br/>Executive slot"| server
```

- **Tensor split and AllReduce.** The launch profile chooses one GPU or an even
  split across the model GPUs, in llama.cpp's `layer` or `tensor` mode. Tensor
  mode uses the local patch series' internal AllReduce pool
  (`GGML_CUDA_ALLREDUCE=internal`), `hybrid` size-selected AR, async `cur_mlp`
  overlap behind `cur_moe` (`GGML_CUDA_AR_ASYNC_OVERLAP=1`), optional FP8 wire
  compression on large prefill F32 AllReduces (`GGML_CUDA_AR_FP8=1`),
  per-backend static KV views and `KV_min` FlashAttention tile skipping.
- **MTP drafting.** When the profile names a multi-token-prediction head, the
  server drafts that many tokens per step (`--spec-type draft-mtp`) and verifies
  them with the target model; outputs are identical to plain decoding.
- **Slots and concurrency.** The Harness pins lanes to dedicated warm slots
  (`id_slot`): `executive` for conversation, `task` for background Tasks and
  Audit trials, and (when `voice_staged_reasoning = true`) a third warm slot
  `executive_think` (`EXECUTIVE_THINK_LANE`) so staged voice Phase 2 reasoning
  never evicts `task`. `models/runtime.py` coordinates access with a
  writer-preferring `_ResidencyRWLock`, per-lane `lane_lock()` held only across
  HTTP SSE generation (released across Tool I/O) and a 3-second cached
  `_probe()`. Idle slots are not copied to host memory; saved prefixes restore
  after a restart with the same launch layout.
- **Admission guard.** Each request carries the exact `input_token_limit`; the
  server refuses longer input before queueing and acknowledges the admitted
  count in `X-LLAMA-Input-Token-Limit` and `X-LLAMA-Input-Tokens`. The model
  route fails closed without that acknowledgement.

## Dynamic slot demand

The model owner leases slots to running lanes, keeping the Executive and shared
background lane available. An optional integration adds demand for its active
lanes and releases that demand when they stop. Idle reserved slots retain useful
prompt state; they do not imply active inference. Slot demand therefore follows
lane lifetime rather than fluctuating on every individual request.

Changing the served count requires a server relaunch. Demand is checked again
after the announcement and after cache-saving shutdown, so changes that cancel
each other can avoid a restart and changes during shutdown use one coherent
replacement layout. Later changes are reconciled by the same model owner.
Failed or deferred reconciliation remains visible through
`slot_reconciliation_pending` and `slot_reconciliation_error`; subsequent model
demand or resource release retries through that owner without a retry loop.

Cache identity includes the model, MTP head, launch profile, launcher and slot
count. The pinned engine serializes its complete KV stream layout even for a
single-sequence save. A cache from a different count is incompatible and must
not be presented as a preserved warm prefix. Model readiness, allocated capacity
and successful cache restoration are separate observations.

## Boundary

| File | Owns |
| --- | --- |
| `scripts/llm.sh` | The Executive server launch from the launch profile |
| `scripts/embed.sh`, `harness/systemd/obsidience-embeddings.service` | The CPU-only embedding server (`/v1/embeddings`) |
| `harness/models/runtime.py` | The one model owner: residency, launch profiles, health, slot pins (`slot_fields`), warm-slot save and restore, NVML accounting |
| `harness/models/vram_plan.py` | Memory estimates (`llama-fit-params`) |
| `harness/models/llm.py`, `harness/models/context.py` | The API-lifetime HTTP client and token accounting |
| `harness/execution/adk/model.py` | The ADK model route and the admission guard |

## Configuration

| Key | Where | Effect |
| --- | --- | --- |
| `llm_model` | `obsidience/obsidience.toml` | Served model id (default `obsidience-gemma`) |
| Launch profile (`gpu_uuids`, `context_tokens`, `max_num_seqs`, `split_mode`, `mtp_path`, `mtp_tokens`, `projector_path`, `chat_template_path`) | Written by the hardware manager | The exact server launch; the Hardware pane changes it, never a hand edit of live state |
| `OBSIDIENCE_MODEL`, `OBSIDIENCE_EMBED_MODEL` | Service environment | Override the model file paths |

Both servers listen on loopback only and require the model service key for
inference; health stays public.
