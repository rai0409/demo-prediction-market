"""DRAFT isolated v6 schema scaffolding; not a writer or migration.

The existing v5 balance guards remain in force.  The step table is a
transaction-local building block. SELL reserve may be finalized by the
isolated trusted writer; SELL release has an isolated trusted writer.
SPLIT supports guarded balance capture, structural finalization and an isolated trusted writer.
DIRECT_MERGE supports guarded balance capture, structural finalization and an isolated trusted writer.
BUY has an isolated trusted reserve/release writer using the point context.
A step denotes one SQL row, which may affect two buckets. Payload hashes and
audit-chain verification are responsibilities of the trusted writer. This is
not a global financial verifier or a production schema.
"""
from __future__ import annotations

import sqlite3
from functools import lru_cache

from app.v2_three_mode_schema_v5 import (TABLES as V5_TABLES, INDEXES as V5_INDEXES,
                                         TRIGGERS as V5_TRIGGERS, _tokens)

SCHEMA_VERSION = 6
TABLES = dict(V5_TABLES)
INDEXES = dict(V5_INDEXES)
TRIGGERS = dict(V5_TRIGGERS)

TABLES['v6_history_step'] = """CREATE TABLE v6_history_step (
    operation_id TEXT NOT NULL REFERENCES v4_history_context(operation_id),
    step_number INTEGER NOT NULL CHECK(typeof(step_number)='integer' AND step_number BETWEEN 1 AND 4),
    guard INTEGER NOT NULL CHECK(guard=1),
    step_kind TEXT NOT NULL CHECK(step_kind IN ('SELL_SHARE_PAIR','SET_POINT_AVAILABLE','SET_MARKET_PAIR','SET_SHARE_YES','SET_SHARE_NO')),
    account_id TEXT NOT NULL REFERENCES point_accounts(account_id),
    market_id TEXT NOT NULL REFERENCES collateral_markets(market_id),
    outcome TEXT CHECK(outcome IN ('YES','NO')),
    bucket_one TEXT GENERATED ALWAYS AS (CASE step_kind WHEN 'SELL_SHARE_PAIR' THEN 'SHARE_AVAILABLE' WHEN 'SET_POINT_AVAILABLE' THEN 'POINT_AVAILABLE' WHEN 'SET_MARKET_PAIR' THEN 'MARKET_RESERVE' WHEN 'SET_SHARE_YES' THEN 'SHARE_AVAILABLE' WHEN 'SET_SHARE_NO' THEN 'SHARE_AVAILABLE' END) STORED,
    bucket_two TEXT GENERATED ALWAYS AS (CASE step_kind WHEN 'SELL_SHARE_PAIR' THEN 'SHARE_LOCKED' WHEN 'SET_MARKET_PAIR' THEN 'MARKET_COMPLETE_SETS' ELSE NULL END) STORED,
    role_one TEXT GENERATED ALWAYS AS (CASE step_kind WHEN 'SELL_SHARE_PAIR' THEN 'ORDER_AVAILABLE' WHEN 'SET_POINT_AVAILABLE' THEN 'SET_POINT_AVAILABLE' WHEN 'SET_MARKET_PAIR' THEN 'SET_MARKET_RESERVE' WHEN 'SET_SHARE_YES' THEN 'SET_SHARE_YES' WHEN 'SET_SHARE_NO' THEN 'SET_SHARE_NO' END) STORED,
    role_two TEXT GENERATED ALWAYS AS (CASE step_kind WHEN 'SELL_SHARE_PAIR' THEN 'ORDER_LOCKED' WHEN 'SET_MARKET_PAIR' THEN 'SET_MARKET_COMPLETE_SETS' ELSE NULL END) STORED,
    used INTEGER NOT NULL DEFAULT 0 CHECK(typeof(used)='integer' AND used IN (0,1)),
    PRIMARY KEY(operation_id,step_number), UNIQUE(operation_id,step_kind),
    CHECK((step_kind='SELL_SHARE_PAIR' AND step_number=1 AND outcome IS NOT NULL) OR
          (step_kind='SET_POINT_AVAILABLE' AND step_number=1 AND outcome IS NULL) OR
          (step_kind='SET_MARKET_PAIR' AND step_number=2 AND outcome IS NULL) OR
          (step_kind='SET_SHARE_YES' AND step_number=3 AND outcome IS NOT NULL AND outcome='YES') OR
          (step_kind='SET_SHARE_NO' AND step_number=4 AND outcome IS NOT NULL AND outcome='NO')),
    FOREIGN KEY(guard) REFERENCES v4_history_sentinel(guard) DEFERRABLE INITIALLY DEFERRED
)"""
TRIGGERS['v6_step_foreign_keys_required'] = """CREATE TRIGGER v6_step_foreign_keys_required BEFORE INSERT ON v6_history_step
WHEN (SELECT foreign_keys FROM pragma_foreign_keys)=0
BEGIN SELECT RAISE(ABORT,'foreign keys required'); END"""
# Release staging is restricted to a pristine legacy reservation with exactly
# one finalized reserve source in the same generation. This is structural
# evidence only; the future trusted release writer must verify hashes/auth.
_release_candidate = """(e.event_type='release' AND e.release_reason IN ('cancelled','rejected')
 AND e.engine_key=r.engine_key AND e.account_id=r.account_id AND e.asset_type='share'
 AND e.asset_amount=r.collateral_amount AND e.asset_amount=r.quantity
 AND r.engine_key='collateralized_clob_v2' AND r.side='SELL' AND r.collateral_type='share'
 AND r.contract_version=1 AND r.status='reserved' AND r.version=0
 AND r.remaining_collateral=r.collateral_amount AND r.consumed_collateral=0 AND r.released_collateral=0
 AND r.release_reason IS NULL AND r.released_at IS NULL AND r.consumed_at IS NULL
 AND r.updated_at=r.created_at
 AND EXISTS(SELECT 1 FROM collateral_markets m WHERE m.market_id=r.market_id AND m.engine_key=r.engine_key)
 AND NOT EXISTS(SELECT 1 FROM v2_orders linked WHERE linked.reservation_id=r.id)
 AND (SELECT count(*) FROM order_collateral_events x WHERE x.reservation_id=r.id)=2
 AND (SELECT count(*) FROM order_collateral_events prior
      JOIN v4_history_operation po ON po.source_type='order_collateral_event' AND po.collateral_id=prior.id AND po.generation_id=o.generation_id
      JOIN v4_history_finalized pf ON pf.operation_id=po.operation_id
      WHERE prior.reservation_id=r.id AND prior.event_type='reserve' AND prior.account_id=r.account_id
       AND prior.engine_key=r.engine_key AND prior.asset_type='share' AND prior.asset_amount=r.collateral_amount
       AND prior.release_reason IS NULL AND prior.created_at=r.created_at)=1
 AND e.available_after-e.available_before=e.asset_amount AND e.locked_before-e.locked_after=e.asset_amount)"""
TRIGGERS['v6_step_source_guard'] = f"""CREATE TRIGGER v6_step_source_guard BEFORE INSERT ON v6_history_step BEGIN
 SELECT CASE WHEN NEW.used<>0 OR EXISTS(SELECT 1 FROM v6_history_step WHERE operation_id=NEW.operation_id AND (step_number=NEW.step_number OR step_kind=NEW.step_kind)) THEN RAISE(ABORT,'v6 step source invalid') END;
 SELECT CASE WHEN NOT EXISTS (
  SELECT 1 FROM v4_history_context c JOIN v4_history_operation o ON o.operation_id=c.operation_id
  WHERE c.operation_id=NEW.operation_id AND c.used=0 AND (SELECT count(*) FROM v4_history_context)=1 AND c.account_id=NEW.account_id AND c.market_id=NEW.market_id
  AND ((NEW.step_kind='SELL_SHARE_PAIR' AND o.source_type='order_collateral_event' AND c.source_id=o.collateral_id
    AND EXISTS(SELECT 1 FROM order_collateral_events e JOIN order_collateral_reservations r ON r.id=e.reservation_id
      JOIN point_accounts a ON a.account_id=r.account_id
      WHERE e.id=c.source_id AND e.engine_key=r.engine_key AND e.account_id=r.account_id AND e.asset_type='share'
      AND e.event_type IN ('reserve','release') AND e.asset_amount=r.collateral_amount
      AND r.engine_key='collateralized_clob_v2' AND r.contract_version=1 AND r.side='SELL' AND r.collateral_type='share'
      AND a.engine_key=r.engine_key AND a.owner_type='participant' AND a.owner_id=r.participant_id
      AND r.status='reserved' AND r.remaining_collateral=r.collateral_amount AND r.consumed_collateral=0 AND r.released_collateral=0
      AND r.quantity=r.collateral_amount AND e.asset_amount>0
      AND ((e.event_type='reserve' AND e.release_reason IS NULL
            AND e.available_before-e.available_after=e.asset_amount AND e.locked_after-e.locked_before=e.asset_amount)
        OR {_release_candidate})
      AND r.id=c.reservation_id AND r.account_id=NEW.account_id AND r.market_id=NEW.market_id
      AND r.outcome=NEW.outcome))
   OR (NEW.step_kind<>'SELL_SHARE_PAIR' AND o.source_type='reserve_event' AND c.source_id IS NULL
    AND EXISTS(SELECT 1 FROM reserve_events e WHERE e.id=o.reserve_id AND e.engine_key='collateralized_clob_v2'
      AND e.event_type IN ('split','merge') AND e.account_id=NEW.account_id AND e.market_id=NEW.market_id))))
 THEN RAISE(ABORT,'v6 step source invalid') END;
 SELECT CASE WHEN NEW.step_number>1 AND NOT EXISTS(SELECT 1 FROM v6_history_step p WHERE p.operation_id=NEW.operation_id AND p.step_number=NEW.step_number-1 AND p.step_kind=CASE NEW.step_number WHEN 2 THEN 'SET_POINT_AVAILABLE' WHEN 3 THEN 'SET_MARKET_PAIR' WHEN 4 THEN 'SET_SHARE_YES' END)
 THEN RAISE(ABORT,'v6 step order invalid') END; END"""
TRIGGERS['v6_step_no_update'] = f"""CREATE TRIGGER v6_step_no_update BEFORE UPDATE ON v6_history_step
WHEN NOT (OLD.used=0 AND NEW.used=1 AND OLD.step_kind='SELL_SHARE_PAIR'
 AND NEW.operation_id IS OLD.operation_id AND NEW.step_number IS OLD.step_number AND NEW.guard IS OLD.guard
 AND NEW.step_kind IS OLD.step_kind AND NEW.account_id IS OLD.account_id AND NEW.market_id IS OLD.market_id AND NEW.outcome IS OLD.outcome
 AND EXISTS(SELECT 1 FROM v4_history_context c JOIN v4_history_operation o ON o.operation_id=c.operation_id
 JOIN order_collateral_events e ON e.id=c.source_id AND e.id=o.collateral_id
 JOIN outcome_positions p ON p.account_id=OLD.account_id AND p.market_id=OLD.market_id AND p.outcome=OLD.outcome
 JOIN v4_history_event ea ON ea.operation_id=o.operation_id AND ea.role='ORDER_AVAILABLE'
 JOIN v4_history_event el ON el.operation_id=o.operation_id AND el.role='ORDER_LOCKED'
 JOIN v4_history_bucket ba ON ba.bucket_id=ea.bucket_id AND ba.generation_id=o.generation_id AND ba.kind='SHARE_AVAILABLE' AND ba.account_id=p.account_id AND ba.market_id=p.market_id AND ba.outcome=p.outcome
 JOIN v4_history_bucket bl ON bl.bucket_id=el.bucket_id AND bl.generation_id=o.generation_id AND bl.kind='SHARE_LOCKED' AND bl.account_id=p.account_id AND bl.market_id=p.market_id AND bl.outcome=p.outcome
 JOIN order_collateral_reservations r ON r.id=e.reservation_id AND r.id=c.reservation_id
 WHERE c.operation_id=OLD.operation_id AND c.used=0 AND e.asset_type='share'
 AND (e.event_type='reserve' OR {_release_candidate})
 AND ea.generation_id=o.generation_id AND el.generation_id=o.generation_id AND ea.event_seq<el.event_seq
 AND ea.balance_before=e.available_before AND ea.balance_after=e.available_after AND ea.delta=CASE e.event_type WHEN 'reserve' THEN -e.asset_amount WHEN 'release' THEN e.asset_amount END
 AND el.balance_before=e.locked_before AND el.balance_after=e.locked_after AND el.delta=CASE e.event_type WHEN 'reserve' THEN e.asset_amount WHEN 'release' THEN -e.asset_amount END
 AND p.available_shares=ea.balance_after AND p.locked_shares=el.balance_after
 AND (SELECT count(*) FROM v4_history_event WHERE operation_id=o.operation_id)=2))
BEGIN SELECT RAISE(ABORT,'v6 step consumption unavailable'); END"""
TRIGGERS['v6_step_no_delete'] = """CREATE TRIGGER v6_step_no_delete BEFORE DELETE ON v6_history_step
WHEN OLD.used<>1 OR NOT EXISTS(SELECT 1 FROM v4_history_finalized WHERE operation_id=OLD.operation_id)
BEGIN SELECT RAISE(ABORT,'v6 step removal unavailable'); END"""
TRIGGERS['v6_context_no_swap'] = """CREATE TRIGGER v6_context_no_swap BEFORE UPDATE ON v4_history_context
WHEN EXISTS(SELECT 1 FROM v6_history_step WHERE operation_id=OLD.operation_id) AND NOT (
 OLD.used=0 AND NEW.used=1 AND NEW.operation_id IS OLD.operation_id AND NEW.guard IS OLD.guard AND NEW.source_id IS OLD.source_id
 AND NEW.account_id IS OLD.account_id AND NEW.market_id IS OLD.market_id AND NEW.reservation_id IS OLD.reservation_id
 AND EXISTS(SELECT 1 FROM v6_history_step WHERE operation_id=OLD.operation_id AND step_kind='SELL_SHARE_PAIR' AND used=1))
BEGIN SELECT RAISE(ABORT,'v6 step context immutable'); END"""
TRIGGERS['v6_context_no_replace'] = """CREATE TRIGGER v6_context_no_replace BEFORE INSERT ON v4_history_context
WHEN NEW.used<>0 OR EXISTS(SELECT 1 FROM v4_history_context WHERE operation_id=NEW.operation_id)
BEGIN SELECT RAISE(ABORT,'v6 step context immutable'); END"""
for _action in ('UPDATE','DELETE'):
    _name='v6_step_reserve_source_no_'+_action.lower()
    _reserve_conflict = 'e.id=OLD.id'
    if _action == 'UPDATE':
        _reserve_conflict += (' OR e.id=NEW.id OR (e.engine_key=NEW.engine_key'
                              ' AND e.account_id=NEW.account_id AND e.idempotency_key=NEW.idempotency_key)')
    TRIGGERS[_name]=f"""CREATE TRIGGER {_name} BEFORE {_action} ON reserve_events
    WHEN EXISTS(SELECT 1 FROM reserve_events e JOIN v4_history_operation o ON o.reserve_id=e.id
    JOIN v6_history_step s ON s.operation_id=o.operation_id WHERE {_reserve_conflict})
    BEGIN SELECT RAISE(ABORT,'v6 step source immutable'); END"""
    _name='v6_step_order_source_no_'+_action.lower()
    TRIGGERS[_name]=f"""CREATE TRIGGER {_name} BEFORE {_action} ON order_collateral_events
    WHEN EXISTS(SELECT 1 FROM v4_history_operation o JOIN v6_history_step s ON s.operation_id=o.operation_id WHERE o.collateral_id=OLD.id)
    BEGIN SELECT RAISE(ABORT,'v6 step source immutable'); END"""
TRIGGERS['v6_step_reserve_source_no_replace'] = """CREATE TRIGGER v6_step_reserve_source_no_replace BEFORE INSERT ON reserve_events
WHEN EXISTS(SELECT 1 FROM reserve_events e JOIN v4_history_operation o ON o.reserve_id=e.id JOIN v6_history_step s ON s.operation_id=o.operation_id
 WHERE e.id=NEW.id OR (e.engine_key=NEW.engine_key AND e.account_id=NEW.account_id AND e.idempotency_key=NEW.idempotency_key))
BEGIN SELECT RAISE(ABORT,'v6 step source immutable'); END"""
TRIGGERS['v6_step_order_source_no_replace'] = """CREATE TRIGGER v6_step_order_source_no_replace BEFORE INSERT ON order_collateral_events
WHEN EXISTS(SELECT 1 FROM order_collateral_events e JOIN v4_history_operation o ON o.collateral_id=e.id JOIN v6_history_step s ON s.operation_id=o.operation_id
 WHERE e.id=NEW.id OR (e.engine_key=NEW.engine_key AND e.account_id=NEW.account_id AND e.idempotency_key=NEW.idempotency_key))
BEGIN SELECT RAISE(ABORT,'v6 step source immutable'); END"""
TRIGGERS['v6_step_reservation_no_replace'] = """CREATE TRIGGER v6_step_reservation_no_replace BEFORE INSERT ON order_collateral_reservations
WHEN EXISTS(SELECT 1 FROM v4_history_context c JOIN v6_history_step s ON s.operation_id=c.operation_id WHERE c.reservation_id=NEW.id)
BEGIN SELECT RAISE(ABORT,'v6 step source immutable'); END"""
# Protect the reservation on both sides of an UPDATE OR REPLACE conflict.
_final_sell = """SELECT 1 FROM order_collateral_events e
 JOIN v4_history_operation o ON o.source_type='order_collateral_event' AND o.collateral_id=e.id
 JOIN v4_history_finalized f ON f.operation_id=o.operation_id
 WHERE e.reservation_id={id} AND e.event_type='reserve' AND e.asset_type='share'"""
for _action, _ids in (('UPDATE', ('OLD.id', 'NEW.id')), ('DELETE', ('OLD.id',)), ('INSERT', ('NEW.id',))):
    _name = 'v6_final_sell_reservation_no_' + _action.lower()
    _condition = ' OR '.join('EXISTS(' + _final_sell.format(id=i) + ')' for i in _ids)
    TRIGGERS[_name] = f"""CREATE TRIGGER {_name} BEFORE {_action} ON order_collateral_reservations
    WHEN {_condition} BEGIN SELECT RAISE(ABORT,'v6 finalized sell reservation immutable'); END"""
# The only exception to the finalized reserve lock is the exact lifecycle
# transition after the release SHARE step has been consumed. The deferred
# operation/context foreign keys prevent committing this transition alone.
_release_identity = ('id','engine_key','account_id','participant_id','market_id','side',
                     'outcome','quantity','limit_price_micro','collateral_type',
                     'collateral_amount','created_at','contract_version','consumed_at')
