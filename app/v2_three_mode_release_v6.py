"""Trusted isolated v6 SELL release writer. No runtime exposure or global verifier."""
import hashlib
import json
import sqlite3
import uuid

from app.collateral_ledger import (
    _insert_order_event, _now, _participant_id, _payload_hash,
    _reservation_key, _reservation_result, _write_order_event,
)
from app.storage import insert_audit_event, verify_audit_chain
from app.v2_three_mode_reserve_v6 import ENGINE, MAXINT, _evidence, _fail, _tails
from app.v2_three_mode_schema_v6 import validate_v6_schema


def _payload(reservation, reason):
    data = {'operation': 'order_collateral_cancel' if reason == 'cancelled' else 'order_collateral_reject',
            'reservation_id': reservation['id']}
    if reason == 'cancelled':
        data['participant_id'] = reservation['participant_id']
    return _payload_hash(data)


def _identity(conn, r):
    if (r['engine_key'] != ENGINE or r['side'] != 'SELL' or r['collateral_type'] != 'share'
            or r['contract_version'] != 1 or type(r['quantity']) is not int
            or not 1 <= r['quantity'] <= 1000000 or r['collateral_amount'] != r['quantity']
            or type(r['limit_price_micro']) is not int or not 1 <= r['limit_price_micro'] <= 10000
            or r['outcome'] not in ('YES', 'NO')):
        _fail('reservation_lifecycle_invalid')
    if conn.execute("select 1 from v2_orders where reservation_id=?", (r['id'],)).fetchone():
        _fail('reservation_linked')
    if conn.execute("select 1 from point_accounts where account_id=? and owner_type='participant' and owner_id=? and engine_key=?",
                    (r['account_id'], r['participant_id'], ENGINE)).fetchone() is None:
        _fail('account_owner_conflict')
    if conn.execute('select 1 from collateral_markets where market_id=? and engine_key=?', (r['market_id'], ENGINE)).fetchone() is None:
        _fail('market_invalid')


def _sources(conn, r, *, terminal):
    rows = conn.execute('select * from order_collateral_events where reservation_id=? order by id', (r['id'],)).fetchall()
    if [e['event_type'] for e in rows] != (['reserve', 'release'] if terminal else ['reserve']):
        _fail('reservation_lifecycle_invalid')
    reserve = rows[0]
    op = conn.execute("select o.generation_id from v4_history_operation o join v4_history_finalized f on f.operation_id=o.operation_id where o.source_type='order_collateral_event' and o.collateral_id=?", (reserve['id'],)).fetchall()
    if len(op) != 1:
        _fail('history_invalid')
    generation = op[0]['generation_id']
    if conn.execute('select 1 from v4_history_generation where generation_id=? and finalized=1', (generation,)).fetchone() is None:
        _fail('generation_invalid')
    _, digest = _evidence(conn, reserve, r, generation, finalized=True)
    return rows, generation, digest


def _lifecycle(r, event, terminal):
    amount = r['collateral_amount']
    if (r['consumed_collateral'] != 0 or r['consumed_at'] is not None
            or r['status'] != ('released' if terminal else 'reserved')
            or r['version'] != (1 if terminal else 0)
            or r['remaining_collateral'] != (0 if terminal else amount)
            or r['released_collateral'] != (amount if terminal else 0)
            or r['release_reason'] != (event['release_reason'] if terminal else None)
            or r['updated_at'] != event['created_at']
            or r['released_at'] != (event['created_at'] if terminal else None)
            or (terminal and event['release_reason'] not in ('cancelled', 'rejected'))
            or (not terminal and r['created_at'] != event['created_at'])):
        _fail('reservation_lifecycle_invalid')


def _audit_payload(r, reason):
    data = {k: r[k] for k in ('market_id', 'side', 'outcome', 'quantity', 'limit_price_micro', 'collateral_type', 'collateral_amount')}
    data.update(status='released', release_reason=reason)
    return data


