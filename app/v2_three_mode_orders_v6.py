"""Isolated v6 order primitives and atomic NORMAL trade writer; no public runtime.

Consumption calculations do not authorize or perform a database mutation.
"""

MAX_INTEGER = 9223372036854775807


def _integer(value, minimum, maximum, name):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(name + '_invalid')
    return value


def calculate_consumption(order, reservation, quantity, execution_price_micro):
    """Calculate one prospective fill from validated order/reservation fields.

    The returned values are projections only; Stage A does not write fills or
    consume collateral. The caller must validate all other order identities.
    """
    q_total = _integer(order['quantity'], 1, 1000000, 'quantity')
    filled = _integer(order['filled_quantity'], 0, q_total, 'filled_quantity')
    unfilled = _integer(order['unfilled_quantity'], 1, q_total, 'unfilled_quantity')
    fills = _integer(order['fill_count'], 0, 999, 'fill_count')
    limit = _integer(order['limit_price_micro'], 1, 10000, 'limit_price')
    quantity = _integer(quantity, 1, unfilled, 'fill_quantity')
    price = _integer(execution_price_micro, 1, 10000, 'execution_price')
    order_version = _integer(order['version'], 0, MAX_INTEGER - 1, 'order_version')
    reservation_version = _integer(reservation['version'], 0, MAX_INTEGER - 1, 'reservation_version')
    side = order['side']
    if side not in ('BUY', 'SELL') or reservation['side'] != side:
        raise ValueError('side_invalid')
    if (filled + unfilled != q_total or
            (order['status'], filled == 0, fills == 0) not in
            (('OPEN', True, True), ('PARTIALLY_FILLED', False, False)) or
            order['terminal_reason'] is not None or fills > filled):
        raise ValueError('order_lifecycle_invalid')
    if (type(reservation['contract_version']) is not int or reservation['contract_version'] != 2
            or type(reservation['quantity']) is not int or type(reservation['limit_price_micro']) is not int
            or reservation['status'] != 'reserved'
            or reservation['release_reason'] is not None or reservation['released_at'] is not None
            or reservation['consumed_at'] is not None or reservation['quantity'] != q_total
            or reservation['limit_price_micro'] != limit
            or reservation['collateral_type'] != ('point' if side == 'BUY' else 'share')):
        raise ValueError('reservation_lifecycle_invalid')
    if (side == 'BUY' and price > limit) or (side == 'SELL' and price < limit):
        raise ValueError('execution_price_invalid')
    unit = limit if side == 'BUY' else 1
    original = _integer(reservation['collateral_amount'], 1, MAX_INTEGER, 'collateral_amount')
    remaining = _integer(reservation['remaining_collateral'], 1, MAX_INTEGER, 'remaining_collateral')
    consumed = _integer(reservation['consumed_collateral'], 0, MAX_INTEGER, 'consumed_collateral')
    released = _integer(reservation['released_collateral'], 0, MAX_INTEGER, 'released_collateral')
    if (original != q_total * unit or remaining != unfilled * unit
            or consumed != filled * unit or released != 0
            or remaining + consumed + released != original):
        raise ValueError('reservation_counters_invalid')
    delta = quantity * unit
    next_filled, next_unfilled, next_count = filled + quantity, unfilled - quantity, fills + 1
    return {
        'filled_quantity': next_filled,
        'unfilled_quantity': next_unfilled,
        'fill_count': next_count,
        'order_status': 'FILLED' if next_unfilled == 0 else 'PARTIALLY_FILLED',
        'terminal_reason': 'fully_filled' if next_unfilled == 0 else None,
        'order_version': order_version + 1,
        'reservation_status': 'consumed' if next_unfilled == 0 else 'reserved',
        'reservation_version': reservation_version + 1,
        'remaining_collateral': remaining - delta,
        'consumed_collateral': consumed + delta,
        'released_collateral': released,
        'consumed_delta': delta,
        'buy_refund': quantity * (limit - price) if side == 'BUY' else 0,
        'fill_limit_terminalization_required': next_count == 1000 and next_unfilled > 0,
    }


def stage_order_reservation_v6(conn, *, participant_id, account_id, market_id,
                               generation_id, side, outcome, quantity,
                               limit_price_micro, idempotency_key,
                               expires_at_us=None, request_id=None):
    """Capture an isolated version-2 reservation inside caller's write transaction.

    Caller owns BEGIN IMMEDIATE and rollback. Capture alone cannot commit:
    a deferred sentinel FK remains until the separate finalize protocol.
    No command success or replay is exposed. A savepoint rolls back this
    primitive on error; it never commits the caller's transaction.
    """
    import sqlite3
    import time
    import uuid
    from datetime import datetime, timezone, timedelta
    from app.collateral_ledger import (ENGINE_KEY, _get_open_market, _participant_id,
                                       _insert_order_event, _write_order_event)
    from app.storage import insert_audit_event, verify_audit_chain
    from app.v2_three_mode_buy_v6 import _account, _tails as point_tails
    from app.v2_three_mode_reserve_v6 import _tails as share_tails
    from app.v2_three_mode_schema_v6 import validate_v6_schema

    if conn.row_factory is not sqlite3.Row or not conn.in_transaction or conn.execute('pragma foreign_keys').fetchone()[0]!=1:
        raise ValueError('connection_invalid')
    participant = _participant_id(participant_id)
    if not all(isinstance(x,str) and x for x in (account_id,market_id,generation_id)) or side not in ('BUY','SELL') or outcome not in ('YES','NO'):
        raise ValueError('invalid_input')
    quantity = _integer(quantity,1,1000000,'quantity')
    price = _integer(limit_price_micro,1,10000,'limit_price')
    if not isinstance(idempotency_key,str) or not 1<=len(idempotency_key)<=128 or idempotency_key.startswith('sys:') or any(not 32<=ord(c)<=126 for c in idempotency_key):
        raise ValueError('invalid_idempotency_key')
    if expires_at_us is not None:
        _integer(expires_at_us,0,MAX_INTEGER,'expires_at_us')
    if request_id is not None and not isinstance(request_id,str):
        raise ValueError('invalid_request_id')
    conn.execute('SAVEPOINT v6_order_capture')
    try:
        validate_v6_schema(conn)
        if verify_audit_chain(conn)['integrity_status']!='verified':
            raise ValueError('audit_invalid')
        _account(conn,account_id,participant)
        _get_open_market(conn,market_id)
        if conn.execute('select 1 from v4_history_generation where generation_id=? and finalized=1',(generation_id,)).fetchone() is None:
            raise ValueError('generation_invalid')
        if conn.execute('select 1 from order_collateral_events where engine_key=? and account_id=? and idempotency_key=?',(ENGINE_KEY,account_id,idempotency_key)).fetchone():
            raise ValueError('idempotency_conflict')
        row = point_tails(conn,generation_id,account_id) if side=='BUY' else share_tails(conn,generation_id,account_id,market_id,outcome)
        avcol,lkcol,asset,amount = ('available_micro','locked_micro','point',quantity*price) if side=='BUY' else ('available_shares','locked_shares','share',quantity)
        available,locked=row[avcol],row[lkcol]
        if available<amount:
            raise ValueError('insufficient_collateral')
        if locked>MAX_INTEGER-amount or row['version']>=MAX_INTEGER:
            raise ValueError('integer_overflow')
        now_us=time.time_ns()//1000
        if expires_at_us is not None and expires_at_us<=now_us:
            raise ValueError('expiry_invalid')
        now=(datetime(1970,1,1,tzinfo=timezone.utc)+timedelta(microseconds=now_us)).isoformat()
        seq=conn.execute('select last_value from v2_priority_sequence where id=1').fetchone()[0]
        if seq>=MAX_INTEGER:
            raise ValueError('priority_overflow')
        rid=conn.execute("""insert into order_collateral_reservations(engine_key,account_id,participant_id,market_id,side,outcome,quantity,limit_price_micro,collateral_type,collateral_amount,status,created_at,updated_at,contract_version,remaining_collateral,consumed_collateral,released_collateral)
            values (?,?,?,?,?,?,?,?,?,?,'reserved',?,?,2,?,0,0)""",(ENGINE_KEY,account_id,participant,market_id,side,outcome,quantity,price,asset,amount,now,now,amount)).lastrowid
        if conn.execute('update v2_priority_sequence set last_value=last_value+1 where id=1 and last_value=?',(seq,)).rowcount!=1:
            raise ValueError('concurrent_update')
        oid=conn.execute("""insert into v2_orders(reservation_id,engine_key,account_id,participant_id,market_id,side,outcome,quantity,filled_quantity,unfilled_quantity,fill_count,limit_price_micro,status,priority_seq,expires_at_us,created_at_us,updated_at_us,version)
            values (?,?,?,?,?,?,?,?,0,?,0,?,'OPEN',?,?,?,?,0)""",(rid,ENGINE_KEY,account_id,participant,market_id,side,outcome,quantity,quantity,price,seq+1,expires_at_us,now_us,now_us)).lastrowid
        r=conn.execute('select * from order_collateral_reservations where id=?',(rid,)).fetchone()
        # Versioned command payload; the final command binds the same digest.
        payload=_place_hash(participant,account_id,market_id,side,outcome,quantity,price,expires_at_us)
        eid=_insert_order_event(conn,r,'reserve',None,available,available-amount,locked,locked+amount,idempotency_key,payload,request_id,now)
        op='v6-order-'+uuid.uuid4().hex
        conn.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values (?,?,'order_collateral_event',?)",(op,generation_id,str(eid)))
        conn.execute('insert into v4_history_context(operation_id,guard,source_id,account_id,market_id,reservation_id) values (?,1,?,?,?,?)',(op,eid,account_id,market_id,rid))
        if side=='SELL':
            conn.execute("insert into v6_history_step(operation_id,step_number,guard,step_kind,account_id,market_id,outcome) values (?,1,1,'SELL_SHARE_PAIR',?,?,?)",(op,account_id,market_id,outcome))
            changed=conn.execute('update outcome_positions set available_shares=?,locked_shares=?,version=version+1,updated_at=? where account_id=? and market_id=? and outcome=? and version=?',(available-amount,locked+amount,now,account_id,market_id,outcome,row['version'])).rowcount
        else:
            changed=conn.execute('update point_accounts set available_micro=?,locked_micro=?,version=version+1,updated_at=? where account_id=? and version=?',(available-amount,locked+amount,now,account_id,row['version'])).rowcount
        if changed!=1:
            raise ValueError('concurrent_update')
        _write_order_event(conn,r,'reserve',None,available,available-amount,locked,locked+amount,idempotency_key,payload,request_id,now,event_id=eid)
        after={k:r[k] for k in ('market_id','side','outcome','quantity','limit_price_micro','collateral_type','collateral_amount')}
        after['status']='reserved'
        insert_audit_event(conn,event_type='v2_order_collateral_reserved',user_id=participant,request_id=request_id,reference_type='order_collateral_reservation',reference_id=str(rid),after=after)
        if verify_audit_chain(conn)['integrity_status']!='verified':
            raise ValueError('audit_invalid')
        conn.execute('RELEASE v6_order_capture')
        return dict(order_id=oid,reservation_id=rid,operation_id=op,event_id=eid,priority_seq=seq+1,status='staged_not_committable')
    except BaseException:
        conn.execute('ROLLBACK TO v6_order_capture')
        conn.execute('RELEASE v6_order_capture')
        raise