_release_same = ' AND '.join(f'NEW.{key} IS OLD.{key}' for key in _release_identity)
_release_transition = f"""(
 (SELECT foreign_keys FROM pragma_foreign_keys)=1 AND {_release_same}
 AND NEW.status='released' AND NEW.version=1 AND NEW.remaining_collateral=0
 AND NEW.consumed_collateral=0 AND NEW.released_collateral=OLD.collateral_amount
 AND EXISTS(SELECT 1 FROM v4_history_context c JOIN v4_history_operation o ON o.operation_id=c.operation_id
 JOIN v6_history_step s ON s.operation_id=o.operation_id
 JOIN order_collateral_events e ON e.id=c.source_id AND e.id=o.collateral_id
 JOIN order_collateral_reservations r ON r.id=OLD.id AND r.id=e.reservation_id
 WHERE c.reservation_id=OLD.id AND c.account_id=OLD.account_id AND c.market_id=OLD.market_id
 AND c.used=0 AND s.used=1 AND s.step_number=1 AND s.step_kind='SELL_SHARE_PAIR'
 AND s.account_id=OLD.account_id AND s.market_id=OLD.market_id AND s.outcome=OLD.outcome
 AND (SELECT count(*) FROM v4_history_context)=1 AND {_release_candidate}
 AND NEW.release_reason=e.release_reason AND NEW.updated_at=e.created_at AND NEW.released_at=e.created_at
 AND NOT EXISTS(SELECT 1 FROM v4_history_finalized WHERE operation_id=o.operation_id)))"""
TRIGGERS['v6_final_sell_reservation_no_update'] = f"""CREATE TRIGGER v6_final_sell_reservation_no_update BEFORE UPDATE ON order_collateral_reservations
 WHEN (EXISTS({_final_sell.format(id='OLD.id')}) OR EXISTS({_final_sell.format(id='NEW.id')}))
 AND NOT {_release_transition} BEGIN SELECT RAISE(ABORT,'v6 finalized sell reservation immutable'); END"""
# After the transition, require the same prior reserve/source evidence. The
# lifecycle predicates differ from the staging candidate, not its identity.
_release_final = _release_candidate.replace("r.status='reserved' AND r.version=0", "r.status='released' AND r.version=1").replace(
 "r.remaining_collateral=r.collateral_amount AND r.consumed_collateral=0 AND r.released_collateral=0",
 "r.remaining_collateral=0 AND r.consumed_collateral=0 AND r.released_collateral=r.collateral_amount").replace(
 "r.release_reason IS NULL AND r.released_at IS NULL AND r.consumed_at IS NULL",
 "r.release_reason=e.release_reason AND r.released_at=e.created_at AND r.consumed_at IS NULL").replace(
 "r.updated_at=r.created_at", "r.updated_at=e.created_at")
TRIGGERS['v6_unimplemented_finalize_guard'] = """CREATE TRIGGER v6_unimplemented_finalize_guard BEFORE INSERT ON v4_history_finalized
WHEN EXISTS(SELECT 1 FROM v4_history_operation o LEFT JOIN order_collateral_events e ON e.id=o.collateral_id
 LEFT JOIN order_collateral_reservations r ON r.id=e.reservation_id
 WHERE o.operation_id=NEW.operation_id AND (o.source_type IN ('reserve_event','v2_trade') OR (o.source_type='order_collateral_event' AND (e.asset_type='share' OR r.side='SELL') AND NOT (e.event_type IN ('reserve','release') AND e.asset_type='share' AND r.side='SELL' AND EXISTS(SELECT 1 FROM v6_history_step s JOIN v4_history_context c ON c.operation_id=s.operation_id WHERE s.operation_id=o.operation_id AND s.used=1 AND c.used=1)))))
BEGIN SELECT RAISE(ABORT,'v6 operation unavailable'); END"""

# A valid source and step are necessary but not sufficient: recheck the live
# row, its checkpoint continuity and the precise reserve transition here.
TRIGGERS['v4_draft_outcome_positions_no_update'] = f"""CREATE TRIGGER v4_draft_outcome_positions_no_update BEFORE UPDATE ON outcome_positions BEGIN
 SELECT CASE WHEN (SELECT foreign_keys FROM pragma_foreign_keys)<>1 OR NOT EXISTS (
  SELECT 1 FROM v4_history_context c JOIN v4_history_operation o ON o.operation_id=c.operation_id
  JOIN v6_history_step s ON s.operation_id=c.operation_id
  JOIN order_collateral_events e ON e.id=c.source_id AND e.id=o.collateral_id
  JOIN order_collateral_reservations r ON r.id=e.reservation_id AND r.id=c.reservation_id
  JOIN point_accounts a ON a.account_id=r.account_id
  JOIN v4_history_bucket ba ON ba.generation_id=o.generation_id AND ba.kind='SHARE_AVAILABLE' AND ba.account_id=OLD.account_id AND ba.market_id=OLD.market_id AND ba.outcome=OLD.outcome
  JOIN v4_history_bucket bl ON bl.generation_id=o.generation_id AND bl.kind='SHARE_LOCKED' AND bl.account_id=OLD.account_id AND bl.market_id=OLD.market_id AND bl.outcome=OLD.outcome
  WHERE (SELECT count(*) FROM v4_history_context)=1 AND c.used=0 AND s.used=0 AND s.step_number=1 AND s.step_kind='SELL_SHARE_PAIR'
   AND (SELECT count(*) FROM v6_history_step WHERE operation_id=c.operation_id)=1
   AND o.source_type='order_collateral_event' AND c.account_id=OLD.account_id AND c.market_id=OLD.market_id
   AND s.account_id=OLD.account_id AND s.market_id=OLD.market_id AND s.outcome=OLD.outcome
   AND r.account_id=OLD.account_id AND r.market_id=OLD.market_id AND r.outcome=OLD.outcome
   AND a.owner_type='participant' AND a.owner_id=r.participant_id AND a.engine_key=r.engine_key AND r.engine_key='collateralized_clob_v2'
   AND e.engine_key=r.engine_key AND e.account_id=r.account_id AND e.asset_type='share'
   AND ((e.event_type='reserve' AND e.release_reason IS NULL) OR {_release_candidate})
   AND r.side='SELL' AND r.collateral_type='share' AND r.contract_version=1 AND r.status='reserved'
   AND r.remaining_collateral=r.collateral_amount AND r.consumed_collateral=0 AND r.released_collateral=0 AND r.quantity=r.collateral_amount
   AND e.asset_amount=r.collateral_amount AND e.asset_amount>0
   AND OLD.available_shares=e.available_before AND NEW.available_shares=e.available_after
   AND OLD.locked_shares=e.locked_before AND NEW.locked_shares=e.locked_after
   AND ((e.event_type='reserve' AND OLD.available_shares-NEW.available_shares=e.asset_amount AND NEW.locked_shares-OLD.locked_shares=e.asset_amount)
     OR (e.event_type='release' AND NEW.available_shares-OLD.available_shares=e.asset_amount AND OLD.locked_shares-NEW.locked_shares=e.asset_amount))
   AND typeof(OLD.available_shares)='integer' AND typeof(OLD.locked_shares)='integer' AND typeof(OLD.version)='integer'
   AND typeof(NEW.available_shares)='integer' AND typeof(NEW.locked_shares)='integer' AND typeof(NEW.version)='integer'
   AND NEW.available_shares>=0 AND NEW.locked_shares>=0 AND OLD.version<9223372036854775807 AND NEW.version=OLD.version+1
   AND NEW.account_id IS OLD.account_id AND NEW.market_id IS OLD.market_id AND NEW.outcome IS OLD.outcome
   AND NOT EXISTS(SELECT 1 FROM v4_history_event WHERE operation_id=c.operation_id)
   AND NOT EXISTS(SELECT 1 FROM v4_history_event x LEFT JOIN v4_history_finalized f ON f.operation_id=x.operation_id WHERE x.bucket_id IN (ba.bucket_id,bl.bucket_id) AND f.operation_id IS NULL)
   AND OLD.available_shares=coalesce((SELECT x.balance_after FROM v4_history_event x JOIN v4_history_finalized f ON f.operation_id=x.operation_id WHERE x.bucket_id=ba.bucket_id ORDER BY x.event_seq DESC LIMIT 1),ba.opening_value)
   AND OLD.locked_shares=coalesce((SELECT x.balance_after FROM v4_history_event x JOIN v4_history_finalized f ON f.operation_id=x.operation_id WHERE x.bucket_id=bl.bucket_id ORDER BY x.event_seq DESC LIMIT 1),bl.opening_value)
 ) THEN RAISE(ABORT,'v6 share reserve context invalid') END; END"""

_point_event_guard = TRIGGERS['v4_point_event_insert_guard']
_point_event_guard = _point_event_guard.replace("WHEN NEW.role IN ('ORDER_AVAILABLE','ORDER_LOCKED') BEGIN", "WHEN NEW.role IN ('ORDER_AVAILABLE','ORDER_LOCKED') AND EXISTS(SELECT 1 FROM v4_history_bucket WHERE bucket_id=NEW.bucket_id AND kind IN ('POINT_AVAILABLE','POINT_LOCKED')) BEGIN")
TRIGGERS['v4_point_event_insert_guard'] = _point_event_guard
TRIGGERS['v6_share_event_guard'] = f"""CREATE TRIGGER v6_share_event_guard BEFORE INSERT ON v4_history_event
WHEN NEW.role IN ('ORDER_AVAILABLE','ORDER_LOCKED') AND NOT EXISTS(SELECT 1 FROM v4_history_bucket WHERE bucket_id=NEW.bucket_id AND kind IN ('POINT_AVAILABLE','POINT_LOCKED')) BEGIN
 SELECT CASE WHEN NOT EXISTS (
  SELECT 1 FROM v4_history_context c JOIN v4_history_operation o ON o.operation_id=c.operation_id
  JOIN v6_history_step s ON s.operation_id=c.operation_id JOIN order_collateral_events e ON e.id=c.source_id AND e.id=o.collateral_id
  JOIN order_collateral_reservations r ON r.id=e.reservation_id AND r.id=c.reservation_id
  JOIN outcome_positions p ON p.account_id=s.account_id AND p.market_id=s.market_id AND p.outcome=s.outcome
  JOIN v4_history_bucket b ON b.bucket_id=NEW.bucket_id AND b.generation_id=o.generation_id AND b.account_id=p.account_id AND b.market_id=p.market_id AND b.outcome=p.outcome
  WHERE (SELECT count(*) FROM v4_history_context)=1 AND c.operation_id=NEW.operation_id AND c.used=0 AND s.used=0 AND s.step_kind='SELL_SHARE_PAIR' AND s.step_number=1
   AND o.source_type='order_collateral_event' AND NEW.generation_id=o.generation_id AND e.asset_type='share' AND r.side='SELL'
   AND (e.event_type='reserve' OR {_release_candidate})
   AND ((NEW.role='ORDER_AVAILABLE' AND b.kind='SHARE_AVAILABLE' AND NEW.balance_before=e.available_before AND NEW.balance_after=e.available_after AND NEW.delta=CASE e.event_type WHEN 'reserve' THEN -e.asset_amount WHEN 'release' THEN e.asset_amount END AND p.available_shares=NEW.balance_after AND NOT EXISTS(SELECT 1 FROM v4_history_event WHERE operation_id=c.operation_id))
     OR (NEW.role='ORDER_LOCKED' AND b.kind='SHARE_LOCKED' AND NEW.balance_before=e.locked_before AND NEW.balance_after=e.locked_after AND NEW.delta=CASE e.event_type WHEN 'reserve' THEN e.asset_amount WHEN 'release' THEN -e.asset_amount END AND p.locked_shares=NEW.balance_after AND (SELECT count(*) FROM v4_history_event WHERE operation_id=c.operation_id AND role='ORDER_AVAILABLE')=1 AND (SELECT count(*) FROM v4_history_event WHERE operation_id=c.operation_id)=1))
 ) THEN RAISE(ABORT,'v6 share event invalid') END; END"""
TRIGGERS['v6_share_reserve_capture'] = """CREATE TRIGGER v6_share_reserve_capture AFTER UPDATE ON outcome_positions BEGIN
 INSERT INTO v4_history_event(generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after)
 SELECT o.generation_id,c.operation_id,b.bucket_id,'ORDER_AVAILABLE',OLD.available_shares,NEW.available_shares-OLD.available_shares,NEW.available_shares
 FROM v4_history_context c JOIN v4_history_operation o ON o.operation_id=c.operation_id JOIN v4_history_bucket b ON b.generation_id=o.generation_id AND b.kind='SHARE_AVAILABLE' AND b.account_id=OLD.account_id AND b.market_id=OLD.market_id AND b.outcome=OLD.outcome WHERE c.used=0;
 INSERT INTO v4_history_event(generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after)
 SELECT o.generation_id,c.operation_id,b.bucket_id,'ORDER_LOCKED',OLD.locked_shares,NEW.locked_shares-OLD.locked_shares,NEW.locked_shares
 FROM v4_history_context c JOIN v4_history_operation o ON o.operation_id=c.operation_id JOIN v4_history_bucket b ON b.generation_id=o.generation_id AND b.kind='SHARE_LOCKED' AND b.account_id=OLD.account_id AND b.market_id=OLD.market_id AND b.outcome=OLD.outcome WHERE c.used=0; END"""

TRIGGERS['v4_point_finalize_guard'] = TRIGGERS['v4_point_finalize_guard'].replace(
 "WHERE operation_id=NEW.operation_id AND source_type='order_collateral_event') BEGIN",
 "WHERE operation_id=NEW.operation_id AND source_type='order_collateral_event' AND EXISTS(SELECT 1 FROM order_collateral_events WHERE id=collateral_id AND asset_type='point')) BEGIN")
TRIGGERS['v6_sell_finalize_guard'] = f"""CREATE TRIGGER v6_sell_finalize_guard BEFORE INSERT ON v4_history_finalized
WHEN EXISTS(SELECT 1 FROM v4_history_operation o JOIN order_collateral_events e ON e.id=o.collateral_id WHERE o.operation_id=NEW.operation_id AND e.asset_type='share') BEGIN
 SELECT CASE WHEN NOT EXISTS(
 SELECT 1 FROM v4_history_operation o JOIN v4_history_context c ON c.operation_id=o.operation_id
 JOIN v6_history_step s ON s.operation_id=o.operation_id JOIN order_collateral_events e ON e.id=c.source_id AND e.id=o.collateral_id
 JOIN order_collateral_reservations r ON r.id=e.reservation_id AND r.id=c.reservation_id
 JOIN outcome_positions p ON p.account_id=r.account_id AND p.market_id=r.market_id AND p.outcome=r.outcome
 JOIN point_accounts a ON a.account_id=r.account_id AND a.owner_type='participant' AND a.owner_id=r.participant_id AND a.engine_key=r.engine_key
 JOIN v4_history_event ea ON ea.operation_id=o.operation_id AND ea.role='ORDER_AVAILABLE'
 JOIN v4_history_event el ON el.operation_id=o.operation_id AND el.role='ORDER_LOCKED'
 JOIN v4_history_bucket ba ON ba.bucket_id=ea.bucket_id AND ba.generation_id=o.generation_id AND ba.kind='SHARE_AVAILABLE' AND ba.account_id=p.account_id AND ba.market_id=p.market_id AND ba.outcome=p.outcome
 JOIN v4_history_bucket bl ON bl.bucket_id=el.bucket_id AND bl.generation_id=o.generation_id AND bl.kind='SHARE_LOCKED' AND bl.account_id=p.account_id AND bl.market_id=p.market_id AND bl.outcome=p.outcome
 JOIN order_collateral_ledger_entries la ON la.event_id=e.id AND la.balance_bucket='available'
 JOIN order_collateral_ledger_entries ll ON ll.event_id=e.id AND ll.balance_bucket='locked'
 JOIN demo_audit_events au ON au.reference_type='order_collateral_reservation' AND au.reference_id=CAST(r.id AS TEXT) AND au.event_type=CASE WHEN e.event_type='reserve' THEN 'v2_order_collateral_reserved' WHEN e.release_reason='cancelled' THEN 'v2_order_collateral_cancelled' WHEN e.release_reason='rejected' THEN 'v2_order_collateral_rejected' END
 WHERE o.operation_id=NEW.operation_id AND c.used=1 AND s.used=1 AND s.step_kind='SELL_SHARE_PAIR' AND s.step_number=1
 AND s.account_id=r.account_id AND s.market_id=r.market_id AND s.outcome=r.outcome AND c.account_id=r.account_id AND c.market_id=r.market_id
 AND e.asset_type='share' AND e.account_id=r.account_id AND e.engine_key=r.engine_key
 AND r.engine_key='collateralized_clob_v2' AND r.side='SELL' AND r.collateral_type='share' AND r.contract_version=1
 AND e.asset_amount=r.quantity AND e.asset_amount=r.collateral_amount
 AND ((e.event_type='reserve' AND e.release_reason IS NULL AND r.status='reserved'
 AND r.remaining_collateral=r.collateral_amount AND r.consumed_collateral=0 AND r.released_collateral=0) OR {_release_final})
 AND ea.generation_id=o.generation_id AND el.generation_id=o.generation_id AND ea.event_seq<el.event_seq
 AND ea.balance_before=e.available_before AND ea.balance_after=e.available_after AND ea.delta=CASE e.event_type WHEN 'reserve' THEN -e.asset_amount WHEN 'release' THEN e.asset_amount END
 AND el.balance_before=e.locked_before AND el.balance_after=e.locked_after AND el.delta=CASE e.event_type WHEN 'reserve' THEN e.asset_amount WHEN 'release' THEN -e.asset_amount END
 AND p.available_shares=ea.balance_after AND p.locked_shares=el.balance_after
 AND la.reservation_id=r.id AND ll.reservation_id=r.id AND la.account_id=r.account_id AND ll.account_id=r.account_id
 AND la.market_id=r.market_id AND ll.market_id=r.market_id AND la.outcome=r.outcome AND ll.outcome=r.outcome
 AND la.engine_key=r.engine_key AND ll.engine_key=r.engine_key AND la.asset_type='share' AND ll.asset_type='share'
 AND la.request_id IS e.request_id AND ll.request_id IS e.request_id
 AND la.balance_before=ea.balance_before AND la.balance_after=ea.balance_after AND la.delta=ea.delta
 AND ll.balance_before=el.balance_before AND ll.balance_after=el.balance_after AND ll.delta=el.delta
 AND au.user_id=r.participant_id AND au.request_id IS e.request_id AND json_valid(au.after_json)
 AND json_extract(au.after_json,'$.market_id')=r.market_id AND json_extract(au.after_json,'$.side')='SELL'
 AND json_extract(au.after_json,'$.outcome')=r.outcome AND json_extract(au.after_json,'$.quantity')=r.quantity
 AND json_extract(au.after_json,'$.limit_price_micro')=r.limit_price_micro AND json_extract(au.after_json,'$.collateral_type')='share'
 AND json_extract(au.after_json,'$.collateral_amount')=r.collateral_amount AND json_extract(au.after_json,'$.status')=r.status
 AND (e.event_type='reserve' OR json_extract(au.after_json,'$.release_reason')=e.release_reason)
 AND (SELECT count(*) FROM v4_history_event WHERE operation_id=o.operation_id)=2
 AND (SELECT count(*) FROM order_collateral_ledger_entries WHERE event_id=e.id)=2
 AND (SELECT count(*) FROM demo_audit_events WHERE reference_type='order_collateral_reservation' AND reference_id=CAST(r.id AS TEXT) AND event_type=au.event_type)=1
 ) THEN RAISE(ABORT,'v6 operation unavailable') END; END"""


# Complete-set capture protocol (SPLIT and DIRECT_MERGE). All four steps must be registered before
# any balance moves. Captured roles, not mutable progress counters, determine
# the next allowed row. Consumption and finalization require separate evidence.
_split_route = """EXISTS(SELECT 1 FROM v4_history_context c
 JOIN v4_history_operation o ON o.operation_id=c.operation_id
 JOIN reserve_events e ON e.id=o.reserve_id
 WHERE o.source_type='reserve_event' AND e.event_type IN ('split','merge'))"""
