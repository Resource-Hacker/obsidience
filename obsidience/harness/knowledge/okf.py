# Portions Copyright 2026 Google LLC
# SPDX-License-Identifier: Apache-2.0
# Adapted for Obsidience: functional codec with CRLF/body preservation, strict
# mapping check for falsy frontmatter, and OKF v0.3 conformance findings from SPEC.md.
"""Open Knowledge Format v0.3: the portable document contract.

This module is the one owner of OKF document framing and conformance. It
parses and serializes YAML-frontmatter Markdown, names the reserved
``index.md``/``log.md`` documents, and reports how a document or bundle
meets the specification. It knows nothing about Article types, the
``obsidience`` namespace, Task state, trust, review or execution; the
Obsidience Article profile in ``format`` is layered on top.

The framing and timestamp-preserving loader follow the Apache-2.0 reference
codec; the conformance rules follow OKF v0.3 SPEC.md:
https://github.com/open-knowledge-format/open-knowledge-format/blob/
527e81aff55992be21507e97004286789126f88c/SPEC.md
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

import yaml
from markdown_it import MarkdownIt


OKF_VERSION = "0.3"
RESERVED_FILENAMES = frozenset({"index.md", "log.md"})
LIFECYCLE_STATUSES = ("draft", "stable", "deprecated")
# Root keys the specification defines; producers may add any others (SPEC 4.1).
SPEC_FIELDS = frozenset({
    "type", "title", "description", "resource", "tags", "sources", "usage_window",
    "generated", "verified", "status", "superseded_by", "stale_after", "runtime",
    "parameters", "computation", "executor", "attester",
})
BUNDLE_INDEX_FIELDS = frozenset({"okf_version", "title", "description", "license"})

# SPEC 7: <scheme>:<id> (human:, team:, process:, or producer schemes) or <producer>/<version>.
_ACTOR = re.compile(r"[a-z][a-z0-9+.-]*:\S+|[A-Za-z0-9_.-]+/\S+")
_DATE_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}")
_LOG_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_FOOTNOTE = re.compile(r"\[\^([^\]\s]+)\](?!:)")
_WIKILINK = re.compile(r"\[\[[^\]\n]+\]\]")
_MARKDOWN = MarkdownIt("commonmark").enable("table")


class _Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """Keep authored timestamp spellings, including offsets, as strings."""


_Loader.yaml_implicit_resolvers = {
    key: [(tag, pattern) for tag, pattern in values
          if tag != "tag:yaml.org,2002:timestamp"]
    for key, values in _Loader.yaml_implicit_resolvers.items()
}


def parse(text: str) -> tuple[dict[str, Any], str]:
    """Split one OKF document into its frontmatter mapping and exact body.

    A document without frontmatter is returned whole as the body. Body line
    endings, including CRLF, are preserved byte for byte.
    """
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}, text
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        raise ValueError("Unterminated YAML frontmatter")
    raw = yaml.load("".join(lines[1:end]), Loader=_Loader)
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("YAML frontmatter must be a mapping")
    body = "".join(lines[end + 1:])
    if body.startswith("\r\n"):
        body = body[2:]
    elif body.startswith("\n"):
        body = body[1:]
    return raw, body


def serialize(raw: Mapping[str, Any], body: str) -> str:
    """Serialize metadata and body; unknown fields and types are not discarded."""
    header = yaml.safe_dump(dict(raw), sort_keys=False, allow_unicode=True)
    return f"---\n{header}---\n\n{body}" + ("" if body.endswith("\n") else "\n")


def is_reserved(path: str | Path) -> bool:
    """Reserved navigation/history documents are never concepts (SPEC 3.1).

    The comparison is case-insensitive so a case-folding filesystem cannot
    turn ``Index.md`` into a concept beside a reserved listing.
    """
    return PurePosixPath(str(path)).name.casefold() in RESERVED_FILENAMES


def resolve(href: str, path: str) -> str | None:
    """Bundle-relative target of a link or path (SPEC 6); None when it leaves the bundle.

    A leading ``/`` is bundle-relative; anything else is relative to ``path``.
    """
    target = unquote(urlsplit(href).path)
    if not target:
        return None
    target = target.lstrip("/") if target.startswith("/") else posixpath.join(posixpath.dirname(path), target)
    target = posixpath.normpath(target)
    return None if target in {".", ".."} or target.startswith("../") else target


def is_timestamp(value: Any) -> bool:
    """An RFC 3339 date-time with explicit offset, or a YYYY-MM-DD full-date (SPEC 5)."""
    if isinstance(value, datetime):
        return value.utcoffset() is not None
    if isinstance(value, date):
        return True
    if not isinstance(value, str):
        return False
    if _DATE_ONLY.fullmatch(value):
        try:
            date.fromisoformat(value)
            return True
        except ValueError:
            return False
    if "T" not in value and "t" not in value:
        return False
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00")).utcoffset() is not None
    except ValueError:
        return False


def timestamp(value: str | date | datetime) -> datetime:
    """Parse a value already accepted by ``is_timestamp`` into an aware UTC/offset datetime."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    if _DATE_ONLY.fullmatch(value):
        parsed = date.fromisoformat(value)
        return datetime(parsed.year, parsed.month, parsed.day, tzinfo=timezone.utc)
    return datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00"))


