"""Local model catalog, hardware defaults, and resource-aware model leases.

Tasks choose a model and reasoning effort. The Hardware pane chooses which
components stay warm on each physical device. A Task may temporarily replace
only the defaults whose devices it needs; unrelated resident models remain
loaded and every displaced default is restored after the Task.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools
import json
import os
import re
import subprocess
import tempfile
import time
import threading
from collections import deque
from contextlib import asynccontextmanager
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path

import httpx
import pynvml

from . import cloud, vram_plan
from ..config import CONFIG
from ..host.gpu_memory import GpuMemory, process_identity

from .benchmark import (
    MODEL_COMPARISON_MAX_TOKENS,
    MODEL_COMPARISON_PROMPT,
    MODEL_COMPARISON_SAMPLES,
    MODEL_COMPARISON_TEMPERATURE,
    MODEL_COMPARISON_WARMUPS,
    comparison_result,
)
from ..host.inventory import (
    CPU_DEVICE,
    DEVICE_LABELS,
    GPU_DEVICES,
    GPU_UUIDS,
    IGPU_DEVICE,
    RTX_4000_DEVICE,
    RTX_4000B_DEVICE,
    RTX_4080_DEVICE,
    cuda_order,
    gpu_snapshot,
    hardware_sensor_snapshot,
    storage_snapshot,
)


EXECUTIVE_MODEL = "obsidience-gemma"
AUTO_MODEL = "auto"
NONE_COMPONENT = "none"
DISPLAY_COMPONENT = "display-media"
# llama.cpp multi-GPU split; the first value is the default. "layer" measured
# +51-78% prefill on both RTX 4000s, "tensor" +8-21% decode but -20-50% prefill.
SPLIT_MODES = ("layer", "tensor")

GEMMA_SERVICE = "obsidience-gemma.service"

MODEL_SETTINGS_PATH = CONFIG.runtime_dir / "model-settings.json"
MODEL_LAUNCH_DIR = CONFIG.runtime_dir / "model-launch"
MODEL_CATALOG_STATE_PATH = CONFIG.runtime_dir / "model-catalog.json"
# llm.sh --slot-save-path: a restarted Gemma restores the Executive's warm prefix from
# here (~0.16 s for 0.9 GB) instead of a ~4.2 s cold prefill. The file name fingerprints
# the model, MTP head, launch profile and llm.sh, so a changed engine, flag or layout
# never loads.
MODEL_SLOT_DIR = CONFIG.runtime_dir / "model-slots"
# Saved after a standby warm. A slot file holds only the in-window SWA cells, so even a
# short rewind needs a checkpoint: keep the two nearest the end (~200 MiB each).
MODEL_SLOT_CHECKPOINTS = 2
# One save per this interval at most: an older prefix still saves most of the prefill.
MODEL_SLOT_SAVE_INTERVAL = 30 * 60
# Idle time after a standby warm before saving; the save briefly holds the engine.
MODEL_SLOT_SAVE_IDLE = 60
GEMMA_MODEL = CONFIG.runtime_dir / "models" / "executive.gguf"
GEMMA_TEMPLATE = GEMMA_MODEL.with_name("executive-template.jinja")
GEMMA_MTP = Path(
    "/var/lib/ai/models/jarvis-fixed/gemma-4-26b-a4b-it-qat-7b92b5b2/"
    "mtp-gemma-4-26B-A4B-it.gguf"
)
GEMMA_MTP_SHA256 = "7272d97595f0d4c74bd7b623492b7dbdaafd8b7c72f329a8270ba4eca68f768a"
GEMMA_PROJECTOR = Path(
    "/var/lib/ai/models/jarvis-fixed/gemma-4-26b-a4b-it-qat-7b92b5b2/"
    "mmproj-F16.gguf"
)
GEMMA_PROJECTOR_SHA256 = "d00f211a7d4f7fb19bd9b75d8e9342eccffb5920b08fd9562167560fdfcc5dd1"
@dataclass(frozen=True)
class ModelSpec:
    id: str
    label: str
    base_url: str
    purpose: str
    context_tokens: int
    max_output_tokens: int
    max_context_tokens: int
    quantization: str
    hardware: str
    runtime: str
    capabilities: tuple[str, ...]
    reasoning_budgets: dict[str, int]
    supported_devices: tuple[str, ...]
    default_allowed_devices: tuple[str, ...]
    min_gpu_count: int
    default_gpu_memory_utilization: float
    default_max_num_seqs: int
    task_capable: bool = True
    benchmark_kind: str = "tokens"
    hardware_assignable: bool = True
    service: str | None = None
    model_path: Path | None = None
    verified_path: Path | None = None
    expected_size: int | None = None
    runtime_path: Path | None = None
    projector_path: Path | None = None
    projector_sha256: str | None = None
    chat_template_path: Path | None = None
    mtp_path: Path | None = None
    mtp_sha256: str | None = None
    mtp_tokens: int = 0
    family: str = ""
    supports_json_schema: bool = False
    supports_input_token_limit: bool = False
    # "local", or the cloud CLI (cloud.CODEX / cloud.CLAUDE / cloud.ANTIGRAVITY) that answers whole sessions.
    provider: str = "local"
    cli_model: str = ""


class ModelResourceUnavailable(RuntimeError):
    """A valid model layout conflicts with a current component reservation."""

    def __init__(
        self, spec: ModelSpec, layouts: list[tuple[str, ...]],
        reservations: dict[str, tuple[str, ...]],
    ) -> None:
        self.model_id = spec.id
        self.candidate_layouts = tuple(layouts)
        needed = {device for layout in layouts for device in layout}
        self.reservations = {
            owner: tuple(device for device in devices if device in needed)
            for owner, devices in reservations.items() if needed.intersection(devices)
        }
        blockers = "; ".join(
            f"{owner}: {' + '.join(DEVICE_LABELS[device] for device in devices)}"
            for owner, devices in self.reservations.items()
        )
        super().__init__(f"{spec.label} needs reserved hardware ({blockers})")

    def as_dict(self) -> dict:
        return {
            "code": "model_resources_reserved",
            "model_id": self.model_id,
            "candidate_layouts": [list(layout) for layout in self.candidate_layouts],
            "reservations": {owner: list(devices) for owner, devices in self.reservations.items()},
        }


class ModelMemoryUnavailable(ModelResourceUnavailable):
    """An unchanged model profile must wait for measurable GPU capacity."""

    def __init__(self, spec: ModelSpec, layouts: list[tuple[str, ...]],
                 memory: dict | None = None, detail: str = "") -> None:
        super().__init__(spec, layouts, {})
        self.memory = memory or {}
        self.detail = detail
        devices = dict.fromkeys(device for layout in layouts for device in layout)
        self.args = (f"{spec.label} is waiting for GPU memory on "
                     + " + ".join(DEVICE_LABELS[d] for d in devices)
                     + (f" ({detail})" if detail else "; other applications still occupy the required VRAM"),)

    def as_dict(self) -> dict:
        return {**super().as_dict(), "code": "model_memory_unavailable",
                "memory": self.memory, "detail": self.detail}


class ModelSlotsResizing(ModelResourceUnavailable):
    """The model server is relaunching with a new slot count for the lanes now running."""

    def __init__(self, spec: ModelSpec, count: int) -> None:
        super().__init__(spec, [], {})
        self.count = count
        self.args = (f"{spec.label} is restarting with {count} slots for the agents now running; "
                     "back in about two minutes",)

    def as_dict(self) -> dict:
        return {**super().as_dict(), "code": "model_slots_resizing", "slots": self.count}


MODELS = {
    EXECUTIVE_MODEL: ModelSpec(
        id=EXECUTIVE_MODEL,
        label="Gemma 4 26B-A4B Heretic XXL",
        family="gemma4",
        base_url="http://127.0.0.1:8089/v1",
        purpose="Executive conversation and specialist Tasks with Task-selected reasoning",
        context_tokens=16_384,
        max_output_tokens=3_584,
        max_context_tokens=98_304,
        quantization="UDmerge-Q4_K_XXL",
        hardware="Both RTX 4000 Ada GPUs",
        runtime="llama.cpp v1.1.0 · MTP2",
        capabilities=("text", "vision", "reasoning", "tools"),
        reasoning_budgets={"none": 0, "low": 256, "medium": 768, "high": 1_536, "xhigh": 2_560},
        supported_devices=(RTX_4000_DEVICE, RTX_4000B_DEVICE),
        default_allowed_devices=(RTX_4000_DEVICE, RTX_4000B_DEVICE),
        # QAT-grid UDmerge Q4_K_XXL: KLD vs BF16 0.0147 (= Q8_0; Q6_K 0.0284) at 2.12 GiB/token
        # (Q6_K 3.10). Keep both cards: single-card MTP exhausted VRAM beside ASR (2026-10-18).
        min_gpu_count=2,
        default_gpu_memory_utilization=0.90,
        # One llama.cpp slot per running lane (slot leases below); the Harness rewrites this
        # profile value whenever the lane count changes: Executive and background Tasks.
        default_max_num_seqs=2,
        service=GEMMA_SERVICE,
        model_path=GEMMA_MODEL,
        verified_path=GEMMA_MODEL.with_suffix(".gguf.verified"),
        expected_size=14_329_791_488,
        projector_path=GEMMA_PROJECTOR,
        projector_sha256=GEMMA_PROJECTOR_SHA256,
        chat_template_path=GEMMA_TEMPLATE,
        mtp_path=GEMMA_MTP,
        mtp_sha256=GEMMA_MTP_SHA256,
        # Tensor split makes each draft token cost all-reduces: depth 2 cut the step 21.6 ->
        # 18.2 ms with acceptance 0.58 -> 0.68, equal-or-better throughput (2026-10-18).
        mtp_tokens=2,
        supports_json_schema=True,
        # Enable only with the matching native admission-guard engine deployment.
        supports_input_token_limit=True,
    ),
}


def _default_profile(spec: ModelSpec) -> dict:
    return {
        "allowed_devices": list(spec.default_allowed_devices),
        "context_tokens": spec.context_tokens,
        "max_output_tokens": spec.max_output_tokens,
        "gpu_memory_utilization": spec.default_gpu_memory_utilization,
        "max_num_seqs": spec.default_max_num_seqs,
        # MTP decoding stays fast only in tensor mode on the two RTX 4000s (2026-10-18).
        "split_mode": "tensor",
    }


def _default_settings() -> dict:
    return {
        "schema_version": 2,
        "hardware": {
            CPU_DEVICE: NONE_COMPONENT,
            IGPU_DEVICE: DISPLAY_COMPONENT,
            RTX_4080_DEVICE: NONE_COMPONENT,
            RTX_4000_DEVICE: EXECUTIVE_MODEL,
            RTX_4000B_DEVICE: EXECUTIVE_MODEL,
        },
        "models": {model_id: _default_profile(spec) for model_id, spec in MODELS.items()},
        "benchmarks": {},
    }


def _normalize_devices(value: object, spec: ModelSpec) -> list[str]:
    raw = value if isinstance(value, list) else list(spec.default_allowed_devices)
    devices = [str(item) for item in raw if str(item) in spec.supported_devices]
    devices = list(dict.fromkeys(devices))
    if len(devices) < spec.min_gpu_count:
        return list(spec.default_allowed_devices)
    return devices


def _device_sets(spec: ModelSpec, allowed_devices: object) -> list[tuple[str, ...]]:
    allowed = tuple(
        device for device in GPU_DEVICES
        if device in allowed_devices and device in spec.supported_devices
    )
    return [
        devices
        for count in range(spec.min_gpu_count, len(allowed) + 1)
        for devices in itertools.combinations(allowed, count)
    ]


def _normalize_settings(raw: object) -> dict:
    defaults = _default_settings()
    if not isinstance(raw, dict):
        return defaults
    # One-time compatibility with the former global standby selector.
    if "hardware" not in raw and raw.get("standby_model") == NONE_COMPONENT:
        defaults["hardware"][RTX_4000_DEVICE] = NONE_COMPONENT
    hardware = raw.get("hardware")
    if isinstance(hardware, dict):
        for device in (CPU_DEVICE, IGPU_DEVICE, *GPU_DEVICES):
            # A saved map that predates a GPU leaves it unassigned until chosen.
            value = str(hardware.get(device, NONE_COMPONENT))
            if value in {NONE_COMPONENT, DISPLAY_COMPONENT, *MODELS}:
                defaults["hardware"][device] = value
    defaults["hardware"][CPU_DEVICE] = NONE_COMPONENT
    defaults["hardware"][IGPU_DEVICE] = DISPLAY_COMPONENT
    model_rows = raw.get("models")
    if isinstance(model_rows, dict):
        for model_id, spec in MODELS.items():
            row = model_rows.get(model_id)
            if not isinstance(row, dict):
                continue
            profile = defaults["models"][model_id]
            devices = _normalize_devices(row.get("allowed_devices"), spec)
            profile["allowed_devices"] = (
                devices if _device_sets(spec, devices) else list(spec.default_allowed_devices)
            )
            for field, low, high in (
                ("context_tokens", 2_048, spec.max_context_tokens),
                ("max_output_tokens", 256, 32_768),
                ("max_num_seqs", 1, 32),
            ):
                try:
                    profile[field] = max(low, min(high, int(row.get(field, profile[field]))))
                except (TypeError, ValueError):
                    pass
            try:
                profile["gpu_memory_utilization"] = max(
                    0.50, min(0.99, float(row.get("gpu_memory_utilization", profile["gpu_memory_utilization"])))
                )
            except (TypeError, ValueError):
                pass
            if row.get("split_mode") in SPLIT_MODES:
                profile["split_mode"] = row["split_mode"]
    benchmarks = raw.get("benchmarks")
    if isinstance(benchmarks, dict):
        defaults["benchmarks"] = {
            model_id: row
            for model_id, row in benchmarks.items()
            if model_id in MODELS and isinstance(row, dict)
        }
    return defaults


def _read_settings() -> dict:
    try:
        raw = json.loads(MODEL_SETTINGS_PATH.read_text())
    except (OSError, ValueError, TypeError):
        raw = {}
    return _normalize_settings(raw)


def _write_settings(settings: dict) -> None:
    MODEL_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = MODEL_SETTINGS_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(settings, indent=2, sort_keys=True) + "\n")
    temporary.replace(MODEL_SETTINGS_PATH)


def _launch_path(model_id: str) -> Path:
    return MODEL_LAUNCH_DIR / f"{model_id}.json"


def _write_launch(spec: ModelSpec, devices: tuple[str, ...], profile: dict) -> None:
    MODEL_LAUNCH_DIR.mkdir(parents=True, exist_ok=True)
    path = _launch_path(spec.id)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({
        "model_id": spec.id,
        "devices": list(devices),
        # CUDA order; "devices" stays the layout identity _read_launch compares.
        "gpu_uuids": [GPU_UUIDS[device] for device in cuda_order(devices)],
        "context_tokens": profile["context_tokens"],
        "max_output_tokens": profile["max_output_tokens"],
        "gpu_memory_utilization": profile["gpu_memory_utilization"],
        "max_num_seqs": profile["max_num_seqs"],
        "split_mode": profile["split_mode"],
        "projector_path": str(spec.projector_path) if spec.projector_path else None,
        "chat_template_path": str(spec.chat_template_path) if spec.chat_template_path else None,
        "mtp_path": str(spec.mtp_path) if spec.mtp_path else None,
        "mtp_tokens": spec.mtp_tokens,
    }, indent=2, sort_keys=True) + "\n")
    temporary.replace(path)


# The Executive conversation and background Tasks keep independent leased prompt caches.
# When voice_staged_reasoning is enabled, executive_think keeps its own warm slot for Phase 2
# (enable_thinking=True) so Phase 2 never cold-prefills on or evicts TASK_LANE.
# When [wow.squancher] enabled = true, Squancher keeps a standing warm persona slot (~840 MiB/card).
EXECUTIVE_LANE, EXECUTIVE_THINK_LANE, TASK_LANE = "executive", "executive_think", "task"
SQUANCHER_AGENT_REF = "Agents/Squancher/Squancher"
SLOT_RELAUNCH_WAIT_SECS = 60.0
_WOW_SQ_CFG = (CONFIG.extras.get("wow") or {}).get("squancher") if isinstance(CONFIG.extras.get("wow"), dict) else None
_BASE_LANES_LIST = (
    [EXECUTIVE_LANE, EXECUTIVE_THINK_LANE, TASK_LANE]
    if CONFIG.extras.get("voice_staged_reasoning", False)
    else [EXECUTIVE_LANE, TASK_LANE]
)
if isinstance(_WOW_SQ_CFG, dict) and _WOW_SQ_CFG.get("enabled", False) is True:
    _BASE_LANES_LIST.append("persona:" + SQUANCHER_AGENT_REF)
BASE_LANES = tuple(_BASE_LANES_LIST)
MODEL_SLOT_LEASES = MODEL_SLOT_DIR / "leases.json"
# Without --kv-unified every slot gets the full context: 65536 tokens cost 840 MiB per slot on
# each RTX 4000 under tensor split (5 full-attention layers x 2 KV heads x 1024 dims x f16 =
# 20 KiB/token, plus the 2048-cell SWA ring at 200 KiB/cell, halved per card; the MTP head shares
# the target's KV). At five slots both cards had 5.7-6.2 GiB free, so nine slots leave >= 2.3 GiB
# on each; lanes beyond this run unpinned (the engine's own slot choice).
MAX_SLOTS = 9


def persona_lane(agent_ref: str) -> str:
    return "persona:" + agent_ref


def _saved_lane(lane: str) -> bool:
    """Lanes whose prompt cache is saved with the engine and restored into a fresh one.

    The Executive conversation lanes and persona lanes are saved; background Task caches are disposable.
    """
    return lane in (EXECUTIVE_LANE, EXECUTIVE_THINK_LANE) or lane.startswith("persona:")


def _served_slots(spec: ModelSpec) -> int:
    """max_num_seqs of the launch record llm.sh reads (0 without one)."""
    try:
        return int(json.loads(_launch_path(spec.id).read_text()).get("max_num_seqs", 1))
    except (OSError, ValueError, TypeError, AttributeError):
        return 0


class _SlotLeases:
    """Which lane holds which slot; persisted atomically in MODEL_SLOT_LEASES.

    A lease may carry a hand-off file: the leased slot is written there and the
    file removed on release, so an external client pins exactly its leased slot.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.slots: dict[str, int] = {}
        self.handoffs: dict[str, str] = {}
        # Slots lanes held before (a previous Harness, an earlier lease): reused when free so
        # a surviving engine's caches and a running controller's slot stay aligned.
        self.previous: dict[str, int] = {}

    def clear_stale(self) -> dict[str, str]:
        """Drop the previous Harness's leases; return its hand-off lanes whose file still exists."""
        try:
            raw = json.loads(self.path.read_text())
        except (OSError, ValueError):
            raw = {}
        rows = raw.get("leases") if isinstance(raw, dict) else None
        kept = {}
        for lane, row in (rows.items() if isinstance(rows, dict) else ()):
            if isinstance(lane, str) and isinstance(row, dict) and type(row.get("slot")) is int:
                self.previous[lane] = row["slot"]
                handoff = row.get("handoff")
                if isinstance(handoff, str) and Path(handoff).is_file():
                    kept[lane] = handoff
        if rows:
            print(f"[models] slot leases cleared at start: pid {raw.get('pid')} held "
                  f"{json.dumps({lane: self.previous.get(lane) for lane in rows})}")
        self.slots, self.handoffs = {}, {}
        self._write(0)
        return kept

    def assign(self, wanted: dict[str, str | None], count: int) -> None:
        """Lease each wanted lane a slot below ``count``; a held slot is kept when it fits."""
        lanes = list(wanted)[:count]
        leases = {lane: slot for lane, slot in self.slots.items() if lane in lanes and slot < count}
        taken = set(leases.values())
        for lane in lanes:
            if lane in leases:
                continue
            slot = self.previous.get(lane)
            if slot is None or slot >= count or slot in taken:
                slot = min(set(range(count)) - taken)
            leases[lane] = slot
            taken.add(slot)
        for lane in sorted(set(self.slots) - set(leases)):
            self.previous[lane] = self.slots[lane]
            print(f"[models] slot lease released: {lane} slot {self.slots[lane]}")
        for lane, slot in leases.items():
            if self.slots.get(lane) != slot:
                print(f"[models] slot lease granted: {lane} slot {slot} of {count}")
        handoffs = {lane: wanted[lane] for lane in leases if wanted.get(lane)}
        for lane, path in self.handoffs.items():
            if lane not in handoffs or handoffs[lane] != path:
                with contextlib.suppress(OSError):
                    Path(path).unlink(missing_ok=True)
        for lane, path in handoffs.items():
            if self.slots.get(lane) != leases[lane] or self.handoffs.get(lane) != path:
                try:
                    _atomic_json(Path(path), {"lane": lane, "slot": leases[lane], "served": count,
                                              "pid": os.getpid()})
                except OSError as exc:
                    print(f"[models] slot hand-off for {lane} not written: {exc!r}")
        self.slots, self.handoffs = leases, handoffs
        self._write(count)

    def saved_lanes(self) -> list[str]:
        return [lane for lane in self.slots if _saved_lane(lane)]

    def _write(self, count: int) -> None:
        _atomic_json(self.path, {
            "pid": os.getpid(), "served": count,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "leases": {lane: {"slot": slot, **({"handoff": self.handoffs[lane]} if lane in self.handoffs else {})}
                       for lane, slot in sorted(self.slots.items(), key=lambda item: item[1])},
        })


