"""Isolated v5 DRAFT schema definitions; not a migration or a writer.

Reserve and fully unconsumed legacy BUY release use separate source operations.
SQLite enforces structural and row-local evidence constraints; trusted future
writers must verify canonical payload hashes, audit chain and authorization in
the same write transaction.  DDL does not prove historical execution or protect
against database owners or arbitrary SQL.  No production entry point is provided.
"""
from __future__ import annotations

import sqlite3
import re
from functools import lru_cache
from app.v2_three_mode_schema_v4 import TABLES as V4_TABLES, INDEXES as V4_INDEXES, TRIGGERS as V4_TRIGGERS

SCHEMA_VERSION = 5
TABLES = dict(V4_TABLES)
INDEXES = dict(V4_INDEXES)
TRIGGERS = dict(V4_TRIGGERS)


def _replace_once(sql, old, new):
    if sql.count(old) != 1:
        raise RuntimeError('unexpected_v4_definition')
    return sql.replace(old, new, 1)


_guard = TRIGGERS['v4_point_reserve_guard']
_guard = _replace_once(_guard, "e.event_type='reserve' AND e.asset_type='point'", "e.event_type IN ('reserve','release') AND e.asset_type='point'")
_guard = _replace_once(_guard, "r.account_id=OLD.account_id AND r.side='BUY'", "r.account_id=OLD.account_id AND r.engine_key='collateralized_clob_v2' AND e.engine_key=r.engine_key AND (SELECT count(*) FROM v4_history_context)=1 AND r.status='reserved' AND r.remaining_collateral=r.collateral_amount AND r.consumed_collateral=0 AND r.released_collateral=0 AND r.side='BUY'")
_guard = _replace_once(_guard,
    'OLD.available_micro-NEW.available_micro=e.asset_amount AND NEW.locked_micro-OLD.locked_micro=e.asset_amount',
    """((e.event_type='reserve' AND e.release_reason IS NULL AND OLD.available_micro-NEW.available_micro=e.asset_amount AND NEW.locked_micro-OLD.locked_micro=e.asset_amount)
       OR (e.event_type='release' AND e.release_reason IN ('cancelled','rejected') AND NEW.available_micro-OLD.available_micro=e.asset_amount AND OLD.locked_micro-NEW.locked_micro=e.asset_amount
           AND r.status='reserved' AND r.remaining_collateral=r.collateral_amount AND r.consumed_collateral=0 AND r.released_collateral=0
           AND EXISTS(SELECT 1 FROM order_collateral_events prior JOIN v4_history_operation po ON po.collateral_id=prior.id JOIN v4_history_finalized pf ON pf.operation_id=po.operation_id
                      WHERE prior.reservation_id=r.id AND prior.event_type='reserve' AND prior.account_id=r.account_id AND prior.asset_amount=r.collateral_amount)))""")
TRIGGERS['v4_point_reserve_guard'] = _guard

_final = TRIGGERS['v4_point_finalize_guard']
_final = _replace_once(_final, 'ea.delta=-s.asset_amount', "ea.delta=CASE s.event_type WHEN 'reserve' THEN -s.asset_amount WHEN 'release' THEN s.asset_amount END")
_final = _replace_once(_final, 'el.delta=s.asset_amount', "el.delta=CASE s.event_type WHEN 'reserve' THEN s.asset_amount WHEN 'release' THEN -s.asset_amount END")
_final = _replace_once(_final,
    'AND a.available_micro=ea.balance_after AND a.locked_micro=el.balance_after',
    """AND a.available_micro=ea.balance_after AND a.locked_micro=el.balance_after
 AND s.engine_key=r.engine_key AND s.asset_type='point' AND r.side='BUY' AND r.contract_version=1 AND s.asset_amount=r.collateral_amount
 AND ((s.event_type='reserve' AND s.release_reason IS NULL AND r.status='reserved' AND r.remaining_collateral=r.collateral_amount AND r.consumed_collateral=0 AND r.released_collateral=0)
   OR (s.event_type='release' AND s.release_reason IN ('cancelled','rejected') AND r.status='released' AND r.release_reason=s.release_reason AND r.remaining_collateral=0 AND r.consumed_collateral=0 AND r.released_collateral=r.collateral_amount))""")
