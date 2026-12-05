"""Shared Wayland/ydotool/Hyprland transport for the Obsidience WoW addon.

Owns the single non-chat input path to the running World of Warcraft: Forever
client via the ``Obsidience`` addon's invisible EditBox (default ``F12`` ->
``Ctrl+V``) and secure reload binding (``CTRL-SHIFT-F12``).
"""

from __future__ import annotations

import fcntl
import glob
import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from ..config import CONFIG

_PASTE_LOCK = threading.Lock()
_LAST_PASTE_AT = 0.0
_MIN_PASTE_GAP_S = 0.30

_WOW_CLASSES = frozenset({"steam_app_0", "wow.exe", "world of warcraft"})
_EVIOCGKEY_BASE = 0x80004518  # _IOC(_IOC_READ, 'E', 0x18, len)
_KEY_MAX = 0x2FF
_KEY_BUF_LEN = (_KEY_MAX + 8) // 8
_MOD_KEYCODES = (29, 97, 42, 54, 56, 100)  # L/R Ctrl, L/R Shift, L/R Alt
_KEY_LEFTCTRL = 29
_KEY_LEFTSHIFT = 42
_KEY_LEFTALT = 56
_KEY_C = 46
_KEY_V = 47
_KEY_ENTER = 28
_YDOTOOL_TRIGGER_CODES: dict[str, int] = {
    "F1": 59, "F2": 60, "F3": 61, "F4": 62, "F5": 63, "F6": 64,
    "F7": 65, "F8": 66, "F9": 67, "F10": 68, "F11": 87, "F12": 88,
    "1": 2, "2": 3, "3": 4, "4": 5, "5": 6, "6": 7, "7": 8, "8": 9, "9": 10, "0": 11,
}

# Mirrors Obsidience/Chat.lua REFLEX_EMOTES (ALT-SHIFT-* direct hardware binds).
REFLEX_EMOTE_KEYBINDS: dict[str, str] = {
    "CHEER": "ALT-SHIFT-F1",
    "WAVE": "ALT-SHIFT-F2",
    "LAUGH": "ALT-SHIFT-F3",
    "SALUTE": "ALT-SHIFT-F4",
    "DANCE": "ALT-SHIFT-F5",
    "BOW": "ALT-SHIFT-F6",
    "ROAR": "ALT-SHIFT-F7",
    "FLEX": "ALT-SHIFT-F8",
    "RUDE": "ALT-SHIFT-F9",
    "TAUNT": "ALT-SHIFT-F10",
    "POINT": "ALT-SHIFT-1",
    "CHICKEN": "ALT-SHIFT-2",
    "CLAP": "ALT-SHIFT-3",
    "THANK": "ALT-SHIFT-4",
    "BYE": "ALT-SHIFT-5",
    "SHRUG": "ALT-SHIFT-6",
    "KNEEL": "ALT-SHIFT-7",
    "CACKLE": "ALT-SHIFT-8",
    "CHARGE": "ALT-SHIFT-9",
    "VICTORY": "ALT-SHIFT-0",
}

# Mirrors Obsidience/Bridge.lua VOICE_STATE_KEYBINDS (CTRL-SHIFT-F7..F11 direct
# zero-clipboard binds driving SquanchOn's center reticle visual-chirp glow:
# blue=listening, gold=thinking/processing, white=speaking/answered, idle=off).
COMPANION_VOICE_KEYBINDS: dict[str, str] = {
    "answered": "CTRL-SHIFT-F7",
    "listening": "CTRL-SHIFT-F8",
    "thinking": "CTRL-SHIFT-F9",
    "speaking": "CTRL-SHIFT-F10",
    "idle": "CTRL-SHIFT-F11",
}

_LAST_COMPANION_VOICE: tuple[str, float] = ("", 0.0)
_ENV_CACHE: tuple[dict[str, str], float] | None = None
_YDOTOOL_SOCK_CACHE: tuple[str | None, float] | None = None


def wow_config() -> dict[str, Any]:
    raw = CONFIG.extras.get("wow")
    return dict(raw) if isinstance(raw, dict) else {}


def wow_install_dir() -> Path:
    cfg = wow_config()
    raw = str(cfg.get("install_dir") or "").strip()
    if raw:
        return Path(raw)
    upd = CONFIG.extras.get("application_updates")
    if isinstance(upd, dict):
        wow_upd = upd.get("world_of_warcraft")
        if isinstance(wow_upd, dict) and wow_upd.get("install_dir"):
            return Path(str(wow_upd["install_dir"])) / "_forever_"
    return Path("/mnt/wow-drive/World of Warcraft/_forever_")