LEASES = _SlotLeases(MODEL_SLOT_LEASES)


def is_remote_inference() -> bool:
    """True only on satellite installations delegating inference to a remote host."""
    return False


def slot_fields(spec: ModelSpec, lane: str) -> dict:
    """The request field pinning a lane to its leased slot of the served launch, if it has several.

    A lane without a lease (beyond MAX_SLOTS) is unpinned: the engine chooses.
    """
    if _served_slots(spec) <= 1:
        return {}
    slot = LEASES.slots.get(lane)
    return {} if slot is None else {"id_slot": slot}


def _read_launch(model_id: str) -> tuple[str, ...]:
    try:
        raw = json.loads(_launch_path(model_id).read_text())
        devices = tuple(str(item) for item in raw.get("devices", []))
    except (OSError, ValueError, TypeError, AttributeError):
        return ()
    return tuple(device for device in devices if device in GPU_DEVICES)


def _launch_matches(model_id: str, devices: tuple[str, ...], profile: dict) -> bool:
    """True only when the launched process matches both devices and core serving profile."""
    try:
        raw = json.loads(_launch_path(model_id).read_text())
        launched_devices = tuple(d for d in (str(item) for item in raw.get("devices", [])) if d in GPU_DEVICES)
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    return (launched_devices == devices
            and raw.get("context_tokens") == profile.get("context_tokens")
            and raw.get("max_output_tokens") == profile.get("max_output_tokens")
            and raw.get("split_mode") == profile.get("split_mode"))


def is_cloud(model_id: object) -> bool:
    return cloud.split_id(str(model_id)) is not None


def _cloud_spec(model_id: str) -> ModelSpec:
    """A Codex, Claude Code or Antigravity session model; identity only, no local resources."""
    found = cloud.describe(model_id)
    runtime_label = (
        "Codex CLI · ChatGPT login" if found["provider"] == cloud.CODEX
        else "Antigravity CLI · Google AI Ultra login" if found["provider"] == cloud.ANTIGRAVITY
        else "Claude Code CLI · Claude account login"
    )
    return ModelSpec(
        id=model_id, label=found["label"], base_url="", provider=found["provider"],
        cli_model=found["cli_model"],
        purpose="Structured whole-request sessions (Audit's Harness2 proposals) through the signed-in CLI",
        context_tokens=found["context_tokens"], max_output_tokens=32_768,
        max_context_tokens=found["context_tokens"], quantization="Cloud",
        hardware="Cloud (no local GPU)",
        runtime=runtime_label,
        # No client-side function calls: these cannot run the native Tool loop.
        capabilities=("text", "reasoning", "structured_output"),
        reasoning_budgets={}, supported_devices=(), default_allowed_devices=(), min_gpu_count=0,
        default_gpu_memory_utilization=0.0, default_max_num_seqs=1, benchmark_kind="none",
        hardware_assignable=False, supports_json_schema=True,
    )


def configured_spec(model_id: str) -> ModelSpec:
    if is_cloud(model_id):
        return _cloud_spec(model_id)
    spec = MODELS[model_id]
    profile = _read_settings()["models"][model_id]
    return replace(
        spec,
        context_tokens=int(profile["context_tokens"]),
        max_output_tokens=int(profile["max_output_tokens"]),
    )


def normalize_model(value: object, *, allow_auto: bool = True) -> str:
    model = str(value or AUTO_MODEL).strip().lower()
    if is_cloud(model):
        return model
    allowed = {model_id for model_id, spec in MODELS.items() if spec.task_capable}
    if allow_auto:
        allowed.add(AUTO_MODEL)
    if model not in allowed:
        raise ValueError(
            f"model must be one of: {', '.join(sorted(allowed))}, codex:<model>, claude:<alias> or antigravity:<model>"
        )
    return model


