"""Offline cutover tests. No existing application database or live feeds."""
import asyncio
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from app import collateral_ledger as ledger, database_backup, storage, v6_migration as migration
from app.config import Settings
from app.demo_points import create_demo_prediction
from app.demo_wallet import wallet_snapshot
from app.v2_three_mode_reconciliation_v6 import verify_v6_balances_checkpoint, verify_v6_reconciliation
from app.v2_three_mode_schema_v6 import validate_v6_schema
from app.v6_opening import MigrationError


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def paths(tmp_path):
    paths = tuple(tmp_path / name for name in ("v1.sqlite", "v6.sqlite", "prior.sqlite"))
    with closing(storage.connect(str(paths[0]))) as conn:
        storage.init_db(conn)
    return paths


def seed(conn, sample_markets):
    market = dict(sample_markets[0], market_id="own", source="owned", question="Local?")
    market.pop("external_market_id", None)
    external = dict(market, market_id="ext", source="polymarket", external_market_id="ext",
                    data_source_status="live")
    storage.store_markets(conn, [market, external])
    storage.ensure_demo_user(conn, "second")
    create_demo_prediction(conn, market_id="own", outcome="YES", stake=10)
    ledger.bootstrap_v2_point_supply(conn, amount_micro=200000, idempotency_key="issue")
    for user in (storage.DEMO_USER_ID, "second"):
        result = ledger.allocate_v2_points_to_participant(
            conn, participant_id=user, amount_micro=90000, idempotency_key="allocation-" + user)
    aid = result["destination_account_id"]
    ledger.create_collateral_market(conn, market_id="own")
    ledger.split_complete_sets(conn, account_id=aid, market_id="own", quantity=4, idempotency_key="split")
    ledger.merge_complete_sets(conn, account_id=aid, market_id="own", quantity=1, idempotency_key="merge")
    for key, side in enumerate(("BUY", "SELL", "BUY", "SELL")):
        order = ledger.reserve_v2_order_collateral(
            conn, participant_id="second", market_id="own", side=side, outcome="YES", quantity=1,
            limit_price_micro=4000, idempotency_key=f"reserve-{key}")
        if key == 0:
            ledger.cancel_v2_order_collateral(conn, participant_id="second", reservation_id=order["reservation_id"],
                                              idempotency_key="cancel")
        if key == 1:
            ledger.reject_v2_order_collateral(conn, reservation_id=order["reservation_id"], idempotency_key="reject")
    conn.execute("UPDATE sqlite_sequence SET seq=1234 WHERE name='order_collateral_reservations'")
    conn.commit()


@pytest.fixture
def assets(paths, sample_markets):
    with closing(storage.connect(str(paths[0]))) as conn:
        seed(conn, sample_markets)
    return paths


def test_cli_dry_run_and_empty_db(paths):
    source, target, snapshot = paths
    original = digest(source)
    command = [sys.executable, "-m", "scripts.migrate_v6", str(source)]
    report = json.loads(subprocess.check_output(command))
    assert report["status"] == "eligible" and report["balances"]["issued_micro"] == 0
    assert not target.exists() and not snapshot.exists()
    published = json.loads(subprocess.check_output(command + ["--output", str(target), "--backup", str(snapshot)]))
    assert published["status"] == "migrated" and digest(source) == original
    with closing(storage.connect(str(target))) as conn:
        assert verify_v6_reconciliation(conn)["supported_reconciliation_status"] == "verified"
        with pytest.raises(RuntimeError, match="unsupported schema version"):
            storage.init_db(conn)


def test_funded_zero_share_opening(paths):
    with closing(storage.connect(str(paths[0]))) as conn:
        ledger.bootstrap_v2_point_supply(conn, amount_micro=100000, idempotency_key="issue")
        ledger.allocate_v2_points_to_participant(conn, participant_id=storage.DEMO_USER_ID,
                                                  amount_micro=40000, idempotency_key="allocation")
    migration.migrate(*paths)
    with closing(storage.connect(str(paths[1]))) as conn:
        assert verify_v6_reconciliation(conn)["supported_reconciliation_status"] == "verified"