def wow_account_name() -> str:
    return str(wow_config().get("account") or "").strip()


def wow_addon_name() -> str:
    return str(wow_config().get("addon_name") or "Obsidience").strip() or "Obsidience"


def wow_addon_dir() -> Path:
    return wow_install_dir() / "Interface" / "AddOns" / wow_addon_name()


def graphical_env(*, fresh: bool = False) -> dict[str, str]:
    global _ENV_CACHE
    now = time.monotonic()
    if not fresh and _ENV_CACHE is not None and (now - _ENV_CACHE[1]) < 30.0:
        return dict(_ENV_CACHE[0])
    env = dict(os.environ)
    try:
        out = subprocess.check_output(["systemctl", "--user", "show-environment"], text=True, timeout=2)
        for line in out.splitlines():
            key, sep, val = line.partition("=")
            if sep and key in {"DISPLAY", "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE", "XDG_RUNTIME_DIR"}:
                env[key] = val
    except Exception:
        pass
    _ENV_CACHE = (dict(env), now)
    return env


def _hypr_active_window_fast(env: dict[str, str]) -> dict[str, Any]:
    """Query Hyprland activewindow directly over its UNIX socket (~0.1 ms)."""
    sig = env.get("HYPRLAND_INSTANCE_SIGNATURE") or ""
    xdg = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    if sig:
        sock_path = os.path.join(xdg, "hypr", sig, ".socket.sock")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(0.35)
                sock.connect(sock_path)
                sock.sendall(b"j/activewindow")
                chunks: list[bytes] = []
                while True:
                    data = sock.recv(4096)
                    if not data:
                        break
                    chunks.append(data)
                raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
                parsed = json.loads(raw) if raw else {}
                if isinstance(parsed, dict):
                    return parsed
        except Exception:
            pass
    try:
        raw_active = subprocess.check_output(["hyprctl", "activewindow", "-j"], text=True, env=env, timeout=2).strip()
        parsed = json.loads(raw_active) if raw_active else {}
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def is_wow_window(win: Any) -> bool:
    if not isinstance(win, dict) or not win.get("address"):
        return False
    cls = str(win.get("class") or "").strip().lower()
    init_cls = str(win.get("initialClass") or "").strip().lower()
    title = str(win.get("title") or "").strip().lower()
    return cls in _WOW_CLASSES or init_cls in _WOW_CLASSES or "world of warcraft" in title


def find_wow_window(env: dict[str, str]) -> tuple[dict[str, Any] | None, str | None]:
    """Return ``(wow_window, previous_active_address_if_different)``."""
    try:
        raw_active = subprocess.check_output(["hyprctl", "activewindow", "-j"], text=True, env=env, timeout=2).strip()
        active = json.loads(raw_active) if raw_active else {}
    except Exception:
        active = {}
    if is_wow_window(active):
        return active, None

    prev_addr = str(active.get("address") or "") if isinstance(active, dict) else ""
    try:
        raw_clients = subprocess.check_output(["hyprctl", "clients", "-j"], text=True, env=env, timeout=2).strip()
        clients = json.loads(raw_clients) if raw_clients else []
    except Exception:
        clients = []
    for client in clients:
        if isinstance(client, dict) and client.get("mapped") and is_wow_window(client):
            return client, (prev_addr or None)
    return None, None


def focus_window(env: dict[str, str], address: str) -> None:
    subprocess.run(
        ["hyprctl", "eval", f'hl.dispatch(hl.dsp.focus({{ window = {json.dumps("address:" + address)} }}))'],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=2,
        check=False,
    )


def modifiers_held() -> bool:
    """Check physical ``/dev/input/event*`` key bitmap via ``EVIOCGKEY``."""
    req = _EVIOCGKEY_BASE | (_KEY_BUF_LEN << 16)
    buf = bytearray(_KEY_BUF_LEN)
    for path in glob.glob("/dev/input/event*"):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            continue
        try:
            fcntl.ioctl(fd, req, buf, True)
            for code in _MOD_KEYCODES:
                if buf[code >> 3] & (1 << (code & 7)):
                    return True
        except OSError:
            pass
        finally:
            os.close(fd)
    return False