def is_actor(value: Any) -> bool:
    """``<producer>/<version>`` or ``<scheme>:<id>`` (SPEC 7)."""
    return isinstance(value, str) and _ACTOR.fullmatch(value) is not None


def normalize_verified(raw: Mapping[str, Any]) -> list[Any]:
    """A bare ``verified`` mapping is a one-element list (SPEC 5.2 / 11.2 MUST)."""
    verified = raw.get("verified")
    if isinstance(verified, Mapping):
        return [verified]
    return verified if isinstance(verified, list) else []


def trust_tier(raw: Mapping[str, Any]) -> str:
    """Compute OKF v0.3 advisory trust tier from current verification events only (SPEC 5.3).

    Advisory signal only — never access control or Article admission authority.
    """
    generated = raw.get("generated")
    gen_at = (timestamp(generated["at"])
              if isinstance(generated, Mapping) and is_timestamp(generated.get("at"))
              else None)
    current_actors: list[str] = []
    for event in normalize_verified(raw):
        if not isinstance(event, Mapping):
            continue
        actor, at_raw = event.get("by"), event.get("at")
        if not is_actor(actor) or not is_timestamp(at_raw):
            continue
        if gen_at is None or timestamp(at_raw) >= gen_at:
            current_actors.append(actor)
    if not current_actors:
        return "unverified"
    if any(actor.startswith("human:") for actor in current_actors):
        return "human-reviewed"
    return "machine-confirmed"


@dataclass(frozen=True, slots=True)
class Finding:
    """One conformance observation.

    ``error`` breaks SPEC 11 conformance; ``warning`` departs from SHOULD
    guidance in SPEC 3-10; ``info`` is a condition consumers must tolerate,
    such as a broken link or historical verification event.
    """

    path: str
    level: str
    rule: str
    message: str


def check_text(text: str, path: str, *, exists: Callable[[str], bool] | None = None,
               bundle_root: bool = False) -> list[Finding]:
    """Check one document's text; ``path`` is bundle-relative POSIX."""
    try:
        raw, body = parse(text)
    except (ValueError, yaml.YAMLError) as error:
        return [Finding(path, "error", "11", f"frontmatter is not parseable: {error}".splitlines()[0])]
    first = text.splitlines()[:1]
    findings = check_document(raw, body, path, exists=exists,
                              framed=bool(first) and first[0].strip() == "---",
                              bundle_root=bundle_root)
    if "\r\n" in text:
        findings.append(Finding(path, "info", "4", "uses CRLF line endings; the body round-trips unchanged"))
    return findings