def resolve_model(preference: object, agent_ref: str) -> ModelSpec:
    """The model that runs a Task's native Tool loop.

    A cloud session model cannot run that loop (its CLI returns no client-side
    function calls), so a Task that selects one keeps the automatic local model
    for its loop and uses the cloud model only for sessions
    (``resolve_session_model``).
    """
    selected = normalize_model(preference)
    if selected == AUTO_MODEL or is_cloud(selected):
        selected = normalize_model(CONFIG.llm_model, allow_auto=False)
    return configured_spec(selected)


def resolve_session_model(preference: object, agent_ref: str) -> ModelSpec:
    """The model that answers whole structured sessions, such as Harness2 proposals."""
    selected = normalize_model(preference)
    return _cloud_spec(selected) if is_cloud(selected) else resolve_model(selected, agent_ref)


MODEL_API_KEY_CREDENTIAL = "obsidience-model-api-key"
_MODEL_AUTH_HEADERS: dict[str, str] | None = None


def model_auth_headers() -> dict[str, str]:
    """Bearer key for loopback model servers, from this service's credential.

    Browsers can reach loopback ports; the key keeps web pages from driving
    inference. Health and model listings stay public in llama-server.
    """
    global _MODEL_AUTH_HEADERS
    if _MODEL_AUTH_HEADERS is None:
        key = ""
        directory = os.environ.get("CREDENTIALS_DIRECTORY")
        if directory:
            with contextlib.suppress(OSError):
                key = (Path(directory) / MODEL_API_KEY_CREDENTIAL).read_text().strip()
        _MODEL_AUTH_HEADERS = {"Authorization": f"Bearer {key}"} if key else {}
    return dict(_MODEL_AUTH_HEADERS)


def _healthy(spec: ModelSpec, timeout: float = 0.35) -> bool:
    try:
        # The model owner retains transport connections, never health results.
        # Standalone inspection still owns and closes its temporary client.
        client_context = (
            contextlib.nullcontext(RUNTIME.health_client)
            if RUNTIME.health_client is not None else httpx.Client(timeout=timeout)
        )
        with client_context as client:
            response = client.get(
                spec.base_url.removesuffix("/v1") + "/health", timeout=timeout,
            )
            if response.status_code != 200:
                return False
            # A healthy reused port may belong to another model owner.
            response = client.get(spec.base_url + "/models", timeout=timeout,
                                  headers=model_auth_headers())
            response.raise_for_status()
            payload = response.json()
        models = payload.get("data") if isinstance(payload, dict) else None
        return isinstance(models, list) and any(
            isinstance(model, dict) and model.get("id") == spec.id for model in models
        )
    except (httpx.HTTPError, OSError, ValueError):
        return False


_PROBE_TTL_SECONDS = 3.0
_PROBE_CACHE: dict[str, tuple[float, bool]] = {}


def invalidate_probe(spec_id: str | None = None) -> None:
    """Drop cached positive health checks after lifecycle mutations or transport errors."""
    if spec_id is None:
        _PROBE_CACHE.clear()
    else:
        _PROBE_CACHE.pop(spec_id, None)


async def _probe(spec: ModelSpec, timeout: float = 0.75, *, fresh: bool = False) -> bool:
    """Run the synchronous health probe off the event loop, with short positive caching."""
    if not fresh:
        cached = _PROBE_CACHE.get(spec.id)
        if cached is not None and cached[1] and (time.monotonic() - cached[0]) < _PROBE_TTL_SECONDS:
            return True
    ok = await asyncio.to_thread(_healthy, spec, timeout)
    if ok:
        _PROBE_CACHE[spec.id] = (time.monotonic(), True)
    else:
        _PROBE_CACHE.pop(spec.id, None)
    return ok


def _slot_file(spec: ModelSpec, lane: str = EXECUTIVE_LANE) -> str | None:
    """Slot file name for this exact model, MTP head, launch profile and llm.sh.

    The Executive's lane keeps its unsuffixed name; the other saved lanes add ``-<lane>``.
    The native state includes the total stream layout, so slot count is part of the
    fingerprint. A changed count warms fresh rather than restoring an incompatible cache.
    """
    if spec.id != EXECUTIVE_MODEL:
        return None
    try:
        digest = hashlib.sha256()
        launch = json.loads(_launch_path(spec.id).read_text())
        digest.update(json.dumps(launch, sort_keys=True).encode())
        digest.update(_HardwareModelRuntime._memory_script(spec).read_bytes())
        for path in (spec.model_path, spec.mtp_path):
            if path:
                stat = path.stat()
                digest.update(f"{path.resolve()}:{stat.st_size}:{stat.st_mtime_ns}".encode())
    except (OSError, ValueError, AttributeError):
        return None
    suffix = "" if lane == EXECUTIVE_LANE else "-" + _lane_tag(lane)
    return f"{spec.id}-{digest.hexdigest()[:16]}{suffix}.bin"


