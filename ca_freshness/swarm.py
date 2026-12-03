"""Fan-out over the change log using the OpenAI-compatible xAI API.

The swarm only summarizes changes and reviews heir-case flags. It has no
claim, mail, or outreach client.
"""

from __future__ import annotations

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from ca_freshness.safety import FreshnessError, redact

SYSTEM_PROMPT = (
    "You summarize California State Controller unclaimed-property inventory changes "
    "for a human reviewer. Use only the JSON facts in the user message. "
    "Flag heir-case rows that need human review. "
    "Never draft a claim, letter, email, call script, or outreach message. "
    "Never invent owners, balances, case ids, or contact details. "
    "Reply with one JSON object and no other text. Schema: "
    '{"batch_summary":"string","notable":[{"property_id":"string","why":"string"}],'
    '"heir_reviews":[{"property_id":"string","case_id":"string","needs_review":true,"reason":"string"}]}'
)

ITEM_KEYS = (
    "property_id",
    "owner_name",
    "owner_state",
    "holder_name",
    "property_type",
    "change_types",
    "previous_balance",
    "new_balance",
    "previous_pending_claims",
    "new_pending_claims",
    "previous_paid_claims",
    "new_paid_claims",
    "case_id",
    "underwriting_id",
    "heir_confidence",
    "claimant_path",
    "match_sources",
)

REVIEW_KEYS = ("property_id", "case_id", "needs_review", "reason")


class SwarmError(FreshnessError):
    pass


@dataclass
class SwarmOutcome:
    status: str
    summaries: list[str] = field(default_factory=list)
    notable: list[dict] = field(default_factory=list)
    heir_reviews: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    batches: int = 0
    model: str = ""


