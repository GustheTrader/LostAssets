"""Weekly CA unclaimed-property freshness job.

Discover files from the official SCO bulk-download page, download them with
resume, upsert by property_id, and write a review report. This module
does not install cron, register a Zo service, or open a port.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from ca_freshness.discover import fetch_catalog_html, parse_catalog
from ca_freshness.download import UrllibTransport, download_official_file, sha256_file
from ca_freshness.inventory import (
    connect,
    count_changes,
    utcnow,
    upsert_files,
    write_change_jsonl,
)
from ca_freshness.llm import LLMError, OpenAICompatibleClient, ensure_runtime_model, resolve_llm_config
from ca_freshness.report import build_report, write_report_files
from ca_freshness.safety import (
    OFFICIAL_CATALOG_URL,
    FreshnessError,
    assert_bulk_file_url,
    assert_catalog_page_url,
    assert_safe_output_path,
    default_database_path,
    default_download_dir,
    default_output_dir,
    safe_download_name,
    workspace_root,
)
from ca_freshness.swarm import SwarmError, load_swarm_items, merge_heir_reviews, run_swarm


@dataclass
class InputFile:
    path: Path
    role: str
    label: str
    url: str | None = None


@dataclass
class JobConfig:
    database_path: Path
    workspace_root: Path
    inputs: list[InputFile] = field(default_factory=list)
    catalog_url: str = OFFICIAL_CATALOG_URL
    catalog_html: str | None = None
    download_dir: Path | None = None
    output_dir: Path | None = None
    lite_heir_path: Path | None = None
    upsert_mode: str = "all"
    allow_network: bool = False
    allow_shrink: bool = False
    require_swarm: bool = False
    swarm_client: object | None = None
    swarm_model: str | None = None
    batch_size: int = 20
    workers: int = 4
    notable_balance: float = 1000.0
    swarm_limit: int = 400
    upsert_batch: int = 2000
    transport: object | None = None
    run_id: str | None = None


@dataclass
class JobResult:
    run_id: str
    report_markdown: Path
    report_json: Path
    change_log: Path
    manifest_path: Path
    swarm_status: str
    counts: dict


def new_run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{secrets.token_hex(4)}"


def select_for_upsert(files: list[InputFile], mode: str) -> list[InputFile]:
    if mode == "union":
        return list(files)
    if mode != "all":
        raise FreshnessError("upsert mode must be 'all' or 'union'")
    primary = [item for item in files if item.role == "all_records"]
    return primary or list(files)


def infer_role(name: str) -> str:
    lower = name.lower()
    if "all_record" in lower or "all-record" in lower or "00_all" in lower:
        return "all_records"
    return "value_band"


def _record_manifest_row(db, run_id: str, *, page: str | None, item: InputFile, size: int, digest: str, status: str, etag: str | None = None, last_modified: str | None = None) -> dict:
    db.execute(
        """
        INSERT INTO download_manifest (
          run_id, source_page, file_label, file_role, file_url, file_name,
          byte_size, sha256, etag, last_modified, status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            page,
            item.label,
            item.role,
            item.url,
            item.path.name,
            size,
            digest,
            etag,
            last_modified,
            status,
            utcnow(),
        ),
    )
    return {
        "file_label": item.label,
        "file_role": item.role,
        "file_url": item.url,
        "file_name": item.path.name,
        "byte_size": size,
        "sha256": digest,
        "etag": etag,
        "last_modified": last_modified,
        "status": status,
    }


def _latest_verified(db, url: str):
    return db.execute(
        """
        SELECT sha256, etag, byte_size FROM download_manifest
        WHERE file_url = ? AND status IN ('verified', 'verified_cached')
        ORDER BY id DESC LIMIT 1
        """,
        (url,),
    ).fetchone()


def _download_catalog(config: JobConfig, db, run_id: str, download_dir: Path) -> list[InputFile]:
    if not config.allow_network:
        raise FreshnessError("Refusing to download. Pass local CSV fixtures or run the weekly CLI without --input.")
    page = assert_catalog_page_url(config.catalog_url)
    transport = config.transport or UrllibTransport()
    html = config.catalog_html if config.catalog_html is not None else fetch_catalog_html(page, transport)
    catalog = parse_catalog(html, page)
    download_dir.mkdir(parents=True, exist_ok=True)
    inputs: list[InputFile] = []
    for discovered in catalog.files:
        url = assert_bulk_file_url(discovered.url)
        dest = download_dir / safe_download_name(url)
        etag = None
        last_modified = None
        declared = None
        if hasattr(transport, "probe"):
            status, headers, final_url = transport.probe(url)
            if status and int(status) < 400:
                assert_bulk_file_url(final_url)
                etag = headers.get("etag")
                last_modified = headers.get("last-modified")
                if headers.get("content-length", "").isdigit():
                    declared = int(headers["content-length"])
        previous = _latest_verified(db, url)
        cached = False
        digest = None
        if dest.is_file() and previous and declared is not None and dest.stat().st_size == declared:
            if etag and previous["etag"] == etag and previous["sha256"]:
                cached = True
                digest = previous["sha256"]
            elif previous["sha256"] and sha256_file(dest) == previous["sha256"]:
                cached = True
                digest = previous["sha256"]
        if cached:
            status_name = "verified_cached"
            size = dest.stat().st_size
        else:
            result = download_official_file(url, dest, transport=transport)
            status_name = result.status
            size = result.size
            digest = result.sha256
            etag = result.etag or etag
            last_modified = result.last_modified or last_modified
        item = InputFile(path=dest, role=discovered.role, label=discovered.label, url=url)
        _record_manifest_row(
            db,
            run_id,
            page=page,
            item=item,
            size=size,
            digest=digest or "",
            status=status_name,
            etag=etag,
            last_modified=last_modified,
        )
        inputs.append(item)
    return inputs


