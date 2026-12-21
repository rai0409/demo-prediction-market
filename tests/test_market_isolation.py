"""T05: the external cache cannot own a market solely by knowing its ID."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import json
import sqlite3

import pytest

from app import realtime
from app.collateral_ledger import (
    POINT_SCALE, bootstrap_v2_point_supply, create_collateral_market, split_complete_sets,
)
from app.config import Settings
from app.database_backup import create_backup, restore_backup
from app.demo_points import create_demo_prediction
from app.polymarket_gamma import FetchResult
from app.polymarket_sync import sync_polymarket_markets
from app.polymarket_ws import apply_ws_events_to_storage
from app.storage import (
    connect, get_market, init_db, list_markets, list_snapshots, replace_markets,
    store_markets, verify_audit_chain,
)


def settings(path=":memory:"):
    return Settings(live=True, poll_seconds=30, limit=50, db_path=str(path))


def feed(rows, *, ok=True):
    return FetchResult(ok, "live" if rows else "live_empty", None, len(rows), len(rows),
                       rows, "2026-12-01T00:00:00+00:00", "mock://markets")


def external(base, key="feed", **changes):
    return dict(base, source="polymarket", market_id=key, external_market_id=key,
                data_source_status="live", **changes)


def dump(conn):
    return tuple(conn.iterdump())


@pytest.fixture
def owned(db_conn, sample_markets):
    market = dict(sample_markets[0], market_id="own", source="owned", question="Independent?")
    market.pop("external_market_id")
    store_markets(db_conn, [market])
    return market


def test_refresh_retains_owned_and_omitted_external(db_conn, owned):
    older = external(owned, "old")
    store_markets(db_conn, [older])
    replace_markets(db_conn, [external(owned)])
    assert get_market(db_conn, "own") == owned
    assert get_market(db_conn, "old") == older


@pytest.mark.parametrize("writer", ["store", "replace", "sync"])
@pytest.mark.parametrize("source", ["owned", None])
def test_collision_protects_existing_row_and_history(db_conn, owned, writer, source):
    if source is None:
        owned.pop("source")
        db_conn.execute("update markets set payload=? where market_id='own'", (json.dumps(owned),))
        db_conn.commit()
    snapshots = list_snapshots(db_conn, "own")
    rows = [external(owned, "own", question="Overwrite?")]
    if writer == "sync":
        summary = sync_polymarket_markets(db_conn, settings(), fetcher=lambda **_: feed(rows))
    else:
        (store_markets if writer == "store" else replace_markets)(db_conn, rows)
    assert get_market(db_conn, "own") == owned
    assert list_snapshots(db_conn, "own") == snapshots
    if writer == "sync":
        assert summary["error_counts"] == {"market_id_conflict": 1}
        assert summary["last_sync_success_at"] is None


def test_invalid_second_row_even_after_caller_rollback(db_conn, owned):
    before = dump(db_conn)
    with pytest.raises((KeyError, ValueError)):
        replace_markets(db_conn, [external(owned), {"market_id": "broken"}])
    db_conn.rollback()
    assert dump(db_conn) == before


def test_empty_response_is_a_noop(db_conn, owned):
    before = dump(db_conn)
    replace_markets(db_conn, [])
    assert dump(db_conn) == before


def test_asset_references_survive_refresh(db_conn, owned):
    create_demo_prediction(db_conn, market_id="own", outcome="YES", stake=10)
    treasury = bootstrap_v2_point_supply(db_conn, amount_micro=5 * POINT_SCALE, idempotency_key="init")
    create_collateral_market(db_conn, market_id="own")
    split_complete_sets(db_conn, account_id=treasury["destination_account_id"], market_id="own",
                        quantity=2, idempotency_key="split")
    tables = ("demo_users", "simulated_orders", "simulated_positions", "demo_settlements",
              "demo_point_ledger", "demo_audit_events", "point_accounts", "market_reserves",
              "outcome_positions", "collateral_markets")

    def assets():
        return {t: db_conn.execute(f"select * from {t}").fetchall() for t in tables}

    before = assets()
    replace_markets(db_conn, [external(owned)])
    assert assets() == before
    for table in ("simulated_orders", "simulated_positions", "outcome_positions", "demo_settlements"):
        assert db_conn.execute(f"select count(*) from {table} join markets using(market_id)").fetchone()[0] > 0
    assert verify_audit_chain(db_conn)["integrity_status"] == "verified"


@pytest.mark.parametrize("ok", [False, True])
def test_failed_or_empty_live_keeps_catalog_in_response_and_db(db_conn, owned, monkeypatch, ok):
    saved = external(owned)
    store_markets(db_conn, [saved])
    monkeypatch.setattr(realtime, "fetch_live_markets", lambda **_: feed([], ok=ok))
    monkeypatch.setattr(realtime, "write_status_file", lambda *a, **kw: None)
    result = realtime.refresh_markets_with_result(db_conn, settings())
    assert get_market(db_conn, "own") == owned
    assert get_market(db_conn, "feed") == saved
    assert saved in result["markets"] and owned in result["markets"]
    assert result["fallback_used"]


def test_duplicate_retry_change_and_late_response(db_conn, owned):
    first = external(owned, fetched_at="2026-10-01T00:00:00Z")
    changed = dict(first, question="Changed?", fetched_at="2026-10-02T00:00:00Z")
    replace_markets(db_conn, [first, first])
    replace_markets(db_conn, [first])
    assert len(list_snapshots(db_conn, "feed")) == 1
    replace_markets(db_conn, [changed])
    replace_markets(db_conn, [first])
    assert get_market(db_conn, "feed") == changed
    assert [r["market"] for r in list_snapshots(db_conn, "feed")] == [changed, first]
    before = dump(db_conn)
    with pytest.raises(ValueError, match="duplicate"):
        replace_markets(db_conn, [first, changed])
    assert dump(db_conn) == before


@pytest.mark.parametrize("table", ["market_snapshots", "fetch_runs", "market_sync_runs"])
def test_database_failure_rolls_back_batch_and_retry(db_conn, owned, table):
    rows = [external(owned, "a"), external(owned, "b")]
    condition = "when new.market_id='b'" if table == "market_snapshots" else ""
    db_conn.execute(f"""create trigger stop_write before insert on {table} {condition}
                       begin select raise(abort,'injected'); end""")
    before = dump(db_conn)
    if table == "market_sync_runs":
        result = sync_polymarket_markets(db_conn, settings(), fetcher=lambda **_: feed(rows))
        assert result["status"] == "storage_error" and result["inserted"] == 0
    else:
        with pytest.raises(sqlite3.IntegrityError, match="injected"):
            replace_markets(db_conn, rows)
    assert not db_conn.in_transaction
    assert dump(db_conn) == before
    db_conn.execute("drop trigger stop_write")
    for _ in range(2):
        result = sync_polymarket_markets(db_conn, settings(), fetcher=lambda **_: feed(rows))
        assert result["status"] == "success"
    assert result["unchanged"] == 2
    assert all(len(list_snapshots(db_conn, key)) == 1 for key in ("a", "b"))


def test_outer_transaction_remains_under_caller_control(db_conn, owned):
    before = dump(db_conn)
    db_conn.execute("begin immediate")
    replace_markets(db_conn, [external(owned)])
    assert db_conn.in_transaction
    assert get_market(db_conn, "feed")
    db_conn.rollback()
    assert dump(db_conn) == before


def test_source_validation_collision_and_dry_run(db_conn, owned):
    rows = [external(owned, "own"), external(owned), owned, {"market_id": "incomplete"}]
    before = dump(db_conn)
    for dry_run in (True, False):
        summary = sync_polymarket_markets(db_conn, settings(), fetcher=lambda **_: feed(rows), dry_run=dry_run)
        assert summary["inserted"] == 1 and summary["failed"] == 3
        assert summary["error_counts"] == {"market_id_conflict": 1, "invalid_record": 2}
        if dry_run:
            assert dump(db_conn) == before
    assert get_market(db_conn, "own") == owned
    assert get_market(db_conn, "feed") == rows[1]


def test_sample_and_external_cannot_replace_each_other(db_conn, sample_markets):
    sample = sample_markets[0]
    other = external(sample, sample["market_id"])
    assert replace_markets(db_conn, [other]) == [sample["market_id"]]
    assert get_market(db_conn, sample["market_id"]) == sample
    fresh = external(sample)
    store_markets(db_conn, [fresh])
    assert replace_markets(db_conn, [dict(sample, market_id="feed")]) == ["feed"]
    assert get_market(db_conn, "feed") == fresh


def test_auto_refresh_returns_full_committed_catalog(db_conn, owned, monkeypatch):
    from dataclasses import replace
    current = external(owned)
    monkeypatch.setattr(realtime, "fetch_live_markets", lambda **_: feed([current]))
    db_conn.execute("update fetch_runs set fetched_at='2000-01-01T00:00:00Z'")
    db_conn.commit()
    result = realtime.ensure_fresh_markets(db_conn, replace(settings(), auto_refresh=True))
    assert owned in result and current in result
    assert result == list_markets(db_conn) == realtime.ensure_markets(db_conn, settings())


def test_fallback_seeds_empty_database_only(tmp_path, sample_markets, monkeypatch):
    conn = connect(str(tmp_path / "sample.sqlite"))
    try:
        init_db(conn)
        monkeypatch.setattr(realtime, "fetch_live_markets", lambda **_: feed([], ok=False))
        monkeypatch.setattr(realtime, "write_status_file", lambda *a, **kw: None)
        rows = realtime.ensure_markets(conn, settings())
        assert rows and all(m["source"] == "sample" for m in rows)
        before = dump(conn)
        assert realtime.ensure_markets(conn, settings()) == rows
        assert dump(conn) == before
    finally:
        conn.close()


def test_ws_cannot_assign_market_by_colliding_id(db_conn, owned):
    candidate = external(owned, "own", clob_token_ids=["foo"])
    event = dict(asset_id="foo", event_type="market_resolved", raw_event_json="{}")
    before = dump(db_conn)
    assert apply_ws_events_to_storage(db_conn, [candidate], [event]) == 0
    assert dump(db_conn) == before


def test_concurrent_refresh_reader_and_one_shot(tmp_path, sample_markets):
    path = tmp_path / "race.sqlite"
    reader = connect(str(path))
    init_db(reader)
    base = sample_markets[0]
    rows = [external(base, k) for k in ("a", "b")]
    store_markets(reader, rows)
    changes = [dict(m, question="Updated?") for m in rows]
    halfway, resume, attempted = Event(), Event(), Event()

    def pause():
        halfway.set()
        return int(resume.wait(5))

    def refresh():
        conn = connect(str(path))
        try:
            conn.create_function("pause", 0, pause)
            conn.execute("""create temp trigger pause_batch after update on markets
                            when new.market_id='a' begin select pause(); end""")
            replace_markets(conn, changes)
        finally:
            conn.close()

    def sync():
        conn = connect(str(path))
        try:
            conn.set_trace_callback(lambda sql: attempted.set() if sql.lower() == "begin immediate" else None)
            return sync_polymarket_markets(conn, settings(path), fetcher=lambda **_: feed(changes))
        finally:
            conn.close()

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            writer = executor.submit(refresh)
            try:
                assert halfway.wait(5)
                second = executor.submit(sync)
                assert attempted.wait(5)
                assert sorted(list_markets(reader), key=lambda m: m["market_id"]) == rows
                assert not second.done()
            finally:
                resume.set()
            writer.result(timeout=5)
            assert second.result(timeout=5)["unchanged"] == 2
        assert sorted(list_markets(reader), key=lambda m: m["market_id"]) == changes
        assert all(len(list_snapshots(reader, k)) == 2 for k in ("a", "b"))
    finally:
        reader.close()


def test_reopen_and_restore_preserves_legacy_and_snapshots(tmp_path, owned):
    src, backup, out = (tmp_path / name for name in ("db.sqlite", "copy.bak", "restored.sqlite"))
    conn = connect(str(src))
    try:
        init_db(conn)
        old = {k: v for k, v in owned.items() if k != "source"}
        store_markets(conn, [old])
        init_db(conn)
        replace_markets(conn, [external(owned, "own"), external(owned)])
        before = dump(conn)
        init_db(conn)
        assert dump(conn) == before
    finally:
        conn.close()
    create_backup(src, backup)
    restore_backup(backup, out, production_db=src)
    conn = connect(str(out))
    try:
        assert dump(conn) == before
        assert get_market(conn, "own") == old
        assert conn.execute("pragma user_version").fetchone()[0] == 1
        assert conn.execute("pragma integrity_check").fetchone()[0] == "ok"
        assert not conn.execute("pragma foreign_key_check").fetchall()
    finally:
        conn.close()


def test_v2_fixture_preserves_owned_market(owned):
    from app.v2_clob_migration import IsolatedMigrationFixture, migrate_fixture
    from app.v2_clob_schema import validate_v2_schema

    with IsolatedMigrationFixture() as fixture:
        conn = fixture.conn
        store_markets(conn, [owned])
        migrate_fixture(fixture)
        replace_markets(conn, [external(owned, "own"), external(owned)])
        validate_v2_schema(conn)
        assert get_market(conn, "own") == owned and get_market(conn, "feed")
        assert conn.execute("pragma integrity_check").fetchone()[0] == "ok"
        assert not conn.execute("pragma foreign_key_check").fetchall()


def test_t02_rekeyed_sample_is_not_an_import_target(db_conn, sample_markets):
    # T02 changed the ID of a sample but retained the original external_market_id.
    local = dict(sample_markets[0], market_id="local-t02")
    store_markets(db_conn, [local])
    replace_markets(db_conn, [sample_markets[1]])
    assert get_market(db_conn, "local-t02") == local
    store_markets(db_conn, [dict(local, question="collision")])
    assert get_market(db_conn, "local-t02") == local
    assert len(list_snapshots(db_conn, "local-t02")) == 1


def test_external_record_cannot_rebind_dangling_orders(db_conn, owned):
    create_demo_prediction(db_conn, market_id="own", outcome="YES", stake=10)
    # Simulate a legacy database left by the old delete/commit path.
    db_conn.execute("delete from markets where market_id='own'")
    db_conn.commit()
    assert replace_markets(db_conn, [external(owned, "own")]) == ["own"]
    assert get_market(db_conn, "own") is None
    assert list_snapshots(db_conn, "own")[0]["market"] == owned


@pytest.mark.parametrize("change", [
    {"fetched_at": "bad"}, {"active": "yes"}, {"probabilities": {"YES": 0.5}},
    {"probabilities": {"YES": float("nan"), "NO": 0.4}}, {"external_market_id": "alias"},
])
def test_malformed_live_batch_is_not_partially_imported(db_conn, owned, change):
    before = dump(db_conn)
    with pytest.raises(ValueError):
        replace_markets(db_conn, [external(owned), dict(external(owned, "bad"), **change)])
    assert dump(db_conn) == before


def test_conflicting_duplicate_sync_is_not_order_dependent(db_conn, owned):
    a, b = external(owned), external(owned, question="Disagree?")
    for rows in ([a, b], [b, a]):
        summary = sync_polymarket_markets(db_conn, settings(), fetcher=lambda **_: feed(rows))
        assert summary["last_sync_success_at"] is None
        assert summary["failed"] == 2
        assert not get_market(db_conn, "feed")


def test_late_change_after_unchanged_observation(db_conn, owned):
    first = external(owned, fetched_at="2026-10-01T00:00:00Z")
    store_markets(db_conn, [first])
    store_markets(db_conn, [dict(first, fetched_at="2026-10-03T00:00:00Z")])
    replace_markets(db_conn, [dict(first, fetched_at="2026-10-02T00:00:00Z", closed=True)])
    assert get_market(db_conn, "feed") == first
    assert len(list_snapshots(db_conn, "feed")) == 1
