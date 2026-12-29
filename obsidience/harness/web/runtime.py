"""Bounded public-web acquisition for the researcher.

Search is discovery only. Acquisition revalidates every redirect and extracts
readable text. The researcher fetch commits that exact tool output to immutable
Source; ephemeral reference consumers may acquire without publishing it.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import httpx
from markdownify import MarkdownConverter
from lxml import html as lxml_html
from trafilatura import extract as extract_article

from ..config import PROJECT_ROOT

WEB_WORKER_MODULE = "obsidience.harness.web.worker"
from ..knowledge.source import ingest_source
from . import searxng

MAX_QUERY_CHARS = 300
MAX_RESULTS = 8
MAX_RESPONSE_BYTES = 2_000_000
MAX_FETCH_CHARS = 240_000
MAX_REDIRECTS = 5
_ALLOWED_CONTENT_TYPES = {
    "application/atom+xml",
    "application/json",
    "application/ld+json",
    "application/rss+xml",
    "application/xhtml+xml",
    "application/xml",
    "text/html",
    "text/markdown",
    "text/plain",
    "text/xml",
}
_SKIP_TAGS = {"canvas", "noscript", "script", "style", "svg", "template"}


class WebError(ValueError):
    """A web acquisition failed its bounded contract."""


class _ResearchMarkdown(MarkdownConverter):
    """Preserve document structure without fetching linked resources.

    The OKF reference fetcher demonstrates Markdownify for research extraction;
    Obsidience keeps acquisition and immutable Source capture in this runtime.
    """

    def __init__(self, page_url: str) -> None:
        super().__init__(heading_style="ATX", bullets="-", autolinks=False)
        self.page_url = page_url

    def process_tag(self, node, parent_tags=None):
        if node.name in _SKIP_TAGS or node.name == "head":
            return ""
        return super().process_tag(node, parent_tags=parent_tags)

    def convert_soup(self, soup):
        title = re.sub(r"\s+", " ", soup.title.get_text(" ", strip=True)).strip() if soup.title else ""
        body = super().convert_soup(soup).strip()
        if title and not body.startswith(f"# {title}"):
            body = f"# {title}\n\n{body}"
        return body

    def convert_a(self, el, text, parent_tags):
        href = _outgoing_url(el.get("href"), self.page_url)
        if href is None:
            return text
        el["href"] = href
        return super().convert_a(el, text, parent_tags)

    def convert_img(self, el, text, parent_tags):
        # Keep readable alt text without loading or publishing image resources.
        return self.escape(str(el.get("alt") or ""), parent_tags)


def _outgoing_url(value: object, page_url: str) -> str | None:
    """Retain only usable discovery links; never fetch them implicitly."""
    href = str(value or "").strip()
    if not href or href.startswith("#") or any(ord(char) < 32 for char in href):
        return None
    try:
        absolute = urljoin(page_url, href)
        parsed = urlsplit(absolute)
        if (
            len(absolute) > 2_000
            or parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            return None
        parsed.port
    except ValueError:
        return None
    return quote(absolute, safe=":/?#[]@!$&'*+,;=%~")


def _article_markdown(text: str, page_url: str) -> str | None:
    """Use Trafilatura's pure extractor for marked articles, not generic docs.

    HTTP acquisition and Source capture stay outside the extractor. Sparse or
    unmarked documents retain the existing structure-preserving Markdown path.
    """
    try:
        tree = lxml_html.fromstring(
            text,
            parser=lxml_html.HTMLParser(no_network=True, remove_comments=True),
        )
    except (ValueError, lxml_html.etree.ParserError):
        return None
    # Strip any remaining XML comments or processing instructions before handing
    # the tree to Trafilatura (under lxml 6+, assigning .tag on _Comment raises TypeError).
    lxml_html.etree.strip_elements(
        tree,
        lxml_html.etree.Comment,
        lxml_html.etree.ProcessingInstruction,
        with_tail=False,
    )
    marked = tree.tag == "article" or bool(tree.xpath(
        './/article | .//meta[@property="og:type" and @content="article"]'
        ' | .//*[@itemtype="https://schema.org/NewsArticle"]'
        ' | .//*[@itemtype="https://schema.org/Article"]'
    )) or any(
        re.search(r'"@type"\s*:\s*"(?:NewsArticle|Article|BlogPosting)"', node.text or "")
        for node in tree.xpath('.//script[@type="application/ld+json"]')
    )
    if not marked:
        return None
    for anchor in list(tree.iter("a")):
        href = _outgoing_url(anchor.get("href"), page_url)
        if href is None:
            anchor.drop_tag()
        else:
            anchor.set("href", href)
    try:
        extracted = extract_article(
            tree, url=page_url, output_format="markdown", include_comments=False,
            include_links=True, include_formatting=True, with_metadata=True,
            favor_precision=True,
        )
    except (TypeError, AttributeError, ValueError):
        return None
    if not extracted:
        return None
    # Metadata alone does not establish a useful article extraction. Short
    # or unusual documents fall back without discarding the captured evidence.
    body = extracted.split("\n---\n", 1)[-1]
    return extracted.strip() if len(body.strip()) >= 200 else None


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise WebError("web fetch cancelled before Source capture")


def validate_fetch_url(value: object) -> str:
    """Validate one input's syntax before any batch request can start."""
    raw = _bounded_text(value, "url", 2_000)
    try:
        parsed = urlsplit(raw)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise WebError("url must be an absolute HTTP or HTTPS URL")
        if parsed.username is not None or parsed.password is not None:
            raise WebError("url credentials are not allowed")
        parsed.port
    except ValueError as exc:
        if isinstance(exc, WebError):
            raise
        raise WebError("url is malformed or its port is invalid") from exc
    if any(ord(char) < 32 for char in raw):
        raise WebError("url contains control characters")
    normalized = quote(
        urlunsplit((parsed.scheme, parsed.netloc, parsed.path or "/", parsed.query, "")),
        safe=":/?#[]@!$&'*+,;=%~",
    )
    if len(normalized) > 2_000:
        raise WebError("encoded url exceeds its bound")
    return normalized