def ydotool_socket(env: dict[str, str]) -> str | None:
    cand = env.get("YDOTOOL_SOCKET")
    if cand and os.path.exists(cand):
        return cand
    xdg = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    for path in (os.path.join(xdg, ".ydotool_socket"), "/tmp/.ydotool_socket"):
        if os.path.exists(path):
            return path
    return None


def active_window_address(env: dict[str, str]) -> str:
    try:
        raw = subprocess.check_output(["hyprctl", "activewindow", "-j"], text=True, env=env, timeout=2).strip()
        data = json.loads(raw) if raw else {}
        return str(data.get("address") or "") if isinstance(data, dict) else ""
    except Exception:
        return ""


def send_ydotool_keys(env: dict[str, str], sock: str, *events: str, delay_ms: int = 15) -> None:
    yenv = dict(env)
    yenv["YDOTOOL_SOCKET"] = sock
    subprocess.run(
        ["ydotool", "key", "-d", str(delay_ms), *events],
        env=yenv,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        timeout=2,
        check=True,
    )


def send_hypr_key(env: dict[str, str], address: str, key: str, state: str | None = None, mods: str = "") -> None:
    fields: dict[str, str] = {"mods": mods, "key": key, "window": f"address:{address}"}
    if state is not None:
        fields["state"] = state
    lua_args = ",".join(f"{k}={json.dumps(v)}" for k, v in fields.items())
    fn = "send_key_state" if state else "send_shortcut"
    res = subprocess.run(
        ["hyprctl", "eval", f"hl.dispatch(hl.dsp.{fn}({{{lua_args}}}))"],
        env=env,
        capture_output=True,
        text=True,
        timeout=2,
        check=True,
    )
    out = (res.stdout or "").strip()
    if out and out != "ok":
        raise RuntimeError(f"Hyprland key dispatch rejected ({key}/{state}): {out[:200]}")


def deliver_payload(
    payload: str,
    *,
    auto_paste: bool = True,
    trigger_key: str | None = None,
    press_enter: bool = False,
    active_only: bool = False,
) -> dict[str, Any]:
    """Deliver a tagged Obsidience payload into the running WoW addon's hidden EditBox.

    When ``press_enter=True``, dispatches a real hardware Enter keypress right
    after Ctrl+V so Blizzard hardware-event-protected APIs (``SendChatMessage``
    for SAY/YELL, ``DoEmote``) execute cleanly inside ``OnEnterPressed``.
    When ``active_only=True``, skips delivery if WoW is not already the focused
    window so background live trace updates never steal desktop focus.
    """
    key = (trigger_key or str(wow_config().get("waypoint_trigger_key") or "F12")).strip() or "F12"
    env = graphical_env()
    wow_win, prev_addr = find_wow_window(env) if auto_paste else (None, None)

    if active_only:
        if not auto_paste or wow_win is None or str(prev_addr or "") != str(wow_win.get("address") or ""):
            return {"delivery": "skipped_inactive", "reason": "wow_not_focused"}

    if not auto_paste or wow_win is None:
        subprocess.run(
            ["wl-copy", "--", payload],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=True,
        )
        reason = "clipboard_only_mode" if not auto_paste else "wow_not_running"
        return {
            "delivery": "clipboard",
            "reason": reason,
            "hint": f"Payload copied to clipboard. Press {key} then Ctrl+V" + (" then Enter" if press_enter else "") + " in WoW to apply it.",
        }

    global _LAST_PASTE_AT
    with _PASTE_LOCK:
        # Respect Bridge.lua's PASTE_DEBOUNCE_SECONDS (0.25s) so back-to-back
        # panel + speech pastes never collide or get dropped.
        gap = _MIN_PASTE_GAP_S - (time.monotonic() - _LAST_PASTE_AT)
        if gap > 0:
            time.sleep(gap)
        result = _deliver_in_game_paste(
            payload,
            env=env,
            wow_win=wow_win,
            prev_addr=prev_addr,
            key=key,
            press_enter=press_enter,
        )
        _LAST_PASTE_AT = time.monotonic()
        return result