def test_preserve_every_legacy_record_and_sequence(assets):
    source, target, snapshot = assets
    with closing(sqlite3.connect(source)) as wal:
        assert wal.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    original = digest(source)
    dry = migration.inspect_database(source)
    result = migration.migrate(*assets)
    assert result["status"] == "migrated" and result["legacy_sha256"] == dry["legacy_sha256"]
    assert result["balances"]["issued_micro"] == 200000
    assert result["balances"]["reserve_micro"] == 30000
    assert result["balances"]["account_micro"] == 170000
    sealed = digest(target), digest(snapshot)
    assert migration.migrate(*assets)["status"] == "already_migrated"
    assert migration.inspect_database(target)["legacy_sha256"] == result["legacy_sha256"]
    assert digest(source) == original and (digest(target), digest(snapshot)) == sealed
    with closing(sqlite3.connect(snapshot)) as standalone:
        assert standalone.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    for suffix in ("-shm", "-wal"):
        assert not Path(str(snapshot) + suffix).exists()
    with closing(storage.connect(str(source))) as a, closing(storage.connect(str(target))) as b:
        validate_v6_schema(b)
        assert verify_v6_balances_checkpoint(b)["stage_a_status"] == "verified"
        assert storage.verify_audit_chain(b) == storage.verify_audit_chain(a)
        for name, in a.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            cols = ",".join(r[1] for r in a.execute(f"PRAGMA table_info({name})"))
            query = f"SELECT {cols} FROM {name} ORDER BY rowid"
            assert list(map(tuple, a.execute(query))) == list(map(tuple, b.execute(query))), name
        assert b.execute("SELECT count(*) FROM v2_orders").fetchone()[0] == 0
        assert b.execute("SELECT count(*) FROM v4_history_event").fetchone()[0] == 0
        assert b.execute("SELECT sum(locked_micro) FROM point_accounts").fetchone()[0] == 4000
        assert b.execute("SELECT sum(locked_shares) FROM outcome_positions").fetchone()[0] == 1
        assert list(map(tuple, b.execute("""SELECT contract_version,remaining_collateral,released_collateral
            FROM order_collateral_reservations ORDER BY id"""))) == [
            (1, 0, 4000), (1, 0, 1), (1, 4000, 0), (1, 1, 0)]
        assert [storage.get_market(b, k)["source"] for k in ("own", "ext")] == ["owned", "polymarket"]
        assert wallet_snapshot(a) == wallet_snapshot(b)


def test_restore_both_versions_and_start_v1(assets, tmp_path, monkeypatch):
    from app import main
    source, target, prior = assets
    password = os.urandom(18).hex()
    with closing(storage.connect(str(source))) as conn:
        storage.create_user_account(conn, email="fixture@example.org", password=password, participant_id="second")
        conn.commit()
    report = migration.migrate(*assets)
    post = tmp_path / "post.sqlite"
    database_backup.create_backup(target, post)
    for version, snapshot in ((1, prior), (6, post)):
        restored = tmp_path / f"restored-{version}.sqlite"
        database_backup.restore_backup(snapshot, restored, production_db=source)
        assert migration.inspect_database(restored)["legacy_sha256"] == report["legacy_sha256"]
        with closing(storage.connect(str(restored))) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert conn.execute("PRAGMA user_version").fetchone()[0] == version
            assert storage.verify_audit_chain(conn)["integrity_status"] == "verified"
            assert storage.verify_user_credentials(conn, email="fixture@example.org", password=password)
            if version == 1:
                monkeypatch.setattr(main, "settings", Settings(False, 30, 10, str(restored)))
                async def startup():
                    async with main.lifespan(main.app):
                        assert storage.get_market(conn, "own")["source"] == "owned"
                asyncio.run(startup())
                ledger.cancel_v2_order_collateral(conn, participant_id="second", reservation_id=3,
                                                  idempotency_key="restored-cancel")
                assert ledger.verify_collateral_invariants(conn)["integrity_status"] == "verified"


