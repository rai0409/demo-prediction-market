"""Explicit offline v1 -> v6 copy. No automatic activation or in-place downgrade."""
from contextlib import ExitStack, closing, contextmanager
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from app import database_backup as backup
from app import storage
from app import v2_three_mode_schema_v6 as schema
from app.collateral_ledger import verify_collateral_invariants
from app.v2_three_mode_reconciliation_v6 import checkpoint_digest_v6, _verify_snapshot
from app.v6_opening import MigrationError, require, verify_opening


def _objects(conn):
    return [tuple(r) for r in conn.execute("""
        SELECT type, name, tbl_name, sql FROM sqlite_master
        WHERE name NOT GLOB 'sqlite_*' AND sql IS NOT NULL ORDER BY type, name
    """)]


@lru_cache(maxsize=1)
def _reference():
    # Use only trusted DDL. Neither a source trigger nor a user-provided view is executed.
    with closing(storage.connect(":memory:")) as ref:
        storage.init_db(ref)
        objects = _objects(ref)
        columns = {name: tuple(r[1] for r in ref.execute(f'PRAGMA table_info("{name}")'))
                   for kind, name, _, _ in objects if kind == "table"}
    return objects, columns


def _sequences(conn):
    seq = {}
    auto = {name for kind, name, _, sql in _reference()[0]
            if kind == "table" and "AUTOINCREMENT" in sql.upper()}
    for name, value in conn.execute("SELECT name,seq FROM sqlite_sequence ORDER BY name"):
        require(name not in seq and name in auto and type(value) is int and value >= 0,
                "sequence_invalid")
        seq[name] = value
    for name in auto:
        last = conn.execute(f'SELECT max(rowid) FROM "{name}"').fetchone()[0]
        require(last is None or seq.get(name, -1) >= last, "sequence_invalid")
    return seq


def _rows(conn, table, columns):
    projection = ",".join(f'"{name}"' for name in columns)
    return conn.execute(f'SELECT rowid,{projection} FROM "{table}" ORDER BY rowid')


def _fingerprint(conn):
    # Exact v1 projection including implicit rowids, storage classes and high-water marks.
    digest = hashlib.sha256()
    counts = {}
    def add(obj):
        digest.update(json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode())
        digest.update(b"\n")
    for table, fields in _reference()[1].items():
        add((table, fields))
        counts[table] = 0
        for row in _rows(conn, table, fields):
            add(tuple(row))
            counts[table] += 1
    _sequences(conn)
    add(list(map(tuple, conn.execute("SELECT rowid,name,seq FROM sqlite_sequence ORDER BY rowid"))))
    return dict(legacy_sha256=digest.hexdigest(), rows=counts)


def _v1(conn):
    require(conn.execute("PRAGMA user_version").fetchone()[0] == 1, "expected_v1")
    require(_objects(conn) == _reference()[0], "unsupported_v1_schema")
    storage._validate_schema_v1(conn)
    require(conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "integrity_invalid")
    require(verify_collateral_invariants(conn)["integrity_status"] == "verified", "collateral_invalid")
    verify_opening(conn)
    return _fingerprint(conn)


def _boundary(conn):
    row = conn.execute("SELECT id,event_hash FROM demo_audit_events ORDER BY id DESC LIMIT 1").fetchone()
    return tuple(row) if row else (0, None)


def _buckets(conn):
    for a, av, lk in conn.execute("SELECT account_id,available_micro,locked_micro FROM point_accounts"):
        yield "POINT_AVAILABLE", a, None, None, av
        yield "POINT_LOCKED", a, None, None, lk
    for m, r, n in conn.execute("SELECT market_id,reserve_micro,net_complete_sets FROM market_reserves"):
        yield "MARKET_RESERVE", None, m, None, r
        yield "MARKET_COMPLETE_SETS", None, m, None, n
    for a, m, o, av, lk in conn.execute(
            "SELECT account_id,market_id,outcome,available_shares,locked_shares FROM outcome_positions"):
        yield "SHARE_AVAILABLE", a, m, o, av
        yield "SHARE_LOCKED", a, m, o, lk


def _generation(report):
    return "v1-opening-" + report["legacy_sha256"]


def _checkpoint(conn, report):
    gid = _generation(report)
    values = list(_buckets(conn))
    conn.execute("INSERT INTO v4_history_generation VALUES (?,1,?,?,?,?,1)",
                 (gid, len(values), checkpoint_digest_v6(gid, values), *_boundary(conn)))
    conn.executemany("""INSERT INTO v4_history_bucket
        (generation_id,kind,account_id,market_id,outcome,opening_value,origin)
        VALUES (?,?,?,?,?,?,'checkpoint')""", ((gid, *row) for row in values))