def _deliver_in_game_paste(
    payload: str,
    *,
    env: dict[str, str],
    wow_win: dict[str, Any],
    prev_addr: str | None,
    key: str,
    press_enter: bool,
) -> dict[str, Any]:
    deadline = time.monotonic() + 0.50
    while modifiers_held() and time.monotonic() < deadline:
        time.sleep(0.015)

    prev_clip = subprocess.run(["wl-paste", "-n"], env=env, capture_output=True, timeout=2)
    subprocess.run(
        ["wl-copy", "--", payload],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=2,
        check=True,
    )

    addr = str(wow_win["address"])
    switched_focus = False
    input_backend = "hyprland"
    try:
        ysock = ydotool_socket(env)
        trig_code = _YDOTOOL_TRIGGER_CODES.get(key.upper())
        if prev_addr and prev_addr != addr:
            focus_window(env, addr)
            switched_focus = True
            time.sleep(0.110)
        else:
            fast_paste = bool(ysock and trig_code is not None and not press_enter)
            time.sleep(0.015 if fast_paste else (0.035 if (ysock and trig_code is not None) else 0.100))

        if ysock and trig_code is not None and active_window_address(env) == addr:
            input_backend = "ydotool"
            key_delay = 6 if (not press_enter and not switched_focus) else 15
            send_ydotool_keys(env, ysock, f"{trig_code}:1", f"{trig_code}:0", delay_ms=key_delay)
            time.sleep(0.025 if (not press_enter and not switched_focus) else 0.045)
            send_ydotool_keys(
                env, ysock,
                f"{_KEY_LEFTCTRL}:1", f"{_KEY_V}:1", f"{_KEY_V}:0", f"{_KEY_LEFTCTRL}:0",
                delay_ms=key_delay,
            )
            if press_enter:
                time.sleep(0.045)
                send_ydotool_keys(env, ysock, f"{_KEY_ENTER}:1", f"{_KEY_ENTER}:0", delay_ms=15)
        else:
            send_hypr_key(env, addr, key, "down")
            time.sleep(0.030)
            send_hypr_key(env, addr, key, "up")
            time.sleep(0.060)
            send_hypr_key(env, addr, "Control_L", "down", mods="CTRL")
            time.sleep(0.020)
            send_hypr_key(env, addr, "v", mods="CTRL")
            time.sleep(0.020)
            send_hypr_key(env, addr, "Control_L", "up")
            if press_enter:
                time.sleep(0.045)
                send_hypr_key(env, addr, "Return", "down")
                time.sleep(0.020)
                send_hypr_key(env, addr, "Return", "up")
        time.sleep(0.060 if (not switched_focus and not press_enter and input_backend == "ydotool")
                   else (0.110 if (not switched_focus and input_backend == "ydotool") else 0.180))
    finally:
        if switched_focus and prev_addr:
            try:
                focus_window(env, prev_addr)
            except Exception:
                pass
        try:
            if prev_clip.returncode == 0 and prev_clip.stdout:
                subprocess.run(
                    ["wl-copy"],
                    input=prev_clip.stdout,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2,
                )
            else:
                subprocess.run(
                    ["wl-copy", "--clear"],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2,
                )
        except Exception:
            pass

    return {
        "delivery": "in_game_paste",
        "input_backend": input_backend,
        "window_address": addr,
        "window_pid": wow_win.get("pid"),
        "trigger_key": key,
        "press_enter": press_enter,
        "restored_focus": switched_focus,
    }


