"""Isolated trusted BUY writer for fully unconsumed contract-1 reservations.

New operation IDs carry an immutable format discriminator. Legacy BUY evidence
is read-only compatibility data, not eligible for this writer. No migration,
matching, or authentication endpoint is supplied.
"""
import re
import sqlite3
import uuid

from app.collateral_ledger import (
    ENGINE_KEY, SQLITE_INTEGER_MAX, _get_open_market, _insert_order_event,
    _now, _participant_id, _payload_hash, _reservation_key,
    _reservation_result, _write_order_event,
)
from app.storage import insert_audit_event, verify_audit_chain
from app.v2_three_mode_release_v5 import _audit, _ledger
from app.v2_three_mode_release_v6 import _lifecycle, _payload
from app.v2_three_mode_reserve_v6 import _fail
from app.v2_three_mode_schema_v4 import point_order_payload_matches, validate_buy_release_candidate
from app.v2_three_mode_schema_v6 import validate_v6_schema

PREFIX = 'v6-buy-'
MAX = SQLITE_INTEGER_MAX


def _account(conn, account, participant):
    row = conn.execute('select * from point_accounts where account_id=?', (account,)).fetchone()
    if row is None or (row['engine_key'], row['owner_type'], row['owner_id']) != (ENGINE_KEY, 'participant', participant):
        _fail('account_owner_conflict')
    return row


def _identity(conn, r):
    _account(conn, r['account_id'], r['participant_id'])
    if (r['engine_key'] != ENGINE_KEY or r['side'] != 'BUY' or r['collateral_type'] != 'point'
            or r['contract_version'] != 1 or type(r['quantity']) is not int or not 1 <= r['quantity'] <= 1000000
            or type(r['limit_price_micro']) is not int or not 1 <= r['limit_price_micro'] <= 10000
            or r['collateral_amount'] != r['quantity'] * r['limit_price_micro'] or r['outcome'] not in ('YES','NO')):
        _fail('reservation_lifecycle_invalid')
    if conn.execute('select 1 from v2_orders where reservation_id=?', (r['id'],)).fetchone():
        _fail('reservation_linked')
    if conn.execute('select 1 from collateral_markets where market_id=? and engine_key=?', (r['market_id'], ENGINE_KEY)).fetchone() is None:
        _fail('market_invalid')


def _tails(conn, generation, account):
    if conn.execute('select 1 from v4_history_generation where generation_id=? and finalized=1', (generation,)).fetchone() is None:
        _fail('generation_invalid')
    a = conn.execute('select * from point_accounts where account_id=?', (account,)).fetchone()
    rows = conn.execute("select * from v4_history_bucket where generation_id=? and account_id=? and kind in ('POINT_AVAILABLE','POINT_LOCKED')", (generation,account)).fetchall()
    if a is None or len(rows) != 2 or {b['kind'] for b in rows} != {'POINT_AVAILABLE','POINT_LOCKED'}:
        _fail('history_bucket_invalid')
    for b in rows:
        if conn.execute('select 1 from v4_history_event h left join v4_history_finalized f on f.operation_id=h.operation_id where h.bucket_id=? and f.operation_id is null', (b['bucket_id'],)).fetchone():
            _fail('history_invalid')
        tail = conn.execute('select balance_after from v4_history_event where bucket_id=? order by event_seq desc limit 1', (b['bucket_id'],)).fetchone()
        if (tail[0] if tail else b['opening_value']) != a['available_micro' if b['kind']=='POINT_AVAILABLE' else 'locked_micro']:
            _fail('history_invalid')
    return a


def _operation(conn, event):
    rows = conn.execute("select * from v4_history_operation where source_type='order_collateral_event' and collateral_id=?", (event['id'],)).fetchall()
    if len(rows) != 1:
        _fail('history_invalid')
    return rows[0]