def _bounded_text(value: object, field: str, maximum: int) -> str:
    if not isinstance(value, str):
        raise WebError(f"{field} must be a string")
    text = value.replace("\x00", "").strip()
    if not text:
        raise WebError(f"{field} must not be empty")
    if len(text) > maximum:
        raise WebError(f"{field} exceeds its bound")
    return text


def _public_url(value: object, *, previous_scheme: str | None = None) -> str:
    raw = validate_fetch_url(value)
    parsed = urlsplit(raw)
    if previous_scheme == "https" and parsed.scheme != "https":
        raise WebError("HTTPS redirects may not downgrade to HTTP")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise WebError("url port is invalid") from exc
    try:
        addresses = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise WebError(f"url host did not resolve: {parsed.hostname}") from exc
    if not addresses:
        raise WebError("url host did not resolve")
    for address in addresses:
        candidate = ipaddress.ip_address(address[4][0].split("%", 1)[0])
        if not candidate.is_global:
            raise WebError("url resolves to a non-public address")
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path or "/", parsed.query, ""))


def _search_worker(query: str, limit: int) -> list[dict]:
    request = json.dumps({"query": query, "limit": limit})
    env = {
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(PROJECT_ROOT),
    }
    process = subprocess.Popen(
        [sys.executable, "-m", WEB_WORKER_MODULE],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        start_new_session=True,
    )
    try:
        output, error = process.communicate(request, timeout=30)
    except subprocess.TimeoutExpired as exc:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        raise WebError("web search timed out") from exc
    if process.returncode != 0:
        raise WebError(f"web search failed: {(error or output).strip()[:300]}")
    try:
        envelope = json.loads(output)
    except json.JSONDecodeError as exc:
        raise WebError("web search returned an invalid response") from exc
    if not isinstance(envelope, dict) or not envelope.get("ok"):
        raise WebError(str(envelope.get("error") if isinstance(envelope, dict) else "web search failed"))
    rows = envelope.get("results")
    if not isinstance(rows, list):
        raise WebError("web search returned invalid results")
    return rows


def _searxng_search(query: str, limit: int) -> list[dict]:
    if not searxng.url():
        raise WebError("local SearXNG is not configured")
    try:
        rows = searxng.search(query, language="en-US")
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        raise WebError("local SearXNG search failed") from exc
    if not isinstance(rows, list):
        raise WebError("local SearXNG returned invalid results")
    # A few spares cover rows the public-address check drops.
    return [{"title": row.get("title"), "href": row.get("url"), "body": row.get("content")}
            for row in rows[:limit + 3] if isinstance(row, dict)]