_split_join = """FROM v4_history_context c JOIN v4_history_operation o ON o.operation_id=c.operation_id
 JOIN reserve_events e ON e.id=o.reserve_id
 JOIN point_accounts a ON a.account_id=e.account_id
 JOIN collateral_markets m ON m.market_id=e.market_id
 JOIN v6_history_step s ON s.operation_id=o.operation_id"""
_split_ready = """(SELECT foreign_keys FROM pragma_foreign_keys)=1
 AND (SELECT count(*) FROM v4_history_context)=1
 AND c.used=0 AND c.source_id IS NULL AND c.reservation_id IS NULL
 AND c.account_id=e.account_id AND c.market_id=e.market_id
 AND s.used=0 AND s.account_id=e.account_id AND s.market_id=e.market_id
 AND (SELECT count(*) FROM v6_history_step WHERE operation_id=o.operation_id AND used=0)=4
 AND o.source_type='reserve_event' AND e.event_type IN ('split','merge')
 AND e.engine_key='collateralized_clob_v2' AND a.engine_key=e.engine_key AND a.owner_type='participant'
 AND m.engine_key=e.engine_key AND m.status='open' AND m.point_scale=10000
 AND typeof(e.quantity)='integer' AND e.quantity BETWEEN 1 AND 922337203685477
 AND typeof(e.points_micro)='integer' AND e.points_micro=e.quantity*10000
 AND typeof(e.reserve_before_micro)='integer' AND typeof(e.reserve_after_micro)='integer'
 AND e.reserve_before_micro>=0 AND e.reserve_before_micro%10000=0
 AND e.reserve_after_micro>=0
 AND e.reserve_after_micro-e.reserve_before_micro=CASE e.event_type WHEN 'split' THEN e.points_micro WHEN 'merge' THEN -e.points_micro END
 AND NOT EXISTS(SELECT 1 FROM v4_history_finalized WHERE operation_id=o.operation_id)"""


def _split_bucket(alias, kind, outcome=None):
    parts = [f"{alias}.generation_id=o.generation_id", f"{alias}.kind='{kind}'"]
    parts.append(f"{alias}.account_id" + (' IS NULL' if kind.startswith('MARKET_') else '=e.account_id'))
    parts.append(f"{alias}.market_id" + (' IS NULL' if kind.startswith('POINT_') else '=e.market_id'))
    parts.append(f"{alias}.outcome" + (' IS NULL' if outcome is None else f"='{outcome}'"))
    return ' AND '.join(parts)


def _split_tail(alias):
    return f"""coalesce((SELECT h.balance_after FROM v4_history_event h
      JOIN v4_history_finalized f ON f.operation_id=h.operation_id
      WHERE h.bucket_id={alias}.bucket_id ORDER BY h.event_seq DESC LIMIT 1),{alias}.opening_value)"""


def _split_clean_tail(alias, before):
    return f"""{before}={_split_tail(alias)}
      AND NOT EXISTS(SELECT 1 FROM v4_history_event h LEFT JOIN v4_history_finalized f ON f.operation_id=h.operation_id
      WHERE h.bucket_id={alias}.bucket_id AND f.operation_id IS NULL)"""


# Each role has a distinct bucket, exact delta, row field and ordinal.
# The market pair occupies a single UPDATE and is captured in order.
_split_specs = (
    (1, 'SET_POINT_AVAILABLE', 'point_accounts', None, 0,
     (('SET_POINT_AVAILABLE', 'POINT_AVAILABLE', 'available_micro', '-e.points_micro'),)),
    (2, 'SET_MARKET_PAIR', 'market_reserves', None, 1,
     (('SET_MARKET_RESERVE', 'MARKET_RESERVE', 'reserve_micro', 'e.points_micro'),
      ('SET_MARKET_COMPLETE_SETS', 'MARKET_COMPLETE_SETS', 'net_complete_sets', 'e.quantity'))),
    (3, 'SET_SHARE_YES', 'outcome_positions', 'YES', 3,
     (('SET_SHARE_YES', 'SHARE_AVAILABLE', 'available_shares', 'e.quantity'),)),
    (4, 'SET_SHARE_NO', 'outcome_positions', 'NO', 4,
     (('SET_SHARE_NO', 'SHARE_AVAILABLE', 'available_shares', 'e.quantity'),)),
)
_split_roles = tuple(role for _, _, _, _, _, fields in _split_specs for role, _, _, _ in fields)


def _split_step(number, kind, outcome):
    return f"s.step_number={number} AND s.step_kind='{kind}' AND s.outcome " + ('IS NULL' if outcome is None else f"='{outcome}'")


def _split_row_identity(table, alias, outcome):
    if table == 'point_accounts':
        return f'{alias}.account_id=e.account_id'
    if table == 'market_reserves':
        return f'{alias}.market_id=e.market_id'
    return f"{alias}.account_id=e.account_id AND {alias}.market_id=e.market_id AND {alias}.outcome='{outcome}'"


def _split_progress(count):
    return f'(SELECT count(*) FROM v4_history_event WHERE operation_id=o.operation_id)={count}'


def _split_integer(expr):
    return f"typeof({expr})='integer' AND {expr}>=0"


_split_guard_parts = {table: [] for table in ('point_accounts', 'market_reserves', 'outcome_positions')}
_split_capture_parts = {table: [] for table in _split_guard_parts}
_split_event_parts = []
for _num, _kind, _table, _outcome, _count, _fields in _split_specs:
    _step_condition = _split_step(_num, _kind, _outcome)
    _old_identity = _split_row_identity(_table, 'OLD', _outcome)
    _immutable = {
        'point_accounts': ('account_id', 'engine_key', 'owner_type', 'owner_id', 'created_at', 'locked_micro'),
        'market_reserves': ('market_id',),
        'outcome_positions': ('account_id', 'market_id', 'outcome', 'locked_shares'),
    }[_table]
    _conditions = [_split_ready, _step_condition, _old_identity, _split_progress(_count),
                   _split_integer('OLD.version'), _split_integer('NEW.version'),
                   'OLD.version<9223372036854775807', 'NEW.version=OLD.version+1', 'NEW.updated_at=e.created_at']
    _conditions.extend(f'NEW.{field} IS OLD.{field}' for field in _immutable)
    _conditions.extend(_split_integer('OLD.' + field) for field in _immutable if field in ('locked_micro', 'locked_shares'))
    _joins = []
    for _idx, (_role, _bucket, _field, _delta) in enumerate(_fields):
        # Keep _split_specs in the issuance direction. Reverse
        # the delta only for capture guards/events on a merge source.
        _delta = f"CASE e.event_type WHEN 'split' THEN ({_delta}) WHEN 'merge' THEN -({_delta}) END"
        _b = 'b' + str(_idx)
        _joins.append('JOIN v4_history_bucket ' + _b + ' ON ' + _split_bucket(_b, _bucket, _outcome))
        _conditions.extend((_split_integer('OLD.' + _field), _split_integer('NEW.' + _field),
                            f'NEW.{_field}-OLD.{_field}={_delta}', _split_clean_tail(_b, 'OLD.' + _field)))
        if _bucket == 'MARKET_RESERVE':
            _conditions.extend(('OLD.reserve_micro=e.reserve_before_micro', 'NEW.reserve_micro=e.reserve_after_micro'))
        if _bucket == 'MARKET_COMPLETE_SETS':
            _conditions.extend(('OLD.net_complete_sets=e.reserve_before_micro/10000', 'NEW.net_complete_sets=e.reserve_after_micro/10000'))
        _capture_where = ' AND '.join((_split_ready, _step_condition, _old_identity, _split_progress(_count+_idx)))
        _split_capture_parts[_table].append(f"""INSERT INTO v4_history_event(generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after)
         SELECT o.generation_id,o.operation_id,b.bucket_id,'{_role}',OLD.{_field},NEW.{_field}-OLD.{_field},NEW.{_field}
         {_split_join} JOIN v4_history_bucket b ON {_split_bucket('b', _bucket, _outcome)}
         WHERE {_capture_where};""")
        _event_conditions = [_split_ready, _step_condition, _split_progress(_count+_idx),
                             'NEW.operation_id=o.operation_id', 'NEW.generation_id=o.generation_id',
                             f"NEW.role='{_role}'", f'NEW.delta={_delta}',
                             _split_clean_tail('b', 'NEW.balance_before'),
                             f'p.{_field}=NEW.balance_after', _split_integer('p.'+_field),
                             'p.updated_at=e.created_at']
        if _bucket == 'MARKET_RESERVE':
            _event_conditions.extend(('NEW.balance_before=e.reserve_before_micro', 'NEW.balance_after=e.reserve_after_micro'))
        if _bucket == 'MARKET_COMPLETE_SETS':
            _event_conditions.extend(('NEW.balance_before=e.reserve_before_micro/10000', 'NEW.balance_after=e.reserve_after_micro/10000'))
        _split_event_parts.append(f"""EXISTS(SELECT 1 {_split_join}
         JOIN v4_history_bucket b ON b.bucket_id=NEW.bucket_id AND {_split_bucket('b', _bucket, _outcome)}
         JOIN {_table} p ON {_split_row_identity(_table, 'p', _outcome)}
         WHERE {' AND '.join(_event_conditions)})""")
    _split_guard_parts[_table].append(f"""EXISTS(SELECT 1 {_split_join} {' '.join(_joins)}
      WHERE {' AND '.join(_conditions)})""")

# Route complete-set contexts to separate guards/captures; preserve the legacy
# BUY and SELL trigger bodies exactly for all other contexts.
for _name, _table, _timing in (
    ('v4_point_reserve_guard', 'point_accounts', 'BEFORE'),
    ('v4_point_reserve_capture', 'point_accounts', 'AFTER'),
    ('v4_draft_market_reserves_no_update', 'market_reserves', 'BEFORE'),
    ('v4_draft_outcome_positions_no_update', 'outcome_positions', 'BEFORE'),
    ('v6_share_reserve_capture', 'outcome_positions', 'AFTER'),
):
    _needle = f'{_timing} UPDATE ON {_table}'
    if TRIGGERS[_name].count(_needle) != 1:
        raise RuntimeError('unexpected_split_route_definition')
    TRIGGERS[_name] = TRIGGERS[_name].replace(_needle, _needle + ' WHEN NOT ' + _split_route, 1)

for _table, _parts in _split_guard_parts.items():
    _name = 'v6_split_' + _table + '_guard'
    TRIGGERS[_name] = f"""CREATE TRIGGER {_name} BEFORE UPDATE ON {_table} WHEN {_split_route}
    BEGIN SELECT CASE WHEN NOT ({' OR '.join(_parts)}) THEN RAISE(ABORT,'v6 split balance invalid') END; END"""
    _name = 'v6_split_' + _table + '_capture'
    TRIGGERS[_name] = f"""CREATE TRIGGER {_name} AFTER UPDATE ON {_table} WHEN {_split_route}
    BEGIN {' '.join(_split_capture_parts[_table])} END"""

# Reject arbitrary roles on reserve_event operations and SET roles outside
# the matching complete-set operation. A manual insert before the actual balance
# update cannot meet the live-row and finalized-tail predicates.
_split_role_sql = ','.join(repr(role) for role in _split_roles)
TRIGGERS['v6_split_event_guard'] = f"""CREATE TRIGGER v6_split_event_guard BEFORE INSERT ON v4_history_event
WHEN NEW.role IN ({_split_role_sql}) OR EXISTS(SELECT 1 FROM v4_history_operation
 WHERE operation_id=NEW.operation_id AND source_type='reserve_event')
BEGIN SELECT CASE WHEN NOT ({' OR '.join(_split_event_parts)}) THEN RAISE(ABORT,'v6 split event invalid') END; END"""


# SPLIT and DIRECT_MERGE structural finalization (stage B). The trusted writer must still
# validate authorization, payload/audit hashes and the canonical manifest.
# All balance captures finish before any step is consumed.
_split_final_joins = []
_split_final_checks = [
    '(SELECT foreign_keys FROM pragma_foreign_keys)=1',
    '(SELECT count(*) FROM v4_history_context)=1',
    'c.source_id IS NULL', 'c.reservation_id IS NULL',
    'c.account_id=e.account_id', 'c.market_id=e.market_id',
    "o.source_type='reserve_event'", "e.event_type IN ('split','merge')",
    "e.engine_key='collateralized_clob_v2'", 'a.engine_key=e.engine_key',
    "a.owner_type='participant'", 'm.engine_key=e.engine_key', "m.status='open'", 'm.point_scale=10000',
    "typeof(e.quantity)='integer'", 'e.quantity BETWEEN 1 AND 922337203685477',
    "typeof(e.points_micro)='integer'", 'e.points_micro=e.quantity*10000',
    "typeof(e.reserve_before_micro)='integer'", "typeof(e.reserve_after_micro)='integer'",
    'e.reserve_before_micro>=0', 'e.reserve_before_micro%10000=0',
    "e.reserve_after_micro>=0",
    "e.reserve_after_micro-e.reserve_before_micro=CASE e.event_type WHEN 'split' THEN e.points_micro WHEN 'merge' THEN -e.points_micro END",
    '(SELECT count(*) FROM v6_history_step WHERE operation_id=o.operation_id)=4',
    '(SELECT count(*) FROM v6_history_step WHERE operation_id=o.operation_id AND account_id=e.account_id AND market_id=e.market_id)=4',
    '(SELECT count(*) FROM v4_history_event WHERE operation_id=o.operation_id)=5',
]
for _num, _kind, _table, _outcome, _count, _fields in _split_specs:
    _p = f'p{_num}'
    _split_final_joins.append(f'JOIN {_table} {_p} ON '+_split_row_identity(_table, _p, _outcome))
    _split_final_checks.append(f'{_p}.updated_at=e.created_at')
    for _idx, (_role, _bucket, _field, _delta) in enumerate(_fields):
        _i = _count+_idx
        _h, _b = f'h{_i}', f'b{_i}'
        _split_final_joins.extend((
            f"JOIN v4_history_event {_h} ON {_h}.operation_id=o.operation_id AND {_h}.role='{_role}' AND {_h}.generation_id=o.generation_id",
            f'JOIN v4_history_bucket {_b} ON {_b}.bucket_id={_h}.bucket_id AND '+_split_bucket(_b,_bucket,_outcome)))
        _split_final_checks.extend((f"{_h}.delta=CASE e.event_type WHEN 'split' THEN ({_delta}) WHEN 'merge' THEN -({_delta}) END", f'{_h}.balance_before={_split_tail(_b)}',
                                   f'{_h}.balance_after={_p}.{_field}', _split_integer(f'{_p}.{_field}')))
        if _i:
            _split_final_checks.append(f'h{_i-1}.event_seq<{_h}.event_seq')
        if _bucket == 'MARKET_RESERVE':
            _split_final_checks.extend((f'{_h}.balance_before=e.reserve_before_micro', f'{_h}.balance_after=e.reserve_after_micro'))
        if _bucket == 'MARKET_COMPLETE_SETS':
            _split_final_checks.extend((f'{_h}.balance_before=e.reserve_before_micro/10000', f'{_h}.balance_after=e.reserve_after_micro/10000'))
_split_final_joins.extend((
    "JOIN v2_market_counter_evidence ce ON ce.source_type='reserve_event' AND ce.reserve_event_id=e.id AND ce.source_id=e.id",
    "JOIN collateral_ledger_entries lp ON lp.reference_type='reserve_event' AND lp.reference_id=CAST(e.id AS TEXT) AND lp.entry_type=CASE e.event_type WHEN 'split' THEN 'split_account_debit' WHEN 'merge' THEN 'merge_account_credit' END",
    "JOIN collateral_ledger_entries lr ON lr.reference_type='reserve_event' AND lr.reference_id=CAST(e.id AS TEXT) AND lr.entry_type=CASE e.event_type WHEN 'split' THEN 'split_reserve_credit' WHEN 'merge' THEN 'merge_reserve_debit' END",
    "JOIN demo_audit_events au ON au.reference_type='reserve_event' AND au.reference_id=CAST(e.id AS TEXT) AND au.event_type=CASE e.event_type WHEN 'split' THEN 'v2_complete_sets_split' WHEN 'merge' THEN 'v2_complete_sets_merged' END",
))
_split_final_checks.extend((
    "ce.mode=CASE e.event_type WHEN 'split' THEN 'SPLIT' WHEN 'merge' THEN 'DIRECT_MERGE' END", 'ce.market_id=e.market_id', 'ce.quantity=e.quantity',
    'ce.reserve_before_micro=e.reserve_before_micro', 'ce.reserve_after_micro=e.reserve_after_micro',
    'ce.complete_sets_before=h2.balance_before', 'ce.complete_sets_after=h2.balance_after',
    'lp.amount_micro=h0.delta', 'lp.account_available_before_micro=h0.balance_before',
    'lp.account_available_after_micro=h0.balance_after', 'lp.reserve_before_micro IS NULL', 'lp.reserve_after_micro IS NULL',
    'lr.amount_micro=h1.delta', 'lr.reserve_before_micro=h1.balance_before', 'lr.reserve_after_micro=h1.balance_after',
    'lr.account_available_before_micro IS NULL', 'lr.account_available_after_micro IS NULL',
    "(SELECT count(*) FROM collateral_ledger_entries WHERE reference_type='reserve_event' AND reference_id=CAST(e.id AS TEXT))=2",
    "(SELECT count(*) FROM demo_audit_events WHERE reference_type='reserve_event' AND reference_id=CAST(e.id AS TEXT))=1",
    'au.request_id IS e.request_id',
    "CASE WHEN json_valid(au.after_json) THEN json_extract(au.after_json,'$.market_id')=e.market_id AND json_type(au.after_json,'$.quantity')='integer' AND json_extract(au.after_json,'$.quantity')=e.quantity ELSE 0 END",
))
for _l in ('lp','lr'):
    _split_final_checks.extend((f'{_l}.engine_key=e.engine_key',f'{_l}.account_id=e.account_id',
                                f'{_l}.market_id=e.market_id',f'{_l}.request_id IS e.request_id',f'{_l}.created_at=e.created_at'))


def _split_complete(operation, context_used):
    return f"""EXISTS(SELECT 1 FROM v4_history_context c
      JOIN v4_history_operation o ON o.operation_id=c.operation_id
      JOIN reserve_events e ON e.id=o.reserve_id
      JOIN point_accounts a ON a.account_id=e.account_id
      JOIN collateral_markets m ON m.market_id=e.market_id
      {' '.join(_split_final_joins)}
      WHERE o.operation_id={operation} AND c.used={context_used}
      AND {' AND '.join(_split_final_checks)})"""


_split_step_consume = f"""(OLD.used=0 AND NEW.used=1 AND OLD.step_kind<>'SELL_SHARE_PAIR'
 AND NEW.operation_id IS OLD.operation_id AND NEW.step_number IS OLD.step_number AND NEW.guard IS OLD.guard
 AND NEW.step_kind IS OLD.step_kind AND NEW.account_id IS OLD.account_id AND NEW.market_id IS OLD.market_id AND NEW.outcome IS OLD.outcome
 AND (SELECT count(*) FROM v6_history_step WHERE operation_id=OLD.operation_id AND step_number<OLD.step_number AND used=1)=OLD.step_number-1
 AND (SELECT count(*) FROM v6_history_step WHERE operation_id=OLD.operation_id AND step_number>OLD.step_number AND used=0)=4-OLD.step_number
 AND {_split_complete('OLD.operation_id',0)})"""