def _place_hash(participant, account_id, market_id, side, outcome, quantity, price, expiry):
    from app.collateral_ledger import ENGINE_KEY, _payload_hash
    return _payload_hash(dict(format='v6_order_place_v1', operation='place', actor_id=participant,
                              engine_key=ENGINE_KEY, account_id=account_id, market_id=market_id,
                              side=side, outcome=outcome, quantity=quantity,
                              limit_price_micro=price, expires_at_us=expiry))


def _admission_response(order):
    return dict(order_id=order['id'], reservation_id=order['reservation_id'], status='OPEN',
                filled_quantity=0, unfilled_quantity=order['quantity'], trade_ids=[])


def _canonical_json(value):
    import json
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def _one(conn, sql, params, error):
    rows = conn.execute(sql, params).fetchall()
    if len(rows) != 1:
        raise ValueError(error)
    return rows[0]


def _admission_evidence(conn, order_id, generation_id, *, finalized):
    """Verify admission-only evidence. Caller owns a coherent transaction/snapshot.

    Reconstruct the exact admission snapshot for an unfilled terminal order.
    Terminal evidence is verified separately; no balance dependence enters the digest.
    """
    import re
    from app.collateral_ledger import ENGINE_KEY, _payload_hash
    from app.v2_three_mode_buy_v6 import _account
    from app.v2_three_mode_reserve_v6 import _audit
    o = _one(conn, 'select * from v2_orders where id=?', (order_id,), 'order_missing')
    r = _one(conn, 'select * from order_collateral_reservations where id=?', (o['reservation_id'],), 'reservation_missing')
    _account(conn, o['account_id'], o['participant_id'])
    sources=conn.execute('select * from order_collateral_events where reservation_id=? order by id',(r['id'],)).fetchall()
    if o['status'] in _TERMINAL_STATUSES.values():
        if not finalized or [x['event_type'] for x in sources]!=['reserve','release']:
            raise ValueError('admission_state_invalid')
        _terminal_identity(o,r,sources[1])
        o=dict(o); r=dict(r)
        o.update(status='OPEN',terminal_reason=None,version=0,updated_at_us=o['created_at_us'])
        r.update(status='reserved',release_reason=None,version=0,updated_at=r['created_at'],released_at=None,
                 remaining_collateral=r['collateral_amount'],released_collateral=0)
    elif o['status'] in ('FILLED','PARTIALLY_FILLED'):
        if (not finalized or not 1 <= o['fill_count'] <= 1000 or
                [x['event_type'] for x in sources] != ['reserve'] + ['consume'] * o['fill_count']):
            raise ValueError('admission_state_invalid')
        o,r=_normal_initial(o,r)
    elif [x['event_type'] for x in sources]!=['reserve']:
        raise ValueError('order_source_invalid')
    if any(o[k] != r[k] for k in ('engine_key','account_id','participant_id','market_id','side','outcome','quantity','limit_price_micro')):
        raise ValueError('order_identity_invalid')
    amount = o['quantity'] * o['limit_price_micro'] if o['side']=='BUY' else o['quantity']
    asset = 'point' if o['side']=='BUY' else 'share'
    if (o['engine_key'] != ENGINE_KEY or o['side'] not in ('BUY','SELL') or o['outcome'] not in ('YES','NO')
            or o['status'] != 'OPEN' or o['filled_quantity'] != 0 or o['unfilled_quantity'] != o['quantity']
            or o['fill_count'] != 0 or o['version'] != 0 or o['terminal_reason'] is not None
            or o['created_at_us'] != o['updated_at_us']
            or (o['expires_at_us'] is not None and o['expires_at_us'] <= o['created_at_us'])
            or r['contract_version'] != 2 or r['status'] != 'reserved' or r['version'] != 0
            or r['collateral_type'] != asset or r['collateral_amount'] != amount or r['remaining_collateral'] != amount
            or r['consumed_collateral'] != 0 or r['released_collateral'] != 0
            or r['release_reason'] is not None or r['released_at'] is not None or r['consumed_at'] is not None
            or r['created_at'] != r['updated_at']):
        raise ValueError('admission_state_invalid')
    e = sources[0]
    payload = _place_hash(o['participant_id'],o['account_id'],o['market_id'],o['side'],o['outcome'],o['quantity'],o['limit_price_micro'],o['expires_at_us'])
    if (e['event_type']!='reserve' or e['release_reason'] is not None or e['engine_key']!=ENGINE_KEY
            or e['account_id']!=r['account_id'] or e['asset_type']!=asset or e['asset_amount']!=amount
            or e['created_at']!=r['created_at'] or e['payload_hash']!=payload
            or e['available_before']-e['available_after']!=amount or e['locked_after']-e['locked_before']!=amount):
        raise ValueError('order_source_invalid')
    key=e['idempotency_key']
    if not isinstance(key,str) or not 1<=len(key)<=128 or key.startswith('sys:') or any(not 32<=ord(c)<=126 for c in key):
        raise ValueError('invalid_idempotency_key')
    op = _one(conn,"select * from v4_history_operation where source_type='order_collateral_event' and collateral_id=?",(e['id'],),'history_invalid')
    oid=op['operation_id']
    if not re.fullmatch('v6-order-[0-9a-f]{32}',oid) or op['generation_id']!=generation_id:
        raise ValueError('history_invalid')
    h=conn.execute('select * from v4_history_event where operation_id=? order by event_seq',(oid,)).fetchall()
    expected=[('ORDER_AVAILABLE',e['available_before'],-amount,e['available_after']),('ORDER_LOCKED',e['locked_before'],amount,e['locked_after'])]
    if [(x['role'],x['balance_before'],x['delta'],x['balance_after']) for x in h]!=expected or any(x['generation_id']!=generation_id for x in h):
        raise ValueError('history_invalid')
    b=conn.execute('select b.kind,b.generation_id,b.account_id,b.market_id,b.outcome from v4_history_event h join v4_history_bucket b on b.bucket_id=h.bucket_id where h.operation_id=? order by event_seq',(oid,)).fetchall()
    kinds=('POINT_AVAILABLE','POINT_LOCKED') if asset=='point' else ('SHARE_AVAILABLE','SHARE_LOCKED')
    if [tuple(x) for x in b]!=[(k,generation_id,r['account_id'],None if asset=='point' else r['market_id'],None if asset=='point' else r['outcome']) for k in kinds]:
        raise ValueError('history_invalid')
    l=conn.execute('select * from order_collateral_ledger_entries where event_id=? order by id',(e['id'],)).fetchall()
    if len(l)!=2 or {(x['balance_bucket'],x['balance_before'],x['delta'],x['balance_after']) for x in l}!={('available',*expected[0][1:]),('locked',*expected[1][1:])} or any(
            x['reservation_id']!=r['id'] or x['engine_key']!=ENGINE_KEY or x['account_id']!=r['account_id'] or x['market_id']!=r['market_id'] or x['outcome']!=r['outcome'] or x['asset_type']!=asset or x['created_at']!=e['created_at'] or x['request_id']!=e['request_id'] for x in l):
        raise ValueError('ledger_invalid')
    _audit(conn,e,r)
    audit=_one(conn,"select id,event_hash from demo_audit_events where reference_type='order_collateral_reservation' and reference_id=? and event_type='v2_order_collateral_reserved'",(str(r['id']),),'audit_invalid')
    cmd=_one(conn,"select * from v2_command_results where engine_key=? and actor_id=? and operation='place' and idempotency_key=?",(ENGINE_KEY,o['participant_id'],key),'command_invalid')
    if cmd['payload_hash']!=payload or cmd['response_status']!=200 or cmd['created_at_us']!=o['created_at_us'] or cmd['response_json']!=_canonical_json(_admission_response(o)):
        raise ValueError('command_invalid')
    digest=_payload_hash(dict(format='v6_order_admission_manifest_v1', operation=dict(op), order=dict(o), reservation=dict(r),
                              source=dict(e), history=[dict(x) for x in h], ledger=[dict(x) for x in l],
                              audit=dict(audit), command=dict(cmd)))
    if finalized:
        f=_one(conn,'select manifest_sha256 from v4_history_finalized where operation_id=?',(oid,),'manifest_invalid')
        if f[0]!=digest:
            raise ValueError('manifest_invalid')
    return oid,digest,_admission_response(o)


