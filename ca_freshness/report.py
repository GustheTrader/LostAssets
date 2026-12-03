"""Markdown and JSON change reports. Reports do not file claims."""

from __future__ import annotations

import json
from pathlib import Path


def deterministic_summary(counts: dict[str, int], heir_count: int) -> str:
    return (
        f"Recorded {counts.get('new', 0)} new properties, "
        f"{counts.get('no_longer_listed', 0)} no-longer-listed, "
        f"{counts.get('balance_changed', 0)} balance changes, and "
        f"{counts.get('claim_counts_changed', 0)} claim-count changes. "
        f"{heir_count} heir-case rows need human review. "
        "This job does not file claims, contact owners, or send outreach."
    )


def build_report(
    *,
    run_id: str,
    generated_at: str,
    counts: dict[str, int],
    heir_reviews: list[dict],
    heir_review_count: int,
    notable: list[dict],
    swarm_status: str,
    swarm_model: str,
    swarm_provider: str,
    swarm_batches: int,
    swarm_summaries: list[str],
    swarm_errors: list[str],
    manifest: dict,
) -> dict:
    summary = deterministic_summary(counts, heir_review_count)
    if swarm_summaries:
        summary = summary + " Swarm notes: " + " ".join(swarm_summaries)
    return {
        "run_id": run_id,
        "generated_at": generated_at,
        "summary": summary,
        "counts": counts,
        "heir_review_count": heir_review_count,
        "heir_reviews": heir_reviews,
        "notable": notable,
        "swarm": {
            "status": swarm_status,
            "provider": swarm_provider,
            "model": swarm_model,
            "batches": swarm_batches,
            "summaries": swarm_summaries,
            "errors": swarm_errors,
        },
        "manifest": manifest,
        "safety": {
            "files_claims": False,
            "contacts_owners": False,
            "sends_outreach": False,
        },
    }


def render_markdown(report: dict) -> str:
    counts = report["counts"]
    lines = [
        f"# CA unclaimed property change report {report['run_id']}",
        "",
        report["summary"],
        "",
        "## Counts",
        "",
        "| Change | Rows |",
        "| --- | ---: |",
        f"| New | {counts.get('new', 0)} |",
        f"| No longer listed | {counts.get('no_longer_listed', 0)} |",
        f"| Balance changed | {counts.get('balance_changed', 0)} |",
        f"| Claim counts changed | {counts.get('claim_counts_changed', 0)} |",
        f"| Relisted | {counts.get('relisted', 0)} |",
        "",
        "## Heir cases needing review",
        "",
        "These rows matched the reclaim, probate, lite-heir, or estate-name signals already in this project. Review is human. No claim is filed.",
        "",
    ]
    reviews = report["heir_reviews"]
    if not reviews:
        lines.append("No heir-case rows were flagged in this run.")
    else:
        lines.append("| Property | Case | Path | Changes | Why |")
        lines.append("| --- | --- | --- | --- | --- |")
        for review in reviews:
            lines.append(
                "| {property_id} | {case_id} | {claimant_path} | {change_types} | {reason} |".format(
                    property_id=review.get("property_id") or "",
                    case_id=review.get("case_id") or "",
                    claimant_path=review.get("claimant_path") or "",
                    change_types=review.get("change_types") or "",
                    reason=(review.get("reason") or "").replace("|", "/"),
                )
            )
        hidden = report["heir_review_count"] - len(reviews)
        if hidden > 0:
            lines.append("")
            lines.append(f"{hidden} additional heir-case flags are in the inventory database for this run.")
    lines.extend(["", "## Notable changes", ""])
    if not report["notable"]:
        lines.append("No extra notable narrative was returned.")
    else:
        for note in report["notable"]:
            lines.append(f"- `{note.get('property_id')}`: {note.get('why')}")
    lines.extend(
        [
            "",
            "## Swarm",
            "",
            "Provider: {provider}. Model: {model}. Status: {status}. Batches: {batches}.".format(
                provider=report["swarm"].get("provider") or "",
                model=report["swarm"].get("model") or "",
                status=report["swarm"]["status"],
                batches=report["swarm"]["batches"],
            ),
            "",
            "## Files",
            "",
        ]
    )
    for item in report["manifest"].get("files") or []:
        lines.append(
            f"- {item.get('file_name')} ({item.get('file_role')}) sha256={item.get('sha256')} bytes={item.get('byte_size')} status={item.get('status')}"
        )
    lines.extend(
        [
            "",
            "## Safety",
            "",
            "This report does not file claims, contact owners, or send outreach.",
            "",
        ]
    )
    return "\n".join(lines)


def write_report_files(report: dict, markdown_path: Path, json_path: Path) -> None:
    markdown_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    markdown_path.write_text(render_markdown(report), encoding="utf-8")
    json_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