def _evidence(conn, r, event, generation, *, finalized, reserve_digest=None):
    op = _operation(conn, event)
    oid = op['operation_id']
    if not re.fullmatch(PREFIX + '[0-9a-f]{32}', oid) or op['generation_id'] != generation:
        _fail('buy_format_invalid')
    reserve = event['event_type']=='reserve'
    amount = r['collateral_amount']
    if (not point_order_payload_matches(event,r) or event['asset_amount'] != amount
            or (reserve and r['created_at'] != event['created_at'])
            or reserve != (reserve_digest is None)):
        _fail('source_invalid')
    direction = -1 if reserve else 1
    expected = [('ORDER_AVAILABLE',event['available_before'],direction*amount,event['available_after']),
                ('ORDER_LOCKED',event['locked_before'],-direction*amount,event['locked_after'])]
    if any(before+delta != after for _,before,delta,after in expected):
        _fail('source_invalid')
    rows = conn.execute('select * from v4_history_event where operation_id=? order by event_seq', (oid,)).fetchall()
    if [(h['role'],h['balance_before'],h['delta'],h['balance_after']) for h in rows] != expected or any(h['generation_id'] != generation for h in rows):
        _fail('history_invalid')
    keys = conn.execute('select b.kind,b.account_id,b.market_id,b.outcome,b.generation_id from v4_history_event h join v4_history_bucket b on b.bucket_id=h.bucket_id where h.operation_id=? order by h.event_seq', (oid,)).fetchall()
    if [tuple(k) for k in keys] != [(k,r['account_id'],None,None,generation) for k in ('POINT_AVAILABLE','POINT_LOCKED')]:
        _fail('history_invalid')
    _ledger(conn,event,r,direction)
    ledger = conn.execute('select * from order_collateral_ledger_entries where event_id=? order by id', (event['id'],)).fetchall()
    if any(l['created_at'] != event['created_at'] for l in ledger):
        _fail('ledger_invalid')
    kind = 'reserve' if reserve else event['release_reason']
    _audit(conn,event,r,kind)
    audit_name = 'v2_order_collateral_reserved' if reserve else 'v2_order_collateral_'+kind
    audit = conn.execute("select id,event_hash from demo_audit_events where reference_type='order_collateral_reservation' and reference_id=? and event_type=?", (str(r['id']),audit_name)).fetchone()
    snapshot = dict(r)
    if reserve:
        snapshot.update(status='reserved', release_reason=None, version=0, updated_at=event['created_at'], released_at=None,
                        remaining_collateral=amount, consumed_collateral=0, released_collateral=0, consumed_at=None)
    else:
        _lifecycle(r,event,True)
    data = dict(format='v6_buy_reserve_manifest_v1' if reserve else 'v6_buy_release_manifest_v1',
                operation_id=oid, source=dict(event), reservation=snapshot, history=[dict(h) for h in rows],
                ledger=[dict(l) for l in ledger], audit=dict(audit), reserve_manifest_sha256=reserve_digest)
    digest = _payload_hash(data)
    if finalized:
        actual = conn.execute('select manifest_sha256 from v4_history_finalized where operation_id=?', (oid,)).fetchone()
        if actual is None or actual[0] != digest:
            _fail('manifest_invalid')
    return oid,digest


def verify_buy_evidence_v6(conn, r, sources, generation):
    """Read-only evidence check; caller owns snapshot and verifies audit chain."""
    _identity(conn,r)
    terminal = r['status']=='released'
    if [e['event_type'] for e in sources] != (['reserve','release'] if terminal else ['reserve']):
        _fail('reservation_lifecycle_invalid')
    _lifecycle(r,sources[-1],terminal)
    _, digest = _evidence(conn,r,sources[0],generation,finalized=True)
    if terminal:
        _evidence(conn,r,sources[1],generation,finalized=True,reserve_digest=digest)
        reserve_last = conn.execute('select max(event_seq) from v4_history_event where operation_id=?', (_operation(conn,sources[0])['operation_id'],)).fetchone()[0]
        release_first = conn.execute('select min(event_seq) from v4_history_event where operation_id=?', (_operation(conn,sources[1])['operation_id'],)).fetchone()[0]
        if sources[0]['id'] >= sources[1]['id'] or reserve_last >= release_first:
            _fail('history_invalid')
    return digest


