"""Version 3 schema definitions for isolated three-mode development.

These definitions do not install or migrate a database.  In particular,
version 2 remains governed by :mod:`app.v2_clob_schema`.

The DDL establishes row-local types, bounds and identities. A future trade
verifier must reconcile the two legs, prices, role sets, ownership, reserve
and share conservation; history reconciliation and atomic writes are separate
responsibilities. A valid schema alone is not proof of valid financial data.
"""
from __future__ import annotations

import sqlite3

from app.storage import CURRENT_SCHEMA_REQUIRED_INDEXES, CURRENT_SCHEMA_REQUIRED_TABLES
from app.v2_clob_schema import (
    INDEXES as V2_INDEXES, TABLES as V2_TABLES, TRIGGERS as V2_TRIGGERS,
    _canonical, _checks, _columns, _legacy_reference, _validate_inherited_v1,
)

SCHEMA_VERSION = 3

TABLES = dict(V2_TABLES)
TABLES['order_collateral_events'] = TABLES['order_collateral_events'].replace(
    "event_role IN ('BUY_CONSUME','SELL_CONSUME')",
    "event_role IN ('BUY_CONSUME','SELL_CONSUME','YES_BUY_CONSUME','NO_BUY_CONSUME','YES_SELL_CONSUME','NO_SELL_CONSUME')",
)
TABLES['v2_trades'] = """CREATE TABLE v2_trades (
    id INTEGER PRIMARY KEY, engine_key TEXT NOT NULL CHECK(engine_key='collateralized_clob_v2'),
    market_id TEXT NOT NULL REFERENCES collateral_markets(market_id),
    match_type TEXT NOT NULL CHECK(match_type IN ('NORMAL','MINT','MERGE')),
    maker_order_id INTEGER NOT NULL REFERENCES v2_orders(id),
    taker_order_id INTEGER NOT NULL REFERENCES v2_orders(id),
    quantity INTEGER NOT NULL CHECK(typeof(quantity)='integer' AND quantity BETWEEN 1 AND 1000000),
    execution_key TEXT NOT NULL UNIQUE,
    taker_fill_ordinal INTEGER NOT NULL CHECK(typeof(taker_fill_ordinal)='integer' AND taker_fill_ordinal BETWEEN 1 AND 1000),
    created_at_us INTEGER NOT NULL CHECK(typeof(created_at_us)='integer' AND created_at_us>=0),
    UNIQUE(taker_order_id,taker_fill_ordinal), CHECK(maker_order_id<>taker_order_id),
    CHECK(execution_key='v2:'||taker_order_id||':'||taker_fill_ordinal)
)"""
TABLES['v2_fills'] = """CREATE TABLE v2_fills (
    id INTEGER PRIMARY KEY, trade_id INTEGER NOT NULL REFERENCES v2_trades(id),
    order_id INTEGER NOT NULL REFERENCES v2_orders(id), side TEXT NOT NULL CHECK(side IN ('BUY','SELL')),
    outcome TEXT NOT NULL CHECK(outcome IN ('YES','NO')),
    quantity INTEGER NOT NULL CHECK(typeof(quantity)='integer' AND quantity BETWEEN 1 AND 1000000),
    price_micro INTEGER NOT NULL CHECK(typeof(price_micro)='integer' AND price_micro BETWEEN 1 AND 10000),
    created_at_us INTEGER NOT NULL CHECK(typeof(created_at_us)='integer' AND created_at_us>=0),
    UNIQUE(trade_id,order_id)
)"""
TABLES['v2_trade_ledger_entries'] = """CREATE TABLE v2_trade_ledger_entries (
    id INTEGER PRIMARY KEY, trade_id INTEGER NOT NULL REFERENCES v2_trades(id),
    account_id TEXT REFERENCES point_accounts(account_id), market_id TEXT NOT NULL REFERENCES collateral_markets(market_id),
    outcome TEXT CHECK(outcome IN ('YES','NO')), role TEXT NOT NULL CHECK(role IN
      ('BUY_LOCKED','BUY_REFUND','SELL_PROCEEDS','SELL_SHARES','BUY_SHARES',
       'YES_BUY_LOCKED','YES_BUY_REFUND','NO_BUY_LOCKED','NO_BUY_REFUND',
       'YES_BUY_SHARES','NO_BUY_SHARES','YES_SELL_SHARES','NO_SELL_SHARES',
       'YES_SELL_PROCEEDS','NO_SELL_PROCEEDS','MARKET_RESERVE')),
    asset_type TEXT NOT NULL CHECK(asset_type IN ('point','share')),
    bucket TEXT NOT NULL CHECK(bucket IN ('available','locked','reserve')),
    delta INTEGER NOT NULL CHECK(typeof(delta)='integer'),
    balance_before INTEGER NOT NULL CHECK(typeof(balance_before)='integer' AND balance_before>=0),
    balance_after INTEGER NOT NULL CHECK(typeof(balance_after)='integer' AND balance_after>=0),
    created_at_us INTEGER NOT NULL CHECK(typeof(created_at_us)='integer' AND created_at_us>=0),
    UNIQUE(trade_id,role),
    CHECK(delta<>0 OR role IN ('BUY_REFUND','YES_BUY_REFUND','NO_BUY_REFUND')),
    CHECK((delta>=0 AND balance_after>=balance_before AND balance_after-balance_before=delta)
       OR (delta<0 AND balance_before>=balance_after AND balance_after-balance_before=delta)),
    CHECK((role='MARKET_RESERVE' AND account_id IS NULL AND outcome IS NULL AND asset_type='point' AND bucket='reserve')
       OR (role<>'MARKET_RESERVE' AND account_id IS NOT NULL AND outcome IS NOT NULL AND bucket<>'reserve')),
    CHECK((role IN ('BUY_LOCKED','YES_BUY_LOCKED','NO_BUY_LOCKED') AND asset_type='point' AND bucket='locked' AND delta<0)
       OR (role IN ('BUY_REFUND','YES_BUY_REFUND','NO_BUY_REFUND') AND asset_type='point' AND bucket='available' AND delta>=0)
       OR (role IN ('SELL_PROCEEDS','YES_SELL_PROCEEDS','NO_SELL_PROCEEDS') AND asset_type='point' AND bucket='available' AND delta>0)
       OR (role IN ('SELL_SHARES','YES_SELL_SHARES','NO_SELL_SHARES') AND asset_type='share' AND bucket='locked' AND delta<0)
       OR (role IN ('BUY_SHARES','YES_BUY_SHARES','NO_BUY_SHARES') AND asset_type='share' AND bucket='available' AND delta>0)
       OR (role='MARKET_RESERVE' AND delta<>0)),
    CHECK((role NOT LIKE 'YES_%' OR outcome='YES') AND (role NOT LIKE 'NO_%' OR outcome='NO'))
)"""
INDEXES = dict(V2_INDEXES)
INDEXES['idx_v2_trades_market'] = 'CREATE INDEX idx_v2_trades_market ON v2_trades(market_id,id)'
TRIGGERS = dict(V2_TRIGGERS)
TRIGGERS['v3_trade_ledger_no_replace'] = """CREATE TRIGGER v3_trade_ledger_no_replace
    BEFORE INSERT ON v2_trade_ledger_entries
    WHEN EXISTS (SELECT 1 FROM v2_trade_ledger_entries WHERE id=NEW.id OR (trade_id=NEW.trade_id AND role=NEW.role))
    BEGIN SELECT RAISE(ABORT,'trade ledger immutable'); END"""