def _lane_tag(lane: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", lane.lower()).strip("-")


def _lane_of(name: str) -> str:
    """The lane tag a saved file belongs to ('' for the Executive's)."""
    match = re.search(r"-[0-9a-f]{16}(?:-(.+))?\.bin$", name)
    return (match.group(1) or "") if match else "?"


async def _slot_request(spec: ModelSpec, method: str, query: str = "",
                        body: dict | None = None, timeout: float = 60) -> object:
    url = spec.base_url.removesuffix("/v1") + "/slots" + query
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            response = await client.request(method, url, json=body, headers=model_auth_headers())
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        print(f"[models] {spec.id} slot request {method} {query or '/'} failed: {exc!r}")
        return None


def _service_state(service: str | None) -> str:
    if not service:
        return "external"
    try:
        result = subprocess.run(
            ["systemctl", "--user", "is-active", service],
            check=False,
            capture_output=True,
            text=True,
            timeout=1,
        )
        return result.stdout.strip() or "inactive"
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


def _installed(spec: ModelSpec) -> tuple[bool, int | None]:
    size = None
    if spec.model_path:
        try:
            size = spec.model_path.stat().st_size
        except OSError:
            size = None
    installed = bool(
        size is not None
        and (spec.expected_size is None or size == spec.expected_size)
        and (spec.verified_path is None or spec.verified_path.exists())
        and (spec.runtime_path is None or spec.runtime_path.exists())
        and (spec.projector_path is None or spec.projector_path.is_file())
        and (spec.chat_template_path is None or spec.chat_template_path.is_file())
        and (spec.mtp_path is None or spec.mtp_path.is_file())
    )
    return installed, size


def _atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    material = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode()
    if path.exists() and path.read_bytes() == material:
        return
    descriptor, temporary = tempfile.mkstemp(prefix=".model-source-", dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(material)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.close(descriptor)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise


def _verification_lines(spec: ModelSpec) -> list[str]:
    path = spec.verified_path
    if not path or not path.is_file():
        return []
    return [
        line.strip() for line in path.read_text(errors="replace").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def _model_source_identity(spec: ModelSpec) -> dict:
    if spec.provider != "local":
        # No local artifact. The CLI version is left out: Claude Code and Codex update
        # themselves, and an update must not invalidate a prepared Audit case.
        identity = {"schema": "obsidience.model-source.v1", "model_id": spec.id, "label": spec.label,
                    "provider": spec.provider, "cli": str(cloud.CLI[spec.provider]),
                    "cli_model": spec.cli_model, "runtime": spec.runtime,
                    "capabilities": list(spec.capabilities)}
        material = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        return {**identity, "fingerprint": "sha256:" + hashlib.sha256(material).hexdigest()}
    installed, size = _installed(spec)
    model_path = spec.model_path
    resolved_path = None
    if model_path and model_path.exists():
        with contextlib.suppress(OSError):
            resolved_path = str(model_path.resolve())
    verification = _verification_lines(spec)
    identity = {
        "schema": "obsidience.model-source.v1",
        "model_id": spec.id,
        "label": spec.label,
        "artifact": {
            "path": str(model_path) if model_path else None,
            "resolved_path": resolved_path,
            "size_bytes": size,
            "expected_size_bytes": spec.expected_size,
            "installed": installed,
        },
        "verification_path": str(spec.verified_path) if spec.verified_path else None,
        "verification": verification,
        "runtime_path": str(spec.runtime_path) if spec.runtime_path else None,
        "runtime": spec.runtime,
        "service": spec.service,
        "quantization": spec.quantization,
        "capabilities": list(spec.capabilities),
        "task_capable": spec.task_capable,
        "benchmark_kind": spec.benchmark_kind,
        "hardware_assignable": spec.hardware_assignable,
        "supported_device_sets": [
            list(devices) for devices in _device_sets(spec, spec.supported_devices)
        ],
    }
    if spec.projector_path:
        identity["projector"] = {
            "path": str(spec.projector_path),
            "size_bytes": (
                spec.projector_path.stat().st_size
                if spec.projector_path.is_file()
                else None
            ),
            "sha256": spec.projector_sha256,
            "installed": spec.projector_path.is_file(),
        }
    if spec.chat_template_path:
        installed_template = spec.chat_template_path.is_file()
        identity["chat_template"] = {
            "path": str(spec.chat_template_path),
            "sha256": (
                hashlib.sha256(spec.chat_template_path.read_bytes()).hexdigest()
                if installed_template else None
            ),
            "installed": installed_template,
        }
    if spec.mtp_path:
        identity["mtp"] = {
            "path": str(spec.mtp_path),
            "size_bytes": spec.mtp_path.stat().st_size if spec.mtp_path.is_file() else None,
            "sha256": spec.mtp_sha256,
            "draft_tokens": spec.mtp_tokens,
            "installed": spec.mtp_path.is_file(),
        }
    fingerprint_material = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    return {
        **identity,
        "fingerprint": "sha256:" + hashlib.sha256(fingerprint_material).hexdigest(),
    }


def sync_model_source(model_id: str) -> dict:
    """Materialize one immutable model artifact manifest in Source."""
    if model_id not in MODELS:
        raise ValueError("unknown model")
    identity = _model_source_identity(configured_spec(model_id))
    fingerprint = str(identity["fingerprint"]).removeprefix("sha256:")
    relative = Path("models") / model_id / f"artifact--{fingerprint[:16]}.json"
    _atomic_json(CONFIG.source_dir / relative, identity)
    return {
        "model_id": model_id,
        "fingerprint": identity["fingerprint"],
        "source_path": f"obsidience/evidence/{relative.as_posix()}",
        "manifest": identity,
    }


def record_model_source(model_id: str, record_kind: str, payload: dict) -> str:
    """Append one immutable local benchmark or configuration record to Source."""
    if model_id not in MODELS:
        raise ValueError("unknown model")
    if record_kind not in {"benchmark", "configuration"}:
        raise ValueError("unsupported model source record")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    nonce = f"{time.time_ns():x}"
    relative = (
        Path("models") / model_id / f"{record_kind}s"
        / f"{record_kind}--{stamp}-{nonce}.json"
    )
    record = {
        "schema": f"obsidience.model-{record_kind}.v1",
        "model_id": model_id,
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        **payload,
    }
    _atomic_json(CONFIG.source_dir / relative, record)
    return f"obsidience/evidence/{relative.as_posix()}"


def sync_model_sources() -> list[dict]:
    """Refresh Source manifests and return only newly seen model revisions."""
    current = {model_id: sync_model_source(model_id) for model_id in sorted(MODELS)}
    previous: dict[str, str] = {}
    first_registration = not MODEL_CATALOG_STATE_PATH.exists()
    if not first_registration:
        with contextlib.suppress(OSError, ValueError, TypeError):
            raw = json.loads(MODEL_CATALOG_STATE_PATH.read_text())
            if isinstance(raw.get("fingerprints"), dict):
                previous = {
                    str(key): str(value) for key, value in raw["fingerprints"].items()
                }
    events = []
    if not first_registration:
        for model_id, row in current.items():
            if previous.get(model_id) == row["fingerprint"]:
                continue
            spec = configured_spec(model_id)
            events.append({
                "model_event_id": f"model-{time.time_ns():x}",
                "model_id": model_id,
                "model_label": spec.label,
                "model_fingerprint": row["fingerprint"],
                "source_path": row["source_path"],
                "benchmark_kind": spec.benchmark_kind,
                "hardware_assignable": spec.hardware_assignable,
                "task_capable": spec.task_capable,
                "valid_device_sets": [
                    list(devices) for devices in _device_sets(spec, spec.supported_devices)
                ],
                "change": "added" if model_id not in previous else "revision",
            })
    _atomic_json(MODEL_CATALOG_STATE_PATH, {
        "schema": "obsidience.model-catalog.v1",
        "fingerprints": {
            model_id: row["fingerprint"] for model_id, row in current.items()
        },
    })
    return events


def inspect_model(model_id: str) -> dict:
    if model_id not in MODELS:
        raise ValueError("unknown model")
    source_row = sync_model_source(model_id)
    return {
        "model": model_document(model_id),
        "source": {
            "path": source_row["source_path"],
            "fingerprint": source_row["fingerprint"],
        },
        "gpus": gpu_snapshot(),
    }


def _benchmark_doc(value: object, spec: ModelSpec) -> dict | None:
    if not isinstance(value, dict):
        return None
    result = json.loads(json.dumps(value))
    result.setdefault(
        "kind",
        "tokens" if result.get("tokens_per_second") is not None else "realtime_audio",
    )
    metrics = result.get("metrics")
    if (
        result.get("ttft_ms") is None
        and isinstance(metrics, dict)
        and metrics.get("first_text_ms") is not None
    ):
        result["ttft_ms"] = float(metrics["first_text_ms"])
    if not result.get("summary"):
        if result.get("tokens_per_second") is not None:
            result["summary"] = f"{float(result['tokens_per_second']):.2f} tok/s"
        else:
            result["summary"] = "benchmark recorded"
    return result


def catalog(include_cloud: bool = True) -> list[dict]:
    settings = _read_settings()
    hardware = settings["hardware"]
    rows = []
    for base_spec in MODELS.values():
        spec = configured_spec(base_spec.id)
        installed, size = _installed(spec)
        loaded = _healthy(spec)
        profile = settings["models"][spec.id]
        assigned = [device for device in GPU_DEVICES if hardware.get(device) == spec.id]
        active_devices = list(_read_launch(spec.id)) if loaded else []
        rows.append({
            "id": spec.id,
            "label": spec.label,
            "purpose": spec.purpose,
            "base_url": spec.base_url,
            "context_tokens": spec.context_tokens,
            "max_output_tokens": spec.max_output_tokens,
            "max_context_tokens": spec.max_context_tokens,
            "quantization": spec.quantization,
            "hardware": spec.hardware,
            "runtime": spec.runtime,
            "capabilities": list(spec.capabilities),
            "installed": installed,
            "loaded": loaded,
            "available": loaded or installed,
            "state": "loaded" if loaded else _service_state(spec.service),
            "size_bytes": size,
            "default_for": (
                "Automatic model selection" if spec.id == CONFIG.llm_model
                else "Selectable specialist Tasks" if spec.task_capable
                else "Hardware interface component"
            ),
            "supported_devices": list(spec.supported_devices),
            "allowed_devices": profile["allowed_devices"],
            "min_gpu_count": spec.min_gpu_count,
            "device_sets": [list(devices) for devices in _device_sets(spec, spec.supported_devices)],
            "assigned_devices": assigned,
            "active_devices": active_devices,
            "gpu_memory_utilization": profile["gpu_memory_utilization"],
            "max_num_seqs": profile["max_num_seqs"],
            "split_mode": profile["split_mode"],
            "last_benchmark": _benchmark_doc(settings["benchmarks"].get(spec.id), spec),
            "task_capable": spec.task_capable,
            "category": "task_reasoning" if spec.task_capable else "realtime_interface",
            "benchmark_kind": spec.benchmark_kind,
            "hardware_assignable": spec.hardware_assignable,
            "source_manifest": sync_model_source(spec.id)["source_path"],
            "provider": spec.provider,
        })
    return rows + (cloud_catalog() if include_cloud else [])


def cloud_catalog() -> list[dict]:
    """Codex, Claude Code and Antigravity session models the installed CLIs currently offer."""
    rows = []
    for provider in cloud.PROVIDERS:
        found = cloud.discover(provider)
        entries = list(found["models"])
        if provider == cloud.CODEX and found["available"]:
            default = found.get("default") or ""
            entries.insert(0, {"name": cloud.DEFAULT,
                               "label": f"Codex default ({default or 'CLI default'})",
                               "description": "Follows the model set in ~/.codex/config.toml",
                               "context_tokens": cloud.CONTEXT_TOKENS[cloud.CODEX]})
        elif provider == cloud.ANTIGRAVITY and found["available"]:
            entries.insert(0, {"name": cloud.DEFAULT,
                               "label": f"Antigravity default ({cloud.ANTIGRAVITY_DEFAULT_FAMILY})",
                               "description": "Google AI Ultra Gemini 4 Neon via signed-in Antigravity CLI",
                               "context_tokens": cloud.CONTEXT_TOKENS[cloud.ANTIGRAVITY],
                               "reasoning_levels": ["low", "medium", "high", "xhigh"]})
        quant_label = (
            "Codex CLI" if provider == cloud.CODEX
            else "Antigravity CLI" if provider == cloud.ANTIGRAVITY
            else "Claude Code"
        )
        effort_map = dict(
            cloud.ANTIGRAVITY_EFFORT if provider == cloud.ANTIGRAVITY else cloud.EFFORT
        )
        for entry in entries:
            spec = _cloud_spec(f"{provider}:{entry['name']}")
            rows.append({
                "id": spec.id, "label": entry["label"],
                "purpose": entry["description"] or spec.purpose,
                "base_url": "", "context_tokens": entry["context_tokens"],
                "max_output_tokens": spec.max_output_tokens, "max_context_tokens": entry["context_tokens"],
                "quantization": quant_label,
                "hardware": spec.hardware,
                "runtime": f"{spec.runtime} · {found['version'] or 'version unknown'}",
                "capabilities": list(spec.capabilities),
                "installed": found["available"], "loaded": False, "available": found["available"],
                "state": "cloud" if found["available"] else "unavailable",
                "error": found["error"], "size_bytes": None,
                "default_for": "Audit optimizer sessions",
                "supported_devices": [], "allowed_devices": [], "min_gpu_count": 0,
                "device_sets": [], "assigned_devices": [], "active_devices": [],
                "gpu_memory_utilization": None, "max_num_seqs": None, "split_mode": None,
                "last_benchmark": None, "task_capable": True, "category": "cloud_session",
                "benchmark_kind": "none", "hardware_assignable": False, "source_manifest": None,
                "provider": provider, "cli_model": spec.cli_model,
                "reasoning_map": effort_map,
                "reasoning_levels": entry.get("reasoning_levels", []),
            })
    return rows


def hardware_catalog() -> dict:
    settings = _read_settings()
    model_rows = {row["id"]: row for row in catalog(include_cloud=False)}
    sensors = hardware_sensor_snapshot()
    slots = []
    for device in (CPU_DEVICE, IGPU_DEVICE, *GPU_DEVICES):
        options = [{"id": NONE_COMPONENT, "label": "None", "available": True}]
        if device == IGPU_DEVICE:
            options = [{
                "id": DISPLAY_COMPONENT,
                "label": "USB-C display + VAAPI media",
                "available": True,
            }]
        for model_id, spec in MODELS.items():
            if not spec.hardware_assignable:
                continue
            if device not in spec.supported_devices:
                continue
            row = model_rows[model_id]
            options.append({
                "id": model_id,
                "label": row["label"],
                "available": bool(row["available"] and device in row["allowed_devices"]),
                "linked": spec.min_gpu_count > 1,
            })
        slots.append({
            "id": device,
            "label": DEVICE_LABELS[device],
            "kind": "cpu" if device == CPU_DEVICE else "igpu" if device == IGPU_DEVICE else "gpu",
            "selected": settings["hardware"][device],
            "sensors": sensors.get(device),
            "options": options,
            "note": (
                "No managed CPU inference component is installed."
                if device == CPU_DEVICE else
                "Drives the isolated USB-C interface and accelerates media. No validated ROCm model backend is installed."
                if device == IGPU_DEVICE else
                "Display GPU; free VRAM determines the practical context ceiling."
                if device == RTX_4080_DEVICE else
                "Isolated-display GPU; Gemma is the responsive default."
            ),
        })
    return {
        "policy": "hardware_slots",
        "slots": slots,
        "storage": storage_snapshot(),
    }


async def _systemctl(action: str, *units: str, timeout: float = 45) -> None:
    process = await asyncio.create_subprocess_exec(
        "systemctl", "--user", action, *units,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except (TimeoutError, asyncio.CancelledError) as exc:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
        await process.communicate()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise RuntimeError(f"systemctl {action} timed out for {', '.join(units)}") from None
    if process.returncode:
        detail = (stderr or stdout).decode(errors="replace").strip()
        raise RuntimeError(f"systemctl {action} failed for {', '.join(units)}: {detail}")


async def _active(unit: str) -> bool:
    process = await asyncio.create_subprocess_exec(
        "systemctl", "--user", "is-active", "--quiet", unit,
    )
    return await process.wait() == 0


async def _benchmark_text_sample(
    client: httpx.AsyncClient,
    active: ModelSpec,
) -> dict:
    payload = {
        "model": active.id,
        "messages": [{"role": "user", "content": MODEL_COMPARISON_PROMPT}],
        "max_tokens": min(MODEL_COMPARISON_MAX_TOKENS, active.max_output_tokens),
        "temperature": MODEL_COMPARISON_TEMPERATURE,
        "stream": True,
        "stream_options": {"include_usage": True},
        "chat_template_kwargs": {"enable_thinking": False},
        # Off the Executive's slot, so its prompt cache stays warm.
        **slot_fields(active, TASK_LANE),
    }
    started = time.perf_counter()
    first_text_at: float | None = None
    completion_tokens = 0
    output_parts: list[str] = []
    async with client.stream(
        "POST", f"{active.base_url}/chat/completions", json=payload
    ) as response:
        response.raise_for_status()
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            material = line[5:].strip()
            if not material or material == "[DONE]":
                continue
            try:
                event = json.loads(material)
            except json.JSONDecodeError:
                continue
            usage = event.get("usage")
            if isinstance(usage, dict) and usage.get("completion_tokens") is not None:
                completion_tokens = int(usage["completion_tokens"])
            choices = event.get("choices")
            if not isinstance(choices, list) or not choices:
                continue
            delta = choices[0].get("delta")
            content = delta.get("content") if isinstance(delta, dict) else None
            if isinstance(content, str) and content:
                first_text_at = first_text_at or time.perf_counter()
                output_parts.append(content)
    finished = time.perf_counter()
    if first_text_at is None or not output_parts:
        raise RuntimeError(f"{active.label} benchmark returned no streamed public text")
    if completion_tokens <= 0:
        completion_tokens = max(1, len("".join(output_parts).split()))
    return {
        "ttft_ms": (first_text_at - started) * 1_000,
        "total_seconds": finished - started,
        "completion_tokens": completion_tokens,
    }


async def _benchmark_text_model(active: ModelSpec) -> dict:
    """Measure one OpenAI-compatible model under the common comparison contract."""

    rows: list[dict] = []
    async with httpx.AsyncClient(timeout=900, headers=model_auth_headers()) as client:
        for _ in range(MODEL_COMPARISON_WARMUPS + MODEL_COMPARISON_SAMPLES):
            rows.append(await _benchmark_text_sample(client, active))
    return comparison_result(
        model_id=active.id,
        devices=list(_read_launch(active.id)),
        samples=rows[MODEL_COMPARISON_WARMUPS:],
        tested_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        metrics={"temperature_zero_supported": True},
    )


class _ResidencyRWLock:
    """Writer-preferring asyncio RWLock: concurrent resident inference vs exclusive lifecycle mutations."""

    def __init__(self) -> None:
        self._readers = 0
        self._writer = False
        self._reader_waiters: deque[asyncio.Future] = deque()
        self._writer_waiters: deque[asyncio.Future] = deque()

    def locked(self) -> bool:
        return self._writer or self._readers > 0

    def writer_locked(self) -> bool:
        while self._writer_waiters and self._writer_waiters[0].done():
            self._writer_waiters.popleft()
        return self._writer or bool(self._writer_waiters)

    def try_acquire_reader(self) -> bool:
        if self.writer_locked():
            return False
        self._readers += 1
        return True

    def try_acquire_writer(self) -> bool:
        if self._writer or self._readers > 0 or self.writer_locked():
            return False
        self._writer = True
        return True

    async def acquire_reader(self) -> None:
        if not self.writer_locked():
            self._readers += 1
            return
        fut = asyncio.get_running_loop().create_future()
        self._reader_waiters.append(fut)
        try:
            await fut
        except BaseException:
            if fut.done() and not fut.cancelled():
                self.release_reader()
            else:
                self._wake()
            raise

    def release_reader(self) -> None:
        self._readers = max(0, self._readers - 1)
        if self._readers == 0:
            self._wake()

    async def acquire_writer(self) -> None:
        if not self._writer and self._readers == 0 and not self.writer_locked():
            self._writer = True
            return
        fut = asyncio.get_running_loop().create_future()
        self._writer_waiters.append(fut)
        try:
            await fut
        except BaseException:
            if fut.done() and not fut.cancelled():
                self.release_writer()
            else:
                self._wake()
            raise

    def release_writer(self) -> None:
        self._writer = False
        self._wake()

    def _wake(self) -> None:
        while self._writer_waiters and self._writer_waiters[0].done():
            self._writer_waiters.popleft()
        if self._writer_waiters:
            if not self._writer and self._readers == 0:
                fut = self._writer_waiters.popleft()
                self._writer = True
                fut.set_result(True)
            return
        if self._writer:
            return
        while self._reader_waiters:
            fut = self._reader_waiters.popleft()
            if not fut.done():
                self._readers += 1
                fut.set_result(True)


class _WriterLockProxy:
    """Drop-in exclusive writer view over ``_ResidencyRWLock`` for lifecycle mutations."""

    def __init__(self, rwlock: _ResidencyRWLock) -> None:
        self._rwlock = rwlock

    def locked(self) -> bool:
        return self._rwlock.locked()

    async def acquire(self) -> None:
        await self._rwlock.acquire_writer()

    def release(self) -> None:
        self._rwlock.release_writer()

    async def __aenter__(self) -> None:
        await self._rwlock.acquire_writer()

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self._rwlock.release_writer()


class _HardwareModelRuntime:
    def __init__(self) -> None:
        self._rwlock = _ResidencyRWLock()
        # Exclusive writer proxy preserves every lifecycle mutation lock (start/stop/resize/settings).
        self.lock = _WriterLockProxy(self._rwlock)
        self._lane_locks: dict[str, asyncio.Lock] = {}
        self.health_client: httpx.Client | None = None
        self._active_leases: dict[str, int] = {}
        self.prefill_task: asyncio.Task | None = None
        self.switching = False
        self.reconciliation_pending = False
        # Incremented by every residency action; with the default target it
        # identifies whether the last reconciliation still describes the state.
        self.residency_generation = 0
        self._reconciled_state: tuple | None = None
        self.device_reservations: dict[str, tuple[str, ...]] = {}
        self._reservation_yielders: dict[str, Callable[[], Awaitable[None]]] = {}
        self._work_requests = 0
        self._activity_listeners: set[Callable[[bool], None]] = set()
        self.gpu_memory = GpuMemory()
        self._memory_plans: dict[tuple, dict[str, int]] = {}
        self._memory_plan_lock = threading.RLock()
        self._memory_refresh_lock = asyncio.Lock()
        self._reservation_processes: dict[str, tuple[int, float]] = {}
        # (model, lane) pairs already checked for a slot restore since start, the
        # pending idle save after a standby warm and each lane's last saved identity.
        self._slot_checked: set[tuple[str, str]] = set()
        self._slot_save_task: asyncio.Task | None = None
        self._slot_saved: dict[str, tuple] = {}
        # Slot leases: the running lanes (lane -> hand-off file or None), in lease order; the
        # pending lane reconciliation; the slot count of a relaunch in progress (turns are
        # refused meanwhile); and the model lifecycle subscribers.
        self._lanes: dict[str, str | None] = dict.fromkeys(BASE_LANES)
        self._lanes_open = False
        self._lanes_dirty = False
        self._lanes_error: str | None = None
        self._lane_task: asyncio.Task | None = None
        self.resizing: int | None = None
        self._relaunch_quiet: set[str] = set()  # Background callers already logged this relaunch.
        self._relaunch_notifier: Callable[[str, int, int], Awaitable[None]] | None = None

    @property
    def running_model(self) -> str | None:
        for model_id, count in self._active_leases.items():
            if count > 0:
                return model_id
        return None

    @running_model.setter
    def running_model(self, value: str | None) -> None:
        if value is None:
            self._active_leases.clear()
        else:
            self._active_leases[value] = max(1, self._active_leases.get(value, 0))

    def lane_lock(self, lane: str) -> asyncio.Lock:
        """Per-slot lock serializing concurrent HTTP requests targeting the same llama.cpp slot."""
        lock = self._lane_locks.get(lane)
        if lock is None:
            lock = asyncio.Lock()
            self._lane_locks[lane] = lock
        return lock

    @property
    def work_requested(self) -> bool:
        return self._work_requests > 0

    def subscribe_activity(self, listener: Callable[[bool], None]) -> Callable[[], None]:
        """Notify optional standby clients at work boundaries, without polling."""
        self._activity_listeners.add(listener)
        return lambda: self._activity_listeners.discard(listener)

    def _notify_activity(self) -> None:
        for listener in tuple(self._activity_listeners):
            with contextlib.suppress(Exception):
                listener(self.work_requested)

    async def _admit_memory(self, spec: ModelSpec, devices: object = None) -> tuple[str, ...]:
        await self.refresh_memory_plans([spec])
        selected = await asyncio.to_thread(self._pick_devices, spec, devices)
        # Reclaim Edge and verify the projected capacity before interrupting
        # Wake. A rejected admission never drains the speech worker.
        await self._prepare_memory(spec, selected)
        return selected

    async def _yield_reservations(self, spec: ModelSpec, selected: tuple[str, ...]) -> None:
        await self.cancel_prefill()
        if self._reservation_yielders:
            selected = set(selected)
            for owner, release in tuple(self._reservation_yielders.items()):
                if selected.intersection(self.device_reservations.get(owner, ())):
                    # The speech owner drains its worker before releasing
                    # its GPU. Never invoke it under the model lock.
                    await release()

    async def _begin_work(self, spec: ModelSpec, devices: object = None, *,
                          resident: tuple[str, ...] | None = None) -> None:
        # The settled resident default already holds its memory; it needs no
        # admission estimate, fresh measurement or Edge reclamation.
        selected = resident if resident is not None else await self._admit_memory(spec, devices)
        self._work_requests += 1
        self._notify_activity()
        try:
            await self._yield_reservations(spec, selected)
        except BaseException:
            self._end_work()
            raise

    def _end_work(self) -> None:
        self._work_requests -= 1
        self._notify_activity()

    def _reserved_devices(self, *, excluding: str | None = None) -> set[str]:
        return {
            device
            for owner, devices in self.device_reservations.copy().items()
            if owner != excluding
            for device in devices
        }

    def set_reservation_yielder(self, owner: str,
                               release: Callable[[], Awaitable[None]] | None) -> None:
        """Change only an existing owner's standby policy on the event loop."""
        if owner not in self.device_reservations:
            return
        if release is None:
            self._reservation_yielders.pop(owner, None)
        else:
            self._reservation_yielders[owner] = release

    def set_reservation_process(self, owner: str, pid: int) -> None:
        """The component owner attests the exact process it can drain."""
        if owner not in self.device_reservations:
            raise ValueError("GPU process needs its owner's existing reservation")
        self._reservation_processes[owner] = process_identity(pid)

    @staticmethod
    def _memory_script(spec: ModelSpec) -> Path:
        return CONFIG.product_root / "scripts" / {EXECUTIVE_MODEL: "llm.sh"}[spec.id]

    def _memory_plan(self, spec: ModelSpec, devices: tuple[str, ...]) -> dict[str, int] | None:
        profile = _read_settings()["models"][spec.id]
        try:
            key = vram_plan.plan_key(spec, profile, devices, self._memory_script(spec))
        except OSError:
            return None
        with self._memory_plan_lock:
            return self._memory_plans.get(key)

    @staticmethod
    async def _memory_operation(callback, *args):
        operation = asyncio.create_task(asyncio.to_thread(callback, *args))
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            # NVML/fit-print and a pidfd signal/wait have bounded native work.
            # Repeated cancellation must still join that work before teardown.
            while not operation.done():
                try:
                    await asyncio.shield(operation)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            with contextlib.suppress(Exception):
                operation.result()
            raise

    async def refresh_memory_plans(self, specs: list[ModelSpec] | None = None) -> None:
        """Estimate changed profiles off the event loop, on existing work edges."""
        async with self._memory_refresh_lock:
            settings = _read_settings()
            for spec in specs or [configured_spec(key) for key in MODELS]:
                if not _installed(spec)[0]:
                    continue
                profile = settings["models"][spec.id]
                for devices in _device_sets(spec, profile["allowed_devices"]):
                    try:
                        key = vram_plan.plan_key(spec, profile, devices, self._memory_script(spec))
                        with self._memory_plan_lock:
                            if key in self._memory_plans:
                                continue
                        rows = await self._memory_operation(self.gpu_memory.snapshot)
                        if not set(devices).issubset(rows):
                            continue
                        # CUDA's estimator aborts when a selected GPU is nearly full.
                        if any(rows[device].free_mib < 1024 for device in devices):
                            continue
                        amounts = await self._memory_operation(vram_plan.estimate, spec, profile, devices)
                        with self._memory_plan_lock:
                            # Keep only the current profile for this model/layout.
                            self._memory_plans = {k: v for k, v in self._memory_plans.items()
                                                  if k[:2] != key[:2]}
                            self._memory_plans[key] = amounts
                    except (OSError, ValueError, subprocess.SubprocessError, pynvml.NVMLError) as exc:
                        print(f"[models] {spec.id} memory plan unavailable: {exc}")

    def _memory_error(self, spec: ModelSpec, devices: tuple[str, ...], *,
                      managed: bool = True, edge: bool = True, fresh: bool = False):
        try:
            rows = self.gpu_memory.snapshot(fresh=fresh)
        except (OSError, pynvml.NVMLError):
            return ModelMemoryUnavailable(spec, [devices], detail="current VRAM measurement unavailable")
        if not set(devices).issubset(rows):
            return ModelMemoryUnavailable(spec, [devices], detail="selected GPU measurement unavailable")
        if (_read_launch(spec.id) == devices and any(
                p.unit == spec.service for d in devices for p in rows[d].processes)
                and _healthy(spec, timeout=0.75)):
            return None  # The selected resident model already owns its buffers.
        plan = self._memory_plan(spec, devices)
        if plan is None:
            return ModelMemoryUnavailable(spec, [devices], detail="measuring this model profile")
        units = {candidate.service for candidate in MODELS.values() if candidate.service}
        reservations = self.device_reservations.copy()
        yieldable = {(identity, device)
                     for owner, identity in self._reservation_processes.copy().items()
                     if owner in self._reservation_yielders
                     for device in reservations.get(owner, ())}
        capacities = {}
        for device in devices:
            row = rows[device]
            # Credit only allocations the selected-device release path can drain.
            owned = [p for p in row.processes if managed and (
                p.unit in units or ((p.pid, p.started), device) in yieldable)]
            reclaimable = sum(p.mib for p in owned)
            edge_mib = sum(self.gpu_memory.edge_reclaimable(p) for p in row.processes) if edge else 0
            capacities[device] = {"required_mib": plan[device], "free_mib": row.free_mib,
                                  "managed_reclaimable_mib": reclaimable,
                                  "edge_reclaimable_mib": edge_mib,
                                  "available_mib": max(0, min(row.total_mib, row.free_mib + reclaimable + edge_mib))}
        if any(v["available_mib"] < v["required_mib"] for v in capacities.values()):
            return ModelMemoryUnavailable(spec, [devices], capacities)
        return None

    async def _prepare_memory(self, spec: ModelSpec, devices: tuple[str, ...], *,
                              managed: bool = True) -> None:
        def measure(edge: bool):
            # NVML and the health probe stay off the event loop.
            return asyncio.to_thread(self._memory_error, spec, devices,
                                     managed=managed, edge=edge, fresh=True)
        error = await measure(False)
        if error is None:
            return
        # Only attempt Edge reclamation if that bounded release can make this
        # exact profile fit. Other desktop applications are never terminated.
        if await measure(True) is not None:
            raise error
        pids = await self._memory_operation(self.gpu_memory.reclaim_edge, devices)
        if pids:
            from ..execution import trace as action_trace
            action_trace.emit("status", "Recycled Edge GPU helper for model admission",
                              [spec.label, f"GPU helper processes: {', '.join(map(str, pids))}"])
        error = await measure(False)
        if error is not None:
            raise error

    async def _wait_ready(self, spec: ModelSpec, devices: tuple[str, ...]) -> None:
        deadline = asyncio.get_running_loop().time() + 900
        async with httpx.AsyncClient(timeout=2) as client:
            while asyncio.get_running_loop().time() < deadline:
                try:
                    response = await client.get(spec.base_url.removesuffix("/v1") + "/health")
                    if response.status_code == 200:
                        return
                except httpx.HTTPError:
                    pass
                if spec.service and not await _active(spec.service):
                    error = await asyncio.to_thread(self._memory_error, spec, devices,
                                                    managed=False, edge=False, fresh=True)
                    if error is not None:
                        raise error
                    raise RuntimeError(f"{spec.service} stopped before the model became ready")
                await asyncio.sleep(1)
        raise RuntimeError(f"{spec.label} did not become ready within 15 minutes")

    @staticmethod
    def _verify_install(spec: ModelSpec) -> None:
        installed, _size = _installed(spec)
        if not installed or not spec.service:
            raise RuntimeError(f"{spec.id} is not installed")

    async def _restore_slot(self, spec: ModelSpec, lane: str = EXECUTIVE_LANE) -> int | None:
        """Load the lane's saved cache into its leased slot while empty (a fresh model process).

        Returns the restored token count, or None when nothing was restored.
        """
        slot = LEASES.slots.get(lane)
        if slot is None or (spec.id, lane) in self._slot_checked:
            return None
        self._slot_checked.add((spec.id, lane))
        name = _slot_file(spec, lane)
        if name is None or not (MODEL_SLOT_DIR / name).is_file():
            return None
        slots = await _slot_request(spec, "GET", timeout=5)
        if not isinstance(slots, list) or len(slots) <= slot or slots[slot].get("n_cached_tokens") != 0:
            return None
        started = time.monotonic()
        result = await _slot_request(spec, "POST", f"/{slot}?action=restore", {"filename": name})
        if not isinstance(result, dict):
            return None
        print(f"[models] {spec.id} slot {slot} ({lane}) restored: {result.get('n_restored')} tokens "
              f"in {time.monotonic() - started:.2f} s")
        return int(result.get("n_restored") or 0)

    async def _save_slot(self, spec: ModelSpec, lane: str = EXECUTIVE_LANE, *, force: bool = False) -> None:
        """Persist the lane's slot unless it is unchanged or saved within the interval."""
        slot = LEASES.slots.get(lane)
        name = _slot_file(spec, lane)
        if slot is None or name is None or not await _probe(spec):
            return
        slots = await _slot_request(spec, "GET", timeout=5)
        if not isinstance(slots, list) or len(slots) <= slot or not slots[slot].get("n_cached_tokens"):
            return
        identity = (name, slots[slot]["n_cached_tokens"])
        last, saved_at = self._slot_saved.get(lane, (None, 0.0))
        if last is None:
            # A fresh Harness: the file on disk is the last save, so development
            # restarts do not rewrite each slot's hundreds of MiB every time.
            with contextlib.suppress(OSError):
                age = max(0.0, time.time() - (MODEL_SLOT_DIR / name).stat().st_mtime)
                saved_at = time.monotonic() - age
        if identity == last or (not force and time.monotonic() - saved_at < MODEL_SLOT_SAVE_INTERVAL):
            return
        MODEL_SLOT_DIR.mkdir(parents=True, exist_ok=True)
        partial = MODEL_SLOT_DIR / (name + ".tmp")
        result = await _slot_request(spec, "POST", f"/{slot}?action=save",
                                     {"filename": partial.name, "checkpoints": MODEL_SLOT_CHECKPOINTS})
        try:
            if not isinstance(result, dict):
                partial.unlink(missing_ok=True)
                # An engine without --slot-save-path retries only after the interval.
                self._slot_saved[lane] = (last, time.monotonic())
                return
            partial.replace(MODEL_SLOT_DIR / name)
            for old in MODEL_SLOT_DIR.glob(f"{spec.id}-*.bin"):
                # Older saves of this lane, and the per-slot files before slot leases.
                if old.name != name and (_lane_of(old.name) == _lane_of(name)
                                         or re.fullmatch(r"slot\d+", _lane_of(old.name))):
                    old.unlink(missing_ok=True)
        except OSError as exc:
            print(f"[models] {spec.id} slot file update failed: {exc!r}")
            return
        self._slot_saved[lane] = (identity, time.monotonic())
        timings = result.get("timings") or {}
        print(f"[models] {spec.id} slot {slot} ({lane}) saved: {result.get('n_saved')} tokens, "
              f"{(result.get('n_written') or 0) / 2**20:.0f} MiB in {timings.get('save_ms', 0):.0f} ms")

    def _schedule_slot_save(self, spec: ModelSpec) -> None:
        """Save after a standby warm once the engine has stayed idle."""
        if _slot_file(spec) is None:
            return
        if self._slot_save_task is not None:
            self._slot_save_task.cancel()

        async def save_when_idle() -> None:
            await asyncio.sleep(MODEL_SLOT_SAVE_IDLE)
            if self.lock.locked() or self.work_requested:
                return
            async with self.lock:
                for lane in LEASES.saved_lanes():
                    await self._save_slot(spec, lane)

        self._slot_save_task = asyncio.create_task(save_when_idle())

    async def _stop(self, spec: ModelSpec) -> None:
        invalidate_probe(spec.id)
        if spec.service and (await _active(spec.service) or await _probe(spec, fresh=True)):
            self.residency_generation += 1
            with contextlib.suppress(Exception):
                for lane in LEASES.saved_lanes():
                    await self._save_slot(spec, lane, force=True)
            await _systemctl("stop", spec.service, timeout=120)
            invalidate_probe(spec.id)
            self._slot_checked = {key for key in self._slot_checked if key[0] != spec.id}
        if await _probe(spec, fresh=True):
            raise RuntimeError(f"unmanaged {spec.id} process remained after stopping {spec.service}")

    async def _start(self, spec: ModelSpec, devices: tuple[str, ...]) -> None:
        self._verify_install(spec)
        profile = _read_settings()["models"][spec.id]
        if _launch_matches(spec.id, devices, profile) and await _probe(spec, fresh=True):
            if spec.service and not await _active(spec.service):
                raise RuntimeError(f"{spec.id} is running outside {spec.service}")
            # A model started outside this Harness (e.g. after the WoW lease) starts cold.
            for lane in LEASES.saved_lanes():
                await self._restore_slot(spec, lane)
            return
        # Settings/default residency can start a model without a Task lease.
        # Refresh the exact profile before stopping or loading its service.
        self.residency_generation += 1
        invalidate_probe(spec.id)
        await self.refresh_memory_plans([spec])
        if await _probe(spec, fresh=True) or (spec.service and await _active(spec.service)):
            await self._stop(spec)
        profile = _read_settings()["models"][spec.id]
        await self._prepare_memory(spec, devices, managed=False)
        _write_launch(spec, devices, profile)
        await _systemctl("start", spec.service, timeout=60)
        await self._wait_ready(spec, devices)
        invalidate_probe(spec.id)
        self._slot_checked = {key for key in self._slot_checked if key[0] != spec.id}
        for lane in LEASES.saved_lanes():
            await self._restore_slot(spec, lane)

    @staticmethod
    def _desired_models(settings: dict) -> dict[str, tuple[str, ...]]:
        desired: dict[str, list[str]] = {}
        for device in GPU_DEVICES:
            component = settings["hardware"].get(device)
            if component in MODELS:
                desired.setdefault(component, []).append(device)
        clean: dict[str, tuple[str, ...]] = {}
        for model_id, devices in desired.items():
            spec = MODELS[model_id]
            allowed = settings["models"][model_id]["allowed_devices"]
            selected = tuple(device for device in GPU_DEVICES if device in devices and device in allowed)
            if selected in _device_sets(spec, allowed):
                clean[model_id] = selected
        return clean

    def _default_target(self, settings: dict) -> dict[str, tuple[str, ...]]:
        return {
            model_id: devices
            for model_id, devices in self._desired_models(settings).items()
            if not set(devices) & self._reserved_devices()
        }

    async def _reconcile_defaults(self, *, strict: bool = False) -> None:
        self.reconciliation_pending = True
        settings = _read_settings()
        desired = self._default_target(settings)
        for model_id, base_spec in MODELS.items():
            service_active = bool(base_spec.service and await _active(base_spec.service))
            if not service_active and not await _probe(base_spec):
                continue
            if (model_id not in desired
                    or not _launch_matches(model_id, desired[model_id], settings["models"][model_id])):
                await self._stop(base_spec)
        for model_id, devices in desired.items():
            spec = configured_spec(model_id)
            installed, _size = _installed(spec)
            if not installed:
                if strict:
                    raise RuntimeError(f"{spec.label} is not installed")
                continue
            await self._start(spec, devices)
        self._reconciled_state = (self.residency_generation, desired)
        self.reconciliation_pending = False

    def _settled_since_reconciliation(self) -> bool:
        """No residency action or default-target change since the last success."""
        try:
            return self._reconciled_state == (
                self.residency_generation, self._default_target(_read_settings()))
        except Exception:
            return False

    def _resident_layout(self, spec: ModelSpec, devices: object = None) -> tuple[str, ...] | None:
        """The settled default layout already serving this exact model, if any.

        Only an unchanged reconciliation qualifies.
        """
        if devices is not None or not self._settled_since_reconciliation():
            return None
        layout = self._reconciled_state[1].get(spec.id)
        try:
            if not layout or _read_launch(spec.id) != layout:
                return None
        except Exception:
            return None
        return layout

    def invalidate_residency(self) -> None:
        """A failed provider connection voids the settled resident fast path."""
        self._reconciled_state = None
        # The provider may have restarted cold; the next activation checks its slot.
        self._slot_checked.clear()

    def _unreserved_layouts(
        self, spec: ModelSpec, override: object = None,
    ) -> list[tuple[str, ...]]:
        """One reservation check for scheduler admission and locked activation."""
        profile = _read_settings()["models"][spec.id]
        allowed = tuple(device for device in profile["allowed_devices"] if device in spec.supported_devices)
        layouts = _device_sets(spec, allowed)
        if override is not None:
            if (not isinstance(override, list) or not override
                    or any(not isinstance(device, str) for device in override)
                    or len(override) != len(set(override))
                    or any(device not in allowed for device in override)):
                raise ValueError("model devices must name each allowed GPU exactly once")
            requested = tuple(device for device in GPU_DEVICES if device in override)
            if requested not in layouts:
                valid = [" + ".join(devices) for devices in layouts]
                raise ValueError(
                    f"{spec.label} supports a layout from: "
                    f"{', '.join(valid) or 'no current GPU layout'}"
                )
            layouts = [requested]
        if not layouts:
            raise ValueError(f"{spec.label} has no valid configured GPU layout")
        # task.create can ask from its Tool thread while Realtime changes the
        # reservation on the event loop. Use one snapshot for decision/evidence.
        # Yieldable standby reservations permit admission; _begin_work drains
        # their owners before the selected model can touch the hardware.
        reservations = {owner: devices for owner, devices in self.device_reservations.copy().items()
                        if owner not in self._reservation_yielders}
        reserved = set(itertools.chain.from_iterable(reservations.values()))
        candidates = [devices for devices in layouts if not set(devices) & reserved]
        if not candidates:
            raise ModelResourceUnavailable(spec, layouts, reservations)
        return candidates

    def check_resources(self, spec: ModelSpec, devices: object = None) -> None:
        """Read current capacity without changing services or reclaiming Edge."""
        self._memory_layouts(spec, self._unreserved_layouts(spec, devices))

    def _memory_layouts(self, spec: ModelSpec, candidates: list[tuple[str, ...]]) -> list[tuple[str, ...]]:
        available, errors = [], []
        for layout in candidates:
            error = self._memory_error(spec, layout)
            if error is None:
                available.append(layout)
            else:
                errors.append(error)
        if not available:
            raise errors[0]
        return available

    def _pick_devices(self, spec: ModelSpec, override: object = None) -> tuple[str, ...]:
        available = self._memory_layouts(spec, self._unreserved_layouts(spec, override))
        # Prefer the Hardware-assigned layout: a Task lease then never reloads
        # the default model onto a smaller GPU set and back afterwards.
        assigned = self._desired_models(_read_settings()).get(spec.id)
        return assigned if assigned in available else available[0]

    async def _activate_task_model(self, spec: ModelSpec, devices: tuple[str, ...]) -> None:
        await asyncio.to_thread(self.check_resources, spec, list(devices))
        if self._reserved_devices().intersection(devices):
            raise ModelResourceUnavailable(spec, [devices], self.device_reservations.copy())
        await self._start(spec, devices)

    @asynccontextmanager
    async def resident_prefill(self, spec: ModelSpec, *, load_if_idle: bool = False):
        """Borrow resident capacity via shared reader; upgrade to writer only for idle cold load."""
        if self._rwlock.writer_locked() or self.resizing is not None:
            yield False
            return
        if load_if_idle and self.work_requested:
            yield False
            return
        held_writer = False
        if not self._rwlock.try_acquire_reader():
            yield False
            return
        self.prefill_task = asyncio.current_task()
        try:
            try:
                layout = _read_launch(spec.id)
                resident = (layout in self._unreserved_layouts(spec)
                            and not self._reserved_devices().intersection(layout))
            except (ValueError, ModelResourceUnavailable):
                resident = False
            healthy = resident and await _probe(spec)
            if not healthy and load_if_idle:
                self._rwlock.release_reader()
                if not self._rwlock.try_acquire_writer():
                    yield False
                    return
                held_writer = True
                try:
                    selected = await asyncio.to_thread(self._pick_devices, spec)
                    self.switching = True
                    await self._activate_task_model(spec, selected)
                    healthy = True
                except ModelResourceUnavailable:
                    healthy = False
                finally:
                    self.switching = False
            if healthy:
                for lane in LEASES.saved_lanes():
                    await self._restore_slot(spec, lane)
            yield healthy
            if healthy and load_if_idle:
                self._schedule_slot_save(spec)
        finally:
            self.prefill_task = None
            if held_writer:
                self._rwlock.release_writer()
            else:
                self._rwlock.release_reader()

    async def cancel_prefill(self) -> None:
        task = self.prefill_task
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    @asynccontextmanager
    async def lease(self, spec: ModelSpec, devices: object = None):
        # A failed lane reconciliation stays pending until real demand gives it
        # another opportunity; never spin a retry loop after a load failure.
        if (spec.id == EXECUTIVE_MODEL and self._lanes_open and self._lanes_dirty
                and spec.id in self._default_target(_read_settings())
                and (self._lane_task is None or self._lane_task.done())):
            self._schedule_lanes()
            await asyncio.shield(self._lane_task)
            if self._lanes_dirty:
                if self._lanes_error:
                    raise RuntimeError(f"Model slot reconciliation failed ({self._lanes_error})")
                raise ModelSlotsResizing(spec, min(len(self._lanes), MAX_SLOTS))
        if self.resizing is not None and spec.id == EXECUTIVE_MODEL:
            task = self._lane_task
            if task is not None and not task.done():
                with contextlib.suppress(TimeoutError, Exception):
                    await asyncio.wait_for(asyncio.shield(task), SLOT_RELAUNCH_WAIT_SECS)
            if self.resizing is not None:
                raise ModelSlotsResizing(spec, self.resizing)
        # Steady state: the reconciled default model already serves this lease.
        # One cached off-loop health probe replaces memory admission, device selection
        # and the per-model service scan; settled resident turns take a shared reader
        # so independent llama.cpp slots run concurrently without blocking across Tool I/O.
        resident = self._resident_layout(spec, devices)
        if resident is not None and not await _probe(spec):
            resident = None
        await self._begin_work(spec, devices, resident=resident)
        held_writer = False
        try:
            wants_reader = (resident is not None
                            and (spec.id != EXECUTIVE_MODEL or not self._lanes_dirty))
            if wants_reader:
                await self._rwlock.acquire_reader()
                if (self._resident_layout(spec, devices) != resident
                        or (spec.id == EXECUTIVE_MODEL and self._lanes_dirty)):
                    # Residency or lane topology changed while waiting; upgrade to exclusive writer.
                    self._rwlock.release_reader()
                    resident = None
                    await self._yield_reservations(spec, await self._admit_memory(spec, devices))
                    await self._rwlock.acquire_writer()
                    held_writer = True
            else:
                await self._rwlock.acquire_writer()
                held_writer = True
                if resident is not None and self._resident_layout(spec, devices) != resident:
                    self._rwlock.release_writer()
                    held_writer = False
                    resident = None
                    await self._yield_reservations(spec, await self._admit_memory(spec, devices))
                    await self._rwlock.acquire_writer()
                    held_writer = True
        except BaseException:
            self._end_work()
            raise
        activation_attempted = False
        cancelled = False
        counted = False
        try:
            if resident is None:
                selected = await asyncio.to_thread(self._pick_devices, spec, devices)
                self.switching = True
                activation_attempted = True
                self.reconciliation_pending = True
                await self._activate_task_model(spec, selected)
            else:
                activation_attempted = True
            if held_writer and spec.id == EXECUTIVE_MODEL and self._lanes_dirty:
                # An explicitly selected Task may load a deliberately nonresident
                # model. Publish its deferred lane demand only after activation.
                healthy = await _probe(spec, fresh=True)
                wanted = dict(self._lanes)
                count = min(len(wanted), MAX_SLOTS)
                if _served_slots(spec) != count or not healthy:
                    self._schedule_lanes()
                    raise ModelSlotsResizing(spec, count)
                LEASES.assign(wanted, count)
                for lane in LEASES.saved_lanes():
                    await self._restore_slot(spec, lane)
                self._lanes_dirty = self._lanes != wanted
                self._lanes_error = None
            self._active_leases[spec.id] = self._active_leases.get(spec.id, 0) + 1
            counted = True
            if held_writer:
                self.switching = False
            yield configured_spec(spec.id)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            if counted:
                rem = self._active_leases.get(spec.id, 0) - 1
                if rem <= 0:
                    self._active_leases.pop(spec.id, None)
                else:
                    self._active_leases[spec.id] = rem
            try:
                # STOP must not begin another long model load. Shared reader leases
                # served the settled resident default unchanged and need no reconciliation.
                if (held_writer and activation_attempted and not cancelled
                        and not asyncio.current_task().cancelling()):
                    if self._settled_since_reconciliation():
                        self.reconciliation_pending = False
                    else:
                        self.switching = True
                        with contextlib.suppress(Exception):
                            await self._reconcile_defaults()
                            self.reconciliation_pending = False
            finally:
                if held_writer:
                    self.switching = False
                    self._rwlock.release_writer()
                else:
                    self._rwlock.release_reader()
                self._end_work()

    async def initialize(self) -> list[dict]:
        if self.health_client is None:
            self.health_client = httpx.Client(timeout=0.75, trust_env=False)
        model_events = sync_model_sources()
        await self.refresh_memory_plans()
        async with self.lock:
            self.switching = True
            try:
                settings = _read_settings()
                _write_settings(settings)
                try:
                    await self._reconcile_defaults()
                except ModelMemoryUnavailable as exc:
                    # Non-model API routes remain useful while another application owns the GPU.
                    print(f"[models] default residency deferred: {exc}")
            finally:
                self.switching = False
            # A previous Harness's leases are stale; an external client holding a
            # hand-off file keeps its lease. Use the served count now; open_lanes()
            # applies the complete core lane set.
            self._lanes.update(LEASES.clear_stale())
            spec = MODELS[EXECUTIVE_MODEL]
            LEASES.assign(self._lanes, _served_slots(spec) or len(self._lanes))
        return model_events

    # Slot leases ---------------------------------------------------------
    def want_lane(self, lane: str, handoff: str | None = None) -> None:
        """A lane starts running: lease it a slot (relaunching for the new count if needed)."""
        if lane in self._lanes and self._lanes[lane] == handoff:
            return
        self._lanes[lane] = handoff
        self._schedule_lanes()

    def drop_lane(self, lane: str) -> None:
        """A lane stopped: release its slot (relaunching for the new count)."""
        if lane in BASE_LANES or lane not in self._lanes:
            return
        del self._lanes[lane]
        self._schedule_lanes()

    def set_lanes(self, prefix: str, lanes: list[str]) -> None:
        """Replace every non-base running lane that starts with ``prefix`` by ``lanes``, keeping order."""
        current = [lane for lane in self._lanes if lane.startswith(prefix) and lane not in BASE_LANES]
        desired = [lane for lane in lanes if lane not in BASE_LANES]
        if current == desired:
            return
        for lane in current:
            if lane not in desired:
                del self._lanes[lane]
        for lane in desired:
            self._lanes.setdefault(lane, None)
        self._schedule_lanes()

    def lanes(self, prefix: str = "") -> list[str]:
        return [lane for lane in self._lanes if lane.startswith(prefix)]

    def set_relaunch_notifier(self, notifier: Callable[[str, int, int], Awaitable[None]] | None) -> None:
        """``notifier(phase, served, count)`` runs before ("before") and after ("after") a relaunch."""
        self._relaunch_notifier = notifier

    def open_lanes(self) -> None:
        """Startup has added every running lane: apply the set (one relaunch at most)."""
        self._lanes_open = True
        self._schedule_lanes()

    def _schedule_lanes(self) -> None:
        self._lanes_dirty = True
        if self._lanes_open and (self._lane_task is None or self._lane_task.done()):
            self._lane_task = asyncio.get_running_loop().create_task(
                self._apply_lanes_loop(), name="obsidience-model-slot-lanes")

    async def _apply_lanes_loop(self) -> None:
        # Changes during a relaunch only mark the set dirty: the next pass uses the final set.
        while self._lanes_dirty:
            self._lanes_dirty = False
            try:
                applied = await self._apply_lanes()
                if not applied:
                    # Intentional offline/reserved residency keeps demand for
                    # the next owner event, without a background retry loop.
                    self._lanes_dirty = True
                    return
            except asyncio.CancelledError:
                self._lanes_dirty = True
                self.reconciliation_pending = True
                raise
            except Exception as exc:
                self._lanes_dirty = True
                self._lanes_error = type(exc).__name__
                self.reconciliation_pending = True
                print(f"[models] slot lanes not applied: {exc!r}")
                return
            self._lanes_error = None

    async def _notify_relaunch(self, phase: str, served: int, count: int) -> None:
        if self._relaunch_notifier is not None:
            try:
                await asyncio.wait_for(self._relaunch_notifier(phase, served, count), 10)
            except Exception as exc:
                print(f"[models] slot relaunch {phase} notice failed: {exc!r}")

    async def _apply_lanes(self) -> bool:
        spec = MODELS[EXECUTIVE_MODEL]
        self._relaunch_quiet.clear()
        started = time.monotonic()
        relaunched = False
        try:
            async with self.lock:
                healthy = await _probe(spec)
                wanted = dict(self._lanes)
                count = min(len(wanted), MAX_SLOTS)
                served = _served_slots(spec)
                settings = _read_settings()
                if spec.id not in self._default_target(settings):
                    # A reservation or owner selection deliberately keeps this
                    # model offline. Record demand, but publish no unserved IDs.
                    self.switching = True
                    await self._reconcile_defaults()
                    if await _probe(spec) or (spec.service and await _active(spec.service)):
                        raise RuntimeError("slot residency did not become offline")
                    wanted = dict(self._lanes)
                    settings = _read_settings()
                    settings["models"][spec.id]["max_num_seqs"] = min(len(wanted), MAX_SLOTS)
                    _write_settings(settings)
                    LEASES.assign({}, 0)
                    return False
                if healthy and count == served:
                    released = [lane for lane in LEASES.saved_lanes() if lane not in wanted]
                    for lane in released:
                        with contextlib.suppress(Exception):
                            await self._save_slot(spec, lane, force=True)
                    # Cache saving can yield to a new demand event too.
                    if released:
                        healthy = await _probe(spec)
                    wanted = dict(self._lanes)
                    count = min(len(wanted), MAX_SLOTS)
                    served = _served_slots(spec)
                    if healthy and count == served:
                        LEASES.assign(wanted, count)
                        for lane in LEASES.saved_lanes():
                            await self._restore_slot(spec, lane)
                        return True
                self.resizing = count
                await self._notify_relaunch("before", served, count)
                healthy = await _probe(spec)
                wanted = dict(self._lanes)
                count = min(len(wanted), MAX_SLOTS)
                if healthy and count == served:
                    # Demand may return to the served count during the notice.
                    LEASES.assign(wanted, count)
                    for lane in LEASES.saved_lanes():
                        await self._restore_slot(spec, lane)
                    return True
                self.switching = True
                self.residency_generation += 1
                if healthy or (spec.service and await _active(spec.service)):
                    await self._stop(spec)  # saves matching-layout caches before stopping
                # Cache saves and service shutdown yield. Commit latest demand
                # only after the old engine can no longer consume the new IDs.
                wanted = dict(self._lanes)
                count = min(len(wanted), MAX_SLOTS)
                self.resizing = count
                print(f"[models] slot relaunch: {served} -> {count} slots for {list(wanted)}")
                settings = _read_settings()
                settings["models"][spec.id]["max_num_seqs"] = count
                _write_settings(settings)
                LEASES.assign({}, 0)
                self.reconciliation_pending = True
                await self._reconcile_defaults()
                if not await _probe(spec) or _served_slots(spec) != count:
                    raise RuntimeError("slot relaunch readiness did not match demand")
                latest = dict(self._lanes)
                if latest != wanted:
                    self._lanes_dirty = True
                LEASES.assign(latest, count)
                self._slot_checked = {key for key in self._slot_checked if key[0] != spec.id}
                for lane in LEASES.saved_lanes():
                    await self._restore_slot(spec, lane)
                self.reconciliation_pending = False
                relaunched = True
                print(f"[models] slot relaunch done: {count} slots in {time.monotonic() - started:.0f} s")
        finally:
            self.switching = False
            self.resizing = None
        if relaunched:
            await self._notify_relaunch("after", served, count)
        return True

    async def set_hardware(self, device: object, component: object) -> dict:
        device_id = str(device or "")
        component_id = str(component or NONE_COMPONENT)
        if device_id not in {CPU_DEVICE, IGPU_DEVICE, *GPU_DEVICES}:
            raise ValueError("unknown hardware slot")
        if device_id == CPU_DEVICE and component_id != NONE_COMPONENT:
            raise ValueError("no managed CPU inference component is installed")
        if device_id == IGPU_DEVICE:
            if component_id != DISPLAY_COMPONENT:
                raise ValueError("the AMD iGPU is reserved for the live USB-C display and VAAPI media")
            return self.settings()
        if component_id not in {NONE_COMPONENT, DISPLAY_COMPONENT, *MODELS}:
            raise ValueError("unknown hardware component")
        previous_settings = _read_settings()
        settings = json.loads(json.dumps(previous_settings))
        hardware = settings["hardware"]
        old = hardware.get(device_id)
        if old in MODELS and old != component_id:
            # Releasing one GPU keeps the model on the rest while they still
            # form a valid layout; otherwise the whole linked layout clears.
            rest = tuple(gpu for gpu in GPU_DEVICES if gpu != device_id and hardware.get(gpu) == old)
            if rest not in _device_sets(MODELS[old], settings["models"][old]["allowed_devices"]):
                for gpu in rest:
                    hardware[gpu] = NONE_COMPONENT
        if component_id in MODELS:
            spec = MODELS[component_id]
            allowed = settings["models"][component_id]["allowed_devices"]
            if device_id not in allowed:
                raise ValueError(f"{DEVICE_LABELS[device_id]} is not allowed for {spec.label}")
            layouts = [devices for devices in _device_sets(spec, allowed) if device_id in devices]
            if not layouts:
                raise ValueError(f"{DEVICE_LABELS[device_id]} has no valid layout for {spec.label}")
            # Adding a GPU extends the model's current assignment when valid.
            current = {gpu for gpu in GPU_DEVICES if hardware.get(gpu) == component_id}
            selected = min((devices for devices in layouts if current <= set(devices)),
                           key=len, default=None) or min(layouts, key=len)
            for gpu in GPU_DEVICES:
                if hardware.get(gpu) == component_id:
                    hardware[gpu] = NONE_COMPONENT
            for gpu in selected:
                hardware[gpu] = component_id
        else:
            hardware[device_id] = component_id
        async with self.lock:
            self.switching = True
            try:
                _write_settings(settings)
                try:
                    await self._reconcile_defaults(strict=True)
                except Exception:
                    _write_settings(previous_settings)
                    with contextlib.suppress(Exception):
                        await self._reconcile_defaults()
                    raise
            finally:
                self.switching = False
        return self.settings()

    async def update_model(self, model_id: str, payload: dict) -> dict:
        if model_id not in MODELS:
            raise ValueError("unknown model")
        spec = MODELS[model_id]
        cancelled_after_commit = False
        reconciliation_error = None
        async with self.lock:
            # Read the profile only after admission: a waiting operation must
            # not overwrite another owner's intervening settings commit.
            settings = _read_settings()
            profile = settings["models"][model_id]
            previous_profile = json.loads(json.dumps(profile))
            if "allowed_devices" in payload:
                devices = _normalize_devices(payload["allowed_devices"], spec)
                if not _device_sets(spec, devices):
                    raise ValueError(f"{spec.label} has no valid layout on those GPUs")
                profile["allowed_devices"] = devices
            for field, low, high in (
                ("context_tokens", 2_048, spec.max_context_tokens),
                ("max_output_tokens", 256, 32_768),
                ("max_num_seqs", 1, 32),
            ):
                if field in payload:
                    value = int(payload[field])
                    if not low <= value <= high:
                        raise ValueError(f"{field} must be between {low} and {high}")
                    profile[field] = value
            if "gpu_memory_utilization" in payload:
                value = float(payload["gpu_memory_utilization"])
                if not 0.50 <= value <= 0.99:
                    raise ValueError("gpu_memory_utilization must be between 0.50 and 0.99")
                profile["gpu_memory_utilization"] = value
            if "split_mode" in payload:
                if payload["split_mode"] not in SPLIT_MODES:
                    raise ValueError(f"split_mode must be one of: {', '.join(SPLIT_MODES)}")
                profile["split_mode"] = payload["split_mode"]
            if int(profile["max_output_tokens"]) >= int(profile["context_tokens"]):
                raise ValueError("max output must be smaller than context")
            for device in GPU_DEVICES:
                if settings["hardware"].get(device) == model_id and device not in profile["allowed_devices"]:
                    settings["hardware"][device] = NONE_COMPONENT
            self.switching = True
            try:
                self.reconciliation_pending = True
                if await _probe(spec):
                    await self._stop(spec)
                _write_settings(settings)
                configuration_source = record_model_source(model_id, "configuration", {
                    "before": previous_profile,
                    "after": json.loads(json.dumps(profile)),
                })
                # Settings and their Source receipt are now committed. A stop
                # during readiness must not erase that effect or claim ready.
                try:
                    await self._reconcile_defaults()
                    self.reconciliation_pending = False
                except asyncio.CancelledError:
                    cancelled_after_commit = True
                except Exception as exc:
                    # Preserve the committed settings and Source even when
                    # restoring runtime residency fails. This is not a safe
                    # invitation to replay configuration.
                    reconciliation_error = str(exc)
            finally:
                self.switching = False
            result = model_document(model_id)
        result.update({
            "configuration_applied": True,
            "configuration_source": configuration_source,
            "runtime_reconciled": not cancelled_after_commit and reconciliation_error is None,
        })
        if reconciliation_error is not None:
            result["reconciliation_warning"] = (
                "Configuration was saved, but runtime reconciliation failed: "
                + reconciliation_error + ". Runtime readiness remains unverified."
            )
        if cancelled_after_commit:
            result.update({
                "cancellation_requested": True,
                "reconciliation_warning": (
                    "Configuration was saved, but runtime reconciliation was interrupted. "
                    "The new runtime configuration is not verified ready."
                ),
            })
        return result

    async def benchmark(self, model_id: str, devices: object) -> dict:
        if model_id not in MODELS:
            raise ValueError("unknown model")
        spec = configured_spec(model_id)
        requested = list(devices) if isinstance(devices, list) else None
        committed_result = None
        try:
            async with self.lease(spec, requested) as active:
                result = await _benchmark_text_model(active)
                result["model_fingerprint"] = _model_source_identity(active)["fingerprint"]
                result["source_path"] = record_model_source(model_id, "benchmark", result)
                settings = _read_settings()
                settings["benchmarks"][model_id] = result
                _write_settings(settings)
                committed_result = result
        except asyncio.CancelledError:
            if committed_result is None:
                raise
            return {
                **committed_result,
                "cancellation_requested": True,
                "runtime_reconciled": False,
                "reconciliation_warning": (
                    "Benchmark measurements were saved, but default-model reconciliation "
                    "was interrupted. Default residency is not verified restored."
                ),
            }
        return committed_result

    def settings(self) -> dict:
        settings = _read_settings()
        active_models = [spec.id for spec in MODELS.values() if _healthy(spec)]
        return {
            "residency_policy": "hardware_slots",
            "hardware": settings["hardware"],
            "active_models": active_models,
            "task_model": self.running_model,
            "hardware_reservations": {
                owner: list(devices)
                for owner, devices in self.device_reservations.items()
            },
            "switching": self.switching,
            "reconciliation_pending": self.reconciliation_pending,
            "slot_reconciliation_pending": (self._lanes_dirty or self.resizing is not None
                                            or (self._lane_task is not None and not self._lane_task.done())),
            "slot_reconciliation_error": self._lanes_error,
        }

    async def reserve_devices(self, owner: str, devices: tuple[str, ...], *,
                              yield_when_needed: Callable[[], Awaitable[None]] | None = None) -> None:
        """Reserve physical GPUs for a non-model component without blocking Tasks."""

        if not owner or "\x00" in owner or len(owner) > 96:
            raise ValueError("device reservation owner must be bounded text")
        selected = tuple(device for device in GPU_DEVICES if device in devices)
        if not selected or len(selected) != len(devices) or len(devices) != len(set(devices)):
            raise ValueError("device reservation must name known GPUs exactly once")
        async with self.lock:
            if yield_when_needed is not None and self.work_requested:
                raise RuntimeError("standby hardware is needed by active work")
            conflicts = self._reserved_devices(excluding=owner) & set(selected)
            if conflicts:
                raise RuntimeError("requested hardware is already reserved")
            self.switching = True
            try:
                for candidate in MODELS.values():
                    active = bool(candidate.service and await _active(candidate.service))
                    if not active and not await _probe(candidate):
                        continue
                    layout = _read_launch(candidate.id)
                    if not layout or set(layout) & set(selected):
                        await self._stop(candidate)
                self.device_reservations[owner] = selected
                if yield_when_needed is not None:
                    self._reservation_yielders[owner] = yield_when_needed
                else:
                    self._reservation_yielders.pop(owner, None)
            finally:
                self.switching = False

    async def release_devices(self, owner: str) -> None:
        async with self.lock:
            self.switching = True
            try:
                self.device_reservations.pop(owner, None)
                self._reservation_processes.pop(owner, None)
                self._reservation_yielders.pop(owner, None)
                try:
                    await self._reconcile_defaults()
                except ModelMemoryUnavailable as exc:
                    print(f"[models] default residency deferred: {exc}")
            finally:
                self.switching = False
        if self._lanes_dirty:
            self._schedule_lanes()

    async def shutdown(self) -> None:
        if self._lane_task is not None:
            self._lane_task.cancel()
        await self.cancel_prefill()
        if self._slot_save_task is not None:
            self._slot_save_task.cancel()
        # Model services outlive the development harness. Defaults are already
        # reconciled after normal Tasks/settings changes and at next initialize.
        # Interrupted leases deliberately leave a visible pending reconciliation.
        client, self.health_client = self.health_client, None
        if client is not None:
            client.close()
        self.gpu_memory.close()


def model_document(model_id: str) -> dict:
    if model_id not in MODELS:
        raise ValueError("unknown model")
    return next(row for row in catalog(include_cloud=False) if row["id"] == model_id)


RUNTIME = _HardwareModelRuntime()


def check_resources(spec: ModelSpec, devices: object = None) -> None:
    RUNTIME.check_resources(spec, devices)


def invalidate_residency() -> None:
    RUNTIME.invalidate_residency()


@asynccontextmanager
async def resident_prefill(spec: ModelSpec, *, load_if_idle: bool = False):
    async with RUNTIME.resident_prefill(spec, load_if_idle=load_if_idle) as available:
        yield available


def lane_lock(lane: str) -> asyncio.Lock:
    """Per-lane lock serializing concurrent generation calls targeting one llama.cpp slot."""
    return RUNTIME.lane_lock(lane)


@asynccontextmanager
async def lease(spec: ModelSpec, devices: object = None):
    async with RUNTIME.lease(spec, devices) as active:
        yield active


async def initialize() -> list[dict]:
    return await RUNTIME.initialize()


async def set_hardware(device: object, component: object) -> dict:
    return await RUNTIME.set_hardware(device, component)


async def update_model(model_id: str, payload: dict) -> dict:
    return await RUNTIME.update_model(model_id, payload)


async def benchmark(model_id: str, devices: object) -> dict:
    return await RUNTIME.benchmark(model_id, devices)


def settings() -> dict:
    return RUNTIME.settings()


async def shutdown() -> None:
    await RUNTIME.shutdown()


async def reserve_devices(owner: str, devices: tuple[str, ...], *,
                          yield_when_needed: Callable[[], Awaitable[None]] | None = None) -> None:
    await RUNTIME.reserve_devices(owner, devices, yield_when_needed=yield_when_needed)


def paused_for_relaunch(caller: str) -> bool:
    """True while a slot relaunch is in progress (the server stops and starts within it).

    Background model callers outside a model lease (for example, the memory route)
    skip or wait instead of failing against the stopped server; one journal line per caller
    and relaunch replaces their tracebacks.
    """
    count = RUNTIME.resizing
    if count is None:
        return False
    if caller not in RUNTIME._relaunch_quiet:
        RUNTIME._relaunch_quiet.add(caller)
        print(f"[models] {caller} paused during the slot relaunch to {count} slots")
    return True


def want_lane(lane: str, handoff: str | None = None) -> None:
    RUNTIME.want_lane(lane, handoff)


def lane_running(lane: str) -> bool:
    """True while ``lane`` holds (or is being given) a slot."""
    return lane in RUNTIME._lanes


def drop_lane(lane: str) -> None:
    RUNTIME.drop_lane(lane)


async def release_devices(owner: str) -> None:
    await RUNTIME.release_devices(owner)