def check_document(raw: Mapping[str, Any], body: str, path: str, *,
                   exists: Callable[[str], bool] | None = None, framed: bool = True,
                   bundle_root: bool = False) -> list[Finding]:
    """Check a parsed document against OKF v0.3 SPEC 3-11.

    ``exists`` answers whether a bundle-relative file exists, enabling the
    tolerated broken-link and unresolved-path observations.
    """
    name = PurePosixPath(path).name.casefold()
    if name == "index.md":
        return _check_index(raw, body, path, framed, bundle_root)
    if name == "log.md":
        return _check_log(body, path, framed)
    findings: list[Finding] = []

    def add(level: str, rule: str, message: str) -> None:
        findings.append(Finding(path, level, rule, message))

    # SPEC 3.2 / 11.1: a .md file without frontmatter or without type is not a concept.
    # Consumers skip it; validators SHOULD warn about it without marking the bundle non-conformant.
    if not framed:
        add("warning", "3.2", "markdown file has no YAML frontmatter block and is not an OKF concept")
        return findings
    kind = raw.get("type")
    if not isinstance(kind, str) or not kind.strip():
        add("warning", "3.2", "frontmatter has no non-empty string type and is not an OKF concept")
        return findings
    for key in ("title", "description", "resource"):
        if key in raw and raw[key] is not None and not isinstance(raw[key], str):
            add("warning", "4.1", f"{key} should be a string")
    if "tags" in raw and raw["tags"] is not None:
        tags = raw["tags"]
        if isinstance(tags, str):
            add("warning", "4.1", "tags should be a YAML list of strings (scalar treated as one tag)")
        elif not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
            add("warning", "4.1", "tags should be a YAML list of strings")
    if "status" in raw and raw["status"] is not None and raw["status"] != "" and raw["status"] not in LIFECYCLE_STATUSES:
        add("warning", "5.4", "status should be draft, stable or deprecated")
    if "stale_after" in raw and raw["stale_after"] is not None and raw["stale_after"] != "":
        if not is_timestamp(raw["stale_after"]):
            add("warning", "5.5", "stale_after should be an RFC 3339 date-time with offset or YYYY-MM-DD date")
    gen_at: datetime | None = None
    if "generated" in raw and raw["generated"] is not None:
        generated = raw["generated"]
        if not isinstance(generated, Mapping) or "by" not in generated:
            add("warning", "5.2", "generated should be a mapping with by")
        else:
            if not is_actor(generated["by"]):
                add("warning", "7", f"generated.by is not an actor: {generated['by']!r}")
            if "at" in generated and generated["at"] is not None:
                if not is_timestamp(generated["at"]):
                    add("warning", "5", "generated.at should be an RFC 3339 timestamp")
                else:
                    gen_at = timestamp(generated["at"])
    if "verified" in raw and raw["verified"] is not None and not isinstance(raw["verified"], (Mapping, list)):
        add("warning", "5.2", "verified should be a mapping or a list of mappings")
    else:
        for i, event in enumerate(normalize_verified(raw)):
            if not isinstance(event, Mapping):
                add("warning", "5.2", f"verified[{i}] should be a mapping with by and at")
                continue
            if not is_actor(event.get("by")):
                add("warning", "7", f"verified[{i}].by is not an actor: {event.get('by')!r}")
            if not is_timestamp(event.get("at")):
                add("warning", "5", f"verified[{i}].at should be an RFC 3339 timestamp")
            elif gen_at is not None and timestamp(event["at"]) < gen_at:
                add("info", "5.3", f"verified[{i}].at predates generated.at (historical verification)")
    findings.extend(Finding(path, *item) for item in _check_window(raw.get("usage_window"), "usage_window"))

    def path_value(value: Any, label: str, *, scope: bool = False) -> None:
        if not isinstance(value, str) or not value.strip():
            add("warning", "6.2", f"{label} should be a non-empty path or URI")
            return
        if len(urlsplit(value).scheme) > 1:  # An absolute URI; one letter is a drive.
            return
        target = resolve(value, path)
        if exists is not None and (target is None or not exists(target)):
            kind_text = "an unresolvable relative path or a scope descriptor" if scope else "an unresolvable relative path"
            add("info", "6.2", f"{label} {value!r} is not a file in this bundle; consumers read it as {kind_text}")

    if "resource" in raw and isinstance(raw["resource"], str) and raw["resource"].strip():
        path_value(raw["resource"], "resource")
    if "superseded_by" in raw and raw["superseded_by"] is not None and raw["superseded_by"] != "":
        if raw.get("status") != "deprecated":
            add("warning", "5.4", "superseded_by has meaning only when status is deprecated")
        path_value(raw["superseded_by"], "superseded_by")
    if "computation" in raw and raw["computation"] is not None and raw["computation"] != "":
        path_value(raw["computation"], "computation")
    for key in ("executor", "attester"):
        if key in raw and raw[key] is not None:
            if not isinstance(raw[key], Mapping) or "resource" not in raw[key]:
                add("warning", "10.2", f"{key} should be a mapping with resource")
            else:
                path_value(raw[key]["resource"], f"{key}.resource")
    if kind == "Attested Computation" and "runtime" not in raw:
        add("warning", "10.2", "an Attested Computation requires runtime")

    source_ids: set[str] = set()
    if "sources" in raw and raw["sources"] is not None:
        sources = raw["sources"]
        if isinstance(sources, Mapping):
            sources = [sources]
        elif not isinstance(sources, list):
            add("warning", "5.1", "sources should be a list of mappings")
            sources = []
        for i, source in enumerate(sources):
            label = f"sources[{i}]"
            if not isinstance(source, Mapping):
                add("warning", "5.1", f"{label} should be a mapping with resource")
                continue
            if "resource" not in source:
                add("warning", "5.1", f"{label}.resource is required")
            else:
                path_value(source["resource"], f"{label}.resource", scope=True)
            if "id" in source:
                if not isinstance(source["id"], str) or not source["id"].strip():
                    add("warning", "5.1", f"{label}.id should be a non-empty string")
                elif source["id"] in source_ids:
                    add("warning", "5.1", f"{label}.id {source['id']!r} repeats; ids are attribution keys")
                else:
                    source_ids.add(source["id"])
            if "author" in source and source["author"] is not None and not is_actor(source["author"]):
                add("warning", "7", f"{label}.author is not an actor: {source['author']!r}")
            if "usage_count" in source and (not isinstance(source["usage_count"], int)
                                            or isinstance(source["usage_count"], bool)
                                            or source["usage_count"] < 0):
                add("warning", "5.1", f"{label}.usage_count should be a non-negative integer")
            if "last_modified" in source and source["last_modified"] is not None and not is_timestamp(source["last_modified"]):
                add("warning", "5", f"{label}.last_modified should be an RFC 3339 timestamp")
            findings.extend(Finding(path, *item)
                            for item in _check_window(source.get("usage_window"), f"{label}.usage_window"))
    findings.extend(_check_body(body, path, source_ids, exists))
    return findings


