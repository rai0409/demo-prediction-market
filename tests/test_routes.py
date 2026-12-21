import re
from datetime import datetime, timezone
from dataclasses import replace
from pathlib import Path
from html.parser import HTMLParser

import pytest

from app.storage import (
    INITIAL_DEMO_POINTS,
    create_user_account,
    create_user_session,
    disable_user_account,
    ensure_demo_user,
    get_balance,
    get_ledger_entry,
    get_market,
    get_settlement_by_position_id,
    insert_audit_event,
    insert_realtime_update,
    list_ledger,
    verify_audit_chain,
    record_market_sync_run,
    revoke_user_session,
    store_markets,
)
from app.storage import replace_markets
from app.collateral_ledger import POINT_SCALE, allocate_v2_points_to_participant, bootstrap_v2_point_supply, create_collateral_market


class TextOnlyParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


class LinkTargetParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.targets = []

    def handle_starttag(self, _tag, attrs):
        self.targets.extend(value for name, value in attrs if name in {"href", "src", "action"} and value)


def visible_html(html: str) -> str:
    return re.sub(r"<script\b[^>]*>.*?</script>", "", html, flags=re.DOTALL | re.IGNORECASE)


def visible_text(html: str) -> str:
    parser = TextOnlyParser()
    parser.feed(visible_html(html))
    return " ".join(parser.parts)


def _authenticate_formal_participant(client, conn, participant_id):
    import app.main as main

    ensure_demo_user(conn, participant_id)
    account = create_user_account(
        conn,
        email=f"{participant_id}@example.test",
        password="long enough password",
        participant_id=participant_id,
    )
    session, token = create_user_session(conn, user_id=account["id"], ttl_seconds=3600)
    conn.commit()
    client.cookies[main.auth_session_cookie_name()] = token
    return account, session, token


def _prepare_v2_buy_reserve(conn, sample_markets, *, participant_id="participant-1"):
    bootstrap_v2_point_supply(conn, amount_micro=3 * POINT_SCALE, idempotency_key=f"bootstrap-{participant_id}")
    allocate_v2_points_to_participant(conn, participant_id=participant_id, amount_micro=POINT_SCALE, idempotency_key=f"fund-{participant_id}")
    market_id = sample_markets[0]["market_id"]
    create_collateral_market(conn, market_id=market_id)
    return {
        "market_id": market_id,
        "side": "BUY",
        "outcome": "YES",
        "quantity": 1,
        "limit_price_micro": 1000,
        "idempotency_key": "reserve",
    }


@pytest.mark.usefixtures("allow_v2_writes")
def test_admin_v2_participant_allocation_route_requires_admin_and_is_idempotent(client, db_conn):
    bootstrap_v2_point_supply(db_conn, amount_micro=2 * POINT_SCALE, idempotency_key="bootstrap")
    payload = {"participant_id": "participant-1", "amount_micro": POINT_SCALE, "idempotency_key": "allocation"}
    csrf_missing = client.post("/api/admin/v2/point-allocations", json=payload, auto_security=False)
    assert csrf_missing.status_code == 403
    assert db_conn.execute("select count(*) from point_allocation_events").fetchone()[0] == 0
    no_admin = client.post(
        "/api/admin/v2/point-allocations", json=payload, headers={"x-demo-admin-token": "wrong"}
    )
    assert no_admin.status_code == 403
    first = client.post("/api/admin/v2/point-allocations", json=payload, headers={"x-demo-admin-token": "test-admin"})
    replay = client.post("/api/admin/v2/point-allocations", json=payload, headers={"x-demo-admin-token": "test-admin"})
    assert first.status_code == replay.status_code == 200
    assert first.json()["idempotent_replay"] is False
    assert replay.json()["idempotent_replay"] is True
    assert "treasury" not in str(first.json()).lower()
    assert db_conn.execute("select count(*) from point_allocation_events").fetchone()[0] == 1
    conflict = client.post("/api/admin/v2/point-allocations", json={**payload, "amount_micro": 1}, headers={"x-demo-admin-token": "test-admin"})
    assert conflict.status_code == 409


@pytest.mark.usefixtures("allow_v2_writes")
def test_admin_v2_participant_allocation_route_rejects_unbootstrapped_and_unknown_participant(client, db_conn):
    headers = {"x-demo-admin-token": "test-admin"}
    payload = {"participant_id": "participant-1", "amount_micro": POINT_SCALE, "idempotency_key": "allocation"}
    unbootstrapped = client.post("/api/admin/v2/point-allocations", json=payload, headers=headers)
    assert unbootstrapped.status_code == 409
    assert unbootstrapped.json() == {"detail": "bootstrap_required"}
    assert db_conn.execute("select count(*) from point_accounts where owner_type = 'participant'").fetchone()[0] == 0
    bootstrap_v2_point_supply(db_conn, amount_micro=POINT_SCALE, idempotency_key="bootstrap")
    unknown = client.post("/api/admin/v2/point-allocations", json={**payload, "participant_id": "unknown-user", "idempotency_key": "unknown"}, headers=headers)
    assert unknown.status_code == 404
    assert unknown.json() == {"detail": "participant_missing"}
    assert db_conn.execute("select count(*) from point_accounts where owner_type = 'participant'").fetchone()[0] == 0
    assert db_conn.execute("select count(*) from point_allocation_events").fetchone()[0] == 0
    assert db_conn.execute("select count(*) from collateral_ledger_entries where reference_type = 'point_allocation_event'").fetchone()[0] == 0
    assert db_conn.execute("select count(*) from demo_audit_events where event_type = 'v2_participant_points_allocated'").fetchone()[0] == 0


@pytest.mark.usefixtures("allow_v2_writes")
def test_admin_v2_participant_allocation_route_response_is_exact_public_boundary(client, db_conn):
    bootstrap_v2_point_supply(db_conn, amount_micro=POINT_SCALE, idempotency_key="bootstrap")
    response = client.post(
        "/api/admin/v2/point-allocations",
        json={"participant_id": "participant-1", "amount_micro": POINT_SCALE, "idempotency_key": "allocation"},
        headers={"x-demo-admin-token": "test-admin"},
    )
    replay = client.post(
        "/api/admin/v2/point-allocations",
        json={"participant_id": "participant-1", "amount_micro": POINT_SCALE, "idempotency_key": "allocation"},
        headers={"x-demo-admin-token": "test-admin"},
    )
    expected = {"event_id", "participant_id", "destination_account_id", "amount_micro", "participant_available_micro", "idempotent_replay"}
    for payload in (response.json(), replay.json()):
        assert set(payload) == expected
        serialized = str(payload).lower()
        assert not any(value in serialized for value in ("treasury", "password", "token", "session", "cookie", "admin", "email", "header"))


