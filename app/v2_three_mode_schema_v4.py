"""DRAFT isolated schema-v4 definitions; never install on an existing database.

These tables store evidence only.  They do not prove that supplied snapshots
were read from the live counter during a trade, nor reconcile balances or
validate trade/source relationships.  The future writer and verifier must do
so in one transaction; no operational migration is provided here.
"""
from __future__ import annotations

import sqlite3
import json
import hashlib
import uuid
from functools import lru_cache

from app.v2_clob_schema import _canonical
from app.v2_three_mode_schema import TABLES as V3_TABLES, INDEXES as V3_INDEXES, TRIGGERS as V3_TRIGGERS

SCHEMA_VERSION = 4
MAX_SETS = 922337203685477
TABLES = dict(V3_TABLES)
INDEXES = dict(V3_INDEXES)
TRIGGERS = dict(V3_TRIGGERS)


def point_order_payload_matches(event, reservation) -> bool:
    """Check the legacy BUY reservation/release payload hash only.

    This does not authorize a balance update or finalize an operation.  The
    caller must independently validate identity, ledger, audit and state.
    """
    from app.collateral_ledger import _payload_hash
    try:
        if (reservation['side'] != 'BUY' or reservation['collateral_type'] != 'point'
                or event['asset_type'] != 'point' or event['reservation_id'] != reservation['id']
                or event['account_id'] != reservation['account_id']
                or event['engine_key'] != reservation['engine_key']
                or reservation['engine_key'] != 'collateralized_clob_v2'):
            return False
        if event['event_type'] == 'reserve' and event['release_reason'] is None:
            payload = {'operation':'order_collateral_reserve', 'participant_id':reservation['participant_id'],
                       'market_id':reservation['market_id'], 'side':reservation['side'],
                       'outcome':reservation['outcome'], 'quantity':reservation['quantity'],
                       'limit_price_micro':reservation['limit_price_micro']}
        elif event['event_type'] == 'release' and event['release_reason'] in ('cancelled','rejected'):
            payload = {'operation':'order_collateral_cancel' if event['release_reason']=='cancelled' else 'order_collateral_reject',
                       'reservation_id':reservation['id']}
            if event['release_reason']=='cancelled':
                payload['participant_id']=reservation['participant_id']
        else:
            return False
        return event['payload_hash'] == _payload_hash(payload)
    except (KeyError, IndexError, TypeError, ValueError):
        return False


def validate_buy_reservation_source(conn: sqlite3.Connection, source_id: int) -> None:
    """Validate BUY source evidence within an existing transaction.

    This read-only preflight does not authorize or mutate balances; the draft
    capture protocol must still bind the checked source to a protected step.
    """
    from app.storage import verify_audit_chain
    if not conn.in_transaction or conn.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
        raise ValueError('transaction_or_foreign_keys_required')
    if conn.row_factory is not sqlite3.Row or type(source_id) is not int or source_id <= 0:
        raise ValueError('invalid_source')
    try:
        event = conn.execute('SELECT * FROM order_collateral_events WHERE id=?', (source_id,)).fetchone()
        if event is None:
            raise ValueError('invalid_source')
        reservation = conn.execute('SELECT * FROM order_collateral_reservations WHERE id=?', (event['reservation_id'],)).fetchone()
        if reservation is None or not point_order_payload_matches(event, reservation):
            raise ValueError('invalid_source')
        if conn.execute("SELECT count(*) FROM order_collateral_events WHERE reservation_id=? AND event_type='reserve'", (reservation['id'],)).fetchone()[0] != 1:
            raise ValueError('invalid_source')
        amount = reservation['collateral_amount']
        if (event['event_type'] != 'reserve' or reservation['contract_version'] != 1
                or reservation['status'] != 'reserved' or reservation['outcome'] not in ('YES','NO')
                or any(type(reservation[key]) is not int for key in ('quantity','limit_price_micro','collateral_amount','remaining_collateral','consumed_collateral','released_collateral'))
                or not 0 < reservation['quantity'] <= 9223372036854775807
                or not 1 <= reservation['limit_price_micro'] <= 10000
                or reservation['quantity'] * reservation['limit_price_micro'] != amount
                or not 0 < amount <= 9223372036854775807
                or event['asset_amount'] != amount or reservation['remaining_collateral'] != amount
                or reservation['consumed_collateral'] != 0 or reservation['released_collateral'] != 0
                or any(type(event[key]) is not int for key in ('asset_amount','available_before','available_after','locked_before','locked_after'))
                or min(event['available_before'],event['available_after'],event['locked_before'],event['locked_after']) < 0
                or event['available_before'] - event['available_after'] != amount
                or event['locked_after'] - event['locked_before'] != amount):
            raise ValueError('invalid_source')
        account = conn.execute('SELECT engine_key,owner_type,owner_id FROM point_accounts WHERE account_id=?', (reservation['account_id'],)).fetchone()
        market = conn.execute('SELECT engine_key,status FROM collateral_markets WHERE market_id=?', (reservation['market_id'],)).fetchone()
        if account is None or tuple(account) != ('collateralized_clob_v2','participant',reservation['participant_id']) or market is None or tuple(market) != ('collateralized_clob_v2','open'):
            raise ValueError('invalid_source')
        if verify_audit_chain(conn)['integrity_status'] != 'verified':
            raise ValueError('invalid_audit')
        rows = conn.execute("SELECT user_id,request_id,after_json FROM demo_audit_events WHERE reference_type='order_collateral_reservation' AND reference_id=? AND event_type='v2_order_collateral_reserved'", (str(reservation['id']),)).fetchall()
        expected = {key:reservation[key] for key in ('market_id','side','outcome','quantity','limit_price_micro','collateral_type','collateral_amount','status')}
        if len(rows) != 1 or rows[0]['user_id'] != reservation['participant_id'] or rows[0]['request_id'] != event['request_id'] or json.loads(rows[0]['after_json']) != expected:
            raise ValueError('invalid_audit')
    except (sqlite3.Error, KeyError, IndexError, TypeError, json.JSONDecodeError, OverflowError) as exc:
        raise ValueError('invalid_source') from exc