def _sources(conn,r):
    rows = conn.execute('select * from order_collateral_events where reservation_id=? order by id', (r['id'],)).fetchall()
    if not rows or rows[0]['event_type']!='reserve':
        _fail('reservation_lifecycle_invalid')
    op = _operation(conn,rows[0])
    generation = op['generation_id']
    digest = verify_buy_evidence_v6(conn,r,rows,generation)
    _tails(conn,generation,r['account_id'])
    return rows,generation,digest


def _begin(conn):
    if conn.row_factory is not sqlite3.Row or conn.in_transaction or conn.execute('pragma foreign_keys').fetchone()[0]!=1:
        _fail('connection_invalid')
    conn.execute('BEGIN IMMEDIATE')


def _preflight(conn):
    try:
        validate_v6_schema(conn)
    except (sqlite3.Error,ValueError):
        _fail('schema_invalid')
    if verify_audit_chain(conn)['integrity_status']!='verified':
        _fail('audit_invalid')


def _find(conn, account, key):
    return conn.execute('select * from order_collateral_events where engine_key=? and account_id=? and idempotency_key=?', (ENGINE_KEY,account,key)).fetchone()


def _mutate(conn,r,a,generation,key,payload,request,reason=None,reserve_digest=None):
    amount = r['collateral_amount']
    av,lk = a['available_micro'],a['locked_micro']
    direction = -1 if reason is None else 1
    new_av,new_lk = av+direction*amount,lk-direction*amount
    if min(new_av,new_lk)<0:
        _fail('insufficient_points')
    if max(new_av,new_lk)>MAX or a['version']>=MAX:
        _fail('integer_overflow')
    now = r['created_at'] if reason is None else _now()
    kind = 'reserve' if reason is None else 'release'
    eid = _insert_order_event(conn,r,kind,reason,av,new_av,lk,new_lk,key,payload,request,now)
    event = conn.execute('select * from order_collateral_events where id=?',(eid,)).fetchone()
    oid = PREFIX + uuid.uuid4().hex
    conn.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values (?,?,'order_collateral_event',?)",(oid,generation,str(eid)))
    conn.execute('insert into v4_history_context(operation_id,guard,source_id,account_id,market_id,reservation_id) values (?,1,?,?,?,?)',(oid,eid,r['account_id'],r['market_id'],r['id']))
    if conn.execute('update point_accounts set available_micro=?,locked_micro=?,version=version+1,updated_at=? where account_id=? and version=?',(new_av,new_lk,now,r['account_id'],a['version'])).rowcount!=1:
        _fail('concurrent_update')
    if reason is not None:
        if conn.execute("update order_collateral_reservations set status='released',release_reason=?,released_at=?,updated_at=?,version=1,remaining_collateral=0,released_collateral=collateral_amount where id=? and status='reserved' and version=0", (reason,now,now,r['id'])).rowcount!=1:
            _fail('concurrent_update')
    _write_order_event(conn,r,kind,reason,av,new_av,lk,new_lk,key,payload,request,now,event_id=eid)
    after = {k:r[k] for k in ('market_id','side','outcome','quantity','limit_price_micro','collateral_type','collateral_amount')}
    after['status'] = 'reserved' if reason is None else 'released'
    if reason is not None:
        after['release_reason'] = reason
    insert_audit_event(conn,event_type='v2_order_collateral_'+(reason or 'reserved'),user_id=r['participant_id'],request_id=request,reference_type='order_collateral_reservation',reference_id=str(r['id']),after=after)
    if verify_audit_chain(conn)['integrity_status']!='verified':
        _fail('audit_invalid')
    current=conn.execute('select * from order_collateral_reservations where id=?',(r['id'],)).fetchone()
    actual,digest = _evidence(conn,current,event,generation,finalized=False,reserve_digest=reserve_digest)
    if actual!=oid:
        _fail('history_invalid')
    conn.execute('insert into v4_history_finalized values (?,?)',(oid,digest))
    if conn.execute('delete from v4_history_context where operation_id=? and used=1',(oid,)).rowcount!=1:
        _fail('history_invalid')
    validate_v6_schema(conn)
    _sources(conn,current)
    return _reservation_result(current,False)


