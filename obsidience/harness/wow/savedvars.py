"""Safe, read-only Lua SavedVariables parser for the Obsidience WoW addon.

Reads ``WTF/Account/<account>/SavedVariables/Obsidience.lua`` (with ``.bak``
fallback if mid-write), parses Lua assignments with a bounded pure-Python
recursive-descent parser (no ``eval``), and annotates every snapshot with
explicit freshness metadata (``exported_at``, ``file_mtime``, ``age_seconds``).
"""

from __future__ import annotations

import os
import stat
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .bridge import wow_account_name, wow_addon_name, wow_install_dir

MAX_SAVEDVARS_BYTES = 4_000_000
STALE_THRESHOLD_SECONDS = 1800  # 30 minutes


class SavedVarsError(ValueError):
    """Raised when a SavedVariables file is unsafe or malformed."""


class _LuaParser:
    """Bounded recursive-descent parser for WoW SavedVariables Lua files."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.n = len(text)
        self.pos = 0
        self.depth = 0

    def _skip_ws_and_comments(self) -> None:
        text, n = self.text, self.n
        while self.pos < n:
            ch = text[self.pos]
            if ch in " \t\r\n":
                self.pos += 1
            elif ch == "-" and self.pos + 1 < n and text[self.pos + 1] == "-":
                self.pos += 2
                if self.pos + 1 < n and text[self.pos : self.pos + 2] == "[[":
                    end = text.find("]]", self.pos + 2)
                    self.pos = n if end < 0 else end + 2
                else:
                    end = text.find("\n", self.pos)
                    self.pos = n if end < 0 else end + 1
            else:
                break

    def _peek(self) -> str:
        self._skip_ws_and_comments()
        return self.text[self.pos] if self.pos < self.n else ""

    def _read_ident(self) -> str:
        self._skip_ws_and_comments()
        start = self.pos
        while self.pos < self.n and (self.text[self.pos].isalnum() or self.text[self.pos] == "_"):
            self.pos += 1
        return self.text[start : self.pos]

    def _read_string(self) -> str:
        quote = self.text[self.pos]
        self.pos += 1
        out: list[str] = []
        text, n = self.text, self.n
        escapes = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"', "'": "'", "a": "\a", "b": "\b", "f": "\f", "v": "\v"}
        while self.pos < n:
            ch = text[self.pos]
            self.pos += 1
            if ch == quote:
                return "".join(out)
            if ch == "\\":
                if self.pos >= n:
                    raise SavedVarsError("Unterminated escape in Lua string")
                esc = text[self.pos]
                self.pos += 1
                if esc in escapes:
                    out.append(escapes[esc])
                elif esc.isdigit():
                    digits = esc
                    for _ in range(2):
                        if self.pos < n and text[self.pos].isdigit():
                            digits += text[self.pos]
                            self.pos += 1
                        else:
                            break
                    out.append(chr(int(digits) % 256))
                elif esc == "\n":
                    out.append("\n")
                else:
                    out.append(esc)
            else:
                out.append(ch)
        raise SavedVarsError("Unterminated Lua string")

    def _read_number(self) -> int | float:
        start = self.pos
        text, n = self.text, self.n
        if text[self.pos] in "+-":
            self.pos += 1
        if self.pos + 1 < n and text[self.pos : self.pos + 2] in ("0x", "0X"):
            self.pos += 2
            while self.pos < n and text[self.pos] in "0123456789abcdefABCDEF":
                self.pos += 1
            return int(text[start : self.pos], 16)
        is_float = False
        while self.pos < n and text[self.pos].isdigit():
            self.pos += 1
        if self.pos < n and text[self.pos] == ".":
            is_float = True
            self.pos += 1
            while self.pos < n and text[self.pos].isdigit():
                self.pos += 1
        if self.pos < n and text[self.pos] in "eE":
            is_float = True
            self.pos += 1
            if self.pos < n and text[self.pos] in "+-":
                self.pos += 1
            while self.pos < n and text[self.pos].isdigit():
                self.pos += 1
        token = text[start : self.pos]
        try:
            return float(token) if is_float else int(token)
        except ValueError as exc:
            raise SavedVarsError(f"Invalid Lua number: {token!r}") from exc

    def _read_table(self) -> list[Any] | dict[Any, Any]:
        self.depth += 1
        if self.depth > 48:
            raise SavedVarsError("Lua table nesting exceeds bound")
        try:
            self.pos += 1  # consume '{'
            seq_items: list[Any] = []
            mapping: dict[Any, Any] = {}
            next_index = 1
            has_explicit_keys = False

            while True:
                ch = self._peek()
                if not ch:
                    raise SavedVarsError("Unterminated Lua table")
                if ch == "}":
                    self.pos += 1
                    break
                if ch == "[":
                    self.pos += 1
                    key = self._read_value()
                    if self._peek() != "]":
                        raise SavedVarsError("Expected ']' after table key")
                    self.pos += 1
                    if self._peek() != "=":
                        raise SavedVarsError("Expected '=' after table key")
                    self.pos += 1
                    val = self._read_value()
                    has_explicit_keys = True
                    mapping[key] = val
                else:
                    saved = self.pos
                    ident = self._read_ident()
                    if ident and self._peek() == "=":
                        self.pos += 1
                        val = self._read_value()
                        has_explicit_keys = True
                        mapping[ident] = val
                    else:
                        self.pos = saved
                        val = self._read_value()
                        seq_items.append(val)
                        mapping[next_index] = val
                        next_index += 1

                sep = self._peek()
                if sep in (",", ";"):
                    self.pos += 1
                elif sep == "}":
                    continue
                else:
                    raise SavedVarsError(f"Unexpected token in Lua table: {sep!r}")

            if not has_explicit_keys:
                return seq_items
            # Normalize pure 1..N integer-keyed tables into Python lists.
            if mapping and all(isinstance(k, int) for k in mapping):
                keys = sorted(mapping)
                if keys == list(range(1, len(keys) + 1)):
                    return [mapping[i] for i in keys]
            return {str(k): v for k, v in mapping.items()}
        finally:
            self.depth -= 1

    def _read_value(self) -> Any:
        ch = self._peek()
        if not ch:
            raise SavedVarsError("Unexpected EOF reading Lua value")
        if ch == "{":
            return self._read_table()
        if ch in ('"', "'"):
            return self._read_string()
        if ch.isdigit() or (ch in "+-" and self.pos + 1 < self.n and (self.text[self.pos + 1].isdigit() or self.text[self.pos + 1] == ".")):
            return self._read_number()
        ident = self._read_ident()
        if ident == "true":
            return True
        if ident == "false":
            return False
        if ident == "nil":
            return None
        raise SavedVarsError(f"Unsupported Lua value token: {ident or ch!r}")

    def parse_assignments(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        while self._peek():
            name = self._read_ident()
            if not name:
                raise SavedVarsError(f"Expected assignment identifier at offset {self.pos}")
            if self._peek() != "=":
                raise SavedVarsError(f"Expected '=' after {name!r}")
            self.pos += 1
            result[name] = self._read_value()
            if self._peek() == ";":
                self.pos += 1
        return result


def parse_lua_savedvars(text: str) -> dict[str, Any]:
    return _LuaParser(text).parse_assignments()


def savedvars_dir() -> Path | None:
    install = wow_install_dir()
    account = wow_account_name()
    if account:
        cand = install / "WTF" / "Account" / account / "SavedVariables"
        if cand.is_dir():
            return cand
    acct_root = install / "WTF" / "Account"
    if not acct_root.is_dir():
        return None
    addon_file = f"{wow_addon_name()}.lua"
    candidates: list[Path] = []
    for child in sorted(acct_root.iterdir()):
        if child.name == "SavedVariables" or not child.is_dir() or child.is_symlink():
            continue
        sv = child / "SavedVariables"
        if sv.is_dir():
            if (sv / addon_file).is_file():
                return sv
            candidates.append(sv)
    return candidates[0] if candidates else None


def savedvars_path() -> Path | None:
    sv_dir = savedvars_dir()
    if sv_dir is None:
        return None
    return sv_dir / f"{wow_addon_name()}.lua"


def _read_regular_file(path: Path) -> tuple[str, float]:
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise SavedVarsError("SavedVariables path cannot traverse symlinks")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SavedVarsError("SavedVariables target is not a regular file")
        if st.st_size == 0 or st.st_size > MAX_SAVEDVARS_BYTES:
            raise SavedVarsError(f"SavedVariables file size out of bounds: {st.st_size}")
        raw = os.read(fd, st.st_size + 1)
    finally:
        os.close(fd)
    if len(raw) != st.st_size:
        raise SavedVarsError("SavedVariables changed during read")
    return raw.decode("utf-8", errors="replace"), st.st_mtime


def load_obsidience_db(path: Path | None = None) -> dict[str, Any]:
    """Read and parse ``Obsidience.lua`` SavedVariables with freshness metadata."""
    target = path or savedvars_path()
    if target is None:
        return {
            "available": False,
            "reason": "savedvars_dir_not_found",
            "hint": "Configure [wow].install_dir / [wow].account in obsidience.toml and launch WoW with the Obsidience addon enabled.",
        }

    candidates = [target, target.with_suffix(".lua.bak")]
    last_err: str | None = None
    for cand in candidates:
        if not cand.exists():
            continue
        try:
            text, mtime = _read_regular_file(cand)
            parsed = parse_lua_savedvars(text)
            db = parsed.get("ObsidienceDB")
            if not isinstance(db, dict):
                last_err = "ObsidienceDB table missing in SavedVariables"
                continue
            now = time.time()
            chars = db.get("characters")
            if not isinstance(chars, dict):
                chars = {}
            last_exported = db.get("lastExportedAt")
            ref_ts = float(last_exported) if isinstance(last_exported, (int, float)) and last_exported > 0 else mtime
            age_s = max(0, int(round(now - ref_ts)))
            return {
                "available": True,
                "path": str(cand),
                "used_backup": cand != target,
                "schema_version": db.get("schemaVersion", 1),
                "file_mtime": mtime,
                "file_mtime_iso": datetime.fromtimestamp(mtime, UTC).isoformat(),
                "last_character": db.get("lastCharacter"),
                "last_exported_at": ref_ts,
                "last_exported_iso": datetime.fromtimestamp(ref_ts, UTC).isoformat(),
                "age_seconds": age_s,
                "stale": age_s > STALE_THRESHOLD_SECONDS,
                "bridge_diag": db.get("bridgeDiag") if isinstance(db.get("bridgeDiag"), dict) else {},
                "chat_seq": int(db.get("chatSeq") or 0) if isinstance(db.get("chatSeq"), (int, float)) else 0,
                "chat_log": db.get("chatLog") if isinstance(db.get("chatLog"), list) else [],
                "characters": chars,
            }
        except (OSError, SavedVarsError) as exc:
            last_err = str(exc)

    return {
        "available": False,
        "path": str(target),
        "reason": "savedvars_not_yet_written" if last_err is None else "parse_error",
        "detail": last_err or "Obsidience.lua does not exist yet — restart WoW once so it loads the new Obsidience addon, then /reload or log out to flush data.",
    }


def select_character(db_result: dict[str, Any], query: str = "") -> tuple[str | None, dict[str, Any] | None]:
    chars = db_result.get("characters")
    if not isinstance(chars, dict) or not chars:
        return None, None
    needle = (query or "").strip().lower()
    if needle:
        for key, snap in chars.items():
            if not isinstance(snap, dict):
                continue
            ident = snap.get("identity") if isinstance(snap.get("identity"), dict) else {}
            name = str(ident.get("name") or "").lower()
            full = str(ident.get("fullName") or key).lower()
            if needle in {key.lower(), name, full}:
                return key, snap
        for key, snap in chars.items():
            if not isinstance(snap, dict):
                continue
            ident = snap.get("identity") if isinstance(snap.get("identity"), dict) else {}
            if needle in key.lower() or needle in str(ident.get("name") or "").lower():
                return key, snap
        return None, None

    last_key = db_result.get("last_character")
    if isinstance(last_key, str) and isinstance(chars.get(last_key), dict):
        return last_key, chars[last_key]

    best_key, best_snap, best_ts = None, None, -1.0
    for key, snap in chars.items():
        if not isinstance(snap, dict):
            continue
        ident = snap.get("identity") if isinstance(snap.get("identity"), dict) else {}
        ts = float(ident.get("exportedAt") or 0)
        if ts >= best_ts:
            best_key, best_snap, best_ts = key, snap, ts
    return best_key, best_snap


def summarize_character(char_key: str, snap: dict[str, Any]) -> dict[str, Any]:
    ident = snap.get("identity") if isinstance(snap.get("identity"), dict) else {}
    loc = snap.get("location") if isinstance(snap.get("location"), dict) else {}
    stats = snap.get("stats") if isinstance(snap.get("stats"), dict) else {}
    currency = snap.get("currency") if isinstance(snap.get("currency"), dict) else {}
    talents = snap.get("talents") if isinstance(snap.get("talents"), dict) else {}
    profs = snap.get("professions") if isinstance(snap.get("professions"), dict) else {}
    quests = snap.get("quests") if isinstance(snap.get("quests"), list) else []
    pet = snap.get("pet") if isinstance(snap.get("pet"), dict) else {}
    bags = snap.get("bags") if isinstance(snap.get("bags"), dict) else {}
    gear = snap.get("gear") if isinstance(snap.get("gear"), list) else []

    health_max = stats.get("healthMax")
    healthy = isinstance(health_max, (int, float)) and not isinstance(health_max, bool) and health_max > 0
    talent_summary = {
        "unspentPoints": talents.get("unspentPoints", 0),
        "tabs": [
            {"name": t.get("name"), "pointsSpent": t.get("pointsSpent", 0)}
            for t in (talents.get("tabs") or [])
            if isinstance(t, dict)
        ],
    }
    return {
        "characterKey": char_key,
        "identity": ident,
        "location": loc,
        "currency": currency,
        "statsSummary": {
            "healthMax": health_max,
            "powerName": stats.get("powerName"),
            "powerMax": stats.get("powerMax"),
            "attributes": stats.get("attributes"),
            "armor": stats.get("armor"),
            "attackPower": stats.get("attackPower"),
            "rangedAttackPower": stats.get("rangedAttackPower"),
            "meleeCrit": stats.get("meleeCrit"),
            "rangedCrit": stats.get("rangedCrit"),
            "spellCrit": stats.get("spellCrit"),
            "spellPower": stats.get("spellPower"),
            "healingBonus": stats.get("healingBonus"),
            "avgItemLevelEquipped": stats.get("avgItemLevelEquipped"),
        },
        "talentsSummary": talent_summary,
        "professions": {
            "primary": profs.get("primary") or [],
            "secondary": profs.get("secondary") or [],
        },
        "pet": pet if pet.get("exists") else {"exists": False},
        "equippedCount": len(gear),
        "activeQuestCount": len(quests),
        **({"quests": quests} if healthy else {}),
        "bagsSummary": {
            "freeSlots": bags.get("freeSlots"),
            "totalSlots": bags.get("totalSlots"),
        },
        **({"roleplay": snap["roleplay"]} if isinstance(snap.get("roleplay"), dict) else {}),
    }


def extract_section(db_result: dict[str, Any], *, section: str = "summary", character: str = "") -> dict[str, Any]:
    """Return one bounded section from the parsed SavedVariables snapshot."""
    if not db_result.get("available"):
        return dict(db_result)

    meta = {
        "available": True,
        "path": db_result["path"],
        "last_exported_iso": db_result["last_exported_iso"],
        "age_seconds": db_result["age_seconds"],
        "stale": db_result["stale"],
    }

    if section == "alts":
        alts = []
        for key, snap in sorted((db_result.get("characters") or {}).items()):
            if not isinstance(snap, dict):
                continue
            ident = snap.get("identity") if isinstance(snap.get("identity"), dict) else {}
            loc = snap.get("location") if isinstance(snap.get("location"), dict) else {}
            cur = snap.get("currency") if isinstance(snap.get("currency"), dict) else {}
            alts.append({
                "characterKey": key,
                "name": ident.get("name"),
                "realm": ident.get("realm"),
                "level": ident.get("level"),
                "class": ident.get("class"),
                "race": ident.get("race"),
                "zone": loc.get("zone"),
                "gold": cur.get("formatted"),
                "exportedIso": ident.get("exportedIso"),
            })
        return {**meta, "section": "alts", "characters": alts}

    char_key, snap = select_character(db_result, character)
    if not char_key or not isinstance(snap, dict):
        return {
            **meta,
            "section": section,
            "found": False,
            "error": f"No exported WoW character matched {character!r}",
            "available_characters": sorted((db_result.get("characters") or {}).keys()),
        }

    ident = snap.get("identity") if isinstance(snap.get("identity"), dict) else {}
    char_exported = ident.get("exportedAt")
    if isinstance(char_exported, (int, float)) and char_exported > 0:
        char_age = max(0, int(round(time.time() - float(char_exported))))
        meta["character_exported_iso"] = datetime.fromtimestamp(float(char_exported), UTC).isoformat()
        meta["age_seconds"] = char_age
        meta["stale"] = char_age > STALE_THRESHOLD_SECONDS

    if section == "summary":
        return {**meta, "section": "summary", "found": True, **summarize_character(char_key, snap)}
    if section == "character":
        return {
            **meta,
            "section": "character",
            "found": True,
            "characterKey": char_key,
            "identity": ident,
            "location": snap.get("location"),
            "currency": snap.get("currency"),
            "pet": snap.get("pet"),
        }
    if section in {"stats", "gear", "talents", "professions", "quests", "pet", "bags", "reputations", "spells"}:
        return {
            **meta,
            "section": section,
            "found": True,
            "characterKey": char_key,
            "name": ident.get("name"),
            "realm": ident.get("realm"),
            "level": ident.get("level"),
            "class": ident.get("class"),
            section: snap.get(section),
        }
    if section == "all":
        # Compact full view: omit spellbook & bag item rows to stay prompt-safe; request section='spells'|'bags' for full lists.
        compact = {k: v for k, v in snap.items() if k not in {"spells", "bags"}}
        bags = snap.get("bags") if isinstance(snap.get("bags"), dict) else {}
        compact["bagsSummary"] = {
            "freeSlots": bags.get("freeSlots"),
            "totalSlots": bags.get("totalSlots"),
            "distinctItems": len(bags.get("items") or []),
        }
        compact["spellCount"] = len(snap.get("spells") or [])
        return {**meta, "section": "all", "found": True, "characterKey": char_key, "data": compact}
    return {**meta, "found": False, "error": f"Unknown section: {section!r}"}