def _copy(source, dst):
    for name, fields in _reference()[1].items():
        columns = ("rowid", *fields)
        marks = ",".join("?" for _ in columns)
        if name == "order_collateral_reservations":
            columns += ("contract_version", "remaining_collateral", "consumed_collateral", "released_collateral")
        def records():
            for row in _rows(source, name, fields):
                if name == "order_collateral_reservations":
                    amount = row["collateral_amount"]
                    reserved = row["status"] == "reserved"
                    yield (*row, 1, amount if reserved else 0, 0, 0 if reserved else amount)
                else:
                    yield tuple(row)
        if name == "order_collateral_reservations":
            marks += ",?,?,?,?"
        dst.executemany(f'INSERT INTO "{name}" ({",".join(columns)}) VALUES ({marks})', records())
    # INSERT may create seq=0 for empty tables. Restore precisely the source counters.
    dst.execute("DELETE FROM sqlite_sequence")
    dst.executemany("INSERT INTO sqlite_sequence(rowid,name,seq) VALUES (?,?,?)",
                    source.execute("SELECT rowid,name,seq FROM sqlite_sequence ORDER BY rowid"))


def _validate_snapshot(conn, report):
    # Run both stages in the same transaction, including before COMMIT.
    balances = dict(scope="v6_balances_checkpoint_only", full_reconciliation_status="not_verified")
    codes = set()
    _verify_snapshot(conn, balances, codes, evidence=True, allow_opening=True)
    require(not codes, "v6_balance_invalid:" + ",".join(sorted(codes)))
    require(balances["scope"] == "v6_sealed_v1_opening" and _fingerprint(conn) == report,
            "legacy_projection_changed")
    return dict(balances, stage_b_status="verified", violation_count=0, violation_codes=[])


def verify_sealed_evidence(conn):
    """Stage B for a v1 opening. Caller has already verified Stage A in this snapshot."""
    require(conn.in_transaction, "snapshot_required")
    report = _fingerprint(conn)
    for table in schema.TABLES.keys() - _reference()[1].keys() - {
            "v4_history_generation", "v4_history_bucket", "v2_priority_sequence"}:
        require(not conn.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone(), "post_cutover_data")
    row = conn.execute("SELECT generation_id,audit_boundary_id,audit_boundary_hash FROM v4_history_generation").fetchone()
    require(row and tuple(row) == (_generation(report), *_boundary(conn)), "opening_boundary_invalid")
    live = set(_buckets(conn))
    checkpoint = set(map(tuple, conn.execute(
        "SELECT kind,account_id,market_id,outcome,opening_value FROM v4_history_bucket")))
    require(live == checkpoint, "opening_balance_changed")
    require(not conn.execute("""SELECT 1 FROM order_collateral_reservations
        WHERE contract_version!=1 OR consumed_collateral!=0 OR consumed_at IS NOT NULL
        OR remaining_collateral!=CASE WHEN status='reserved' THEN collateral_amount ELSE 0 END
        OR released_collateral!=CASE WHEN status='released' THEN collateral_amount ELSE 0 END""").fetchone(),
        "legacy_reservation_changed")
    verify_opening(conn)


def verify_migrated(conn):
    """Verify a sealed opening image only. Later V6 writers require a separate contract."""
    require(not conn.in_transaction and conn.execute("PRAGMA foreign_keys").fetchone()[0],
            "idle_fk_connection_required")
    factory = conn.row_factory
    conn.execute("BEGIN")
    try:
        conn.row_factory = sqlite3.Row
        schema.validate_v6_schema(conn)
        report = _fingerprint(conn)
        balances = _validate_snapshot(conn, report)
    finally:
        conn.row_factory = factory
        if conn.in_transaction:
            conn.execute("ROLLBACK")
    return dict(report, balances=balances)


def _build(source, dst, report):
    # Connection.commit()/rollback() are no-ops with Python 3.12 autocommit=True.
    require(getattr(dst, "autocommit", None) is not True, "transaction_control_required")
    require(not dst.in_transaction and dst.execute("PRAGMA foreign_keys").fetchone()[0], "foreign_keys_required")
    # No executescript or FK-off window. FK checks are deferred only for this transaction.
    dst.execute("BEGIN IMMEDIATE")
    try:
        dst.execute("PRAGMA defer_foreign_keys=ON")
        for kind, _, owner, sql in _reference()[0]:
            if kind == "table" and owner not in schema.TABLES:
                dst.execute(sql)
        for sql in schema.TABLES.values():
            dst.execute(sql)
        _copy(source, dst)
        dst.execute("INSERT INTO v2_priority_sequence VALUES(1,0)")
        _checkpoint(dst, report)
        for kind, _, owner, sql in _reference()[0]:
            if kind != "table" and owner not in schema.TABLES:
                dst.execute(sql)
        for sql in (*schema.INDEXES.values(), *schema.TRIGGERS.values()):
            dst.execute(sql)
        dst.execute("PRAGMA user_version=6")
        _validate_snapshot(dst, report)
        require(dst.in_transaction, "transaction_lost")
        dst.commit()
    except BaseException:
        dst.rollback()
        raise
    return verify_migrated(dst)