@pytest.mark.usefixtures("allow_v2_writes")
def test_v2_order_collateral_routes_require_formal_auth_and_preserve_response_boundary(client, db_conn, sample_markets):
    _authenticate_formal_participant(client, db_conn, "participant-1")
    payload = _prepare_v2_buy_reserve(db_conn, sample_markets)
    assert client.post("/api/v2/order-collateral/reservations", json=payload, auto_security=False).status_code == 403
    response = client.post("/api/v2/order-collateral/reservations", json=payload)
    assert response.status_code == 200
    expected = {"reservation_id", "market_id", "side", "outcome", "quantity", "limit_price_micro", "collateral_type", "collateral_amount", "status", "release_reason", "idempotent_replay"}
    assert set(response.json()) == expected
    reservation_id = response.json()["reservation_id"]
    assert client.post(f"/api/admin/v2/order-collateral/reservations/{reservation_id}/reject", json={"idempotency_key": "reject"}, headers={"x-demo-admin-token": "wrong"}).status_code == 403
    rejected = client.post(f"/api/admin/v2/order-collateral/reservations/{reservation_id}/reject", json={"idempotency_key": "reject"}, headers={"x-demo-admin-token": "test-admin"})
    assert rejected.status_code == 200 and set(rejected.json()) == expected


@pytest.mark.parametrize("field,value", [("quantity", "1"), ("quantity", 1.0), ("quantity", True), ("unexpected", "x")])
def test_v2_order_collateral_route_uses_strict_body_validation(client, db_conn, sample_markets, field, value):
    _authenticate_formal_participant(client, db_conn, "participant-1")
    payload = _prepare_v2_buy_reserve(db_conn, sample_markets)
    payload["idempotency_key"] = "strict"
    payload[field] = value
    response = client.post("/api/v2/order-collateral/reservations", json=payload)
    assert response.status_code == 422
    assert db_conn.execute("select count(*) from order_collateral_reservations").fetchone()[0] == 0


def test_v2_reserve_rejects_anonymous_and_demo_identity_bypasses(client, db_conn, sample_markets):
    ensure_demo_user(db_conn, "participant-1")
    payload = _prepare_v2_buy_reserve(db_conn, sample_markets)
    no_auth_no_csrf = client.post("/api/v2/order-collateral/reservations", json=payload, auto_security=False)
    assert no_auth_no_csrf.status_code == 401
    assert no_auth_no_csrf.json() == {"detail": "authentication required"}
    anonymous = client.post("/api/v2/order-collateral/reservations", json=payload)
    assert anonymous.status_code == 401
    assert anonymous.json() == {"detail": "authentication required"}
    client.cookies["demo_user_id"] = "participant-1"
    cookie_bypass = client.post("/api/v2/order-collateral/reservations", json={**payload, "idempotency_key": "demo-cookie"})
    assert cookie_bypass.status_code == 401
    header_bypass = client.post("/api/v2/order-collateral/reservations", json={**payload, "idempotency_key": "demo-header"}, headers={"x-demo-user": "participant-1"})
    assert header_bypass.status_code == 401
    assert db_conn.execute("select count(*) from order_collateral_reservations").fetchone()[0] == 0


@pytest.mark.parametrize("state", ["invalid", "expired", "revoked", "disabled"])
def test_v2_reserve_rejects_invalid_formal_sessions(client, db_conn, sample_markets, state):
    account, session, token = _authenticate_formal_participant(client, db_conn, "participant-1")
    payload = _prepare_v2_buy_reserve(db_conn, sample_markets)
    assert client.get("/").status_code == 200
    if state == "invalid":
        import app.main as main

        client.cookies[main.auth_session_cookie_name()] = "invalid-token"
    elif state == "expired":
        db_conn.execute("update user_sessions set expires_at = '2000-01-01T00:00:00+00:00' where id = ?", (session["id"],))
        db_conn.commit()
    elif state == "revoked":
        assert revoke_user_session(db_conn, token)
        db_conn.commit()
    else:
        assert disable_user_account(db_conn, account["id"])["account_status"] == "disabled"
        db_conn.commit()
    response = client.post("/api/v2/order-collateral/reservations", json=payload)
    assert response.status_code == 401
    assert response.json() == {"detail": "authentication session is invalid"}
    assert db_conn.execute("select count(*) from order_collateral_reservations").fetchone()[0] == 0


@pytest.mark.usefixtures("allow_v2_writes")
def test_v2_reserve_uses_formal_participant_over_conflicting_demo_identity(client, db_conn, sample_markets):
    _authenticate_formal_participant(client, db_conn, "participant-1")
    payload = _prepare_v2_buy_reserve(db_conn, sample_markets)
    client.cookies["demo_user_id"] = "other-participant"
    response = client.post("/api/v2/order-collateral/reservations", json=payload, headers={"x-demo-user": "other-participant"})
    assert response.status_code == 200
    reservation_id = response.json()["reservation_id"]
    assert db_conn.execute("select participant_id from order_collateral_reservations where id = ?", (reservation_id,)).fetchone()[0] == "participant-1"


@pytest.mark.usefixtures("allow_v2_writes")
def test_v2_cancel_requires_formal_auth_and_enforces_formal_owner(client, db_conn, sample_markets):
    import app.main as main

    _, _, owner_token = _authenticate_formal_participant(client, db_conn, "participant-1")
    payload = _prepare_v2_buy_reserve(db_conn, sample_markets)
    reservation = client.post("/api/v2/order-collateral/reservations", json=payload)
    assert reservation.status_code == 200
    reservation_id = reservation.json()["reservation_id"]
    cancel_path = f"/api/v2/order-collateral/reservations/{reservation_id}/cancel"
    client.cookies.pop(main.auth_session_cookie_name())
    anonymous = client.post(cancel_path, json={"idempotency_key": "cancel-anonymous"})
    assert anonymous.status_code == 401
    assert db_conn.execute("select status from order_collateral_reservations where id = ?", (reservation_id,)).fetchone()[0] == "reserved"
    client.cookies[main.auth_session_cookie_name()] = "invalid-token"
    invalid = client.post(cancel_path, json={"idempotency_key": "cancel-invalid"})
    assert invalid.status_code == 401
    _authenticate_formal_participant(client, db_conn, "participant-2")
    wrong_owner = client.post(cancel_path, json={"idempotency_key": "cancel-wrong-owner"})
    assert wrong_owner.status_code == 403
    assert wrong_owner.json() == {"detail": "reservation_not_owned"}
    client.cookies[main.auth_session_cookie_name()] = owner_token
    owner = client.post(cancel_path, json={"idempotency_key": "cancel-owner"})
    assert owner.status_code == 200
    assert owner.json()["status"] == "released"
    assert owner.json()["release_reason"] == "cancelled"


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["ok"] is True


def test_health_is_independent_from_database_diagnostics(client, monkeypatch):
    import app.main as main
    monkeypatch.setattr(main, "readiness_check", lambda _conn: (_ for _ in ()).throw(AssertionError("not called")))
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "ok": True}


def test_ready_is_safe_and_external_status_does_not_change_readiness(client, monkeypatch):
    import app.main as main
    monkeypatch.setattr(main, "external_data_summary", lambda _conn: {"freshness_status": "unavailable", "last_sync_success_at": None, "last_sync_status": "timeout"})
    response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "database": "ok", "schema": "compatible", "freshness_status": "unavailable", "last_sync_success_at": None, "last_sync_status": "timeout"}