def _mark_run(db, run_id: str, status: str, database_name: str, stats: dict | None = None, started: str | None = None) -> None:
    now = utcnow()
    existing = db.execute("SELECT run_id FROM freshness_runs WHERE run_id = ?", (run_id,)).fetchone()
    if existing is None:
        db.execute(
            """
            INSERT INTO freshness_runs (run_id, started_at, completed_at, status, database_name, stats_json)
            VALUES (?, ?, NULL, ?, ?, ?)
            """,
            (run_id, started or now, status, database_name, json.dumps(stats or {})),
        )
        return
    db.execute(
        """
        UPDATE freshness_runs
        SET status = ?, completed_at = ?, stats_json = ?
        WHERE run_id = ?
        """,
        (status, now, json.dumps(stats or {}), run_id),
    )


def run_job(config: JobConfig) -> JobResult:
    root = config.workspace_root
    database_path = assert_safe_output_path(config.database_path)
    download_dir = assert_safe_output_path(config.download_dir or default_download_dir(root))
    output_dir = assert_safe_output_path(config.output_dir or default_output_dir(root))
    lite_path = config.lite_heir_path
    if lite_path is None:
        candidate = root / "data" / "lite-heir-records.json"
        lite_path = candidate if candidate.is_file() else None
    run_id = config.run_id or new_run_id()
    db = connect(database_path)
    try:
        _mark_run(db, run_id, "running", database_path.name)
        try:
            if config.inputs:
                inputs = list(config.inputs)
                manifest_files = []
                for item in inputs:
                    if not item.path.is_file():
                        raise FreshnessError(f"input file not found: {item.path.name}")
                    digest = sha256_file(item.path)
                    manifest_files.append(
                        _record_manifest_row(
                            db,
                            run_id,
                            page="local",
                            item=item,
                            size=item.path.stat().st_size,
                            digest=digest,
                            status="verified",
                        )
                    )
            else:
                inputs = _download_catalog(config, db, run_id, download_dir)
                manifest_files = [
                    dict(row)
                    for row in db.execute(
                        """
                        SELECT file_label, file_role, file_url, file_name, byte_size, sha256, etag, last_modified, status
                        FROM download_manifest WHERE run_id = ? ORDER BY id
                        """,
                        (run_id,),
                    )
                ]
        except FreshnessError:
            _mark_run(db, run_id, "failed", database_path.name, {"stage": "acquire"})
            raise
        manifest = {"run_id": run_id, "catalog_url": config.catalog_url, "created_at": utcnow(), "files": manifest_files}
        run_dir = output_dir / "runs" / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = run_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        selected = select_for_upsert(inputs, config.upsert_mode)
        try:
            upsert_files(
                db,
                [(item.path, item.url) for item in selected],
                run_id=run_id,
                lite_heir_path=lite_path,
                batch_size=config.upsert_batch,
                allow_shrink=config.allow_shrink,
            )
        except FreshnessError:
            _mark_run(db, run_id, "failed", database_path.name, {"stage": "upsert"})
            raise
        counts = count_changes(db, run_id)
        change_log = run_dir / "changes.jsonl"
        write_change_jsonl(db, run_id, change_log)
        swarm_status, swarm_model, batches, summaries, errors, reviews, notable, swarm_provider = _run_swarm(
            config, db, run_id
        )
        heir_count = db.execute(
            "SELECT COUNT(*) AS n FROM ca_heir_review_flags WHERE run_id = ?",
            (run_id,),
        ).fetchone()["n"]
        flag_rows = [
            dict(row)
            for row in db.execute(
                """
                SELECT property_id, needs_review, reason, case_id, underwriting_id, heir_confidence,
                       claimant_path, match_sources, owner_name, owner_state, change_types,
                       previous_balance, new_balance
                FROM ca_heir_review_flags
                WHERE run_id = ?
                ORDER BY id
                LIMIT 200
                """,
                (run_id,),
            )
        ]
        heir_reviews = merge_heir_reviews(flag_rows, reviews)
        report = build_report(
            run_id=run_id,
            generated_at=utcnow(),
            counts=counts,
            heir_reviews=heir_reviews,
            heir_review_count=heir_count,
            notable=notable[:50],
            swarm_status=swarm_status,
            swarm_model=swarm_model,
            swarm_provider=swarm_provider,
            swarm_batches=batches,
            swarm_summaries=summaries,
            swarm_errors=errors,
            manifest=manifest,
        )
        report_dir = output_dir / "reports" / run_id
        markdown_path = report_dir / "change-report.md"
        json_path = report_dir / "change-report.json"
        write_report_files(report, markdown_path, json_path)
        latest_dir = output_dir / "reports"
        write_report_files(report, latest_dir / "latest.md", latest_dir / "latest.json")
        _mark_run(db, run_id, "completed", database_path.name, {"counts": counts, "swarm": swarm_status})
        if config.require_swarm and swarm_status not in {"completed", "empty"}:
            raise SwarmError(f"swarm status {swarm_status}")
        return JobResult(
            run_id=run_id,
            report_markdown=markdown_path,
            report_json=json_path,
            change_log=change_log,
            manifest_path=manifest_path,
            swarm_status=swarm_status,
            counts=counts,
        )
    finally:
        db.close()