TRIGGERS['v4_point_finalize_guard'] = _final

for _action in ('INSERT', 'UPDATE', 'DELETE'):
    _name = 'v4_final_order_audit_no_' + _action.lower()
    TRIGGERS[_name] = _replace_once(TRIGGERS[_name], "event_type='v2_order_collateral_reserved'", "event_type IN ('v2_order_collateral_reserved','v2_order_collateral_cancelled','v2_order_collateral_rejected')")
    _ref = 'NEW' if _action == 'INSERT' else 'OLD'
    TRIGGERS[_name] = _replace_once(TRIGGERS[_name], f'CAST(e.reservation_id AS TEXT)={_ref}.reference_id',
        f"""CAST(e.reservation_id AS TEXT)={_ref}.reference_id AND
        {_ref}.event_type=CASE WHEN e.event_type='reserve' THEN 'v2_order_collateral_reserved'
        WHEN e.release_reason='cancelled' THEN 'v2_order_collateral_cancelled'
        WHEN e.release_reason='rejected' THEN 'v2_order_collateral_rejected' END""")


def _tokens(sql: str) -> tuple[str, ...]:
    # Ignore formatting whitespace only outside SQL literals.  Collapsing
    # whitespace inside a quoted literal can hide a changed CHECK or trigger.
    return tuple(re.findall(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|<=|>=|<>|!=|==|\|\||[A-Za-z_][A-Za-z_0-9]*|[0-9]+|[^\s]", sql))


@lru_cache(maxsize=1)
def _reference():
    from app.storage import connect, init_db
    c=connect(':memory:')
    try:
        init_db(c)
        c.execute('PRAGMA foreign_keys=OFF')
        for table in ('order_collateral_ledger_entries','order_collateral_events','order_collateral_reservations'):
            c.execute('DROP TABLE '+table)
        for sql in TABLES.values(): c.execute(sql)
        for sql in INDEXES.values(): c.execute(sql)
        for sql in TRIGGERS.values(): c.execute(sql)
        return {(r[0],r[1]):_tokens(r[2]) for r in c.execute("SELECT type,name,sql FROM sqlite_master WHERE type IN ('table','index','trigger','view') AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%'")}
    finally:
        c.close()


def validate_v5_schema(conn: sqlite3.Connection) -> None:
    """Validate the v5 schema fingerprint and SQLite integrity without writes."""
    if conn.execute('PRAGMA user_version').fetchone()[0] != SCHEMA_VERSION:
        raise ValueError('schema_version_mismatch')
    actual = {(r[0],r[1]):_tokens(r[2]) for r in conn.execute("SELECT type,name,sql FROM sqlite_master WHERE type IN ('table','index','trigger','view') AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%'")}
    if actual != _reference():
        raise ValueError('schema_fingerprint_mismatch')
    if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
        raise ValueError('integrity_failed')
    if conn.execute('PRAGMA foreign_key_check').fetchone() is not None:
        raise ValueError('foreign_key_failed')
    if conn.execute('SELECT 1 FROM v4_history_sentinel LIMIT 1').fetchone() is not None:
        raise ValueError('history_sentinel_not_empty')
    if conn.execute('SELECT 1 FROM v4_history_context LIMIT 1').fetchone() is not None:
        raise ValueError('history_unfinalized_context')
    rows=conn.execute('SELECT id,last_value,typeof(last_value) FROM v2_priority_sequence').fetchall()
    if len(rows)!=1 or rows[0][0]!=1 or rows[0][2]!='integer' or rows[0][1]<0:
        raise ValueError('priority_sequence_invalid')