@pytest.mark.parametrize("sql", [
    "PRAGMA user_version=2",
    "PRAGMA user_version=6",
    "DROP TABLE market_snapshots",
    "ALTER TABLE markets ADD COLUMN surprise TEXT",
    "CREATE TRIGGER unexpected AFTER INSERT ON markets BEGIN SELECT 1; END",
    "DELETE FROM demo_users WHERE user_id='second'",
    "UPDATE demo_users SET balance=balance+1",
    "UPDATE point_accounts SET available_micro=available_micro+1",
    "UPDATE point_accounts SET locked_micro=0",
    "UPDATE outcome_positions SET available_shares=0",
    "UPDATE market_reserves SET reserve_micro=0",
    "UPDATE demo_audit_events SET event_hash='bad' WHERE id=1",
    "UPDATE point_allocation_events SET payload_hash='bad'",
    "UPDATE sqlite_sequence SET seq=0 WHERE name='order_collateral_reservations'",
    "INSERT INTO demo_point_ledger(user_id,amount,balance_after,entry_type,note) "
    "SELECT user_id,amount,balance_after,entry_type,note FROM demo_point_ledger LIMIT 1",
])
def test_refuse_invalid_source(assets, sql):
    source, target, prior = assets
    with closing(sqlite3.connect(source)) as conn:
        conn.execute("PRAGMA ignore_check_constraints=ON")  # Corrupt this disposable fixture only.
        conn.execute(sql)
        conn.commit()
    original = digest(source)
    with pytest.raises((MigrationError, ValueError, RuntimeError)):
        migration.inspect_database(source)
    with pytest.raises((MigrationError, ValueError, RuntimeError)):
        migration.migrate(*assets)
    assert digest(source) == original and not target.exists() and not prior.exists()


@pytest.mark.parametrize("stage", ["_copy", "_checkpoint", "_validate_snapshot", "verify_migrated"])
def test_injected_exception_and_retry(assets, stage, monkeypatch):
    source, target, prior = assets
    original = digest(source)
    with monkeypatch.context() as patch:
        real = getattr(migration, stage)
        def fail(*args):
            real(*args)
            raise RuntimeError("injected")
        patch.setattr(migration, stage, fail)
        with pytest.raises(RuntimeError, match="injected"):
            migration.migrate(*assets)
    assert digest(source) == original and not target.exists() and prior.exists()
    assert migration.migrate(*assets)["status"] == "migrated"


def test_sqlite_full_rolls_back_ddl_and_data(assets, tmp_path):
    target = tmp_path / "scratch"
    with closing(storage.connect(str(assets[0]))) as src, closing(storage.connect(str(target))) as dst:
        report = migration._v1(src)
        dst.execute("PRAGMA max_page_count=15")
        with pytest.raises(sqlite3.OperationalError, match="full"):
            migration._build(src, dst, report)
        assert not dst.in_transaction and not list(dst.execute("SELECT * FROM sqlite_master"))
        assert dst.execute("PRAGMA user_version").fetchone()[0] == 0


def test_backup_failure_and_invalid_retry(assets, monkeypatch):
    source, target, prior = assets
    original = digest(source)
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise OSError("unwritable")
        patch.setattr(database_backup, "create_backup", fail)
        with pytest.raises(OSError, match="unwritable"):
            migration.migrate(*assets)
    assert not prior.exists() and not target.exists() and digest(source) == original
    assert migration.migrate(*assets)["status"] == "migrated"
    prior.write_bytes(b"invalid")
    with pytest.raises(MigrationError, match="backup_hash"):
        migration.migrate(*assets)