for _action in ('UPDATE', 'DELETE'):
    _name = 'v3_trade_ledger_no_' + _action.lower()
    TRIGGERS[_name] = (f'CREATE TRIGGER {_name} BEFORE {_action} ON v2_trade_ledger_entries '
                       "BEGIN SELECT RAISE(ABORT,'trade ledger immutable'); END")


def validate_v3_schema(conn: sqlite3.Connection) -> None:
    """Validate the known v3 schema without modifying the database."""
    if conn.execute('PRAGMA user_version').fetchone()[0] != SCHEMA_VERSION:
        raise ValueError('schema_version_mismatch')
    rows = conn.execute("SELECT type,name,sql FROM sqlite_master WHERE type IN ('table','index','trigger')").fetchall()
    actual = {(row[0], row[1]): row[2] for row in rows}
    if not CURRENT_SCHEMA_REQUIRED_TABLES.issubset({n for t, n in actual if t == 'table'}):
        raise ValueError('schema_missing_tables')
    if not CURRENT_SCHEMA_REQUIRED_INDEXES.issubset({n for t, n in actual if t == 'index'}):
        raise ValueError('schema_missing_indexes')
    for kind, definitions in (('table', TABLES), ('index', INDEXES), ('trigger', TRIGGERS)):
        for name, definition in definitions.items():
            value = actual.get((kind, name))
            if value is None or _canonical(value) != _canonical(definition):
                raise ValueError(f'schema_invalid_{kind}:{name}')
    # Additional executable schema objects can silently alter the meaning of
    # v3 tables even when every expected object is still present.
    protected = set(TABLES)
    for kind, name, table in conn.execute(
            "SELECT type,name,tbl_name FROM sqlite_master "
            "WHERE type IN ('index','trigger') AND sql IS NOT NULL"):
        if table in protected and name not in (INDEXES if kind == 'index' else TRIGGERS):
            raise ValueError(f'schema_unexpected_{kind}:{name}')
    _validate_inherited_v1(conn, actual)
    inherited, _ = _legacy_reference()
    for table, (columns, _, _, checks) in inherited.items():
        if set(_columns(conn, table)) != set(columns) or _checks(actual[('table', table)]) != checks:
            raise ValueError(f'schema_invalid_table:{table}')
    if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
        raise ValueError('integrity_failed')
    if conn.execute('PRAGMA foreign_key_check').fetchone() is not None:
        raise ValueError('foreign_key_failed')
    rows = conn.execute('SELECT id,last_value,typeof(last_value) FROM v2_priority_sequence').fetchall()
    if len(rows) != 1 or rows[0][0] != 1 or rows[0][2] != 'integer' or rows[0][1] < 0:
        raise ValueError('priority_sequence_invalid')