def validate_buy_release_candidate(conn: sqlite3.Connection, reservation_id: int, *,
                                   reason: str, participant_id: str | None = None,
                                   admin_authorized: bool = False) -> None:
    """Check a fully unconsumed BUY reservation without changing database state.

    For a rejection, ``admin_authorized`` is an assertion made by a trusted
    caller, not authentication. This check neither releases collateral nor
    implements replay, event capture, audit creation or finalization.
    """
    if not conn.in_transaction or conn.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
        raise ValueError('transaction_or_foreign_keys_required')
    if conn.row_factory is not sqlite3.Row or type(reservation_id) is not int or reservation_id <= 0:
        raise ValueError('invalid_reservation')
    if reason == 'cancelled':
        if not isinstance(participant_id,str) or not participant_id:
            raise ValueError('reservation_not_owned')
    elif reason == 'rejected':
        if admin_authorized is not True or participant_id is not None:
            raise ValueError('admin_authorization_required')
    else:
        raise ValueError('invalid_release_reason')
    row = conn.execute('SELECT * FROM order_collateral_reservations WHERE id=?',(reservation_id,)).fetchone()
    if row is None:
        raise ValueError('invalid_reservation')
    if reason == 'cancelled' and participant_id != row['participant_id']:
        raise ValueError('reservation_not_owned')
    if (row['engine_key'] != 'collateralized_clob_v2' or row['side'] != 'BUY'
            or row['collateral_type'] != 'point' or row['contract_version'] != 1
            or row['status'] != 'reserved' or row['release_reason'] is not None
            or row['released_at'] is not None or row['consumed_at'] is not None
            or any(type(row[k]) is not int for k in ('quantity','limit_price_micro','collateral_amount','remaining_collateral','consumed_collateral','released_collateral'))
            or not 1 <= row['limit_price_micro'] <= 10000 or row['quantity'] <= 0
            or not 0 < row['collateral_amount'] <= 9223372036854775807
            or row['quantity'] * row['limit_price_micro'] != row['collateral_amount']
            or row['remaining_collateral'] != row['collateral_amount']
            or row['consumed_collateral'] != 0 or row['released_collateral'] != 0):
        raise ValueError('invalid_reservation')
    account=conn.execute('SELECT engine_key,owner_type,owner_id,available_micro,locked_micro FROM point_accounts WHERE account_id=?',(row['account_id'],)).fetchone()
    market=conn.execute('SELECT engine_key FROM collateral_markets WHERE market_id=?',(row['market_id'],)).fetchone()
    if (account is None or tuple(account[:3]) != ('collateralized_clob_v2','participant',row['participant_id'])
            or market is None or market[0] != row['engine_key']
            or type(account['available_micro']) is not int or type(account['locked_micro']) is not int
            or account['available_micro'] < 0 or account['locked_micro'] < row['collateral_amount']
            or account['available_micro'] > 9223372036854775807-row['collateral_amount']):
        raise ValueError('invalid_reservation')


