"""Path and URL limits for the freshness job.

The inventory database must be a new workspace file. Live LostAssets and
Quanta databases are refused before any connection is opened.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import urlparse

# Live trees this job must never open or create.
FORBIDDEN_PREFIXES = (
    "/home/workspace/Archive/LostAssets",
    "/var/lib/lostassets",
    "/home/lostassets/LostAssets",
    "/home/quanta/QuantaCore",
)

OFFICIAL_CATALOG_URL = "https://sco.ca.gov/upd_download_property_records.html"
CATALOG_HOSTS = {"sco.ca.gov", "www.sco.ca.gov"}
CATALOG_PATH = "/upd_download_property_records.html"

# Search and claim UIs. Bulk file bytes are a different host path, and only
# the files linked from the official catalog are eligible.
BLOCKED_HOSTS = {"ucpi.sco.ca.gov", "www.ucpi.sco.ca.gov"}
CLAIM_FILE_HOSTS = {"claimit.ca.gov", "www.claimit.ca.gov"}
CLAIM_FILE_PREFIX = "/upd-property-records/"
BULK_SUFFIXES = (".zip", ".csv")
BLOCKED_PATH_TOKENS = (
    "/search",
    "/claim",
    "propertydetails",
    "searchindex",
    "/ucp/",
)

USER_AGENT = "LostAssetsFreshness/1.0 (+https://sco.ca.gov/upd_download_property_records.html)"


class FreshnessError(Exception):
    """Expected pipeline failure. Messages must not contain secrets."""


class UnsafePathError(FreshnessError):
    pass


class PolicyError(FreshnessError):
    pass


def workspace_root() -> Path:
    return Path(__file__).resolve().parents[1]


def default_database_path(root: Path | None = None) -> Path:
    base = root or workspace_root()
    return base / "data" / "ca-freshness" / "inventory.sqlite"


def default_download_dir(root: Path | None = None) -> Path:
    base = root or workspace_root()
    return base / "data" / "ca-freshness" / "downloads"


def default_output_dir(root: Path | None = None) -> Path:
    base = root or workspace_root()
    return base / "out" / "ca-freshness"


def _resolved_path(path: Path) -> str:
    """Resolve symlinks, including a missing final target."""
    raw = os.path.abspath(os.path.expanduser(str(path)))
    parts = Path(raw).parts
    if not parts:
        return os.path.normpath(raw)
    current = parts[0]
    for part in parts[1:]:
        current = os.path.join(current, part)
        if os.path.islink(current):
            target = os.readlink(current)
            if not os.path.isabs(target):
                target = os.path.abspath(os.path.join(os.path.dirname(current), target))
            current = os.path.normpath(target)
    return os.path.normpath(current)


def assert_safe_output_path(path: Path) -> Path:
    """Refuse live-database locations, including symlink targets."""
    raw = os.path.abspath(os.path.expanduser(str(path)))
    resolved = _resolved_path(path)
    for prefix in FORBIDDEN_PREFIXES:
        norm = os.path.normpath(prefix)
        for candidate in (raw, resolved):
            if candidate == norm or candidate.startswith(norm + os.sep):
                raise UnsafePathError(
                    "Refusing to write under a live database tree: " + norm
                )
    return Path(resolved)


def assert_catalog_page_url(url: str) -> str:
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in CATALOG_HOSTS:
        raise PolicyError("Catalog URL must be the official SCO download page")
    if parsed.path.rstrip("/") != CATALOG_PATH.rstrip("/"):
        if not parsed.path.endswith("upd_download_property_records.html"):
            raise PolicyError("Catalog URL must be the official SCO download page")
    if parsed.query or parsed.fragment:
        raise PolicyError("Catalog URL must not include a query or fragment")
    return url


def assert_bulk_file_url(url: str) -> str:
    """Allow only a direct bulk file discovered from the official catalog.

    The SCO download page currently links zip files on
    claimit.ca.gov/upd-property-records/. Those file URLs are the published
    bulk download. Search pages, claim flows, and ucpi.sco.ca.gov are refused.
    """
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    lower_path = path.lower()
    if parsed.scheme != "https" or not host:
        raise PolicyError("Bulk file URL must be https")
    if host in BLOCKED_HOSTS or host.endswith(".ucpi.sco.ca.gov"):
        raise PolicyError("Blocked host: ucpi.sco.ca.gov")
    if parsed.query:
        raise PolicyError("Bulk file URL must not include a query string")
    if not lower_path.endswith(BULK_SUFFIXES):
        raise PolicyError("Bulk file URL must end in .zip or .csv")
    if any(token in lower_path for token in BLOCKED_PATH_TOKENS):
        raise PolicyError("Bulk file URL looks like a search or claim page")
    if host in CLAIM_FILE_HOSTS and not path.startswith(CLAIM_FILE_PREFIX):
        raise PolicyError("claimit.ca.gov URL is not a published bulk file")
    # Other https hosts are accepted only for a direct zip/csv with no query.
    # ucpi and search/claim paths are already refused above.
    return url


def safe_download_name(url: str) -> str:
    name = Path(urlparse(url).path).name
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    if not name or name in {".", ".."} or name.startswith("."):
        raise PolicyError("Bulk file URL has no usable file name")
    return name


def redact(text: str, secret: str | None = None) -> str:
    cleaned = text or ""
    if secret and len(secret) >= 8:
        cleaned = cleaned.replace(secret, "[redacted]")
    cleaned = re.sub(r"Bearer\s+\S+", "Bearer [redacted]", cleaned, flags=re.I)
    cleaned = re.sub(r"\bsk-[A-Za-z0-9_\-]{8,}\b", "[redacted]", cleaned)
    return cleaned