def verify_order_admission_v6(conn, *, order_id, generation_id):
    """Read-only admission evidence; caller owns snapshot and audit validation."""
    digest=_admission_evidence(conn,order_id,generation_id,finalized=True)[1]
    _verify_admission_lifecycle(conn, order_id, generation_id)
    return digest


def _verify_admission_lifecycle(conn, order_id, generation_id):
    o = _one(conn, 'select * from v2_orders where id=?', (order_id,), 'order_missing')
    if o['status'] in _TERMINAL_STATUSES.values():
        _terminal_evidence(conn, order_id, generation_id, finalized=True)
    elif o['status'] in ('FILLED', 'PARTIALLY_FILLED'):
        cache = {}
        snapshots = _order_trade_snapshots(conn, o, generation_id, cache)
        for trade_id in snapshots:
            _normal_trade_evidence(conn, trade_id, generation_id, finalized=True, snapshots=cache)


def admit_order_isolated_v6(conn, *, participant_id, account_id, market_id, generation_id,
                            side, outcome, quantity, limit_price_micro, idempotency_key,
                            expires_at_us=None, request_id=None):
    """Isolated draft only: no runtime entry point or matching support.

    Own a clean transaction. Return the exact persisted response on replay;
    caller-supplied authentication is assumed, not implemented here.
    """
    import sqlite3
    from app.collateral_ledger import ENGINE_KEY, _participant_id, _require_engine
    from app.v2_three_mode_buy_v6 import _account, _tails as point_tails
    from app.v2_three_mode_reserve_v6 import _tails as share_tails
    from app.v2_three_mode_schema_v6 import validate_v6_schema
    from app.storage import verify_audit_chain
    if conn.row_factory is not sqlite3.Row or conn.in_transaction or conn.execute('pragma foreign_keys').fetchone()[0]!=1:
        raise ValueError('connection_invalid')
    participant=_participant_id(participant_id)
    if not all(isinstance(x,str) and x for x in (account_id,market_id,generation_id)) or side not in ('BUY','SELL') or outcome not in ('YES','NO'):
        raise ValueError('invalid_input')
    quantity=_integer(quantity,1,1000000,'quantity')
    price=_integer(limit_price_micro,1,10000,'limit_price')
    if not isinstance(idempotency_key,str) or not 1<=len(idempotency_key)<=128 or idempotency_key.startswith('sys:') or any(not 32<=ord(c)<=126 for c in idempotency_key):
        raise ValueError('invalid_idempotency_key')
    if expires_at_us is not None: _integer(expires_at_us,0,MAX_INTEGER,'expires_at_us')
    if request_id is not None and not isinstance(request_id,str): raise ValueError('invalid_request_id')
    payload=_place_hash(participant,account_id,market_id,side,outcome,quantity,price,expires_at_us)
    conn.execute('BEGIN IMMEDIATE')
    try:
        validate_v6_schema(conn)
        if verify_audit_chain(conn)['integrity_status']!='verified': raise ValueError('audit_invalid')
        _account(conn,account_id,participant)
        if conn.execute("select 1 from demo_users where user_id=? union all select 1 from user_accounts where participant_id=? and account_status='active' limit 1",(participant,participant)).fetchone() is None:
            raise ValueError('participant_missing')
        cmd=conn.execute("select * from v2_command_results where engine_key=? and actor_id=? and operation='place' and idempotency_key=?",(ENGINE_KEY,participant,idempotency_key)).fetchone()
        if cmd is not None:
            if cmd['payload_hash']!=payload: raise ValueError('idempotency_conflict')
            link=_one(conn,"select o.id from v2_orders o join order_collateral_events e on e.reservation_id=o.reservation_id where e.engine_key=? and e.account_id=? and e.idempotency_key=? and e.event_type='reserve'",(ENGINE_KEY,account_id,idempotency_key),'command_invalid')
            order_id=link[0]
            _,_,response=_admission_evidence(conn,order_id,generation_id,finalized=True)
            _verify_admission_lifecycle(conn, order_id, generation_id)
            if cmd['response_json']!=_canonical_json(response): raise ValueError('command_invalid')
        else:
            _require_engine(conn)
            s=stage_order_reservation_v6(conn,participant_id=participant,account_id=account_id,market_id=market_id,
                                         generation_id=generation_id,side=side,outcome=outcome,quantity=quantity,
                                         limit_price_micro=price,idempotency_key=idempotency_key,expires_at_us=expires_at_us,request_id=request_id)
            oid=s['operation_id']; order_id=s['order_id']
            if side=='SELL':
                if conn.execute('update v6_history_step set used=1 where operation_id=? and used=0',(oid,)).rowcount!=1: raise ValueError('history_invalid')
                if conn.execute('update v4_history_context set used=1 where operation_id=? and used=0',(oid,)).rowcount!=1: raise ValueError('history_invalid')
            o=_one(conn,'select * from v2_orders where id=?',(order_id,),'order_missing')
            response=_admission_response(o)
            conn.execute("insert into v2_command_results(engine_key,actor_id,operation,idempotency_key,payload_hash,response_status,response_json,created_at_us) values (?,?,'place',?,?,200,?,?)",(ENGINE_KEY,participant,idempotency_key,payload,_canonical_json(response),o['created_at_us']))
            actual,digest,_=_admission_evidence(conn,order_id,generation_id,finalized=False)
            if actual!=oid: raise ValueError('history_invalid')
            conn.execute('insert into v4_history_finalized values (?,?)',(oid,digest))
            if side=='SELL' and conn.execute('delete from v6_history_step where operation_id=? and used=1',(oid,)).rowcount!=1: raise ValueError('history_invalid')
            if conn.execute('delete from v4_history_context where operation_id=? and used=1',(oid,)).rowcount!=1: raise ValueError('history_invalid')
            if conn.execute('delete from v6_order_pending where reservation_id=?',(s['reservation_id'],)).rowcount!=1: raise ValueError('history_invalid')
            validate_v6_schema(conn)
            _admission_evidence(conn,order_id,generation_id,finalized=True)
        if side=='BUY': point_tails(conn,generation_id,account_id)
        else: share_tails(conn,generation_id,account_id,market_id,outcome)
        if verify_audit_chain(conn)['integrity_status']!='verified': raise ValueError('audit_invalid')
        conn.commit()
        return response
    except BaseException:
        if conn.in_transaction: conn.rollback()
        raise

_TERMINAL_STATUSES = {'cancelled':'CANCELLED','rejected':'REJECTED','expired':'EXPIRED'}


def _terminal_identity(o, r, e):
    from datetime import datetime, timezone, timedelta
    reason=e['release_reason']
    if (reason not in _TERMINAL_STATUSES or o['status']!=_TERMINAL_STATUSES[reason]
            or o['terminal_reason']!=reason or o['version']!=1 or o['filled_quantity']!=0
            or o['unfilled_quantity']!=o['quantity'] or o['fill_count']!=0
            or o['updated_at_us']<o['created_at_us'] or r['contract_version']!=2
            or r['status']!='released' or r['version']!=1 or r['remaining_collateral']!=0
            or r['consumed_collateral']!=0 or r['released_collateral']!=r['collateral_amount']
            or r['release_reason']!=reason or r['released_at']!=e['created_at'] or r['updated_at']!=e['created_at']
            or r['consumed_at'] is not None or e['event_type']!='release' or e['reservation_id']!=r['id']
            or e['created_at']!=(datetime(1970,1,1,tzinfo=timezone.utc)+timedelta(microseconds=o['updated_at_us'])).isoformat()
            or (reason=='expired' and (o['expires_at_us'] is None or o['updated_at_us']<o['expires_at_us']))):
        raise ValueError('terminal_state_invalid')


def _terminal_actor(o, reason):
    return {'cancelled':o['participant_id'],'rejected':'admin:legacy','expired':'sys:expiry'}[reason]


def _terminal_key(o):
    if o['expires_at_us'] is None:
        raise ValueError('expiry_invalid')
    return f"sys:expire:{o['id']}:{o['expires_at_us']}"


def _terminal_payload(o, reason):
    from app.collateral_ledger import _payload_hash
    return _payload_hash(dict(format='v6_order_terminal_v1',operation={'cancelled':'cancel','rejected':'reject','expired':'expire'}[reason],
        actor_id=_terminal_actor(o,reason),engine_key=o['engine_key'],order_id=o['id'],reservation_id=o['reservation_id'],
        participant_id=o['participant_id'],account_id=o['account_id'],market_id=o['market_id'],reason=reason,
        expires_at_us=o['expires_at_us'] if reason=='expired' else None))


def _terminal_response(o,r):
    return dict(order_id=o['id'],reservation_id=r['id'],status=o['status'],terminal_reason=o['terminal_reason'],
        filled_quantity=0,unfilled_quantity=o['quantity'],released_collateral=r['collateral_amount'])


