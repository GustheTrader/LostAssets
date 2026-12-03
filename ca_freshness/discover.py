"""Find bulk property files linked from the official SCO download page."""

from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin

from ca_freshness.safety import (
    OFFICIAL_CATALOG_URL,
    PolicyError,
    assert_bulk_file_url,
    assert_catalog_page_url,
)


@dataclass(frozen=True)
class DiscoveredFile:
    url: str
    label: str
    role: str  # all_records | value_band


@dataclass(frozen=True)
class Catalog:
    page_url: str
    files: tuple[DiscoveredFile, ...]
    rejected: tuple[dict[str, str], ...]


class _AnchorParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        attr = {key.lower(): (value or "") for key, value in attrs}
        self._href = attr.get("href") or None
        self._text = []

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() != "a" or self._href is None:
            return
        text = re.sub(r"\s+", " ", "".join(self._text)).strip()
        self.links.append((self._href, text))
        self._href = None
        self._text = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._text.append(data)


def role_for(url: str, label: str) -> str:
    blob = f"{url} {label}".lower()
    if "00_all_records" in blob or "all propert" in blob or "all_records" in blob:
        return "all_records"
    return "value_band"


def parse_catalog(html: str, page_url: str = OFFICIAL_CATALOG_URL) -> Catalog:
    page_url = assert_catalog_page_url(page_url)
    if _looks_like_challenge(html):
        raise PolicyError(
            "Official download page returned a bot challenge. Retry the catalog fetch later."
        )
    parser = _AnchorParser()
    parser.feed(html)
    parser.close()
    files: list[DiscoveredFile] = []
    rejected: list[dict[str, str]] = []
    seen: set[str] = set()
    for href, label in parser.links:
        absolute = urljoin(page_url, href.strip())
        lower = absolute.lower()
        if not (lower.split("?", 1)[0].endswith(".zip") or lower.split("?", 1)[0].endswith(".csv")):
            continue
        try:
            safe = assert_bulk_file_url(absolute)
        except PolicyError as exc:
            host = absolute.split("/")[2] if "://" in absolute else "unknown"
            rejected.append({"host": host, "reason": str(exc)})
            continue
        if safe in seen:
            continue
        seen.add(safe)
        files.append(DiscoveredFile(url=safe, label=label or safe, role=role_for(safe, label)))
    if not files:
        raise PolicyError("Official download page did not list any bulk property files")
    return Catalog(page_url=page_url, files=tuple(files), rejected=tuple(rejected))


def _looks_like_challenge(html: str) -> bool:
    sample = html[:4000].lower()
    return "challenges.cloudflare.com" in sample or (
        "just a moment" in sample and "cdn-cgi/challenge" in sample
    )


def fetch_catalog_html(url: str, transport, timeout: int = 60) -> str:
    """Download the catalog HTML. `transport.stream` returns status, headers, chunks, final_url."""
    assert_catalog_page_url(url)
    from ca_freshness.safety import USER_AGENT

    status, _headers, chunks, final_url = transport.stream(
        url,
        {"User-Agent": USER_AGENT, "Accept": "text/html"},
        timeout=timeout,
    )
    assert_catalog_page_url(final_url)
    if status != 200:
        raise PolicyError(f"Catalog request failed with status {status}")
    body = b"".join(chunks)
    if len(body) > 5_000_000:
        raise PolicyError("Catalog page is unexpectedly large")
    return body.decode("utf-8-sig", "replace")
