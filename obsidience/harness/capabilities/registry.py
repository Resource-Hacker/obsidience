"""Static bridge from accepted Tool Articles to executable Capabilities.

Tool metadata is descriptive.  It must exactly match this registry, but it can
never choose an import path or executable at runtime.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from functools import lru_cache
from importlib import import_module
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Any

CAPABILITY_PREFIX = "capability:"
CAPABILITY_SOURCE_ROOT = PurePosixPath("obsidience/harness/capabilities")
ALWAYS_ALLOWED = ("task.complete",)
MODEL_RESOURCE_TOOLS = frozenset({"model.configure", "model.benchmark", "harness.optimize"})
# Reviewed implementation policy; Article prose cannot declare an effect safe.
READ_ONLY_CAPABILITIES = frozenset({
    "source.read", "vault.read", "vault.search", "vault.list", "vault.validate", "harness.status",
    "vault.maintenance", "observations.recall", "media.library", "computer.hardware",
    "mcp.inspect", "wow.state",
})

# The one code-owned Tool definition: each registered name with the description
# the model sees. Its schema is argument_schemas(), its effect class the sets
# above, its adapter ADAPTERS[name]; vault.validate reports Article drift.
DESCRIPTIONS = MappingProxyType({
    "application.launch": "Open a registered app, or a URL in Edge (application:'microsoft_edge', url:<http/https>). Observe page after dispatch and verify requested state via task.complete.",
    "camera.observe": "Fresh physical room camera image for people/objects/surroundings (not app windows or TV screen; no desktop click authority). look turns ~half frame toward that edge of the last picture (picture coords, not facing person's left/right; use when cut off/pointed past edge; view.room = degrees left). wake:true only to wake a sleeping camera (re-centers). recognition is a local estimate only.",
    "lights.visualize": 'Opt-in room music light visualizer for the Executive only. action:start requires explicit audio_delay_ms (250-3000) and uncalibrated:true unless an exact saved optical timing profile is available. Delays only one uniquely observed Discord playback stream, never system defaults or microphones. Optional stream_id must come from observed local visualizer sources. action:stop restores original routing and light appearance; action:status observes current mode. This controls colour and brightness while active. Timing profiles compensate measurements but do not establish perfect physical synchronization; do not claim calibrated or audible alignment from running state. Never replay failed/uncertain effects.',
    "lights.set": "Set room light power, brightness (%), and color; fill all 4 fields and confirm readback.",
    "tv.control": "Control the registered TV. play: named movie/show -> omit app (Jellyfin first, next unwatched for series, registers once if absent; asks on ambiguity); live/news/music/category or explicit Pluto/YouTube -> pass app:'pluto'|'youtube' (PC break card is not a fault). observe: backend state + live TV image while foreground app is pc (never use camera.observe for TV). find -> open(id|url) (Netflix: web.search site:netflix.com/title -> https://www.netflix.com/watch/<id>, series ID for series). open_season: season sequence from media.library. mirror(surface:'usb-c'): mirrors bottom screen + Edge audio (stop ends). vod: exact local library generation control. Power/audio: on, off, volume(0-100), volume_up/down (±5), mute/unmute, pause/resume/stop, launch, notice. Remote key/keys/text only when play/open cannot reach, after observe (focused:true = Select). Verify readback; never replay failed/uncertain or purchase unasked.",
    "media.pause": "Pause/stop one current browser media player (query:'youtube', title word, or '' for unique player). Verified receipt finishes; never resumes or replays.",
    "media.library": "Read-only media discovery & single-turn selections (never registers/plays). search(type:'music'): songs/artists (open Edge url with application.launch). browse+select: Jellyfin catalogue + playback id. search(movie|series) -> candidates: metadata & source candidate_ids for media.acquire (series need exact season+episode; cached packs allowed if no narrower source). season: next unwatched + sequence id for tv.control open_season. resume: Jellyfin UUID progress only. health: acquisition readiness. Never substitute titles or reuse old ids (for named TV titles, tv.control play does lookup+acquisition in one call).",
    "media.acquire": "Register or refresh one current-turn media.library candidate_id (cached season/series packs allowed if no narrower source). Registration != readiness or playback; never replay failed/uncertain or repeat after tv.control play.",
    "computer.act": "Click one control in the immediately preceding computer.observe image (0-999 point, consumed once). scope:'input' for 1 requested click; 'state' for <=8 observed workflow steps. Never replay delivered/uncertain clicks.",
    "computer.hardware": "Read live CPU, RAM, and per-GPU load, free VRAM, temp, power, and encoder/decoder use. Pass {}.",
    "computer.observe": "Fresh image of one target without changing focus/placement (required this turn for screen state). target:{kind:'focused'} sees active app (last app if Obsidience focused); query never selects target. Optional region/read/read_mode adds read-only detail/OCR.",
    "computer.replay": "Rolling screen replay (last 5-60s, default 30s) for what just happened; returns oldest-first change frames (no audio). Optional region requires surface (final-frame OCR only).",
    "harness.optimize": "Run the bound instruction optimization case with case_id. Returns measured comparisons and any candidate staged for Review; never changes the live Executive.",
    "harness.repair": "Request one receipt-safe recovery with exact task and run_id from current status evidence. For an inspected Hindsight provider failure, use component:hindsight instead; this retries the exact failed upstream memory operations and does not create a Task.",
    "harness.status": "Read bounded current runtime-health and receipt findings.",
    "model.benchmark": "Measure one registered model using model_id and devices.",
    "model.configure": "Update one registered model with model_id and at least one supported setting: allowed_devices, context_tokens, max_output_tokens, gpu_memory_utilization or max_num_seqs.",
    "model.inspect": "Inspect one registered model using model_id.",
    "model.source": "Register the current immutable Source identity of a registered model using model_id.",
    "observations.recall": "Recall older Hindsight memories from your Agent bank by query (dated/unverified—not current state or permission).",
    "observations.retain": "Retain an unverified historical note in your own Hindsight bank using text and up to three accessible related_refs. This does not publish accepted wiki Knowledge.",
    "session.unlock": "Unlock the active desktop session via native lock owner with {} (works while locked; call once, confirm receipt).",
    "source.handoff": "Return one self-contained finding as immutable Source Inbox evidence with exactly title and content containing source:// citations.",
    "source.ingest": "Preserve external evidence as immutable Source using content, source_ref, source_type, media_type and optional captured_at.",
    "source.read": "Read immutable Source by exact source ID/citation, or up to ten sources; offset and limit continue bounded text.",
    "task.complete": "Finish with status (completed|failed|review) and summary; plain text finishes ordinary answers.",
    "task.create": "Activate one accepted specialist Task with task and bounded params (callable refs: Tasks/research/question, Tasks/research/learn, Tasks/improve, Tasks/link, Tasks/merge, Tasks/archive; wait_for_result for Question/Learn only). For vault.maintenance candidates, pass params.candidate_index (1-based) or params.candidate_key.",
    "vault.list": "List readable Articles in the executing Agent's graph.",
    "vault.maintenance": "Inspect accessible Knowledge for bounded maintenance candidates.",
    "vault.propose": "Stage an accepted-scope Article revision with target, action:create|update|archive, and applicable title/body (or edits on update)/reason/metadata.",
    "vault.read": "Read an exact accessible Article using ref, or up to ten refs.",
    "vault.search": "Search only the executing Agent's owned and checked-out graph.",
    "vault.validate": "Run deterministic validation of Article formats and load-bearing references.",
    "web.fetch": "Fetch one URL or up to ten URLs using exactly url or urls.",
    "web.search": "Search public web leads (unverified snippets—use web.fetch on a result URL before citing).",
    "window.activate": "Focus one current app or pane by target or handle.",
    "window.place": "Move/resize a window or Obsidience pane directly (external apps use kind:'application'; omit tile to move surfaces; verify placement).",
    "mcp.inspect": "Read-only discovery of configured external/local MCP servers and their tool schemas (action:'servers'|'tools', optional server).",
    "mcp.call": "Call a tool on a configured MCP server with server, tool, and arguments object (e.g. server:'wowhead' for WoW Forever NPCs/coords/tooltips/news, or any server from mcp.inspect).",
    "wow.chat": "Send one in-character World of Warcraft Forever chat line or emote via the Obsidience addon (action:'say'|'yell'|'emote'|'party'|'raid'|'guild'|'whisper'|'channel'|'general'|'do_emote', text up to 250 chars or emote token, optional target player name, '@target', or channel number like '1'). Delivered via hardware-event Enter with zero chat-box leak.",
    "wow.panel": "Show or close an interactive in-game World of Warcraft Forever companion panel with 1-4 numbered options via the Obsidience addon (action:'show'|'close', title, optional summary, options with label, detail, kind:'waypoint'|'prompt'|'chat', tag, waypoint/query, prompt, or chat). Auto-resolves waypoint queries via wowhead MCP; selections work by clicking in WoW or speaking the option number/name.",
    "wow.state": "Read World of Warcraft Forever character data exported by the Obsidience WoW addon (section:'summary'|'character'|'stats'|'gear'|'talents'|'professions'|'quests'|'pet'|'bags'|'reputations'|'spells'|'alts'|'all', optional character). Strictly read-only disk read with explicit snapshot freshness metadata.",
    "wow.waypoint": "Set or clear an in-game World of Warcraft Forever waypoint via the Obsidience addon (action:'set'|'clear', query or zone/ui_map_id + x,y 0-100, optional label, mode:'auto'|'clipboard'). Auto-resolves NPC/trainer coords via wowhead MCP when query is given and delivers seamlessly when WoW is running (or copies to clipboard).",
})
ADAPTERS = MappingProxyType({
    name: f"obsidience.harness.capabilities.{name}" for name in DESCRIPTIONS
})
REGISTRY = tuple(ADAPTERS)
SOURCES = MappingProxyType({
    name: str(CAPABILITY_SOURCE_ROOT.joinpath(*name.split("."))).replace("\\", "/")
    + ".py"
    for name in ADAPTERS
})


def binding(name: str) -> str:
    """Return the one canonical Article binding for a registered Capability."""
    if name not in ADAPTERS:
        raise KeyError(f"Unknown tool: {name}")
    return CAPABILITY_PREFIX + name


def source(name: str) -> str:
    """Return the one canonical Source projection for a registered Capability."""
    try:
        return SOURCES[name]
    except KeyError as exc:
        raise KeyError(f"Unknown tool: {name}") from exc


def contract_error(title: object, article_binding: object, article_source: object) -> str | None:
    """Describe an exact Tool Article contract mismatch, or return ``None``."""
    name = str(title or "").strip()
    if name not in ADAPTERS:
        return f"no registered Capability exists for Tool title {name or '(missing)'}"
    expected_binding = binding(name)
    if article_binding != expected_binding:
        return (
            f"binding must be {expected_binding}, got "
            f"{str(article_binding or '(missing)').strip()}"
        )
    expected_source = source(name)
    if not isinstance(article_source, str) or article_source.strip() != expected_source:
        return (
            f"source must be the singular path {expected_source}, got "
            f"{article_source if article_source else '(missing)'}"
        )
    try:
        resolve(name)
    except (ImportError, AttributeError, TypeError) as exc:
        return f"Capability entrypoint is unavailable: {exc}"
    return None


@lru_cache(maxsize=None)
def resolve(name: str) -> Callable[[dict, dict], Any]:
    """Resolve one explicitly registered adapter only when it is invoked."""
    module_path = ADAPTERS.get(name)
    if module_path is None:
        raise KeyError(f"Unknown tool: {name}")
    adapter = getattr(import_module(module_path), "execute", None)
    if not callable(adapter):
        raise TypeError(f"Capability adapter has no execute function: {module_path}")
    return adapter


def execute(name: str, args: dict | None, context: dict | None) -> Any:
    """Invoke a synchronous adapter; async operations require joined dispatch."""
    adapter = resolve(name)
    if inspect.iscoroutinefunction(adapter):
        raise TypeError(f"Capability {name} requires execute_async")
    return adapter(args or {}, context if context is not None else {})


async def execute_async(name: str, args: dict | None, context: dict | None) -> Any:
    """Await native async operations without a detached HTTP or worker request.

    Synchronous adapters retain their existing worker and cooperative cancellation
    event. Authorization remains the caller's accepted Task/Tool contract check.
    """
    adapter = resolve(name)
    context = context if context is not None else {}
    cancel = context.get("_capability_cancel_event")
    if cancel is not None and cancel.is_set():
        raise asyncio.CancelledError
    try:
        if inspect.iscoroutinefunction(adapter):
            return await adapter(args or {}, context)
        return await asyncio.to_thread(execute, name, args, context)
    except asyncio.CancelledError:
        if cancel is not None:
            cancel.set()
        raise


def _schema_object(properties: dict, required: tuple[str, ...] = ()) -> dict:
    return {"type": "object", "properties": properties,
            "required": list(required), "additionalProperties": False}


def _schema_text(maximum: int = 512, *, empty: bool = False) -> dict:
    return {"type": "string", "minLength": 0 if empty else 1, "maxLength": maximum}


def _schema_array(item: dict, maximum: int, minimum: int = 0) -> dict:
    return {"type": "array", "items": item, "minItems": minimum, "maxItems": maximum}


def native_light_schema():
    """Plain, complete generation arguments; execution also accepts legacy calls."""
    properties = {
        "brightness": {"type": "integer", "minimum": 0, "maximum": 100,
                       "description": "0=keep; 1-100=%."},
        "color": {"type": "string",
                  "description": "'keep', color/preset (warm white, soft white, daylight, blue), #RRGGBB, or Kelvin (2700K)."},
        "state": {"type": "string", "enum": ["keep", "off", "on"]},
        "target": {"type": "string", "enum": ["all", "paired", "window_lamp", "woven_pendant",
                                              "north_lamp", "tv_floor_lamp", "desk_lantern", "room_lantern"]},
    }
    return {"type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False}


@lru_cache(maxsize=1)
def argument_schemas() -> dict[str, dict]:
    """The registry's decoder-facing interface; adapters still validate effects."""
    from ..computer.applications import APPLICATIONS
    from ..shell_port.scene import HANDLE_PATTERN, SURFACE_IDS
    text = _schema_text
    obj = _schema_object
    array = _schema_array
    integer = {"type": "integer", "minimum": 0}
    surface = {"type": "string", "enum": list(SURFACE_IDS)}
    handle = {"type": "string", "pattern": HANDLE_PATTERN, "description": "Window handle (e.g. w3)."}
    target = {"anyOf": [obj({"kind": {"const": kind}, "name": text(256 if kind == "application" else 48),
                             "surface": surface}, ("kind", "name")) for kind in ("application", "pane")]
              + [obj({"handle": handle}, ("handle",))]}
    observe_target = {"description": "Selector: {kind:'application',name}, {handle}, or {kind:'focused'}.", "anyOf": [
        obj({"kind": {"const": "application"}, "name": text(256), "surface": surface,
             "title": text(200)}, ("kind", "name")),
        target["anyOf"][1], obj({"kind": {"enum": ["attention", "focused"]}, "surface": surface}, ("kind",)),
        obj({"handle": handle}, ("handle",))]}
    region = {**obj({key: {"type": "integer", "minimum": 0, "maximum": 999}
        for key in ("left", "top", "right", "bottom")}, ("left", "top", "right", "bottom")),
        "description": "Read-only 0-999 crop (not for input coords)."}
    reading = {"type": "boolean", "description": "OCR on region (default true; false=image only)."}
    read_mode = {"type": "string", "enum": ["detect", "line"],
                 "description": "OCR mode: detect (default) or line (1 text row)."}
    tile = obj({key: integer for key in ("left", "top", "right", "bottom")}, ("left", "top", "right", "bottom"))
    bounded_scope = obj({"kind": {"enum": ["knowledge", "task", "runbook", "tool", "skill", "agent"]},
        "current_only": {"type": "boolean"}, "exclude_subtrees": array(text(300),10)})
    media_identity_fields = ('provider', 'root_id', 'revision', 'catalogue_instance',
                             'item_id', 'media_source_id', 'source_revision')
    media_identity = obj({key: text(256) for key in media_identity_fields}, media_identity_fields)
    vod_binding = {"action":{"const":"vod"}, "generation":{"type":"string","pattern":"^[0-9a-f]{32}$"},
                   "source":media_identity}
    # An update body once carried only its new section and replaced the whole Article.
    proposal_body = ("The complete Article body, never only the new or changed part. An update replaces "
                     "the entire current body: keep every section you are not changing.")
    proposal_edits = {
        **array(obj({
            "find": {**text(96000), "description": "Exact unique substring in the current Article body to replace."},
            "replace": {**text(96000, empty=True), "description": "Replacement text (empty string deletes the matched text)."},
        }, ("find", "replace")), 64, 1),
        "description": "Targeted exact find/replace edits for action:update instead of rewriting the full body.",
    }
    schemas = {
        "application.launch": obj({"application": {"type":"string","enum":sorted(APPLICATIONS)},
            "url":text(2000)},("application",)),
        "camera.observe": obj({"query":{**text(500), "description":"Visual question."},
            "wake":{"type":"boolean"},
            "look":{"type":"string","enum":["left","right","up","down"], "description":"Turn step toward picture edge."}},("query",)),
        "media.pause": obj({"query":text(128, empty=True)}),
        "media.library": {"anyOf": [
            obj({"action":{"const":"browse"}, "query":text(120,empty=True),
                 "offset":{"type":"integer","minimum":0,"maximum":100000},
                 "limit":{"type":"integer","minimum":1,"maximum":20}}, ("action",)),
            obj({"action":{"const":"select"},"item_id":text(64),"media_source_id":text(128)},
                ("action","item_id","media_source_id")),
            obj({"action":{"const":"search"},"query":text(120),"type":{"enum":["movie","series","music"]}},
                ("action","query","type")),
            obj({"action":{"const":"candidates"},"metadata_id":text(64),
                 "season":{"type":"integer","minimum":0,"maximum":1000},
                 "episode":{"type":"integer","minimum":1,"maximum":10000}}, ("action","metadata_id")),
            obj({"action":{"const":"season"},"metadata_id":text(64),
                 "season":{"type":"integer","minimum":1,"maximum":99},
                 "mode":{"enum":["first","next_unwatched"]}}, ("action","metadata_id","season")),
            obj({"action":{"const":"health"}},("action",)),
            obj({"action":{"const":"resume"},"item_id":text(64)},("action","item_id"))]},
        "media.acquire": obj({"action":{"enum":["register", "refresh"]},"candidate_id":text(64)},
                             ("action","candidate_id")),
        "computer.hardware": obj({}),
        "computer.observe": obj({"target":observe_target,"query":text(500),"region":region,"read":reading,"read_mode":read_mode},("query",)),
        "computer.replay": obj({"query":text(500),"seconds":{"type":"integer","minimum":5,"maximum":60},
            "surface":surface,"region":region,"read":reading,"read_mode":read_mode},("query",)),
        # The adapter checks application or handle against the observation; without either,
        # the executor names the immediately paired observation's window as application.
        "computer.act": obj({"scope":{"enum":["input","state"],
            "description":"input=1 click; state=workflow."},"application":text(256),"handle":handle,
            "action":{"const":"click"},
            "target":{**text(128),"description":"Short control label (not window title)."},
            "point":obj({axis:{"type":"integer","minimum":0,"maximum":999} for axis in ("x","y")},("x","y")),
            "postcondition":{**text(500),"description":"Expected visible result."}},("scope","target","point")),
        "window.activate": obj({"target":target},("target",)),
        "window.place": obj({"target":target,"destination":obj({"surface":surface,"tile":tile},("surface",))},("target","destination")),
        "vault.search": {"anyOf":[obj({"query":text(300),"scope":bounded_scope},("query",)),
                                  obj({"queries":array(text(300),10,1),"scope":bounded_scope},("queries",))]},
        "vault.read": {"anyOf":[obj({key:value,
                "offset":{**integer,"description":"Continuation offset (after ref)."},
                "expected_sha256":{"type":"string","pattern":"^[0-9a-f]{64}$",
                    "description":"Previous view_sha256 (if offset>0)."}},(key,))
            for key,value in (("ref",text(500)),("refs",array(text(500),10,1)))]},
        "vault.list":obj({"folder":text(512,empty=True),"offset":integer}),
        # The adapter refuses an authored source; Sources are cited in the body.
        "vault.propose":{"anyOf":[
            obj({"target":text(512),"action":{"enum":["create","update"]},
                "title":text(300),"body":{**text(96000),"description":proposal_body},"reason":text(400,empty=True),
                "metadata":{"type":"object","additionalProperties":True}},("target","body")),
            obj({"target":text(512),"action":{"const":"update"},
                "title":text(300),"edits":proposal_edits,"reason":text(400,empty=True),
                "metadata":{"type":"object","additionalProperties":True}},("target","action","edits")),
            obj({"target":text(512),"action":{"const":"archive"},"title":text(300),
                "body":{**text(96000,empty=True),"description":proposal_body},"reason":text(400,empty=True),
                "metadata":{"type":"object","additionalProperties":True}},("target","action")),
        ]},
        "vault.maintenance":obj({}), "vault.validate":obj({}), "harness.status":obj({}),
        "harness.repair":{"anyOf":[obj({"task":text(512),"run_id":text(128)},("task","run_id")),
                                    obj({"component":{"const":"hindsight"}},("component",))]},
        "harness.optimize":obj({"case_id":text(64)},("case_id",)),
        "session.unlock":obj({}),
        "tv.control":{"anyOf":[obj({"action":{"enum":["on","off","observe","volume_up","volume_down","mute","unmute","pause","resume","stop"]}},("action",)),
            obj({"action":{"const":"mirror"},"surface":{"const":"usb-c"}},("action","surface")),
            obj({**vod_binding,"operation":{"enum":["state","pause","resume","stop"]}},
                ("action","operation","generation","source")),
            obj({**vod_binding,"operation":{"const":"seek"},"position":{"type":"number","minimum":0,"maximum":1000000000}},
                ("action","operation","generation","source","position")),
            obj({**vod_binding,"operation":{"const":"track"},"kind":{"enum":["audio","subtitle"]},
                 "track_id":{"type":["integer","null"],"minimum":1,"maximum":2147483647}},
                ("action","operation","generation","source","kind","track_id")),
            obj({"action":{"const":"volume"},"level":{"type":"integer","minimum":0,"maximum":100,
                "description":"Exact TV volume level 0-100."}},("action","level")),
            obj({"action":{"const":"play"},"query":text(120),"app":text(32)},("action","query")),
            obj({"action":{"const":"launch"},"app":text(32)},("action","app")),
            obj({"action":{"const":"key"},"key":{"enum":["up","down","left","right","select","back","home","menu","enter","delete","rewind","fast_forward"]}},("action","key")),
            obj({"action":{"const":"keys"},"keys":{"type":"array","minItems":1,"maxItems":8,"items":{"enum":["up","down","left","right","select","back","home","menu","enter","delete"]}}},("action","keys")),
            obj({"action":{"const":"text"},"text":text(120)},("action","text")),
            obj({"action":{"const":"find"},"query":text(120),"app":text(32)},("action","query")),
            obj({"action":{"const":"open_season"},"id":text(8)},("action","id")),
            obj({"action":{"const":"open"},"id":text(8),"resume":{"type":"boolean"}},("action","id")),
            obj({"action":{"const":"open"},"url":text(300),"start":{"type":"integer","minimum":0,"maximum":86400,
                "description":"YouTube video start position in seconds."}},("action","url")),
            obj({"action":{"const":"notice"},"text":text(200)},("action","text"))]},
        "lights.visualize":{"anyOf":[
            obj({"action":{"enum":["stop","status"]}},("action",)),
            obj({"action":{"const":"start"},"audio_delay_ms":{"type":"number","minimum":250,"maximum":3000},
                 "stream_id":{"type":"integer","minimum":1},"uncalibrated":{"type":"boolean"}},
                ("action","audio_delay_ms"))]},
        "lights.set": {**obj({
            "target": {"enum": ["all", "paired", "window_lamp", "woven_pendant", "north_lamp",
                                "tv_floor_lamp", "desk_lantern", "room_lantern"]},
            "state": {"enum": ["keep", "on", "off"]},
            "brightness": {"type": "integer", "minimum": 0, "maximum": 100,
                           "description": "Percentage of the fixture's native level; 0 preserves it."},
            "color": {"anyOf": [
                {"type": "string", "minLength": 1, "maxLength": 100},
                obj({"mode": {"const": "temperature"},
                     "kelvin": {"type": "integer", "minimum": 2000, "maximum": 6500}}, ("mode", "kelvin")),
                obj({"mode": {"const": "hs"},
                     "hue": {"type": "number", "minimum": 0, "maximum": 360},
                     "saturation": {"type": "number", "minimum": 0, "maximum": 100}}, ("mode", "hue", "saturation")),
            ]},
        }, ("target",)), "minProperties": 2},
        "task.create":obj({
            "task":{**text(512), "description": "Accepted Task ref (Tasks/research/question, Tasks/research/learn, Tasks/improve, Tasks/link, Tasks/merge, Tasks/archive)."},
            "params":{"type":"object","additionalProperties":True,"maxProperties":8,
                "properties":{
                    "candidate_index":{"type":"integer","minimum":1,
                        "description":"1-based index into this run's vault.maintenance candidates (controller populates all candidate fields)."},
                    "candidate_key":{**text(64),
                        "description":"Exact candidate_key or unique >=8-char hex prefix from this run's vault.maintenance candidates."},
                },
                "description":"Bounded task arguments (<=8 fields). Maintenance Tasks accept candidate_index or candidate_key; research Tasks accept question/request or topic."},
            "wait_for_result":{"type":"boolean","description":"Wait for result and resume turn (Tasks/research/question or Tasks/research/learn only)."},
            "await_publication":{"type":"boolean","description":"With wait_for_result: wait until research publication completes."},
        },("task",)),
        "task.complete":obj({"status":{"enum":["completed","failed","review"]},
            "summary":text(2000,empty=True),
            "outcome":{"enum":["changed","no_change",""],
                "description":"Omit for ordinary answers; no_change needs completed + evidence."},
            "evidence":array(text(500),8),
            "verification":{**obj({"status":{"enum":["established","not_established"]},"observation":text(1000)},("status","observation")),
                "description":"Required after URL open or computer.act state; cite post-image."}},("summary",)),
        "observations.retain":obj({"text":text(2000),"related_refs":array(text(512),3)},("text",)),
        "observations.recall":obj({"query":text(3000)},("query",)),
        "source.read":{"anyOf":[obj({key:value,"offset":integer,"limit":{"type":"integer","minimum":1,"maximum":12000}},(key,))
            for key,value in (("source",text(128)),("sources",array(text(128),10,1)))]},
        "source.ingest":obj({"source_type":text(32),"source_ref":text(2048,empty=True),"media_type":text(128),
            "captured_at":text(80),"content":text(500000)},("content",)),
        "source.handoff":obj({"title":text(300),"content":text(500000)},("title","content")),
        "web.search":obj({"query":text(2000),"limit":{"type":"integer","minimum":1,"maximum":20}},("query",)),
        "web.fetch":{"anyOf":[obj({"url":text(8192)},("url",)),obj({"urls":array(text(8192),10,1)},("urls",))]},
        "mcp.inspect":obj({
            "action":{"enum":["servers","tools"]},
            "server":text(120),
            "refresh":{"type":"boolean"},
        },("action",)),
        "mcp.call":obj({
            "server":text(120),
            "tool":text(160),
            "arguments":{"type":"object","additionalProperties":True,"description":"Tool argument object matching mcp.inspect schema."},
        },("server","tool")),
        "wow.chat":obj({
            "action":{"enum":["say","yell","emote","party","raid","guild","whisper","channel","general","do_emote"]},
            "text":text(250),
            "target":text(64,empty=True),
        },("action","text")),
        "wow.panel":obj({
            "action":{"enum":["show","close"]},
            "title":text(64,empty=True),
            "summary":text(240,empty=True),
            "options":array(obj({
                "label":text(52),
                "detail":text(100,empty=True),
                "kind":{"enum":["waypoint","prompt","chat"]},
                "tag":text(24,empty=True),
                "query":text(200,empty=True),
                "zone":text(120,empty=True),
                "ui_map_id":{"type":"integer","minimum":1},
                "x":{"type":"number","minimum":0,"maximum":100},
                "y":{"type":"number","minimum":0,"maximum":100},
                "waypoint":obj({
                    "ui_map_id":{"type":"integer","minimum":1},
                    "uiMapId":{"type":"integer","minimum":1},
                    "zone":text(120,empty=True),
                    "x":{"type":"number","minimum":0,"maximum":100},
                    "y":{"type":"number","minimum":0,"maximum":100},
                    "label":text(80,empty=True),
                    "query":text(200,empty=True),
                }),
                "prompt":text(300,empty=True),
                "chat":obj({
                    "channel":{"enum":["SAY","YELL","EMOTE","PARTY","RAID","GUILD","WHISPER","CHANNEL",
                                       "say","yell","emote","party","raid","guild","whisper","channel"]},
                    "target":text(64,empty=True),
                    "text":text(240),
                },("channel","text")),
            },("label",)),4,1),
        }),
        "wow.state":obj({
            "section":{"enum":["summary","character","stats","gear","talents","professions","quests","pet","bags","reputations","spells","alts","all"]},
            "character":text(120,empty=True),
        }),
        "wow.waypoint":obj({
            "action":{"enum":["set","clear"]},
            "query":text(200),
            "zone":text(120),
            "ui_map_id":{"type":"integer","minimum":1},
            "x":{"type":"number","minimum":0,"maximum":100},
            "y":{"type":"number","minimum":0,"maximum":100},
            "label":text(120,empty=True),
            "mode":{"enum":["auto","clipboard"]},
        }),
        "model.inspect":obj({"model_id":text(200)},("model_id",)),
        "model.source":obj({"model_id":text(200)},("model_id",)),
        "model.benchmark":obj({"model_id":text(200),"devices":array(text(100),8,1)},("model_id",)),
        "model.configure":obj({"model_id":text(200),"allowed_devices":array(text(100),8,1),
            "context_tokens":{"type":"integer","minimum":1},"max_output_tokens":{"type":"integer","minimum":1},
            "gpu_memory_utilization":{"type":"number","exclusiveMinimum":0,"maximum":1},
            "max_num_seqs":{"type":"integer","minimum":1}},("model_id",)),
    }
    if set(schemas) != set(REGISTRY):
        raise ValueError("Every registered Tool requires an argument schema")
    return schemas