def trigger_wow_keybind(chord: str, *, active_only: bool = False) -> dict[str, Any]:
    """Send a single direct keybind chord (e.g. ``ALT-SHIFT-F1``) to WoW.

    Zero clipboard access and zero hidden EditBox paste — used by Squancher's
    instant voice reflex emote lane and reticle voice-state beacon.
    When ``active_only=True``, never steals focus from another foreground window.
    """
    parts = [p.strip().upper() for p in (chord or "").split("-") if p.strip()]
    if not parts:
        return {"ok": False, "reason": "empty_chord"}
    base_key = parts[-1]
    mod_names = parts[:-1]
    key_code = _YDOTOOL_TRIGGER_CODES.get(base_key)
    if key_code is None:
        return {"ok": False, "reason": f"unsupported_key:{base_key}"}

    mod_map = {"CTRL": _KEY_LEFTCTRL, "SHIFT": _KEY_LEFTSHIFT, "ALT": _KEY_LEFTALT}
    mod_codes: list[int] = []
    for m in mod_names:
        code = mod_map.get(m)
        if code is None:
            return {"ok": False, "reason": f"unsupported_mod:{m}"}
        if code not in mod_codes:
            mod_codes.append(code)

    env = graphical_env()
    if active_only:
        active = _hypr_active_window_fast(env)
        if not is_wow_window(active):
            return {"ok": False, "reason": "wow_not_focused"}
        wow_win, prev_addr = active, None
    else:
        wow_win, prev_addr = find_wow_window(env)
        if wow_win is None:
            return {"ok": False, "reason": "wow_not_running"}

    addr = str(wow_win["address"])
    switched_focus = False
    input_backend = "hyprland"
    # Share _PASTE_LOCK with deliver_payload so CTRL-SHIFT-F8..F11 voice-state
    # chords never collide mid-keystroke with F12 + Ctrl+V OBSCMD~ACTIVITY pastes.
    with _PASTE_LOCK:
        wait_s = 0.12 if active_only else 0.35
        deadline = time.monotonic() + wait_s
        while modifiers_held() and time.monotonic() < deadline:
            time.sleep(0.008)
        mods_still_held = modifiers_held()

        try:
            if prev_addr and prev_addr != addr:
                focus_window(env, addr)
                switched_focus = True
                time.sleep(0.060)

            ysock = ydotool_socket(env)
            already_active = active_only or (active_window_address(env) == addr)
            if ysock and not mods_still_held and already_active:
                input_backend = "ydotool"
                events = (
                    [f"{c}:1" for c in mod_codes]
                    + [f"{key_code}:1", f"{key_code}:0"]
                    + [f"{c}:0" for c in reversed(mod_codes)]
                )
                send_ydotool_keys(env, ysock, *events, delay_ms=2 if active_only else 10)
            else:
                hypr_mods = " ".join(mod_names)
                send_hypr_key(env, addr, base_key, mods=hypr_mods)
        finally:
            if switched_focus and prev_addr:
                try:
                    time.sleep(0.030)
                    focus_window(env, prev_addr)
                except Exception:
                    pass

    return {
        "ok": True,
        "delivery": "direct_keybind",
        "chord": chord.upper(),
        "input_backend": input_backend,
        "window_address": addr,
        "restored_focus": switched_focus,
    }


def notify_companion_voice_state(
    state: str,
    *,
    active_only: bool = True,
    force: bool = False,
) -> dict[str, Any]:
    """Update SquanchOn's center yellow reticle wayfinder voice glow cleanly."""
    global _LAST_COMPANION_VOICE
    norm = str(state or "idle").strip().lower()
    if norm not in COMPANION_VOICE_KEYBINDS:
        norm = "idle"
    now = time.monotonic()
    last_state, last_at = _LAST_COMPANION_VOICE
    if not force and norm == last_state and (now - last_at) < 0.8:
        return {"ok": True, "deduped": True, "state": norm}
    res = trigger_wow_keybind(COMPANION_VOICE_KEYBINDS[norm], active_only=active_only)
    if res.get("ok"):
        _LAST_COMPANION_VOICE = (norm, now)
    res["state"] = norm
    return res