def _terminal_audit_payload(o,r,reason):
    after={k:r[k] for k in ('market_id','side','outcome','quantity','limit_price_micro','collateral_type','collateral_amount')}
    after.update(status='released',release_reason=reason,order_id=o['id'],actor_id=_terminal_actor(o,reason),released_collateral=r['collateral_amount'])
    return after


def _terminal_evidence(conn,order_id,generation_id,*,finalized):
    import json
    import re
    from app.collateral_ledger import ENGINE_KEY,_payload_hash
    o=_one(conn,'select * from v2_orders where id=?',(order_id,),'order_missing')
    r=_one(conn,'select * from order_collateral_reservations where id=?',(o['reservation_id'],),'reservation_missing')
    e=_one(conn,"select * from order_collateral_events where reservation_id=? and event_type='release'",(r['id'],),'terminal_source_invalid')
    _terminal_identity(o,r,e)
    _,admission_digest,_=_admission_evidence(conn,order_id,generation_id,finalized=True)
    amount=r['collateral_amount']; asset=r['collateral_type']; reason=e['release_reason']; actor=_terminal_actor(o,reason)
    payload=_terminal_payload(o,reason); key=e['idempotency_key']
    if (e['account_id']!=r['account_id'] or e['engine_key']!=ENGINE_KEY or e['asset_type']!=asset or e['asset_amount']!=amount
            or e['payload_hash']!=payload or e['available_after']-e['available_before']!=amount or e['locked_before']-e['locked_after']!=amount
            or (reason=='expired' and key!=_terminal_key(o))
            or (reason!='expired' and (not isinstance(key,str) or not 1<=len(key)<=128 or key.startswith('sys:') or any(not 32<=ord(c)<=126 for c in key)))):
        raise ValueError('terminal_source_invalid')
    op=_one(conn,"select * from v4_history_operation where source_type='order_collateral_event' and collateral_id=?",(e['id'],),'history_invalid')
    oid=op['operation_id']
    if not re.fullmatch('v6-terminal-[0-9a-f]{32}',oid) or op['generation_id']!=generation_id:
        raise ValueError('history_invalid')
    h=conn.execute('select * from v4_history_event where operation_id=? order by event_seq',(oid,)).fetchall()
    expected=[('ORDER_AVAILABLE',e['available_before'],amount,e['available_after']),('ORDER_LOCKED',e['locked_before'],-amount,e['locked_after'])]
    if [(x['role'],x['balance_before'],x['delta'],x['balance_after']) for x in h]!=expected or any(x['generation_id']!=generation_id for x in h):
        raise ValueError('history_invalid')
    b=conn.execute('select b.kind,b.generation_id,b.account_id,b.market_id,b.outcome from v4_history_event h join v4_history_bucket b on b.bucket_id=h.bucket_id where h.operation_id=? order by event_seq',(oid,)).fetchall()
    kinds=('POINT_AVAILABLE','POINT_LOCKED') if asset=='point' else ('SHARE_AVAILABLE','SHARE_LOCKED')
    if [tuple(x) for x in b]!=[(k,generation_id,r['account_id'],None if asset=='point' else r['market_id'],None if asset=='point' else r['outcome']) for k in kinds]:
        raise ValueError('history_invalid')
    prior=conn.execute("select max(h.event_seq) from v4_history_event h join v4_history_operation op on op.operation_id=h.operation_id join order_collateral_events e on e.id=op.collateral_id where e.reservation_id=? and e.event_type='reserve'",(r['id'],)).fetchone()[0]
    if prior is None or prior>=h[0]['event_seq']:
        raise ValueError('history_invalid')
    l=conn.execute('select * from order_collateral_ledger_entries where event_id=? order by id',(e['id'],)).fetchall()
    if len(l)!=2 or {(x['balance_bucket'],x['balance_before'],x['delta'],x['balance_after']) for x in l}!={('available',*expected[0][1:]),('locked',*expected[1][1:])} or any(
            x['reservation_id']!=r['id'] or x['engine_key']!=ENGINE_KEY or x['account_id']!=r['account_id'] or x['market_id']!=r['market_id'] or x['outcome']!=r['outcome'] or x['asset_type']!=asset or x['created_at']!=e['created_at'] or x['request_id']!=e['request_id'] for x in l):
        raise ValueError('ledger_invalid')
    audit=_one(conn,"select id,event_hash,user_id,request_id,after_json from demo_audit_events where reference_type='order_collateral_reservation' and reference_id=? and event_type=?",(str(r['id']),'v2_order_collateral_'+reason),'audit_invalid')
    if audit['user_id']!=actor or audit['request_id']!=e['request_id'] or json.loads(audit['after_json'])!=_terminal_audit_payload(o,r,reason):
        raise ValueError('audit_invalid')
    response=_terminal_response(o,r); cmd=None
    if reason!='expired':
        cmd=_one(conn,'select * from v2_command_results where engine_key=? and actor_id=? and operation=? and idempotency_key=?',(ENGINE_KEY,actor,'cancel' if reason=='cancelled' else 'reject',key),'command_invalid')
        if cmd['payload_hash']!=payload or cmd['response_status']!=200 or cmd['created_at_us']!=o['updated_at_us'] or cmd['response_json']!=_canonical_json(response):
            raise ValueError('command_invalid')
    digest=_payload_hash(dict(format='v6_order_terminal_manifest_v1',admission_manifest_sha256=admission_digest,operation=dict(op),order=dict(o),reservation=dict(r),source=dict(e),history=[dict(x) for x in h],ledger=[dict(x) for x in l],audit={k:audit[k] for k in ('id','event_hash')},command=dict(cmd) if cmd is not None else None))
    if finalized:
        f=_one(conn,'select manifest_sha256 from v4_history_finalized where operation_id=?',(oid,),'manifest_invalid')
        if f[0]!=digest: raise ValueError('manifest_invalid')
    return oid,digest,response


def verify_order_terminal_v6(conn,*,order_id,generation_id):
    """Read-only terminal evidence; caller owns snapshot and audit validation."""
    return _terminal_evidence(conn,order_id,generation_id,finalized=True)[1]