def reserve_buy_collateral_v6(conn, *, participant_id, account_id, market_id, outcome, generation_id, quantity, limit_price_micro, idempotency_key, request_id=None):
    participant=_participant_id(participant_id); key=_reservation_key(idempotency_key)
    if type(quantity) is not int or not 1<=quantity<=1000000:
        _fail('invalid_quantity')
    if type(limit_price_micro) is not int or not 1<=limit_price_micro<=10000:
        _fail('invalid_limit_price')
    if outcome not in ('YES','NO') or not all(isinstance(x,str) and x for x in (account_id,market_id,generation_id)):
        _fail('invalid_input')
    payload=_payload_hash(dict(operation='order_collateral_reserve',participant_id=participant,market_id=market_id,side='BUY',outcome=outcome,quantity=quantity,limit_price_micro=limit_price_micro))
    _begin(conn)
    try:
        _preflight(conn); _account(conn,account_id,participant)
        a=_tails(conn,generation_id,account_id)
        existing=_find(conn,account_id,key)
        if existing is not None:
            if existing['event_type']!='reserve' or existing['payload_hash']!=payload:
                _fail('idempotency_conflict')
            r=conn.execute('select * from order_collateral_reservations where id=?',(existing['reservation_id'],)).fetchone()
            rows,generation,_=_sources(conn,r)
            if generation!=generation_id or rows[0]['id']!=existing['id']:
                _fail('history_invalid')
            result=_reservation_result(r,True)
        else:
            _get_open_market(conn,market_id)
            amount=quantity*limit_price_micro; now=_now()
            if a['available_micro']<amount:
                _fail('insufficient_points')
            rid=conn.execute("""insert into order_collateral_reservations(engine_key,account_id,participant_id,market_id,side,outcome,quantity,limit_price_micro,collateral_type,collateral_amount,status,created_at,updated_at,contract_version,remaining_collateral,consumed_collateral,released_collateral) values (?,?,?,?,'BUY',?,?,?,'point',?,'reserved',?,?,1,?,0,0)""",(ENGINE_KEY,account_id,participant,market_id,outcome,quantity,limit_price_micro,amount,now,now,amount)).lastrowid
            r=conn.execute('select * from order_collateral_reservations where id=?',(rid,)).fetchone()
            result=_mutate(conn,r,a,generation_id,key,payload,request_id)
        conn.commit(); return result
    except BaseException:
        if conn.in_transaction: conn.rollback()
        raise


def release_buy_collateral_v6(conn, *, reservation_id, reason, idempotency_key, participant_id=None, admin_authorized=False, request_id=None):
    if type(reservation_id) is not int or not 1<=reservation_id<=MAX:
        _fail('invalid_reservation_id')
    key=_reservation_key(idempotency_key)
    if reason=='cancelled':
        participant=_participant_id(participant_id)
    elif reason=='rejected':
        if admin_authorized is not True or participant_id is not None:
            _fail('admin_authorization_required')
        participant=None
    else:
        _fail('invalid_release_reason')
    _begin(conn)
    try:
        _preflight(conn)
        r=conn.execute('select * from order_collateral_reservations where id=?',(reservation_id,)).fetchone()
        if r is None: _fail('reservation_missing')
        if participant is not None and r['participant_id']!=participant: _fail('reservation_not_owned')
        _identity(conn,r)
        payload=_payload(r,reason)
        existing=_find(conn,r['account_id'],key)
        if existing is not None and (existing['event_type']!='release' or existing['reservation_id']!=reservation_id or existing['payload_hash']!=payload or existing['release_reason']!=reason):
            _fail('idempotency_conflict')
        rows,generation,digest=_sources(conn,r)
        if existing is not None:
            if len(rows)!=2 or rows[1]['id']!=existing['id']: _fail('release_source_invalid')
            result=_reservation_result(r,True)
        else:
            try:
                validate_buy_release_candidate(conn,reservation_id,reason=reason,participant_id=participant,admin_authorized=admin_authorized)
            except ValueError as exc:
                _fail(str(exc))
            a=_tails(conn,generation,r['account_id'])
            result=_mutate(conn,r,a,generation,key,payload,request_id,reason,digest)
        conn.commit(); return result
    except BaseException:
        if conn.in_transaction: conn.rollback()
        raise
