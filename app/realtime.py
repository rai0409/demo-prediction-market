from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Any

from app.config import Settings
from app.polymarket_gamma import (
    GAMMA_ERROR_PATH,
    GAMMA_RESPONSE_PATH,
    GAMMA_STATUS_PATH,
    fetch_live_markets,
    read_status_file,
    sample_fetch_result,
    write_status_file,
)
from app.market_display import filtered_market_response
from app.storage import (
    get_last_fetch_run,
    get_last_successful_market_sync_run,
    get_latest_market_sync_run,
    list_markets,
    replace_markets,
)
from app.storage import latest_realtime_status, list_latest_realtime_updates


def refresh_markets_with_result(conn: sqlite3.Connection, settings: Settings) -> dict[str, Any]:
    if settings.live:
        live = fetch_live_markets(limit=settings.limit)
        if live.ok and live.normalized_count > 0 and live.markets:
            result = live
            conflicts = replace_markets(conn, live.markets, expected_source="polymarket")
        else:
            status = "live_empty_sample_fallback" if live.ok or live.status == "live_empty" else "live_failed_sample_fallback"
            result = sample_fetch_result(
                limit=settings.limit, status=status, live_enabled=True,
                error=live.error or "live fetch returned no displayable markets",
            )
            result.http_status = live.http_status
            result.url = live.url
            result.fallback_used = True
            write_status_file(result, live_enabled=True)
            # Seed only a genuinely empty DB, under the same lock as the inserts.
            conflicts = replace_markets(conn, result.markets, expected_source="sample", seed_only=True)
    else:
        result = sample_fetch_result(limit=settings.limit, status="sample_fallback", live_enabled=False)
        conflicts = replace_markets(conn, result.markets, expected_source="sample")

    # Serve the committed catalog, including protected and temporarily omitted rows.
    response = result.as_dict()
    response["markets"] = list_markets(conn)
    if conflicts:
        response.update(status="partial_success" if len(conflicts) < len(result.markets) else "market_id_conflict",
                        error="market_id_conflict")
    return response


def refresh_markets(conn: sqlite3.Connection, settings: Settings) -> list[dict]:
    return refresh_markets_with_result(conn, settings)["markets"]


def _parse_fetch_time(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value)
    try:
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        parsed = datetime.fromisoformat(text)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def should_auto_refresh(conn: sqlite3.Connection, settings: Settings) -> bool:
    markets = list_markets(conn)
    if not markets:
        return True
    if not getattr(settings, "auto_refresh", False):
        return False
    fetch_run = get_last_fetch_run(conn)
    if not fetch_run:
        return True
    fetched_at = _parse_fetch_time(fetch_run.get("fetched_at"))
    if fetched_at is None:
        return True
    age = datetime.now(timezone.utc) - fetched_at
    return age.total_seconds() >= getattr(settings, "refresh_seconds", 30)


def ensure_fresh_markets(conn: sqlite3.Connection, settings: Settings) -> list[dict]:
    if should_auto_refresh(conn, settings):
        return refresh_markets(conn, settings)
    return list_markets(conn)


def ensure_markets(conn: sqlite3.Connection, settings: Settings) -> list[dict]:
    markets = list_markets(conn)
    if not markets:
        return refresh_markets(conn, settings)
    if settings.live and all(market.get("source") == "sample" for market in markets):
        return refresh_markets(conn, settings)
    return markets


def _update_time(update: dict[str, Any]) -> datetime | None:
    return _parse_fetch_time(update.get("event_timestamp") or update.get("received_at"))


def _is_ws_live(update: dict[str, Any], settings: Settings) -> bool:
    updated_at = _update_time(update)
    if updated_at is None:
        return False
    age = datetime.now(timezone.utc) - updated_at
    return age.total_seconds() <= getattr(settings, "ws_stale_seconds", 90)