def check_bundle(root: Path, *, exclude: Collection[str] = ()) -> list[Finding]:
    """Check every Markdown file of a bundle directory.

    Hidden entries and top-level names in ``exclude`` are skipped; the caller
    decides which application directories are not part of the bundle.
    """
    root = Path(root)
    files: set[str] = set()
    documents: list[str] = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if (any(part.startswith(".") for part in relative.parts)
                or relative.parts[0] in exclude or not path.is_file()):
            continue
        files.add(relative.as_posix())
        if path.suffix == ".md":
            documents.append(relative.as_posix())
    findings: list[Finding] = []
    for relative in documents:
        try:
            text = (root / relative).read_text(encoding="utf-8")
        except UnicodeError:
            findings.append(Finding(relative, "error", "4", "document is not UTF-8"))
            continue
        findings.extend(check_text(text, relative, exists=files.__contains__,
                                   bundle_root="/" not in relative))
    if "index.md" not in files:
        findings.append(Finding("index.md", "info", "8.1", "no bundle-root index.md declares okf_version"))
    return findings


def _check_window(window: Any, label: str) -> list[tuple[str, str, str]]:
    if window is None:
        return []
    if not isinstance(window, Mapping):
        return [("warning", "5.1", f"{label} should be a mapping with from and to")]
    return [("warning", "5", f"{label}.{key} should be an RFC 3339 timestamp")
            for key in ("from", "to") if not is_timestamp(window.get(key))]