def capture_buy_reservation(conn: sqlite3.Connection, source_id: int, generation_id: str) -> str:
    """Capture a validated BUY reserve in the caller's write transaction.

    Only trusted application code may invoke this draft helper.  The caller
    owns BEGIN IMMEDIATE, COMMIT and rollback on *any* exception.  Arbitrary
    SQL or DB-owner access is outside this draft's security boundary.
    """
    validate_buy_reservation_source(conn, source_id)
    event=conn.execute('SELECT * FROM order_collateral_events WHERE id=?',(source_id,)).fetchone()
    reservation=conn.execute('SELECT * FROM order_collateral_reservations WHERE id=?',(event['reservation_id'],)).fetchone()
    ledgers=conn.execute('SELECT * FROM order_collateral_ledger_entries WHERE event_id=?',(source_id,)).fetchall()
    expected={(reservation['account_id'],reservation['market_id'],reservation['outcome'],'point','available',-event['asset_amount'],event['available_before'],event['available_after']),
              (reservation['account_id'],reservation['market_id'],reservation['outcome'],'point','locked',event['asset_amount'],event['locked_before'],event['locked_after'])}
    if (len(ledgers)!=2 or {(l['account_id'],l['market_id'],l['outcome'],l['asset_type'],l['balance_bucket'],l['delta'],l['balance_before'],l['balance_after']) for l in ledgers}!=expected
            or any(l['reservation_id']!=reservation['id'] or l['engine_key']!=event['engine_key'] or l['request_id']!=event['request_id'] for l in ledgers)):
        raise ValueError('invalid_ledger')
    op=uuid.uuid4().hex
    conn.execute("INSERT INTO v4_history_operation(operation_id,generation_id,source_type,source_id) VALUES (?,?,'order_collateral_event',?)",(op,generation_id,str(source_id)))
    conn.execute('INSERT INTO v4_history_context(operation_id,guard,source_id,account_id,market_id,reservation_id) VALUES (?,1,?,?,?,?)',(op,source_id,reservation['account_id'],reservation['market_id'],reservation['id']))
    result=conn.execute('UPDATE point_accounts SET available_micro=?,locked_micro=?,version=version+1 WHERE account_id=?',(event['available_after'],event['locked_after'],reservation['account_id']))
    if result.rowcount!=1:
        raise ValueError('invalid_account')
    rows=conn.execute('SELECT role,balance_before,delta,balance_after FROM v4_history_event WHERE operation_id=? ORDER BY event_seq',(op,)).fetchall()
    if [tuple(row) for row in rows] != [('ORDER_AVAILABLE',event['available_before'],-event['asset_amount'],event['available_after']),('ORDER_LOCKED',event['locked_before'],event['asset_amount'],event['locked_after'])]:
        raise ValueError('invalid_history')
    validate_buy_reservation_source(conn,source_id)
    digest=hashlib.sha256(json.dumps([op,source_id,[tuple(r) for r in rows]],separators=(',',':')).encode()).hexdigest()
    conn.execute('INSERT INTO v4_history_finalized(operation_id,manifest_sha256) VALUES (?,?)',(op,digest))
    conn.execute('DELETE FROM v4_history_context WHERE operation_id=? AND used=1',(op,))
    if conn.execute('SELECT 1 FROM v4_history_context WHERE operation_id=?',(op,)).fetchone():
        raise ValueError('invalid_context')
    return op