def test_concurrent_migration_and_writer_excluded(assets, monkeypatch):
    source, target, prior = assets
    copy = migration._copy
    def competing(src, dst):
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            migration.migrate(source, target, prior)
        with closing(sqlite3.connect(source, timeout=0)) as writer:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                writer.execute("UPDATE demo_users SET balance=0")
        # SQLite also tracks locks within a process. Only an independent
        # process exposes POSIX locks lost by closing the source hash file.
        code = """
import sqlite3, sys
with sqlite3.connect(sys.argv[1], timeout=0) as conn:
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
    else:
        raise AssertionError("migration lost its source lock")
"""
        subprocess.run([sys.executable, "-c", code, str(source)], check=True, timeout=30)
        copy(src, dst)
    monkeypatch.setattr(migration, "_copy", competing)
    assert migration.migrate(*assets)["status"] == "migrated"


def test_process_exit_before_commit(assets):
    source, target, prior = assets
    original = digest(source)
    code = """
import os, sys
from app import v6_migration as m
def stop(*args):
    os._exit(73)
m._validate_snapshot = stop
m.migrate(*sys.argv[1:])
"""
    child = subprocess.run([sys.executable, "-c", code, *map(str, assets)], timeout=60)
    assert child.returncode == 73 and digest(source) == original
    assert prior.exists() and not target.exists()
    assert migration.migrate(*assets)["status"] == "migrated"


def test_prevent_overwrite_and_stale_reuse(assets):
    source, target, prior = assets
    with pytest.raises(MigrationError, match="path_collision"):
        migration.migrate(source, source, prior)
    with pytest.raises(MigrationError, match="path_collision"):
        migration.migrate(source, Path(str(source) + "-wal"), prior)
    migration.migrate(*assets)
    old = digest(target)
    with closing(storage.connect(str(source))) as conn:
        storage.ensure_demo_user(conn, "new-account")
    with pytest.raises(MigrationError, match="stale_output"):
        migration.migrate(*assets)
    assert digest(target) == old


def test_refuse_corrupted_v6_backup(assets, tmp_path):
    migration.migrate(*assets)
    with closing(sqlite3.connect(assets[1])) as conn:
        conn.execute("UPDATE demo_users SET balance=balance+1")
        conn.commit()
    with pytest.raises(database_backup.BackupError, match="v6_opening_invalid"):
        database_backup.create_backup(assets[1], tmp_path / "bad.sqlite")


@pytest.mark.parametrize("sql,reason", [
    ("UPDATE outcome_positions SET version=version+1 WHERE outcome='YES'", "position_history_invalid"),
    ("UPDATE point_supply_state SET version=version+1", "supply_version_invalid"),
    ("UPDATE order_collateral_reservations SET updated_at='bad'", "reservation_time_invalid"),
    ("UPDATE demo_settlements SET status='bogus'", "settlement_state_invalid"),
    ("UPDATE demo_settlements SET winning_outcome='YES'", "settlement_state_invalid"),
    ("UPDATE demo_point_ledger SET entry_type='bogus' WHERE id=1", "demo_history_invalid"),
    ("UPDATE demo_point_ledger SET request_id='other' WHERE entry_type='prediction'", "demo_audit_coverage_invalid"),
    ("UPDATE markets SET payload=json_set(payload,'$.market_id','other') WHERE market_id='own'",
     "market_identity_invalid"),
    ("UPDATE market_snapshots SET payload=json_set(payload,'$.source','other') WHERE market_id='own'",
     "market_source_mismatch"),
    ("DROP INDEX idx_order_collateral_event_account", "unsupported_v1_schema"),
])
def test_refuse_unsupported_history(assets, sql, reason):
    source, output, snapshot = assets
    with closing(storage.connect(str(source))) as conn:
        conn.execute(sql)
        conn.commit()
    original = digest(source)
    with pytest.raises(MigrationError, match=reason):
        migration.inspect_database(source)
    with pytest.raises(MigrationError, match=reason):
        migration.migrate(*assets)
    assert digest(source) == original and not output.exists() and not snapshot.exists()