# Retain existing SELL conditions verbatim, adding the complete-set alternative.
_step_end = ")\nBEGIN SELECT RAISE(ABORT,'v6 step consumption unavailable'); END"
assert TRIGGERS['v6_step_no_update'].endswith(_step_end)
TRIGGERS['v6_step_no_update'] = TRIGGERS['v6_step_no_update'][:-len(_step_end)] + ' OR ' + _split_step_consume + _step_end
_context_sell = "EXISTS(SELECT 1 FROM v6_history_step WHERE operation_id=OLD.operation_id AND step_kind='SELL_SHARE_PAIR' AND used=1)"
assert TRIGGERS['v6_context_no_swap'].count(_context_sell)==1
TRIGGERS['v6_context_no_swap'] = TRIGGERS['v6_context_no_swap'].replace(_context_sell,
    f"({_context_sell} OR ((SELECT count(*) FROM v6_history_step WHERE operation_id=OLD.operation_id AND used=1)=4 AND {_split_complete('OLD.operation_id',0)}))")
_unavailable = "o.source_type IN ('reserve_event','v2_trade')"
assert TRIGGERS['v6_unimplemented_finalize_guard'].count(_unavailable)==1
TRIGGERS['v6_unimplemented_finalize_guard'] = TRIGGERS['v6_unimplemented_finalize_guard'].replace(_unavailable,
    f"(o.source_type='v2_trade' OR (o.source_type='reserve_event' AND NOT ((SELECT count(*) FROM v6_history_step WHERE operation_id=o.operation_id AND used=1)=4 AND {_split_complete('NEW.operation_id',1)})))")
# The finalized row cannot be inserted until the same full evidence has
# survived consumption. Existing deferred FKs require step/context cleanup.
# Protect finalized source and reference evidence against changes/replacement
# even when recursive_triggers is off, including collisions from another row.
for _action in ('UPDATE','DELETE','INSERT'):
    _name = 'v6_final_split_source_no_'+_action.lower()
    _predicates = []
    if _action != 'INSERT':
        _predicates.append('e.id=OLD.id')
    if _action != 'DELETE':
        _predicates.append('(e.id=NEW.id OR (e.engine_key=NEW.engine_key AND e.account_id=NEW.account_id AND e.idempotency_key=NEW.idempotency_key))')
    TRIGGERS[_name] = f"""CREATE TRIGGER {_name} BEFORE {_action} ON reserve_events
      WHEN EXISTS(SELECT 1 FROM reserve_events e JOIN v4_history_operation o ON o.reserve_id=e.id
        JOIN v4_history_finalized f ON f.operation_id=o.operation_id WHERE e.event_type IN ('split','merge') AND ({' OR '.join(_predicates)}))
      BEGIN SELECT RAISE(ABORT,'v6 split evidence immutable'); END"""
for _table in ('collateral_ledger_entries','demo_audit_events'):
    for _action in ('UPDATE','DELETE','INSERT'):
        _name = f'v6_final_split_{_table}_no_{_action.lower()}'
        _predicates = []
        if _action != 'INSERT':
            _predicates.append("(OLD.reference_type='reserve_event' AND OLD.reference_id=CAST(e.id AS TEXT))")
        if _action != 'DELETE':
            _predicates.append("(NEW.reference_type='reserve_event' AND NEW.reference_id=CAST(e.id AS TEXT))")
            _predicates.append(f"EXISTS(SELECT 1 FROM {_table} protected WHERE protected.id=NEW.id AND protected.reference_type='reserve_event' AND protected.reference_id=CAST(e.id AS TEXT))")
        TRIGGERS[_name] = f"""CREATE TRIGGER {_name} BEFORE {_action} ON {_table}
          WHEN EXISTS(SELECT 1 FROM reserve_events e JOIN v4_history_operation o ON o.reserve_id=e.id
            JOIN v4_history_finalized f ON f.operation_id=o.operation_id WHERE e.event_type IN ('split','merge') AND ({' OR '.join(_predicates)}))
          BEGIN SELECT RAISE(ABORT,'v6 split evidence immutable'); END"""


# The immutable operation ID namespace distinguishes new trusted BUY evidence
# from the legacy structural protocol. Keep legacy SQL compatibility, but
# never allow a new reservation's lifecycle to be changed without capture.
_final_buy = """SELECT 1 FROM order_collateral_events e
 JOIN v4_history_operation o ON o.source_type='order_collateral_event' AND o.collateral_id=e.id
 JOIN v4_history_finalized f ON f.operation_id=o.operation_id
 WHERE e.reservation_id={id} AND e.event_type='reserve' AND e.asset_type='point'
 AND substr(o.operation_id,1,7)='v6-buy-'"""
for _action, _ids in (('DELETE', ('OLD.id',)), ('INSERT', ('NEW.id',))):
    _name = 'v6_final_buy_reservation_no_' + _action.lower()
    _condition = ' OR '.join('EXISTS(' + _final_buy.format(id=i) + ')' for i in _ids)
    TRIGGERS[_name] = f"""CREATE TRIGGER {_name} BEFORE {_action} ON order_collateral_reservations
    WHEN {_condition} BEGIN SELECT RAISE(ABORT,'v6 finalized buy reservation immutable'); END"""
_buy_transition = f"""(
 (SELECT foreign_keys FROM pragma_foreign_keys)=1 AND {_release_same}
 AND OLD.status='reserved' AND OLD.version=0 AND OLD.remaining_collateral=OLD.collateral_amount
 AND OLD.released_collateral=0 AND OLD.consumed_collateral=0 AND OLD.release_reason IS NULL
 AND OLD.released_at IS NULL AND OLD.consumed_at IS NULL AND OLD.updated_at=OLD.created_at
 AND NEW.status='released' AND NEW.version=1 AND NEW.remaining_collateral=0
 AND NEW.consumed_collateral=0 AND NEW.released_collateral=OLD.collateral_amount
 AND EXISTS(SELECT 1 FROM v4_history_context c JOIN v4_history_operation o ON o.operation_id=c.operation_id
 JOIN order_collateral_events e ON e.id=c.source_id AND e.id=o.collateral_id
 JOIN v4_history_event ha ON ha.operation_id=o.operation_id AND ha.role='ORDER_AVAILABLE'
 JOIN v4_history_event hl ON hl.operation_id=o.operation_id AND hl.role='ORDER_LOCKED'
 JOIN point_accounts a ON a.account_id=OLD.account_id
 WHERE c.used=1 AND c.reservation_id=OLD.id AND c.account_id=OLD.account_id AND c.market_id=OLD.market_id
 AND (SELECT count(*) FROM v4_history_context)=1 AND o.source_type='order_collateral_event'
 AND substr(o.operation_id,1,7)='v6-buy-' AND e.reservation_id=OLD.id AND e.account_id=OLD.account_id
 AND e.engine_key=OLD.engine_key AND e.asset_type='point' AND e.asset_amount=OLD.collateral_amount
 AND e.event_type='release' AND e.release_reason IN ('cancelled','rejected')
 AND ha.delta=e.asset_amount AND hl.delta=-e.asset_amount
 AND ha.balance_after=e.available_after AND hl.balance_after=e.locked_after
 AND a.available_micro=e.available_after AND a.locked_micro=e.locked_after
 AND NEW.release_reason=e.release_reason AND NEW.updated_at=e.created_at AND NEW.released_at=e.created_at
 AND NOT EXISTS(SELECT 1 FROM v4_history_finalized WHERE operation_id=o.operation_id)))"""
TRIGGERS['v6_final_buy_reservation_no_update'] = f"""CREATE TRIGGER v6_final_buy_reservation_no_update BEFORE UPDATE ON order_collateral_reservations
 WHEN (EXISTS({_final_buy.format(id='OLD.id')}) OR EXISTS({_final_buy.format(id='NEW.id')}))
 AND NOT {_buy_transition} BEGIN SELECT RAISE(ABORT,'v6 finalized buy reservation immutable'); END"""
# Protect UNIQUE-key replacement, not only replacement with the same row ID.
TRIGGERS['v6_final_buy_source_no_replace'] = """CREATE TRIGGER v6_final_buy_source_no_replace BEFORE INSERT ON order_collateral_events
 WHEN EXISTS(SELECT 1 FROM order_collateral_events e JOIN v4_history_operation o ON o.collateral_id=e.id
 JOIN v4_history_finalized f ON f.operation_id=o.operation_id WHERE e.asset_type='point'
 AND (e.id=NEW.id OR (e.engine_key=NEW.engine_key AND e.account_id=NEW.account_id AND e.idempotency_key=NEW.idempotency_key)))
 BEGIN SELECT RAISE(ABORT,'v6 finalized buy source immutable'); END"""


# A different UNIQUE/primary-key target must not displace protected BUY rows
# through INSERT/UPDATE OR REPLACE even when the incoming reference differs.
for _table, _ref in (
    ('order_collateral_ledger_entries', 'protected.event_id=e.id'),
    ('demo_audit_events', "protected.reference_type='order_collateral_reservation' AND protected.reference_id=CAST(e.reservation_id AS TEXT) AND protected.event_type=CASE WHEN e.event_type='reserve' THEN 'v2_order_collateral_reserved' ELSE 'v2_order_collateral_'||e.release_reason END"),
):
    for _action in ('INSERT', 'UPDATE'):
        _name = f'v6_final_buy_{_table}_no_{_action.lower()}_conflict'
        TRIGGERS[_name] = f"""CREATE TRIGGER {_name} BEFORE {_action} ON {_table}
        WHEN EXISTS(SELECT 1 FROM {_table} protected JOIN order_collateral_events e ON {_ref}
         JOIN v4_history_operation o ON o.collateral_id=e.id JOIN v4_history_finalized f ON f.operation_id=o.operation_id
         WHERE e.asset_type='point' AND substr(o.operation_id,1,7)='v6-buy-' AND protected.id=NEW.id)
        BEGIN SELECT RAISE(ABORT,'v6 finalized buy evidence immutable'); END"""


# NORMAL A2: transaction-local admission and capture. No v2 admission may
# commit until a later stage implements command/manifest finalization.
TABLES['v6_order_pending'] = """CREATE TABLE v6_order_pending (
 reservation_id INTEGER PRIMARY KEY REFERENCES order_collateral_reservations(id),
 priority_seq INTEGER NOT NULL UNIQUE CHECK(typeof(priority_seq)='integer' AND priority_seq>0),
 guard INTEGER NOT NULL CHECK(guard=1),
 FOREIGN KEY(guard) REFERENCES v4_history_sentinel(guard) DEFERRABLE INITIALLY DEFERRED
)"""
TRIGGERS['v6_order_reservation_insert'] = """CREATE TRIGGER v6_order_reservation_insert BEFORE INSERT ON order_collateral_reservations
WHEN NEW.contract_version=2 OR EXISTS(SELECT 1 FROM v6_order_pending WHERE reservation_id=NEW.id)
BEGIN SELECT CASE WHEN (SELECT foreign_keys FROM pragma_foreign_keys)<>1
 OR NEW.contract_version<>2 OR EXISTS(SELECT 1 FROM v6_order_pending)
 OR EXISTS(SELECT 1 FROM order_collateral_reservations WHERE id=NEW.id)
 OR NEW.engine_key<>'collateralized_clob_v2' OR NEW.status<>'reserved' OR NEW.version<>0
 OR NEW.remaining_collateral<>NEW.collateral_amount OR NEW.consumed_collateral<>0 OR NEW.released_collateral<>0
 OR NEW.release_reason IS NOT NULL OR NEW.released_at IS NOT NULL OR NEW.consumed_at IS NOT NULL
 OR NEW.created_at<>NEW.updated_at OR NEW.quantity NOT BETWEEN 1 AND 1000000
 OR NOT EXISTS(SELECT 1 FROM point_accounts a JOIN collateral_markets m ON m.market_id=NEW.market_id
    JOIN market_reserves mr ON mr.market_id=m.market_id WHERE a.account_id=NEW.account_id
    AND a.owner_type='participant' AND a.owner_id=NEW.participant_id AND a.engine_key=NEW.engine_key
    AND m.engine_key=NEW.engine_key AND m.status='open' AND m.point_scale=10000)
 OR NOT EXISTS(SELECT 1 FROM v2_priority_sequence WHERE id=1 AND last_value<9223372036854775807)
 THEN RAISE(ABORT,'v6 order staging invalid') END; END"""
TRIGGERS['v6_order_pending_capture'] = """CREATE TRIGGER v6_order_pending_capture AFTER INSERT ON order_collateral_reservations
WHEN NEW.contract_version=2 BEGIN
 INSERT INTO v6_order_pending(reservation_id,priority_seq,guard) SELECT NEW.id,last_value+1,1 FROM v2_priority_sequence WHERE id=1;
END"""
TRIGGERS['v6_order_pending_insert'] = """CREATE TRIGGER v6_order_pending_insert BEFORE INSERT ON v6_order_pending
WHEN (SELECT foreign_keys FROM pragma_foreign_keys)<>1 OR EXISTS(SELECT 1 FROM v6_order_pending)
 OR NOT EXISTS(SELECT 1 FROM order_collateral_reservations r JOIN v2_priority_sequence p ON p.id=1
 WHERE r.id=NEW.reservation_id AND r.contract_version=2 AND r.status='reserved' AND r.version=0
 AND p.last_value<9223372036854775807 AND NEW.priority_seq=p.last_value+1)
BEGIN SELECT RAISE(ABORT,'v6 order pending invalid'); END"""
for _action in ('UPDATE','DELETE'):
    _name='v6_order_pending_no_'+_action.lower()
    TRIGGERS[_name]=f"CREATE TRIGGER {_name} BEFORE {_action} ON v6_order_pending BEGIN SELECT RAISE(ABORT,'v6 order pending immutable'); END"
    _name='v6_order_reservation_no_'+_action.lower()
    _new=" OR NEW.contract_version=2 OR EXISTS(SELECT 1 FROM v6_order_pending WHERE reservation_id=NEW.id)" if _action=='UPDATE' else ''
    TRIGGERS[_name]=f"CREATE TRIGGER {_name} BEFORE {_action} ON order_collateral_reservations WHEN OLD.contract_version=2{_new} BEGIN SELECT RAISE(ABORT,'v6 order reservation immutable'); END"
TRIGGERS['v6_order_priority_insert'] = """CREATE TRIGGER v6_order_priority_insert BEFORE INSERT ON v2_priority_sequence
WHEN NEW.last_value<>0 OR EXISTS(SELECT 1 FROM v2_priority_sequence)
BEGIN SELECT RAISE(ABORT,'v6 priority invalid'); END"""
TRIGGERS['v6_order_priority_update'] = """CREATE TRIGGER v6_order_priority_update BEFORE UPDATE ON v2_priority_sequence
WHEN (SELECT foreign_keys FROM pragma_foreign_keys)<>1 OR NEW.id<>OLD.id
 OR OLD.last_value>=9223372036854775807 OR typeof(NEW.last_value)<>'integer' OR NEW.last_value<>OLD.last_value+1
 OR NOT EXISTS(SELECT 1 FROM v6_order_pending p WHERE p.priority_seq=NEW.last_value
 AND NOT EXISTS(SELECT 1 FROM v2_orders o WHERE o.reservation_id=p.reservation_id))
BEGIN SELECT RAISE(ABORT,'v6 priority invalid'); END"""
TRIGGERS['v6_order_priority_delete'] = "CREATE TRIGGER v6_order_priority_delete BEFORE DELETE ON v2_priority_sequence BEGIN SELECT RAISE(ABORT,'v6 priority immutable'); END"
_order_identity = ' AND '.join(f'NEW.{k}=r.{k}' for k in ('engine_key','account_id','participant_id','market_id','side','outcome','quantity','limit_price_micro'))
TRIGGERS['v6_order_insert_guard'] = f"""CREATE TRIGGER v6_order_insert_guard BEFORE INSERT ON v2_orders
WHEN (SELECT foreign_keys FROM pragma_foreign_keys)<>1
 OR EXISTS(SELECT 1 FROM v2_orders WHERE id=NEW.id OR reservation_id=NEW.reservation_id OR priority_seq=NEW.priority_seq)
 OR NEW.status<>'OPEN' OR NEW.filled_quantity<>0 OR NEW.unfilled_quantity<>NEW.quantity OR NEW.fill_count<>0
 OR NEW.terminal_reason IS NOT NULL OR NEW.version<>0 OR NEW.updated_at_us<>NEW.created_at_us
 OR (NEW.expires_at_us IS NOT NULL AND NEW.expires_at_us<=NEW.created_at_us)
 OR NOT EXISTS(SELECT 1 FROM v6_order_pending p JOIN order_collateral_reservations r ON r.id=p.reservation_id
 JOIN v2_priority_sequence s ON s.id=1 WHERE p.reservation_id=NEW.reservation_id
 AND p.priority_seq=NEW.priority_seq AND s.last_value=p.priority_seq AND r.contract_version=2 AND {_order_identity})
BEGIN SELECT RAISE(ABORT,'v6 order staging invalid'); END"""
for _action in ('UPDATE','DELETE'):
    _name='v6_order_no_'+_action.lower()
    TRIGGERS[_name]=f"CREATE TRIGGER {_name} BEFORE {_action} ON v2_orders BEGIN SELECT RAISE(ABORT,'v6 staged order immutable'); END"
# An order source must belong to the exact pending reservation/order pair.
_v2_pending_reserve = """(r.contract_version=1 OR (r.contract_version=2 AND e.event_type='reserve'
 AND EXISTS(SELECT 1 FROM v6_order_pending pend JOIN v2_orders ord ON ord.reservation_id=pend.reservation_id
 WHERE pend.reservation_id=r.id AND ord.priority_seq=pend.priority_seq AND ord.status='OPEN')) )"""
for _name,_old in (
    ('v4_point_reserve_guard',"r.collateral_type='point' AND r.contract_version=1"),
    ('v6_step_source_guard',"r.contract_version=1 AND r.side='SELL' AND r.collateral_type='share'"),
    ('v4_draft_outcome_positions_no_update',"r.collateral_type='share' AND r.contract_version=1"),
):
    if TRIGGERS[_name].count(_old)!=1:
        raise RuntimeError('unexpected_order_guard_definition')
    TRIGGERS[_name]=TRIGGERS[_name].replace(_old,_old.replace('r.contract_version=1',_v2_pending_reserve),1)
TRIGGERS['v6_order_source_guard'] = """CREATE TRIGGER v6_order_source_guard BEFORE INSERT ON order_collateral_events
WHEN EXISTS(SELECT 1 FROM order_collateral_reservations WHERE id=NEW.reservation_id AND contract_version=2)
BEGIN SELECT CASE WHEN (SELECT foreign_keys FROM pragma_foreign_keys)<>1 OR NEW.event_type<>'reserve'
 OR EXISTS(SELECT 1 FROM order_collateral_events WHERE reservation_id=NEW.reservation_id OR id=NEW.id
 OR (engine_key=NEW.engine_key AND account_id=NEW.account_id AND idempotency_key=NEW.idempotency_key))
 OR NOT EXISTS(SELECT 1 FROM v6_order_pending p JOIN v2_orders o ON o.reservation_id=p.reservation_id
 JOIN order_collateral_reservations r ON r.id=p.reservation_id WHERE r.id=NEW.reservation_id
 AND r.engine_key=NEW.engine_key AND r.account_id=NEW.account_id AND r.collateral_type=NEW.asset_type
 AND r.collateral_amount=NEW.asset_amount AND r.created_at=NEW.created_at)
 THEN RAISE(ABORT,'v6 order source invalid') END; END"""