TABLES['v2_market_counter_evidence'] = """CREATE TABLE v2_market_counter_evidence (
    evidence_id INTEGER PRIMARY KEY,
    source_type TEXT NOT NULL CHECK(source_type IN ('v2_trade','reserve_event')),
    source_id INTEGER NOT NULL CHECK(typeof(source_id)='integer' AND source_id>0),
    trade_id INTEGER REFERENCES v2_trades(id),
    reserve_event_id INTEGER REFERENCES reserve_events(id),
    market_id TEXT NOT NULL REFERENCES collateral_markets(market_id),
    mode TEXT NOT NULL CHECK(mode IN ('NORMAL','MINT','MERGE','SPLIT','DIRECT_MERGE')),
    quantity INTEGER NOT NULL CHECK(typeof(quantity)='integer' AND quantity BETWEEN 1 AND 922337203685477),
    reserve_before_micro INTEGER NOT NULL CHECK(typeof(reserve_before_micro)='integer' AND reserve_before_micro>=0),
    reserve_after_micro INTEGER NOT NULL CHECK(typeof(reserve_after_micro)='integer' AND reserve_after_micro>=0),
    complete_sets_before INTEGER NOT NULL CHECK(typeof(complete_sets_before)='integer' AND complete_sets_before BETWEEN 0 AND 922337203685477),
    complete_sets_after INTEGER NOT NULL CHECK(typeof(complete_sets_after)='integer' AND complete_sets_after BETWEEN 0 AND 922337203685477),
    UNIQUE(source_type,source_id), UNIQUE(trade_id), UNIQUE(reserve_event_id),
    CHECK((source_type='v2_trade' AND trade_id IS NOT NULL AND trade_id=source_id AND reserve_event_id IS NULL AND quantity<=1000000 AND mode IN ('NORMAL','MINT','MERGE')) OR
          (source_type='reserve_event' AND reserve_event_id IS NOT NULL AND reserve_event_id=source_id AND trade_id IS NULL AND mode IN ('SPLIT','DIRECT_MERGE'))),
    CHECK(reserve_before_micro=complete_sets_before*10000 AND reserve_after_micro=complete_sets_after*10000),
    CHECK((mode='NORMAL' AND complete_sets_after=complete_sets_before) OR
          (mode IN ('MINT','SPLIT') AND complete_sets_after>=complete_sets_before AND complete_sets_after-complete_sets_before=quantity) OR
          (mode IN ('MERGE','DIRECT_MERGE') AND complete_sets_before>=complete_sets_after AND complete_sets_before-complete_sets_after=quantity))
)"""
TABLES['v4_history_generation'] = """CREATE TABLE v4_history_generation (
    generation_id TEXT PRIMARY KEY NOT NULL CHECK(length(generation_id)>0),
    format_version INTEGER NOT NULL CHECK(typeof(format_version)='integer' AND format_version=1),
    checkpoint_count INTEGER NOT NULL CHECK(typeof(checkpoint_count)='integer' AND checkpoint_count>=0),
    checkpoint_sha256 TEXT NOT NULL CHECK(length(checkpoint_sha256)=64 AND checkpoint_sha256 NOT GLOB '*[^0-9a-f]*'),
    audit_boundary_id INTEGER NOT NULL CHECK(typeof(audit_boundary_id)='integer' AND audit_boundary_id>=0),
    audit_boundary_hash TEXT,
    finalized INTEGER NOT NULL CHECK(finalized=1)
)"""
TABLES['v4_history_sentinel'] = 'CREATE TABLE v4_history_sentinel (guard INTEGER PRIMARY KEY)'
TABLES['v4_history_finalized'] = """CREATE TABLE v4_history_finalized (
    operation_id TEXT PRIMARY KEY NOT NULL CHECK(length(operation_id)>0),
    manifest_sha256 TEXT NOT NULL CHECK(length(manifest_sha256)=64 AND manifest_sha256 NOT GLOB '*[^0-9a-f]*'),
    FOREIGN KEY(operation_id) REFERENCES v4_history_operation(operation_id) DEFERRABLE INITIALLY DEFERRED
)"""
TABLES['v4_history_operation'] = """CREATE TABLE v4_history_operation (
    operation_id TEXT PRIMARY KEY NOT NULL CHECK(length(operation_id)>0),
    generation_id TEXT NOT NULL REFERENCES v4_history_generation(generation_id),
    source_type TEXT NOT NULL CHECK(source_type IN ('point_supply_event','point_allocation_event','reserve_event','order_collateral_event','v2_trade','bucket_create')),
    source_id TEXT NOT NULL CHECK(length(source_id)>0),
    supply_id INTEGER GENERATED ALWAYS AS (CASE WHEN source_type='point_supply_event' THEN CAST(source_id AS INTEGER) END) STORED REFERENCES point_supply_events(id),
    allocation_id INTEGER GENERATED ALWAYS AS (CASE WHEN source_type='point_allocation_event' THEN CAST(source_id AS INTEGER) END) STORED REFERENCES point_allocation_events(id),
    reserve_id INTEGER GENERATED ALWAYS AS (CASE WHEN source_type='reserve_event' THEN CAST(source_id AS INTEGER) END) STORED REFERENCES reserve_events(id),
    collateral_id INTEGER GENERATED ALWAYS AS (CASE WHEN source_type='order_collateral_event' THEN CAST(source_id AS INTEGER) END) STORED REFERENCES order_collateral_events(id),
    trade_id INTEGER GENERATED ALWAYS AS (CASE WHEN source_type='v2_trade' THEN CAST(source_id AS INTEGER) END) STORED REFERENCES v2_trades(id),
    UNIQUE(source_type,source_id),
    CHECK(source_type='bucket_create' OR (CAST(CAST(source_id AS INTEGER) AS TEXT)=source_id AND CAST(source_id AS INTEGER)>0)),
    FOREIGN KEY(operation_id) REFERENCES v4_history_finalized(operation_id) DEFERRABLE INITIALLY DEFERRED
)"""
TABLES['v4_history_context'] = """CREATE TABLE v4_history_context (
    operation_id TEXT PRIMARY KEY NOT NULL CHECK(length(operation_id)>0),
    guard INTEGER NOT NULL CHECK(guard=1),
    source_id INTEGER REFERENCES order_collateral_events(id),
    account_id TEXT REFERENCES point_accounts(account_id),
    market_id TEXT REFERENCES collateral_markets(market_id),
    reservation_id INTEGER REFERENCES order_collateral_reservations(id),
    used INTEGER NOT NULL DEFAULT 0 CHECK(used IN (0,1)),
    FOREIGN KEY(guard) REFERENCES v4_history_sentinel(guard) DEFERRABLE INITIALLY DEFERRED
)"""
TABLES['v4_history_bucket'] = """CREATE TABLE v4_history_bucket (
    bucket_id INTEGER PRIMARY KEY,
    generation_id TEXT NOT NULL REFERENCES v4_history_generation(generation_id),
    kind TEXT NOT NULL CHECK(kind IN ('POINT_AVAILABLE','POINT_LOCKED','SHARE_AVAILABLE','SHARE_LOCKED','MARKET_RESERVE','MARKET_COMPLETE_SETS')),
    account_id TEXT REFERENCES point_accounts(account_id), market_id TEXT REFERENCES collateral_markets(market_id),
    outcome TEXT CHECK(outcome IN ('YES','NO')),
    opening_value INTEGER NOT NULL CHECK(typeof(opening_value)='integer' AND opening_value>=0),
    origin TEXT NOT NULL CHECK(origin IN ('checkpoint','created')),
    creation_operation_id TEXT REFERENCES v4_history_operation(operation_id) DEFERRABLE INITIALLY DEFERRED,
    CHECK((origin='checkpoint' AND creation_operation_id IS NULL) OR (origin='created' AND opening_value=0 AND creation_operation_id IS NOT NULL)),
    CHECK((kind IN ('POINT_AVAILABLE','POINT_LOCKED') AND account_id IS NOT NULL AND market_id IS NULL AND outcome IS NULL) OR
          (kind IN ('SHARE_AVAILABLE','SHARE_LOCKED') AND account_id IS NOT NULL AND market_id IS NOT NULL AND outcome IS NOT NULL) OR
          (kind IN ('MARKET_RESERVE','MARKET_COMPLETE_SETS') AND account_id IS NULL AND market_id IS NOT NULL AND outcome IS NULL))
)"""
TABLES['v4_history_event'] = """CREATE TABLE v4_history_event (
    event_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    generation_id TEXT NOT NULL REFERENCES v4_history_generation(generation_id),
    operation_id TEXT NOT NULL REFERENCES v4_history_operation(operation_id),
    bucket_id INTEGER NOT NULL REFERENCES v4_history_bucket(bucket_id),
    role TEXT NOT NULL CHECK(length(role)>0),
    balance_before INTEGER NOT NULL CHECK(typeof(balance_before)='integer' AND balance_before>=0),
    delta INTEGER NOT NULL CHECK(typeof(delta)='integer'),
    balance_after INTEGER NOT NULL CHECK(typeof(balance_after)='integer' AND balance_after>=0),
    UNIQUE(operation_id,role),
    CHECK(delta<>0 OR role IN ('BUY_REFUND','YES_BUY_REFUND','NO_BUY_REFUND')),
    CHECK((delta>=0 AND balance_after>=balance_before AND balance_after-balance_before=delta) OR
          (delta<0 AND balance_before>=balance_after AND balance_after-balance_before=delta))
)"""
INDEXES.update({
    'idx_v4_history_point': "CREATE UNIQUE INDEX idx_v4_history_point ON v4_history_bucket(generation_id,kind,account_id) WHERE kind IN ('POINT_AVAILABLE','POINT_LOCKED')",
    'idx_v4_history_share': "CREATE UNIQUE INDEX idx_v4_history_share ON v4_history_bucket(generation_id,kind,account_id,market_id,outcome) WHERE kind IN ('SHARE_AVAILABLE','SHARE_LOCKED')",
    'idx_v4_history_market': "CREATE UNIQUE INDEX idx_v4_history_market ON v4_history_bucket(generation_id,kind,market_id) WHERE kind IN ('MARKET_RESERVE','MARKET_COMPLETE_SETS')",
    'idx_v4_history_event_bucket': 'CREATE INDEX idx_v4_history_event_bucket ON v4_history_event(generation_id,bucket_id,event_seq)',
    'idx_v4_history_event_operation': 'CREATE INDEX idx_v4_history_event_operation ON v4_history_event(operation_id,role)',
})
for _table in ('v2_market_counter_evidence','v4_history_generation','v4_history_finalized','v4_history_operation','v4_history_bucket','v4_history_event','v4_history_sentinel'):
    for _action in ('UPDATE','DELETE'):
        _name=f'{_table}_no_{_action.lower()}'
        TRIGGERS[_name]=f"CREATE TRIGGER {_name} BEFORE {_action} ON {_table} BEGIN SELECT RAISE(ABORT,'immutable evidence'); END"
