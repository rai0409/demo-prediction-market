"""Trusted, isolated v5 legacy BUY collateral release; not an API endpoint.

Authorization for administrator rejection is asserted by a trusted caller.
This module does not perform authentication, migrate databases, or provide a
complete financial or history verifier. Arbitrary SQL/DB-owner access is out
of scope.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid

from app.collateral_ledger import (CollateralLedgerError, _insert_order_event, _now,
    _participant_id, _payload_hash, _reservation_key, _reservation_result,
    _write_order_event, _write_transaction)
from app.storage import insert_audit_event, verify_audit_chain
from app.v2_three_mode_schema_v4 import point_order_payload_matches, validate_buy_release_candidate
from app.v2_three_mode_schema_v5 import validate_v5_schema

ENGINE = 'collateralized_clob_v2'


def _error(code):
    raise CollateralLedgerError(code)


def _audit(conn, event, reservation, kind):
    name={'reserve':'v2_order_collateral_reserved','cancelled':'v2_order_collateral_cancelled','rejected':'v2_order_collateral_rejected'}[kind]
    rows=conn.execute("select user_id,request_id,after_json from demo_audit_events where reference_type='order_collateral_reservation' and reference_id=? and event_type=?",(str(reservation['id']),name)).fetchall()
    expected={k:reservation[k] for k in ('market_id','side','outcome','quantity','limit_price_micro','collateral_type','collateral_amount')}
    expected['status']='reserved' if kind=='reserve' else 'released'
    if kind!='reserve': expected['release_reason']=kind
    try:
        if len(rows)!=1 or rows[0]['user_id']!=reservation['participant_id'] or rows[0]['request_id']!=event['request_id'] or json.loads(rows[0]['after_json'])!=expected:
            _error('audit_invalid')
    except (TypeError,ValueError):
        _error('audit_invalid')


def _ledger(conn, event, reservation, direction):
    amount=event['asset_amount']
    rows=conn.execute('select * from order_collateral_ledger_entries where event_id=?',(event['id'],)).fetchall()
    expected={(reservation['account_id'],reservation['market_id'],reservation['outcome'],'point','available',direction*amount,event['available_before'],event['available_after']),
              (reservation['account_id'],reservation['market_id'],reservation['outcome'],'point','locked',-direction*amount,event['locked_before'],event['locked_after'])}
    actual={(x['account_id'],x['market_id'],x['outcome'],x['asset_type'],x['balance_bucket'],x['delta'],x['balance_before'],x['balance_after']) for x in rows}
    if len(rows)!=2 or actual!=expected or any(x['reservation_id']!=reservation['id'] or x['engine_key']!=ENGINE or x['request_id']!=event['request_id'] for x in rows):
        _error('ledger_invalid')


def _reserve_generation(conn, reservation):
    rows=conn.execute("select * from order_collateral_events where reservation_id=? and event_type='reserve'",(reservation['id'],)).fetchall()
    if len(rows)!=1: _error('reserve_source_invalid')
    event=rows[0]; amount=reservation['collateral_amount']
    if (not point_order_payload_matches(event,reservation) or event['asset_amount']!=amount
            or event['available_before']-event['available_after']!=amount
            or event['locked_after']-event['locked_before']!=amount):
        _error('reserve_source_invalid')
    operations=conn.execute("select o.generation_id from v4_history_operation o join v4_history_finalized f on f.operation_id=o.operation_id where o.source_type='order_collateral_event' and o.collateral_id=?",(event['id'],)).fetchall()
    if len(operations)!=1: _error('reserve_source_invalid')
    _ledger(conn,event,reservation,-1); _audit(conn,event,reservation,'reserve')
    return operations[0]['generation_id']


def release_buy_collateral_v5(conn, *, reservation_id, reason, idempotency_key,
                              participant_id=None, admin_authorized=False, request_id=None):
    """Release one unconsumed legacy BUY reservation, atomically and idempotently."""
    if conn.row_factory is not sqlite3.Row or conn.execute('pragma foreign_keys').fetchone()[0]!=1:
        _error('connection_invalid')
    if type(reservation_id) is not int or reservation_id<1: _error('invalid_reservation_id')
    key=_reservation_key(idempotency_key)
    if reason=='cancelled':
        participant=_participant_id(participant_id)
    elif reason=='rejected':
        if admin_authorized is not True or participant_id is not None: _error('admin_authorization_required')
        participant=None
    else: _error('invalid_release_reason')
    payload={'operation':'order_collateral_cancel' if reason=='cancelled' else 'order_collateral_reject','reservation_id':reservation_id}
    if participant is not None: payload['participant_id']=participant
    digest=_payload_hash(payload)
    with _write_transaction(conn):
        try: validate_v5_schema(conn)
        except (sqlite3.Error,ValueError): _error('schema_invalid')
        if verify_audit_chain(conn)['integrity_status']!='verified': _error('audit_invalid')
        reservation=conn.execute('select * from order_collateral_reservations where id=?',(reservation_id,)).fetchone()
        if reservation is None: _error('reservation_missing')
        if participant is not None and reservation['participant_id']!=participant: _error('reservation_not_owned')
        existing=conn.execute('select * from order_collateral_events where engine_key=? and account_id=? and idempotency_key=?',(ENGINE,reservation['account_id'],key)).fetchone()
        if existing is not None:
            if existing['payload_hash']!=digest or existing['reservation_id']!=reservation_id or existing['event_type']!='release' or existing['release_reason']!=reason: _error('idempotency_conflict')
            done=conn.execute("select count(*) from v4_history_operation o join v4_history_finalized f on f.operation_id=o.operation_id where o.source_type='order_collateral_event' and o.collateral_id=?",(existing['id'],)).fetchone()[0]
            if done!=1 or reservation['status']!='released' or reservation['release_reason']!=reason: _error('release_unfinalized')
            _ledger(conn,existing,reservation,1); _audit(conn,existing,reservation,reason)
            return _reservation_result(reservation,True)
        try: validate_buy_release_candidate(conn,reservation_id,reason=reason,participant_id=participant,admin_authorized=admin_authorized)
        except ValueError as exc: _error(str(exc))
        generation=_reserve_generation(conn,reservation)
        account=conn.execute('select * from point_accounts where account_id=?',(reservation['account_id'],)).fetchone()
        available,locked,amount=account['available_micro'],account['locked_micro'],reservation['collateral_amount']
        now=_now()
        event_id=_insert_order_event(conn,reservation,'release',reason,available,available+amount,locked,locked-amount,key,digest,request_id,now)
        event=conn.execute('select * from order_collateral_events where id=?',(event_id,)).fetchone()
        if not point_order_payload_matches(event,reservation): _error('release_source_invalid')
        op=uuid.uuid4().hex
        conn.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values (?,?,'order_collateral_event',?)",(op,generation,str(event_id)))
        conn.execute('insert into v4_history_context(operation_id,guard,source_id,account_id,market_id,reservation_id) values (?,1,?,?,?,?)',(op,event_id,reservation['account_id'],reservation['market_id'],reservation_id))
        changed=conn.execute('update point_accounts set available_micro=?,locked_micro=?,version=version+1,updated_at=? where account_id=? and available_micro=? and locked_micro=? and version=?',(available+amount,locked-amount,now,reservation['account_id'],available,locked,account['version'])).rowcount
        if changed!=1: _error('concurrent_update')
        changed=conn.execute("update order_collateral_reservations set status='released',release_reason=?,released_at=?,updated_at=?,version=version+1,remaining_collateral=0,released_collateral=collateral_amount where id=? and status='reserved' and version=? and contract_version=1 and consumed_collateral=0 and remaining_collateral=collateral_amount",(reason,now,now,reservation_id,reservation['version'])).rowcount
        if changed!=1: _error('concurrent_update')
        _write_order_event(conn,reservation,'release',reason,available,available+amount,locked,locked-amount,key,digest,request_id,now,event_id=event_id)
        after={k:reservation[k] for k in ('market_id','side','outcome','quantity','limit_price_micro','collateral_type','collateral_amount')}
        after.update(status='released',release_reason=reason)
        insert_audit_event(conn,event_type='v2_order_collateral_cancelled' if reason=='cancelled' else 'v2_order_collateral_rejected',user_id=reservation['participant_id'],request_id=request_id,reference_type='order_collateral_reservation',reference_id=str(reservation_id),after=after,note='v2 order collateral released')
        current=conn.execute('select * from order_collateral_reservations where id=?',(reservation_id,)).fetchone()
        if verify_audit_chain(conn)['integrity_status']!='verified': _error('audit_invalid')
        if not point_order_payload_matches(event,current): _error('release_source_invalid')
        _audit(conn,event,current,reason); _ledger(conn,event,current,1)
        history=conn.execute('select role,balance_before,delta,balance_after from v4_history_event where operation_id=? order by event_seq',(op,)).fetchall()
        expected=[('ORDER_AVAILABLE',available,amount,available+amount),('ORDER_LOCKED',locked,-amount,locked-amount)]
        if [tuple(row) for row in history]!=expected: _error('history_invalid')
        buckets=conn.execute('''select b.kind,b.account_id,b.generation_id from v4_history_event e
            join v4_history_bucket b on b.bucket_id=e.bucket_id where e.operation_id=? order by e.event_seq''',(op,)).fetchall()
        if [tuple(row) for row in buckets]!=[('POINT_AVAILABLE',reservation['account_id'],generation),('POINT_LOCKED',reservation['account_id'],generation)]: _error('history_invalid')
        live=conn.execute('select available_micro,locked_micro from point_accounts where account_id=?',(reservation['account_id'],)).fetchone()
        if live is None or tuple(live)!=(available+amount,locked-amount): _error('history_invalid')
        evidence=conn.execute('select event_seq,generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after from v4_history_event where operation_id=? order by event_seq',(op,)).fetchall()
        manifest_data={'format':'v5_release_manifest_v1','operation_id':op,'source':dict(event),
                       'reservation':dict(current),'history':[dict(row) for row in evidence]}
        manifest=hashlib.sha256(json.dumps(manifest_data,sort_keys=True,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()).hexdigest()
        conn.execute('insert into v4_history_finalized(operation_id,manifest_sha256) values (?,?)',(op,manifest))
        if conn.execute('select manifest_sha256 from v4_history_finalized where operation_id=?',(op,)).fetchone()[0]!=manifest: _error('history_invalid')
        if conn.execute("select count(*) from v4_history_operation o join v4_history_finalized f on f.operation_id=o.operation_id where o.source_type='order_collateral_event' and o.collateral_id=?",(event_id,)).fetchone()[0]!=1: _error('history_invalid')
        if conn.execute('delete from v4_history_context where operation_id=? and used=1',(op,)).rowcount!=1: _error('history_invalid')
        try: validate_v5_schema(conn)
        except (sqlite3.Error,ValueError): _error('schema_invalid')
        return _reservation_result(current,False)