def _run_swarm(config: JobConfig, db, run_id: str):
    try:
        llm = resolve_llm_config()
        model = (config.swarm_model or llm.model).strip()
        ensure_runtime_model(llm, model)
    except LLMError as exc:
        return ("failed", "", 0, [], [str(exc)], [], [], "")
    provider = llm.provider
    client = config.swarm_client
    if client is None:
        key = os.environ.get(llm.api_key_env)
        if not key:
            if config.require_swarm:
                return ("skipped_missing_key", model, 0, [], [f"{llm.api_key_env} is not set"], [], [], provider)
            return ("skipped_missing_key", model, 0, [], [], [], [], provider)
        client = OpenAICompatibleClient(
            api_key=key,
            base_url=llm.base_url,
            api_key_env=llm.api_key_env,
            allow_paid=llm.allow_paid,
        )
    items = load_swarm_items(db, run_id, notable_balance=config.notable_balance, limit=config.swarm_limit)
    outcome = run_swarm(items, client, model=model, batch_size=config.batch_size, workers=config.workers)
    return (
        outcome.status,
        outcome.model,
        outcome.batches,
        outcome.summaries,
        outcome.errors,
        outcome.heir_reviews,
        outcome.notable,
        provider,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Refresh the CA unclaimed-property inventory from the official SCO bulk download.")
    parser.add_argument("--database", default=os.environ.get("DATABASE_PATH") or "")
    parser.add_argument("--output-dir", default="")
    parser.add_argument("--download-dir", default="")
    parser.add_argument("--input", action="append", default=[], help="Local CSV or ZIP fixture. Repeat to pass several files. Skips the network.")
    parser.add_argument("--role", choices=("all_records", "value_band"), default=None)
    parser.add_argument("--upsert-mode", choices=("all", "union"), default="all")
    parser.add_argument("--catalog-url", default=OFFICIAL_CATALOG_URL)
    parser.add_argument("--catalog-html", default=None, help="Parse this local HTML instead of fetching the catalog.")
    parser.add_argument("--allow-shrink", action="store_true")
    parser.add_argument("--require-swarm", action="store_true")
    parser.add_argument("--batch-size", type=int, default=20)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--notable-balance", type=float, default=1000.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    root = workspace_root()
    database = Path(args.database) if args.database else default_database_path(root)
    inputs = []
    for raw in args.input:
        path = Path(raw)
        inputs.append(
            InputFile(
                path=path,
                role=args.role or infer_role(path.name),
                label=path.name,
            )
        )
    if len(inputs) > 1 and args.role:
        raise SystemExit("Pass --role only when a single --input is provided. File names set the role otherwise.")
    config = JobConfig(
        database_path=database,
        workspace_root=root,
        inputs=inputs,
        catalog_url=args.catalog_url,
        catalog_html=Path(args.catalog_html).read_text(encoding="utf-8") if args.catalog_html else None,
        download_dir=Path(args.download_dir) if args.download_dir else None,
        output_dir=Path(args.output_dir) if args.output_dir else None,
        upsert_mode=args.upsert_mode,
        allow_network=not inputs,
        allow_shrink=args.allow_shrink,
        require_swarm=args.require_swarm,
        batch_size=args.batch_size,
        workers=args.workers,
        notable_balance=args.notable_balance,
    )
    try:
        result = run_job(config)
    except FreshnessError as exc:
        print(f"ERROR {exc}")
        return 3 if isinstance(exc, SwarmError) else 2
    print(f"run_id={result.run_id} swarm={result.swarm_status} report={result.report_markdown.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