def _release_evidence(conn, event, r, generation, reserve_digest, *, finalized):
    amount = r['collateral_amount']
    reason = event['release_reason']
    if (reason not in ('cancelled', 'rejected') or event['event_type'] != 'release'
            or event['payload_hash'] != _payload(r, reason) or event['reservation_id'] != r['id']
            or event['engine_key'] != ENGINE or event['account_id'] != r['account_id']
            or event['asset_type'] != 'share' or event['asset_amount'] != amount
            or event['available_after'] - event['available_before'] != amount
            or event['locked_before'] - event['locked_after'] != amount):
        _fail('release_source_invalid')
    _lifecycle(r, event, True)
    op = conn.execute("select * from v4_history_operation where source_type='order_collateral_event' and collateral_id=?", (event['id'],)).fetchall()
    if len(op) != 1 or op[0]['generation_id'] != generation:
        _fail('history_invalid')
    op = op[0]['operation_id']
    history = conn.execute('select event_seq,generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after from v4_history_event where operation_id=? order by event_seq', (op,)).fetchall()
    expected = [('ORDER_AVAILABLE', event['available_before'], amount, event['available_after']),
                ('ORDER_LOCKED', event['locked_before'], -amount, event['locked_after'])]
    if [(x['role'], x['balance_before'], x['delta'], x['balance_after']) for x in history] != expected or any(x['generation_id'] != generation for x in history):
        _fail('history_invalid')
    buckets = conn.execute('select b.kind,b.generation_id,b.account_id,b.market_id,b.outcome from v4_history_event e join v4_history_bucket b on b.bucket_id=e.bucket_id where e.operation_id=? order by e.event_seq', (op,)).fetchall()
    if [tuple(x) for x in buckets] != [(kind, generation, r['account_id'], r['market_id'], r['outcome']) for kind in ('SHARE_AVAILABLE', 'SHARE_LOCKED')]:
        _fail('history_invalid')
    ledger = conn.execute('select * from order_collateral_ledger_entries where event_id=?', (event['id'],)).fetchall()
    actual = {(x['balance_bucket'], x['balance_before'], x['delta'], x['balance_after']) for x in ledger}
    if (len(ledger) != 2 or actual != {(('available' if i == 0 else 'locked'), x[1], x[2], x[3]) for i, x in enumerate(expected)}
            or any(x['reservation_id'] != r['id'] or x['account_id'] != r['account_id'] or x['market_id'] != r['market_id']
                   or x['outcome'] != r['outcome'] or x['asset_type'] != 'share' or x['engine_key'] != ENGINE
                   or x['request_id'] != event['request_id'] or x['created_at'] != event['created_at'] for x in ledger)):
        _fail('ledger_invalid')
    audits = conn.execute("select event_type,user_id,request_id,after_json from demo_audit_events where reference_type='order_collateral_reservation' and reference_id=? and event_type in ('v2_order_collateral_cancelled','v2_order_collateral_rejected')", (str(r['id']),)).fetchall()
    try:
        if (len(audits) != 1 or audits[0]['event_type'] != 'v2_order_collateral_' + reason
                or audits[0]['user_id'] != r['participant_id'] or audits[0]['request_id'] != event['request_id']
                or json.loads(audits[0]['after_json']) != _audit_payload(r, reason)):
            _fail('audit_invalid')
    except (ValueError, TypeError):
        _fail('audit_invalid')
    data = {'format': 'v6_sell_release_manifest_v1', 'source': dict(event), 'reservation': dict(r),
            'operation_id': op, 'history': [dict(x) for x in history], 'reserve_manifest_sha256': reserve_digest}
    digest = hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()).hexdigest()
    if finalized:
        row = conn.execute('select manifest_sha256 from v4_history_finalized where operation_id=?', (op,)).fetchone()
        if row is None or row[0] != digest:
            _fail('manifest_invalid')
    return op, digest


def verify_released_sell_v6(conn, reservation, generation=None):
    """Internal evidence check within caller's locked, audit-verified transaction."""
    _identity(conn, reservation)
    rows, actual_generation, reserve_digest = _sources(conn, reservation, terminal=True)
    if generation is not None and generation != actual_generation:
        _fail('history_invalid')
    _release_evidence(conn, rows[1], reservation, actual_generation, reserve_digest, finalized=True)
    _tails(conn, actual_generation, reservation['account_id'], reservation['market_id'], reservation['outcome'])
    return rows[1]