def test_sealed_reconciliation_with_legacy_assets(assets, tmp_path):
    from app.demo_wallet import add_demo_points, reset_demo_balance, reverse_demo_ledger_entry
    from app.polymarket_gamma import MarketDetailResult
    from app.settlement import settle_one
    from app.v2_three_mode_reconciliation_v6 import verify_v6_operation_evidence

    source, target, _ = assets
    with closing(storage.connect(str(source))) as conn:
        entry = add_demo_points(conn, amount=10.25)["ledger_entry"]
        reverse_demo_ledger_entry(conn, ledger_entry_id=entry["id"], reason="fixture")
        reset_demo_balance(conn)
        unavailable = MarketDetailResult(False, "unavailable", None, "2026-01-01T00:00:00+00:00", "mock://local")
        settle_one(conn, 1, market_detail_fetcher=lambda _: unavailable)
    report = migration.migrate(*assets)
    assert report["balances"]["stage_b_status"] == "verified"
    snapshot, restored = tmp_path / "post", tmp_path / "restored"
    database_backup.create_backup(target, snapshot)
    database_backup.restore_backup(snapshot, restored, production_db=source)
    for path in (target, restored):
        with closing(storage.connect(str(path))) as conn:
            before = list(conn.iterdump())
            result = verify_v6_reconciliation(conn)
            assert result["scope"] == "v6_sealed_v1_opening"
            assert result["supported_reconciliation_status"] == "verified"
            assert result["full_reconciliation_status"] == "not_verified"
            assert result["operation_count"] == result["history_event_count"] == 0
            assert result["issued_micro"] == 200000
            assert verify_v6_operation_evidence(conn)["stage_b_status"] == "failed"
            assert not conn.in_transaction and before == list(conn.iterdump())
    with closing(storage.connect(str(source))) as conn:
        conn.execute("DELETE FROM demo_audit_events WHERE id=(SELECT max(id) FROM demo_audit_events)")
        conn.commit()
        assert storage.verify_audit_chain(conn)["integrity_status"] == "verified"
    with pytest.raises(MigrationError, match="settlement_audit_invalid"):
        migration.inspect_database(source)
    with closing(storage.connect(str(restored))) as conn:
        conn.execute("UPDATE demo_users SET balance=balance+1")
        conn.commit()
        assert verify_v6_balances_checkpoint(conn)["stage_a_status"] == "verified"
        assert verify_v6_reconciliation(conn)["supported_reconciliation_status"] == "failed"
        with pytest.raises(MigrationError):
            migration.verify_migrated(conn)


def test_restore_refuses_stale_journal_or_missing_hash(assets, tmp_path):
    source, target, prior = assets
    migration.migrate(*assets)
    dest = tmp_path / "recovered"
    journal = Path(str(dest) + "-wal")
    journal.write_bytes(b"unrelated")
    with pytest.raises(database_backup.BackupError, match="restore_sidecar_present"):
        database_backup.restore_backup(prior, dest, production_db=source)
    assert not dest.exists() and journal.read_bytes() == b"unrelated"
    meta = database_backup.metadata_path(prior)
    data = json.loads(meta.read_text())
    del data["backup_db_sha256"]
    meta.write_text(json.dumps(data))
    with pytest.raises(database_backup.BackupError, match="metadata_mismatch"):
        database_backup.restore_backup(prior, tmp_path / "other", production_db=source)
    assert not (tmp_path / "other").exists()


@pytest.mark.parametrize("field", ["request_id", "idempotency_key"])
def test_prediction_command_identity(assets, field):
    source, target, prior = assets
    with closing(storage.connect(str(source))) as conn:
        for table in ("simulated_orders", "simulated_positions"):
            conn.execute(f"UPDATE {table} SET {field}='changed'")
        conn.commit()
    before = digest(source)
    for check in (lambda: migration.inspect_database(source), lambda: migration.migrate(*assets)):
        with pytest.raises(MigrationError, match="demo_command_mismatch"):
            check()
    assert digest(source) == before and not target.exists() and not prior.exists()