# Guard replacement even if recursive_triggers is disabled.
for _table, _predicate in {
    'v2_market_counter_evidence': 'evidence_id=NEW.evidence_id OR (source_type=NEW.source_type AND source_id=NEW.source_id) OR (trade_id IS NOT NULL AND trade_id=NEW.trade_id) OR (reserve_event_id IS NOT NULL AND reserve_event_id=NEW.reserve_event_id)',
    'v4_history_generation': 'generation_id=NEW.generation_id',
    'v4_history_finalized': 'operation_id=NEW.operation_id',
    'v4_history_operation': 'operation_id=NEW.operation_id OR (source_type=NEW.source_type AND source_id=NEW.source_id)',
    'v4_history_bucket': "bucket_id=NEW.bucket_id OR (generation_id=NEW.generation_id AND kind=NEW.kind AND account_id IS NEW.account_id AND market_id IS NEW.market_id AND outcome IS NEW.outcome)",
    'v4_history_event': 'event_seq=NEW.event_seq OR (operation_id=NEW.operation_id AND role=NEW.role)',
}.items():
    _name=f'{_table}_no_replace'
    TRIGGERS[_name]=f"CREATE TRIGGER {_name} BEFORE INSERT ON {_table} WHEN EXISTS(SELECT 1 FROM {_table} WHERE {_predicate}) BEGIN SELECT RAISE(ABORT,'immutable evidence'); END"
