"""Isolated trusted SELL reserve writer; not a runtime API or global verifier.

The caller supplies authorization and must not expose arbitrary SQL access.
"""
import hashlib
import json
import sqlite3
import uuid

from app.collateral_ledger import (CollateralLedgerError, _get_open_market, _insert_order_event, _now,
    _participant_id, _payload_hash, _reservation_key, _reservation_result, _write_order_event)
from app.storage import insert_audit_event, verify_audit_chain
from app.v2_three_mode_schema_v6 import validate_v6_schema

ENGINE = 'collateralized_clob_v2'
MAXINT = 9223372036854775807


def _fail(code):
    raise CollateralLedgerError(code)


def _audit(conn, event, reservation):
    rows=conn.execute("select user_id,request_id,after_json from demo_audit_events where reference_type='order_collateral_reservation' and reference_id=? and event_type='v2_order_collateral_reserved'",(str(reservation['id']),)).fetchall()
    expected={k:reservation[k] for k in ('market_id','side','outcome','quantity','limit_price_micro','collateral_type','collateral_amount')}
    expected['status']='reserved'
    try:
        if len(rows)!=1 or rows[0]['user_id']!=reservation['participant_id'] or rows[0]['request_id']!=event['request_id'] or json.loads(rows[0]['after_json'])!=expected: _fail('audit_invalid')
    except (ValueError,TypeError): _fail('audit_invalid')