def argument_schema(name: str) -> dict:
    from copy import deepcopy
    schema = deepcopy(argument_schemas()[name])
    if name == "computer.observe":
        from ..shell_port.scene import SCENE

        # Copying a long Unicode title is unreliable. Constrain this optional
        # observation filter to exact public labels from the current Scene.
        # Native target resolution still rejects wrong-app and duplicate labels.
        scene = SCENE.activation_binding()
        fields = scene.get("fields", [])
        titles = set()
        if scene.get("available") is True and "kind" in fields and "title" in fields:
            kind_index, title_index = fields.index("kind"), fields.index("title")
            titles = {row[title_index] for rows in scene.get("surfaces", {}).values() for row in rows
                      if len(row) > max(kind_index, title_index) and row[kind_index] == "application"
                      and isinstance(row[title_index], str) and row[title_index]}
        properties = schema["properties"]["target"]["anyOf"][0]["properties"]
        if titles:
            properties["title"] = {"type": "string", "enum": sorted(titles)}
        else:
            properties.pop("title", None)
    return schema


def tool_parameters(name: str, *, completion_no_change: bool = False, completion_blocked: bool = False,
                    proposal_mode: str = "", repair_rows: list[dict] | tuple = ()) -> dict:
    """One Tool's parameter schema under the active step contract, not its evidence."""
    if name not in ADAPTERS:
        raise ValueError(f"Unknown tool: {name}")
    args = argument_schema(name)
    if name == "harness.repair" and repair_rows:
        # Declare only the call the inspected plan permits: a Task row takes
        # task and run_id, the Hindsight row takes component. A plan holding
        # both kinds declares the Task call first: their union cannot complete
        # it once run_id is written, and every attempt needs a fresh plan.
        args = args["anyOf"][0 if any("component" not in row for row in repair_rows) else 1]
    if name == "vault.propose" and proposal_mode == "link":
        body_branch, edits_branch = args["anyOf"][0], args["anyOf"][1]
        body_branch["properties"]["action"] = {"const": "update"}
        body_branch["required"].append("action")
        body_branch["properties"].pop("metadata", None)
        edits_branch["properties"].pop("metadata", None)
        args = {"anyOf": [body_branch, edits_branch]}
    elif name == "vault.propose" and proposal_mode == "ingest":
        # General Inbox ingestion authors Knowledge. Retirement belongs to
        # Archive; documentary metadata is compiled by the publication owner.
        body_branch, edits_branch = args["anyOf"][0], args["anyOf"][1]
        body_branch["required"].append("action")
        body_branch["properties"].pop("metadata", None)
        edits_branch["properties"].pop("metadata", None)
        args = {"anyOf": [body_branch, edits_branch]}
    if name == "task.complete" and completion_blocked:
        args["properties"]["status"] = {"const": "failed"}
        args["required"] = list(dict.fromkeys([*args["required"], "status"]))
        args["properties"]["outcome"]["enum"] = ["changed", ""]
    elif name == "task.complete" and completion_no_change:
        from copy import deepcopy
        successful = deepcopy(args)
        successful["properties"]["status"] = {"const": "completed"}
        successful["properties"]["outcome"] = {"const": "no_change"}
        successful["properties"]["evidence"]["minItems"] = 1
        # llama.cpp emits required fields before optional fields. Both
        # branches must allow status first, or that prefix forces failure.
        successful["required"] = list(dict.fromkeys([*successful["required"], "status", "outcome", "evidence"]))
        args["properties"]["status"] = {"const": "failed"}
        # Without an explicit status this branch would bypass the successful
        # contract, then default to completed in the capability adapter.
        args["required"] = list(dict.fromkeys([*args["required"], "status"]))
        args["properties"]["outcome"]["enum"] = ["changed", ""]
        args = {"anyOf": [successful, args]}
    return args
