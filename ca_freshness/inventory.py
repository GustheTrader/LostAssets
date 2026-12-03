"""Streaming property_id upsert and heir-case review flags.

Rows that disappear from the snapshot are marked no_longer_listed. They are
not deleted. Heir flags use the reclaim / probate tables from server.ts and
the lite heir bundle. Nothing here files a claim.
"""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from ca_freshness.safety import FreshnessError

INT_FIELDS = {
    "no_of_owners",
    "number_of_pending_claims",
    "number_of_paid_claims",
}
REAL_FIELDS = {
    "cash_reported",
    "shares_reported",
    "current_cash_balance",
}
TEXT_FIELDS = [
    "raw_property_type",
    "name_of_securities_reported",
    "owner_name",
    "owner_street_1",
    "owner_street_2",
    "owner_street_3",
    "owner_city",
    "owner_state",
    "owner_zip",
    "owner_country_code",
    "holder_name",
    "holder_street_1",
    "holder_street_2",
    "holder_street_3",
    "holder_city",
    "holder_state",
    "holder_zip",
    "cusip",
]
# Stable column order used by INSERT / UPDATE.
RECORD_FIELDS = [
    "property_id",
    "raw_property_type",
    "cash_reported",
    "shares_reported",
    "name_of_securities_reported",
    "no_of_owners",
    "owner_name",
    "owner_street_1",
    "owner_street_2",
    "owner_street_3",
    "owner_city",
    "owner_state",
    "owner_zip",
    "owner_country_code",
    "current_cash_balance",
    "number_of_pending_claims",
    "number_of_paid_claims",
    "holder_name",
    "holder_street_1",
    "holder_street_2",
    "holder_street_3",
    "holder_city",
    "holder_state",
    "holder_zip",
    "cusip",
]

HEADER_ALIASES = {name: name for name in RECORD_FIELDS}
HEADER_ALIASES["property_type"] = "raw_property_type"
HEADER_ALIASES["number_of_owners"] = "no_of_owners"

ESTATE_PREFIXES = (
    "ESTATE OF ",
    "EST OF ",
    "HEIRS OF ",
    "HEIR OF ",
    "DECEDENT ",
    "DECEASED ",
)
ESTATE_MARKERS = ("ESTATE OF ", "EST OF ", "HEIRS OF ", "HEIR OF ", "DECEDENT", "DECEASED")

# Same heir/case tables as server.ts. Read-only for this job.
HEIR_SCHEMA = """
CREATE TABLE IF NOT EXISTS reclaim_iq_cases (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  case_id TEXT NOT NULL UNIQUE,
  owner_name TEXT NOT NULL,
  owner_state TEXT,
  ssn_last4 TEXT,
  identity_vault_reference TEXT,
  privacy_authorized INTEGER NOT NULL DEFAULT 0,
  agent_status TEXT NOT NULL DEFAULT 'Locked',
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS probate_underwriting_cases (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  underwriting_id TEXT NOT NULL UNIQUE,
  reclaim_case_id TEXT,
  estate_case_number TEXT,
  state_code TEXT NOT NULL,
  county TEXT,
  expected_net_share REAL,
  requested_advance REAL,
  timeline_months INTEGER,
  estate_concentration_pct REAL,
  status TEXT NOT NULL DEFAULT 'Draft',
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS probate_score_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  underwriting_id TEXT NOT NULL,
  heir_confidence REAL NOT NULL,
  estate_quality REAL NOT NULL,
  timeline_score REAL NOT NULL,
  exposure_score REAL NOT NULL,
  composite_score REAL NOT NULL,
  ltv_pct REAL NOT NULL,
  pricing_band TEXT NOT NULL,
  model_version TEXT NOT NULL,
  calculated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS probate_advance_scenarios (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  underwriting_id TEXT NOT NULL,
  discount_band TEXT,
  proposed_advance REAL,
  expected_repayment REAL,
  projected_duration_months INTEGER,
  review_status TEXT NOT NULL DEFAULT 'Not offered',
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS probate_audit_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  underwriting_id TEXT NOT NULL,
  actor_type TEXT NOT NULL,
  event_type TEXT NOT NULL,
  event_hash TEXT,
  metadata_json TEXT,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
"""