def _manifest(event, reservation, operation, history):
    identity = ('id','engine_key','account_id','participant_id','market_id','side','outcome',
                'quantity','limit_price_micro','collateral_type','collateral_amount','contract_version')
    if (reservation['created_at'] != event['created_at'] or event['reservation_id'] != reservation['id']
        or event['account_id'] != reservation['account_id'] or event['engine_key'] != reservation['engine_key']
        or event['event_type'] != 'reserve' or event['asset_type'] != 'share'
        or event['asset_amount'] != reservation['collateral_amount'] or reservation['side'] != 'SELL'
        or reservation['collateral_type'] != 'share' or reservation['contract_version'] != 1):
        _fail('source_invalid')
    snapshot = {k: reservation[k] for k in identity}
    snapshot.update(status='reserved', release_reason=None, version=0, created_at=event['created_at'],
                    updated_at=event['created_at'], released_at=None, remaining_collateral=reservation['collateral_amount'],
                    consumed_collateral=0, released_collateral=0, consumed_at=None)
    data={'format':'v6_sell_reserve_manifest_v1','source':dict(event),'reservation':snapshot,'operation_id':operation,'history':[dict(x) for x in history]}
    return hashlib.sha256(json.dumps(data,sort_keys=True,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()).hexdigest()


def _evidence(conn, event, reservation, generation, *, finalized):
    payload={'operation':'order_collateral_reserve','participant_id':reservation['participant_id'],'market_id':reservation['market_id'],'side':'SELL','outcome':reservation['outcome'],'quantity':reservation['quantity'],'limit_price_micro':reservation['limit_price_micro']}
    if (event['payload_hash']!=_payload_hash(payload) or event['event_type']!='reserve' or event['release_reason'] is not None
        or event['asset_type']!='share' or event['asset_amount']!=reservation['quantity'] or event['asset_amount']!=reservation['collateral_amount']
        or event['reservation_id']!=reservation['id'] or event['account_id']!=reservation['account_id']
        or event['engine_key']!=ENGINE or reservation['engine_key']!=ENGINE or reservation['side']!='SELL'
        or reservation['collateral_type']!='share' or reservation['contract_version']!=1
        or event['available_before']-event['available_after']!=event['asset_amount']
        or event['locked_after']-event['locked_before']!=event['asset_amount']): _fail('source_invalid')
    op=conn.execute("select * from v4_history_operation where source_type='order_collateral_event' and collateral_id=?",(event['id'],)).fetchone()
    if op is None or op['generation_id']!=generation: _fail('history_invalid')
    history=conn.execute('select event_seq,generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after from v4_history_event where operation_id=? order by event_seq',(op['operation_id'],)).fetchall()
    expected=[('ORDER_AVAILABLE',event['available_before'],-event['asset_amount'],event['available_after']),('ORDER_LOCKED',event['locked_before'],event['asset_amount'],event['locked_after'])]
    if [(x['role'],x['balance_before'],x['delta'],x['balance_after']) for x in history]!=expected: _fail('history_invalid')
    buckets=conn.execute('select b.kind,b.generation_id,b.account_id,b.market_id,b.outcome from v4_history_event e join v4_history_bucket b on b.bucket_id=e.bucket_id where e.operation_id=? order by e.event_seq',(op['operation_id'],)).fetchall()
    if [tuple(x) for x in buckets]!=[(kind,generation,reservation['account_id'],reservation['market_id'],reservation['outcome']) for kind in ('SHARE_AVAILABLE','SHARE_LOCKED')]: _fail('history_invalid')
    ledger=conn.execute('select * from order_collateral_ledger_entries where event_id=?',(event['id'],)).fetchall()
    actual={(x['balance_bucket'],x['delta'],x['balance_before'],x['balance_after']) for x in ledger}
    if len(ledger)!=2 or actual!={(('available' if i==0 else 'locked'),x[2],x[1],x[3]) for i,x in enumerate(expected)} or any(x['reservation_id']!=reservation['id'] or x['account_id']!=reservation['account_id'] or x['market_id']!=reservation['market_id'] or x['outcome']!=reservation['outcome'] or x['asset_type']!='share' or x['engine_key']!=ENGINE or x['request_id']!=event['request_id'] for x in ledger): _fail('ledger_invalid')
    _audit(conn,event,reservation)
    manifest=_manifest(event,reservation,op['operation_id'],history)
    if finalized:
        row=conn.execute('select manifest_sha256 from v4_history_finalized where operation_id=?',(op['operation_id'],)).fetchone()
        if row is None or row[0]!=manifest: _fail('manifest_invalid')
    return op['operation_id'],manifest


def _tails(conn, generation, account, market, outcome):
    rows=conn.execute("select * from v4_history_bucket where generation_id=? and account_id=? and market_id=? and outcome=? and kind in ('SHARE_AVAILABLE','SHARE_LOCKED')",(generation,account,market,outcome)).fetchall()
    if len(rows)!=2 or {r['kind'] for r in rows}!={'SHARE_AVAILABLE','SHARE_LOCKED'}: _fail('history_bucket_invalid')
    position=conn.execute('select * from outcome_positions where account_id=? and market_id=? and outcome=?',(account,market,outcome)).fetchone()
    if position is None: _fail('position_missing')
    for b in rows:
        if conn.execute('select 1 from v4_history_event e left join v4_history_finalized f on f.operation_id=e.operation_id where e.bucket_id=? and f.operation_id is null',(b['bucket_id'],)).fetchone(): _fail('history_invalid')
        tail=conn.execute('select balance_after from v4_history_event where bucket_id=? order by event_seq desc limit 1',(b['bucket_id'],)).fetchone()
        if (tail[0] if tail else b['opening_value'])!=position['available_shares' if b['kind']=='SHARE_AVAILABLE' else 'locked_shares']: _fail('history_invalid')
    return position


def reserve_sell_collateral_v6(conn, *, participant_id, account_id, market_id, outcome, generation_id, quantity, limit_price_micro, idempotency_key, request_id=None):
    if conn.row_factory is not sqlite3.Row or conn.execute('pragma foreign_keys').fetchone()[0]!=1 or conn.in_transaction: _fail('connection_invalid')
    participant=_participant_id(participant_id); key=_reservation_key(idempotency_key)
    if type(quantity) is not int or not 1<=quantity<=1000000: _fail('invalid_quantity')
    if type(limit_price_micro) is not int or not 1<=limit_price_micro<=10000: _fail('invalid_limit_price')
    if outcome not in ('YES','NO') or not all(isinstance(x,str) and x for x in (account_id,market_id,generation_id)): _fail('invalid_input')
    payload=_payload_hash({'operation':'order_collateral_reserve','participant_id':participant,'market_id':market_id,'side':'SELL','outcome':outcome,'quantity':quantity,'limit_price_micro':limit_price_micro})
    try:
        conn.execute('BEGIN IMMEDIATE')
        try: validate_v6_schema(conn)
        except (sqlite3.Error,ValueError): _fail('schema_invalid')
        if verify_audit_chain(conn)['integrity_status']!='verified': _fail('audit_invalid')
        account=conn.execute('select * from point_accounts where account_id=?',(account_id,)).fetchone()
        if account is None or account['owner_type']!='participant' or account['owner_id']!=participant or account['engine_key']!=ENGINE: _fail('account_owner_conflict')
        if conn.execute('select 1 from v4_history_generation where generation_id=? and finalized=1',(generation_id,)).fetchone() is None: _fail('generation_invalid')
        existing=conn.execute('select * from order_collateral_events where engine_key=? and account_id=? and idempotency_key=?',(ENGINE,account_id,key)).fetchone()
        if existing:
            if existing['payload_hash']!=payload or existing['event_type']!='reserve': _fail('idempotency_conflict')
            reservation=conn.execute('select * from order_collateral_reservations where id=?',(existing['reservation_id'],)).fetchone()
            if reservation is None or reservation['account_id']!=account_id: _fail('source_invalid')
            if reservation['status']=='released':
                from app.v2_three_mode_release_v6 import verify_released_sell_v6
                # A state-only release is not evidence of a valid transition.
                verify_released_sell_v6(conn,reservation,generation_id)
            else:
                if (reservation['status']!='reserved' or reservation['release_reason'] is not None
                    or reservation['version']!=0 or reservation['created_at']!=existing['created_at']
                    or reservation['updated_at']!=existing['created_at'] or reservation['released_at'] is not None
                    or reservation['remaining_collateral']!=reservation['collateral_amount']
                    or reservation['consumed_collateral']!=0 or reservation['released_collateral']!=0
                    or reservation['consumed_at'] is not None): _fail('reservation_lifecycle_invalid')
                _evidence(conn,existing,reservation,generation_id,finalized=True); _tails(conn,generation_id,account_id,market_id,outcome)
                if conn.execute('select count(*) from order_collateral_events where reservation_id=?',(reservation['id'],)).fetchone()[0]!=1: _fail('reservation_lifecycle_invalid')
            result=_reservation_result(reservation,True); conn.commit(); return result
        _get_open_market(conn,market_id)
        pos=_tails(conn,generation_id,account_id,market_id,outcome)
        available,locked=pos['available_shares'],pos['locked_shares']
        if type(available) is not int or type(locked) is not int or available<quantity: _fail('insufficient_shares')
        if locked>MAXINT-quantity or pos['version']>=MAXINT: _fail('integer_overflow')
        now=_now()
        cur=conn.execute("insert into order_collateral_reservations(engine_key,account_id,participant_id,market_id,side,outcome,quantity,limit_price_micro,collateral_type,collateral_amount,status,created_at,updated_at,contract_version,remaining_collateral,consumed_collateral,released_collateral) values (?,?,?,?,'SELL',?,?,?,'share',?,'reserved',?,?,1,?,0,0)",(ENGINE,account_id,participant,market_id,outcome,quantity,limit_price_micro,quantity,now,now,quantity))
        reservation=conn.execute('select * from order_collateral_reservations where id=?',(cur.lastrowid,)).fetchone()
        eid=_insert_order_event(conn,reservation,'reserve',None,available,available-quantity,locked,locked+quantity,key,payload,request_id,now)
        event=conn.execute('select * from order_collateral_events where id=?',(eid,)).fetchone(); op=uuid.uuid4().hex
        conn.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values (?,?,'order_collateral_event',?)",(op,generation_id,str(eid)))
        conn.execute('insert into v4_history_context(operation_id,guard,source_id,account_id,market_id,reservation_id) values (?,1,?,?,?,?)',(op,eid,account_id,market_id,reservation['id']))
        conn.execute("insert into v6_history_step(operation_id,step_number,guard,step_kind,account_id,market_id,outcome) values (?,1,1,'SELL_SHARE_PAIR',?,?,?)",(op,account_id,market_id,outcome))
        changed=conn.execute('update outcome_positions set available_shares=?,locked_shares=?,version=version+1,updated_at=? where account_id=? and market_id=? and outcome=? and version=?',(available-quantity,locked+quantity,now,account_id,market_id,outcome,pos['version'])).rowcount
        if changed!=1: _fail('concurrent_update')
        _write_order_event(conn,reservation,'reserve',None,available,available-quantity,locked,locked+quantity,key,payload,request_id,now,event_id=eid)
        after={k:reservation[k] for k in ('market_id','side','outcome','quantity','limit_price_micro','collateral_type','collateral_amount')}; after['status']='reserved'
        insert_audit_event(conn,event_type='v2_order_collateral_reserved',user_id=participant,request_id=request_id,reference_type='order_collateral_reservation',reference_id=str(reservation['id']),after=after,note='v2 order collateral reserved')
        if verify_audit_chain(conn)['integrity_status']!='verified': _fail('audit_invalid')
        _,manifest=_evidence(conn,event,reservation,generation_id,finalized=False)
        conn.execute('update v6_history_step set used=1 where operation_id=?',(op,))
        conn.execute('update v4_history_context set used=1 where operation_id=?',(op,))
        conn.execute('insert into v4_history_finalized values (?,?)',(op,manifest))
        if conn.execute('delete from v6_history_step where operation_id=? and used=1',(op,)).rowcount!=1: _fail('history_invalid')
        if conn.execute('delete from v4_history_context where operation_id=? and used=1',(op,)).rowcount!=1: _fail('history_invalid')
        validate_v6_schema(conn); _evidence(conn,event,reservation,generation_id,finalized=True); _tails(conn,generation_id,account_id,market_id,outcome)
        result=_reservation_result(reservation,False); conn.commit(); return result
    except BaseException:
        if conn.in_transaction: conn.rollback()
        raise