TRIGGERS['v4_history_sentinel_no_insert'] = "CREATE TRIGGER v4_history_sentinel_no_insert BEFORE INSERT ON v4_history_sentinel BEGIN SELECT RAISE(ABORT,'immutable evidence'); END"
TRIGGERS['v4_history_context_fk_guard'] = "CREATE TRIGGER v4_history_context_fk_guard BEFORE INSERT ON v4_history_context WHEN (SELECT foreign_keys FROM pragma_foreign_keys)=0 BEGIN SELECT RAISE(ABORT,'foreign keys required'); END"
TRIGGERS['v4_history_finalize_guard'] = "CREATE TRIGGER v4_history_finalize_guard BEFORE INSERT ON v4_history_finalized WHEN NOT EXISTS(SELECT 1 FROM v4_history_context WHERE operation_id=NEW.operation_id) OR NOT EXISTS(SELECT 1 FROM v4_history_operation WHERE operation_id=NEW.operation_id) BEGIN SELECT RAISE(ABORT,'operation context required'); END"
TRIGGERS['v4_history_event_final_guard'] = "CREATE TRIGGER v4_history_event_final_guard BEFORE INSERT ON v4_history_event WHEN EXISTS(SELECT 1 FROM v4_history_finalized WHERE operation_id=NEW.operation_id) BEGIN SELECT RAISE(ABORT,'immutable evidence'); END"
# The capture/finalization protocol is not yet implemented.  Until it is,
# do not let the draft schema silently accept unrecorded balance mutations.
for _table in ('point_accounts', 'outcome_positions', 'market_reserves'):
    for _action in ('INSERT', 'UPDATE', 'DELETE'):
        if _table == 'point_accounts' and _action == 'UPDATE':
            continue
        _name = f'v4_draft_{_table}_no_{_action.lower()}'
        TRIGGERS[_name] = (f"CREATE TRIGGER {_name} BEFORE {_action} ON {_table} "
                           "BEGIN SELECT RAISE(ABORT,'v4 history capture unavailable'); END")

TRIGGERS['v4_point_reserve_guard'] = """CREATE TRIGGER v4_point_reserve_guard BEFORE UPDATE ON point_accounts BEGIN
 SELECT CASE WHEN NOT EXISTS (
  SELECT 1 FROM v4_history_context c JOIN v4_history_operation o ON o.operation_id=c.operation_id
  JOIN order_collateral_events e ON e.id=c.source_id JOIN order_collateral_reservations r ON r.id=e.reservation_id
  JOIN v4_history_bucket ba ON ba.generation_id=o.generation_id AND ba.kind='POINT_AVAILABLE' AND ba.account_id=OLD.account_id
  JOIN v4_history_bucket bl ON bl.generation_id=o.generation_id AND bl.kind='POINT_LOCKED' AND bl.account_id=OLD.account_id
  WHERE c.used=0 AND c.account_id=OLD.account_id AND c.market_id=r.market_id AND c.reservation_id=r.id AND o.source_type='order_collateral_event' AND o.collateral_id=e.id
  AND e.event_type='reserve' AND e.asset_type='point' AND e.account_id=OLD.account_id AND r.id=e.reservation_id
  AND r.account_id=OLD.account_id AND r.side='BUY' AND r.collateral_type='point' AND r.contract_version=1
  AND r.engine_key=OLD.engine_key AND r.participant_id=OLD.owner_id AND OLD.owner_type='participant'
  AND e.asset_amount=r.collateral_amount AND OLD.available_micro=e.available_before AND NEW.available_micro=e.available_after
  AND OLD.locked_micro=e.locked_before AND NEW.locked_micro=e.locked_after
  AND OLD.available_micro-NEW.available_micro=e.asset_amount AND NEW.locked_micro-OLD.locked_micro=e.asset_amount
  AND typeof(NEW.available_micro)='integer' AND typeof(NEW.locked_micro)='integer' AND NEW.available_micro>=0 AND NEW.locked_micro>=0
  AND NEW.account_id IS OLD.account_id AND NEW.engine_key IS OLD.engine_key AND NEW.owner_type IS OLD.owner_type AND NEW.owner_id IS OLD.owner_id
  AND NEW.created_at IS OLD.created_at AND typeof(NEW.version)='integer' AND OLD.version<9223372036854775807 AND NEW.version=OLD.version+1
  AND OLD.available_micro=coalesce((SELECT x.balance_after FROM v4_history_event x WHERE x.bucket_id=ba.bucket_id ORDER BY x.event_seq DESC LIMIT 1),ba.opening_value)
  AND OLD.locked_micro=coalesce((SELECT x.balance_after FROM v4_history_event x WHERE x.bucket_id=bl.bucket_id ORDER BY x.event_seq DESC LIMIT 1),bl.opening_value)
 ) THEN RAISE(ABORT,'v4 point context invalid') END; END"""