class UpsertError(FreshnessError):
    pass


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.isolation_level = None
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA busy_timeout=60000")
    ensure_schema(db)
    return db


def ensure_schema(db: sqlite3.Connection) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS ca_properties (
          property_id TEXT PRIMARY KEY,
          raw_property_type TEXT,
          cash_reported REAL,
          shares_reported REAL,
          name_of_securities_reported TEXT,
          no_of_owners INTEGER,
          owner_name TEXT,
          owner_street_1 TEXT,
          owner_street_2 TEXT,
          owner_street_3 TEXT,
          owner_city TEXT,
          owner_state TEXT,
          owner_zip TEXT,
          owner_country_code TEXT,
          current_cash_balance REAL,
          number_of_pending_claims INTEGER,
          number_of_paid_claims INTEGER,
          holder_name TEXT,
          holder_street_1 TEXT,
          holder_street_2 TEXT,
          holder_street_3 TEXT,
          holder_city TEXT,
          holder_state TEXT,
          holder_zip TEXT,
          cusip TEXT,
          source_file TEXT,
          source_url TEXT,
          listing_status TEXT NOT NULL DEFAULT 'listed',
          first_seen_run_id TEXT,
          last_seen_run_id TEXT,
          removed_at TEXT,
          updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_ca_properties_listing ON ca_properties(listing_status, last_seen_run_id);
        CREATE INDEX IF NOT EXISTS idx_ca_properties_owner ON ca_properties(owner_name);
        CREATE TABLE IF NOT EXISTS ca_change_log (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          run_id TEXT NOT NULL,
          property_id TEXT NOT NULL,
          change_type TEXT NOT NULL,
          previous_balance REAL,
          new_balance REAL,
          previous_pending_claims INTEGER,
          new_pending_claims INTEGER,
          previous_paid_claims INTEGER,
          new_paid_claims INTEGER,
          owner_name TEXT,
          owner_state TEXT,
          holder_name TEXT,
          property_type TEXT,
          created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_ca_change_log_run ON ca_change_log(run_id, change_type);
        CREATE TABLE IF NOT EXISTS ca_heir_review_flags (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          run_id TEXT NOT NULL,
          property_id TEXT NOT NULL,
          needs_review INTEGER NOT NULL,
          reason TEXT NOT NULL,
          case_id TEXT,
          underwriting_id TEXT,
          heir_confidence REAL,
          claimant_path TEXT,
          match_sources TEXT NOT NULL,
          owner_name TEXT,
          owner_state TEXT,
          change_types TEXT,
          previous_balance REAL,
          new_balance REAL,
          created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_ca_heir_flags_run ON ca_heir_review_flags(run_id, property_id);
        CREATE TABLE IF NOT EXISTS download_manifest (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          run_id TEXT NOT NULL,
          source_page TEXT,
          file_label TEXT,
          file_role TEXT,
          file_url TEXT,
          file_name TEXT NOT NULL,
          byte_size INTEGER,
          sha256 TEXT,
          etag TEXT,
          last_modified TEXT,
          status TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS freshness_runs (
          run_id TEXT PRIMARY KEY,
          started_at TEXT NOT NULL,
          completed_at TEXT,
          status TEXT NOT NULL,
          database_name TEXT NOT NULL,
          stats_json TEXT
        );
        """
    )
    db.executescript(HEIR_SCHEMA)
    db.commit()


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _num(value: str | None) -> float | None:
    text = _clean(value)
    if text is None:
        return None
    try:
        return float(text.replace(",", "").replace("$", ""))
    except ValueError:
        return None


def _integer(value: str | None) -> int | None:
    number = _num(value)
    if number is None:
        return None
    return int(number)


def _normalize_header(header: str) -> str:
    text = header.strip().lstrip("\ufeff").lower()
    text = text.replace("-", "_").replace(" ", "_")
    return re.sub(r"[^a-z0-9_]", "", text)


def _map_headers(fieldnames: list[str] | None) -> dict[str, str]:
    if not fieldnames:
        raise UpsertError("CSV is missing a header row")
    mapping: dict[str, str] = {}
    for header in fieldnames:
        key = _normalize_header(header)
        target = HEADER_ALIASES.get(key)
        if target:
            mapping[header] = target
    if "property_id" not in mapping.values():
        raise UpsertError("CSV is missing PROPERTY_ID")
    return mapping


@dataclass
class ParsedRow:
    values: dict[str, object]
    source_name: str


def _parse_raw(raw: dict[str, str | None], mapping: dict[str, str], source_name: str) -> ParsedRow | None:
    values: dict[str, object] = {name: None for name in RECORD_FIELDS}
    for header, target in mapping.items():
        cell = raw.get(header)
        if target in REAL_FIELDS:
            values[target] = _num(cell)
        elif target in INT_FIELDS:
            values[target] = _integer(cell)
        elif target == "owner_state" or target == "holder_state":
            text = _clean(cell)
            values[target] = text.upper() if text else None
        else:
            values[target] = _clean(cell)
    property_id = values.get("property_id")
    if not property_id:
        return None
    return ParsedRow(values=values, source_name=source_name)


def iter_records(path: Path) -> Iterator[ParsedRow]:
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            names = [name for name in archive.namelist() if name.lower().endswith(".csv") and not name.endswith("/")]
            if not names:
                raise UpsertError(f"no CSV members in {path.name}")
            for name in names:
                with archive.open(name, "r") as raw:
                    wrapper = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="", errors="replace")
                    yield from _iter_csv(wrapper, f"{path.name}:{name}")
        return
    with path.open("r", encoding="utf-8-sig", newline="", errors="replace") as handle:
        yield from _iter_csv(handle, path.name)


def _iter_csv(handle: io.TextIOBase, source_name: str) -> Iterator[ParsedRow]:
    reader = csv.DictReader(handle)
    mapping = _map_headers(list(reader.fieldnames or []))
    for raw in reader:
        parsed = _parse_raw(raw, mapping, source_name)
        if parsed is not None:
            yield parsed


def _same_money(left: object, right: object) -> bool:
    if left is None and right is None:
        return True
    if left is None or right is None:
        return False
    return round(float(left), 2) == round(float(right), 2)


def _same_int(left: object, right: object) -> bool:
    if left is None and right is None:
        return True
    if left is None or right is None:
        return False
    return int(left) == int(right)


def _change_tuple(run_id: str, property_id: str, change_type: str, previous: sqlite3.Row | None, row: ParsedRow, now: str) -> tuple:
    prev_balance = previous["current_cash_balance"] if previous else None
    prev_pending = previous["number_of_pending_claims"] if previous else None
    prev_paid = previous["number_of_paid_claims"] if previous else None
    return (
        run_id,
        property_id,
        change_type,
        prev_balance,
        row.values.get("current_cash_balance"),
        prev_pending,
        row.values.get("number_of_pending_claims"),
        prev_paid,
        row.values.get("number_of_paid_claims"),
        row.values.get("owner_name"),
        row.values.get("owner_state"),
        row.values.get("holder_name"),
        row.values.get("raw_property_type"),
        now,
    )


CHANGE_SQL = """
INSERT INTO ca_change_log (
  run_id, property_id, change_type, previous_balance, new_balance,
  previous_pending_claims, new_pending_claims, previous_paid_claims, new_paid_claims,
  owner_name, owner_state, holder_name, property_type, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


@dataclass
class UpsertStats:
    seen: int = 0
    skipped: int = 0
    new: int = 0
    relisted: int = 0
    balance_changed: int = 0
    claim_counts_changed: int = 0
    no_longer_listed: int = 0
    unchanged: int = 0


@dataclass
class CaseRecord:
    case_id: str
    owner_name: str
    owner_state: str | None
    agent_status: str
    underwriting_id: str | None = None
    underwriting_status: str | None = None
    estate_case_number: str | None = None
    heir_confidence: float | None = None


@dataclass
class CaseIndex:
    by_tokens: dict[frozenset[str], list[CaseRecord]] = field(default_factory=dict)
    lite_property_ids: set[str] = field(default_factory=set)


def normalize_name(value: str | None) -> str:
    if not value:
        return ""
    text = value.upper().replace(",", " ")
    text = re.sub(r"[^A-Z0-9 ]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def strip_estate(name: str) -> str:
    current = name
    changed = True
    while changed:
        changed = False
        for prefix in ESTATE_PREFIXES:
            if current.startswith(prefix):
                current = current[len(prefix) :].strip()
                changed = True
    return current


def estate_marker(value: str | None) -> bool:
    name = normalize_name(value)
    return any(marker in name for marker in ESTATE_MARKERS)


def name_tokens(value: str | None) -> frozenset[str]:
    core = strip_estate(normalize_name(value))
    tokens = frozenset(part for part in core.split() if part and part not in {"OF", "THE"})
    if len(tokens) < 2:
        return frozenset()
    return tokens


def load_lite_property_ids(path: Path | None) -> set[str]:
    if path is None or not path.is_file():
        return set()
    payload = json.loads(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for record in payload.get("records") or []:
        raw = str(record.get("id") or "")
        head = raw.split("-", 1)[0]
        if head.isdigit():
            found.add(head)
    return found


def load_case_index(db: sqlite3.Connection, lite_path: Path | None) -> CaseIndex:
    index = CaseIndex(lite_property_ids=load_lite_property_ids(lite_path))
    rows = db.execute(
        """
        SELECT c.case_id, c.owner_name, c.owner_state, c.agent_status,
               u.underwriting_id, u.status AS underwriting_status, u.estate_case_number,
               (
                 SELECT heir_confidence FROM probate_score_history
                 WHERE underwriting_id = u.underwriting_id
                 ORDER BY calculated_at DESC, id DESC LIMIT 1
               ) AS heir_confidence
        FROM reclaim_iq_cases c
        LEFT JOIN probate_underwriting_cases u ON u.reclaim_case_id = c.case_id
        """
    ).fetchall()
    for row in rows:
        case = CaseRecord(
            case_id=row["case_id"],
            owner_name=row["owner_name"],
            owner_state=(row["owner_state"] or None),
            agent_status=row["agent_status"],
            underwriting_id=row["underwriting_id"],
            underwriting_status=row["underwriting_status"],
            estate_case_number=row["estate_case_number"],
            heir_confidence=row["heir_confidence"],
        )
        tokens = name_tokens(case.owner_name)
        if tokens:
            index.by_tokens.setdefault(tokens, []).append(case)
    return index


def _states_ok(property_state: object, case_state: str | None) -> bool:
    left = str(property_state or "").strip().upper()
    right = str(case_state or "").strip().upper()
    if not left or not right:
        return True
    if len(left) == 2 and len(right) == 2:
        return left == right
    return True


def match_case(owner_name: object, owner_state: object, index: CaseIndex) -> CaseRecord | None:
    tokens = name_tokens(str(owner_name or ""))
    if not tokens:
        return None
    matches = [case for case in index.by_tokens.get(tokens, []) if _states_ok(owner_state, case.owner_state)]
    if not matches:
        return None
    matches.sort(key=lambda case: (case.underwriting_id is None, case.case_id))
    return matches[0]


def classify_heir(row: ParsedRow, change_types: list[str], index: CaseIndex) -> dict[str, object] | None:
    sources: list[str] = []
    property_id = str(row.values["property_id"])
    case = match_case(row.values.get("owner_name"), row.values.get("owner_state"), index)
    claimant_path = None
    if property_id in index.lite_property_ids:
        sources.append("lite_heir_record")
        claimant_path = "estate_heir"
    if case and case.underwriting_id:
        sources.append("reclaim_iq_cases")
        sources.append("probate_underwriting_cases")
        claimant_path = "estate_heir"
    elif case and estate_marker(str(row.values.get("owner_name") or "")):
        sources.append("reclaim_iq_cases")
        claimant_path = "estate_heir"
    if estate_marker(str(row.values.get("owner_name") or "")) and "estate_name_marker" not in sources:
        sources.append("estate_name_marker")
        claimant_path = claimant_path or "estate_heir"
    if not sources:
        return None
    reason = (
        "Matched "
        + ", ".join(sources)
        + " on changes "
        + ",".join(change_types)
        + ". Human review only. This job does not file a claim or contact anyone."
    )
    return {
        "property_id": property_id,
        "needs_review": 1,
        "reason": reason,
        "case_id": case.case_id if case and ("reclaim_iq_cases" in sources) else None,
        "underwriting_id": case.underwriting_id if case and "probate_underwriting_cases" in sources else None,
        "heir_confidence": case.heir_confidence if case else None,
        "claimant_path": claimant_path,
        "match_sources": ",".join(sources),
        "owner_name": row.values.get("owner_name"),
        "owner_state": row.values.get("owner_state"),
        "change_types": ",".join(change_types),
        "previous_balance": None,
        "new_balance": row.values.get("current_cash_balance"),
    }


def _insert_flag(db: sqlite3.Connection, run_id: str, flag: dict[str, object], previous_balance: object, now: str) -> None:
    flag["previous_balance"] = previous_balance
    db.execute(
        """
        INSERT INTO ca_heir_review_flags (
          run_id, property_id, needs_review, reason, case_id, underwriting_id, heir_confidence,
          claimant_path, match_sources, owner_name, owner_state, change_types,
          previous_balance, new_balance, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            flag["property_id"],
            flag["needs_review"],
            flag["reason"],
            flag["case_id"],
            flag["underwriting_id"],
            flag["heir_confidence"],
            flag["claimant_path"],
            flag["match_sources"],
            flag["owner_name"],
            flag["owner_state"],
            flag["change_types"],
            flag["previous_balance"],
            flag["new_balance"],
            now,
        ),
    )


def upsert_files(
    db: sqlite3.Connection,
    paths: list[tuple[Path, str | None]],
    *,
    run_id: str,
    lite_heir_path: Path | None,
    batch_size: int = 2000,
    allow_shrink: bool = False,
) -> UpsertStats:
    """Stream every selected CSV into ca_properties.

    `paths` items are (file, source_url). Delist runs only after a complete
    stream, and only when the snapshot is not an implausible shrink.
    """
    if not paths:
        raise UpsertError("no files to upsert")
    previous_listed = db.execute(
        "SELECT COUNT(*) AS n FROM ca_properties WHERE listing_status = 'listed'"
    ).fetchone()["n"]
    index = load_case_index(db, lite_heir_path)
    stats = UpsertStats()
    now = utcnow()
    select_sql = """
        SELECT current_cash_balance, number_of_pending_claims, number_of_paid_claims, listing_status
        FROM ca_properties WHERE property_id = ?
    """
    insert_sql = (
        "INSERT INTO ca_properties ("
        + ", ".join(RECORD_FIELDS)
        + ", source_file, source_url, listing_status, first_seen_run_id, last_seen_run_id, removed_at, updated_at) VALUES ("
        + ", ".join("?" for _ in RECORD_FIELDS)
        + ", ?, ?, 'listed', ?, ?, NULL, ?)"
    )
    update_sql = (
        "UPDATE ca_properties SET "
        + ", ".join(f"{name} = ?" for name in RECORD_FIELDS if name != "property_id")
        + ", source_file = ?, source_url = ?, listing_status = 'listed', last_seen_run_id = ?, removed_at = NULL, updated_at = ? WHERE property_id = ?"
    )
    for path, source_url in paths:
        batch_changes: list[tuple] = []
        batch_flags: list[tuple[dict[str, object], object]] = []
        pending = 0

        def flush() -> None:
            nonlocal pending
            if pending == 0:
                return
            db.executemany(CHANGE_SQL, batch_changes)
            for flag, prev_balance in batch_flags:
                _insert_flag(db, run_id, flag, prev_balance, now)
            db.commit()
            batch_changes.clear()
            batch_flags.clear()
            pending = 0

        db.execute("BEGIN")
        try:
            for parsed in iter_records(path):
                stats.seen += 1
                property_id = str(parsed.values["property_id"])
                previous = db.execute(select_sql, (property_id,)).fetchone()
                data_values = [parsed.values[name] for name in RECORD_FIELDS]
                change_types: list[str] = []
                prev_balance = None
                if previous is None:
                    db.execute(insert_sql, (*data_values, parsed.source_name, source_url, run_id, run_id, now))
                    change_types.append("new")
                    stats.new += 1
                    batch_changes.append(_change_tuple(run_id, property_id, "new", None, parsed, now))
                else:
                    prev_balance = previous["current_cash_balance"]
                    if previous["listing_status"] == "no_longer_listed":
                        change_types.append("relisted")
                        stats.relisted += 1
                        batch_changes.append(_change_tuple(run_id, property_id, "relisted", previous, parsed, now))
                    if not _same_money(previous["current_cash_balance"], parsed.values.get("current_cash_balance")):
                        change_types.append("balance_changed")
                        stats.balance_changed += 1
                        batch_changes.append(_change_tuple(run_id, property_id, "balance_changed", previous, parsed, now))
                    claims_changed = not _same_int(
                        previous["number_of_pending_claims"], parsed.values.get("number_of_pending_claims")
                    ) or not _same_int(previous["number_of_paid_claims"], parsed.values.get("number_of_paid_claims"))
                    if claims_changed:
                        change_types.append("claim_counts_changed")
                        stats.claim_counts_changed += 1
                        batch_changes.append(_change_tuple(run_id, property_id, "claim_counts_changed", previous, parsed, now))
                    if not change_types:
                        stats.unchanged += 1
                    db.execute(
                        update_sql,
                        (
                            *[parsed.values[name] for name in RECORD_FIELDS if name != "property_id"],
                            parsed.source_name,
                            source_url,
                            run_id,
                            now,
                            property_id,
                        ),
                    )
                if change_types:
                    flag = classify_heir(parsed, change_types, index)
                    if flag:
                        flag["previous_balance"] = prev_balance
                        batch_flags.append((flag, prev_balance))
                pending += 1
                if pending >= batch_size:
                    flush()
                    db.execute("BEGIN")
            flush()
            if db.in_transaction:
                db.commit()
        except Exception:
            if db.in_transaction:
                db.rollback()
            raise
    seen_now = db.execute(
        "SELECT COUNT(*) AS n FROM ca_properties WHERE last_seen_run_id = ?",
        (run_id,),
    ).fetchone()["n"]
    if seen_now == 0:
        raise UpsertError("snapshot contained no property rows; refusing to delist")
    if not allow_shrink and previous_listed >= 4 and seen_now < previous_listed * 0.5:
        raise UpsertError(
            f"snapshot shrank from {previous_listed} listed rows to {seen_now}; refusing to mark rows no-longer-listed"
        )
    _mark_missing(db, run_id, index, now, stats)
    return stats


def _mark_missing(db: sqlite3.Connection, run_id: str, index: CaseIndex, now: str, stats: UpsertStats) -> None:
    missing = db.execute(
        """
        SELECT * FROM ca_properties
        WHERE listing_status = 'listed' AND (last_seen_run_id IS NULL OR last_seen_run_id != ?)
        """,
        (run_id,),
    ).fetchall()
    if not missing:
        db.commit()
        return
    db.execute("BEGIN")
    for row in missing:
        db.execute(
            """
            UPDATE ca_properties
            SET listing_status = 'no_longer_listed', removed_at = ?, updated_at = ?
            WHERE property_id = ?
            """,
            (now, now, row["property_id"]),
        )
        parsed = ParsedRow(
            values={name: row[name] for name in RECORD_FIELDS},
            source_name=row["source_file"] or "",
        )
        db.execute(CHANGE_SQL, _change_tuple(run_id, row["property_id"], "no_longer_listed", row, parsed, now))
        flag = classify_heir(parsed, ["no_longer_listed"], index)
        if flag:
            _insert_flag(db, run_id, flag, row["current_cash_balance"], now)
        stats.no_longer_listed += 1
    db.commit()


def count_changes(db: sqlite3.Connection, run_id: str) -> dict[str, int]:
    counts = {"new": 0, "no_longer_listed": 0, "balance_changed": 0, "claim_counts_changed": 0, "relisted": 0}
    for row in db.execute(
        "SELECT change_type, COUNT(*) AS n FROM ca_change_log WHERE run_id = ? GROUP BY change_type",
        (run_id,),
    ):
        counts[row["change_type"]] = row["n"]
    return counts


def write_change_jsonl(db: sqlite3.Connection, run_id: str, path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    wrote = 0
    with path.open("w", encoding="utf-8") as handle:
        for row in db.execute(
            """
            SELECT run_id, property_id, change_type, previous_balance, new_balance,
                   previous_pending_claims, new_pending_claims, previous_paid_claims, new_paid_claims,
                   owner_name, owner_state, holder_name, property_type, created_at
            FROM ca_change_log WHERE run_id = ? ORDER BY id
            """,
            (run_id,),
        ):
            handle.write(json.dumps(dict(row), separators=(",", ":")) + "\n")
            wrote += 1
    return wrote