TRIGGERS['v6_order_finalize_unavailable'] = """CREATE TRIGGER v6_order_finalize_unavailable BEFORE INSERT ON v4_history_finalized
WHEN EXISTS(SELECT 1 FROM v4_history_operation o JOIN order_collateral_events e ON e.id=o.collateral_id
 JOIN order_collateral_reservations r ON r.id=e.reservation_id WHERE o.operation_id=NEW.operation_id AND r.contract_version=2)
BEGIN SELECT RAISE(ABORT,'v6 order finalize unavailable'); END"""
# No command or execution can be committed during capture-only development.
for _table in ('v2_command_results','v2_trades','v2_fills','v2_trade_ledger_entries'):
    _name='v6_order_'+_table+'_unavailable'
    TRIGGERS[_name]=f"CREATE TRIGGER {_name} BEFORE INSERT ON {_table} BEGIN SELECT RAISE(ABORT,'v6 order execution unavailable'); END"


# A3 admission only: command evidence and structural finalization. No terminal
# transition or trade is authorized by this stage. Hash verification is the
# trusted writer's responsibility, not a SQL cryptographic guarantee.
for _name, _needle, _event_alias in (
    ('v4_point_finalize_guard', 'r.contract_version=1', 's'),
    ('v6_sell_finalize_guard', "r.collateral_type='share' AND r.contract_version=1", 'e'),
):
    _sql = TRIGGERS[_name]
    assert _sql.count(_needle) == 1
    TRIGGERS[_name] = _sql.replace(_needle, _needle.replace('r.contract_version=1', _v2_pending_reserve.replace('e.event_type', _event_alias+'.event_type')), 1)

# Exact command structure; the event key is a separate legacy namespace.
# Place is the only command supported in this isolated admission stage.
_admission_join = """FROM v6_order_pending p JOIN v2_orders ord ON ord.reservation_id=p.reservation_id
 JOIN order_collateral_reservations r ON r.id=p.reservation_id
 JOIN order_collateral_events e ON e.reservation_id=r.id AND e.event_type='reserve'
 JOIN v4_history_operation op ON op.collateral_id=e.id AND op.source_type='order_collateral_event'"""
_admission_command = """cmd.engine_key=r.engine_key AND cmd.actor_id=r.participant_id
 AND cmd.operation='place' AND cmd.idempotency_key=e.idempotency_key AND cmd.payload_hash=e.payload_hash
 AND cmd.response_status=200 AND cmd.created_at_us=ord.created_at_us
 AND json_valid(cmd.response_json) AND json_type(cmd.response_json)='object'
 AND (SELECT count(*) FROM json_each(cmd.response_json))=6
 AND json_type(cmd.response_json,'$.order_id')='integer' AND json_extract(cmd.response_json,'$.order_id')=ord.id
 AND json_type(cmd.response_json,'$.reservation_id')='integer' AND json_extract(cmd.response_json,'$.reservation_id')=r.id
 AND json_extract(cmd.response_json,'$.status')='OPEN'
 AND json_type(cmd.response_json,'$.filled_quantity')='integer' AND json_extract(cmd.response_json,'$.filled_quantity')=0
 AND json_type(cmd.response_json,'$.unfilled_quantity')='integer' AND json_extract(cmd.response_json,'$.unfilled_quantity')=ord.quantity
 AND json_type(cmd.response_json,'$.trade_ids')='array' AND json_array_length(cmd.response_json,'$.trade_ids')=0"""
_admission_audit = """EXISTS(SELECT 1 FROM demo_audit_events au WHERE au.reference_type='order_collateral_reservation'
 AND au.reference_id=CAST(r.id AS TEXT) AND au.event_type='v2_order_collateral_reserved'
 AND au.user_id=r.participant_id AND au.request_id IS e.request_id AND json_valid(au.after_json)
 AND json_extract(au.after_json,'$.market_id')=r.market_id AND json_extract(au.after_json,'$.side')=r.side
 AND json_extract(au.after_json,'$.outcome')=r.outcome AND json_extract(au.after_json,'$.quantity')=r.quantity
 AND json_extract(au.after_json,'$.limit_price_micro')=r.limit_price_micro
 AND json_extract(au.after_json,'$.collateral_type')=r.collateral_type
 AND json_extract(au.after_json,'$.collateral_amount')=r.collateral_amount
 AND json_extract(au.after_json,'$.status')='reserved')
 AND (SELECT count(*) FROM demo_audit_events WHERE reference_type='order_collateral_reservation'
 AND reference_id=CAST(r.id AS TEXT) AND event_type='v2_order_collateral_reserved')=1"""
_admission_base = """r.contract_version=2 AND ord.status='OPEN' AND ord.version=0 AND r.version=0 AND r.status='reserved'
 AND e.engine_key=r.engine_key AND e.account_id=r.account_id AND e.asset_type=r.collateral_type
 AND e.asset_amount=r.collateral_amount AND e.created_at=r.created_at AND e.release_reason IS NULL
 AND substr(op.operation_id,1,9)='v6-order-' AND length(op.operation_id)=41
 AND substr(op.operation_id,10) NOT GLOB '*[^0-9a-f]*'
 AND (SELECT count(*) FROM order_collateral_events WHERE reservation_id=r.id)=1"""
TRIGGERS.pop('v6_order_v2_command_results_unavailable')
TRIGGERS['v6_order_command_insert'] = f"""CREATE TRIGGER v6_order_command_insert BEFORE INSERT ON v2_command_results
WHEN (SELECT foreign_keys FROM pragma_foreign_keys)<>1 OR EXISTS(SELECT 1 FROM v2_command_results
 WHERE id=NEW.id OR (engine_key=NEW.engine_key AND actor_id=NEW.actor_id AND operation=NEW.operation AND idempotency_key=NEW.idempotency_key))
 OR NOT EXISTS(SELECT 1 {_admission_join} JOIN v4_history_context c ON c.operation_id=op.operation_id
 WHERE {_admission_base} AND c.reservation_id=r.id AND c.source_id=e.id AND c.used=1
 AND {_admission_command.replace('cmd.', 'NEW.')} AND {_admission_audit}
 AND NOT EXISTS(SELECT 1 FROM v4_history_finalized WHERE operation_id=op.operation_id))
BEGIN SELECT RAISE(ABORT,'v6 order command invalid'); END"""
for _action in ('UPDATE','DELETE'):
    _name='v6_order_command_no_'+_action.lower()
    TRIGGERS[_name]=f"CREATE TRIGGER {_name} BEFORE {_action} ON v2_command_results BEGIN SELECT RAISE(ABORT,'v6 order command immutable'); END"
TRIGGERS['v6_order_finalize_unavailable'] = f"""CREATE TRIGGER v6_order_finalize_unavailable BEFORE INSERT ON v4_history_finalized
WHEN EXISTS(SELECT 1 FROM v4_history_operation o JOIN order_collateral_events e ON e.id=o.collateral_id
 JOIN order_collateral_reservations r ON r.id=e.reservation_id WHERE o.operation_id=NEW.operation_id AND r.contract_version=2)
 AND ((SELECT foreign_keys FROM pragma_foreign_keys)<>1 OR NOT EXISTS(SELECT 1 {_admission_join}
 JOIN v4_history_context c ON c.operation_id=op.operation_id JOIN v2_command_results cmd ON cmd.idempotency_key=e.idempotency_key
 WHERE op.operation_id=NEW.operation_id AND c.used=1 AND c.reservation_id=r.id AND c.source_id=e.id
 AND {_admission_base} AND {_admission_command} AND {_admission_audit}))
BEGIN SELECT RAISE(ABORT,'v6 order finalize unavailable'); END"""
TRIGGERS['v6_order_pending_no_delete'] = f"""CREATE TRIGGER v6_order_pending_no_delete BEFORE DELETE ON v6_order_pending
WHEN (SELECT foreign_keys FROM pragma_foreign_keys)<>1 OR NOT EXISTS(SELECT 1 {_admission_join}
 JOIN v4_history_finalized f ON f.operation_id=op.operation_id JOIN v2_command_results cmd ON cmd.idempotency_key=e.idempotency_key
 WHERE p.reservation_id=OLD.reservation_id AND {_admission_base} AND {_admission_command} AND {_admission_audit}
 AND NOT EXISTS(SELECT 1 FROM v4_history_context WHERE operation_id=op.operation_id)
 AND NOT EXISTS(SELECT 1 FROM v6_history_step WHERE operation_id=op.operation_id))
BEGIN SELECT RAISE(ABORT,'v6 order pending immutable'); END"""
# Prevent replacement of a finalized version-2 reservation with a legacy row.
TRIGGERS['v6_order_reservation_insert'] = TRIGGERS['v6_order_reservation_insert'].replace(
 'WHEN NEW.contract_version=2 OR', 'WHEN NEW.contract_version=2 OR EXISTS(SELECT 1 FROM order_collateral_reservations WHERE id=NEW.id AND contract_version=2) OR',1)
TRIGGERS['v6_order_reservation_no_update'] = TRIGGERS['v6_order_reservation_no_update'].replace(
 'WHEN OLD.contract_version=2', 'WHEN EXISTS(SELECT 1 FROM order_collateral_reservations WHERE id=NEW.id AND contract_version=2) OR OLD.contract_version=2',1)
# Protect finalized admission evidence against conflicts on incoming IDs and
# UNIQUE keys, including UPDATE OR REPLACE from a different row.
for _table, _link, _conflict in (
 ('order_collateral_events', 'protected.id=e.id', '(protected.id=NEW.id OR (protected.engine_key=NEW.engine_key AND protected.account_id=NEW.account_id AND protected.idempotency_key=NEW.idempotency_key))'),
 ('order_collateral_ledger_entries', 'protected.event_id=e.id', '(protected.id=NEW.id OR (protected.event_id=NEW.event_id AND protected.balance_bucket=NEW.balance_bucket))'),
 ('demo_audit_events', "protected.reference_type='order_collateral_reservation' AND protected.reference_id=CAST(e.reservation_id AS TEXT) AND protected.event_type='v2_order_collateral_reserved'", 'protected.id=NEW.id'),
):
    for _action in ('INSERT','UPDATE'):
        _name=f'v6_admission_{_table}_{_action.lower()}_conflict'
        TRIGGERS[_name]=f"""CREATE TRIGGER {_name} BEFORE {_action} ON {_table}
        WHEN EXISTS(SELECT 1 FROM {_table} protected JOIN order_collateral_events e ON {_link}
        JOIN order_collateral_reservations r ON r.id=e.reservation_id AND r.contract_version=2
        JOIN v4_history_operation op ON op.collateral_id=e.id JOIN v4_history_finalized f ON f.operation_id=op.operation_id
        WHERE {_conflict}) BEGIN SELECT RAISE(ABORT,'v6 order evidence immutable'); END"""


# Prevent moving unrelated evidence onto a finalized version-2 reference.
for _table, _new_ref in (
 ('order_collateral_events', 'NEW.reservation_id=r.id'),
 ('order_collateral_ledger_entries', 'NEW.event_id=e.id OR NEW.reservation_id=r.id'),
 ('demo_audit_events', "NEW.reference_type='order_collateral_reservation' AND NEW.reference_id=CAST(r.id AS TEXT)"),
):
    for _action in ('INSERT','UPDATE'):
        if _table=='order_collateral_events' and _action=='INSERT':
            continue
        _name=f'v6_admission_{_table}_{_action.lower()}_reference'
        TRIGGERS[_name]=f"""CREATE TRIGGER {_name} BEFORE {_action} ON {_table}
        WHEN EXISTS(SELECT 1 FROM order_collateral_events e JOIN order_collateral_reservations r ON r.id=e.reservation_id AND r.contract_version=2
        JOIN v4_history_operation op ON op.collateral_id=e.id JOIN v4_history_finalized f ON f.operation_id=op.operation_id
        WHERE {_new_ref}) BEGIN SELECT RAISE(ABORT,'v6 order evidence immutable'); END"""


# A3 terminal: only pristine (unfilled) version-2 orders. The pending row
# is a deferred FK sentinel, not an authorization token. SQL proves structure;
# the trusted writer verifies authentication, payload and audit hashes.
TABLES['v6_order_terminal_pending'] = """CREATE TABLE v6_order_terminal_pending (
 order_id INTEGER PRIMARY KEY REFERENCES v2_orders(id),
 reason TEXT NOT NULL CHECK(reason IN ('cancelled','rejected','expired')),
 actor_id TEXT NOT NULL, event_key TEXT NOT NULL, payload_hash TEXT NOT NULL CHECK(length(payload_hash)=64 AND payload_hash NOT GLOB '*[^0-9a-f]*'),
 terminal_at_us INTEGER NOT NULL CHECK(typeof(terminal_at_us)='integer' AND terminal_at_us>=0),
 terminal_at TEXT NOT NULL, guard INTEGER NOT NULL CHECK(guard=1),
 FOREIGN KEY(guard) REFERENCES v4_history_sentinel(guard) DEFERRABLE INITIALLY DEFERRED
)"""
_terminal_open = """ord.status='OPEN' AND ord.version=0 AND ord.filled_quantity=0 AND ord.fill_count=0
 AND ord.unfilled_quantity=ord.quantity AND ord.terminal_reason IS NULL AND ord.created_at_us=ord.updated_at_us
 AND r.contract_version=2 AND r.status='reserved' AND r.version=0 AND r.remaining_collateral=r.collateral_amount
 AND r.consumed_collateral=0 AND r.released_collateral=0 AND r.release_reason IS NULL AND r.released_at IS NULL
 AND r.consumed_at IS NULL AND r.created_at=r.updated_at"""
_terminal_prior = """EXISTS(SELECT 1 FROM order_collateral_events pe JOIN v4_history_operation po ON po.collateral_id=pe.id
 JOIN v4_history_finalized pf ON pf.operation_id=po.operation_id
 WHERE pe.reservation_id=r.id AND pe.event_type='reserve' AND substr(po.operation_id,1,9)='v6-order-'
 AND po.source_type='order_collateral_event')"""
_terminal_actor = """((p.reason='cancelled' AND p.actor_id=ord.participant_id)
 OR (p.reason='rejected' AND p.actor_id='admin:legacy')
 OR (p.reason='expired' AND p.actor_id='sys:expiry' AND ord.expires_at_us IS NOT NULL
 AND p.terminal_at_us>=ord.expires_at_us AND p.event_key='sys:expire:'||ord.id||':'||ord.expires_at_us))
 AND (p.reason='expired' OR (length(p.event_key) BETWEEN 1 AND 128 AND substr(p.event_key,1,4)<>'sys:'))
 AND p.terminal_at_us>=ord.created_at_us"""
_terminal_status = "CASE p.reason WHEN 'cancelled' THEN 'CANCELLED' WHEN 'rejected' THEN 'REJECTED' WHEN 'expired' THEN 'EXPIRED' END"
TRIGGERS['v6_terminal_pending_insert'] = f"""CREATE TRIGGER v6_terminal_pending_insert BEFORE INSERT ON v6_order_terminal_pending
WHEN (SELECT foreign_keys FROM pragma_foreign_keys)<>1 OR EXISTS(SELECT 1 FROM v6_order_terminal_pending)
 OR EXISTS(SELECT 1 FROM v6_order_pending) OR EXISTS(SELECT 1 FROM v4_history_context)
 OR NOT EXISTS(SELECT 1 FROM v2_orders ord JOIN order_collateral_reservations r ON r.id=ord.reservation_id
 WHERE ord.id=NEW.order_id AND {_terminal_open} AND {_terminal_prior}
 AND {_terminal_actor.replace('p.','NEW.')}
 AND (SELECT count(*) FROM order_collateral_events WHERE reservation_id=r.id)=1)
BEGIN SELECT RAISE(ABORT,'v6 terminal pending invalid'); END"""
TRIGGERS['v6_terminal_pending_update'] = """CREATE TRIGGER v6_terminal_pending_update BEFORE UPDATE ON v6_order_terminal_pending BEGIN SELECT RAISE(ABORT,'v6 terminal pending immutable'); END"""
# A new admission cannot overlap a terminal protocol.
TRIGGERS['v6_order_pending_insert'] = TRIGGERS['v6_order_pending_insert'].replace('OR EXISTS(SELECT 1 FROM v6_order_pending)', 'OR EXISTS(SELECT 1 FROM v6_order_terminal_pending) OR EXISTS(SELECT 1 FROM v6_order_pending)',1)
_terminal_event_match = """e.reservation_id=r.id AND e.event_type='release' AND e.release_reason=p.reason
 AND e.account_id=r.account_id AND e.engine_key=r.engine_key AND e.asset_type=r.collateral_type
 AND e.asset_amount=r.collateral_amount AND e.idempotency_key=p.event_key AND e.payload_hash=p.payload_hash
 AND e.created_at=p.terminal_at"""
_terminal_link = """FROM v6_order_terminal_pending p JOIN v2_orders ord ON ord.id=p.order_id
 JOIN order_collateral_reservations r ON r.id=ord.reservation_id"""
_terminal_route = f"""(r.contract_version=2 AND EXISTS(SELECT 1 FROM v6_order_terminal_pending p JOIN v2_orders ord ON ord.id=p.order_id
 WHERE ord.reservation_id=r.id AND {_terminal_event_match} AND {_terminal_actor}))"""
# Retain all legacy restrictions, add exact version-2 candidate/finalized alternatives.
_terminal_candidate = _release_candidate.replace("e.release_reason IN ('cancelled','rejected')", "e.release_reason IN ('cancelled','rejected','expired')").replace('r.contract_version=1', 'r.contract_version=2').replace('NOT EXISTS(SELECT 1 FROM v2_orders linked WHERE linked.reservation_id=r.id)', _terminal_route + " AND EXISTS(SELECT 1 FROM v2_orders ord WHERE ord.reservation_id=r.id AND ord.status='OPEN' AND ord.version=0 AND ord.filled_quantity=0 AND ord.fill_count=0)")
_terminal_final = _release_final.replace("e.release_reason IN ('cancelled','rejected')", "e.release_reason IN ('cancelled','rejected','expired')").replace('r.contract_version=1', 'r.contract_version=2').replace('NOT EXISTS(SELECT 1 FROM v2_orders linked WHERE linked.reservation_id=r.id)', _terminal_route + " AND EXISTS(SELECT 1 FROM v2_orders ord WHERE ord.reservation_id=r.id AND ord.version=1 AND ord.terminal_reason=e.release_reason)")
for _name in ('v4_draft_outcome_positions_no_update','v6_step_source_guard','v6_step_no_update','v6_final_sell_reservation_no_update','v6_share_event_guard'):
    assert TRIGGERS[_name].count(_release_candidate)==1
    TRIGGERS[_name]=TRIGGERS[_name].replace(_release_candidate, f'({_release_candidate} OR {_terminal_candidate})',1)