def _check_body(body: str, path: str, source_ids: set[str],
                exists: Callable[[str], bool] | None) -> list[Finding]:
    findings = []
    cited: set[str] = set()
    if exists is None and "[[" not in body and "[^" not in body:
        return findings  # Nothing to observe without a file catalog.
    for block in _MARKDOWN.parse(body):
        if block.type != "inline":
            continue  # Code blocks and fences are examples, not links.
        line = (block.map or [0])[0] + 1
        depth = 0
        for token in block.children or []:
            if token.type == "link_open":
                depth += 1
                href = token.attrGet("href") or ""
                url = urlsplit(href)
                if url.scheme or url.netloc or not url.path.lower().endswith(".md"):
                    continue
                target = resolve(href, path)
                if target is None:
                    findings.append(Finding(path, "info", "6.1", f"line {line}: link {href!r} leaves the bundle"))
                elif exists is not None and not exists(target):
                    findings.append(Finding(path, "info", "6.1", f"line {line}: link {href!r} has no target yet"))
            elif token.type == "link_close":
                depth -= 1
            elif token.type == "text" and not depth:
                for match in _WIKILINK.finditer(token.content):
                    findings.append(Finding(path, "warning", "6.1",
                        f"line {line}: {match.group(0)} is not a Markdown link; OKF consumers do not follow it"))
                cited.update(_FOOTNOTE.findall(token.content))
    for label in sorted(cited - source_ids):
        findings.append(Finding(path, "warning", "5.1", f"footnote [^{label}] has no matching sources[].id"))
    return findings


def _check_index(raw: Mapping[str, Any], body: str, path: str, framed: bool,
                 bundle_root: bool) -> list[Finding]:
    findings = []
    if framed:
        if not bundle_root:
            findings.append(Finding(path, "error", "8",
                "subdirectory index.md must not carry frontmatter"))
        else:
            for key in ("okf_version", "title", "description", "license"):
                if key in raw and raw[key] is not None and not isinstance(raw[key], str):
                    findings.append(Finding(path, "warning", "8.1", f"index.md {key} should be a string"))
            # SPEC 8.1: bundle-root index.md allows okf_version, title, description, license, and extension keys.
            if "type" in raw:
                findings.append(Finding(path, "warning", "3.1",
                    "index.md is a reserved document and is never treated as a concept"))
    for number, line in enumerate(body.splitlines(), 1):
        text = line.strip()
        if text and not text.startswith(("#", "* ", "- ")):
            findings.append(Finding(path, "warning", "8",
                f"line {number}: index entries should be headings or link list items"))
            break
    return findings


def _check_log(body: str, path: str, framed: bool = False) -> list[Finding]:
    findings = []
    if framed:
        findings.append(Finding(path, "error", "9", "log.md must not carry frontmatter"))
    dates = []
    for number, line in enumerate(body.splitlines(), 1):
        if line.startswith("## "):
            heading = line[3:].strip()
            if not _LOG_DATE.fullmatch(heading):
                findings.append(Finding(path, "error", "9", f"line {number}: date heading {heading!r} is not YYYY-MM-DD"))
            else:
                dates.append(heading)
    if dates != sorted(dates, reverse=True):
        findings.append(Finding(path, "warning", "9", "log entries should be newest first"))
    return findings