def terminate_order_isolated_v6(conn,*,order_id,generation_id,reason,idempotency_key=None,
                                 participant_id=None,admin_authorized=False,request_id=None):
    """Internal draft terminal writer. No partial fills or public routing.

    Cancel requires the authenticated owner, reject the authorized technical
    admin, expiry is an internal call using the server clock and system key.
    The writer owns BEGIN IMMEDIATE and rollback, including COMMIT failures.
    """
    import sqlite3
    import time
    import uuid
    from datetime import datetime,timezone,timedelta
    from app.collateral_ledger import ENGINE_KEY,_participant_id,_insert_order_event,_write_order_event
    from app.v2_three_mode_buy_v6 import _account,_tails as point_tails
    from app.v2_three_mode_reserve_v6 import _tails as share_tails
    from app.v2_three_mode_schema_v6 import validate_v6_schema
    from app.storage import insert_audit_event,verify_audit_chain
    if conn.row_factory is not sqlite3.Row or conn.in_transaction or conn.execute('pragma foreign_keys').fetchone()[0]!=1:
        raise ValueError('connection_invalid')
    _integer(order_id,1,MAX_INTEGER,'order_id')
    if not isinstance(generation_id,str) or not generation_id or not isinstance(reason,str) or reason not in _TERMINAL_STATUSES:
        raise ValueError('invalid_input')
    if request_id is not None and not isinstance(request_id,str): raise ValueError('invalid_request_id')
    if reason=='cancelled':
        participant=_participant_id(participant_id)
        if admin_authorized is not False: raise ValueError('authorization_invalid')
    elif reason=='rejected':
        if admin_authorized is not True or participant_id is not None: raise ValueError('admin_authorization_required')
    elif participant_id is not None or admin_authorized is not False or idempotency_key is not None:
        raise ValueError('expiry_internal_only')
    if reason!='expired' and (not isinstance(idempotency_key,str) or not 1<=len(idempotency_key)<=128 or idempotency_key.startswith('sys:') or any(not 32<=ord(c)<=126 for c in idempotency_key)):
        raise ValueError('invalid_idempotency_key')
    conn.execute('BEGIN IMMEDIATE')
    try:
        validate_v6_schema(conn)
        if verify_audit_chain(conn)['integrity_status']!='verified': raise ValueError('audit_invalid')
        o=_one(conn,'select * from v2_orders where id=?',(order_id,),'order_missing')
        r=_one(conn,'select * from order_collateral_reservations where id=?',(o['reservation_id'],),'reservation_missing')
        _account(conn,o['account_id'],o['participant_id'])
        if reason=='cancelled' and participant!=o['participant_id']: raise ValueError('order_not_owned')
        actor=_terminal_actor(o,reason); key=_terminal_key(o) if reason=='expired' else idempotency_key
        payload=_terminal_payload(o,reason); operation='cancel' if reason=='cancelled' else 'reject'
        existing=conn.execute('select * from order_collateral_events where engine_key=? and account_id=? and idempotency_key=?',(ENGINE_KEY,o['account_id'],key)).fetchone()
        cmd=None if reason=='expired' else conn.execute('select * from v2_command_results where engine_key=? and actor_id=? and operation=? and idempotency_key=?',(ENGINE_KEY,actor,operation,key)).fetchone()
        if existing is not None or cmd is not None:
            if (existing is None or existing['event_type']!='release' or existing['release_reason']!=reason or existing['reservation_id']!=r['id'] or existing['payload_hash']!=payload or (reason!='expired' and (cmd is None or cmd['payload_hash']!=payload))): raise ValueError('idempotency_conflict')
            _,_,response=_terminal_evidence(conn,order_id,generation_id,finalized=True)
            if cmd is not None and cmd['response_json']!=_canonical_json(response): raise ValueError('command_invalid')
        else:
            if o['status']!='OPEN' or r['status']!='reserved': raise ValueError('order_not_open')
            _admission_evidence(conn,order_id,generation_id,finalized=True)
            now_us=time.time_ns()//1000
            if now_us<o['created_at_us'] or (reason=='expired' and now_us<o['expires_at_us']): raise ValueError('expiry_invalid' if reason=='expired' else 'clock_invalid')
            now=(datetime(1970,1,1,tzinfo=timezone.utc)+timedelta(microseconds=now_us)).isoformat()
            account,market,outcome=o['account_id'],o['market_id'],o['outcome']
            side=o['side']; amount=r['collateral_amount']
            row=point_tails(conn,generation_id,account) if side=='BUY' else share_tails(conn,generation_id,account,market,outcome)
            available,locked=(row['available_micro'],row['locked_micro']) if side=='BUY' else (row['available_shares'],row['locked_shares'])
            if locked<amount: raise ValueError('insufficient_locked_collateral')
            if available>MAX_INTEGER-amount or row['version']>=MAX_INTEGER: raise ValueError('integer_overflow')
            conn.execute('insert into v6_order_terminal_pending values (?,?,?,?,?,?,?,1)',(order_id,reason,actor,key,payload,now_us,now))
            eid=_insert_order_event(conn,r,'release',reason,available,available+amount,locked,locked-amount,key,payload,request_id,now)
            oid='v6-terminal-'+uuid.uuid4().hex
            conn.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values (?,?,'order_collateral_event',?)",(oid,generation_id,str(eid)))
            conn.execute('insert into v4_history_context(operation_id,guard,source_id,account_id,market_id,reservation_id) values (?,1,?,?,?,?)',(oid,eid,account,market,r['id']))
            if side=='SELL':
                conn.execute("insert into v6_history_step(operation_id,step_number,guard,step_kind,account_id,market_id,outcome) values (?,1,1,'SELL_SHARE_PAIR',?,?,?)",(oid,account,market,outcome))
                changed=conn.execute('update outcome_positions set available_shares=?,locked_shares=?,version=version+1,updated_at=? where account_id=? and market_id=? and outcome=? and version=?',(available+amount,locked-amount,now,account,market,outcome,row['version'])).rowcount
            else:
                changed=conn.execute('update point_accounts set available_micro=?,locked_micro=?,version=version+1,updated_at=? where account_id=? and version=?',(available+amount,locked-amount,now,account,row['version'])).rowcount
            if changed!=1: raise ValueError('concurrent_update')
            _write_order_event(conn,r,'release',reason,available,available+amount,locked,locked-amount,key,payload,request_id,now,event_id=eid)
            insert_audit_event(conn,event_type='v2_order_collateral_'+reason,user_id=actor,request_id=request_id,reference_type='order_collateral_reservation',reference_id=str(r['id']),after=_terminal_audit_payload(o,r,reason))
            if side=='SELL' and conn.execute('update v6_history_step set used=1 where operation_id=? and used=0',(oid,)).rowcount!=1: raise ValueError('history_invalid')
            if conn.execute("update order_collateral_reservations set status='released',release_reason=?,released_at=?,updated_at=?,version=1,remaining_collateral=0,released_collateral=collateral_amount where id=? and status='reserved' and version=0",(reason,now,now,r['id'])).rowcount!=1: raise ValueError('concurrent_update')
            if conn.execute('update v2_orders set status=?,terminal_reason=?,updated_at_us=?,version=1 where id=? and status=\'OPEN\' and version=0',(_TERMINAL_STATUSES[reason],reason,now_us,order_id)).rowcount!=1: raise ValueError('concurrent_update')
            if side=='SELL' and conn.execute('update v4_history_context set used=1 where operation_id=? and used=0',(oid,)).rowcount!=1: raise ValueError('history_invalid')
            o=_one(conn,'select * from v2_orders where id=?',(order_id,),'order_missing'); r=_one(conn,'select * from order_collateral_reservations where id=?',(o['reservation_id'],),'reservation_missing')
            response=_terminal_response(o,r)
            if reason!='expired': conn.execute('insert into v2_command_results(engine_key,actor_id,operation,idempotency_key,payload_hash,response_status,response_json,created_at_us) values (?,?,?,?,?,200,?,?)',(ENGINE_KEY,actor,operation,key,payload,_canonical_json(response),now_us))
            actual,digest,_=_terminal_evidence(conn,order_id,generation_id,finalized=False)
            if actual!=oid: raise ValueError('history_invalid')
            conn.execute('insert into v4_history_finalized values (?,?)',(oid,digest))
            if side=='SELL' and conn.execute('delete from v6_history_step where operation_id=? and used=1',(oid,)).rowcount!=1: raise ValueError('history_invalid')
            if conn.execute('delete from v4_history_context where operation_id=? and used=1',(oid,)).rowcount!=1: raise ValueError('history_invalid')
            if conn.execute('delete from v6_order_terminal_pending where order_id=?',(order_id,)).rowcount!=1: raise ValueError('history_invalid')
            validate_v6_schema(conn)
            _terminal_evidence(conn,order_id,generation_id,finalized=True)
        if o['side']=='BUY': point_tails(conn,generation_id,o['account_id'])
        else: share_tails(conn,generation_id,o['account_id'],o['market_id'],o['outcome'])
        if verify_audit_chain(conn)['integrity_status']!='verified': raise ValueError('audit_invalid')
        conn.commit()
        return response
    except BaseException:
        if conn.in_transaction: conn.rollback()
        raise