def attach_realtime_updates(
    conn: sqlite3.Connection,
    markets: list[dict[str, Any]],
    settings: Settings,
) -> list[dict[str, Any]]:
    latest = list_latest_realtime_updates(conn, [str(market.get("market_id")) for market in markets])
    enriched: list[dict[str, Any]] = []
    for market in markets:
        item = dict(market)
        update = latest.get(str(item.get("market_id")))
        if update:
            item.update(
                {
                    "realtime_status": "ws_live" if _is_ws_live(update, settings) else "ws_stale",
                    "ws_last_event_at": update.get("event_timestamp") or update.get("received_at"),
                    "best_bid": update.get("best_bid"),
                    "best_ask": update.get("best_ask"),
                    "last_trade_price": update.get("last_trade_price"),
                    "realtime_spread": update.get("spread"),
                }
            )
        else:
            item.update(
                {
                    "realtime_status": "rest_only",
                    "ws_last_event_at": None,
                    "best_bid": None,
                    "best_ask": None,
                    "last_trade_price": None,
                    "realtime_spread": None,
                }
            )
        enriched.append(item)
    return enriched


def realtime_status(conn: sqlite3.Connection, settings: Settings) -> dict[str, Any]:
    markets = list_markets(conn)
    enriched = attach_realtime_updates(conn, markets, settings)
    status = latest_realtime_status(conn)
    return {
        "ws_enabled": getattr(settings, "ws_enabled", False),
        "ws_top_n": getattr(settings, "ws_top_n", 10),
        "ws_stale_seconds": getattr(settings, "ws_stale_seconds", 90),
        "latest_update_at": status["latest_update_at"],
        "update_count": status["update_count"],
        "live_market_update_count": sum(1 for market in enriched if market["realtime_status"] == "ws_live"),
        "stale_market_update_count": sum(1 for market in enriched if market["realtime_status"] == "ws_stale"),
        "rest_only_count": sum(1 for market in enriched if market["realtime_status"] == "rest_only"),
    }


def source_status(conn: sqlite3.Connection, settings: Settings) -> dict[str, Any]:
    status_file = read_status_file() or {}
    fetch_run = get_last_fetch_run(conn) or {}
    sync_run = get_latest_market_sync_run(conn) or {}
    last_successful_sync = get_last_successful_market_sync_run(conn) or {}
    markets = list_markets(conn)
    sample_market_count = sum(1 for market in markets if market.get("source") == "sample")
    filter_summary = filtered_market_response(markets)
    return {
        "live_enabled": settings.live,
        "configured_limit": settings.limit,
        "configured_poll_seconds": settings.poll_seconds,
        "auto_refresh_enabled": getattr(settings, "auto_refresh", False),
        "configured_refresh_seconds": getattr(settings, "refresh_seconds", 30),
        "database_path": settings.db_path,
        "last_fetch_status": status_file.get("status") or fetch_run.get("status"),
        "last_fetch_error": status_file.get("error"),
        "last_fetch_at": status_file.get("attempted_at") or fetch_run.get("fetched_at"),
        "last_fetch_url": status_file.get("url"),
        "last_http_status": status_file.get("http_status"),
        "raw_count": status_file.get("raw_count", 0),
        "normalized_count": status_file.get("normalized_count", fetch_run.get("market_count", 0)),
        "fallback_used": bool(status_file.get("fallback_used", False)),
        "market_count": len(markets),
        "sample_market_count": sample_market_count,
        "total_market_count": filter_summary["total_market_count"],
        "displayable_market_count": filter_summary["displayable_market_count"],
        "hidden_closed_count": filter_summary["hidden_closed_count"],
        "hidden_inactive_count": filter_summary["hidden_inactive_count"],
        "hidden_expired_count": filter_summary["hidden_expired_count"],
        "hidden_no_liquidity_count": filter_summary["hidden_no_liquidity_count"],
        "hidden_resolved_probability_count": filter_summary["hidden_resolved_probability_count"],
        "latest_filter_run_at": filter_summary["latest_filter_run_at"],
        "runtime_status_file_exists": Path(GAMMA_STATUS_PATH).exists(),
        "runtime_response_file_exists": Path(GAMMA_RESPONSE_PATH).exists(),
        "runtime_error_file_exists": Path(GAMMA_ERROR_PATH).exists(),
        "last_sync_attempt_at": sync_run.get("attempted_at"),
        "last_sync_success_at": last_successful_sync.get("successful_at"),
        "last_sync_status": sync_run.get("status"),
        "last_sync_error_code": sync_run.get("error_code"),
    }