@contextmanager
def _open(path, *, lock=False):
    require(path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1, "unsafe_source")
    mode = "rw" if lock else "ro"
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=" + mode, uri=True, timeout=0)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        if lock:
            # Same source lock protects backup, copy, verification and publication.
            conn.execute("BEGIN IMMEDIATE")
        else:
            conn.execute("PRAGMA query_only=ON")
        try:
            yield conn
        finally:
            conn.rollback()


def _clean_path(path):
    require(not path.is_symlink() and not any(os.path.lexists(str(path)+suffix)
            for suffix in ("-wal", "-shm", "-journal")), "unsafe_output")


def _sync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish(temp, path):
    _clean_path(path)
    _sync(temp)
    os.link(temp, path)  # Atomic and never replaces a competing file.
    temp.unlink()
    _sync(path.parent)


def _ensure_backup(source, dest, report, files):
    meta = backup.metadata_path(dest)
    _clean_path(dest)
    _clean_path(meta)
    if not dest.exists() and not meta.exists():
        with tempfile.TemporaryDirectory(dir=dest.parent) as work:
            candidate = Path(work) / dest.name
            handle = files.enter_context(source.open("rb"))
            backup.create_backup(source, candidate, source_handle=handle)
            candidate.chmod(0o600)
            backup.metadata_path(candidate).chmod(0o600)
            with _open(candidate) as copy:
                require(_v1(copy) == report, "backup_mismatch")
            _publish(backup.metadata_path(candidate), meta)
            try:
                _publish(candidate, dest)
            except BaseException:
                if not dest.exists():
                    meta.unlink(missing_ok=True)
                raise
    _verify_backup(dest, report)


def _verify_backup(dest, report):
    meta = backup.metadata_path(dest)
    _clean_path(dest)
    _clean_path(meta)
    require(dest.is_file() and meta.is_file(), "incomplete_backup")
    data = json.loads(meta.read_text())
    require(isinstance(data, dict) and data.get("backup_db_sha256") == backup._sha256(dest),
            "backup_hash_invalid")
    with _open(dest) as copy:
        require(_v1(copy) == report, "backup_mismatch")
        details = backup._details(copy)
        require(all(data.get(k) == details[k] for k in (
            "schema_version", "schema_hash", "table_counts", "audit_final_hash")), "backup_metadata_invalid")


def inspect_database(source):
    """Read-only dry run. Exercise conversion and constraints in private memory."""
    with _open(Path(source)) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == 6:
            return dict(verify_migrated(conn), status="already_migrated")
        conn.execute("BEGIN")
        report = _v1(conn)
        with closing(storage.connect(":memory:")) as target:
            return dict(_build(conn, target, report), status="eligible")


def migrate(source, output, backup_path):
    source, output, snapshot = map(Path, (source, output, backup_path))
    paths = (source, output, snapshot, backup.metadata_path(snapshot))
    names = {str(p.resolve()) for p in paths}
    sidecars = {name + suffix for name in names for suffix in ("-wal", "-shm", "-journal")}
    require(len(names) == len(paths) and names.isdisjoint(sidecars), "path_collision")
    _clean_path(output)
    # Keep the source hash descriptor until after the SQLite lock is released.
    identity = source.stat()
    with ExitStack() as files, _open(source, lock=True) as conn:
        def check_source():
            require(conn.in_transaction and not source.is_symlink() and
                    os.path.samestat(identity, source.stat()) and source.stat().st_nlink == 1,
                    "source_changed")

        check_source()
        report = _v1(conn)
        if output.exists():
            with _open(output) as dst:
                existing = verify_migrated(dst)
            require(existing["legacy_sha256"] == report["legacy_sha256"], "stale_output")
            require(snapshot.is_file(), "backup_missing")
            _verify_backup(snapshot, report)
            check_source()
            return dict(existing, status="already_migrated")
        _ensure_backup(source, snapshot, report, files)
        with tempfile.TemporaryDirectory(dir=output.parent) as work:
            target = Path(work) / "opening.sqlite"
            with closing(storage.connect(str(target))) as dst:
                result = _build(conn, dst, report)
            target.chmod(0o600)
            with _open(target) as reopened:
                require(verify_migrated(reopened) == result, "readback_invalid")
            # A failed disk or a replaced source must not yield a successful cutover.
            _verify_backup(snapshot, report)
            check_source()
            _publish(target, output)
            return dict(result, status="migrated")