TRIGGERS['v6_sell_finalize_guard']=TRIGGERS['v6_sell_finalize_guard'].replace(_release_final, f'({_release_final} OR {_terminal_final})',1)
for _name in ('v4_point_reserve_guard','v4_draft_outcome_positions_no_update','v6_step_source_guard','v6_sell_finalize_guard','v4_point_finalize_guard'):
    _alias='s' if _name=='v4_point_finalize_guard' else 'e'
    _needle=_v2_pending_reserve.replace('e.event_type',_alias+'.event_type')
    assert TRIGGERS[_name].count(_needle)==1
    _route=_terminal_route.replace('e.',_alias+'.')
    TRIGGERS[_name]=TRIGGERS[_name].replace(_needle,f'({_needle} OR {_route})',1)
for _name,_alias in (('v4_point_reserve_guard','e'),('v4_point_finalize_guard','s')):
    _needle=f"{_alias}.release_reason IN ('cancelled','rejected')"
    assert TRIGGERS[_name].count(_needle)==1
    TRIGGERS[_name]=TRIGGERS[_name].replace(_needle,f"({_needle} OR (r.contract_version=2 AND {_alias}.release_reason='expired'))",1)
# Existing share finalization uses legacy owner attribution. Only the linked
# order release permits the authenticated technical actor instead.
TRIGGERS['v6_sell_finalize_guard']=TRIGGERS['v6_sell_finalize_guard'].replace("WHEN e.release_reason='rejected' THEN 'v2_order_collateral_rejected' END", "WHEN e.release_reason='rejected' THEN 'v2_order_collateral_rejected' WHEN e.release_reason='expired' AND r.contract_version=2 THEN 'v2_order_collateral_expired' END",1).replace('au.user_id=r.participant_id AND au.request_id IS e.request_id', "(au.user_id=r.participant_id OR (r.contract_version=2 AND e.event_type='release' AND EXISTS(SELECT 1 FROM v6_order_terminal_pending p JOIN v2_orders ord ON ord.id=p.order_id WHERE ord.reservation_id=r.id AND au.user_id=p.actor_id))) AND au.request_id IS e.request_id",1)
# Permit exactly one release source in the pending protocol. Retain the original
# guard for reserve, and block all other version-2 sources.
_old_source=TRIGGERS['v6_order_source_guard']
_terminal_source_insert=f"""EXISTS(SELECT 1 {_terminal_link} WHERE r.id=NEW.reservation_id AND {_terminal_open}
 AND {_terminal_actor} AND {_terminal_event_match.replace('e.','NEW.')} AND {_terminal_prior}
 AND (SELECT count(*) FROM order_collateral_events WHERE reservation_id=r.id)=1
 AND NOT EXISTS(SELECT 1 FROM order_collateral_events WHERE id=NEW.id OR (engine_key=NEW.engine_key AND account_id=NEW.account_id AND idempotency_key=NEW.idempotency_key)))"""
TRIGGERS['v6_order_source_guard']=_old_source.replace('BEGIN SELECT CASE WHEN', f'AND NOT ((SELECT foreign_keys FROM pragma_foreign_keys)=1 AND {_terminal_source_insert})\nBEGIN SELECT CASE WHEN',1)
# Release requires the original event plus the exact two captured history rows.
_terminal_capture = f"""FROM v6_order_terminal_pending p JOIN v2_orders ord ON ord.id=p.order_id
 JOIN order_collateral_reservations r ON r.id=ord.reservation_id
 JOIN order_collateral_events e ON e.reservation_id=r.id AND e.event_type='release'
 JOIN v4_history_operation op ON op.collateral_id=e.id AND op.source_type='order_collateral_event'
 JOIN v4_history_context c ON c.operation_id=op.operation_id
 JOIN v4_history_event ha ON ha.operation_id=op.operation_id AND ha.role='ORDER_AVAILABLE'
 JOIN v4_history_event hl ON hl.operation_id=op.operation_id AND hl.role='ORDER_LOCKED'"""
_terminal_captured = f"""{_terminal_event_match} AND {_terminal_actor} AND {_terminal_prior.replace("po.source_type=", "po.generation_id=op.generation_id AND po.source_type=")}
 AND c.reservation_id=r.id AND c.source_id=e.id AND c.account_id=r.account_id AND c.market_id=r.market_id
 AND substr(op.operation_id,1,12)='v6-terminal-' AND length(op.operation_id)=44 AND substr(op.operation_id,13) NOT GLOB '*[^0-9a-f]*'
 AND (SELECT count(*) FROM v4_history_context)=1
 AND (SELECT count(*) FROM v4_history_event WHERE operation_id=op.operation_id)=2
 AND ha.balance_before=e.available_before AND ha.balance_after=e.available_after AND ha.delta=e.asset_amount
 AND hl.balance_before=e.locked_before AND hl.balance_after=e.locked_after AND hl.delta=-e.asset_amount
 AND ((r.side='BUY' AND c.used=1) OR (r.side='SELL' AND EXISTS(SELECT 1 FROM v6_history_step s WHERE s.operation_id=op.operation_id AND s.used=1)))
 AND (SELECT count(*) FROM order_collateral_events WHERE reservation_id=r.id)=2"""
_terminal_same_r=' AND '.join(f'NEW.{k} IS OLD.{k}' for k in ('id','engine_key','account_id','participant_id','market_id','side','outcome','quantity','limit_price_micro','collateral_type','collateral_amount','created_at','contract_version','consumed_at'))
_terminal_r_transition=f"""(SELECT foreign_keys FROM pragma_foreign_keys)=1 AND {_terminal_same_r}
 AND OLD.contract_version=2 AND OLD.status='reserved' AND OLD.version=0 AND OLD.remaining_collateral=OLD.collateral_amount
 AND NEW.status='released' AND NEW.version=1 AND NEW.remaining_collateral=0 AND NEW.consumed_collateral=0 AND NEW.released_collateral=OLD.collateral_amount
 AND EXISTS(SELECT 1 {_terminal_capture} WHERE r.id=OLD.id AND {_terminal_open} AND {_terminal_captured}
 AND NEW.release_reason=p.reason AND NEW.released_at=p.terminal_at AND NEW.updated_at=p.terminal_at
 AND NOT EXISTS(SELECT 1 FROM v4_history_finalized WHERE operation_id=op.operation_id))"""
_s=TRIGGERS['v6_order_reservation_no_update']; _prefix,_cond=_s.split(' WHEN ',1); _cond,_body=_cond.split(' BEGIN ',1)
TRIGGERS['v6_order_reservation_no_update']=f'{_prefix} WHEN ({_cond}) AND NOT ({_terminal_r_transition}) BEGIN {_body}'
_terminal_same_o=' AND '.join(f'NEW.{k} IS OLD.{k}' for k in ('id','reservation_id','engine_key','account_id','participant_id','market_id','side','outcome','quantity','filled_quantity','unfilled_quantity','fill_count','limit_price_micro','priority_seq','expires_at_us','created_at_us'))
_terminal_released = """r.contract_version=2 AND r.status='released' AND r.version=1 AND r.remaining_collateral=0
 AND r.consumed_collateral=0 AND r.released_collateral=r.collateral_amount AND r.release_reason=p.reason
 AND r.released_at=p.terminal_at AND r.updated_at=p.terminal_at AND r.consumed_at IS NULL"""
TRIGGERS['v6_order_no_update']=f"""CREATE TRIGGER v6_order_no_update BEFORE UPDATE ON v2_orders
WHEN NOT ((SELECT foreign_keys FROM pragma_foreign_keys)=1 AND {_terminal_same_o} AND OLD.status='OPEN' AND OLD.version=0
 AND OLD.filled_quantity=0 AND OLD.fill_count=0 AND NEW.version=1
 AND EXISTS(SELECT 1 {_terminal_capture} WHERE ord.id=OLD.id AND {_terminal_released} AND {_terminal_captured}
 AND NEW.status={_terminal_status} AND NEW.terminal_reason=p.reason AND NEW.updated_at_us=p.terminal_at_us
 AND NOT EXISTS(SELECT 1 FROM v4_history_finalized WHERE operation_id=op.operation_id)))
BEGIN SELECT RAISE(ABORT,'v6 staged order immutable'); END"""
# Allow new ledger/audit evidence only against the active release, not prior
# finalized rows. The original conflict guards remain in force.
for _table,_predicate in (
 ('order_collateral_ledger_entries', "NEW.event_id=e.id AND NEW.reservation_id=r.id AND NEW.account_id=r.account_id AND NEW.market_id=r.market_id AND NEW.outcome=r.outcome AND NEW.engine_key=r.engine_key AND NEW.asset_type=r.collateral_type AND NEW.created_at=e.created_at AND NEW.request_id IS e.request_id AND NOT EXISTS(SELECT 1 FROM order_collateral_ledger_entries l WHERE l.id=NEW.id OR (l.event_id=NEW.event_id AND l.balance_bucket=NEW.balance_bucket)) AND ((NEW.balance_bucket='available' AND NEW.balance_before=e.available_before AND NEW.balance_after=e.available_after AND NEW.delta=e.asset_amount) OR (NEW.balance_bucket='locked' AND NEW.balance_before=e.locked_before AND NEW.balance_after=e.locked_after AND NEW.delta=-e.asset_amount))"),
 ('demo_audit_events', "NEW.reference_type='order_collateral_reservation' AND NEW.reference_id=CAST(r.id AS TEXT) AND NEW.event_type='v2_order_collateral_'||p.reason AND NEW.user_id=p.actor_id AND NEW.request_id IS e.request_id AND NOT EXISTS(SELECT 1 FROM demo_audit_events au WHERE au.id=NEW.id OR (au.reference_type=NEW.reference_type AND au.reference_id=NEW.reference_id AND au.event_type=NEW.event_type))"),
):
    _name=f'v6_admission_{_table}_insert_reference'
    TRIGGERS[_name]=TRIGGERS[_name].replace('BEGIN SELECT RAISE', f'AND NOT EXISTS(SELECT 1 {_terminal_capture} WHERE {_terminal_event_match} AND {_predicate} AND NOT EXISTS(SELECT 1 FROM v4_history_finalized WHERE operation_id=op.operation_id)) BEGIN SELECT RAISE',1)
# Protect terminal audit rows against ID replacement and all update/delete,
# including the expiry type which legacy protection did not recognize.
for _action in ('INSERT','UPDATE','DELETE'):
    _ref='NEW.id' if _action=='INSERT' else 'OLD.id' if _action=='DELETE' else 'OLD.id OR au.id=NEW.id'
    _name=f'v6_terminal_audit_{_action.lower()}_immutable'
    TRIGGERS[_name]=f"""CREATE TRIGGER {_name} BEFORE {_action} ON demo_audit_events
    WHEN EXISTS(SELECT 1 FROM demo_audit_events au JOIN order_collateral_events e ON au.reference_type='order_collateral_reservation'
    AND au.reference_id=CAST(e.reservation_id AS TEXT) AND au.event_type='v2_order_collateral_'||e.release_reason
    JOIN order_collateral_reservations r ON r.id=e.reservation_id AND r.contract_version=2
    JOIN v4_history_operation op ON op.collateral_id=e.id JOIN v4_history_finalized f ON f.operation_id=op.operation_id
    WHERE (au.id={_ref})) BEGIN SELECT RAISE(ABORT,'v6 terminal audit immutable'); END"""
_terminal_audit = """EXISTS(SELECT 1 FROM demo_audit_events au WHERE au.reference_type='order_collateral_reservation'
 AND au.reference_id=CAST(r.id AS TEXT) AND au.event_type='v2_order_collateral_'||p.reason AND au.user_id=p.actor_id
 AND au.request_id IS e.request_id AND json_valid(au.after_json)
 AND json_extract(au.after_json,'$.status')='released' AND json_extract(au.after_json,'$.release_reason')=p.reason
 AND json_extract(au.after_json,'$.order_id')=ord.id AND json_extract(au.after_json,'$.actor_id')=p.actor_id
 AND json_extract(au.after_json,'$.released_collateral')=e.asset_amount)
 AND (SELECT count(*) FROM demo_audit_events WHERE reference_type='order_collateral_reservation' AND reference_id=CAST(r.id AS TEXT) AND event_type='v2_order_collateral_'||p.reason)=1"""
_terminal_command = f"""cmd.engine_key=r.engine_key AND cmd.actor_id=p.actor_id AND cmd.operation=CASE p.reason WHEN 'cancelled' THEN 'cancel' WHEN 'rejected' THEN 'reject' END
 AND cmd.idempotency_key=p.event_key AND cmd.payload_hash=p.payload_hash AND cmd.response_status=200 AND cmd.created_at_us=p.terminal_at_us
 AND json_valid(cmd.response_json) AND json_type(cmd.response_json)='object' AND (SELECT count(*) FROM json_each(cmd.response_json))=7
 AND json_type(cmd.response_json,'$.order_id')='integer' AND json_extract(cmd.response_json,'$.order_id')=ord.id
 AND json_type(cmd.response_json,'$.reservation_id')='integer' AND json_extract(cmd.response_json,'$.reservation_id')=r.id
 AND json_extract(cmd.response_json,'$.status')={_terminal_status}
 AND json_extract(cmd.response_json,'$.terminal_reason')=p.reason AND json_type(cmd.response_json,'$.filled_quantity')='integer' AND json_extract(cmd.response_json,'$.filled_quantity')=0
 AND json_type(cmd.response_json,'$.unfilled_quantity')='integer' AND json_extract(cmd.response_json,'$.unfilled_quantity')=ord.quantity
 AND json_type(cmd.response_json,'$.released_collateral')='integer' AND json_extract(cmd.response_json,'$.released_collateral')=e.asset_amount"""
_terminal_order_final=f"ord.status={_terminal_status} AND ord.version=1 AND ord.terminal_reason=p.reason AND ord.updated_at_us=p.terminal_at_us AND ord.filled_quantity=0 AND ord.fill_count=0 AND ord.unfilled_quantity=ord.quantity"
_terminal_final_base=f"{_terminal_released} AND {_terminal_order_final} AND {_terminal_event_match} AND {_terminal_actor} AND {_terminal_audit}"
_terminal_command_exists=f"(p.reason='expired' OR EXISTS(SELECT 1 FROM v2_command_results cmd WHERE {_terminal_command}))"
_terminal_cmd_insert=f"EXISTS(SELECT 1 {_terminal_capture} WHERE {_terminal_captured} AND {_terminal_final_base} AND c.used=1 AND p.reason<>'expired' AND {_terminal_command.replace('cmd.','NEW.')} AND NOT EXISTS(SELECT 1 FROM v4_history_finalized WHERE operation_id=op.operation_id))"
# Wrap existing admission-only NOT EXISTS as an OR with exact terminal evidence.
_s=TRIGGERS['v6_order_command_insert']; _start=_s.index(' OR NOT EXISTS(SELECT 1 '+_admission_join); _end=_s.index('\nBEGIN SELECT RAISE',_start)
TRIGGERS['v6_order_command_insert']=_s[:_start]+' OR (NOT '+_s[_start+8:_end]+' AND NOT '+_terminal_cmd_insert+')'+_s[_end:]
# The generic point/share finalize triggers still validate history and ledger.
_terminal_finalize=f"EXISTS(SELECT 1 {_terminal_capture} WHERE op.operation_id=NEW.operation_id AND {_terminal_captured} AND {_terminal_final_base} AND c.used=1 AND {_terminal_command_exists})"
_s=TRIGGERS['v6_order_finalize_unavailable']; _start=_s.index(' OR NOT EXISTS(SELECT 1 '+_admission_join); _end=_s.index('\nBEGIN SELECT RAISE',_start)
# Existing outer parentheses enclose foreign_keys OR NOT EXISTS(...).
TRIGGERS['v6_order_finalize_unavailable']=_s[:_start]+' OR (NOT '+_s[_start+8:_end-1]+' AND NOT '+_terminal_finalize+'))'+_s[_end:]
_terminal_done=f"EXISTS(SELECT 1 {_terminal_link} JOIN order_collateral_events e ON e.reservation_id=r.id AND e.event_type='release' JOIN v4_history_operation op ON op.collateral_id=e.id JOIN v4_history_finalized f ON f.operation_id=op.operation_id WHERE p.order_id=OLD.order_id AND {_terminal_final_base} AND {_terminal_command_exists} AND NOT EXISTS(SELECT 1 FROM v4_history_context WHERE operation_id=op.operation_id) AND NOT EXISTS(SELECT 1 FROM v6_history_step WHERE operation_id=op.operation_id))"
TRIGGERS['v6_terminal_pending_delete']=f"""CREATE TRIGGER v6_terminal_pending_delete BEFORE DELETE ON v6_order_terminal_pending
WHEN (SELECT foreign_keys FROM pragma_foreign_keys)<>1 OR NOT {_terminal_done} BEGIN SELECT RAISE(ABORT,'v6 terminal pending immutable'); END"""


# NORMAL B2a: transaction-local first-fill sources. No balance or lifecycle
# mutation, no trade finalization, and no path to delete the deferred guard.
TABLES['v6_normal_trade_pending'] = """CREATE TABLE v6_normal_trade_pending (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    guard INTEGER NOT NULL CHECK(guard=1),
    generation_id TEXT NOT NULL REFERENCES v4_history_generation(generation_id),
    maker_order_id INTEGER NOT NULL REFERENCES v2_orders(id),
    taker_order_id INTEGER NOT NULL REFERENCES v2_orders(id),
    created_at_us INTEGER NOT NULL CHECK(typeof(created_at_us)='integer' AND created_at_us>=0),
    created_at TEXT NOT NULL CHECK(length(created_at)>0),
    CHECK(maker_order_id<>taker_order_id),
    FOREIGN KEY(guard) REFERENCES v4_history_sentinel(guard) DEFERRABLE INITIALLY DEFERRED
)"""
# Derive source identities and deltas from live rows, not from caller-provided
# financial values. The trusted Python primitive verifies the whole snapshot.
_normal_pair_join = """ JOIN v2_orders m ON m.id=p.maker_order_id
 JOIN v2_orders t ON t.id=p.taker_order_id
 JOIN v2_orders b ON b.id=CASE m.side WHEN 'BUY' THEN m.id ELSE t.id END
 JOIN v2_orders s ON s.id=CASE m.side WHEN 'SELL' THEN m.id ELSE t.id END
 JOIN order_collateral_reservations br ON br.id=b.reservation_id
 JOIN order_collateral_reservations sr ON sr.id=s.reservation_id
 JOIN point_accounts bp ON bp.account_id=b.account_id
 JOIN point_accounts sp ON sp.account_id=s.account_id
 JOIN outcome_positions bs ON bs.account_id=b.account_id AND bs.market_id=b.market_id AND bs.outcome=b.outcome
 JOIN outcome_positions ss ON ss.account_id=s.account_id AND ss.market_id=s.market_id AND ss.outcome=s.outcome
 JOIN collateral_markets cm ON cm.market_id=m.market_id
 JOIN market_reserves mr ON mr.market_id=cm.market_id"""