def search_web(query: object, limit: object = 5) -> dict:
    normalized_query = _bounded_text(query, "query", MAX_QUERY_CHARS)
    try:
        safe_limit = max(1, min(int(limit), MAX_RESULTS))
    except (TypeError, ValueError) as exc:
        raise WebError("limit must be an integer") from exc
    try:
        rows = _searxng_search(normalized_query, safe_limit)
    except WebError:
        rows = []
    if not rows:
        # Direct DDGS scraping remains the fallback when SearXNG is unavailable.
        rows = [raw for raw in _search_worker(normalized_query, safe_limit) if isinstance(raw, dict)]

    def public(raw: dict) -> str | None:
        try:
            return _public_url(raw.get("href") or raw.get("url"))
        except WebError:
            return None

    # Resolve result hosts concurrently; serial cold lookups added ~0.3 s.
    with ThreadPoolExecutor(max_workers=max(1, min(len(rows), MAX_RESULTS))) as pool:
        urls = list(pool.map(public, rows))
    results = []
    for raw, url in zip(rows, urls):
        if url is None:
            continue
        results.append({
            "title": str(raw.get("title") or url)[:300],
            "url": url,
            "description": str(raw.get("body") or raw.get("description") or "")[:1_200],
        })
        if len(results) >= safe_limit:
            break
    if not results:
        raise WebError("web search returned no public results")
    return {"query": normalized_query, "results": results}


def _decode_response(response: httpx.Response, material: bytes) -> tuple[str, str]:
    media = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media not in _ALLOWED_CONTENT_TYPES:
        raise WebError(f"unsupported web content type: {media or '(missing)'}")
    encoding = response.encoding or "utf-8"
    text = material.decode(encoding, errors="replace").replace("\x00", "").strip()
    if media in {"text/html", "application/xhtml+xml"}:
        try:
            text = (_article_markdown(text, str(response.url))
                    or _ResearchMarkdown(str(response.url)).convert(text).strip())
        except RecursionError as exc:
            raise WebError("HTML nesting exceeds the extraction limit") from exc
        media_type = "text/markdown"
    elif media in {"application/json", "application/ld+json"}:
        media_type = "application/json"
    else:
        media_type = "text/plain"
    if not text:
        raise WebError("web page contained no readable text")
    return text[:MAX_FETCH_CHARS], media_type


def acquire_web(url: object, *, cancel_event: threading.Event | None = None) -> dict:
    """Read a bounded public page without publishing Source or Knowledge.

    Ephemeral reference consumers share the researcher's acquisition safeguards;
    only ``fetch_web`` below commits evidence to the Source authority.
    """
    _check_cancelled(cancel_event)
    current = _public_url(url)
    with httpx.Client(
        follow_redirects=False,
        timeout=httpx.Timeout(20.0, connect=10.0),
        trust_env=False,
        headers={
            "Accept": "text/html, text/plain, text/markdown, application/json, application/xml;q=0.8",
            "User-Agent": "Obsidience-Research/0.1 (+local evidence capture)",
        },
    ) as client:
        for redirect_count in range(MAX_REDIRECTS + 1):
            _check_cancelled(cancel_event)
            with client.stream("GET", current) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location or redirect_count >= MAX_REDIRECTS:
                        raise WebError("web redirect limit exceeded")
                    current = _public_url(
                        urljoin(current, location), previous_scheme=urlsplit(current).scheme,
                    )
                    continue
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    raise WebError(f"web fetch returned HTTP {response.status_code}") from exc
                chunks: list[bytes] = []
                size = 0
                for chunk in response.iter_bytes():
                    _check_cancelled(cancel_event)
                    size += len(chunk)
                    if size > MAX_RESPONSE_BYTES:
                        raise WebError("web response exceeds the 2 MB acquisition bound")
                    chunks.append(chunk)
                _check_cancelled(cancel_event)
                content, media_type = _decode_response(response, b"".join(chunks))
                captured_at = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
                _check_cancelled(cancel_event)
                return {
                    "url": current,
                    "status": response.status_code,
                    "content": content,
                    "media_type": media_type,
                    "captured_at": captured_at,
                    "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                }
    raise WebError("web fetch failed")


def fetch_web(
    url: object, *, activation_key: str | None = None,
    cancel_event: threading.Event | None = None,
) -> dict:
    page = acquire_web(url, cancel_event=cancel_event)
    _check_cancelled(cancel_event)
    source = ingest_source(
        source_type="tool", source_ref=page["url"], media_type=page["media_type"],
        captured_at=page["captured_at"], content=page["content"], activation_key=activation_key,
    )
    return {"url": page["url"], "status": page["status"], "content": page["content"],
            "citation": source["citation"], "content_sha256": source["content_sha256"],
            "created": source["created"]}
