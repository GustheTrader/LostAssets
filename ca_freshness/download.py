"""Resumable bulk-file download with size and sha256 checks."""

from __future__ import annotations

import hashlib
import os
import zipfile
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from ca_freshness.safety import USER_AGENT, FreshnessError, redact


class DownloadError(FreshnessError):
    pass


@dataclass(frozen=True)
class DownloadResult:
    path: Path
    size: int
    sha256: str
    declared_size: int | None
    etag: str | None
    last_modified: str | None
    status: str
    final_url: str


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _header(headers: dict[str, str], name: str) -> str | None:
    value = headers.get(name.lower())
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def declared_total(status: int, headers: dict[str, str]) -> int | None:
    content_range = _header(headers, "content-range")
    if content_range and "/" in content_range:
        total = content_range.rsplit("/", 1)[-1].strip()
        if total.isdigit():
            return int(total)
    if status == 200:
        length = _header(headers, "content-length")
        if length and length.isdigit():
            return int(length)
    return None


def _expected_sha256(headers: dict[str, str]) -> str | None:
    for name in ("x-checksum-sha256", "x-amz-meta-sha256"):
        value = _header(headers, name)
        if value:
            return value.lower()
    return None


def _zip_has_csv(path: Path) -> bool:
    with zipfile.ZipFile(path) as archive:
        return any(name.lower().endswith(".csv") and not name.endswith("/") for name in archive.namelist())


def download_official_file(url: str, dest: Path, *, transport, timeout: int = 120) -> DownloadResult:
    """Download one catalog file and refuse search, claim, and ucpi URLs."""
    from ca_freshness.safety import PolicyError, assert_bulk_file_url

    assert_bulk_file_url(url)
    result = download_verified(url, dest, transport=transport, timeout=timeout)
    try:
        assert_bulk_file_url(result.final_url)
    except PolicyError:
        result.path.unlink(missing_ok=True)
        raise
    return result


def download_verified(url: str, dest: Path, *, transport, timeout: int = 120) -> DownloadResult:
    """Download `url` to `dest`, resuming a sibling `.partial` file when present.

    The final file replaces `dest` only after the byte count matches a declared
    size (when the server sent one) and the sha256 is recorded. A hash header,
    when present, must match. Zip payloads must contain a CSV member.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_name(dest.name + ".partial")
    existing = partial.stat().st_size if partial.exists() else 0
    headers = {"User-Agent": USER_AGENT, "Accept": "application/octet-stream"}
    if existing:
        headers["Range"] = f"bytes={existing}-"
    try:
        status, resp_headers, chunks, final_url = transport.stream(url, headers, timeout=timeout)
    except DownloadError:
        raise
    except Exception as exc:
        raise DownloadError("download failed before a complete response") from exc

    resp_headers = {str(key).lower(): value for key, value in resp_headers.items()}
    if status == 416 and existing:
        return _finalize(partial, dest, status=200, headers=resp_headers, final_url=final_url or url)
    if status not in (200, 206):
        raise DownloadError(f"unexpected download status {status}")
    mode = "ab" if status == 206 and existing else "wb"
    try:
        with partial.open(mode) as handle:
            for chunk in chunks:
                if chunk:
                    handle.write(chunk)
    except Exception as exc:
        raise DownloadError("download interrupted; partial file kept for resume") from exc
    return _finalize(partial, dest, status=status, headers=resp_headers, final_url=final_url or url)


def _finalize(partial: Path, dest: Path, *, status: int, headers: dict[str, str], final_url: str) -> DownloadResult:
    size = partial.stat().st_size if partial.exists() else 0
    declared = declared_total(status, headers)
    if declared is not None and size != declared:
        if size > declared and partial.exists():
            partial.unlink()
        raise DownloadError(f"size mismatch declared={declared} actual={size}")
    digest = sha256_file(partial)
    expected = _expected_sha256(headers)
    if expected and digest != expected:
        partial.unlink(missing_ok=True)
        raise DownloadError("sha256 mismatch")
    with partial.open("rb") as handle:
        magic = handle.read(2)
    looks_zip = dest.suffix.lower() == ".zip" or magic == b"PK"
    if looks_zip:
        try:
            has_csv = _zip_has_csv(partial)
        except zipfile.BadZipFile as exc:
            raise DownloadError("zip failed structural verification") from exc
        if not has_csv:
            raise DownloadError("zip contains no CSV member")
    os.replace(partial, dest)
    return DownloadResult(
        path=dest,
        size=size,
        sha256=digest,
        declared_size=declared,
        etag=_header(headers, "etag"),
        last_modified=_header(headers, "last-modified"),
        status="verified",
        final_url=final_url,
    )


class UrllibTransport:
    """Streaming HTTP transport. Redirect targets are returned for the caller to check."""

    def probe(self, url: str, timeout: int = 60) -> tuple[int, dict[str, str], str]:
        request = Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
        try:
            with urlopen(request, timeout=timeout) as response:
                headers = {key.lower(): value for key, value in response.headers.items()}
                return response.status, headers, response.geturl()
        except HTTPError as exc:
            headers = {key.lower(): value for key, value in (exc.headers.items() if exc.headers else [])}
            if exc.code in {405, 501}:
                return exc.code, headers, url
            detail = redact(exc.read().decode("utf-8", "replace")[:300])
            raise DownloadError(f"HEAD failed status={exc.code} body={detail}") from None

    def stream(self, url: str, headers: dict[str, str], timeout: int = 120):
        request = Request(url, headers=headers, method="GET")
        try:
            response = urlopen(request, timeout=timeout)
        except HTTPError as exc:
            if exc.code == 416:
                headers_out = {key.lower(): value for key, value in (exc.headers.items() if exc.headers else [])}
                return 416, headers_out, iter(()), url
            detail = redact(exc.read().decode("utf-8", "replace")[:300])
            raise DownloadError(f"GET failed status={exc.code} body={detail}") from None

        def chunks():
            try:
                while True:
                    block = response.read(256 * 1024)
                    if not block:
                        break
                    yield block
            finally:
                response.close()

        headers_out = {key.lower(): value for key, value in response.headers.items()}
        return response.status, headers_out, chunks(), response.geturl()