def pull_live_context(*, trigger_key: str | None = None) -> dict[str, Any]:
    """Pull live in-memory RP context (target, group, recent chat) via ``ALT-F12`` -> ``Ctrl+C``.

    Snapshots and restores the Wayland clipboard cleanly in ``finally:``.
    Never reloads WoW and never reads process memory.
    """
    key = (trigger_key or str(wow_config().get("waypoint_trigger_key") or "F12")).strip() or "F12"
    env = graphical_env()
    wow_win, prev_addr = find_wow_window(env)
    if wow_win is None:
        return {"ok": False, "reason": "wow_not_running"}

    deadline = time.monotonic() + 0.40
    while modifiers_held() and time.monotonic() < deadline:
        time.sleep(0.015)

    prev_clip = subprocess.run(["wl-paste", "-n"], env=env, capture_output=True, timeout=2)
    sentinel = f"__OBS_PULL_EMPTY_{int(time.monotonic() * 1000)}__"
    subprocess.run(
        ["wl-copy", "--", sentinel],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=2,
        check=False,
    )

    addr = str(wow_win["address"])
    switched_focus = False
    raw_copied = ""
    try:
        if prev_addr and prev_addr != addr:
            focus_window(env, addr)
            switched_focus = True
            time.sleep(0.110)
        else:
            time.sleep(0.050)

        ysock = ydotool_socket(env)
        trig_code = _YDOTOOL_TRIGGER_CODES.get(key.upper())
        if ysock and trig_code is not None and active_window_address(env) == addr:
            send_ydotool_keys(
                env, ysock,
                f"{_KEY_LEFTALT}:1", f"{trig_code}:1", f"{trig_code}:0", f"{_KEY_LEFTALT}:0",
                delay_ms=15,
            )
            time.sleep(0.065)
            send_ydotool_keys(
                env, ysock,
                f"{_KEY_LEFTCTRL}:1", f"{_KEY_C}:1", f"{_KEY_C}:0", f"{_KEY_LEFTCTRL}:0",
                delay_ms=15,
            )
        else:
            send_hypr_key(env, addr, "Alt_L", "down", mods="ALT")
            time.sleep(0.020)
            send_hypr_key(env, addr, key, mods="ALT")
            time.sleep(0.020)
            send_hypr_key(env, addr, "Alt_L", "up")
            time.sleep(0.065)
            send_hypr_key(env, addr, "Control_L", "down", mods="CTRL")
            time.sleep(0.020)
            send_hypr_key(env, addr, "c", mods="CTRL")
            time.sleep(0.020)
            send_hypr_key(env, addr, "Control_L", "up")

        for _ in range(8):
            time.sleep(0.030)
            res = subprocess.run(["wl-paste", "-n"], env=env, capture_output=True, timeout=2)
            if res.returncode == 0:
                txt = res.stdout.decode("utf-8", errors="replace")
                if "OBSCTX_START:" in txt and ":OBSCTX_END" in txt:
                    raw_copied = txt
                    break
    finally:
        if switched_focus and prev_addr:
            try:
                focus_window(env, prev_addr)
            except Exception:
                pass
        try:
            if prev_clip.returncode == 0 and prev_clip.stdout:
                subprocess.run(
                    ["wl-copy"],
                    input=prev_clip.stdout,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2,
                )
            else:
                subprocess.run(
                    ["wl-copy", "--clear"],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2,
                )
        except Exception:
            pass

    if not raw_copied:
        return {"ok": False, "reason": "no_live_context_copied"}
    try:
        start = raw_copied.index("OBSCTX_START:") + len("OBSCTX_START:")
        end = raw_copied.rindex(":OBSCTX_END")
        parsed = json.loads(raw_copied[start:end])
        if not isinstance(parsed, dict):
            return {"ok": False, "reason": "invalid_context_payload"}
        return {"ok": True, "context": parsed, "window_address": addr, "restored_focus": switched_focus}
    except (ValueError, json.JSONDecodeError) as exc:
        return {"ok": False, "reason": f"json_decode_error: {exc}"}