def test_duplicate_demo_command(assets):
    with closing(storage.connect(str(assets[0]))) as conn:
        create_demo_prediction(conn, market_id="own", outcome="NO", stake=20)
        for table in ("simulated_orders", "simulated_positions", "demo_point_ledger"):
            conn.execute(f"UPDATE {table} SET idempotency_key='reused' WHERE market_id='own'")
        conn.commit()
    with pytest.raises(MigrationError, match="duplicate_demo_command"):
        migration.migrate(*assets)
    assert not assets[1].exists() and not assets[2].exists()


@pytest.mark.parametrize("scenario", ["market", "participant", "max_points"])
def test_opening_variants(paths, sample_markets, scenario):
    source, target, prior = paths
    issued = ledger.SQLITE_INTEGER_MAX if scenario == "max_points" else 0
    with closing(storage.connect(str(source))) as conn:
        if scenario == "market":
            storage.store_markets(conn, [sample_markets[0]])
        elif scenario == "participant":
            storage.ensure_demo_user(conn, "extra")
        else:
            with pytest.raises(ledger.CollateralLedgerError, match="overflow"):
                ledger.bootstrap_v2_point_supply(conn, amount_micro=issued+1, idempotency_key="invalid")
            ledger.bootstrap_v2_point_supply(conn, amount_micro=issued, idempotency_key="limit")
    original = digest(source)
    dry = migration.inspect_database(source)
    assert dry["balances"]["issued_micro"] == issued
    assert migration.migrate(*paths)["legacy_sha256"] == dry["legacy_sha256"]
    assert migration.migrate(*paths)["status"] == "already_migrated"
    assert digest(source) == original and migration.inspect_database(prior) == dry
    with closing(sqlite3.connect(target, autocommit=True)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        assert migration.verify_migrated(conn)["balances"]["account_micro"] == issued
        assert not conn.in_transaction and conn.row_factory is None


def test_no_implicit_database_creation(tmp_path):
    source = tmp_path / "absent"
    with pytest.raises(MigrationError, match="unsafe_source"):
        migration.inspect_database(source)
    with pytest.raises(FileNotFoundError):
        migration.migrate(source, tmp_path / "output", tmp_path / "prior")
    assert not list(tmp_path.iterdir())


def test_backup_damage_before_publication(assets, monkeypatch):
    source, target, prior = assets
    before = digest(source)
    build = migration._build

    def damage(*args):
        result = build(*args)
        prior.write_bytes(b"corrupt")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(migration, "_build", damage)
        with pytest.raises(MigrationError, match="backup_hash_invalid"):
            migration.migrate(*assets)
    assert not target.exists() and digest(source) == before
    assert migration.migrate(source, target, prior.with_suffix(".retry"))["status"] == "migrated"


def test_backup_never_overwrites_racing_file(assets, monkeypatch):
    source, _, prior = assets
    original = digest(source)
    link = os.link

    def competing(temp, destination):
        if destination == prior:
            prior.write_bytes(b"winner")
        link(temp, destination)

    monkeypatch.setattr(os, "link", competing)
    with pytest.raises(FileExistsError):
        database_backup.create_backup(source, prior)
    assert prior.read_bytes() == b"winner" and digest(source) == original
    assert not database_backup.metadata_path(prior).exists()


def test_backup_rejects_sidecar_and_partial_metadata(assets):
    source, target, prior = assets
    with pytest.raises(database_backup.BackupError, match="backup_sidecar_collision"):
        database_backup.create_backup(source, Path(str(source) + "-wal"))
    database_backup.metadata_path(prior).write_text("{}")
    with pytest.raises(MigrationError, match="incomplete_backup"):
        migration.migrate(*assets)
    assert not target.exists() and not prior.exists()


def test_damaged_checkpoint_or_trigger_rejected(assets):
    migration.migrate(*assets)
    with closing(storage.connect(str(assets[1]))) as conn:
        triggers = list(conn.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' "
                                     "AND tbl_name='v4_history_generation'"))
        assert triggers
        for name, _ in triggers:
            conn.execute(f'DROP TRIGGER "{name}"')
        with pytest.raises(ValueError, match="schema_fingerprint_mismatch"):
            migration.verify_migrated(conn)
        conn.execute("UPDATE v4_history_generation SET checkpoint_count=checkpoint_count+1")
        for _, ddl in triggers:
            conn.execute(ddl)
        conn.commit()
        validate_v6_schema(conn)
        with pytest.raises(MigrationError, match="checkpoint_digest_or_count_invalid"):
            migration.verify_migrated(conn)
        assert not conn.in_transaction


