#!/bin/sh
# Obsidience's responsive Gemma server. The hardware manager writes the exact
# GPU/context launch profile before systemd starts this service.
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PRODUCT_ROOT=$(dirname -- "$SCRIPT_DIR")
# Pinned b11509 with exact input-budget admission plus Gemma 4 schema-constrained
# Tool arguments (2026-10-09; artifacts.lock.json llama_cpp_executive_g4grammar), plus
# five tensor-split patches (2026-10-18; even expert split, vocab-split tied head,
# draft sampling, all-reduce pool, masked NextN), a size-selected hybrid all-reduce, device
# top-64 sampling candidates and one merged dense+MoE all-reduce per layer (patches 01-08,
# /var/lib/ai/src/gpu-tuning-20261018/llama-tp/patches; outputs identical to tp5, decode -5..9%),
# and patch 09 (2026-10-19): each meta backend owns its KV view slices, so a reused MTP
# draft graph no longer reads slices the target recycled (fattn.cu:762 aborts), and patch 10:
# no SWA checkpoint 4 tokens before each prompt's end (inside Gemma 4's generation prompt, never
# restored; a 200 MiB copy) and reused checkpoint buffers: ~52-65 ms less per admission request.
# tp9 (2026-10-19, patches 11-29, /var/lib/ai/src/gpu-tuning-20261018/engine-tp9): upstream SWA
# checkpoint/slot/kernel-race fixes (#30580 #30666 #30295 #30573 #30103 #29953 #30453 #30662 #30574),
# a per-word BPE token cache and two template renders instead of three (request handling ~80 -> ~40 ms),
# reuse of identical checkpoints and parallel state copies; outputs identical to tp8, decode unchanged.
# Rollback: LLAMA=/var/lib/ai/opt/llama.cpp-b11509-obsidience-admission-g4grammar-tp8-20261019
# Gemma 4 vision: upstream #30882 GELU, #30922 reference resize, and the pinned
# #30285 MMA72 attention kernel. Keep full image detail and the existing model profile.
# v1.1.0 rebase (2026-11-30, /var/lib/ai/src/llama.cpp-v1.1.0-obsidience-20261130, branch
# obsidience-v1.1.0): upstream v1.1.0 (b12774, incl. vision MMA72/GELU/PAD_NONE + BF16 CE AR)
# + Obsidience exact-input-admission, g4grammar, TP/MTP/tp9 patches + Inf #1 async cur_mlp AR
# overlap behind cur_moe, Inf #2 128-block FP8 E4M3 wire AR (prefill 3134 -> 4386 tok/s, +40%),
# Inf #3 cudaHostRegister pinned SWA checkpoints (200 MiB save/restore 41-80 ms -> 16.7-17.5 ms),
# Inf #5 KV_min leading-masked-tile skip in CUDA FlashAttention (decode 13.7 -> 12.7 ms/step).
# Rollback: LLAMA=/var/lib/ai/opt/llama.cpp-b11509-obsidience-admission-g4grammar-tp9-vision-20261104
#   (and switch GGML_CUDA_ALLREDUCE=hybrid, unset GGML_CUDA_AR_FP8 / GGML_CUDA_AR_ASYNC_OVERLAP).
LLAMA=/var/lib/ai/opt/llama.cpp-v1.1.0-obsidience-20261130
MODEL=${OBSIDIENCE_MODEL:-"$PRODUCT_ROOT/state/models/executive.gguf"}
LAUNCH="$PRODUCT_ROOT/state/model-launch/obsidience-gemma.json"
GPU_UUIDS=$(jq -er '.gpu_uuids | join(",")' "$LAUNCH") || exit 64
GPU_COUNT=$(jq -er '.gpu_uuids | length' "$LAUNCH") || exit 64
SPLIT_MODE=$(jq -er '.split_mode // "layer" | select(. == "layer" or . == "tensor")' "$LAUNCH") || exit 64
CTX=$(jq -er '.context_tokens' "$LAUNCH") || exit 64
PARALLEL=$(jq -er '.max_num_seqs | select(type == "number") | select(. == floor and . >= 1 and . <= 32)' "$LAUNCH") || exit 64
MMPROJ=$(jq -er '.projector_path // empty' "$LAUNCH") || exit 64
TEMPLATE=$(jq -r '.chat_template_path // empty' "$LAUNCH") || exit 64
MTP=$(jq -r '.mtp_path // empty' "$LAUNCH") || exit 64
set --
if [ -n "$TEMPLATE" ]; then
  [ -r "$TEMPLATE" ] || exit 66
  set -- "$@" --chat-template-file "$TEMPLATE"
fi
if [ -n "$MTP" ]; then
  [ -r "$MTP" ] || exit 66
  MTP_TOKENS=$(jq -er '.mtp_tokens | select(type == "number") | select(. == floor and . >= 1 and . <= 16)' "$LAUNCH") || exit 64
  set -- "$@" --spec-draft-model "$MTP" --spec-type draft-mtp \
    --spec-draft-n-max "$MTP_TOKENS" --spec-draft-n-min 0 --spec-draft-ngl 99