def release_sell_collateral_v6(conn, *, reservation_id, reason, idempotency_key,
                               participant_id=None, admin_authorized=False, request_id=None):
    if conn.row_factory is not sqlite3.Row or conn.execute('pragma foreign_keys').fetchone()[0] != 1 or conn.in_transaction:
        _fail('connection_invalid')
    if type(reservation_id) is not int or not 1 <= reservation_id <= MAXINT:
        _fail('invalid_reservation_id')
    key = _reservation_key(idempotency_key)
    if reason == 'cancelled':
        participant = _participant_id(participant_id)
    elif reason == 'rejected':
        if admin_authorized is not True or participant_id is not None:
            _fail('admin_authorization_required')
        participant = None
    else:
        _fail('invalid_release_reason')
    try:
        conn.execute('BEGIN IMMEDIATE')
        try:
            validate_v6_schema(conn)
        except (sqlite3.Error, ValueError):
            _fail('schema_invalid')
        if verify_audit_chain(conn)['integrity_status'] != 'verified':
            _fail('audit_invalid')
        r = conn.execute('select * from order_collateral_reservations where id=?', (reservation_id,)).fetchone()
        if r is None:
            _fail('reservation_missing')
        if participant is not None and r['participant_id'] != participant:
            _fail('reservation_not_owned')
        _identity(conn, r)
        digest = _payload(r, reason)
        existing = conn.execute('select * from order_collateral_events where engine_key=? and account_id=? and idempotency_key=?', (ENGINE, r['account_id'], key)).fetchone()
        if existing is not None:
            if (existing['payload_hash'] != digest or existing['reservation_id'] != reservation_id
                    or existing['event_type'] != 'release' or existing['release_reason'] != reason):
                _fail('idempotency_conflict')
            verified = verify_released_sell_v6(conn, r)
            if verified['id'] != existing['id']:
                _fail('release_source_invalid')
            result = _reservation_result(r, True)
            conn.commit()
            return result
        rows, generation, reserve_digest = _sources(conn, r, terminal=False)
        _lifecycle(r, rows[0], False)
        pos = _tails(conn, generation, r['account_id'], r['market_id'], r['outcome'])
        available, locked, amount = pos['available_shares'], pos['locked_shares'], r['collateral_amount']
        if type(available) is not int or type(locked) is not int or locked < amount:
            _fail('insufficient_shares')
        if available > MAXINT - amount or pos['version'] >= MAXINT:
            _fail('integer_overflow')
        now = _now()
        eid = _insert_order_event(conn, r, 'release', reason, available, available + amount, locked, locked - amount, key, digest, request_id, now)
        event = conn.execute('select * from order_collateral_events where id=?', (eid,)).fetchone()
        op = uuid.uuid4().hex
        conn.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values (?,?,'order_collateral_event',?)", (op, generation, str(eid)))
        conn.execute('insert into v4_history_context(operation_id,guard,source_id,account_id,market_id,reservation_id) values (?,1,?,?,?,?)', (op, eid, r['account_id'], r['market_id'], reservation_id))
        conn.execute("insert into v6_history_step(operation_id,step_number,guard,step_kind,account_id,market_id,outcome) values (?,1,1,'SELL_SHARE_PAIR',?,?,?)", (op, r['account_id'], r['market_id'], r['outcome']))
        if conn.execute('update outcome_positions set available_shares=?,locked_shares=?,version=version+1,updated_at=? where account_id=? and market_id=? and outcome=? and version=?', (available + amount, locked - amount, now, r['account_id'], r['market_id'], r['outcome'], pos['version'])).rowcount != 1:
            _fail('concurrent_update')
        _write_order_event(conn, r, 'release', reason, available, available + amount, locked, locked - amount, key, digest, request_id, now, event_id=eid)
        insert_audit_event(conn, event_type='v2_order_collateral_' + reason, user_id=r['participant_id'], request_id=request_id,
                           reference_type='order_collateral_reservation', reference_id=str(reservation_id), after=_audit_payload(r, reason), note='v2 order collateral released')
        if verify_audit_chain(conn)['integrity_status'] != 'verified':
            _fail('audit_invalid')
        if conn.execute('update v6_history_step set used=1 where operation_id=?', (op,)).rowcount != 1:
            _fail('history_invalid')
        if conn.execute("update order_collateral_reservations set status='released',release_reason=?,released_at=?,updated_at=?,version=version+1,remaining_collateral=0,released_collateral=collateral_amount where id=? and status='reserved' and version=0", (reason, now, now, reservation_id)).rowcount != 1:
            _fail('concurrent_update')
        current = conn.execute('select * from order_collateral_reservations where id=?', (reservation_id,)).fetchone()
        actual_op, manifest = _release_evidence(conn, event, current, generation, reserve_digest, finalized=False)
        if actual_op != op:
            _fail('history_invalid')
        if conn.execute('update v4_history_context set used=1 where operation_id=?', (op,)).rowcount != 1:
            _fail('history_invalid')
        conn.execute('insert into v4_history_finalized values (?,?)', (op, manifest))
        if conn.execute('delete from v6_history_step where operation_id=? and used=1', (op,)).rowcount != 1:
            _fail('history_invalid')
        if conn.execute('delete from v4_history_context where operation_id=? and used=1', (op,)).rowcount != 1:
            _fail('history_invalid')
        validate_v6_schema(conn)
        verify_released_sell_v6(conn, current, generation)
        result = _reservation_result(current, False)
        conn.commit()
        return result
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