_normal_q = 'min(m.unfilled_quantity,t.unfilled_quantity)'
_normal_price = 'm.limit_price_micro'
_normal_buy_amount = f'({_normal_q}*b.limit_price_micro)'
_normal_refund = f'({_normal_q}*(b.limit_price_micro-{_normal_price}))'
_normal_proceeds = f'({_normal_q}*{_normal_price})'
_normal_open = """m.priority_seq<t.priority_seq AND EXISTS(SELECT 1 FROM prediction_engines WHERE engine_key=m.engine_key AND status='available')
 AND m.side<>t.side AND m.market_id=t.market_id AND m.outcome=t.outcome
 AND m.participant_id<>t.participant_id AND m.account_id<>t.account_id
 AND b.limit_price_micro>=s.limit_price_micro AND cm.status='open'
 AND p.created_at_us>=m.updated_at_us AND p.created_at_us>=t.updated_at_us
 AND (m.expires_at_us IS NULL OR p.created_at_us<m.expires_at_us)
 AND (t.expires_at_us IS NULL OR p.created_at_us<t.expires_at_us)"""
for _ord,_res,_point in (('b','br','bp'),('s','sr','sp')):
    _unit = f"(CASE {_ord}.side WHEN 'BUY' THEN {_ord}.limit_price_micro ELSE 1 END)"
    _normal_open += f""" AND {_ord}.version={_ord}.fill_count AND {_ord}.terminal_reason IS NULL
 AND {_ord}.fill_count BETWEEN 0 AND 999 AND {_ord}.unfilled_quantity>0
 AND ({_ord}.fill_count<999 OR {_ord}.unfilled_quantity={_normal_q})
 AND {_ord}.unfilled_quantity={_ord}.quantity-{_ord}.filled_quantity
 AND (({_ord}.status='OPEN' AND {_ord}.fill_count=0 AND {_ord}.filled_quantity=0
       AND {_ord}.updated_at_us={_ord}.created_at_us AND {_res}.updated_at={_res}.created_at)
      OR ({_ord}.status='PARTIALLY_FILLED' AND {_ord}.fill_count BETWEEN 1 AND {_ord}.filled_quantity))
 AND {_res}.contract_version=2 AND {_res}.status='reserved' AND {_res}.version={_ord}.fill_count
 AND {_res}.remaining_collateral={_ord}.unfilled_quantity*{_unit}
 AND {_res}.consumed_collateral={_ord}.filled_quantity*{_unit}
 AND {_res}.collateral_amount={_ord}.quantity*{_unit} AND {_res}.released_collateral=0
 AND (EXISTS(SELECT 1 FROM demo_users WHERE user_id={_ord}.participant_id) OR
      EXISTS(SELECT 1 FROM user_accounts WHERE participant_id={_ord}.participant_id AND account_status='active'))
 AND {_point}.engine_key={_ord}.engine_key AND {_point}.owner_type='participant' AND {_point}.owner_id={_ord}.participant_id
 AND EXISTS(SELECT 1 FROM order_collateral_events ce JOIN v4_history_operation ho ON ho.collateral_id=ce.id
 JOIN v4_history_finalized hf ON hf.operation_id=ho.operation_id
 WHERE ce.reservation_id={_res}.id AND ce.event_type='reserve' AND ho.generation_id=p.generation_id)"""
    for _column in ('engine_key','account_id','participant_id','market_id','side','outcome','quantity','limit_price_micro'):
        _normal_open += f' AND {_ord}.{_column}={_res}.{_column}'
_normal_open += f""" AND bp.locked_micro>={_normal_buy_amount} AND ss.locked_shares>={_normal_q}
 AND bp.available_micro<=9223372036854775807-{_normal_refund}
 AND sp.available_micro<=9223372036854775807-{_normal_proceeds}
 AND bs.available_shares<=9223372036854775807-{_normal_q}
 AND bp.version<9223372036854775807 AND sp.version<9223372036854775807
 AND bs.version<9223372036854775807 AND ss.version<9223372036854775807"""
# All pending operations remain mutually exclusive. Later finalization may
# clear the guard only after the complete captured first fill is verified.
_normal_no_pending = ' AND '.join(f'NOT EXISTS(SELECT 1 FROM {x})' for x in (
    'v6_normal_trade_pending','v4_history_context','v6_history_step','v6_order_pending',
    'v6_order_terminal_pending'))
# A newly opened pending row cannot name a historical trade. The pair remains
# immutable until deletion, so every subsequent join identifies this capture.
_normal_prior = ' AND '.join(
    f"{o}.fill_count=(SELECT count(*) FROM v2_fills WHERE order_id={o}.id) AND "
    f"{o}.filled_quantity=(SELECT coalesce(sum(quantity),0) FROM v2_fills WHERE order_id={o}.id)"
    for o in ('m','t'))
TRIGGERS['v6_normal_pending_insert'] = f"""CREATE TRIGGER v6_normal_pending_insert BEFORE INSERT ON v6_normal_trade_pending
WHEN (SELECT foreign_keys FROM pragma_foreign_keys)<>1 OR NOT ({_normal_no_pending}) OR NOT EXISTS(
 SELECT 1 FROM (SELECT NEW.maker_order_id maker_order_id,NEW.taker_order_id taker_order_id,
 NEW.generation_id generation_id,NEW.created_at_us created_at_us) p {_normal_pair_join} WHERE {_normal_open} AND {_normal_prior}
 AND NOT EXISTS(SELECT 1 FROM v2_trades WHERE maker_order_id=m.id AND taker_order_id=t.id))
BEGIN SELECT RAISE(ABORT,'v6 normal pending invalid'); END"""
for _action in ('UPDATE','DELETE'):
    _name='v6_normal_pending_no_'+_action.lower()
    TRIGGERS[_name]=f"CREATE TRIGGER {_name} BEFORE {_action} ON v6_normal_trade_pending BEGIN SELECT RAISE(ABORT,'v6 normal pending immutable'); END"
_normal_pending_join='FROM v6_normal_trade_pending p '+_normal_pair_join
_normal_trade_join=_normal_pending_join+" JOIN v2_trades tr ON tr.maker_order_id=m.id AND tr.taker_order_id=t.id AND tr.match_type='NORMAL' AND tr.created_at_us=p.created_at_us"
_normal_trade_match=f"""NEW.engine_key=m.engine_key AND NEW.market_id=m.market_id AND NEW.match_type='NORMAL'
 AND NEW.maker_order_id=m.id AND NEW.taker_order_id=t.id AND NEW.quantity={_normal_q}
 AND NEW.taker_fill_ordinal=t.fill_count+1 AND NEW.created_at_us=p.created_at_us
 AND NEW.execution_key='v2:'||t.id||':'||(t.fill_count+1)"""
_normal_fill_match=f"""NEW.trade_id=tr.id AND NEW.order_id IN (m.id,t.id) AND NEW.quantity=tr.quantity
 AND NEW.price_micro=m.limit_price_micro AND NEW.outcome=m.outcome AND NEW.created_at_us=tr.created_at_us
 AND NEW.side=CASE WHEN NEW.order_id=m.id THEN m.side ELSE t.side END"""
_normal_roles=(('BUY_LOCKED','b','point','locked','bp.locked_micro',f'-{_normal_buy_amount}'),
 ('BUY_REFUND','b','point','available','bp.available_micro',_normal_refund),
 ('SELL_PROCEEDS','s','point','available','sp.available_micro',_normal_proceeds),
 ('SELL_SHARES','s','share','locked','ss.locked_shares',f'-{_normal_q}'),
 ('BUY_SHARES','b','share','available','bs.available_shares',_normal_q))
_normal_ledger_match=' OR '.join(f"(NEW.role='{role}' AND NEW.account_id={owner}.account_id AND NEW.asset_type='{asset}' AND NEW.bucket='{bucket}' AND NEW.delta={delta} AND NEW.balance_before={before} AND NEW.balance_after={before}+({delta}))" for role,owner,asset,bucket,before,delta in _normal_roles)
_normal_ledger_match=f"NEW.trade_id=tr.id AND NEW.market_id=m.market_id AND NEW.outcome=m.outcome AND NEW.created_at_us=tr.created_at_us AND ({_normal_ledger_match})"
for _table,_join,_match,_duplicate in (
    ('v2_trades',_normal_pending_join,_normal_trade_match,
     'id=NEW.id OR execution_key=NEW.execution_key OR (maker_order_id=NEW.maker_order_id AND taker_order_id=NEW.taker_order_id) OR (taker_order_id=NEW.taker_order_id AND taker_fill_ordinal=NEW.taker_fill_ordinal)'),
    ('v2_fills',_normal_trade_join,_normal_fill_match,'id=NEW.id OR (trade_id=NEW.trade_id AND order_id=NEW.order_id)'),
    ('v2_trade_ledger_entries',_normal_trade_join,_normal_ledger_match,'id=NEW.id OR (trade_id=NEW.trade_id AND role=NEW.role)')):
    _name=f'v6_order_{_table}_unavailable'
    TRIGGERS[_name]=f"""CREATE TRIGGER {_name} BEFORE INSERT ON {_table}
    WHEN (SELECT foreign_keys FROM pragma_foreign_keys)<>1 OR EXISTS(SELECT 1 FROM {_table} WHERE {_duplicate})
      OR NOT EXISTS(SELECT 1 {_join} WHERE {_normal_open} AND {_match})
    BEGIN SELECT RAISE(ABORT,'v6 order execution unavailable'); END"""
    for _action in ('UPDATE','DELETE'):
        _name=f'v6_normal_{_table}_no_'+_action.lower()
        TRIGGERS[_name]=f"CREATE TRIGGER {_name} BEFORE {_action} ON {_table} BEGIN SELECT RAISE(ABORT,'v6 normal source immutable'); END"
_normal_consume_match=' OR '.join(f"""(NEW.event_role='{role}' AND NEW.reservation_id={res}.id AND NEW.account_id={owner}.account_id
 AND NEW.asset_type='{asset}' AND NEW.asset_amount={amount}
 AND NEW.available_before={av} AND NEW.available_after={av}+({refund})
 AND NEW.locked_before={lk} AND NEW.locked_after={lk}-{amount}
 AND NEW.reservation_before={res}.remaining_collateral AND NEW.reservation_after={res}.remaining_collateral-{amount}
 AND NEW.consumed_before={res}.consumed_collateral AND NEW.consumed_after={res}.consumed_collateral+{amount})"""
 for role,res,owner,asset,amount,av,refund,lk in (
 ('BUY_CONSUME','br','b','point',_normal_buy_amount,'bp.available_micro',_normal_refund,'bp.locked_micro'),
 ('SELL_CONSUME','sr','s','share',_normal_q,'ss.available_shares','0','ss.locked_shares')))
_normal_consume_match=f"""NEW.event_type='consume' AND NEW.trade_id=tr.id AND NEW.engine_key=m.engine_key
 AND NEW.idempotency_key IS NULL AND NEW.release_reason IS NULL AND NEW.created_at=p.created_at
 AND ({_normal_consume_match}) AND NOT EXISTS(SELECT 1 FROM order_collateral_events WHERE id=NEW.id OR (trade_id=NEW.trade_id AND event_role=NEW.event_role))"""
_normal_consume_guard=f"((SELECT foreign_keys FROM pragma_foreign_keys)=1 AND EXISTS(SELECT 1 {_normal_trade_join} WHERE {_normal_open} AND {_normal_consume_match}))"
_s=TRIGGERS['v6_order_source_guard']
assert _s.count('BEGIN SELECT CASE WHEN')==1
TRIGGERS['v6_order_source_guard']=_s.replace('BEGIN SELECT CASE WHEN',f'AND NOT {_normal_consume_guard}\nBEGIN SELECT CASE WHEN',1)
TRIGGERS['v6_normal_consume_guard']=f"""CREATE TRIGGER v6_normal_consume_guard BEFORE INSERT ON order_collateral_events
WHEN NEW.event_type='consume' AND NOT {_normal_consume_guard}
BEGIN SELECT RAISE(ABORT,'v6 normal consume invalid'); END"""
TRIGGERS['v6_normal_consume_no_delete']="""CREATE TRIGGER v6_normal_consume_no_delete BEFORE DELETE ON order_collateral_events
WHEN OLD.event_type='consume' BEGIN SELECT RAISE(ABORT,'v6 normal source immutable'); END"""
# INSERT OR REPLACE must not erase a consume row even if the new row uses an
# unrelated legacy event identity (SQLite replacement need not fire DELETE).
TRIGGERS['v6_normal_consume_no_replace']="""CREATE TRIGGER v6_normal_consume_no_replace BEFORE INSERT ON order_collateral_events
WHEN EXISTS(SELECT 1 FROM order_collateral_events e WHERE e.event_type='consume' AND (e.id=NEW.id OR (e.trade_id=NEW.trade_id AND e.event_role=NEW.event_role)))
BEGIN SELECT RAISE(ABORT,'v6 normal source immutable'); END"""
for _action in ('INSERT','UPDATE'):
    _name='v6_normal_no_consume_ledger_'+_action.lower()
    TRIGGERS[_name]=f"""CREATE TRIGGER {_name} BEFORE {_action} ON order_collateral_ledger_entries
    WHEN EXISTS(SELECT 1 FROM order_collateral_events WHERE event_type='consume' AND id=NEW.event_id)
    BEGIN SELECT RAISE(ABORT,'v6 normal consume has no transfer ledger'); END"""
TRIGGERS['v6_normal_counter_guard']=f"""CREATE TRIGGER v6_normal_counter_guard BEFORE INSERT ON v2_market_counter_evidence
WHEN NEW.source_type='v2_trade' AND ((SELECT foreign_keys FROM pragma_foreign_keys)<>1 OR NOT EXISTS(
 SELECT 1 {_normal_trade_join} WHERE {_normal_open} AND NEW.trade_id=tr.id AND NEW.source_id=tr.id
 AND NEW.market_id=m.market_id AND NEW.mode='NORMAL' AND NEW.quantity=tr.quantity
 AND NEW.reserve_before_micro=mr.reserve_micro AND NEW.reserve_after_micro=mr.reserve_micro
 AND NEW.complete_sets_before=mr.net_complete_sets AND NEW.complete_sets_after=mr.net_complete_sets))
BEGIN SELECT RAISE(ABORT,'v6 normal counter invalid'); END"""


# NORMAL first-fill balance/lifecycle capture. The
# balance-only capture does not itself finalize the operation.
# All ordinary balance routes remain unchanged outside a trade context.
_normal_capture_sources = _normal_trade_join + " JOIN v4_history_operation op ON op.trade_id=tr.id AND op.source_type='v2_trade' AND op.generation_id=p.generation_id"
_normal_capture_join = _normal_capture_sources + ' JOIN v4_history_context c ON c.operation_id=op.operation_id'
_normal_source_complete = """(SELECT count(*) FROM v2_fills WHERE trade_id=tr.id)=2
 AND (SELECT count(*) FROM v2_trade_ledger_entries WHERE trade_id=tr.id)=5
 AND (SELECT count(*) FROM order_collateral_events WHERE trade_id=tr.id AND event_type='consume')=2
 AND (SELECT count(*) FROM v2_market_counter_evidence WHERE trade_id=tr.id)=1"""
TRIGGERS['v6_normal_history_context_insert'] = f"""CREATE TRIGGER v6_normal_history_context_insert BEFORE INSERT ON v4_history_context
WHEN (EXISTS(SELECT 1 FROM v6_normal_trade_pending) OR EXISTS(SELECT 1 FROM v4_history_operation WHERE operation_id=NEW.operation_id AND source_type='v2_trade'))
 AND ((SELECT foreign_keys FROM pragma_foreign_keys)<>1 OR EXISTS(SELECT 1 FROM v4_history_context)
 OR NOT EXISTS(SELECT 1 {_normal_capture_sources} WHERE op.operation_id=NEW.operation_id AND op.source_id=CAST(tr.id AS TEXT)
 AND op.operation_id='v6-normal-'||tr.id AND NEW.source_id IS NULL AND NEW.account_id IS NULL AND NEW.reservation_id IS NULL
 AND NEW.market_id=m.market_id AND NEW.used=0 AND {_normal_open} AND {_normal_source_complete}
 AND NOT EXISTS(SELECT 1 FROM v4_history_event WHERE operation_id=op.operation_id)))
BEGIN SELECT RAISE(ABORT,'v6 normal context invalid'); END"""
for _action in ('UPDATE','DELETE'):
    _name='v6_normal_history_context_no_'+_action.lower()
    TRIGGERS[_name]=f"""CREATE TRIGGER {_name} BEFORE {_action} ON v4_history_context
    WHEN EXISTS(SELECT 1 FROM v4_history_operation WHERE operation_id=OLD.operation_id AND source_type='v2_trade')
    BEGIN SELECT RAISE(ABORT,'v6 normal context immutable'); END"""
_normal_capture_route="EXISTS(SELECT 1 FROM v4_history_context c JOIN v4_history_operation op ON op.operation_id=c.operation_id WHERE op.source_type='v2_trade')"
for _name in ('v4_point_reserve_guard','v4_point_reserve_capture','v4_draft_outcome_positions_no_update','v6_share_reserve_capture'):
    _s=TRIGGERS[_name]
    assert _s.count(' WHEN NOT '+_split_route)==1
    TRIGGERS[_name]=_s.replace(' WHEN NOT '+_split_route,' WHEN NOT '+_split_route+' AND NOT '+_normal_capture_route,1)