def test_migrated_copy_isolated_operations_and_trade_boundary(assets, tmp_path):
    """Operate only on a disposable migrated copy. A changed image is no longer sealed."""
    from app.v2_three_mode_merge_v6 import merge_complete_sets_v6
    from app.v2_three_mode_orders_v6 import (
        admit_order_isolated_v6, execute_normal_trade_isolated_v6, terminate_order_isolated_v6,
    )
    from app.v2_three_mode_split_v6 import split_complete_sets_v6

    source, target, prior = assets
    migration.migrate(*assets)
    original = digest(source), digest(prior)
    with closing(storage.connect(str(target))) as conn:
        gid = conn.execute("SELECT generation_id FROM v4_history_generation").fetchone()[0]
        seller = dict(participant_id="second", account_id=ledger._participant_account_id("second"),
                      generation_id=gid, market_id="own", quantity=1)
        buyer = dict(seller, participant_id=storage.DEMO_USER_ID,
                     account_id=ledger._participant_account_id(storage.DEMO_USER_ID))

        def locks():
            return (conn.execute("SELECT sum(locked_micro) FROM point_accounts").fetchone()[0],
                    conn.execute("SELECT sum(locked_shares) FROM outcome_positions").fetchone()[0])

        assert locks() == (4000, 1)
        split_complete_sets_v6(conn, **seller, idempotency_key="new-split")
        merge_complete_sets_v6(conn, **seller, idempotency_key="new-merge")
        orders = []
        for owner, side in ((buyer, "BUY"), (seller, "SELL")):
            args = dict(owner, side=side, outcome="YES", limit_price_micro=5000, idempotency_key="new-"+side)
            order = admit_order_isolated_v6(conn, **args)
            assert admit_order_isolated_v6(conn, **args) == order
            orders.append(order["order_id"])
        assert locks() == (9000, 2)
        before = list(conn.iterdump())
        with pytest.raises(ValueError, match="sealed_opening_requires_readonly_verification"):
            execute_normal_trade_isolated_v6(conn, maker_order_id=orders[0], taker_order_id=orders[1],
                                             generation_id=gid)
        assert before == list(conn.iterdump()) and not conn.in_transaction
        for owner, oid in zip((buyer, seller), orders, strict=True):
            args = dict(participant_id=owner["participant_id"], order_id=oid, generation_id=gid,
                        reason="cancelled", idempotency_key=f"cancel-{oid}")
            response = terminate_order_isolated_v6(conn, **args)
            assert response["status"] == "CANCELLED"
            assert terminate_order_isolated_v6(conn, **args) == response
        assert locks() == (4000, 1)
        assert storage.verify_audit_chain(conn)["integrity_status"] == "verified"
        assert verify_v6_balances_checkpoint(conn)["stage_a_status"] == "verified"
        assert verify_v6_reconciliation(conn)["supported_reconciliation_status"] == "failed"
    with pytest.raises(database_backup.BackupError, match="v6_opening_invalid"):
        database_backup.create_backup(target, tmp_path / "unsupported")
    assert (digest(source), digest(prior)) == original