def _plan_normal_trade_snapshot_v6(conn, *, maker_order_id, taker_order_id, generation_id):
    """Plan one eligible NORMAL pair from the verified transaction snapshot."""
    import sqlite3
    import time
    from app.collateral_ledger import ENGINE_KEY, _get_open_market, _participant_id, _require_engine
    from app.v2_three_mode_reconciliation_v6 import _verify_snapshot

    if conn.row_factory is not sqlite3.Row or not conn.in_transaction or conn.execute('pragma foreign_keys').fetchone()[0] != 1:
        raise ValueError('connection_invalid')
    maker_id = _integer(maker_order_id, 1, MAX_INTEGER, 'maker_order_id')
    taker_id = _integer(taker_order_id, 1, MAX_INTEGER, 'taker_order_id')
    if maker_id == taker_id:
        raise ValueError('same_order')
    if not isinstance(generation_id, str) or not generation_id:
        raise ValueError('generation_invalid')
    codes = set()
    _verify_snapshot(conn, {}, codes, evidence=True)
    if codes:
        raise ValueError('reconciliation_invalid: ' + ','.join(sorted(codes)))
    if conn.execute('select 1 from v4_history_generation where generation_id=? and finalized=1', (generation_id,)).fetchone() is None:
        raise ValueError('generation_invalid')
    _require_engine(conn)
    maker, taker = [_one(conn, 'select * from v2_orders where id=?', (oid,), 'order_missing') for oid in (maker_id, taker_id)]
    if any(o['status'] not in ('OPEN', 'PARTIALLY_FILLED') for o in (maker, taker)):
        raise ValueError('order_not_open')
    if maker['priority_seq'] >= taker['priority_seq']:
        raise ValueError('maker_priority_invalid')
    if maker['market_id'] != taker['market_id'] or maker['outcome'] != taker['outcome'] or {maker['side'], taker['side']} != {'BUY', 'SELL'}:
        raise ValueError('normal_pair_invalid')
    if maker['participant_id'] == taker['participant_id'] or maker['account_id'] == taker['account_id']:
        raise ValueError('self_trade_prevention')
    for order in (maker, taker):
        participant = _participant_id(order['participant_id'])
        if conn.execute("select 1 from demo_users where user_id=? union all select 1 from user_accounts where participant_id=? and account_status='active' limit 1", (participant, participant)).fetchone() is None:
            raise ValueError('participant_missing')
    market, outcome = maker['market_id'], maker['outcome']
    _get_open_market(conn, market)
    now = _integer(time.time_ns() // 1000, 0, MAX_INTEGER, 'server_time')
    for order in (maker, taker):
        if now < order['updated_at_us']:
            raise ValueError('clock_regression')
        if order['expires_at_us'] is not None and now >= order['expires_at_us']:
            raise ValueError('order_expired')
    buyer, seller = (maker, taker) if maker['side'] == 'BUY' else (taker, maker)
    if buyer['limit_price_micro'] < seller['limit_price_micro']:
        raise ValueError('orders_not_crossing')
    price = maker['limit_price_micro']
    q = min(buyer['unfilled_quantity'], seller['unfilled_quantity'])
    reservations = [_one(conn, 'select * from order_collateral_reservations where id=?', (o['reservation_id'],), 'reservation_missing') for o in (buyer, seller)]
    buy, sell = [calculate_consumption(o, r, q, price) for o, r in zip((buyer, seller), reservations, strict=True)]
    if buy['fill_limit_terminalization_required'] or sell['fill_limit_terminalization_required']:
        raise ValueError('fill_limit_terminalization_required')
    # Exactly one actual row update per affected account/position, including
    # buyer's two point buckets. A zero refund is still an evidence role.
    points = [_one(conn, 'select * from point_accounts where account_id=?', (o['account_id'],), 'account_missing') for o in (buyer, seller)]
    shares = [_one(conn, 'select * from outcome_positions where account_id=? and market_id=? and outcome=?', (o['account_id'], market, outcome), 'position_missing') for o in (buyer, seller)]
    for row in points + shares:
        _integer(row['version'], 0, MAX_INTEGER - 1, 'balance_version')
    movements = []
    for role, row, asset, bucket, field, delta in (
        ('BUY_LOCKED', points[0], 'point', 'locked', 'locked_micro', -buy['consumed_delta']),
        ('BUY_REFUND', points[0], 'point', 'available', 'available_micro', buy['buy_refund']),
        ('SELL_PROCEEDS', points[1], 'point', 'available', 'available_micro', q * price),
        ('SELL_SHARES', shares[1], 'share', 'locked', 'locked_shares', -sell['consumed_delta']),
        ('BUY_SHARES', shares[0], 'share', 'available', 'available_shares', q),
    ):
        before = _integer(row[field], 0, MAX_INTEGER, 'balance_before')
        after = _integer(before + delta, 0, MAX_INTEGER, 'balance_after')
        movements.append(dict(role=role, account_id=row['account_id'], market_id=market, outcome=outcome,
                              asset_type=asset, bucket=bucket, delta=delta, balance_before=before,
                              balance_after=after, row_version=row['version']))
    if any(sum(m['delta'] for m in movements if m['asset_type'] == asset) != 0 for asset in ('point', 'share')):
        raise ValueError('projection_conservation_invalid')
    ordinal = taker['fill_count'] + 1
    return dict(scope='v6_normal_first_fill_projection', generation_id=generation_id,
                engine_key=ENGINE_KEY, match_type='NORMAL', maker_order_id=maker_id, taker_order_id=taker_id,
                market_id=market, outcome=outcome, quantity=q, price_micro=price, created_at_us=now,
                taker_fill_ordinal=ordinal, execution_key=f'v2:{taker_id}:{ordinal}',
                legs=[dict(order_id=o['id'], reservation_id=r['id'], side=o['side'], outcome=outcome,
                           order_version_before=o['version'], reservation_version_before=r['version'], **projection)
                      for o, r, projection in zip((buyer, seller), reservations, (buy, sell), strict=True)],
                movements=movements)


def preview_normal_trade_isolated_v6(conn, *, maker_order_id, taker_order_id, generation_id):
    """Preview one pair in a read snapshot without selecting a maker."""
    import sqlite3
    if conn.row_factory is not sqlite3.Row or conn.in_transaction or conn.execute('pragma foreign_keys').fetchone()[0] != 1:
        raise ValueError('connection_invalid')
    conn.execute('BEGIN')
    try:
        return _plan_normal_trade_snapshot_v6(conn, maker_order_id=maker_order_id,
                                             taker_order_id=taker_order_id, generation_id=generation_id)
    finally:
        conn.rollback()


def stage_normal_trade_sources_v6(conn, *, maker_order_id, taker_order_id, generation_id):
    """Recompute and stage one trade under the caller-owned write transaction."""
    import sqlite3
    from datetime import datetime, timedelta, timezone
    from app.collateral_ledger import _payload_hash
    if conn.row_factory is not sqlite3.Row or not conn.in_transaction or conn.execute('pragma foreign_keys').fetchone()[0] != 1:
        raise ValueError('connection_invalid')
    conn.execute('SAVEPOINT v6_normal_source_capture')
    try:
        plan = _plan_normal_trade_snapshot_v6(conn, maker_order_id=maker_order_id,
                                             taker_order_id=taker_order_id, generation_id=generation_id)
        now = (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=plan['created_at_us'])).isoformat()
        conn.execute('insert into v6_normal_trade_pending values (1,1,?,?,?, ?,?)',
                     (generation_id, maker_order_id, taker_order_id, plan['created_at_us'], now))
        def insert(table, fields):
            # Internal fixed identifiers only, never sourced from user input.
            return conn.execute(f"insert into {table}({','.join(fields)}) values ({','.join('?' for _ in fields)})",
                                tuple(fields.values())).lastrowid
        trade_id = insert('v2_trades', {k: plan[k] for k in ('engine_key','market_id','match_type','maker_order_id','taker_order_id','quantity','execution_key','taker_fill_ordinal','created_at_us')})
        for leg in plan['legs']:
            insert('v2_fills', dict(trade_id=trade_id, order_id=leg['order_id'], side=leg['side'], outcome=leg['outcome'],
                                    quantity=plan['quantity'], price_micro=plan['price_micro'], created_at_us=plan['created_at_us']))
        moves = {m['role']: m for m in plan['movements']}
        for move in moves.values():
            insert('v2_trade_ledger_entries', dict(trade_id=trade_id, created_at_us=plan['created_at_us'],
                **{k:move[k] for k in ('account_id','market_id','outcome','role','asset_type','bucket','delta','balance_before','balance_after')}))
        for leg in plan['legs']:
            buy = leg['side']=='BUY'
            r = _one(conn, 'select * from order_collateral_reservations where id=?', (leg['reservation_id'],), 'reservation_missing')
            locked = moves['BUY_LOCKED' if buy else 'SELL_SHARES']
            if buy:
                available_before, available_after = (moves['BUY_REFUND'][k] for k in ('balance_before','balance_after'))
            else:
                position = _one(conn, 'select available_shares from outcome_positions where account_id=? and market_id=? and outcome=?',
                                (r['account_id'],plan['market_id'],plan['outcome']),'position_missing')
                available_before = available_after = position['available_shares']
            data = dict(engine_key=plan['engine_key'], reservation_id=r['id'], trade_id=trade_id,
                        event_role='BUY_CONSUME' if buy else 'SELL_CONSUME', asset_type=r['collateral_type'],
                        asset_amount=leg['consumed_delta'], reservation_before=r['remaining_collateral'],
                        reservation_after=leg['remaining_collateral'], consumed_before=r['consumed_collateral'],
                        consumed_after=leg['consumed_collateral'])
            insert('order_collateral_events',dict(**data, account_id=r['account_id'],event_type='consume',
                    available_before=available_before,available_after=available_after,locked_before=locked['balance_before'],
                    locked_after=locked['balance_after'],idempotency_key=None,payload_hash=_payload_hash(dict(version='v2_consume_v1',**data)),created_at=now))
        counter = _one(conn,'select reserve_micro,net_complete_sets from market_reserves where market_id=?',(plan['market_id'],),'reserve_missing')
        insert('v2_market_counter_evidence',dict(source_type='v2_trade',source_id=trade_id,trade_id=trade_id,
            market_id=plan['market_id'],mode='NORMAL',quantity=plan['quantity'],reserve_before_micro=counter['reserve_micro'],
            reserve_after_micro=counter['reserve_micro'],complete_sets_before=counter['net_complete_sets'],complete_sets_after=counter['net_complete_sets']))
        counts = tuple(conn.execute(f'select count(*) from {table} where {where}',(trade_id,)).fetchone()[0]
                       for table,where in (('v2_trades','id=?'),('v2_fills','trade_id=?'),('v2_trade_ledger_entries','trade_id=?'),
                                            ('order_collateral_events',"trade_id=? and event_type='consume'"),('v2_market_counter_evidence','trade_id=?')))
        if counts != (1,2,5,2,1):
            raise ValueError('normal_source_coverage_invalid')
        conn.execute('RELEASE v6_normal_source_capture')
        return dict(scope='v6_normal_first_fill_sources',status='staged_not_committable',trade_id=trade_id,plan=plan)
    except BaseException:
        conn.execute('ROLLBACK TO v6_normal_source_capture')
        conn.execute('RELEASE v6_normal_source_capture')
        raise


def stage_normal_trade_balances_v6(conn, *, maker_order_id, taker_order_id, generation_id):
    """Capture one trade and its four balance updates under the deferred guards."""
    import sqlite3
    if conn.row_factory is not sqlite3.Row or not conn.in_transaction or conn.execute('pragma foreign_keys').fetchone()[0]!=1:
        raise ValueError('connection_invalid')
    conn.execute('SAVEPOINT v6_normal_balance_capture')
    try:
        staged=stage_normal_trade_sources_v6(conn,maker_order_id=maker_order_id,taker_order_id=taker_order_id,generation_id=generation_id)
        plan=staged['plan']; tid=staged['trade_id']; op=f'v6-normal-{tid}'
        now=_one(conn,'select created_at from v6_normal_trade_pending where singleton=1',(),'normal_pending_missing')[0]
        conn.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values (?,?,'v2_trade',?)",(op,generation_id,str(tid)))
        conn.execute('insert into v4_history_context(operation_id,guard,market_id) values (?,1,?)',(op,plan['market_id']))
        moves={m['role']:m for m in plan['movements']}
        def update(sql,args):
            if conn.execute(sql,args).rowcount!=1:
                raise ValueError('concurrent_update')
        a,b,c,d,e=[moves[k] for k in ('BUY_LOCKED','BUY_REFUND','SELL_PROCEEDS','SELL_SHARES','BUY_SHARES')]
        update('update point_accounts set locked_micro=?,available_micro=?,version=version+1,updated_at=? where account_id=? and version=?',
               (a['balance_after'],b['balance_after'],now,a['account_id'],a['row_version']))
        update('update point_accounts set available_micro=?,version=version+1,updated_at=? where account_id=? and version=?',
               (c['balance_after'],now,c['account_id'],c['row_version']))
        for m,field in ((d,'locked_shares'),(e,'available_shares')):
            update(f'update outcome_positions set {field}=?,version=version+1,updated_at=? where account_id=? and market_id=? and outcome=? and version=?',
                   (m['balance_after'],now,m['account_id'],m['market_id'],m['outcome'],m['row_version']))
        # Check emitted evidence rather than inserting it in Python.
        rows=conn.execute('''select h.role,b.kind,b.account_id,b.market_id,b.outcome,h.balance_before,h.delta,h.balance_after
            from v4_history_event h join v4_history_bucket b on b.bucket_id=h.bucket_id
            where h.operation_id=? order by h.event_seq''',(op,)).fetchall()
        expected=[(m['role'],m['asset_type'].upper()+'_'+m['bucket'].upper(),m['account_id'],None if m['asset_type']=='point' else m['market_id'],None if m['asset_type']=='point' else m['outcome'],m['balance_before'],m['delta'],m['balance_after']) for m in plan['movements']]
        if [tuple(r) for r in rows]!=expected:
            raise ValueError('normal_history_invalid')
        for leg in plan['legs']:
            update('''update order_collateral_reservations set status=?,version=?,remaining_collateral=?,consumed_collateral=?,released_collateral=?,updated_at=?,consumed_at=? where id=? and version=?''',
                   (leg['reservation_status'],leg['reservation_version'],leg['remaining_collateral'],leg['consumed_collateral'],leg['released_collateral'],now,now if leg['reservation_status']=='consumed' else None,leg['reservation_id'],leg['reservation_version_before']))
            update('''update v2_orders set status=?,version=?,filled_quantity=?,unfilled_quantity=?,fill_count=?,terminal_reason=?,updated_at_us=? where id=? and version=?''',
                   (leg['order_status'],leg['order_version'],leg['filled_quantity'],leg['unfilled_quantity'],leg['fill_count'],leg['terminal_reason'],plan['created_at_us'],leg['order_id'],leg['order_version_before']))
        conn.execute('RELEASE v6_normal_balance_capture')
        return dict(scope='v6_normal_first_fill_balance_capture',status='staged_not_committable',trade_id=tid,operation_id=op,plan=plan)
    except BaseException:
        conn.execute('ROLLBACK TO v6_normal_balance_capture')
        conn.execute('RELEASE v6_normal_balance_capture')
        raise