def test_ready_returns_safe_503_for_database_failure(client, monkeypatch):
    import app.main as main
    monkeypatch.setattr(main, "readiness_check", lambda _conn: {"ready": False, "error_code": "database_unavailable"})
    response = client.get("/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "error_code": "database_unavailable"}
    assert "sqlite" not in response.text.lower()


def test_api_markets(client):
    response = client.get("/api/markets")
    assert response.status_code == 200
    assert response.json()["count"] >= 3
    payload = response.json()
    assert "total_market_count" in payload
    assert "displayable_market_count" in payload
    assert "hidden_closed_count" in payload
    assert "hidden_inactive_count" in payload
    assert "hidden_expired_count" in payload
    assert "hidden_no_liquidity_count" in payload
    assert "hidden_resolved_probability_count" in payload
    assert "filters_applied" in payload
    assert payload["markets"][0]["reference_type"] == "external_market_reference"
    assert payload["markets"][0]["source_provider"] == "Polymarket public market data"
    assert payload["markets"][0]["freshness_status"] == "unavailable"
    assert payload["markets"][0]["last_sync_success_at"] is None


def test_public_market_freshness_is_shared_by_list_detail_and_api(client, db_conn, sample_markets):
    successful_at = datetime.now(timezone.utc).isoformat()
    record_market_sync_run(
        db_conn,
        {
            "provider": "polymarket_public_market_data_api",
            "retrieved_at": successful_at,
            "last_sync_success_at": successful_at,
            "status": "success",
            "error_code": None,
            "requested": 1,
            "received": 1,
            "valid": 1,
            "inserted": 0,
            "updated": 0,
            "unchanged": 1,
            "skipped": 0,
            "failed": 0,
            "error_counts": {},
        },
    )
    market_id = sample_markets[0]["market_id"]
    listing = client.get("/?lang=en").text
    catalog = client.get("/markets?lang=en").text
    detail = client.get(f"/markets/{market_id}?lang=en").text
    listed = client.get("/api/markets").json()["markets"][0]
    detailed = client.get(f"/api/markets/{market_id}").json()

    assert "External reference data is current." in listing
    assert "External reference data is current." in catalog
    assert "External reference data is current." in detail
    assert listed["freshness_status"] == detailed["freshness_status"] == "current"
    assert listed["last_sync_success_at"] == detailed["last_sync_success_at"]


def test_public_market_views_allowlist_content_and_preserve_raw_storage(client, db_conn, sample_markets):
    market = dict(sample_markets[0])
    raw_description = "RAW-EXTERNAL-MARKET-CONDITIONS https://polymarket.com/event/not-for-publication"
    market.update(
        {
            "description": raw_description,
            "slug": "not-for-publication",
            "title": "T" * 200,
            "question": "Q" * 260,
        }
    )
    replace_markets(db_conn, [market])

    list_html = client.get("/?lang=en").text
    detail_html = client.get(f"/markets/{market['market_id']}?lang=en").text
    list_payload = client.get("/api/markets").json()["markets"][0]
    detail_payload = client.get(f"/api/markets/{market['market_id']}").json()
    snapshot_payload = client.get(f"/api/markets/{market['market_id']}/snapshots").json()["snapshots"][0]["market"]

    for public_value in [list_html, detail_html, str(list_payload), str(detail_payload), str(snapshot_payload)]:
        assert raw_description not in public_value
        assert "https://polymarket.com/event/not-for-publication" not in public_value
        assert "not-for-publication" not in public_value
    assert "Detailed market conditions are not republished in this research version." in detail_html
    assert detail_payload["public_summary"] == "Detailed market conditions are not republished in this research version."
    assert len(detail_payload["title"]) == 160
    assert len(detail_payload["question"]) == 220
    assert "description" not in detail_payload
    assert "slug" not in detail_payload
    assert {"probabilities", "volume", "volume_24hr", "liquidity", "end_date", "fetched_at", "resolved_outcome"}.issubset(detail_payload)
    assert get_market(db_conn, market["market_id"])["description"] == raw_description


def test_public_market_html_has_no_external_trading_navigation_and_shows_boundary_notice(client, sample_markets):
    html = client.get(f"/markets/{sample_markets[0]['market_id']}?lang=en").text
    parser = LinkTargetParser()
    parser.feed(html)
    targets = " ".join(parser.targets).lower()
    assert "polymarket" not in targets
    for term in ["deposit", "withdraw", "trade", "order"]:
        assert term not in targets
    assert "This is a free, non-commercial forecasting and simulation project." in html
    assert "This is an independent service and is not affiliated with, endorsed by, or operated by Polymarket. No Polymarket trading or order execution is provided." in html
    assert "No real-money wagers, cryptocurrency transactions, wallet connections, deposits, withdrawals, prizes, or Polymarket orders are available through this project." in html
    assert "Market data source: Polymarket public market data." in html


def test_public_market_boundary_notice_has_japanese_copy(client):
    html = client.get("/?lang=ja").text
    assert "本サービスは、完全無料・非商用の予測研究およびシミュレーションプロジェクトです。" in html
    assert "本サービスはPolymarketとは独立しており、提携、公認または運営を受けていません。本サービスからPolymarket上の注文・売買はできません。" in html
    assert "本サービスでは、現金を用いた賭け、暗号資産取引、ウォレット接続、入出金、賞品提供、Polymarketへの注文はできません。" in html


def test_public_market_reference_copy_is_consistent_across_html_and_api(client, sample_markets):
    market_id = sample_markets[0]["market_id"]
    pages = [
        client.get("/?lang=ja").text,
        client.get("/markets?lang=ja").text,
        client.get(f"/markets/{market_id}?lang=ja").text,
    ]
    for html in pages:
        assert "外部市場参考値" in html
        assert "Polymarket参考確率" not in visible_text(html)
        assert "AI予測として" not in visible_text(html)
        assert "リアルタイム確率" not in visible_text(html)

    detail = client.get(f"/api/markets/{market_id}").json()
    assert detail["reference_type"] == "external_market_reference"
    assert detail["source_provider"] == "Polymarket public market data"
    for forbidden in ("description", "resolution", "slug", "url", "image", "logo", "raw_payload"):
        assert forbidden not in detail


LIVE_MARKET_FIELDS = {
    "market_id",
    "probabilities",
    "volume_24hr",
    "liquidity",
    "best_bid",
    "best_ask",
    "last_trade_price",
    "realtime_spread",
    "updated_at",
    "live",
    "demo_participation_allowed",
}


def test_api_market_updates_returns_only_requested_lightweight_fields(client, sample_markets):
    market_ids = [sample_markets[1]["market_id"], sample_markets[0]["market_id"]]
    response = client.get("/api/markets/updates?ids=" + ",".join(market_ids))
    assert response.status_code == 200
    payload = response.json()
    assert [market["market_id"] for market in payload["markets"]] == market_ids
    assert all(set(market) == LIVE_MARKET_FIELDS for market in payload["markets"])
    assert all("token" not in key.lower() and "credential" not in key.lower() for market in payload["markets"] for key in market)


def test_api_market_updates_rejects_empty_and_more_than_fifty_ids(client):
    assert client.get("/api/markets/updates").status_code == 400
    assert client.get("/api/markets/updates?ids=,%20,%20").status_code == 400
    too_many = ",".join(f"market-{index}" for index in range(51))
    assert client.get("/api/markets/updates?ids=" + too_many).status_code == 400


def test_api_market_updates_ignores_unknown_ids(client, sample_markets):
    known_id = sample_markets[0]["market_id"]
    response = client.get(f"/api/markets/updates?ids=missing,{known_id}")
    assert response.status_code == 200
    assert [market["market_id"] for market in response.json()["markets"]] == [known_id]


def test_api_market_updates_never_triggers_external_refresh(client, monkeypatch, sample_markets):
    def fail_refresh(*args, **kwargs):
        raise AssertionError("lightweight endpoint must not refresh external market data")

    monkeypatch.setattr("app.main.ensure_fresh_markets", fail_refresh)
    market_id = sample_markets[0]["market_id"]
    assert client.get(f"/api/markets/updates?ids={market_id}").status_code == 200
    assert client.get(f"/api/markets/{market_id}/live").status_code == 200


def test_api_market_live_returns_lightweight_fields_and_404(client, sample_markets):
    response = client.get(f"/api/markets/{sample_markets[0]['market_id']}/live")
    assert response.status_code == 200
    assert set(response.json()) == LIVE_MARKET_FIELDS
    assert client.get("/api/markets/not-found/live").status_code == 404


def test_api_market_live_prefers_realtime_values(client, db_conn, sample_markets):
    market_id = sample_markets[0]["market_id"]
    insert_realtime_update(
        db_conn,
        {
            "market_id": market_id,
            "asset_id": "asset-yes",
            "event_type": "best_bid_ask",
            "best_bid": 0.41,
            "best_ask": 0.43,
            "last_trade_price": 0.42,
            "spread": 0.02,
            "raw_event_json": "{}",
            "event_timestamp": "2099-01-01T00:00:00+00:00",
        },
    )
    db_conn.commit()
    payload = client.get(f"/api/markets/{market_id}/live").json()
    assert payload["best_bid"] == 0.41
    assert payload["best_ask"] == 0.43
    assert payload["last_trade_price"] == 0.42
    assert payload["realtime_spread"] == 0.02
    assert payload["updated_at"] == "2099-01-01T00:00:00+00:00"


def test_api_realtime_status_renders_json(client):
    response = client.get("/api/realtime/status")
    assert response.status_code == 200
    payload = response.json()
    expected = {
        "ws_enabled",
        "ws_top_n",
        "ws_stale_seconds",
        "latest_update_at",
        "update_count",
        "live_market_update_count",
        "stale_market_update_count",
        "rest_only_count",
    }
    assert expected.issubset(payload.keys())
    assert payload["rest_only_count"] >= 1


@pytest.mark.parametrize("db_conn", ["empty_catalog"], indirect=True)
def test_api_markets_include_all_returns_hidden_markets(client, db_conn, sample_markets):
    closed = dict(sample_markets[0])
    closed["market_id"] = "route-closed-market"
    closed["closed"] = True
    replace_markets(db_conn, [sample_markets[0], closed])
    default_response = client.get("/api/markets").json()
    include_all_response = client.get(
        "/api/markets?include_all=true",
        headers={"x-demo-admin-token": "test-admin"},
    ).json()
    assert default_response["count"] == 1
    assert include_all_response["count"] == 2
    assert include_all_response["hidden_closed_count"] == 1


def test_strict_participant_mode_rejects_unknown_code(client, monkeypatch):
    import app.main as main

    monkeypatch.setattr(
        main,
        "settings",
        replace(
            main.settings,
            strict_participant_access=True,
            participant_codes="collab-1",
            participant_switch_enabled=True,
        ),
    )

    response = client.post("/demo-user", data={"demo_user": "unknown"})

    assert response.status_code == 403


def test_strict_participant_mode_accepts_configured_code_and_sets_cookie(client, monkeypatch):
    import app.main as main

    monkeypatch.setattr(
        main,
        "settings",
        replace(
            main.settings,
            strict_participant_access=True,
            participant_codes="collab-1",
            participant_switch_enabled=True,
        ),
    )

    response = client.post("/demo-user", data={"demo_user": "collab-1"})

    assert response.status_code == 303
    assert response.cookies.get("demo_user_id") == "collab-1"
    assert "httponly" in response.headers["set-cookie"].lower()


def test_non_strict_participant_override_remains_compatible(client):
    response = client.get("/api/demo/balance", headers={"x-demo-user": "ad-hoc-collab"})

    assert response.status_code == 200
    assert response.json()["user_id"] == "ad-hoc-collab"
    assert response.json()["balance"] == INITIAL_DEMO_POINTS


def test_post_demo_predict(client, sample_markets):
    response = client.post(
        "/api/demo/predict",
        json={"market_id": sample_markets[0]["market_id"], "outcome": "YES", "stake": 50},
    )
    assert response.status_code == 200
    assert response.json()["balance"] == INITIAL_DEMO_POINTS - 50
    assert response.json()["message"] == "デモ参加を記録しました。"
    assert response.json()["position"]["outcome"] == "YES"
    assert response.json()["position"]["estimated_return"] > 0
    assert response.json()["position"]["settlement_status"] == "pending"


def test_post_demo_predict_idempotency_payload_conflict_is_409_and_has_no_side_effects(client, db_conn, sample_markets):
    payload = {
        "market_id": sample_markets[0]["market_id"],
        "outcome": "YES",
        "stake": 50,
        "idempotency_key": "route-payload-conflict",
    }
    first = client.post("/api/demo/predict", json=payload)
    assert first.status_code == 200
    before = {
        "balance": get_balance(db_conn),
        "orders": db_conn.execute("select count(*) from simulated_orders").fetchone()[0],
        "positions": db_conn.execute("select count(*) from simulated_positions").fetchone()[0],
        "ledger": db_conn.execute("select count(*) from demo_point_ledger where entry_type = 'prediction'").fetchone()[0],
        "settlements": db_conn.execute("select count(*) from demo_settlements").fetchone()[0],
        "audit": verify_audit_chain(db_conn),
    }

    conflict = client.post("/api/demo/predict", json={**payload, "outcome": "NO"})

    assert conflict.status_code == 409
    assert conflict.json() == {"detail": "idempotency key payload conflict"}
    after = {
        "balance": get_balance(db_conn),
        "orders": db_conn.execute("select count(*) from simulated_orders").fetchone()[0],
        "positions": db_conn.execute("select count(*) from simulated_positions").fetchone()[0],
        "ledger": db_conn.execute("select count(*) from demo_point_ledger where entry_type = 'prediction'").fetchone()[0],
        "settlements": db_conn.execute("select count(*) from demo_settlements").fetchone()[0],
        "audit": verify_audit_chain(db_conn),
    }
    assert after == before


def test_post_demo_predict_replays_after_close_and_conflicts_remain_409(client, db_conn, sample_markets):
    payload = {
        "market_id": sample_markets[0]["market_id"],
        "outcome": "YES",
        "stake": 50,
        "idempotency_key": "route-replay-after-close",
    }
    first = client.post("/api/demo/predict", json=payload)
    assert first.status_code == 200
    db_conn.execute(
        "update demo_settlements set status = 'settled_win' where position_id = ?",
        (first.json()["position"]["id"],),
    )
    closed_market = dict(sample_markets[0], closed=True)
    store_markets(db_conn, [closed_market])
    db_conn.commit()  # Finish the fixture transaction before the next HTTP request.

    replay = client.post("/api/demo/predict", json={**payload, "stake": "50.0"})
    assert replay.status_code == 200
    assert replay.json()["idempotent_replay"] is True
    assert replay.json()["position"]["settlement_status"] == "settled_win"
    after_replay = {
        "balance": get_balance(db_conn),
        "orders": db_conn.execute("select count(*) from simulated_orders").fetchone()[0],
        "positions": db_conn.execute("select count(*) from simulated_positions").fetchone()[0],
        "ledger": db_conn.execute("select count(*) from demo_point_ledger where entry_type = 'prediction'").fetchone()[0],
        "settlements": db_conn.execute("select count(*) from demo_settlements").fetchone()[0],
        "audit": verify_audit_chain(db_conn),
    }

    conflict = client.post("/api/demo/predict", json={**payload, "outcome": "NO"})

    assert conflict.status_code == 409
    assert conflict.json() == {"detail": "idempotency key payload conflict"}
    assert {
        "balance": get_balance(db_conn),
        "orders": db_conn.execute("select count(*) from simulated_orders").fetchone()[0],
        "positions": db_conn.execute("select count(*) from simulated_positions").fetchone()[0],
        "ledger": db_conn.execute("select count(*) from demo_point_ledger where entry_type = 'prediction'").fetchone()[0],
        "settlements": db_conn.execute("select count(*) from demo_settlements").fetchone()[0],
        "audit": verify_audit_chain(db_conn),
    } == after_replay


def test_post_demo_predict_creates_pending_settlement(client, db_conn, sample_markets):
    response = client.post(
        "/api/demo/predict",
        json={"market_id": sample_markets[0]["market_id"], "outcome": "YES", "stake": 20},
    )
    position_id = response.json()["position"]["id"]
    settlement = get_settlement_by_position_id(db_conn, position_id)
    assert settlement is not None
    assert settlement["status"] == "pending"


def test_api_demo_results_returns_pending_result(client, sample_markets):
    client.post(
        "/api/demo/predict",
        json={"market_id": sample_markets[0]["market_id"], "outcome": "YES", "stake": 20},
    )
    response = client.get("/api/demo/results")
    assert response.status_code == 200
    payload = response.json()
    assert payload["pending_count"] == 1
    assert payload["settled_count"] == 0
    assert payload["results"][0]["status"] == "pending"
    assert payload["results"][0]["market_title"] == "Tokyo weekend rain forecast"


def test_api_demo_settle_returns_summary(client, db_conn, sample_markets):
    client.post(
        "/api/demo/predict",
        json={"market_id": sample_markets[0]["market_id"], "outcome": "YES", "stake": 20},
    )
    resolved = dict(sample_markets[0])
    resolved["closed"] = True
    resolved["active"] = False
    resolved["probabilities"] = {"YES": 1.0, "NO": 0.0}
    replace_markets(db_conn, [resolved])

    response = client.post("/api/demo/settle")

    assert response.status_code == 200
    payload = response.json()
    assert payload["checked_count"] == 1
    assert payload["settled_win_count"] == 1
    assert payload["settled_loss_count"] == 0
    assert payload["total_payout"] > 0
    assert "ws_candidate_count" in payload
    assert "ws_confirmed_count" in payload
    assert "ws_unconfirmed_count" in payload
    assert "ws_conflict_count" in payload
    assert "rest_only_settled_count" in payload


def test_api_demo_resolution_candidates_returns_summary(client, db_conn, sample_markets):
    insert_realtime_update(
        db_conn,
        {
            "market_id": sample_markets[0]["market_id"],
            "asset_id": "asset-yes",
            "event_type": "market_resolved",
            "winning_outcome": "YES",
            "raw_event_json": "{}",
        },
    )
    db_conn.commit()
    response = client.get("/api/demo/resolution-candidates", headers={"x-demo-admin-token": "test-admin"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["candidate_count"] == 1
    assert payload["markets_with_candidates_count"] == 1
    assert payload["candidates"][0]["winning_outcome"] == "YES"


def test_api_demo_results_includes_updated_status_after_settlement(client, db_conn, sample_markets):
    client.post(
        "/api/demo/predict",
        json={"market_id": sample_markets[0]["market_id"], "outcome": "NO", "stake": 20},
    )
    resolved = dict(sample_markets[0])
    resolved["closed"] = True
    resolved["active"] = False
    resolved["probabilities"] = {"YES": 1.0, "NO": 0.0}
    replace_markets(db_conn, [resolved])
    client.post("/api/demo/settle")

    payload = client.get("/api/demo/results").json()

    assert payload["results"][0]["status"] == "settled_loss"
    assert payload["results"][0]["status_label"] == "不的中"
    assert payload["results"][0]["rest_confirmation_label"] == "参考データ判定"
    assert payload["settled_count"] == 1


def test_debug_source_status_returns_expected_keys(client):
    response = client.get("/api/debug/source-status", headers={"x-demo-admin-token": "test-admin"})
    assert response.status_code == 200
    payload = response.json()
    expected = {
        "live_enabled",
        "configured_limit",
        "configured_poll_seconds",
        "auto_refresh_enabled",
        "configured_refresh_seconds",
        "database_path",
        "last_fetch_status",
        "last_fetch_error",
        "last_fetch_at",
        "last_fetch_url",
        "last_http_status",
        "raw_count",
        "normalized_count",
        "fallback_used",
        "market_count",
        "sample_market_count",
        "total_market_count",
        "displayable_market_count",
        "hidden_closed_count",
        "hidden_inactive_count",
        "hidden_expired_count",
        "hidden_no_liquidity_count",
        "hidden_resolved_probability_count",
        "latest_filter_run_at",
        "runtime_status_file_exists",
        "runtime_response_file_exists",
        "runtime_error_file_exists",
        "last_sync_attempt_at",
        "last_sync_success_at",
        "last_sync_status",
        "last_sync_error_code",
    }
    assert expected.issubset(payload.keys())


def test_dashboard_renders_status_metadata(client):
    response = client.get("/?lang=ja")
    assert response.status_code == 200
    html = response.text
    assert "市場データ" in html
    assert "表示中" in html
    assert "取得合計" in html
    assert "非表示" in html
    assert "マーケット一覧へ戻る" in html


def test_view_all_markets_link_targets_product_ui_not_api(client):
    html = client.get("/?lang=ja").text
    assert "全マーケットを見る" in html
    assert 'href="/markets?lang=ja"' in html
    assert ">全マーケットを見る</a>" in html
    assert 'href="/api/markets' not in visible_html(html)


def test_market_list_page_is_product_ui_not_raw_json(client):
    response = client.get("/?lang=ja")
    text = visible_text(response.text)
    assert response.headers["content-type"].startswith("text/html")
    assert "マーケット" in text
    assert "デモ参加" in text
    assert '"markets":' not in response.text
    assert '{"' not in visible_html(response.text)


def test_market_card_includes_predict_for_eligible_market(client):
    html = client.get("/?lang=ja").text
    assert "予想する" in html
    assert "デモ参加可" in html


def test_market_card_includes_block_reason_for_ineligible_when_rendered(client, db_conn, sample_markets):
    closed = dict(sample_markets[0])
    closed["market_id"] = "closed-card-market"
    closed["closed"] = True
    replace_markets(db_conn, [closed])
    html = client.get("/markets/closed-card-market?lang=ja").text
    assert "デモ参加対象外" in html
    assert "終了済み" in html
    assert "id=\"prediction-form\"" not in html


def test_market_detail_renders_demo_panel_for_eligible_market(client):
    html = client.get("/markets/sample-market-tokyo-rain").text
    assert "id=\"prediction-form\"" in html
    assert "デモ参加する" in html
    assert "現在のマイスコア" in html
    assert "Join demo" not in visible_text(html)
    assert "Demo participation" not in visible_text(html)


def test_market_detail_page_is_product_ui_not_raw_json(client):
    response = client.get("/markets/sample-market-tokyo-rain")
    assert response.headers["content-type"].startswith("text/html")
    assert "予想する" in visible_text(response.text)
    assert '"market_id":' not in response.text
    assert '{"' not in visible_html(response.text)


def test_demo_positions_page_renders_empty_state(client):
    html = client.get("/demo-positions").text
    assert "デモ参加はまだありません。" in html
    assert "マーケットへ" in html


def test_demo_positions_page_renders_positions(client, sample_markets):
    client.post(
        "/api/demo/predict",
        json={"market_id": sample_markets[0]["market_id"], "outcome": "YES", "stake": 25},
    )
    html = client.get("/demo-positions").text
    assert "Tokyo weekend rain forecast" in html
    assert "結果待ち" in html
    assert "simulated" not in html
    assert "予想履歴" in html


def test_wallet_ledger_consistency_after_vote(client, db_conn, sample_markets):
    market_id = sample_markets[0]["market_id"]
    response = client.post(
        "/api/demo/predict",
        json={"market_id": market_id, "outcome": "YES", "stake": 75},
    )

    assert response.status_code == 200
    assert response.json()["balance"] == INITIAL_DEMO_POINTS - 75
    ledger = list_ledger(db_conn)
    prediction_entries = [entry for entry in ledger if entry["entry_type"] == "prediction"]
    assert len(prediction_entries) == 1
    assert prediction_entries[0]["balance_before"] == INITIAL_DEMO_POINTS
    assert prediction_entries[0]["balance_after"] == INITIAL_DEMO_POINTS - 75
    wallet = client.get("/demo-wallet").text
    assert "デモ参加利用" in wallet
    assert "75.00" in wallet


def test_new_audit_events_receive_event_hash(db_conn):
    event = insert_audit_event(
        db_conn,
        event_type="test_event",
        user_id="participant-1",
        route="/test",
        after={"ok": True},
        note="test audit event",
    )

    assert event["event_hash"]
    assert event["previous_event_hash"] == ""
    assert event["integrity_payload_json"]


def test_verify_audit_chain_returns_verified_for_untampered_events(db_conn):
    insert_audit_event(db_conn, event_type="first", user_id="participant-1", after={"step": 1})
    insert_audit_event(db_conn, event_type="second", user_id="participant-1", after={"step": 2})

    result = verify_audit_chain(db_conn)

    assert result["integrity_status"] == "verified"
    assert result["checked_count"] == 2
    assert result["verified_count"] == 2
    assert result["broken_count"] == 0


def test_verify_audit_chain_returns_broken_after_audit_row_tamper(db_conn):
    event = insert_audit_event(db_conn, event_type="tamper_test", user_id="participant-1", after={"ok": True})
    db_conn.execute("update demo_audit_events set after_json = ? where id = ?", ('{"ok":false}', event["id"]))
    db_conn.commit()

    result = verify_audit_chain(db_conn)

    assert result["integrity_status"] == "broken"
    assert result["broken_count"] == 1
    assert result["first_broken_event_id"] == event["id"]


def test_admin_audit_integrity_rejects_unauthenticated_access(client):
    response = client.get("/api/admin/audit/integrity")

    assert response.status_code == 403


def test_admin_audit_integrity_returns_status_with_admin_token(client, db_conn):
    insert_audit_event(db_conn, event_type="integrity_api_test", user_id="participant-1")

    response = client.get("/api/admin/audit/integrity", headers={"x-demo-admin-token": "test-admin"})

    assert response.status_code == 200
    assert response.json()["integrity_status"] == "verified"


def test_ledger_reversal_creates_opposite_row_and_updates_balance(client, db_conn):
    original = client.post(
        "/api/demo/wallet/add-points",
        json={"amount": 125, "reason": "local demo adjustment"},
    ).json()["ledger_entry"]

    response = client.post(
        "/api/demo/ledger/reversal",
        json={"ledger_entry_id": original["id"], "reason": "entered for wrong participant"},
    )

    assert response.status_code == 200
    payload = response.json()
    reversal = payload["ledger_entry"]
    assert reversal["entry_type"] == "correction_reversal"
    assert reversal["amount"] == -original["amount"]
    assert reversal["reference_id"] == str(original["id"])
    assert payload["balance"] == INITIAL_DEMO_POINTS
    assert get_balance(db_conn) == INITIAL_DEMO_POINTS


def test_ledger_reversal_does_not_mutate_original_row(client, db_conn):
    original = client.post(
        "/api/demo/wallet/add-points",
        json={"amount": 75, "reason": "local demo adjustment"},
    ).json()["ledger_entry"]
    before = get_ledger_entry(db_conn, original["id"])

    client.post(
        "/api/demo/ledger/reversal",
        json={"ledger_entry_id": original["id"], "reason": "entered for wrong participant"},
    )

    assert get_ledger_entry(db_conn, original["id"]) == before


def test_ledger_reversal_idempotency_replay_does_not_double_apply(client, db_conn):
    original = client.post(
        "/api/demo/wallet/add-points",
        json={"amount": 50, "reason": "local demo adjustment"},
    ).json()["ledger_entry"]

    first = client.post(
        "/api/demo/ledger/reversal",
        json={"ledger_entry_id": original["id"], "reason": "duplicate form submit", "idempotency_key": "rev-1"},
    )
    second = client.post(
        "/api/demo/ledger/reversal",
        json={"ledger_entry_id": original["id"], "reason": "duplicate form submit", "idempotency_key": "rev-1"},
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["idempotent_replay"] is True
    assert second.json()["ledger_entry"]["id"] == first.json()["ledger_entry"]["id"]
    assert get_balance(db_conn) == INITIAL_DEMO_POINTS
    reversal_rows = [entry for entry in list_ledger(db_conn) if entry["entry_type"] == "correction_reversal"]
    assert len(reversal_rows) == 1


def test_reversing_reversal_entry_is_rejected(client):
    original = client.post(
        "/api/demo/wallet/add-points",
        json={"amount": 25, "reason": "local demo adjustment"},
    ).json()["ledger_entry"]
    reversal = client.post(
        "/api/demo/ledger/reversal",
        json={"ledger_entry_id": original["id"], "reason": "entered for wrong participant"},
    ).json()["ledger_entry"]

    response = client.post(
        "/api/demo/ledger/reversal",
        json={"ledger_entry_id": reversal["id"], "reason": "not allowed"},
    )

    assert response.status_code == 400


def test_demo_results_page_renders(client, sample_markets):
    client.post(
        "/api/demo/predict",
        json={"market_id": sample_markets[0]["market_id"], "outcome": "YES", "stake": 20},
    )
    response = client.get("/demo-results")
    assert response.status_code == 200
    html = response.text
    assert "結果確認" in html
    assert "結果を確認する" in html
    assert "結果待ち" in html
    assert "参加デモポイント" in html
    assert "確定理由" in html
    assert "参照元" in html
    assert "明確な結果をまだ確認できていません。" in html
    assert "<th>Market</th>" not in html
    assert "<th>Outcome</th>" not in html
    assert "pending" not in visible_html(html)
    assert "推定デモリターン" not in html


def test_ui_text_uses_required_words(client):
    dashboard = client.get("/").text
    detail = client.get("/markets/sample-market-tokyo-rain").text
    positions = client.get("/demo-positions").text
    combined = dashboard + detail + positions
    assert "予想する" in combined
    assert "デモ参加" in combined
    assert "デモ参加する" in combined
    assert "デモポイント" in combined
    assert "予想履歴" in combined
    assert "デモポジション" in combined
    assert "マイスコア" in combined


def test_app_ui_action_text_avoids_forbidden_labels(client):
    combined = client.get("/").text + client.get("/markets/sample-market-tokyo-rain").text
    assert "賭ける" not in combined
    assert "ベット" not in combined
    assert "Bet now" not in combined
    assert "place bet" not in combined
    assert ">buy<" not in combined
    assert ">sell<" not in combined


def test_rendered_ui_avoids_forbidden_demo_wallet_words(client):
    combined = visible_html(
            client.get("/?lang=ja").text
            + client.get("/markets/sample-market-tokyo-rain?lang=ja").text
            + client.get("/demo-wallet?lang=ja").text
            + client.get("/demo-positions?lang=ja").text
            + client.get("/demo-results?lang=ja").text
    )
    for term in [
        "賭ける",
        "ベット",
        "購入",
        "売却",
        "利益確定",
        "稼ぐ",
        "儲かる",
        "cashout",
        "buy",
        "sell",
        "profit",
        "earn money",
        "real money",
        "investment",
        "gambling",
        "cash out",
        "Bet now",
        "place bet",
    ]:
        assert term not in combined


def test_public_pages_do_not_link_directly_to_include_all_api(client):
    combined = (
        client.get("/?lang=ja").text
        + client.get("/markets/sample-market-tokyo-rain?lang=ja").text
        + client.get("/demo-wallet?lang=ja").text
        + client.get("/demo-positions?lang=ja").text
        + client.get("/demo-results?lang=ja").text
    )
    assert "/api/markets?include_all=true" not in combined


def test_public_pages_do_not_link_to_protected_audit_review(client):
    combined = (
        client.get("/?lang=ja").text
        + client.get("/markets/sample-market-tokyo-rain?lang=ja").text
        + client.get("/demo-wallet?lang=ja").text
        + client.get("/demo-positions?lang=ja").text
        + client.get("/demo-results?lang=ja").text
    )
    assert 'href="/admin/audit' not in combined
    assert 'href="/admin/audit.csv' not in combined


def test_public_pages_avoid_developer_realtime_and_finance_labels(client):
    raw_html = (
        client.get("/?lang=ja").text
        + client.get("/markets/sample-market-tokyo-rain?lang=ja").text
        + client.get("/demo-wallet?lang=ja").text
        + client.get("/demo-positions?lang=ja").text
        + client.get("/demo-results?lang=ja").text
    )
    combined = visible_html(raw_html)
    neutralized_market_terms = [
        "最良" + "買い" + "気配",
        "最良" + "売り" + "気配",
        "買い" + "気配",
        "売り" + "気配",
    ]
    for term in [
        "REST",
        "WebSocket",
        "stale",
        "fallback",
        "polling",
        "fresh" + "ness",
        "API state",
        "debug",
        "raw",
        "stream",
        "internal",
        "Near-real-time",
        "30秒ごと",
        "処理ID",
        "参照ID",
        "Stake",
        "payout",
        "<th>Market</th>",
        "<th>Outcome</th>",
        "推定デモリターン",
        "pending",
        "Demo Point Management",
        "デモポイント管理",
        *neutralized_market_terms,
    ]:
        assert term not in combined
    assert not re.search(r"(?<![A-Za-z0-9])WS(?![A-Za-z0-9])", visible_text(raw_html))


def test_refresh_copy_is_user_friendly_and_interval_hidden(client):
    html = client.get("/?lang=ja").text
    text = visible_text(html)
    assert "外部市場参考値" in text
    assert "更新済み" in text
    assert "最終更新" in text
    assert "表示中に静かに更新します" not in text
    assert "参考データの更新確認" not in text
    assert "リアルタイム状態" not in text
    assert "30秒" not in text
    assert "poll" not in text.lower()
    script = Path("app/static/app.js").read_text(encoding="utf-8")
    assert 'fetch("/api/markets")' not in script
    assert 'fetch("/api/markets?include_all=true")' not in script
    assert "pollVisibleMarketCards" in script


def test_live_refresh_intervals_are_data_only_and_not_visible_copy(client, sample_markets):
    index_html = client.get("/?lang=ja").text
    detail_html = client.get(f"/markets/{sample_markets[0]['market_id']}?lang=ja").text
    assert 'data-quick-refresh-seconds="5"' in index_html
    assert 'data-detail-refresh-seconds="3"' in index_html
    assert 'data-quick-refresh-seconds="5"' in detail_html
    assert 'data-detail-refresh-seconds="3"' in detail_html
    assert "5秒" not in visible_text(index_html + detail_html)
    assert "3秒" not in visible_text(index_html + detail_html)


def test_market_live_update_targets_are_rendered(client, sample_markets):
    index_html = client.get("/").text
    detail_html = client.get(f"/markets/{sample_markets[0]['market_id']}").text
    for attribute in [
        'data-live-probability=',
        'data-live-probability-bar=',
        'data-live-field="volume_24hr"',
        'data-live-field="liquidity"',
        'data-live-field="best_bid"',
        'data-live-field="best_ask"',
        'data-live-field="last_trade_price"',
        'data-live-field="updated_at"',
    ]:
        assert attribute in index_html
        assert attribute in detail_html


def test_live_update_script_uses_targeted_endpoints_and_failure_guards():
    script = Path("app/static/app.js").read_text(encoding="utf-8")
    assert 'fetch("/api/markets/updates?ids="' in script
    assert '+ "/live"' in script
    assert 'fetch("/api/markets")' not in script
    assert "applyLiveMarketUpdate" in script
    assert "document.hidden" in script
    assert "AbortController" in script
    assert "cardsInFlight" in script
    assert "detailInFlight" in script
    assert 'data_source_status' not in script
    assert 'realtime_status' not in script


def test_result_transparency_text_is_product_safe(client, sample_markets):
    client.post(
        "/api/demo/predict",
        json={"market_id": sample_markets[0]["market_id"], "outcome": "YES", "stake": 20},
    )
    html = client.get("/demo-results").text
    text = visible_text(html)
    assert "明確な結果が確認できる場合だけ、参考スコアへ反映します。" in text
    assert "settlement" not in text.lower()
    assert "payout" not in text.lower()


def test_commercial_acceptance_audit_document_exists():
    audit = Path("docs/commercial_product_acceptance_audit.md").read_text(encoding="utf-8")
    for phrase in [
        "route coverage",
        "Normal navigation lands on rendered product pages",
        "Japanese is the default core flow",
        "Protected audit review remains unlinked",
    ]:
        assert phrase in audit


def test_demo_wallet_page_shows_non_cashable_non_transferable_non_exchangeable_notice(client):
    html = client.get("/demo-wallet").text
    assert "マイスコア" in html
    assert "非換金" in html
    assert "換金" in html
    assert "譲渡" in html
    assert "商品・ギフト券・Pay・株引換券・暗号資産" in html
    assert "交換はできません" in html


def test_last_updated_rendering_is_not_raw_iso(client):
    html = client.get("/?lang=ja").text
    assert "T" not in html.split('id="latest-update">', 1)[1].split("</strong>", 1)[0]
    assert "+00:00" not in html
    assert "最終更新" in html


def test_market_cards_hide_internal_transport_status(client):
    html = client.get("/?lang=ja").text
    text = visible_text(html)
    assert "デモ参加可" in text
    assert "外部市場参考値は、実際の発生確率や当サービス独自のAI予測ではありません" in text
    for phrase in [
        "外部予測市場の公開参考データ",
        "RESTのみ",
        "WebSocket更新中",
        "WebSocket最終更新",
        "リアルタイム状態",
    ]:
        assert phrase not in text


@pytest.mark.parametrize("mode", ["default", "production", "live"])
def test_v2_write_boundary_denies_all_routes_without_business_changes(client, db_conn, sample_markets, monkeypatch, mode):
    import app.main as main

    _authenticate_formal_participant(client, db_conn, "participant-1")
    payload = _prepare_v2_buy_reserve(db_conn, sample_markets)
    if mode != "default":
        monkeypatch.setattr(main, "settings", replace(main.settings, v2_clob_admission_enabled=True, **{mode: True}))
    tables = ["point_supply_state", "point_supply_events", "point_accounts", "point_allocation_events",
              "collateral_markets", "market_reserves", "outcome_positions", "collateral_ledger_entries",
              "order_collateral_reservations", "order_collateral_events", "order_collateral_ledger_entries",
              "demo_audit_events"]
    tables += [row[0] for row in db_conn.execute("select name from sqlite_master where type='table' and name like '%balance_history%'")]
    def snapshot():
        return {table: [tuple(row) for row in db_conn.execute(f'SELECT * FROM "{table}"')] for table in tables}
    before = snapshot()
    cases = [
        ("/api/admin/v2/point-allocations", {"participant_id": "participant-1", "amount_micro": 1, "idempotency_key": "denied"}, {"x-demo-admin-token": "test-admin"}),
        ("/api/v2/order-collateral/reservations", payload, {}),
        ("/api/v2/order-collateral/reservations/1/cancel", {"idempotency_key": "denied-cancel"}, {}),
        ("/api/admin/v2/order-collateral/reservations/1/reject", {"idempotency_key": "denied-reject"}, {"x-demo-admin-token": "test-admin"}),
    ]
    for path, body, headers in cases:
        response = client.post(path, json=body, headers=headers)
        assert response.status_code == 503
        assert response.json() == {"detail": "v2_unavailable"}
    assert snapshot() == before


def test_v2_write_boundary_preserves_security_before_denial(client, db_conn, sample_markets):
    payload = _prepare_v2_buy_reserve(db_conn, sample_markets)
    assert client.post("/api/v2/order-collateral/reservations", json=payload).status_code == 401
    _authenticate_formal_participant(client, db_conn, "participant-1")
    assert client.post("/api/v2/order-collateral/reservations", json=payload, auto_security=False).status_code == 403
    allocation = {"participant_id": "participant-1", "amount_micro": 1, "idempotency_key": "denied"}
    assert client.post("/api/admin/v2/point-allocations", json=allocation, auto_security=False).status_code == 403
    assert client.post("/api/admin/v2/point-allocations", json=allocation, headers={"x-demo-admin-token": "wrong"}).status_code == 403
    assert client.post("/api/admin/v2/order-collateral/reservations/1/reject", json={"idempotency_key": "denied"}, headers={"x-demo-admin-token": "wrong"}).status_code == 403


def test_all_v2_post_routes_have_admission_boundary():
    import inspect
    import app.main as main

    routes = [route for route in main.app.routes if "POST" in getattr(route, "methods", set()) and (route.path.startswith("/api/v2/") or route.path.startswith("/api/admin/v2/"))]
    assert len(routes) == 4
    for route in routes:
        assert "_v2_write_unavailable" in inspect.getsource(route.endpoint)


@pytest.mark.usefixtures("allow_v2_writes")
@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_v2_reservation_replay_conflict_and_request_id(client, db_conn, sample_markets, side):
    from app.collateral_ledger import split_complete_sets

    _authenticate_formal_participant(client, db_conn, "participant-1")
    payload = _prepare_v2_buy_reserve(db_conn, sample_markets)
    if side == "SELL":
        account_id = db_conn.execute("select account_id from point_accounts where owner_type='participant' and owner_id='participant-1'").fetchone()[0]
        split_complete_sets(db_conn, account_id=account_id, market_id=payload["market_id"], quantity=1, idempotency_key="split")
    payload["side"] = side
    headers = {"X-Request-ID": "v2-reserve-request"}
    first = client.post("/api/v2/order-collateral/reservations", json=payload, headers=headers)
    replay = client.post("/api/v2/order-collateral/reservations", json=payload)
    conflict = client.post("/api/v2/order-collateral/reservations", json={**payload, "limit_price_micro": 2000})
    assert first.status_code == replay.status_code == 200
    assert first.json()["idempotent_replay"] is False
    assert replay.json()["idempotent_replay"] is True
    assert conflict.status_code == 409
    reservation_id = first.json()["reservation_id"]
    assert db_conn.execute("select request_id from order_collateral_events where reservation_id=? and event_type='reserve'", (reservation_id,)).fetchone()[0] == headers["X-Request-ID"]
    assert db_conn.execute("select request_id from order_collateral_ledger_entries where reservation_id=? limit 1", (reservation_id,)).fetchone()[0] == headers["X-Request-ID"]
    assert db_conn.execute("select request_id from demo_audit_events where event_type='v2_order_collateral_reserved' and reference_id=?", (str(reservation_id),)).fetchone()[0] == headers["X-Request-ID"]


def test_v2_denial_preserves_installed_balance_history(client, db_conn, sample_markets):
    import app.main as main
    from app.v2_balance_history import install_checkpoint
    from app.v2_clob_migration import IsolatedMigrationFixture, migrate_fixture

    _authenticate_formal_participant(client, db_conn, "participant-1")
    payload = _prepare_v2_buy_reserve(db_conn, sample_markets)
    with IsolatedMigrationFixture() as fixture:
        db_conn.backup(fixture.conn)
        migrate_fixture(fixture)
        conn = fixture.conn
        conn.execute("BEGIN")
        install_checkpoint(conn)
        conn.commit()
        async def override_conn():
            return conn
        main.app.dependency_overrides[main.get_conn] = override_conn
        tables = [row[0] for row in conn.execute("select name from sqlite_master where type='table' and name like 'balance_history_%'")]
        assert tables
        before = {table: [tuple(row) for row in conn.execute(f'SELECT * FROM "{table}"')] for table in tables}
        paths = [
            ("/api/admin/v2/point-allocations", {"participant_id": "participant-1", "amount_micro": 1, "idempotency_key": "history-denied"}, {"x-demo-admin-token": "test-admin"}),
            ("/api/v2/order-collateral/reservations", payload, {}),
            ("/api/v2/order-collateral/reservations/1/cancel", {"idempotency_key": "history-cancel"}, {}),
            ("/api/admin/v2/order-collateral/reservations/1/reject", {"idempotency_key": "history-reject"}, {"x-demo-admin-token": "test-admin"}),
        ]
        for path, body, headers in paths:
            response = client.post(path, json=body, headers=headers)
            assert response.status_code == 503 and response.json() == {"detail": "v2_unavailable"}
        assert before == {table: [tuple(row) for row in conn.execute(f'SELECT * FROM "{table}"')] for table in tables}