TRIGGERS['v4_point_reserve_capture'] = """CREATE TRIGGER v4_point_reserve_capture AFTER UPDATE ON point_accounts BEGIN
 INSERT INTO v4_history_event(generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after)
 SELECT o.generation_id,c.operation_id,b.bucket_id,'ORDER_AVAILABLE',OLD.available_micro,NEW.available_micro-OLD.available_micro,NEW.available_micro
 FROM v4_history_context c JOIN v4_history_operation o ON o.operation_id=c.operation_id JOIN v4_history_bucket b ON b.generation_id=o.generation_id AND b.kind='POINT_AVAILABLE' AND b.account_id=OLD.account_id WHERE c.account_id=OLD.account_id AND c.used=0;
 INSERT INTO v4_history_event(generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after)
 SELECT o.generation_id,c.operation_id,b.bucket_id,'ORDER_LOCKED',OLD.locked_micro,NEW.locked_micro-OLD.locked_micro,NEW.locked_micro
 FROM v4_history_context c JOIN v4_history_operation o ON o.operation_id=c.operation_id JOIN v4_history_bucket b ON b.generation_id=o.generation_id AND b.kind='POINT_LOCKED' AND b.account_id=OLD.account_id WHERE c.account_id=OLD.account_id AND c.used=0;
 UPDATE v4_history_context SET used=1 WHERE account_id=OLD.account_id AND used=0; END"""
TRIGGERS['v4_point_finalize_guard'] = """CREATE TRIGGER v4_point_finalize_guard BEFORE INSERT ON v4_history_finalized
WHEN EXISTS(SELECT 1 FROM v4_history_operation WHERE operation_id=NEW.operation_id AND source_type='order_collateral_event') BEGIN
 SELECT CASE WHEN NOT EXISTS(
 SELECT 1 FROM v4_history_context c JOIN v4_history_operation o ON o.operation_id=c.operation_id
 JOIN order_collateral_events s ON s.id=c.source_id JOIN order_collateral_reservations r ON r.id=s.reservation_id
 JOIN point_accounts a ON a.account_id=c.account_id
 JOIN v4_history_event ea ON ea.operation_id=c.operation_id AND ea.role='ORDER_AVAILABLE'
 JOIN v4_history_event el ON el.operation_id=c.operation_id AND el.role='ORDER_LOCKED'
 JOIN v4_history_bucket ba ON ba.bucket_id=ea.bucket_id AND ba.kind='POINT_AVAILABLE' AND ba.account_id=c.account_id
 JOIN v4_history_bucket bl ON bl.bucket_id=el.bucket_id AND bl.kind='POINT_LOCKED' AND bl.account_id=c.account_id
 JOIN order_collateral_ledger_entries la ON la.event_id=s.id AND la.balance_bucket='available'
 JOIN order_collateral_ledger_entries ll ON ll.event_id=s.id AND ll.balance_bucket='locked'
 WHERE c.operation_id=NEW.operation_id AND c.used=1 AND o.collateral_id=s.id AND r.account_id=c.account_id AND s.account_id=c.account_id AND c.market_id=r.market_id AND c.reservation_id=r.id
 AND ea.generation_id=o.generation_id AND el.generation_id=o.generation_id AND ea.event_seq<el.event_seq
 AND ea.balance_before=s.available_before AND ea.balance_after=s.available_after AND ea.delta=-s.asset_amount
 AND el.balance_before=s.locked_before AND el.balance_after=s.locked_after AND el.delta=s.asset_amount
 AND a.available_micro=ea.balance_after AND a.locked_micro=el.balance_after
 AND la.reservation_id=r.id AND ll.reservation_id=r.id AND la.account_id=c.account_id AND ll.account_id=c.account_id
 AND la.market_id=r.market_id AND ll.market_id=r.market_id AND la.outcome=r.outcome AND ll.outcome=r.outcome
 AND la.asset_type='point' AND ll.asset_type='point' AND la.engine_key=s.engine_key AND ll.engine_key=s.engine_key
 AND la.request_id IS s.request_id AND ll.request_id IS s.request_id
 AND la.balance_before=ea.balance_before AND la.balance_after=ea.balance_after AND la.delta=ea.delta
 AND ll.balance_before=el.balance_before AND ll.balance_after=el.balance_after AND ll.delta=el.delta
 AND (SELECT count(*) FROM v4_history_event WHERE operation_id=c.operation_id)=2
 AND (SELECT count(*) FROM order_collateral_ledger_entries WHERE event_id=s.id)=2
 ) THEN RAISE(ABORT,'v4 point manifest invalid') END; END"""