def _normal_time(us):
    from datetime import datetime, timedelta, timezone
    return (datetime(1970,1,1,tzinfo=timezone.utc)+timedelta(microseconds=us)).isoformat()


def _normal_initial(o,r):
    """Reconstruct immutable admission state; actual transition checked separately."""
    o=dict(o); r=dict(r)
    o.update(status='OPEN',filled_quantity=0,unfilled_quantity=o['quantity'],fill_count=0,terminal_reason=None,version=0,updated_at_us=o['created_at_us'])
    r.update(status='reserved',remaining_collateral=r['collateral_amount'],consumed_collateral=0,released_collateral=0,release_reason=None,version=0,updated_at=r['created_at'],released_at=None,consumed_at=None)
    return o,r


def _normal_fill_snapshots(order, reservation, ordered_fills):
    """Project historical order/reservation states from admission and fills.

    The caller must authenticate admission and fill sources and supply their
    committed history-event order (not wall-clock order). This pure helper
    neither validates a complete trade manifest nor authorizes writes.
    Each returned snapshot is independent of later transitions and inputs.
    A fill-limit remainder requires separate atomic terminal evidence.
    """
    o, r = _normal_initial(order, reservation)
    if (o['reservation_id'] != r['id'] or any(o[k] != r[k] for k in
            ('engine_key','account_id','participant_id','market_id','side',
             'outcome','quantity','limit_price_micro'))):
        raise ValueError('order_identity_invalid')
    seen = set()
    snapshots = []
    for fill in ordered_fills:
        tid = _integer(fill['trade_id'], 1, MAX_INTEGER, 'trade_id')
        us = _integer(fill['created_at_us'], 0, MAX_INTEGER, 'fill_time')
        if (tid in seen or fill['order_id'] != o['id'] or
                fill['side'] != o['side'] or fill['outcome'] != o['outcome']):
            raise ValueError('trade_fill_invalid')
        if us < o['updated_at_us'] or (o['expires_at_us'] is not None and us >= o['expires_at_us']):
            raise ValueError('trade_fill_time_invalid')
        proj = calculate_consumption(o, r, fill['quantity'], fill['price_micro'])
        now = _normal_time(us)
        next_o = dict(o, status=proj['order_status'], version=proj['order_version'],
                      filled_quantity=proj['filled_quantity'], unfilled_quantity=proj['unfilled_quantity'],
                      fill_count=proj['fill_count'], terminal_reason=proj['terminal_reason'], updated_at_us=us)
        next_r = dict(r, status=proj['reservation_status'], version=proj['reservation_version'],
                      remaining_collateral=proj['remaining_collateral'], consumed_collateral=proj['consumed_collateral'],
                      released_collateral=proj['released_collateral'], release_reason=None, released_at=None,
                      updated_at=now, consumed_at=now if proj['reservation_status']=='consumed' else None)
        snapshots.append(dict(trade_id=tid, order_before=dict(o), reservation_before=dict(r),
                              order_after=dict(next_o), reservation_after=dict(next_r), projection=proj))
        seen.add(tid)
        o, r = next_o, next_r
    return snapshots


def _order_trade_snapshots(conn, order, generation_id, cache):
    """Index snapshots by trade using committed capture order in this read snapshot."""
    order_id = order['id']
    if order_id in cache:
        return cache[order_id]
    reservation = _one(conn, 'select * from order_collateral_reservations where id=?',
                       (order['reservation_id'],), 'reservation_missing')
    fills = conn.execute("""select f.*, h.event_seq from v2_fills f
        left join v4_history_operation op on op.trade_id=f.trade_id and op.generation_id=?
        left join v4_history_event h on h.operation_id=op.operation_id and h.role='BUY_LOCKED'
        where f.order_id=? order by h.event_seq""", (generation_id, order_id)).fetchall()
    if not fills or any(f['event_seq'] is None for f in fills):
        raise ValueError('trade_history_invalid')
    states = _normal_fill_snapshots(order, reservation, fills)
    if (states[-1]['order_after'] != dict(order) or states[-1]['reservation_after'] != dict(reservation)
            or any(state['projection']['fill_limit_terminalization_required'] for state in states)):
        raise ValueError('trade_lifecycle_invalid')
    consumes = conn.execute("""select trade_id from order_collateral_events
        where reservation_id=? and event_type='consume' order by id""", (reservation['id'],))
    if [e[0] for e in consumes] != [f['trade_id'] for f in fills]:
        raise ValueError('trade_consume_invalid')
    cache[order_id] = {state['trade_id']: state for state in states}
    return cache[order_id]


def _normal_trade_response(tr, legs):
    return dict(trade_id=tr['id'],execution_key=tr['execution_key'],quantity=tr['quantity'],price_micro=legs[0]['price_micro'],
                orders=[dict(order_id=x['order_id'],status=x['status'],filled_quantity=x['filled_quantity'],unfilled_quantity=x['unfilled_quantity']) for x in legs])


