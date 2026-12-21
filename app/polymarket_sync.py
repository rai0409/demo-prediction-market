from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import sqlite3
from time import monotonic
from typing import Any, Callable

from app.config import Settings
from app.polymarket_gamma import FetchResult, fetch_live_markets, utc_now_iso
from app.storage import import_market, market_transaction, record_market_sync_run, validate_market_record
from app.sync_lock import try_sync_lock


PROVIDER = "polymarket_public_market_data_api"
MAX_SYNC_LIMIT = 50


def _safe_error_code(result: FetchResult) -> str:
    if result.status in {"timeout", "rate_limited", "upstream_4xx", "upstream_5xx", "invalid_response"}:
        return result.status
    if result.status == "live_empty":
        return "empty_response"
    return "upstream_error"


def _summary(*, requested: int, retrieved_at: str, dry_run: bool) -> dict[str, Any]:
    return {
        "requested": requested,
        "received": 0,
        "valid": 0,
        "inserted": 0,
        "updated": 0,
        "unchanged": 0,
        "skipped": 0,
        "failed": 0,
        "elapsed_ms": 0,
        "retrieved_at": retrieved_at,
        "provider": PROVIDER,
        "dry_run": dry_run,
        "error_counts": {},
        "closed": 0,
        "resolved": 0,
        "source_changed": 0,
        "source_unchanged": 0,
        "status": "pending",
        "error_code": None,
        "last_sync_success_at": None,
    }


def _finish(summary: dict[str, Any], started: float) -> dict[str, Any]:
    summary["elapsed_ms"] = int((monotonic() - started) * 1000)
    return summary


def _record_failure(conn: sqlite3.Connection, summary: dict[str, Any]) -> dict[str, Any]:
    try:
        with market_transaction(conn, write=True):
            record_market_sync_run(conn, summary, commit=False)
    except sqlite3.Error:
        # The primary failure must remain safe even when diagnostic persistence is unavailable.
        summary["error_counts"] = {**summary["error_counts"], "storage_error": 1}
        summary["error_code"] = "storage_error"
        summary["status"] = "storage_error"
    return summary


def sync_polymarket_markets(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    limit: int | None = None,
    dry_run: bool = False,
    fetcher: Callable[..., FetchResult] = fetch_live_markets,
) -> dict[str, Any]:
    requested = min(max(1, int(limit or settings.limit)), MAX_SYNC_LIMIT)
    started = monotonic()
    with try_sync_lock(settings.db_path) as acquired:
        if not acquired:
            summary = _summary(requested=requested, retrieved_at=utc_now_iso(), dry_run=dry_run)
            summary.update(status="sync_already_running", error_code="sync_already_running", failed=1, error_counts={"sync_already_running": 1})
            return _finish(summary, started)
        return _sync_polymarket_markets(conn, settings, limit=limit, dry_run=dry_run, fetcher=fetcher)


def _sync_polymarket_markets(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    limit: int | None = None,
    dry_run: bool = False,
    fetcher: Callable[..., FetchResult] = fetch_live_markets,
) -> dict[str, Any]:
    """Fetch once and safely upsert normalized public market-data records.

    This function intentionally does not consult or enable ``settings.live``. It
    performs a single explicit read-only request and never starts polling.
    """
    requested = min(max(1, int(limit or settings.limit)), MAX_SYNC_LIMIT)
    started = monotonic()
    summary = _summary(requested=requested, retrieved_at=utc_now_iso(), dry_run=dry_run)
    try:
        result = fetcher(limit=requested)
    except Exception:
        summary.update(status="upstream_error", error_code="upstream_error", failed=1, error_counts={"upstream_error": 1})
        _finish(summary, started)
        return _record_failure(conn, summary) if not dry_run else summary

    summary["retrieved_at"] = result.attempted_at or summary["retrieved_at"]
    summary["received"] = max(0, int(result.raw_count))
    if not result.ok or result.normalized_count <= 0 or not result.markets:
        error_code = _safe_error_code(result) if not result.ok else "empty_response"
        summary.update(status=error_code, error_code=error_code, failed=1, error_counts={error_code: 1})
        _finish(summary, started)
        return _record_failure(conn, summary) if not dry_run else summary

    by_id: dict[str, dict[str, Any]] = {}
    conflicting: set[str] = set()
    errors: Counter[str] = Counter()
    for market in result.markets:
        try:
            validate_market_record(market, expected_source="polymarket")
        except (TypeError, ValueError):
            errors["invalid_record"] += 1
            continue
        key = market["market_id"]
        if key in by_id:
            errors["duplicate_market_id"] += 1
            if market != by_id[key]:
                conflicting.add(key)
            continue
        by_id[key] = market

    # Identical repeats contribute one observation. Drop all ambiguous versions.
    if conflicting:
        errors["duplicate_market_id"] += len(conflicting)
    summary["skipped"] = errors["duplicate_market_id"]
    valid_markets = [m for key, m in by_id.items() if key not in conflicting]
    summary["valid"] = len(valid_markets)
    summary["closed"] = sum(1 for market in valid_markets if market.get("closed"))
    summary["resolved"] = sum(1 for market in valid_markets if market.get("resolved"))

    try:
        with market_transaction(conn, write=not dry_run):
            for market in valid_markets:
                action = import_market(conn, market, dry_run=dry_run)
                if action == "market_id_conflict":
                    summary["skipped"] += 1
                    errors[action] += 1
                else:
                    summary[action] += 1
            summary["source_changed"] = summary["inserted"] + summary["updated"]
            summary["source_unchanged"] = summary["unchanged"]
            summary["failed"] = sum(errors.values())
            summary["error_counts"] = dict(sorted(errors.items()))
            if dry_run:
                summary["status"] = "dry_run"
            else:
                if summary["source_changed"] or summary["unchanged"]:
                    summary["status"] = "partial_success" if errors else "success"
                    summary["last_sync_success_at"] = summary["retrieved_at"]
                else:
                    code = "market_id_conflict" if valid_markets else "invalid_response"
                    summary.update(status=code, error_code=code)
                record_market_sync_run(conn, summary, commit=False)
    except (sqlite3.Error, TypeError, ValueError):
        errors["storage_error"] += 1
        summary.update(status="storage_error", error_code="storage_error", last_sync_success_at=None,
                       inserted=0, updated=0, source_changed=0, failed=sum(errors.values()),
                       error_counts=dict(errors))
    return _finish(summary, started)