fi
# CUDA_VISIBLE_DEVICES lists the launch's GPUs in CUDA order (CUDA0 = first: the
# CPU-attached RTX 4000, which holds the projector). The split stays even: speech
# shares the chipset RTX 4000, and llama.cpp's default split by free memory would
# leave the tensor-mode peer waiting. One GPU keeps the single-device layout.
if [ "$GPU_COUNT" -gt 1 ]; then
  set -- "$@" --split-mode "$SPLIT_MODE" --tensor-split 1,1
  if [ "$SPLIT_MODE" = tensor ]; then
    # Two RTX 4000s (2026-11-30, v1.1.0): internal copy-engine AllReduce with 128-block FP8 E4M3
    # wire compression on large prefill tensors (ne >= 32768) + split-phase async cur_mlp AR
    # overlap behind cur_moe (Inf #1 + Inf #2): 8.2K prefill 3134 -> 4386 tok/s (+40%), 13.4K
    # prefill 3344 -> 4461 tok/s (+33%), decode stays unquantized internal pinned-host (~12.7 ms/step).
    # P2P into the chipset card remains disabled (~2 GB/s cap).
    export NCCL_P2P_DISABLE=1 GGML_CUDA_ALLREDUCE=internal GGML_CUDA_AR_FP8=1 GGML_CUDA_AR_ASYNC_OVERLAP=1
  fi
fi
# Every running lane (the Executive conversation, background work and trials)
# leases its own slot and is pinned to it
# with id_slot (models/runtime.py slot leases, 2026-10-29); the Harness writes max_num_seqs = the
# lane count and relaunches this service when it changes, so an Audit trial no
# longer swaps a prefix out to --cache-ram or evicts it. Without --kv-unified -c is divided across
# slots, so each slot gets the full context (the admission guard rejects a limit above it).
# A request launch would otherwise copy every idle slot into --cache-ram (~0.9-1.9 GiB, 0.25-0.4 s
# on the server loop) although its KV stays in VRAM. The default --slot-prompt-similarity stays: tp9
# leaves a busy pinned slot untouched (patch 13), and the Task slot keeps swapping Task prefixes
# through --cache-ram when it changes Task.
if [ "$PARALLEL" -gt 1 ]; then
  set -- "$@" --no-cache-idle-slots
fi
# The Harness saves the warm Executive slot here after a standby warm and restores it into
# a restarted server (models/runtime.py); file names fingerprint this script and the model.
SLOT_DIR="$PRODUCT_ROOT/state/model-slots"
mkdir -p "$SLOT_DIR" || exit 73
set -- "$@" --slot-save-path "$SLOT_DIR"
# Browsers can reach loopback ports; inference requires the service key
# (health and model listings stay public). The Harness sends the same key.
if [ -n "${CREDENTIALS_DIRECTORY:-}" ] && [ -r "$CREDENTIALS_DIRECTORY/obsidience-model-api-key" ]; then
  set -- "$@" --api-key-file "$CREDENTIALS_DIRECTORY/obsidience-model-api-key"
fi
# Checkpoints every >=1024 tokens: since #28302 (b11xxx) spacing-based eviction
# only applies when the 32-checkpoint list is full, so fewer batch splits cut
# cold prefill ~42% (26.9 -> 15.6 s at 39.7K) with no warm-turn penalty (2026-10-08).
# Retain the selector and several Task prefixes across ordinary work changes.
# Their SWA snapshots exceed the server's default 8 GiB RAM cache together.
# Context checkpoints copy each GPU's share of the SWA state on 4 threads (tp9): ~10 ms less per
# 200 MiB checkpoint on the two-card split. (LLAMA_SWA_SLACK, a larger SWA ring, was measured and
# rejected: no checkpoint restores, but decode 14-16% slower.)
# Preserve the highest supported Gemma 4 image budget. One non-causal image must fit
# in a physical batch; 1280 retains 1120 tokens with 668 MiB/card less workspace than 2048.
exec env CUDA_DEVICE_ORDER=PCI_BUS_ID LLAMA_STATE_THREADS=4 \
  CUDA_VISIBLE_DEVICES="$GPU_UUIDS" \
  LD_LIBRARY_PATH="$LLAMA/lib:$LD_LIBRARY_PATH" \
  "$LLAMA/bin/llama-server" \
  -m "$MODEL" --alias obsidience-gemma \
  --mmproj "$MMPROJ" --mmproj-offload --image-max-tokens 1120 \
  --host 127.0.0.1 --port 8089 -ngl 99 -c "$((CTX * PARALLEL))" --parallel "$PARALLEL" \
  --batch-size 4096 --ubatch-size 1280 --flash-attn on \
  --checkpoint-min-step 1024 --cache-ram 16384 --no-reasoning-preserve \
  --jinja "$@"