def capture_wow_frame_data_url(*, max_width: int = 1600, jpeg_quality: int = 84) -> str | None:
    """Capture one passive resized JPEG frame of the monitor holding WoW (zero input/focus).

    On 32:9 super-ultrawide monitors (e.g. 5120x1440), center-crops to the 16:9 gameplay
    viewport so player nameplates, target frames, and chat stay razor-sharp for the VLM.
    """
    import base64
    import io
    from PIL import Image

    env = graphical_env()
    wow_win, _ = find_wow_window(env)
    if wow_win is None:
        return None
    mon_id = wow_win.get("monitor")
    output_name = None
    try:
        mons = json.loads(subprocess.check_output(["hyprctl", "monitors", "-j"], text=True, env=env, timeout=2))
        for m in mons:
            if isinstance(m, dict) and m.get("id") == mon_id:
                output_name = str(m.get("name") or "")
                break
    except Exception:
        output_name = None
    if not output_name:
        output_name = "HDMI-A-2"

    try:
        png_bytes = subprocess.check_output(["grim", "-o", output_name, "-"], env=env, timeout=3)
        im = Image.open(io.BytesIO(png_bytes)).convert("RGB")
        # Super-ultrawide (> 2.4 aspect): crop center 16:9 gameplay area (matches /sqedit & NVENC ring)
        if im.height > 0 and (im.width / im.height) > 2.4:
            crop_w = int(round(im.height * (16.0 / 9.0)))
            left = max(0, (im.width - crop_w) // 2)
            im = im.crop((left, 0, min(im.width, left + crop_w), im.height))
        if im.width > max_width:
            new_h = max(1, int(round(im.height * (max_width / im.width))))
            im = im.resize((max_width, new_h), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=jpeg_quality)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{b64}"
    except Exception:
        return None


_NVENC_RING_SEG_DURATION_S = 2.0


def _wow_nvenc_ring_dir() -> Path:
    xdg_rt = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(xdg_rt) / "obsidience-screen-replay" / "samsung" / ".ring"


def _list_nvenc_ring_segments() -> list[tuple[float, Path]]:
    """Return completed NVENC MPEG-TS ring segments sorted oldest -> newest as (mtime, path)."""
    ring_dir = _wow_nvenc_ring_dir()
    if not ring_dir.is_dir():
        return []
    now = time.time()
    raw: list[tuple[float, int, Path]] = []
    try:
        for p in ring_dir.iterdir():
            if not (p.name.startswith("seg_") and p.name.endswith(".ts")):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size < 16_384:
                continue
            raw.append((st.st_mtime, st.st_size, p))
    except OSError:
        return []
    if not raw:
        return []
    raw.sort(key=lambda row: row[0])
    # If the newest segment is still being actively written (very fresh & tiny), skip it
    # when we have an older completed segment right behind it.
    if len(raw) >= 2:
        newest_mt, newest_sz, _ = raw[-1]
        prev_sz = raw[-2][1]
        if (now - newest_mt) < 0.25 and newest_sz < int(prev_sz * 0.35):
            raw.pop()
    # Reject stale ring (>12s old -> stream capture paused/stopped)
    if (now - raw[-1][0]) > 12.0:
        return []
    return [(mt, p) for mt, _, p in raw]


def _decode_ring_frame_data_url(
    seg_path: Path,
    offset_s: float,
    *,
    max_width: int = 1600,
    jpeg_qscale: int = 4,
) -> str | None:
    """Decode one crisp JPEG frame at ``offset_s`` from a 2s NVENC ring segment (CPU, ~50ms)."""
    import base64

    try:
        seg_bytes = seg_path.read_bytes()
    except OSError:
        return None
    if len(seg_bytes) < 16_384:
        return None
    off = max(0.0, min(1.85, float(offset_s)))
    cmd = [
        "ffmpeg", "-hide_banner", "-v", "error", "-threads", "4",
        "-i", "pipe:0",
        "-ss", f"{off:.2f}",
        "-frames:v", "1",
        "-vf", f"scale='min({int(max_width)},iw)':-2",
        "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", str(int(jpeg_qscale)),
        "pipe:1",
    ]
    try:
        proc = subprocess.run(cmd, input=seg_bytes, capture_output=True, timeout=3.0, check=False)
        if proc.returncode != 0 or len(proc.stdout) < 1024:
            # Retry at keyframe 0.0s in case offset exceeded slightly shorter segment
            cmd_fb = [
                "ffmpeg", "-hide_banner", "-v", "error", "-threads", "4",
                "-i", "pipe:0",
                "-frames:v", "1",
                "-vf", f"scale='min({int(max_width)},iw)':-2",
                "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", str(int(jpeg_qscale)),
                "pipe:1",
            ]
            proc = subprocess.run(cmd_fb, input=seg_bytes, capture_output=True, timeout=3.0, check=False)
        if proc.returncode == 0 and len(proc.stdout) >= 1024:
            return "data:image/jpeg;base64," + base64.b64encode(proc.stdout).decode("ascii")
    except Exception:
        return None
    return None


def _pick_ring_segment(segs: list[tuple[float, Path]], target_wall: float) -> tuple[Path, float]:
    """Find the (segment, offset_s) best covering ``target_wall``."""
    # Segments cover roughly [mtime - 2.0, mtime]
    for mt, p in segs:
        start_wall = mt - _NVENC_RING_SEG_DURATION_S
        if start_wall - 0.15 <= target_wall <= mt + 0.15:
            return p, max(0.0, min(1.85, target_wall - start_wall))
    if target_wall < segs[0][0] - _NVENC_RING_SEG_DURATION_S:
        return segs[0][1], 0.0
    return segs[-1][1], 1.5


def capture_wow_replay_frames(
    *,
    speech_onset_ns: int | None = None,
    past_lookback: bool = False,
    max_width: int = 1600,
) -> list[tuple[str, str]]:
    """Capture utterance-aligned crisp 16:9 WoW frame(s) from the live NVENC ring buffer.

    Returns a list of ``(label, data_url)`` pairs ordered chronologically (oldest -> newest).
    When ``speech_onset_ns`` is supplied (from ``speech_timing["speech_onset"]``), extracts the
    exact frame from when the owner started speaking (plus an earlier lookback frame when asking
    about someone who just walked away) alongside the current frame — solving the "who was
    standing in front of me?" race where a player walks off before STT finishes.
    Falls back cleanly to ``capture_wow_frame_data_url()`` if the NVENC ring is inactive.
    """
    from concurrent.futures import ThreadPoolExecutor

    segs = _list_nvenc_ring_segments()
    if not segs:
        fb = capture_wow_frame_data_url(max_width=max_width)
        return [("WoW viewport (current moment)", fb)] if fb else []

    now_wall = time.time()
    now_mono_ns = time.monotonic_ns()
    targets: list[tuple[float, str]] = []

    onset_age: float | None = None
    if isinstance(speech_onset_ns, int) and speech_onset_ns > 0:
        onset_age = max(0.0, min(58.0, (now_mono_ns - speech_onset_ns) / 1e9))

    if past_lookback:
        base_age = (onset_age + 0.35) if onset_age is not None else 2.2
        earlier_age = min(56.0, base_age + 3.2)
        targets.append((
            now_wall - earlier_age,
            f"WoW viewport ~{earlier_age:.1f}s ago (just before you spoke — check for anyone who walked away)",
        ))
        targets.append((
            now_wall - base_age,
            f"WoW viewport ~{base_age:.1f}s ago (when you started speaking — read nameplates right in front of you)",
        ))
        targets.append((segs[-1][0] - 0.15, "WoW viewport right now (current frame)"))
    elif onset_age is not None and onset_age >= 1.1:
        base_age = onset_age + 0.35
        targets.append((
            now_wall - base_age,
            f"WoW viewport ~{base_age:.1f}s ago (exact moment you started speaking — check characters/nameplates here first)",
        ))
        targets.append((segs[-1][0] - 0.15, "WoW viewport right now (current frame)"))
    else:
        targets.append((segs[-1][0] - 0.15, "WoW viewport right now (current frame)"))

    # Deduplicate target timestamps closer than 0.8s
    deduped: list[tuple[float, str]] = []
    for tw, lbl in targets:
        if deduped and abs(tw - deduped[-1][0]) < 0.8:
            deduped[-1] = (tw, lbl)
        else:
            deduped.append((tw, lbl))

    jobs = [(_pick_ring_segment(segs, tw), lbl) for tw, lbl in deduped]
    frames: list[tuple[str, str]] = []
    if len(jobs) == 1:
        (seg_p, off_s), lbl = jobs[0]
        url = _decode_ring_frame_data_url(seg_p, off_s, max_width=max_width)
        if url:
            frames.append((lbl, url))
    else:
        with ThreadPoolExecutor(max_workers=min(3, len(jobs))) as pool:
            futs = [
                (lbl, pool.submit(_decode_ring_frame_data_url, seg_p, off_s, max_width=max_width))
                for (seg_p, off_s), lbl in jobs
            ]
            for lbl, fut in futs:
                try:
                    url = fut.result(timeout=3.5)
                    if url:
                        frames.append((lbl, url))
                except Exception:
                    continue

    if not frames:
        fb = capture_wow_frame_data_url(max_width=max_width)
        if fb:
            frames.append(("WoW viewport (current moment)", fb))
    return frames


def send_secure_reload(*, trigger_key: str | None = None) -> dict[str, Any]:
    """Trigger ``ObsidienceDevReloadButton`` (``CTRL-SHIFT-F12``) via ydotool — zero chat, zero clipboard."""
    key = (trigger_key or str(wow_config().get("waypoint_trigger_key") or "F12")).strip() or "F12"
    trig_code = _YDOTOOL_TRIGGER_CODES.get(key.upper(), 88)
    env = graphical_env()
    sock = ydotool_socket(env)
    wow_win, prev_addr = find_wow_window(env)
    if not (sock and wow_win):
        raise RuntimeError("WoW window or ydotoold socket unavailable")

    deadline = time.monotonic() + 0.50
    while modifiers_held() and time.monotonic() < deadline:
        time.sleep(0.015)

    addr = str(wow_win["address"])
    switched = False
    try:
        if prev_addr and prev_addr != addr:
            focus_window(env, addr)
            switched = True
            time.sleep(0.08)
        if active_window_address(env) != addr:
            raise RuntimeError("Failed to focus WoW for secure reload")
        send_ydotool_keys(
            env, sock,
            f"{_KEY_LEFTCTRL}:1", f"{_KEY_LEFTSHIFT}:1", f"{trig_code}:1",
            f"{trig_code}:0", f"{_KEY_LEFTSHIFT}:0", f"{_KEY_LEFTCTRL}:0",
            delay_ms=15,
        )
        time.sleep(0.10)
    finally:
        if switched and prev_addr:
            try:
                focus_window(env, prev_addr)
            except Exception:
                pass
    return {
        "delivery": "secure_keybind",
        "input_backend": "ydotool",
        "chord": f"CTRL-SHIFT-{key.upper()}",
        "window_address": addr,
        "restored_focus": switched,
    }