def _normal_trade_evidence(conn, trade_id, generation_id, *, finalized, require_audit=True, snapshots=None):
    """Verify the historical order, reservation and balance snapshots for one trade."""
    import json
    from app.collateral_ledger import ENGINE_KEY,_payload_hash
    tr=_one(conn,'select * from v2_trades where id=?',(trade_id,),'trade_missing')
    op=_one(conn,"select * from v4_history_operation where source_type='v2_trade' and trade_id=?",(trade_id,),'trade_operation_invalid')
    oid=op['operation_id']; q=tr['quantity']; us=tr['created_at_us']; now=_normal_time(us)
    m,t=[_one(conn,'select * from v2_orders where id=?',(tr[k],),'order_missing') for k in ('maker_order_id','taker_order_id')]
    if snapshots is None:
        snapshots = {}
    states = {}
    for order in (m, t):
        state = _order_trade_snapshots(conn, order, generation_id, snapshots).get(trade_id)
        if state is None:
            raise ValueError('trade_fill_invalid')
        states[order['id']] = state
    m, t = (states[o['id']]['order_before'] for o in (m, t))
    ordinal = t['fill_count'] + 1
    if (tr['engine_key']!=ENGINE_KEY or tr['match_type']!='NORMAL' or tr['taker_fill_ordinal']!=ordinal or tr['execution_key']!=f"v2:{t['id']}:{ordinal}"
        or op['generation_id']!=generation_id or oid!=f'v6-normal-{trade_id}' or op['source_id']!=str(trade_id)
        or m['priority_seq']>=t['priority_seq'] or m['participant_id']==t['participant_id'] or m['account_id']==t['account_id']
        or {m['side'],t['side']}!={'BUY','SELL'} or m['market_id']!=tr['market_id'] or t['market_id']!=tr['market_id'] or m['outcome']!=t['outcome']
        or q!=min(m['unfilled_quantity'],t['unfilled_quantity']) or any(o['engine_key']!=ENGINE_KEY or us<o['created_at_us'] or (o['expires_at_us'] is not None and us>=o['expires_at_us']) for o in (m,t))):
        raise ValueError('trade_identity_invalid')
    buy,sell=(m,t) if m['side']=='BUY' else (t,m); price=m['limit_price_micro']; market=tr['market_id']; outcome=m['outcome']
    fills=conn.execute('select * from v2_fills where trade_id=? order by id',(trade_id,)).fetchall()
    if [(f['order_id'],f['side'],f['outcome'],f['quantity'],f['price_micro'],f['created_at_us']) for f in fills]!=[(o['id'],o['side'],outcome,q,price,us) for o in (buy,sell)]:
        raise ValueError('trade_fill_invalid')
    reservations=[]; consumes=[]; legs=[]; projections=[]
    for o in (buy,sell):
        snapshot = states[o['id']]
        r = snapshot['reservation_before']
        e = _one(conn, """select * from order_collateral_events where reservation_id=?
                 and event_type='consume' and trade_id=?""", (r['id'], trade_id), 'trade_consume_invalid')
        proj = snapshot['projection']
        expected = {k:snapshot['order_after'][k] for k in
                    ('status','version','filled_quantity','unfilled_quantity','fill_count','terminal_reason','updated_at_us')}
        data=dict(engine_key=ENGINE_KEY,reservation_id=r['id'],trade_id=trade_id,event_role=o['side']+'_CONSUME',asset_type=r['collateral_type'],asset_amount=proj['consumed_delta'],reservation_before=r['remaining_collateral'],reservation_after=proj['remaining_collateral'],consumed_before=r['consumed_collateral'],consumed_after=proj['consumed_collateral'])
        if any(e[k]!=v for k,v in data.items()) or e['account_id']!=r['account_id'] or e['idempotency_key'] is not None or e['release_reason'] is not None or e['request_id'] is not None or e['created_at']!=now or e['payload_hash']!=_payload_hash(dict(version='v2_consume_v1',**data)) or conn.execute('select 1 from order_collateral_ledger_entries where event_id=?',(e['id'],)).fetchone():
            raise ValueError('trade_consume_invalid')
        _admission_evidence(conn,o['id'],generation_id,finalized=True)
        reservations.append(snapshot['reservation_after']); consumes.append(e); projections.append(proj)
        legs.append(dict(order_id=o['id'],price_micro=price,**expected))
    rows=conn.execute('select * from v2_trade_ledger_entries where trade_id=? order by id',(trade_id,)).fetchall()
    specs=(('BUY_LOCKED',buy,'point','locked',-projections[0]['consumed_delta']),('BUY_REFUND',buy,'point','available',projections[0]['buy_refund']),('SELL_PROCEEDS',sell,'point','available',q*price),('SELL_SHARES',sell,'share','locked',-q),('BUY_SHARES',buy,'share','available',q))
    if len(rows)!=len(specs): raise ValueError('trade_ledger_invalid')
    history=conn.execute('select * from v4_history_event where operation_id=? order by event_seq',(oid,)).fetchall()
    if len(history)!=5: raise ValueError('trade_history_invalid')
    first=history[0]['event_seq']
    def bucket(kind,account,market_key,outcome_key):
        return _one(conn,'select * from v4_history_bucket where generation_id=? and kind=? and account_id IS ? and market_id IS ? and outcome IS ?',(generation_id,kind,account,market_key,outcome_key),'trade_bucket_invalid')
    def prior(b):
        row=conn.execute('select balance_after from v4_history_event where bucket_id=? and event_seq<? order by event_seq desc limit 1',(b['bucket_id'],first)).fetchone()
        return row[0] if row else b['opening_value']
    for l,h,(role,o,asset,bk,delta) in zip(rows,history,specs,strict=True):
        b=bucket(asset.upper()+'_'+bk.upper(),o['account_id'],None if asset=='point' else market,None if asset=='point' else outcome)
        values=(role,o['account_id'],market,outcome,asset,bk,delta,us)
        if tuple(l[k] for k in ('role','account_id','market_id','outcome','asset_type','bucket','delta','created_at_us'))!=values or l['balance_before']!=prior(b) or _integer(l['balance_before']+delta,0,MAX_INTEGER,'trade_balance')!=l['balance_after'] or tuple(h[k] for k in ('role','generation_id','bucket_id','balance_before','delta','balance_after'))!=(role,generation_id,b['bucket_id'],l['balance_before'],delta,l['balance_after']):
            raise ValueError('trade_history_or_ledger_invalid')
    for o,r,e,locked,avail in ((buy,reservations[0],consumes[0],rows[0],(rows[1]['balance_before'],rows[1]['balance_after'])),(sell,reservations[1],consumes[1],rows[3],None)):
        if avail is None:
            value=prior(bucket('SHARE_AVAILABLE',o['account_id'],market,outcome)); avail=(value,value)
        if (e['available_before'],e['available_after'],e['locked_before'],e['locked_after'])!=(*avail,locked['balance_before'],locked['balance_after']):
            raise ValueError('trade_consume_balance_invalid')
        reserve_op=_one(conn,"select ho.operation_id from v4_history_operation ho join order_collateral_events e on e.id=ho.collateral_id where e.reservation_id=? and e.event_type='reserve'",(r['id'],),'trade_admission_missing')[0]
        if conn.execute('select max(event_seq) from v4_history_event where operation_id=?',(reserve_op,)).fetchone()[0]>=first:
            raise ValueError('trade_admission_order_invalid')
    counter=_one(conn,'select * from v2_market_counter_evidence where trade_id=?',(trade_id,),'trade_counter_invalid')
    backed=prior(bucket('MARKET_RESERVE',None,market,None)); sets=prior(bucket('MARKET_COMPLETE_SETS',None,market,None))
    if tuple(counter[k] for k in ('source_type','source_id','market_id','mode','quantity','reserve_before_micro','reserve_after_micro','complete_sets_before','complete_sets_after'))!=('v2_trade',trade_id,market,'NORMAL',q,backed,backed,sets,sets):
        raise ValueError('trade_counter_invalid')
    response=_normal_trade_response(tr,legs)
    if not require_audit: return oid,response
    audit=_one(conn,"select * from demo_audit_events where reference_type='v2_trade' and reference_id=? and event_type='v2_normal_trade_executed'",(str(trade_id),),'trade_audit_invalid')
    if audit['user_id']!='sys:normal' or any(audit[k] is not None for k in ('request_id','route','note','before_json')) or json.loads(audit['after_json'])!=response:
        raise ValueError('trade_audit_invalid')
    manifest_format = ('v6_normal_first_fill_manifest_v1' if all(o['fill_count'] == 0 for o in (m, t))
                       else 'v6_normal_fill_manifest_v2')
    digest=_payload_hash(dict(format=manifest_format,operation=dict(op),trade=dict(tr),orders=[states[o['id']]['order_after'] for o in (buy,sell)],reservations=[dict(r) for r in reservations],fills=[dict(f) for f in fills],consumes=[dict(e) for e in consumes],ledger=[dict(l) for l in rows],history=[dict(h) for h in history],counter=dict(counter),audit=dict(audit)))
    if finalized and _one(conn,'select manifest_sha256 from v4_history_finalized where operation_id=?',(oid,),'trade_manifest_invalid')[0]!=digest:
        raise ValueError('trade_manifest_invalid')
    return oid,digest,response


def verify_normal_trade_evidence_v6(conn, *, trade_id, generation_id):
    """Verify a committed NORMAL fill in the caller-owned snapshot."""
    if not conn.in_transaction: raise ValueError('snapshot_required')
    return _normal_trade_evidence(conn,trade_id,generation_id,finalized=True)[1]


def execute_normal_trade_isolated_v6(conn, *, maker_order_id, taker_order_id, generation_id):
    """Execute one isolated NORMAL pair or replay its original verified response."""
    import sqlite3
    from app.storage import insert_audit_event
    from app.v2_three_mode_reconciliation_v6 import _verify_snapshot
    if conn.row_factory is not sqlite3.Row or conn.in_transaction or conn.execute('pragma foreign_keys').fetchone()[0]!=1:
        raise ValueError('connection_invalid')
    _integer(maker_order_id,1,MAX_INTEGER,'maker_order_id'); _integer(taker_order_id,1,MAX_INTEGER,'taker_order_id')
    if not isinstance(generation_id,str) or not generation_id: raise ValueError('generation_invalid')
    conn.execute('BEGIN IMMEDIATE')
    try:
        def verified():
            codes=set(); _verify_snapshot(conn,{},codes,evidence=True)
            if codes: raise ValueError('reconciliation_invalid: '+','.join(sorted(codes)))
        verified()
        pair = conn.execute("""select * from v2_trades where
            (maker_order_id=? and taker_order_id=?) or (maker_order_id=? and taker_order_id=?)""",
            (maker_order_id, taker_order_id, taker_order_id, maker_order_id)).fetchall()
        if pair:
            if len(pair) != 1 or pair[0]['maker_order_id'] != maker_order_id:
                raise ValueError('normal_pair_conflict')
            tr = pair[0]
            _,_,response=_normal_trade_evidence(conn,tr['id'],generation_id,finalized=True)
        else:
            result=stage_normal_trade_balances_v6(conn,maker_order_id=maker_order_id,taker_order_id=taker_order_id,generation_id=generation_id)
            tid=result['trade_id']; op=result['operation_id']
            oid,response=_normal_trade_evidence(conn,tid,generation_id,finalized=False,require_audit=False)
            if oid!=op: raise ValueError('trade_operation_invalid')
            insert_audit_event(conn,event_type='v2_normal_trade_executed',user_id='sys:normal',reference_type='v2_trade',reference_id=tid,after=response)
            oid,digest,response=_normal_trade_evidence(conn,tid,generation_id,finalized=False)
            conn.execute('insert into v4_history_finalized values (?,?)',(oid,digest))
            if conn.execute('delete from v4_history_context where operation_id=?',(oid,)).rowcount!=1: raise ValueError('trade_context_invalid')
            if conn.execute('delete from v6_normal_trade_pending where singleton=1').rowcount!=1: raise ValueError('trade_pending_invalid')
            verified()
        conn.commit()
        return response
    except BaseException:
        if conn.in_transaction: conn.rollback()
        raise