class XAIClient:
    """Small OpenAI-compatible chat client for https://api.x.ai/v1."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: int = 120,
        opener: Callable = urlopen,
    ) -> None:
        self.api_key = api_key
        self.base_url = (base_url or os.environ.get("XAI_BASE_URL") or "https://api.x.ai/v1").rstrip("/")
        self.timeout = timeout
        self.opener = opener

    def chat(self, messages: list[dict], *, model: str) -> str:
        key = self.api_key if self.api_key is not None else os.environ.get("XAI_API_KEY")
        if not key:
            raise SwarmError("XAI_API_KEY is not set")
        payload = {
            "model": model,
            "temperature": 0,
            "max_tokens": 2000,
            "response_format": {"type": "json_object"},
            "messages": messages,
        }
        request = Request(
            self.base_url + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
            method="POST",
        )
        try:
            with self.opener(request, timeout=self.timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            detail = redact(exc.read().decode("utf-8", "replace")[:400], key)
            raise SwarmError(f"xAI request failed status={exc.code} body={detail}") from None
        except SwarmError:
            raise
        except Exception:
            raise SwarmError("xAI request failed") from None
        try:
            content = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise SwarmError("xAI response did not include a message") from None
        if not isinstance(content, str):
            raise SwarmError("xAI response content was not text")
        return content


def load_swarm_items(db, run_id: str, *, notable_balance: float, limit: int) -> list[dict]:
    merged: dict[str, dict] = {}

    def add(property_id: str, payload: dict) -> None:
        current = merged.get(property_id)
        if current is None:
            merged[property_id] = payload
            return
        types = set(current["change_types"]) | set(payload["change_types"])
        current["change_types"] = sorted(types)
        for key in (
            "owner_name",
            "owner_state",
            "holder_name",
            "property_type",
            "previous_pending_claims",
            "new_pending_claims",
            "previous_paid_claims",
            "new_paid_claims",
            "case_id",
            "underwriting_id",
            "heir_confidence",
            "claimant_path",
            "match_sources",
        ):
            if current.get(key) in (None, "", []) and payload.get(key) not in (None, "", []):
                current[key] = payload[key]

    flag_rows = db.execute(
        """
        SELECT * FROM ca_heir_review_flags
        WHERE run_id = ?
        ORDER BY ABS(COALESCE(new_balance, 0) - COALESCE(previous_balance, 0)) DESC, id
        LIMIT ?
        """,
        (run_id, limit),
    ).fetchall()
    for row in flag_rows:
        add(
            row["property_id"],
            _item(
                property_id=row["property_id"],
                owner_name=row["owner_name"],
                owner_state=row["owner_state"],
                holder_name=None,
                property_type=None,
                change_types=_split_csv(row["change_types"]),
                previous_balance=row["previous_balance"],
                new_balance=row["new_balance"],
                case_id=row["case_id"],
                underwriting_id=row["underwriting_id"],
                heir_confidence=row["heir_confidence"],
                claimant_path=row["claimant_path"],
                match_sources=row["match_sources"],
            ),
        )

    remaining = max(limit, 1)
    change_rows = db.execute(
        """
        SELECT property_id, change_type, previous_balance, new_balance,
               previous_pending_claims, new_pending_claims, previous_paid_claims, new_paid_claims,
               owner_name, owner_state, holder_name, property_type
        FROM ca_change_log
        WHERE run_id = ?
          AND (
            change_type IN ('no_longer_listed', 'claim_counts_changed')
            OR (change_type = 'new' AND ABS(COALESCE(new_balance, 0)) >= ?)
            OR (change_type = 'balance_changed' AND ABS(COALESCE(new_balance, 0) - COALESCE(previous_balance, 0)) >= ?)
          )
        ORDER BY ABS(COALESCE(new_balance, 0) - COALESCE(previous_balance, 0)) DESC, id
        LIMIT ?
        """,
        (run_id, notable_balance, notable_balance, remaining),
    ).fetchall()
    for row in change_rows:
        add(
            row["property_id"],
            _item(
                property_id=row["property_id"],
                owner_name=row["owner_name"],
                owner_state=row["owner_state"],
                holder_name=row["holder_name"],
                property_type=row["property_type"],
                change_types=[row["change_type"]],
                previous_balance=row["previous_balance"],
                new_balance=row["new_balance"],
                previous_pending_claims=row["previous_pending_claims"],
                new_pending_claims=row["new_pending_claims"],
                previous_paid_claims=row["previous_paid_claims"],
                new_paid_claims=row["new_paid_claims"],
            ),
        )
    ordered = sorted(
        merged.values(),
        key=lambda item: abs((item.get("new_balance") or 0) - (item.get("previous_balance") or 0)),
        reverse=True,
    )
    return ordered[:limit]


def _item(**kwargs) -> dict:
    payload = {key: kwargs.get(key) for key in ITEM_KEYS}
    payload["change_types"] = list(kwargs.get("change_types") or [])
    return payload


def _split_csv(value: str | None) -> list[str]:
    if not value:
        return []
    return [part for part in value.split(",") if part]


def run_swarm(items: list[dict], client, *, model: str, batch_size: int, workers: int) -> SwarmOutcome:
    outcome = SwarmOutcome(status="empty", model=model)
    if not items:
        return outcome
    size = max(1, batch_size)
    batches = [items[index : index + size] for index in range(0, len(items), size)]
    outcome.batches = len(batches)
    pool_size = max(1, min(workers, len(batches)))
    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=pool_size) as pool:
        futures = [pool.submit(_one_batch, client, model, batch) for batch in batches]
        for future in futures:
            results.append(future.result())
    failures = 0
    allowed_ids = {item["property_id"] for item in items}
    for result in results:
        if result.get("error"):
            failures += 1
            outcome.errors.append(result["error"])
            continue
        if result.get("batch_summary"):
            outcome.summaries.append(result["batch_summary"])
        for note in result.get("notable") or []:
            if isinstance(note, dict) and note.get("property_id") in allowed_ids:
                outcome.notable.append(
                    {"property_id": note.get("property_id"), "why": _safe_text(note.get("why") or "")}
                )
        for review in result.get("heir_reviews") or []:
            if not isinstance(review, dict) or review.get("property_id") not in allowed_ids:
                continue
            cleaned = {key: review.get(key) for key in REVIEW_KEYS}
            cleaned["needs_review"] = bool(review.get("needs_review"))
            cleaned["reason"] = _safe_text(str(review.get("reason") or ""))
            cleaned["case_id"] = review.get("case_id") or None
            outcome.heir_reviews.append(cleaned)
    if failures == 0:
        outcome.status = "completed"
    elif failures == len(results):
        outcome.status = "failed"
    else:
        outcome.status = "partial"
    return outcome


def _one_batch(client, model: str, batch: list[dict]) -> dict:
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps({"changes": [_public_item(item) for item in batch]}, default=str)},
    ]
    try:
        content = client.chat(messages, model=model)
        return _parse_model_json(content)
    except FreshnessError as exc:
        return {"error": str(exc)}
    except Exception:
        return {"error": "swarm batch failed"}


def _public_item(item: dict) -> dict:
    return {key: item.get(key) for key in ITEM_KEYS}


def _parse_model_json(text: str) -> dict:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise SwarmError("swarm response was not JSON") from None
    if not isinstance(payload, dict):
        raise SwarmError("swarm response JSON must be an object")
    summary = payload.get("batch_summary") or payload.get("summary") or ""
    return {
        "batch_summary": _safe_text(str(summary)),
        "notable": payload.get("notable") if isinstance(payload.get("notable"), list) else [],
        "heir_reviews": payload.get("heir_reviews") if isinstance(payload.get("heir_reviews"), list) else [],
    }


def _safe_text(text: str) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    lowered = compact.lower()
    if lowered.startswith("dear ") or "i am writing" in lowered or "email them" in lowered or "call them" in lowered:
        return "Review the inventory change. No outreach was drafted."
    return compact[:500]


def merge_heir_reviews(flags: list[dict], swarm_reviews: list[dict]) -> list[dict]:
    """Keep every deterministic heir flag. The model cannot clear needs_review."""
    by_property: dict[str, dict] = {}
    for review in swarm_reviews:
        property_id = review.get("property_id")
        if property_id:
            by_property[property_id] = review
    merged: list[dict] = []
    seen: set[str] = set()
    for flag in flags:
        property_id = flag["property_id"]
        seen.add(property_id)
        review = by_property.get(property_id) or {}
        reason = review.get("reason") or flag["reason"]
        merged.append(
            {
                "property_id": property_id,
                "needs_review": True,
                "reason": reason,
                "case_id": flag.get("case_id"),
                "underwriting_id": flag.get("underwriting_id"),
                "heir_confidence": flag.get("heir_confidence"),
                "claimant_path": flag.get("claimant_path"),
                "match_sources": flag.get("match_sources"),
                "owner_name": flag.get("owner_name"),
                "owner_state": flag.get("owner_state"),
                "change_types": flag.get("change_types"),
                "previous_balance": flag.get("previous_balance"),
                "new_balance": flag.get("new_balance"),
            }
        )
    for property_id, review in by_property.items():
        if property_id in seen or not review.get("needs_review"):
            continue
        merged.append(
            {
                "property_id": property_id,
                "needs_review": True,
                "reason": review.get("reason") or "Model flagged this row for human review.",
                "case_id": review.get("case_id"),
                "underwriting_id": None,
                "heir_confidence": None,
                "claimant_path": None,
                "match_sources": "swarm",
                "owner_name": None,
                "owner_state": None,
                "change_types": None,
                "previous_balance": None,
                "new_balance": None,
            }
        )
    return merged