# Capture exactly four row updates, with history emitted by the AFTER trigger.
# Unchanged sibling buckets and all identity columns must remain unchanged.
_normal_capture_specs=(
 ('point_accounts','BUY','b',0,(('BUY_LOCKED','locked_micro','POINT_LOCKED'),('BUY_REFUND','available_micro','POINT_AVAILABLE'))),
 ('point_accounts','SELL','s',2,(('SELL_PROCEEDS','available_micro','POINT_AVAILABLE'),)),
 ('outcome_positions','SELL','s',3,(('SELL_SHARES','locked_shares','SHARE_LOCKED'),)),
 ('outcome_positions','BUY','b',4,(('BUY_SHARES','available_shares','SHARE_AVAILABLE'),)),
)
_normal_capture_checks={'point_accounts':[], 'outcome_positions':[]}
_normal_capture_statements={'point_accounts':[], 'outcome_positions':[]}
_normal_history_checks=[]
for _table,_side,_owner,_count,_roles in _normal_capture_specs:
    _point=_table=='point_accounts'
    _identity=('account_id','engine_key','owner_type','owner_id','created_at') if _point else ('account_id','market_id','outcome')
    _fields=('available_micro','locked_micro') if _point else ('available_shares','locked_shares')
    _checks=[f'OLD.account_id={_owner}.account_id', 'c.used=0', 'NEW.version=OLD.version+1', 'NEW.updated_at=p.created_at',
             f'(SELECT count(*) FROM v4_history_event WHERE operation_id=op.operation_id)={_count}']
    if not _point: _checks.extend(('OLD.market_id=tr.market_id','OLD.outcome=m.outcome'))
    _checks.extend(f'NEW.{k} IS OLD.{k}' for k in _identity)
    _checks.extend(f'NEW.{k}=OLD.{k}' for k in _fields if k not in {x[1] for x in _roles})
    _join=_normal_capture_join
    for _i,(_role,_field,_kind) in enumerate(_roles):
        _l=f'l{_i}'; _bk=f'k{_i}'
        _bucket_where=f'{_bk}.generation_id=op.generation_id AND {_bk}.kind=\'{_kind}\' AND {_bk}.account_id={_owner}.account_id AND {_bk}.market_id IS '+('NULL' if _point else 'tr.market_id')+f' AND {_bk}.outcome IS '+('NULL' if _point else 'm.outcome')
        _join+=f" JOIN v2_trade_ledger_entries {_l} ON {_l}.trade_id=tr.id AND {_l}.role='{_role}' JOIN v4_history_bucket {_bk} ON {_bucket_where}"
        _tail=f'coalesce((SELECT balance_after FROM v4_history_event WHERE bucket_id={_bk}.bucket_id ORDER BY event_seq DESC LIMIT 1),{_bk}.opening_value)'
        _checks.extend((f'OLD.{_field}={_l}.balance_before',f'NEW.{_field}={_l}.balance_after',f'OLD.{_field}={_tail}'))
        # History guard ties the event to the already-mutated live bucket,
        # the immutable source and prior history tail. Zero refund is second
        # in the buyer update, following its nonzero locked movement.
        _live_join=f' JOIN {_table} live ON live.account_id={_owner}.account_id'+('' if _point else ' AND live.market_id=tr.market_id AND live.outcome=m.outcome')
        _history_join=_normal_capture_join+f" JOIN v2_trade_ledger_entries {_l} ON {_l}.trade_id=tr.id AND {_l}.role='{_role}' JOIN v4_history_bucket {_bk} ON {_bucket_where}"+_live_join
        _normal_history_checks.append(f"""EXISTS(SELECT 1 {_history_join} WHERE c.used=0 AND NEW.operation_id=op.operation_id AND NEW.generation_id=op.generation_id
        AND NEW.role='{_role}' AND NEW.bucket_id={_bk}.bucket_id AND NEW.balance_before={_l}.balance_before AND NEW.balance_after={_l}.balance_after AND NEW.delta={_l}.delta
        AND NEW.balance_before={_tail} AND live.{_field}=NEW.balance_after AND live.updated_at=p.created_at
        AND (SELECT count(*) FROM v4_history_event WHERE operation_id=op.operation_id)={_count+_i})""")
        _normal_capture_statements[_table].append(f"""INSERT INTO v4_history_event(generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after)
        SELECT op.generation_id,op.operation_id,{_bk}.bucket_id,'{_role}',OLD.{_field},NEW.{_field}-OLD.{_field},NEW.{_field}
        {_history_join} WHERE OLD.account_id={_owner}.account_id AND (SELECT count(*) FROM v4_history_event WHERE operation_id=op.operation_id)={_count+_i}
        """+('' if _point else ' AND OLD.market_id=tr.market_id AND OLD.outcome=m.outcome')+';')
    _normal_capture_checks[_table].append(f"EXISTS(SELECT 1 {_join} WHERE {' AND '.join(_checks)})")
for _table in _normal_capture_checks:
    _name='v6_normal_'+_table+'_guard'
    TRIGGERS[_name]=f"""CREATE TRIGGER {_name} BEFORE UPDATE ON {_table} WHEN {_normal_capture_route}
    BEGIN SELECT CASE WHEN (SELECT foreign_keys FROM pragma_foreign_keys)<>1 OR NOT ({' OR '.join(_normal_capture_checks[_table])})
    THEN RAISE(ABORT,'v6 normal balance invalid') END; END"""
    _name='v6_normal_'+_table+'_capture'
    TRIGGERS[_name]=f"CREATE TRIGGER {_name} AFTER UPDATE ON {_table} WHEN {_normal_capture_route} BEGIN {' '.join(_normal_capture_statements[_table])} END"
TRIGGERS['v6_normal_history_event_guard']=f"""CREATE TRIGGER v6_normal_history_event_guard BEFORE INSERT ON v4_history_event
WHEN (NEW.role IN ('BUY_LOCKED','BUY_REFUND','SELL_PROCEEDS','SELL_SHARES','BUY_SHARES') OR EXISTS(SELECT 1 FROM v4_history_operation WHERE operation_id=NEW.operation_id AND source_type='v2_trade'))
 AND ((SELECT foreign_keys FROM pragma_foreign_keys)<>1 OR NOT ({' OR '.join(_normal_history_checks)}))
BEGIN SELECT RAISE(ABORT,'v6 normal history invalid'); END"""
# Extend the exact lifecycle transition guards, only after five balance roles.
_normal_history_complete="(SELECT count(*) FROM v4_history_event WHERE operation_id=op.operation_id)=5"
_normal_res_identity=' AND '.join(f'NEW.{k} IS OLD.{k}' for k in ('id','engine_key','account_id','participant_id','market_id','side','outcome','quantity','limit_price_micro','collateral_type','collateral_amount','created_at','contract_version','released_at','released_collateral','release_reason'))
_normal_res_capture=f"""((SELECT foreign_keys FROM pragma_foreign_keys)=1 AND {_normal_res_identity}
 AND OLD.contract_version=2 AND OLD.status='reserved' AND OLD.version BETWEEN 0 AND 999 AND OLD.remaining_collateral>0
 AND NEW.version=OLD.version+1 AND EXISTS(SELECT 1 {_normal_capture_join} JOIN order_collateral_events e ON e.trade_id=tr.id AND e.event_type='consume' AND e.reservation_id=OLD.id
 WHERE OLD.id IN (br.id,sr.id) AND OLD.version=CASE WHEN OLD.id=br.id THEN b.fill_count ELSE s.fill_count END AND {_normal_history_complete} AND NEW.updated_at=p.created_at
 AND e.reservation_before=OLD.remaining_collateral AND e.consumed_before=OLD.consumed_collateral
 AND NEW.remaining_collateral=e.reservation_after AND NEW.consumed_collateral=e.consumed_after
 AND NEW.status=CASE WHEN e.reservation_after=0 THEN 'consumed' ELSE 'reserved' END
 AND NEW.consumed_at IS CASE WHEN e.reservation_after=0 THEN p.created_at ELSE NULL END))"""
for _name in ('v6_order_reservation_no_update','v6_final_sell_reservation_no_update','v6_final_buy_reservation_no_update'):
    _s=TRIGGERS[_name]; _needle='BEGIN SELECT RAISE'
    assert _s.count(_needle)==1
    TRIGGERS[_name]=_s.replace(_needle,' AND NOT '+_normal_res_capture+' '+_needle,1)
_normal_ord_identity=' AND '.join(f'NEW.{k} IS OLD.{k}' for k in ('id','reservation_id','engine_key','account_id','participant_id','market_id','side','outcome','quantity','limit_price_micro','priority_seq','expires_at_us','created_at_us'))
_normal_ord_capture=f"""((SELECT foreign_keys FROM pragma_foreign_keys)=1 AND {_normal_ord_identity}
 AND OLD.status IN ('OPEN','PARTIALLY_FILLED') AND OLD.version=OLD.fill_count AND OLD.fill_count BETWEEN 0 AND 999
 AND OLD.unfilled_quantity=OLD.quantity-OLD.filled_quantity AND NEW.version=OLD.version+1 AND NEW.fill_count=OLD.fill_count+1
 AND (NEW.fill_count<1000 OR NEW.unfilled_quantity=0) AND EXISTS(SELECT 1 {_normal_capture_join}
 JOIN v2_fills f ON f.trade_id=tr.id AND f.order_id=OLD.id JOIN order_collateral_reservations r ON r.id=OLD.reservation_id
 WHERE OLD.id IN (m.id,t.id) AND {_normal_history_complete} AND r.version=NEW.version AND r.consumed_collateral=NEW.filled_quantity*CASE OLD.side WHEN 'BUY' THEN OLD.limit_price_micro ELSE 1 END
 AND NEW.updated_at_us=p.created_at_us AND NEW.filled_quantity=OLD.filled_quantity+f.quantity AND NEW.unfilled_quantity=OLD.unfilled_quantity-f.quantity
 AND NEW.status=CASE WHEN NEW.unfilled_quantity=0 THEN 'FILLED' ELSE 'PARTIALLY_FILLED' END
 AND NEW.terminal_reason IS CASE WHEN NEW.unfilled_quantity=0 THEN 'fully_filled' ELSE NULL END))"""
_s=TRIGGERS['v6_order_no_update']; assert _s.count('BEGIN SELECT RAISE')==1
TRIGGERS['v6_order_no_update']=_s.replace('BEGIN SELECT RAISE',' AND NOT '+_normal_ord_capture+' BEGIN SELECT RAISE',1)

# First-fill structural finalization. Cryptographic verification is performed
# by the trusted writer and reconciliation before COMMIT. The SQL path cannot
# clear the sentinel until source, history, live state, and audit agree.
_normal_done_checks=[_normal_source_complete,_normal_history_complete,
    "tr.execution_key='v2:'||t.id||':'||t.fill_count", 'tr.taker_fill_ordinal=t.fill_count' ,'tr.created_at_us=p.created_at_us',
    'mr.reserve_micro=ce.reserve_after_micro','mr.net_complete_sets=ce.complete_sets_after',
    "ce.mode='NORMAL' AND ce.reserve_before_micro=ce.reserve_after_micro AND ce.complete_sets_before=ce.complete_sets_after"]
_normal_done_joins=["JOIN v2_market_counter_evidence ce ON ce.trade_id=tr.id"]
for _owner,_r in (('b','br'),('s','sr')):
    _f='f'+_owner; _e='e'+_owner
    _normal_done_joins.extend((f'JOIN v2_fills {_f} ON {_f}.trade_id=tr.id AND {_f}.order_id={_owner}.id',f"JOIN order_collateral_events {_e} ON {_e}.trade_id=tr.id AND {_e}.reservation_id={_r}.id AND {_e}.event_type='consume'"))
    _normal_done_checks.extend((f'{_f}.quantity=tr.quantity',f'{_owner}.version={_owner}.fill_count',
        f'{_owner}.fill_count=(SELECT count(*) FROM v2_fills WHERE order_id={_owner}.id)',
        f'{_owner}.filled_quantity=(SELECT sum(quantity) FROM v2_fills WHERE order_id={_owner}.id)',
        f'{_owner}.unfilled_quantity={_owner}.quantity-{_owner}.filled_quantity',f'{_owner}.updated_at_us=p.created_at_us',f"{_owner}.status=CASE WHEN {_owner}.unfilled_quantity=0 THEN 'FILLED' ELSE 'PARTIALLY_FILLED' END",f'{_r}.version={_owner}.fill_count',f'{_r}.remaining_collateral={_e}.reservation_after',f'{_r}.consumed_collateral={_e}.consumed_after',f'{_r}.released_collateral=0',f'{_r}.updated_at=p.created_at',f"{_r}.status=CASE WHEN {_r}.remaining_collateral=0 THEN 'consumed' ELSE 'reserved' END"))
for _i,(_role,_owner,_asset,_bk,_before,_delta) in enumerate(_normal_roles):
    _l='dl'+str(_i); _h='dh'+str(_i); _b='db'+str(_i)
    _kind=_asset.upper()+'_'+_bk.upper()
    _normal_done_joins.extend((f"JOIN v2_trade_ledger_entries {_l} ON {_l}.trade_id=tr.id AND {_l}.role='{_role}'",f"JOIN v4_history_event {_h} ON {_h}.operation_id=op.operation_id AND {_h}.role='{_role}'",f'JOIN v4_history_bucket {_b} ON {_b}.bucket_id={_h}.bucket_id'))
    _normal_done_checks.extend((f'{_h}.generation_id=p.generation_id',f'{_b}.generation_id=p.generation_id',f"{_b}.kind='{_kind}'",f'{_b}.account_id={_owner}.account_id',f'{_b}.market_id IS '+('NULL' if _asset=='point' else 'tr.market_id'),f'{_b}.outcome IS '+('NULL' if _asset=='point' else 'm.outcome'),f'{_h}.balance_before={_l}.balance_before',f'{_h}.balance_after={_l}.balance_after',f'{_h}.delta={_l}.delta',f'{_before}={_l}.balance_after'))
    if _i: _normal_done_checks.append(f'dh{_i-1}.event_seq<{_h}.event_seq')
_normal_done_no_audit=' '.join(_normal_done_joins)
_normal_done_pred=' AND '.join(_normal_done_checks)
_normal_audit_fields="""au.reference_type='v2_trade' AND au.reference_id=CAST(tr.id AS TEXT) AND au.event_type='v2_normal_trade_executed'
 AND au.user_id='sys:normal' AND au.request_id IS NULL AND json_valid(au.after_json)
 AND json_extract(au.after_json,'$.trade_id')=tr.id AND json_extract(au.after_json,'$.execution_key')=tr.execution_key
 AND json_extract(au.after_json,'$.quantity')=tr.quantity AND json_extract(au.after_json,'$.price_micro')=m.limit_price_micro
 AND json_array_length(au.after_json,'$.orders')=2"""
for _i,_owner in enumerate(('b','s')):
    for _field,_col in (('order_id','id'),('status','status'),('filled_quantity','filled_quantity'),('unfilled_quantity','unfilled_quantity')):
        _normal_audit_fields+=f" AND json_extract(au.after_json,'$.orders[{_i}].{_field}')={_owner}.{_col}"
_normal_audit_fields+=" AND (SELECT count(*) FROM demo_audit_events WHERE reference_type='v2_trade' AND reference_id=CAST(tr.id AS TEXT))=1"
_normal_done_join=_normal_done_no_audit+" JOIN demo_audit_events au ON au.reference_type='v2_trade' AND au.reference_id=CAST(tr.id AS TEXT)"
def _normal_done(operation, with_context=True, finalized=False):
    return f"EXISTS(SELECT 1 {(_normal_capture_join if with_context else _normal_capture_sources)} {_normal_done_join} WHERE op.operation_id={operation} AND {_normal_done_pred} AND {_normal_audit_fields}"+(' AND EXISTS(SELECT 1 FROM v4_history_finalized WHERE operation_id=op.operation_id)' if finalized else '')+')'
_s=TRIGGERS['v6_unimplemented_finalize_guard']; _needle="o.source_type='v2_trade'"
assert _s.count(_needle)==1
TRIGGERS['v6_unimplemented_finalize_guard']=_s.replace(_needle,f"(o.source_type='v2_trade' AND ((SELECT foreign_keys FROM pragma_foreign_keys)<>1 OR NOT {_normal_done('NEW.operation_id')}))",1)
TRIGGERS['v6_normal_history_context_no_delete']=f"""CREATE TRIGGER v6_normal_history_context_no_delete BEFORE DELETE ON v4_history_context
WHEN EXISTS(SELECT 1 FROM v4_history_operation WHERE operation_id=OLD.operation_id AND source_type='v2_trade')
 AND ((SELECT foreign_keys FROM pragma_foreign_keys)<>1 OR NOT {_normal_done('OLD.operation_id',finalized=True)})
BEGIN SELECT RAISE(ABORT,'v6 normal context immutable'); END"""
TRIGGERS['v6_normal_pending_no_delete']=f"""CREATE TRIGGER v6_normal_pending_no_delete BEFORE DELETE ON v6_normal_trade_pending
WHEN (SELECT foreign_keys FROM pragma_foreign_keys)<>1 OR EXISTS(SELECT 1 FROM v4_history_context)
 OR EXISTS(SELECT 1 FROM v6_history_step) OR EXISTS(SELECT 1 FROM v6_order_pending) OR EXISTS(SELECT 1 FROM v6_order_terminal_pending)
 OR NOT {_normal_done("'v6-normal-'||tr.id",with_context=False,finalized=True)}
BEGIN SELECT RAISE(ABORT,'v6 normal pending immutable'); END"""
# An audit can only be appended for the captured trade. The pending writer
# checks the complete canonical payload/hash before committing, as with A3.
_normal_audit_insert=_normal_audit_fields.split(' AND (SELECT count(*) FROM demo_audit_events')[0].replace('au.','NEW.')
TRIGGERS['v6_normal_audit_insert']=f"""CREATE TRIGGER v6_normal_audit_insert BEFORE INSERT ON demo_audit_events
WHEN (NEW.reference_type='v2_trade' OR NEW.event_type='v2_normal_trade_executed') AND ((SELECT foreign_keys FROM pragma_foreign_keys)<>1
 OR NOT EXISTS(SELECT 1 {_normal_capture_join} {_normal_done_no_audit} WHERE {_normal_done_pred} AND {_normal_audit_insert})
 OR EXISTS(SELECT 1 FROM demo_audit_events WHERE reference_type='v2_trade' AND reference_id=NEW.reference_id))
BEGIN SELECT RAISE(ABORT,'v6 normal audit invalid'); END"""
for _action in ('UPDATE','DELETE','INSERT'):
    _name='v6_normal_audit_no_'+_action.lower()
    _pred="(OLD.reference_type='v2_trade' OR OLD.event_type='v2_normal_trade_executed')" if _action!='INSERT' else '0'
    if _action!='DELETE':
        _pred+=" OR EXISTS(SELECT 1 FROM demo_audit_events a WHERE a.id=NEW.id AND (a.reference_type='v2_trade' OR a.event_type='v2_normal_trade_executed'))"
    if _action=='UPDATE': _pred+=" OR NEW.reference_type='v2_trade' OR NEW.event_type='v2_normal_trade_executed'"
    TRIGGERS[_name]=f"CREATE TRIGGER {_name} BEFORE {_action} ON demo_audit_events WHEN {_pred} BEGIN SELECT RAISE(ABORT,'v6 normal audit immutable'); END"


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
        return {(r[0],r[1]):r[2] for r in c.execute("SELECT type,name,sql FROM sqlite_master WHERE type IN ('table','index','trigger','view') AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%'")}
    finally:
        c.close()


def validate_v6_schema(conn: sqlite3.Connection) -> None:
    """Validate this draft fingerprint without modifying the examined DB."""
    if conn.execute('PRAGMA user_version').fetchone()[0] != SCHEMA_VERSION:
        raise ValueError('schema_version_mismatch')
    actual = {(r[0], r[1]): r[2] for r in conn.execute("SELECT type,name,sql FROM sqlite_master WHERE type IN ('table','index','trigger','view') AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%'")}
    expected = _reference()
    if actual.keys() != expected.keys() or any(
            sql != expected[key] and _tokens(sql) != _tokens(expected[key])
            for key, sql in actual.items()):
        raise ValueError('schema_fingerprint_mismatch')
    if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok': raise ValueError('integrity_failed')
    if conn.execute('PRAGMA foreign_key_check').fetchone() is not None: raise ValueError('foreign_key_failed')
    if conn.execute('SELECT 1 FROM v4_history_sentinel LIMIT 1').fetchone() is not None: raise ValueError('history_sentinel_not_empty')
    if conn.execute('SELECT 1 FROM v4_history_context LIMIT 1').fetchone() is not None: raise ValueError('history_unfinalized_context')
    if conn.execute('SELECT 1 FROM v6_history_step LIMIT 1').fetchone() is not None: raise ValueError('history_unfinalized_step')
    if conn.execute('SELECT 1 FROM v6_order_pending LIMIT 1').fetchone() is not None: raise ValueError('order_pending_unfinalized')
    if conn.execute('SELECT 1 FROM v6_order_terminal_pending LIMIT 1').fetchone() is not None: raise ValueError('terminal_pending_unfinalized')
    if conn.execute('SELECT 1 FROM v6_normal_trade_pending LIMIT 1').fetchone() is not None: raise ValueError('normal_trade_pending_unfinalized')
    rows=conn.execute('SELECT id,last_value,typeof(last_value) FROM v2_priority_sequence').fetchall()
    if len(rows)!=1 or rows[0][0]!=1 or rows[0][2]!='integer' or rows[0][1]<0: raise ValueError('priority_sequence_invalid')
