"""Verified Matter light control through the sole native controller owner."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import colorsys
import json
import math
import os
import re
from pathlib import Path
import socket
import threading
import time

FIXTURES = ("window_lamp", "woven_pendant", "north_lamp", "tv_floor_lamp",
            "desk_lantern", "room_lantern")
TARGETS = ("all", *FIXTURES)
CONTROL_TARGETS = ("paired", *TARGETS)
_LOCK = threading.Lock()


def normalize_name(value):
    return ' '.join(value.casefold().replace('’', "'").replace('‘', "'").split())


def fixture_names():
    """Read optional private presentation fields afresh; never expose device bindings."""
    from ...config import CONFIG
    try:
        inventory = json.loads((CONFIG.runtime_dir / 'lights.json').read_text())
    except (OSError, ValueError):
        inventory = {}
    if not isinstance(inventory, dict):
        inventory = {}
    names = {}
    for target in TARGETS:
        row = inventory.get(target, {})
        if not isinstance(row, dict):
            row = {}
        fallback = 'Lights' if target == 'all' else target.replace('_', ' ').capitalize()
        label = row.get('display_name')
        if not isinstance(label, str) or not label.strip() or len(label) > 100 or any(ord(c) < 32 for c in label):
            label = fallback
        aliases = ({'lights', 'all lights', 'all the lights', 'room lights', 'all room lights'}
                   if target == 'all' else {target, target.replace('_', ' ')})
        configured = row.get('aliases', [])
        if not isinstance(configured, list):
            configured = []
        for alias in [label, *configured]:
            if not isinstance(alias, str) or not 0 < len(alias) <= 100:
                continue
            alias = normalize_name(alias)
            if re.fullmatch(r"[a-z0-9_ '-]+", alias):
                aliases.update((alias, alias.replace("'", '')))
        aliases |= {'the ' + alias for alias in aliases if not alias.startswith(('all ', 'the '))}
        names[target] = {'display_name': label.strip(), 'aliases': tuple(sorted(aliases))}
    return names


def _inventory():
    # The controller owns commissioning. These bindings live only for this operation.
    return {name: {} for name in FIXTURES}


def _request(payload, cancel=None, *, timeout=5):
    path = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "obsidience-lights/control.sock"
    deadline = time.monotonic() + timeout
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(min(timeout, 2))
        peer.connect(str(path))
        if cancel is not None and cancel.is_set():
            raise InterruptedError("Light operation cancelled")
        peer.sendall(json.dumps(payload, separators=(",", ":")).encode() + b"\n")
        material = bytearray()
        while b"\n" not in material:
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Light operation cancelled after possible dispatch")
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Matter light receipt unavailable; delivery may be uncertain")
            peer.settimeout(min(.1, remaining))
            try:
                chunk = peer.recv(8192)
            except socket.timeout:
                continue
            if not chunk:
                raise RuntimeError("Matter controller disconnected; delivery may be uncertain")
            material.extend(chunk)
            if len(material) > 65536:
                raise ValueError("Matter light receipt exceeds bound")
    reply = json.loads(material.split(b"\n", 1)[0])
    if not isinstance(reply, dict) or reply.get("ok") is not True or not isinstance(reply.get("result"), dict):
        raise RuntimeError("Matter controller rejected light operation; do not replay")
    return reply["result"]


def _binding(state):
    node, endpoint = state.get("nodeId"), state.get("endpoint")
    if (not isinstance(node, str) or not node.isdecimal() or int(node) <= 0
            or type(endpoint) is not int or not 1 <= endpoint <= 65534):
        raise ValueError("Matter fixture identity is unavailable")
    return {"nodeId": node, "endpoint": endpoint}


def _read(name, inventory, cancel=None, *, timeout=5):
    state = _request({"command": "read", "target": name,
                      **({"endpoint": inventory[name]["endpoint"]} if inventory[name] else {})}, cancel, timeout=timeout)
    binding = _binding(state)
    if inventory[name] and inventory[name] != binding:
        raise ValueError("Matter fixture identity changed")
    if state.get("fresh") is not True or type(state.get("onOff")) is not bool:
        raise ValueError("Matter power state is unavailable")
    _appearance(state)
    inventory[name].update(binding)
    return state


def _appearance(state):
    level, mode = state.get("currentLevel"), state.get("colorMode")
    if type(level) is not int or not 0 <= level <= 254 or type(mode) is not int:
        raise ValueError("Matter native appearance is unavailable")
    if mode == 0:
        color = {"mode": "hs", "hue": state.get("currentHue"), "saturation": state.get("currentSaturation")}
        fields, maximum = ("hue", "saturation"), 254
    elif mode == 1:
        color = {"mode": "xy", "x": state.get("currentX"), "y": state.get("currentY")}
        fields, maximum = ("x", "y"), 65279
    elif mode == 2:
        color = {"mode": "temperature", "mireds": state.get("colorTemperatureMireds")}
        fields, maximum = ("mireds",), 65279
    else:
        raise ValueError("Matter native color mode is unsupported")
    if any(type(color[k]) is not int or not (1 if k == "mireds" else 0) <= color[k] <= maximum for k in fields):
        raise ValueError("Matter native color attributes are unavailable")
    return {"level": level, "color": color}


def _set(name, inventory, params, cancel=None, *, readback=True, timeout=5):
    if not inventory[name]:
        raise ValueError("Read and bind the Matter fixture before dispatch")
    result = _request({"command": "set", "target": name, **inventory[name], **params,
                       "readback": readback}, cancel, timeout=timeout)
    if result.get("delivery") != "acknowledged" or _binding(result) != inventory[name] or result.get("transitionTime") != 0:
        raise RuntimeError("Matter command receipt did not match its binding or zero transition")
    if readback:
        state = result.get("state")
        if not isinstance(state, dict) or state.get("fresh") is not True or _binding(state) != inventory[name]:
            raise RuntimeError("Matter native readback did not match its binding")
        # Read again briefly if a device has acknowledged before its attributes settle.
        # Only reads repeat; an acknowledged or uncertain command is never replayed.
        deadline = time.monotonic() + 1
        while not _matches(state, params):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("Matter native readback did not match requested appearance")
            if cancel is not None and cancel.wait(min(.1, remaining)):
                raise InterruptedError("Light operation cancelled after dispatch")
            if cancel is None:
                time.sleep(min(.1, remaining))
            state = _read(name, inventory, cancel, timeout=min(remaining, .5))
        result["state"] = state
    return result


def _matches(state, params):
    if "onOff" in params and state.get("onOff") != params["onOff"]:
        return False
    if "level" in params:
        actual = state.get("currentLevel")
        if type(actual) is not int or abs(actual - params["level"]) > 1:
            return False
    if "color" in params:
        actual, requested = _appearance(state)["color"], params["color"]
        if actual["mode"] != requested["mode"]:
            return False
        for key, value in requested.items():
            if key == "mode":
                continue
            delta = abs(actual[key] - value)
            if key == "hue":
                delta = min(delta, 254 - delta)
            if delta > (0 if key in ("x", "y") else 2):
                return False
    return True


_COLOR_PRESETS = {
    "amber": "#ffbf00",
    "candle": "2000K",
    "candlelight": "2000K",
    "warmest": "2000K",
    "extra warm": "2200K",
    "extra warm white": "2200K",
    "warm": "2700K",
    "warm white": "2700K",
    "soft white": "2700K",
    "incandescent": "2700K",
    "cozy": "2700K",
    "neutral": "4000K",
    "neutral white": "4000K",
    "natural white": "4000K",
    "pure white": "4000K",
    "white": "4000K",
    "bright white": "5000K",
    "daylight": "5500K",
    "daylight white": "5500K",
    "cool": "6500K",
    "cool white": "6500K",
}


def normalize_args(args):
    """Translate complete native arguments into the compatible execution contract."""
    if not isinstance(args, dict):
        raise ValueError("lights.set arguments must be an object")
    args = dict(args)
    if isinstance(args.get("state"), str):
        args["state"] = args["state"].strip().casefold()
    if args.get("state") == "keep":
        args.pop("state")
    if type(args.get("brightness")) is int and args["brightness"] == 0:
        args.pop("brightness")
    color = args.get("color")
    if isinstance(color, str):
        raw = color.strip().casefold()
        phrase = " ".join(re.split(r"[\s_-]+", raw)) if not raw.startswith("#") else raw
        color = _COLOR_PRESETS.get(phrase, raw)
        if color.casefold() == "keep":
            args.pop("color")
        elif kelvin_match := re.fullmatch(r"([0-9]{4})\s*(?:k|kelvin)", color, re.IGNORECASE):
            args["color"] = {"mode": "temperature", "kelvin": int(kelvin_match.group(1))}
        else:
            from PIL import ImageColor
            candidate = color
            if not re.fullmatch(r"#[0-9a-fA-F]{6}|[a-zA-Z]+", candidate):
                compact = phrase.replace(" ", "")
                if re.fullmatch(r"[a-z]+", compact):
                    candidate = compact
                else:
                    raise ValueError("Light color must be keep, a CSS color name, #RRGGBB or a kelvin temperature")
            try:
                rgb = ImageColor.getrgb(candidate)
            except ValueError:
                raise ValueError("Unknown light color; use a CSS color name or #RRGGBB") from None
            if not any(rgb):
                raise ValueError("Use state off for black; black has no visible hue")
            hue, saturation, _value = colorsys.rgb_to_hsv(*(value / 255 for value in rgb))
            args["color"] = {"mode": "hs", "hue": hue * 360, "saturation": saturation * 100}
    if not set(args) & {"state", "brightness", "color"}:
        raise ValueError("Specify a light change; brightness 0, color keep and state keep change nothing")
    return args


def _parameters(args):
    args = normalize_args(args)
    if (not isinstance(args, dict) or not {"target"} <= set(args)
            or set(args) - {"target", "state", "brightness", "color"}
            or args.get("target") not in CONTROL_TARGETS
            or not set(args) & {"state", "brightness", "color"}):
        raise ValueError("lights.set requires a target and state, brightness or color")
    params = {}
    if "state" in args:
        if args["state"] not in ("on", "off"):
            raise ValueError("Light state must be on or off")
        params["onOff"] = args["state"] == "on"
    if "brightness" in args:
        if type(args["brightness"]) is not int or not 1 <= args["brightness"] <= 100:
            raise ValueError("Light brightness must be an integer from 1 to 100 percent")
        params["level"] = round(args["brightness"] * 254 / 100)
    if "color" in args:
        color = args["color"]
        if not isinstance(color, dict):
            raise ValueError("Light color must specify temperature or hue and saturation")
        if color.get("mode") == "temperature" and set(color) == {"mode", "kelvin"}:
            kelvin = color["kelvin"]
            if type(kelvin) is not int or not 2000 <= kelvin <= 6500:
                raise ValueError("Light temperature must be 2000 to 6500 kelvin")
            params["color"] = {"mode": "temperature", "mireds": round(1000000 / kelvin)}
        elif color.get("mode") == "hs" and set(color) == {"mode", "hue", "saturation"}:
            for key, maximum in (("hue", 360), ("saturation", 100)):
                value = color[key]
                if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= maximum:
                    raise ValueError("Light hue must be 0 to 360 degrees and saturation 0 to 100 percent")
            params["color"] = {"mode": "hs", "hue": round(color["hue"] * 254 / 360),
                               "saturation": round(color["saturation"] * 254 / 100)}
        else:
            raise ValueError("Light color must specify temperature or hue and saturation")
    return params


def _frame(name, inventory, params, cancel=None, *, readback=False):
    hue, saturation, _value = colorsys.rgb_to_hsv(*(params[k]/255 for k in ("r", "g", "b")))
    return _set(name, inventory, {"onOff": bool(params.get("state", True)),
        "level": round(params["dimming"]*254/100),
        "color": {"mode": "hs", "hue": round(hue*254), "saturation": round(saturation*254)}},
        cancel, readback=readback)


def _restore(name, inventory, before):
    # Same controller lane: restoration follows any uncertain in-flight frame.
    return _set(name, inventory, {"onOff": before["onOff"], **_appearance(before)},
                readback=True, timeout=60)["state"]


def execute(args, context):
    args = normalize_args(args)
    params = _parameters(args)
    if (context.get("_agent_ref") != "Agents/Executive/Executive"
            or context.get("task") != "Agents/Executive/Executive"):
        raise PermissionError("Light control belongs to the Executive conversation")
    from .visualize import power_operation
    with power_operation():
        cancel = context.get("_capability_cancel_event")
        while not _LOCK.acquire(timeout=.1):
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Light operation cancelled")
        try:
            return _execute(args, context, params)
        finally:
            _LOCK.release()


def _paired_inventory(cancel):
    """Snapshot selection and bindings once, then require fresh reads before writes."""
    snapshot = _request({"command": "status"}, cancel)
    rows = snapshot.get("targets")
    if snapshot.get("protocol") != "matter" or not isinstance(rows, list) or not 1 <= len(rows) <= len(FIXTURES):
        raise ValueError("Matter paired fixture snapshot is empty or malformed")
    inventory = _inventory()
    selected = set()
    nodes = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Matter paired fixture snapshot is malformed")
        target = row.get("target")
        endpoints = row.get("endpoints")
        if (not isinstance(target, str) or target not in FIXTURES or target in selected
                or row.get("commissioned") is not True
                or not isinstance(endpoints, list) or len(endpoints) != 1):
            raise ValueError("Matter paired fixture snapshot has an unknown or ambiguous fixture")
        binding = _binding({"nodeId": row.get("nodeId"), "endpoint": endpoints[0]})
        if binding["nodeId"] in nodes:
            raise ValueError("Matter paired fixtures share an ambiguous node binding")
        inventory[target].update(binding)
        selected.add(target)
        nodes.add(binding["nodeId"])
    names = [name for name in FIXTURES if name in selected]
    return names, inventory


def _execute(args, context, params):
    cancel = context.get("_capability_cancel_event")
    selection = {}
    try:
        if args["target"] == "paired":
            names, inventory = _paired_inventory(cancel)
            selection = {"selected_targets": names,
                         "uncommissioned_targets": [name for name in FIXTURES if name not in names]}
        else:
            names = list(FIXTURES) if args["target"] == "all" else [args["target"]]
            inventory = _inventory()
    except (OSError, ValueError, RuntimeError) as error:
        return {"status":"failed", "target":args["target"], "delivery":"not_dispatched", "effect_applied":False,
                "failure":{"code":"light_precheck_failed", "message":str(error)}, "must_not_replay":True}
    attempted = context.setdefault("_lights_set_attempted_targets", set())
    receipts = context.setdefault("_lights_set_target_receipts", {})
    # A verified room setting may be refined once on an individual fixture.
    # Preserve the no-replay guard for identical requests and uncertain effects.
    group_settings = context.setdefault("_lights_verified_group_settings", {})
    target = args["target"]
    refinement = target in FIXTURES and target in group_settings and group_settings[target] != params
    if any(name in attempted for name in names) and not refinement:
        return {"status":"failed", **selection, "delivery":"not_dispatched", "effect_applied":False,
                "failure":{"code":"already_attempted"}, "must_not_replay":True}
    try:
        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            before = dict(zip(names, pool.map(lambda n: _read(n, inventory, cancel), names)))
    except (OSError, ValueError, RuntimeError) as error:
        return {"status":"failed", **selection, "delivery":"not_dispatched", "effect_applied":False,
                "failure":{"code":"light_precheck_failed", "message":str(error)}, "must_not_replay":True}
    if target in FIXTURES:
        group_settings.pop(target, None)

    def change(name):
        row = {"target":name,"status":"failed","delivery":"not_dispatched","effect_applied":False}
        if cancel is not None and cancel.is_set():
            row["failure"] = "cancelled"; return row
        if _matches(before[name], params):
            return {**row,"status":"completed","delivery":"not_needed","native":before[name],
                    **({"state": args["state"]} if "state" in args else {})}
        attempted.add(name); receipts[name] = row
        row.update(delivery="uncertain",effect_applied=None)
        try:
            # Explicitly preserve power when changing appearance only. Preserve each
            # untouched appearance component and verify it against the fresh precheck.
            desired = {"onOff": before[name]["onOff"], **params}
            after = _set(name, inventory, desired, cancel)["state"]
            preserved = {key: value for key, value in _appearance(before[name]).items() if key not in params}
            if (set(params) == {"onOff"} and _appearance(after) != _appearance(before[name])
                    or not _matches(after, preserved)):
                raise RuntimeError("Matter change did not preserve untouched appearance")
            row.update(status="completed",delivery="verified",effect_applied=True,native=after,verified_at=time.time())
            if "state" in args:
                row["state"] = args["state"]
        except (OSError, ValueError, RuntimeError) as error:
            row["failure"] = str(error)
        return row
    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        rows = list(pool.map(change,names))
    completed = all(r["status"] == "completed" for r in rows)
    if completed and target in {"all", "paired"}:
        group_settings.update((name, params) for name in names)
    applied = None if any(r["effect_applied"] is None for r in rows) else any(r["effect_applied"] for r in rows)
    return {"status":"completed" if completed else "failed","target":args["target"],
            **selection, "verified_targets": [row["target"] for row in rows if row["status"] == "completed"],
            **({"requested_state": args["state"]} if "state" in args else {}),
            **({"requested_brightness": args["brightness"]} if "brightness" in args else {}),
            **({"requested_color": args["color"]} if "color" in args else {}),
            "lights":rows,"effect_applied":applied,"delivery":"verified" if completed else "partial_or_uncertain","must_not_replay":True}