TRIGGERS['v4_point_event_insert_guard'] = """CREATE TRIGGER v4_point_event_insert_guard BEFORE INSERT ON v4_history_event
WHEN NEW.role IN ('ORDER_AVAILABLE','ORDER_LOCKED') BEGIN
 SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM v4_history_context c JOIN v4_history_operation o ON o.operation_id=c.operation_id
 JOIN order_collateral_events e ON e.id=c.source_id JOIN point_accounts a ON a.account_id=c.account_id
 JOIN v4_history_bucket b ON b.bucket_id=NEW.bucket_id AND b.generation_id=o.generation_id AND b.account_id=c.account_id
 WHERE c.operation_id=NEW.operation_id AND c.used=0 AND o.collateral_id=e.id AND NEW.generation_id=o.generation_id
 AND ((NEW.role='ORDER_AVAILABLE' AND b.kind='POINT_AVAILABLE' AND NEW.balance_before=e.available_before AND NEW.balance_after=e.available_after AND a.available_micro=NEW.balance_after)
 OR (NEW.role='ORDER_LOCKED' AND b.kind='POINT_LOCKED' AND NEW.balance_before=e.locked_before AND NEW.balance_after=e.locked_after AND a.locked_micro=NEW.balance_after)))
 THEN RAISE(ABORT,'v4 point event invalid') END; END"""
for _action in ('UPDATE','DELETE'):
    _name='v4_final_order_source_no_'+_action.lower()
    TRIGGERS[_name]=f"""CREATE TRIGGER {_name} BEFORE {_action} ON order_collateral_events
    WHEN EXISTS(SELECT 1 FROM v4_history_operation o JOIN v4_history_finalized f ON f.operation_id=o.operation_id WHERE o.collateral_id=OLD.id)
    BEGIN SELECT RAISE(ABORT,'v4 source immutable'); END"""
    _name='v4_final_order_ledger_no_'+_action.lower()
    TRIGGERS[_name]=f"""CREATE TRIGGER {_name} BEFORE {_action} ON order_collateral_ledger_entries
    WHEN EXISTS(SELECT 1 FROM v4_history_operation o JOIN v4_history_finalized f ON f.operation_id=o.operation_id WHERE o.collateral_id=OLD.event_id)
    BEGIN SELECT RAISE(ABORT,'v4 source immutable'); END"""
TRIGGERS['v4_final_order_ledger_no_insert'] = """CREATE TRIGGER v4_final_order_ledger_no_insert BEFORE INSERT ON order_collateral_ledger_entries
WHEN EXISTS(SELECT 1 FROM v4_history_operation o JOIN v4_history_finalized f ON f.operation_id=o.operation_id WHERE o.collateral_id=NEW.event_id)
BEGIN SELECT RAISE(ABORT,'v4 source immutable'); END"""
TRIGGERS['v4_final_order_source_no_replace'] = """CREATE TRIGGER v4_final_order_source_no_replace BEFORE INSERT ON order_collateral_events
WHEN EXISTS(SELECT 1 FROM v4_history_operation o JOIN v4_history_finalized f ON f.operation_id=o.operation_id WHERE o.collateral_id=NEW.id)
BEGIN SELECT RAISE(ABORT,'v4 source immutable'); END"""
for _action in ('INSERT','UPDATE','DELETE'):
    _ref='NEW' if _action=='INSERT' else 'OLD'
    _name='v4_final_order_audit_no_'+_action.lower()
    TRIGGERS[_name]=f"""CREATE TRIGGER {_name} BEFORE {_action} ON demo_audit_events
    WHEN {_ref}.reference_type='order_collateral_reservation' AND {_ref}.event_type='v2_order_collateral_reserved'
    AND EXISTS(SELECT 1 FROM v4_history_operation o JOIN v4_history_finalized f ON f.operation_id=o.operation_id JOIN order_collateral_events e ON e.id=o.collateral_id WHERE CAST(e.reservation_id AS TEXT)={_ref}.reference_id)
    BEGIN SELECT RAISE(ABORT,'v4 source immutable'); END"""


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
        return {(row[0],row[1]):_canonical(row[2]) for row in c.execute("SELECT type,name,sql FROM sqlite_master WHERE type IN ('table','index','trigger','view') AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%'")}
    finally:
        c.close()


def validate_v4_schema(conn: sqlite3.Connection) -> None:
    """Check the complete v4 fingerprint and SQLite integrity without writes."""
    if conn.execute('PRAGMA user_version').fetchone()[0] != SCHEMA_VERSION:
        raise ValueError('schema_version_mismatch')
    actual={(row[0],row[1]):_canonical(row[2]) for row in conn.execute("SELECT type,name,sql FROM sqlite_master WHERE type IN ('table','index','trigger','view') AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%'")}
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
