import pytest

from app.v2_three_mode_orders_v6 import calculate_consumption


def active(side='BUY', filled=0, fills=0):
    unit = 6000 if side == 'BUY' else 1
    order = dict(side=side, quantity=10, filled_quantity=filled,
                 unfilled_quantity=10-filled, fill_count=fills,
                 limit_price_micro=6000, status='OPEN' if not filled else 'PARTIALLY_FILLED',
                 terminal_reason=None, version=0)
    reservation = dict(side=side, quantity=10, limit_price_micro=6000,
                       contract_version=2, status='reserved', release_reason=None,
                       released_at=None, consumed_at=None, version=0,
                       collateral_type='point' if side == 'BUY' else 'share',
                       collateral_amount=10*unit, remaining_collateral=(10-filled)*unit,
                       consumed_collateral=filled*unit, released_collateral=0)
    return order, reservation


@pytest.mark.parametrize('side,price,delta,refund', [('BUY', 5000, 24000, 4000), ('SELL', 7000, 4, 0)])
def test_partial_and_full_consumption(side, price, delta, refund):
    order, reservation = active(side)
    result = calculate_consumption(order, reservation, 4, price)
    assert (result['filled_quantity'], result['unfilled_quantity'], result['fill_count']) == (4, 6, 1)
    assert (result['order_status'], result['reservation_status'], result['consumed_delta'], result['buy_refund']) == ('PARTIALLY_FILLED', 'reserved', delta, refund)
    result = calculate_consumption(order, reservation, 10, price)
    assert (result['order_status'], result['reservation_status'], result['remaining_collateral']) == ('FILLED', 'consumed', 0)
    assert result['terminal_reason'] == 'fully_filled'


def test_fill_cap_projection():
    order, reservation = active(filled=9, fills=9)
    # A larger valid order can have 999 previous one-share fills.
    order.update(quantity=1001, filled_quantity=999, unfilled_quantity=2, fill_count=999)
    reservation.update(quantity=1001, collateral_amount=1001*6000,
                       remaining_collateral=2*6000, consumed_collateral=999*6000)
    assert calculate_consumption(order, reservation, 1, 6000)['fill_limit_terminalization_required']
    assert not calculate_consumption(order, reservation, 2, 6000)['fill_limit_terminalization_required']
    order['fill_count'] = 1000
    with pytest.raises(ValueError):
        calculate_consumption(order, reservation, 1, 6000)


@pytest.mark.parametrize('change', [
    lambda o, r: o.update(quantity=True),
    lambda o, r: o.update(version=9223372036854775807),
    lambda o, r: o.update(status='CANCELLED'),
    lambda o, r: o.update(fill_count=1),
    lambda o, r: r.update(consumed_collateral=1),
    lambda o, r: r.update(contract_version=1),
    lambda o, r: r.update(released_collateral=1),
])
def test_invalid_state_is_rejected(change):
    order, reservation = active()
    change(order, reservation)
    with pytest.raises(ValueError):
        calculate_consumption(order, reservation, 1, 6000)


@pytest.mark.parametrize('quantity,price', [(True, 6000), (1.0, 6000), (11, 6000), (1, True), (1, 6001)])
def test_invalid_fill_is_rejected(quantity, price):
    order, reservation = active()
    with pytest.raises(ValueError):
        calculate_consumption(order, reservation, quantity, price)


# Capture-only A2: these tests never commit a version-2 order.
import sqlite3
from app.v2_three_mode_orders_v6 import stage_order_reservation_v6
from app.v2_three_mode_schema_v6 import TRIGGERS, validate_v6_schema
from app.v2_three_mode_split_v6 import split_complete_sets_v6
from test_v2_three_mode_reconciliation_v6 import seed_checkpoint


@pytest.fixture
def order_clock(monkeypatch):
    # Lifecycle tests exercise database semantics, not host wall-clock stability.
    # Explicit expiry and clock-rollback tests override this clock as needed.
    monkeypatch.setattr('time.time_ns', lambda: 1_800_000_000_000_000_000)


@pytest.fixture
def order_db(tmp_path, order_clock):
    c,people,accounts,markets=seed_checkpoint(tmp_path/'orders.sqlite')
    try:
        args=dict(participant_id=people[0],account_id=accounts[0],market_id=markets[0],generation_id='recon-g')
        split_complete_sets_v6(c,**args,quantity=1,idempotency_key='initial-split')
        yield c,dict(**args,side='BUY',outcome='YES',quantity=1,limit_price_micro=6000,idempotency_key='order-1')
    finally:
        c.close()


def _stage(c,args,**updates):
    return stage_order_reservation_v6(c,**(args|updates))


@pytest.mark.parametrize('side', ['BUY','SELL'])
def test_order_capture_and_commit_refused(order_db,side):
    c,args=order_db
    before=list(c.iterdump())
    c.execute('BEGIN IMMEDIATE')
    result=_stage(c,args,side=side)
    assert result['status']=='staged_not_committable'
    r=c.execute('select * from order_collateral_reservations where id=?',(result['reservation_id'],)).fetchone()
    o=c.execute('select * from v2_orders where id=?',(result['order_id'],)).fetchone()
    assert (r['contract_version'],r['status'],r['remaining_collateral'],r['consumed_collateral'],r['released_collateral'])==(2,'reserved',6000 if side=='BUY' else 1,0,0)
    assert (o['reservation_id'],o['status'],o['filled_quantity'],o['unfilled_quantity'],o['fill_count'],o['priority_seq'])==(r['id'],'OPEN',0,1,0,1)
    assert c.execute('select last_value from v2_priority_sequence').fetchone()[0]==1
    h=c.execute('select role,delta from v4_history_event where operation_id=? order by event_seq',(result['operation_id'],)).fetchall()
    amount=r['collateral_amount']
    assert [tuple(x) for x in h]==[('ORDER_AVAILABLE',-amount),('ORDER_LOCKED',amount)]
    ledger=c.execute('select balance_bucket,delta from order_collateral_ledger_entries where event_id=? order by id',(result['event_id'],)).fetchall()
    assert [tuple(x) for x in ledger]==[('available',-amount),('locked',amount)]
    assert c.execute('select count(*) from demo_audit_events where reference_type=? and reference_id=?',('order_collateral_reservation',str(r['id']))).fetchone()[0]==1
    assert c.execute('select count(*) from v2_command_results').fetchone()[0]==0
    assert c.execute('select count(*) from v6_order_pending').fetchone()[0]==1
    with pytest.raises(sqlite3.IntegrityError):
        c.commit()
    c.rollback()
    assert list(c.iterdump())==before
    validate_v6_schema(c)


@pytest.mark.parametrize('change,error', [
    ({'quantity':True},'quantity_invalid'),
    ({'quantity':1000001},'quantity_invalid'),
    ({'limit_price_micro':1.0},'limit_price_invalid'),
    ({'limit_price_micro':10001},'limit_price_invalid'),
    ({'expires_at_us':1},'expiry_invalid'),
    ({'idempotency_key':'sys:bad'},'invalid_idempotency_key'),
    ({'idempotency_key':'é'},'invalid_idempotency_key'),
    ({'side':'SELL','quantity':2},'insufficient_collateral'),
    ({'quantity':10},'insufficient_collateral'),
    ({'participant_id':'recon-second'},'account_owner_conflict'),
    ({'generation_id':'missing'},'generation_invalid'),
])
def test_order_input_failure_no_changes(order_db,change,error):
    c,args=order_db
    c.execute('BEGIN IMMEDIATE')
    before=list(c.iterdump())
    with pytest.raises(ValueError,match=error): _stage(c,args,**change)
    assert c.in_transaction and list(c.iterdump())==before
    c.commit()


def test_order_requires_caller_transaction(order_db):
    c,args=order_db
    with pytest.raises(ValueError,match='connection_invalid'): _stage(c,args)
    assert not c.in_transaction


def test_mid_capture_rollback_preserves_caller_transaction(order_db,monkeypatch):
    import app.collateral_ledger as ledger
    c,args=order_db
    c.execute('BEGIN IMMEDIATE')
    before=list(c.iterdump())
    def fail(*a,**kw): raise RuntimeError('injected_ledger_failure')
    monkeypatch.setattr(ledger,'_write_order_event',fail)
    with pytest.raises(RuntimeError,match='injected_ledger_failure'): _stage(c,args)
    assert c.in_transaction and list(c.iterdump())==before
    c.commit()
    validate_v6_schema(c)


@pytest.mark.parametrize('sql', [
    'delete from v6_order_pending',
    'update v6_order_pending set priority_seq=2',
    'insert or replace into v6_order_pending select * from v6_order_pending',
    'update v2_orders set version=1',
    'delete from v2_orders',
    'insert or replace into v2_orders select * from v2_orders',
    'update order_collateral_reservations set version=1 where contract_version=2',
    'delete from order_collateral_reservations where contract_version=2',
    'insert or replace into order_collateral_reservations select * from order_collateral_reservations where contract_version=2',
    'update v2_priority_sequence set last_value=last_value+1',
    'delete from v2_priority_sequence',
    'insert or replace into v2_priority_sequence values(1,0)',
    'insert or replace into order_collateral_events select * from order_collateral_events',
])
def test_staged_rows_cannot_be_replaced_or_mutated(order_db,sql):
    c,args=order_db
    c.execute('BEGIN IMMEDIATE'); _stage(c,args)
    before=list(c.iterdump())
    with pytest.raises(sqlite3.IntegrityError): c.execute(sql)
    assert list(c.iterdump())==before
    c.rollback()


def test_raw_reservation_alone_cannot_commit_and_fk_off_refused(order_db):
    c,args=order_db
    sql="""insert into order_collateral_reservations(engine_key,account_id,participant_id,market_id,side,outcome,quantity,limit_price_micro,collateral_type,collateral_amount,status,created_at,updated_at,contract_version,remaining_collateral,consumed_collateral,released_collateral)
    values ('collateralized_clob_v2',?,?,?,'BUY','YES',1,6000,'point',6000,'reserved','now','now',2,6000,0,0)"""
    params=(args['account_id'],args['participant_id'],args['market_id'])
    before=list(c.iterdump()); c.execute('BEGIN IMMEDIATE'); c.execute(sql,params)
    with pytest.raises(sqlite3.IntegrityError): c.commit()
    c.rollback(); assert list(c.iterdump())==before
    c.execute('pragma foreign_keys=off'); c.execute('BEGIN IMMEDIATE')
    with pytest.raises(sqlite3.IntegrityError,match='v6 order staging invalid'): c.execute(sql,params)
    c.rollback(); c.execute('pragma foreign_keys=on'); assert list(c.iterdump())==before


def test_finalize_remains_unavailable(order_db):
    c,args=order_db
    c.execute('BEGIN IMMEDIATE'); result=_stage(c,args)
    with pytest.raises(sqlite3.IntegrityError): c.execute('insert into v4_history_finalized values (?,?)',(result['operation_id'],'a'*64))
    assert c.execute('select count(*) from v6_order_pending').fetchone()[0]==1
    c.rollback()


def test_priority_cannot_advance_without_pending_order(order_db):
    c,args=order_db
    before=list(c.iterdump()); c.execute('BEGIN IMMEDIATE')
    with pytest.raises(sqlite3.IntegrityError,match='v6 priority invalid'):
        c.execute('update v2_priority_sequence set last_value=1')
    assert list(c.iterdump())==before
    c.rollback()


@pytest.mark.parametrize('side', ['BUY','SELL'])
def test_live_balance_and_rollback(order_db,side):
    c,args=order_db
    if side=='BUY':
        sql='select available_micro,locked_micro,version from point_accounts where account_id=?'
        params=(args['account_id'],); amount=6000
    else:
        sql='select available_shares,locked_shares,version from outcome_positions where account_id=? and market_id=? and outcome=?'
        params=(args['account_id'],args['market_id'],'YES'); amount=1
    av,lk,v=c.execute(sql,params).fetchone()
    c.execute('BEGIN IMMEDIATE'); _stage(c,args,side=side)
    assert tuple(c.execute(sql,params).fetchone())==(av-amount,lk+amount,v+1)
    c.rollback(); assert tuple(c.execute(sql,params).fetchone())==(av,lk,v)


def test_defer_pragma_toggle_does_not_allow_pending_commit(order_db):
    c,args=order_db
    before=list(c.iterdump()); c.execute('BEGIN IMMEDIATE'); _stage(c,args)
    c.execute('pragma defer_foreign_keys=on'); c.execute('pragma defer_foreign_keys=off')
    with pytest.raises(sqlite3.IntegrityError): c.commit()
    c.rollback(); assert list(c.iterdump())==before


def test_legacy_event_key_collision(order_db):
    from app.v2_three_mode_buy_v6 import reserve_buy_collateral_v6
    c,args=order_db
    legacy={k:v for k,v in args.items() if k!='side'}
    reserve_buy_collateral_v6(c,**legacy)
    before=list(c.iterdump()); c.execute('BEGIN IMMEDIATE')
    with pytest.raises(ValueError,match='idempotency_conflict'): _stage(c,args)
    assert list(c.iterdump())==before; c.rollback()


def test_exact_expiry_boundary(order_db,monkeypatch):
    import time
    c,args=order_db
    monkeypatch.setattr(time,'time_ns',lambda: 1700000000000000000)
    c.execute('BEGIN IMMEDIATE')
    before=list(c.iterdump())
    with pytest.raises(ValueError,match='expiry_invalid'): _stage(c,args,expires_at_us=1700000000000000)
    assert list(c.iterdump())==before
    result=_stage(c,args,expires_at_us=1700000000000001)
    assert c.execute('select expires_at_us from v2_orders where id=?',(result['order_id'],)).fetchone()[0]==1700000000000001
    c.rollback()


# Isolated admission only; terminal writes and matching stay forbidden.
from app.v2_three_mode_orders_v6 import admit_order_isolated_v6, verify_order_admission_v6


def _admit(c,args,**updates):
    return admit_order_isolated_v6(c,**(args|updates))


@pytest.mark.parametrize('side',['BUY','SELL'])
def test_admission_commit_reopen_and_replay(order_db,side):
    c,args=order_db
    db=c.execute('pragma database_list').fetchone()[2]
    response=_admit(c,args,side=side)
    assert response['status']=='OPEN' and response['trade_ids']==[]
    assert not c.in_transaction
    validate_v6_schema(c)
    assert c.execute('select count(*) from v2_command_results').fetchone()[0]==1
    for table in ('v6_order_pending','v4_history_context','v6_history_step','v2_trades','v2_fills','v2_trade_ledger_entries'):
        assert c.execute('select count(*) from '+table).fetchone()[0]==0
    assert c.execute("select count(*) from order_collateral_events where event_type='consume'").fetchone()[0]==0
    ro=sqlite3.connect('file:'+db+'?mode=ro',uri=True); ro.row_factory=sqlite3.Row
    try:
        ro.execute('pragma foreign_keys=on'); ro.execute('BEGIN')
        validate_v6_schema(ro)
        assert verify_order_admission_v6(ro,order_id=response['order_id'],generation_id=args['generation_id'])==verify_order_admission_v6(c,order_id=response['order_id'],generation_id=args['generation_id'])
        from app.storage import verify_audit_chain
        assert verify_audit_chain(ro)['integrity_status']=='verified'
    finally: ro.close()
    if side=='SELL':
        split_complete_sets_v6(c,**{k:args[k] for k in ('participant_id','account_id','market_id','generation_id')},quantity=1,idempotency_key='more-shares')
    _admit(c,args,side=side,idempotency_key='second')
    before=list(c.iterdump()); n=c.total_changes
    assert _admit(c,args,side=side,request_id='replay')==response
    assert list(c.iterdump())==before and c.total_changes==n


@pytest.mark.parametrize('updates',[{'quantity':2},{'outcome':'NO'},{'limit_price_micro':5000},{'side':'SELL'},{'expires_at_us':1}])
def test_admission_conflicting_payload(order_db,updates):
    c,args=order_db; _admit(c,args); before=list(c.iterdump())
    with pytest.raises(ValueError,match='idempotency_conflict'): _admit(c,args,**updates)
    assert not c.in_transaction and list(c.iterdump())==before


@pytest.mark.parametrize('sql',[
    "update v2_command_results set payload_hash='a'||substr(payload_hash,2)",
    'delete from v2_command_results',
    'insert or replace into v2_command_results select * from v2_command_results',
    "update v2_orders set status='CANCELLED', terminal_reason='cancelled'",
    'update order_collateral_reservations set version=1 where contract_version=2',
    "update order_collateral_events set idempotency_key='tampered'",
    'delete from order_collateral_ledger_entries',
    "insert or replace into demo_audit_events select * from demo_audit_events where reference_type='order_collateral_reservation'",
])
def test_admission_evidence_and_lifecycle_immutable(order_db,sql):
    c,args=order_db; _admit(c,args); before=list(c.iterdump())
    with pytest.raises(sqlite3.IntegrityError): c.execute(sql)
    c.rollback(); assert list(c.iterdump())==before


def test_command_not_allowed_without_pending_order(order_db):
    c,args=order_db
    with pytest.raises(sqlite3.IntegrityError,match='v6 order command invalid'):
        c.execute("insert into v2_command_results(engine_key,actor_id,operation,idempotency_key,payload_hash,response_status,response_json,created_at_us) values ('collateralized_clob_v2',?,'place','x',?,200,'{}',0)",(args['participant_id'],'a'*64))
    c.rollback()


def test_admission_command_wrong_response_refused(order_db):
    import json
    c,args=order_db; c.execute('BEGIN IMMEDIATE'); s=_stage(c,args)
    e=c.execute('select * from order_collateral_events where id=?',(s['event_id'],)).fetchone()
    o=c.execute('select * from v2_orders where id=?',(s['order_id'],)).fetchone()
    response=dict(order_id=o['id']+1,reservation_id=s['reservation_id'],status='OPEN',filled_quantity=0,unfilled_quantity=o['quantity'],trade_ids=[])
    with pytest.raises(sqlite3.IntegrityError,match='v6 order command invalid'):
        c.execute("insert into v2_command_results(engine_key,actor_id,operation,idempotency_key,payload_hash,response_status,response_json,created_at_us) values (?,?, 'place',?,?,200,?,?)",(e['engine_key'],args['participant_id'],e['idempotency_key'],e['payload_hash'],json.dumps(response),o['created_at_us']))
    c.rollback()


def test_admission_writer_failure_rolls_back(order_db,monkeypatch):
    import app.v2_three_mode_orders_v6 as orders
    c,args=order_db; before=list(c.iterdump()); original=orders._admission_evidence
    def injected(*a,**kw):
        if kw.get('finalized'): raise RuntimeError('injected_after_finalize')
        return original(*a,**kw)
    monkeypatch.setattr(orders,'_admission_evidence',injected)
    with pytest.raises(RuntimeError,match='injected_after_finalize'): _admit(c,args)
    assert not c.in_transaction and list(c.iterdump())==before
    validate_v6_schema(c)


def test_admission_concurrent_same_key(order_db):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app.storage import connect
    c,args=order_db; path=c.execute('pragma database_list').fetchone()[2]; barrier=Barrier(2)
    def task():
        conn=connect(path)
        try:
            barrier.wait(timeout=10)
            return _admit(conn,args)
        finally: conn.close()
    with ThreadPoolExecutor(max_workers=2) as ex:
        f1,f2=ex.submit(task),ex.submit(task)
        assert f1.result(timeout=20)==f2.result(timeout=20)
    assert c.execute('select count(*) from v2_orders').fetchone()[0]==1
    assert c.execute('select count(*) from v2_command_results').fetchone()[0]==1


def test_admission_manifest_corruption_detected(order_db):
    c,args=order_db; response=_admit(c,args)
    name='v6_order_command_no_update'; c.execute('drop trigger '+name)
    c.execute("update v2_command_results set response_json='{}'")
    c.execute(TRIGGERS[name]); c.commit()
    with pytest.raises(ValueError,match='command_invalid'):
        verify_order_admission_v6(c,order_id=response['order_id'],generation_id=args['generation_id'])
    before=list(c.iterdump())
    with pytest.raises(ValueError,match='command_invalid'): _admit(c,args)
    assert list(c.iterdump())==before


def test_admission_commit_failure_rolls_back(order_db):
    c,args=order_db; path=c.execute('pragma database_list').fetchone()[2]
    class FailedCommit(sqlite3.Connection):
        def commit(self): raise sqlite3.OperationalError('injected_commit_failure')
    other=sqlite3.connect(path,factory=FailedCommit); other.row_factory=sqlite3.Row
    try:
        other.execute('pragma foreign_keys=on'); before=list(c.iterdump())
        with pytest.raises(sqlite3.OperationalError,match='injected_commit_failure'): _admit(other,args)
        assert not other.in_transaction and list(c.iterdump())==before
    finally: other.close()


def test_admission_replay_cannot_target_other_order(order_db):
    c,args=order_db; a=_admit(c,args); b=_admit(c,args,idempotency_key='second')
    assert a!=b
    name='v6_order_command_no_update'; c.execute('drop trigger '+name)
    c.execute("update v2_command_results set response_json=(select response_json from v2_command_results where idempotency_key='second') where idempotency_key=?",(args['idempotency_key'],))
    c.execute(TRIGGERS[name]); c.commit()
    before=list(c.iterdump())
    with pytest.raises(ValueError,match='command_invalid'): _admit(c,args)
    assert list(c.iterdump())==before


def test_admission_owner_and_legacy_collision(order_db):
    from app.v2_three_mode_buy_v6 import reserve_buy_collateral_v6
    c,args=order_db; before=list(c.iterdump())
    with pytest.raises(ValueError,match='account_owner_conflict'): _admit(c,args,participant_id='recon-second')
    assert list(c.iterdump())==before
    reserve_buy_collateral_v6(c,**{k:v for k,v in args.items() if k!='side'})
    before=list(c.iterdump())
    with pytest.raises(ValueError,match='idempotency_conflict'): _admit(c,args)
    assert list(c.iterdump())==before


def test_admission_legacy_replace_conflict(order_db):
    c,args=order_db; result=_admit(c,args); before=list(c.iterdump())
    cols=[x['name'] for x in c.execute('pragma table_info(order_collateral_reservations)')]
    select=','.join('1' if col=='contract_version' else col for col in cols)
    with pytest.raises(sqlite3.IntegrityError):
        c.execute('insert or replace into order_collateral_reservations('+','.join(cols)+') select '+select+' from order_collateral_reservations where id=?',(result['reservation_id'],))
    c.rollback(); assert list(c.iterdump())==before


def test_admission_disabled_engine_refused(order_db):
    c,args=order_db
    c.execute("update prediction_engines set status='disabled' where engine_key='collateralized_clob_v2'")
    c.commit(); before=list(c.iterdump())
    with pytest.raises(ValueError,match='engine_unavailable'): _admit(c,args)
    assert list(c.iterdump())==before


# A3 terminal covers unfilled orders only; all previous tests remain unchanged.
from app.v2_three_mode_orders_v6 import terminate_order_isolated_v6, verify_order_terminal_v6


def _terminal_args(args, response, reason, key='terminal-1'):
    kw=dict(order_id=response['order_id'],generation_id=args['generation_id'],reason=reason)
    if reason=='cancelled': kw.update(participant_id=args['participant_id'],idempotency_key=key)
    elif reason=='rejected': kw.update(admin_authorized=True,idempotency_key=key)
    return kw


def _amounts(c,args,side):
    if side=='BUY':
        return tuple(c.execute('select available_micro,locked_micro,version from point_accounts where account_id=?',(args['account_id'],)).fetchone())
    return tuple(c.execute('select available_shares,locked_shares,version from outcome_positions where account_id=? and market_id=? and outcome=?',(args['account_id'],args['market_id'],args['outcome'])).fetchone())


@pytest.mark.parametrize('side',['BUY','SELL'])
@pytest.mark.parametrize('reason,status,actor_kind',[('cancelled','CANCELLED','owner'),('rejected','REJECTED','admin:legacy'),('expired','EXPIRED','sys:expiry')])
def test_terminal_commit_reopen_admission_and_terminal_replay(order_db,side,reason,status,actor_kind,monkeypatch):
    import time
    from app.storage import verify_audit_chain
    c,args=order_db; initial=_amounts(c,args,side)
    expiry=time.time_ns()//1000+10_000_000 if reason=='expired' else None
    args=args|dict(side=side,expires_at_us=expiry)
    placed=_admit(c,args); oid=placed['order_id']; generation=args['generation_id']
    original=verify_order_admission_v6(c,order_id=oid,generation_id=generation)
    kw=_terminal_args(args,placed,reason)
    if reason=='expired': monkeypatch.setattr(time,'time_ns',lambda:expiry*1000)
    result=terminate_order_isolated_v6(c,**kw)
    assert (result['status'],result['terminal_reason'],result['released_collateral'])==(status,reason,6000 if side=='BUY' else 1)
    assert _amounts(c,args,side)==(initial[0],initial[1],initial[2]+2)
    assert verify_order_admission_v6(c,order_id=oid,generation_id=generation)==original
    digest=verify_order_terminal_v6(c,order_id=oid,generation_id=generation)
    assert c.execute('select count(*) from v2_command_results').fetchone()[0]==(1 if reason=='expired' else 2)
    actor=c.execute("select user_id from demo_audit_events where event_type=? and reference_id=?",('v2_order_collateral_'+reason,str(placed['reservation_id']))).fetchone()[0]
    assert actor==(args['participant_id'] if actor_kind=='owner' else actor_kind)
    assert verify_audit_chain(c)['integrity_status']=='verified'
    for table in ('v6_order_pending','v6_order_terminal_pending','v4_history_context','v6_history_step','v2_trades','v2_fills','v2_trade_ledger_entries'):
        assert c.execute('select count(*) from '+table).fetchone()[0]==0
    assert c.execute("select count(*) from order_collateral_events where event_type='consume'").fetchone()[0]==0
    path=c.execute('pragma database_list').fetchone()[2]
    ro=sqlite3.connect('file:'+path+'?mode=ro',uri=True); ro.row_factory=sqlite3.Row
    try:
        ro.execute('pragma foreign_keys=on'); ro.execute('BEGIN'); validate_v6_schema(ro)
        assert verify_order_admission_v6(ro,order_id=oid,generation_id=generation)==original
        assert verify_order_terminal_v6(ro,order_id=oid,generation_id=generation)==digest
    finally: ro.close()
    _admit(c,args|dict(expires_at_us=None,idempotency_key='subsequent'))
    before=list(c.iterdump()); n=c.total_changes
    assert _admit(c,args,request_id='replayed-place')==placed
    assert terminate_order_isolated_v6(c,**(kw|dict(request_id='replayed-terminal')))==result
    assert list(c.iterdump())==before and c.total_changes==n


@pytest.mark.parametrize('reason,updates,error',[
    ('cancelled',{'participant_id':'recon-second'},'order_not_owned'),
    ('cancelled',{'idempotency_key':'sys:bad'},'invalid_idempotency_key'),
    ('cancelled',{'admin_authorized':True},'authorization_invalid'),
    ('rejected',{'admin_authorized':False},'admin_authorization_required'),
    ('rejected',{'participant_id':'recon-second'},'admin_authorization_required'),
    ('expired',{'idempotency_key':'client'},'expiry_internal_only'),
    ('expired',{},'expiry_invalid'),
])
def test_terminal_auth_and_key_fail_without_writes(order_db,reason,updates,error):
    c,args=order_db; placed=_admit(c,args); before=list(c.iterdump()); n=c.total_changes
    with pytest.raises(ValueError,match=error): terminate_order_isolated_v6(c,**(_terminal_args(args,placed,reason)|updates))
    assert not c.in_transaction and list(c.iterdump())==before and c.total_changes==n


def test_terminal_expiry_boundary_and_internal_key(order_db,monkeypatch):
    import time
    c,args=order_db; expiry=time.time_ns()//1000+10_000_000
    placed=_admit(c,args,expires_at_us=expiry); kw=_terminal_args(args,placed,'expired')
    before=list(c.iterdump()); monkeypatch.setattr(time,'time_ns',lambda:(expiry-1)*1000)
    with pytest.raises(ValueError,match='expiry_invalid'): terminate_order_isolated_v6(c,**kw)
    assert list(c.iterdump())==before
    monkeypatch.setattr(time,'time_ns',lambda:expiry*1000)
    terminate_order_isolated_v6(c,**kw)
    assert c.execute("select idempotency_key from order_collateral_events where event_type='release'").fetchone()[0]==f"sys:expire:{placed['order_id']}:{expiry}"
    assert c.execute('select count(*) from v2_command_results').fetchone()[0]==1


def test_terminal_cancel_when_engine_disabled(order_db):
    c,args=order_db; placed=_admit(c,args)
    c.execute("update prediction_engines set status='disabled' where engine_key='collateralized_clob_v2'"); c.commit()
    assert terminate_order_isolated_v6(c,**_terminal_args(args,placed,'cancelled'))['status']=='CANCELLED'


def test_terminal_key_conflicts_and_fresh_terminal_key(order_db):
    c,args=order_db; a=_admit(c,args); b=_admit(c,args,idempotency_key='second')
    kw=_terminal_args(args,a,'cancelled'); terminate_order_isolated_v6(c,**kw); before=list(c.iterdump())
    for update,error in [(dict(order_id=b['order_id']),'idempotency_conflict'),(dict(idempotency_key='new-key'),'order_not_open'),(dict(reason='rejected',participant_id=None,admin_authorized=True),'idempotency_conflict')]:
        with pytest.raises(ValueError,match=error): terminate_order_isolated_v6(c,**(kw|update))
        assert list(c.iterdump())==before


@pytest.mark.parametrize('sql',[
    "update v2_orders set status='OPEN',terminal_reason=null,version=0",
    "update order_collateral_reservations set version=2 where contract_version=2",
    "update order_collateral_events set idempotency_key='forged' where event_type='release'",
    "delete from order_collateral_events where event_type='release'",
    "delete from order_collateral_ledger_entries where event_id in (select id from order_collateral_events where event_type='release')",
    "insert or replace into order_collateral_ledger_entries select * from order_collateral_ledger_entries where event_id in (select id from order_collateral_events where event_type='release')",
    "update demo_audit_events set note='forged' where event_type='v2_order_collateral_expired'",
    "delete from demo_audit_events where event_type='v2_order_collateral_expired'",
    "insert or replace into demo_audit_events select * from demo_audit_events where event_type='v2_order_collateral_expired'",
])
def test_terminal_evidence_immutable(order_db,sql,monkeypatch):
    import time
    c,args=order_db; expiry=time.time_ns()//1000+10_000_000
    placed=_admit(c,args,expires_at_us=expiry); monkeypatch.setattr(time,'time_ns',lambda:expiry*1000)
    terminate_order_isolated_v6(c,**_terminal_args(args,placed,'expired')); before=list(c.iterdump())
    with pytest.raises(sqlite3.IntegrityError): c.execute(sql)
    c.rollback(); assert list(c.iterdump())==before


def test_terminal_pending_cannot_commit_or_replace(order_db):
    import time
    from datetime import datetime,timezone,timedelta
    from app.v2_three_mode_orders_v6 import _terminal_payload
    c,args=order_db; placed=_admit(c,args); oid=placed['order_id']; before=list(c.iterdump())
    o=c.execute('select * from v2_orders where id=?',(oid,)).fetchone(); now=time.time_ns()//1000
    stamp=(datetime(1970,1,1,tzinfo=timezone.utc)+timedelta(microseconds=now)).isoformat()
    c.execute('BEGIN IMMEDIATE')
    c.execute('insert into v6_order_terminal_pending values (?,?,?,?,?,?,?,1)',(oid,'cancelled',args['participant_id'],'test-terminal',_terminal_payload(o,'cancelled'),now,stamp))
    for sql in ('delete from v6_order_terminal_pending', 'update v6_order_terminal_pending set reason=\'rejected\'', 'insert or replace into v6_order_terminal_pending select * from v6_order_terminal_pending'):
        with pytest.raises(sqlite3.IntegrityError): c.execute(sql)
    c.execute('pragma defer_foreign_keys=on'); c.execute('pragma defer_foreign_keys=off')
    with pytest.raises(sqlite3.IntegrityError): c.commit()
    c.rollback(); assert list(c.iterdump())==before


def test_terminal_failed_commit_rolls_back(order_db):
    c,args=order_db; placed=_admit(c,args); path=c.execute('pragma database_list').fetchone()[2]
    class FailedCommit(sqlite3.Connection):
        def commit(self): raise sqlite3.OperationalError('injected_commit_failure')
    other=sqlite3.connect(path,factory=FailedCommit); other.row_factory=sqlite3.Row
    try:
        other.execute('pragma foreign_keys=on'); before=list(c.iterdump())
        with pytest.raises(sqlite3.OperationalError,match='injected_commit_failure'):
            terminate_order_isolated_v6(other,**_terminal_args(args,placed,'cancelled'))
        assert not other.in_transaction and list(c.iterdump())==before
    finally: other.close()


def test_terminal_after_finalize_failure_rolls_back(order_db,monkeypatch):
    import app.v2_three_mode_orders_v6 as orders
    c,args=order_db; placed=_admit(c,args); before=list(c.iterdump()); original=orders._terminal_evidence
    def injected(*a,**kw):
        if kw.get('finalized'): raise RuntimeError('injected_after_finalize')
        return original(*a,**kw)
    monkeypatch.setattr(orders,'_terminal_evidence',injected)
    with pytest.raises(RuntimeError,match='injected_after_finalize'):
        terminate_order_isolated_v6(c,**_terminal_args(args,placed,'cancelled'))
    assert not c.in_transaction and list(c.iterdump())==before
    validate_v6_schema(c)


@pytest.mark.parametrize('same_key',[True,False])
def test_terminal_concurrent_replay_or_conflict(order_db,same_key,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    import time
    from app.storage import connect
    c,args=order_db; placed=_admit(c,args)
    created=c.execute('select created_at_us from v2_orders where id=?',(placed['order_id'],)).fetchone()[0]
    # Concurrency semantics must not depend on wall-clock adjustments.
    monkeypatch.setattr(time,'time_ns',lambda:(created+1)*1000)
    path=c.execute('pragma database_list').fetchone()[2]; barrier=Barrier(2)
    def task(key):
        conn=connect(path)
        try:
            barrier.wait(timeout=10)
            try: return terminate_order_isolated_v6(conn,**_terminal_args(args,placed,'cancelled',key))
            except ValueError as e: return str(e)
        finally: conn.close()
    with ThreadPoolExecutor(max_workers=2) as ex:
        f1,f2=ex.submit(task,'same'),ex.submit(task,'same' if same_key else 'other')
        a,b=f1.result(timeout=20),f2.result(timeout=20)
    if same_key: assert a==b and a['status']=='CANCELLED'
    else: assert 'order_not_open' in (a,b) and sum(isinstance(x,dict) for x in (a,b))==1
    assert c.execute("select count(*) from order_collateral_events where event_type='release'").fetchone()[0]==1
    assert c.execute('select count(*) from v2_command_results').fetchone()[0]==2


def test_terminal_clock_rollback_fails_closed(order_db,monkeypatch):
    import time
    c,args=order_db; placed=_admit(c,args)
    created=c.execute('select created_at_us from v2_orders where id=?',(placed['order_id'],)).fetchone()[0]
    kw=_terminal_args(args,placed,'cancelled')
    before=list(c.iterdump())
    monkeypatch.setattr(time,'time_ns',lambda:(created-1)*1000)
    with pytest.raises(ValueError,match='^clock_invalid$'):
        terminate_order_isolated_v6(c,**kw)
    assert not c.in_transaction and list(c.iterdump())==before
    monkeypatch.setattr(time,'time_ns',lambda:created*1000)
    response=terminate_order_isolated_v6(c,**kw)
    assert response['status']=='CANCELLED'
    assert c.execute("select count(*) from order_collateral_events where event_type='release'").fetchone()[0]==1
    assert c.execute('select count(*) from v2_command_results').fetchone()[0]==2
    assert terminate_order_isolated_v6(c,**kw)==response


def test_terminal_corrupt_manifest_detected_without_replay_mutation(order_db):
    c,args=order_db; placed=_admit(c,args); kw=_terminal_args(args,placed,'cancelled')
    terminate_order_isolated_v6(c,**kw)
    name=next(k for k,v in TRIGGERS.items() if 'BEFORE UPDATE ON v4_history_finalized' in v)
    c.execute('drop trigger '+name)
    c.execute("update v4_history_finalized set manifest_sha256=? where operation_id like 'v6-terminal-%'",('f'*64,))
    c.execute(TRIGGERS[name]); c.commit(); before=list(c.iterdump())
    with pytest.raises(ValueError,match='manifest_invalid'): terminate_order_isolated_v6(c,**kw)
    with pytest.raises(ValueError,match='manifest_invalid'): _admit(c,args)
    assert list(c.iterdump())==before


# NORMAL B1: verified snapshot projection, not a writer or book selector.
from app.v2_three_mode_orders_v6 import preview_normal_trade_isolated_v6


@pytest.fixture
def normal_b1(tmp_path, order_clock):
    c,*rest=seed_checkpoint(tmp_path/'normal-b1.sqlite')
    try:
        yield c,*rest
    finally:
        c.close()


def _normal_pair(c, people, accounts, markets, *, maker_side='SELL', outcome='YES', buy_price=6000,
                 sell_price=5000, buy_q=3, sell_q=2, same_owner=False, other_market=False,
                 other_outcome=False, expiry=None):
    sell_args = dict(participant_id=people[1], account_id=accounts[1], market_id=markets[0], generation_id='recon-g')
    split_complete_sets_v6(c, **sell_args, quantity=sell_q, idempotency_key='b1-split')
    buy_args = dict(participant_id=people[1 if same_owner else 0], account_id=accounts[1 if same_owner else 0],
                    market_id=markets[1 if other_market else 0], generation_id='recon-g')
    buy = dict(**buy_args, side='BUY', outcome=('NO' if outcome=='YES' else 'YES') if other_outcome else outcome,
               quantity=buy_q, limit_price_micro=buy_price, idempotency_key='b1-buy')
    sell = dict(**sell_args, side='SELL', outcome=outcome, quantity=sell_q, limit_price_micro=sell_price, idempotency_key='b1-sell')
    args = (sell,buy) if maker_side=='SELL' else (buy,sell)
    if expiry is not None:
        args[0]['expires_at_us']=expiry
    return tuple(admit_order_isolated_v6(c, **a)['order_id'] for a in args)


def _preview(c, maker, taker, generation='recon-g'):
    return preview_normal_trade_isolated_v6(c,maker_order_id=maker,taker_order_id=taker,generation_id=generation)


@pytest.mark.parametrize('maker_side,outcome,sell_price', [('SELL','YES',5000),('BUY','NO',5000),('SELL','NO',6000),('BUY','YES',6000)])
def test_normal_b1_five_roles_and_no_write(normal_b1,maker_side,outcome,sell_price):
    c,*rest=normal_b1
    maker,taker=_normal_pair(c,*rest,maker_side=maker_side,outcome=outcome,sell_price=sell_price)
    before=(c.total_changes,list(c.iterdump()))
    p=_preview(c,maker,taker)
    assert not c.in_transaction and (c.total_changes,list(c.iterdump()))==before
    assert p['quantity']==2 and p['price_micro']==(sell_price if maker_side=='SELL' else 6000)
    price=p['price_micro']
    assert p['execution_key']==f'v2:{taker}:1' and p['taker_fill_ordinal']==1
    assert [m['role'] for m in p['movements']]==['BUY_LOCKED','BUY_REFUND','SELL_PROCEEDS','SELL_SHARES','BUY_SHARES']
    assert [m['delta'] for m in p['movements']]==[-12000,2*(6000-price),2*price,-2,2]
    assert [m['balance_before'] for m in p['movements']]==[18000,12000,10000,2,0]
    assert all(m['balance_before']+m['delta']==m['balance_after'] for m in p['movements'])
    assert all(m['outcome']==outcome for m in p['movements'])
    buy,sell=p['legs']
    assert (buy['order_status'],buy['remaining_collateral'],buy['consumed_collateral'])==('PARTIALLY_FILLED',6000,12000)
    assert (sell['order_status'],sell['remaining_collateral'],sell['consumed_collateral'])==('FILLED',0,2)
    assert all(c.execute('select count(*) from '+t).fetchone()[0]==0 for t in ('v2_trades','v2_fills','v2_trade_ledger_entries'))


@pytest.mark.parametrize('kwargs,error',[
    ({'buy_price':4000},'orders_not_crossing'),
    ({'same_owner':True,'buy_q':1},'self_trade_prevention'),
    ({'other_market':True},'normal_pair_invalid'),
    ({'other_outcome':True},'normal_pair_invalid'),
])
def test_normal_b1_rejects_ineligible_pair(normal_b1,kwargs,error):
    c,*rest=normal_b1
    maker,taker=_normal_pair(c,*rest,**kwargs)
    before=c.total_changes,list(c.iterdump())
    with pytest.raises(ValueError,match=error): _preview(c,maker,taker)
    assert not c.in_transaction and (c.total_changes,list(c.iterdump()))==before


def test_normal_b1_priority_generation_and_transaction(normal_b1):
    c,*rest=normal_b1
    maker,taker=_normal_pair(c,*rest)
    with pytest.raises(ValueError,match='maker_priority_invalid'): _preview(c,taker,maker)
    with pytest.raises(ValueError,match='same_order'): _preview(c,maker,maker)
    with pytest.raises(ValueError,match='maker_order_id_invalid'): _preview(c,True,taker)
    with pytest.raises(ValueError,match='generation_invalid'): _preview(c,maker,taker,'absent')
    c.execute('BEGIN')
    with pytest.raises(ValueError,match='connection_invalid'): _preview(c,maker,taker)
    assert c.in_transaction
    c.rollback()


def test_normal_b1_expiry_boundary(normal_b1,monkeypatch):
    import time
    c,*rest=normal_b1
    now=1_800_000_000_000_000
    monkeypatch.setattr(time,'time_ns',lambda:now*1000)
    maker,taker=_normal_pair(c,*rest,expiry=now+1)
    assert _preview(c,maker,taker)['created_at_us']==now
    monkeypatch.setattr(time,'time_ns',lambda:(now+1)*1000)
    before=c.total_changes,list(c.iterdump())
    with pytest.raises(ValueError,match='order_expired'): _preview(c,maker,taker)
    assert not c.in_transaction and (c.total_changes,list(c.iterdump()))==before


def test_normal_b1_terminal_and_schema_fail_closed(normal_b1):
    c,people,accounts,markets=normal_b1
    maker,taker=_normal_pair(c,people,accounts,markets)
    terminate_order_isolated_v6(c,order_id=maker,generation_id='recon-g',reason='cancelled',participant_id=people[1],idempotency_key='b1-cancel')
    with pytest.raises(ValueError,match='order_not_open'): _preview(c,maker,taker)
    c.execute('DROP TRIGGER v6_order_v2_trades_unavailable')
    c.commit()
    with pytest.raises(ValueError,match='schema_or_integrity_invalid'): _preview(c,maker,taker)
    assert not c.in_transaction


@pytest.mark.parametrize('buy_q,sell_q,expected', [(1,2,('FILLED','PARTIALLY_FILLED')), (2,2,('FILLED','FILLED'))])
def test_normal_b1_project_both_lifecycles(normal_b1,buy_q,sell_q,expected):
    c,*rest=normal_b1
    maker,taker=_normal_pair(c,*rest,buy_q=buy_q,sell_q=sell_q)
    p=_preview(c,maker,taker)
    assert tuple(leg['order_status'] for leg in p['legs'])==expected
    assert tuple(leg['remaining_collateral'] for leg in p['legs'])==(0,sell_q-buy_q)
    assert tuple(leg['consumed_delta'] for leg in p['legs'])==(buy_q*6000,buy_q)
    assert c.execute("select count(*) from v2_orders where status='OPEN'").fetchone()[0]==2


@pytest.mark.parametrize('sql,error', [
    ("update prediction_engines set status='disabled' where engine_key='collateralized_clob_v2'",'engine_unavailable'),
    ("update collateral_markets set status='frozen'",'market_not_open'),
])
def test_normal_b1_disabled_engine_or_market(normal_b1,sql,error):
    c,*rest=normal_b1
    maker,taker=_normal_pair(c,*rest)
    c.execute(sql);c.commit()
    before=c.total_changes,list(c.iterdump())
    with pytest.raises(ValueError,match=error): _preview(c,maker,taker)
    assert not c.in_transaction and (c.total_changes,list(c.iterdump()))==before


def test_normal_b1_readonly_reopen(normal_b1):
    from pathlib import Path
    import hashlib
    c,*rest=normal_b1
    maker,taker=_normal_pair(c,*rest)
    path=Path(c.execute('pragma database_list').fetchone()['file'])
    before=hashlib.sha256(path.read_bytes()).hexdigest()
    ro=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)
    try:
        ro.row_factory=sqlite3.Row;ro.execute('pragma foreign_keys=on');ro.execute('pragma query_only=on')
        assert _preview(ro,maker,taker)['quantity']==2
        assert ro.total_changes==0 and not ro.in_transaction
    finally: ro.close()
    assert hashlib.sha256(path.read_bytes()).hexdigest()==before


def test_normal_b1_manifest_corruption_rejected(normal_b1):
    c,*rest=normal_b1
    maker,taker=_normal_pair(c,*rest)
    trigger='v4_history_finalized_no_update'
    assert trigger in TRIGGERS
    c.execute('drop trigger '+trigger)
    c.execute("update v4_history_finalized set manifest_sha256=? where operation_id like 'v6-order-%'",('f'*64,))
    c.execute(TRIGGERS[trigger]); c.commit()
    before=c.total_changes,list(c.iterdump())
    with pytest.raises(ValueError,match='reconciliation_invalid'): _preview(c,maker,taker)
    assert not c.in_transaction and (c.total_changes,list(c.iterdump()))==before


# B2a: financial source rows are captured in a caller-owned transaction only.
from app.v2_three_mode_orders_v6 import stage_normal_trade_sources_v6


def _stage_normal(c,maker,taker):
    return stage_normal_trade_sources_v6(c,maker_order_id=maker,taker_order_id=taker,generation_id='recon-g')


@pytest.mark.parametrize('maker_side,outcome,buy_q,sell_q,price',[
    ('SELL','YES',3,2,5000),('BUY','NO',1,2,6000),('SELL','NO',2,2,6000),
])
def test_normal_b2a_sources_rollback(normal_b1,monkeypatch,maker_side,outcome,buy_q,sell_q,price):
    from app.collateral_ledger import _payload_hash
    c,*rest=normal_b1
    monkeypatch.setattr('time.time_ns',lambda:1800000000000000000)
    maker,taker=_normal_pair(c,*rest,maker_side=maker_side,outcome=outcome,buy_q=buy_q,sell_q=sell_q,sell_price=price)
    before=list(c.iterdump())
    expected=_preview(c,maker,taker)
    c.execute('BEGIN IMMEDIATE')
    result=_stage_normal(c,maker,taker); tid=result['trade_id']
    assert result['status']=='staged_not_committable' and result['plan']==expected
    assert tuple(c.execute('select maker_order_id,taker_order_id,quantity,execution_key from v2_trades').fetchone())==(maker,taker,min(buy_q,sell_q),f'v2:{taker}:1')
    assert [tuple(row) for row in c.execute('select order_id,side,outcome,quantity,price_micro from v2_fills order by id')]==[
        (leg['order_id'],leg['side'],outcome,min(buy_q,sell_q),price) for leg in expected['legs']]
    keys=('role','account_id','market_id','outcome','asset_type','bucket','delta','balance_before','balance_after')
    assert [tuple(row) for row in c.execute('select '+','.join(keys)+' from v2_trade_ledger_entries order by id')]==[tuple(m[k] for k in keys) for m in expected['movements']]
    events=c.execute("select * from order_collateral_events where event_type='consume' order by id").fetchall()
    assert len(events)==2
    for e,leg in zip(events,expected['legs'],strict=True):
        keys=('engine_key','reservation_id','trade_id','event_role','asset_type','asset_amount','reservation_before','reservation_after','consumed_before','consumed_after')
        assert e['payload_hash']==_payload_hash(dict(version='v2_consume_v1',**{k:e[k] for k in keys}))
        assert (e['reservation_id'],e['event_role'],e['asset_amount'],e['reservation_after'],e['consumed_after'],e['idempotency_key'])==(leg['reservation_id'],leg['side']+'_CONSUME',leg['consumed_delta'],leg['remaining_collateral'],leg['consumed_collateral'],None)
        assert c.execute('select count(*) from order_collateral_ledger_entries where event_id=?',(e['id'],)).fetchone()[0]==0
    assert tuple(c.execute('select mode,reserve_before_micro,reserve_after_micro,complete_sets_before,complete_sets_after from v2_market_counter_evidence where trade_id=?',(tid,)).fetchone())==('NORMAL',sell_q*10000,sell_q*10000,sell_q,sell_q)
    assert c.execute("select count(*) from v2_orders where status='OPEN' and version=0 and filled_quantity=0").fetchone()[0]==2
    assert c.execute("select count(*) from order_collateral_reservations where status='reserved' and version=0 and consumed_collateral=0").fetchone()[0]==2
    for statement in ('delete from v6_normal_trade_pending','update v6_normal_trade_pending set guard=1',
                      'update v2_trades set quantity=quantity','delete from v2_fills','delete from v2_trade_ledger_entries',
                      "delete from order_collateral_events where event_type='consume'", 'insert or replace into v2_trades select * from v2_trades'):
        with pytest.raises(sqlite3.IntegrityError): c.execute(statement)
    with pytest.raises(sqlite3.IntegrityError,match='FOREIGN KEY constraint failed'): c.commit()
    c.rollback(); assert list(c.iterdump())==before
    assert _preview(c,maker,taker)==expected


def test_normal_b2a_invalid_capture_rolls_back_savepoint(normal_b1,monkeypatch):
    c,*rest=normal_b1
    monkeypatch.setattr('time.time_ns',lambda:1800000000000000000)
    maker,taker=_normal_pair(c,*rest)
    before=list(c.iterdump())
    with pytest.raises(ValueError,match='connection_invalid'): _stage_normal(c,maker,taker)
    c.execute('BEGIN IMMEDIATE')
    with pytest.raises(ValueError,match='maker_priority_invalid'): _stage_normal(c,taker,maker)
    assert c.in_transaction and list(c.iterdump())==before
    c.rollback()


def test_normal_b2a_raw_sources_require_pending(normal_b1,monkeypatch):
    c,*rest=normal_b1
    monkeypatch.setattr('time.time_ns',lambda:1800000000000000000)
    maker,taker=_normal_pair(c,*rest)
    c.execute('BEGIN IMMEDIATE')
    stmt="insert into v2_trades(engine_key,market_id,match_type,maker_order_id,taker_order_id,quantity,execution_key,taker_fill_ordinal,created_at_us) values ('collateralized_clob_v2',?,'NORMAL',?,?,?,?,1,1800000000000000)"
    market=rest[2][0]
    with pytest.raises(sqlite3.IntegrityError): c.execute(stmt,(market,maker,taker,2,f'v2:{taker}:1'))
    with pytest.raises(sqlite3.IntegrityError): c.execute('insert into v6_normal_trade_pending values (1,1,?,?,?,?,?)',('recon-g',taker,maker,1800000000000000,'x'))
    c.execute('insert into v6_normal_trade_pending values (1,1,?,?,?,?,?)',('recon-g',maker,taker,1800000000000000,'x'))
    with pytest.raises(sqlite3.IntegrityError): c.execute(stmt,(market,maker,taker,1,f'v2:{taker}:1'))
    tid=c.execute(stmt,(market,maker,taker,2,f'v2:{taker}:1')).lastrowid
    with pytest.raises(sqlite3.IntegrityError): c.execute("insert into v2_fills(trade_id,order_id,side,outcome,quantity,price_micro,created_at_us) values (?,?,'SELL','YES',2,6000,1800000000000000)",(tid,maker))
    with pytest.raises(sqlite3.IntegrityError): c.execute('update point_accounts set available_micro=available_micro+1')
    with pytest.raises(sqlite3.IntegrityError): c.execute('update v2_orders set version=1 where id=?',(maker,))
    with pytest.raises(sqlite3.IntegrityError,match='FOREIGN KEY constraint failed'): c.commit()
    c.rollback()


def test_normal_b2a_mid_capture_failure_is_atomic(normal_b1,monkeypatch):
    import app.collateral_ledger as collateral
    c,*rest=normal_b1
    monkeypatch.setattr('time.time_ns',lambda:1800000000000000000)
    maker,taker=_normal_pair(c,*rest)
    before=list(c.iterdump())
    original=collateral._payload_hash
    def injected(data):
        if data.get('version')=='v2_consume_v1' and data['event_role']=='SELL_CONSUME':
            raise RuntimeError('injected consume capture failure')
        return original(data)
    monkeypatch.setattr(collateral,'_payload_hash',injected)
    c.execute('BEGIN IMMEDIATE')
    with pytest.raises(RuntimeError,match='injected consume capture failure'): _stage_normal(c,maker,taker)
    assert c.in_transaction and list(c.iterdump())==before
    c.commit(); assert list(c.iterdump())==before


def test_normal_b2a_reject_forged_role_and_consume(normal_b1,monkeypatch):
    c,*rest=normal_b1
    monkeypatch.setattr('time.time_ns',lambda:1800000000000000000)
    maker,taker=_normal_pair(c,*rest)
    c.execute('BEGIN IMMEDIATE')
    # Exercise relational guards directly, without the trusted source writer.
    plan=_preview_from_transaction_for_b2a(c,maker,taker)
    c.execute('insert into v6_normal_trade_pending values (1,1,?,?,?,?,?)',('recon-g',maker,taker,plan['created_at_us'],'capture'))
    tid=c.execute("insert into v2_trades(engine_key,market_id,match_type,maker_order_id,taker_order_id,quantity,execution_key,taker_fill_ordinal,created_at_us) values (?,?,?,?,?,?,?,?,?)",tuple(plan[k] for k in ('engine_key','market_id','match_type','maker_order_id','taker_order_id','quantity','execution_key','taker_fill_ordinal','created_at_us'))).lastrowid
    move=plan['movements'][0]
    keys=('account_id','market_id','outcome','role','asset_type','bucket','delta','balance_before','balance_after')
    sql='insert into v2_trade_ledger_entries(trade_id,created_at_us,'+','.join(keys)+') values ('+','.join('?' for _ in range(11))+')'
    for bad in (dict(move,delta=move['delta']+1,balance_after=move['balance_after']+1),dict(move,account_id=rest[1][1])):
        with pytest.raises(sqlite3.IntegrityError): c.execute(sql,(tid,plan['created_at_us'],*(bad[k] for k in keys)))
    c.execute(sql,(tid,plan['created_at_us'],*(move[k] for k in keys)))
    leg=plan['legs'][0]; refund=plan['movements'][1]
    r=c.execute('select * from order_collateral_reservations where id=?',(leg['reservation_id'],)).fetchone()
    fields=dict(engine_key=plan['engine_key'],reservation_id=r['id'],account_id=r['account_id'],event_type='consume',asset_type='point',asset_amount=leg['consumed_delta'],available_before=refund['balance_before'],available_after=refund['balance_after'],locked_before=move['balance_before'],locked_after=move['balance_after'],payload_hash='a'*64,created_at='capture',trade_id=tid,event_role='BUY_CONSUME',reservation_before=r['remaining_collateral'],reservation_after=leg['remaining_collateral'],consumed_before=0,consumed_after=leg['consumed_collateral'])
    # A row-local-valid but incorrectly attributed / projected consume fails.
    sql='insert into order_collateral_events('+','.join(fields)+') values ('+','.join('?' for _ in fields)+')'
    for bad in (dict(fields,available_after=fields['available_after']+1),dict(fields,account_id=rest[1][1])):
        with pytest.raises(sqlite3.IntegrityError): c.execute(sql,tuple(bad.values()))
    c.rollback()


def _preview_from_transaction_for_b2a(c,maker,taker):
    from app.v2_three_mode_orders_v6 import _plan_normal_trade_snapshot_v6
    return _plan_normal_trade_snapshot_v6(c,maker_order_id=maker,taker_order_id=taker,generation_id='recon-g')


# First-fill balance/lifecycle capture remains deliberately non-committable.
from app.v2_three_mode_orders_v6 import stage_normal_trade_balances_v6


@pytest.mark.parametrize('maker_side,outcome,buy_q,sell_q,sell_price',[
    ('SELL','YES',3,2,5000),('BUY','NO',1,2,5000),('SELL','NO',2,2,6000),
])
def test_normal_balance_capture_rollback(normal_b1,monkeypatch,maker_side,outcome,buy_q,sell_q,sell_price):
    c,*rest=normal_b1
    monkeypatch.setattr('time.time_ns',lambda:1800000000000000000)
    maker,taker=_normal_pair(c,*rest,maker_side=maker_side,outcome=outcome,buy_q=buy_q,sell_q=sell_q,sell_price=sell_price)
    before=list(c.iterdump()); plan=_preview(c,maker,taker)
    reserve=[tuple(r) for r in c.execute('select * from market_reserves')]
    c.execute('BEGIN IMMEDIATE')
    result=stage_normal_trade_balances_v6(c,maker_order_id=maker,taker_order_id=taker,generation_id='recon-g')
    assert result['plan']==plan and result['status']=='staged_not_committable'
    op=result['operation_id']
    assert [tuple(r) for r in c.execute('select role,balance_before,delta,balance_after from v4_history_event where operation_id=? order by event_seq',(op,))]==[(m['role'],m['balance_before'],m['delta'],m['balance_after']) for m in plan['movements']]
    for m in plan['movements']:
        if m['asset_type']=='point':
            row=c.execute('select * from point_accounts where account_id=?',(m['account_id'],)).fetchone(); field=m['bucket']+'_micro'
        else:
            row=c.execute('select * from outcome_positions where account_id=? and market_id=? and outcome=?',(m['account_id'],m['market_id'],m['outcome'])).fetchone(); field=m['bucket']+'_shares'
        assert (row[field],row['version'])==(m['balance_after'],m['row_version']+1)
    for leg in plan['legs']:
        o=c.execute('select * from v2_orders where id=?',(leg['order_id'],)).fetchone()
        r=c.execute('select * from order_collateral_reservations where id=?',(leg['reservation_id'],)).fetchone()
        assert tuple(o[k] for k in ('status','filled_quantity','unfilled_quantity','fill_count','version','terminal_reason'))==tuple(leg[k] for k in ('order_status','filled_quantity','unfilled_quantity','fill_count','order_version','terminal_reason'))
        assert tuple(r[k] for k in ('status','remaining_collateral','consumed_collateral','released_collateral','version'))==tuple(leg[k] for k in ('reservation_status','remaining_collateral','consumed_collateral','released_collateral','reservation_version'))
    assert [tuple(r) for r in c.execute('select * from market_reserves')]==reserve
    for sql,args in [('delete from v6_normal_trade_pending',()),('delete from v4_history_context where operation_id=?',(op,)),('update v4_history_context set used=1 where operation_id=?',(op,)),('insert into v4_history_finalized values (?,?)',(op,'a'*64)),('update point_accounts set version=version+1',()),('update v2_orders set version=version+1',())]:
        with pytest.raises(sqlite3.IntegrityError): c.execute(sql,args)
    with pytest.raises(sqlite3.IntegrityError,match='FOREIGN KEY constraint failed'): c.commit()
    c.rollback(); assert list(c.iterdump())==before


from app.v2_three_mode_orders_v6 import execute_normal_trade_isolated_v6


def _execute_first(c,maker,taker):
    return execute_normal_trade_isolated_v6(c,maker_order_id=maker,taker_order_id=taker,generation_id='recon-g')


@pytest.mark.parametrize('maker_side,outcome,buy_q,sell_q,sell_price',[
    ('SELL','YES',3,2,5000),('BUY','NO',1,2,5000),('SELL','NO',2,2,6000),
])
def test_normal_first_trade_commit_replay(normal_b1,monkeypatch,maker_side,outcome,buy_q,sell_q,sell_price):
    from app.storage import connect
    from app.v2_three_mode_reconciliation_v6 import verify_v6_reconciliation
    c,*rest=normal_b1; monkeypatch.setattr('time.time_ns',lambda:1800000000000000000)
    maker,taker=_normal_pair(c,*rest,maker_side=maker_side,outcome=outcome,buy_q=buy_q,sell_q=sell_q,sell_price=sell_price)
    plan=_preview(c,maker,taker)
    prior={o['id']:dict(o) for o in c.execute('select * from v2_orders')}
    prior_manifests=[tuple(r) for r in c.execute('select * from v4_history_finalized order by operation_id')]
    reserve=[tuple(r) for r in c.execute('select * from market_reserves')]
    result=_execute_first(c,maker,taker)
    assert result['execution_key']==plan['execution_key'] and result['quantity']==plan['quantity'] and result['price_micro']==plan['price_micro']
    assert not c.in_transaction and [tuple(r) for r in c.execute('select * from market_reserves')]==reserve
    assert all(c.execute('select count(*) from '+t).fetchone()[0]==0 for t in ('v4_history_context','v6_normal_trade_pending','v6_history_step','v6_order_pending','v6_order_terminal_pending'))
    for m in plan['movements']:
        if m['asset_type']=='point': row=c.execute('select * from point_accounts where account_id=?',(m['account_id'],)).fetchone(); field=m['bucket']+'_micro'
        else: row=c.execute('select * from outcome_positions where account_id=? and market_id=? and outcome=?',(m['account_id'],m['market_id'],m['outcome'])).fetchone(); field=m['bucket']+'_shares'
        assert (row[field],row['version'])==(m['balance_after'],m['row_version']+1)
    assert all(c.execute('select manifest_sha256 from v4_history_finalized where operation_id=?',(op,)).fetchone()[0]==h for op,h in prior_manifests)
    path=c.execute('pragma database_list').fetchone()[2]; ro=connect(path)
    try:
        before=ro.total_changes,list(ro.iterdump())
        r=verify_v6_reconciliation(ro)
        assert r['supported_reconciliation_status']=='verified' and r['full_reconciliation_status']=='not_verified' and not r['violation_codes'],r
        assert r['scope']=='v6_static_first_normal_fill_evidence'
        assert _execute_first(ro,maker,taker)==result
        # Original admission responses remain immutable even after a fill.
        for oid,o in prior.items():
            key=ro.execute("select idempotency_key from order_collateral_events where reservation_id=? and event_type='reserve'",(o['reservation_id'],)).fetchone()[0]
            args={k:o[k] for k in ('participant_id','account_id','market_id','side','outcome','quantity','limit_price_micro','expires_at_us')}
            response=admit_order_isolated_v6(ro,**args,generation_id='recon-g',idempotency_key=key)
            assert response==dict(order_id=oid,reservation_id=o['reservation_id'],status='OPEN',filled_quantity=0,unfilled_quantity=o['quantity'],trade_ids=[])
        with pytest.raises(ValueError,match='^normal_pair_conflict$'): _execute_first(ro,taker,maker)
        assert (ro.total_changes,list(ro.iterdump()))==before and not ro.in_transaction
    finally: ro.close()


@pytest.mark.parametrize('phase',['balance','audit','post_verify'])
def test_normal_first_trade_writer_rollback(normal_b1,monkeypatch,phase):
    import app.storage as storage
    import app.v2_three_mode_reconciliation_v6 as recon
    c,*rest=normal_b1; monkeypatch.setattr('time.time_ns',lambda:1800000000000000000)
    maker,taker=_normal_pair(c,*rest); before=list(c.iterdump())
    if phase=='balance':
        def deny(action,arg1,arg2,db,trigger):
            return sqlite3.SQLITE_DENY if action==sqlite3.SQLITE_UPDATE and arg1=='outcome_positions' and trigger is None else sqlite3.SQLITE_OK
        c.set_authorizer(deny)
        with pytest.raises(sqlite3.DatabaseError): _execute_first(c,maker,taker)
        c.set_authorizer(None)
    elif phase=='audit':
        original=storage.insert_audit_event
        def fail(*a,**kw):
            original(*a,**kw)
            raise RuntimeError('injected audit failure')
        with monkeypatch.context() as patcher:
            patcher.setattr(storage,'insert_audit_event',fail)
            with pytest.raises(RuntimeError,match='injected audit failure'): _execute_first(c,maker,taker)
    else:
        original=recon._verify_snapshot
        def fail(conn,result,codes,*,evidence):
            original(conn,result,codes,evidence=evidence)
            if conn.execute('select 1 from v2_trades').fetchone(): codes.add('injected_post_verify')
        with monkeypatch.context() as patcher:
            patcher.setattr(recon,'_verify_snapshot',fail)
            with pytest.raises(ValueError,match='injected_post_verify'): _execute_first(c,maker,taker)
    assert not c.in_transaction and list(c.iterdump())==before
    assert recon.verify_v6_reconciliation(c)['supported_reconciliation_status']=='verified'
    assert _execute_first(c,maker,taker)['quantity']==2


@pytest.mark.parametrize('table,sql,code',[
    ('v4_history_finalized',"update v4_history_finalized set manifest_sha256='"+'a'*64+"' where operation_id like 'v6-normal-%'",'trade_evidence_invalid'),
    ('order_collateral_events',"update order_collateral_events set payload_hash='"+'b'*64+"' where event_type='consume'",'trade_evidence_invalid'),
    ('v2_trade_ledger_entries',"update v2_trade_ledger_entries set balance_before=balance_before+1,balance_after=balance_after+1 where role='BUY_REFUND'",'trade_evidence_invalid'),
    ('v2_market_counter_evidence',"update v2_market_counter_evidence set reserve_before_micro=0,reserve_after_micro=0,complete_sets_before=0,complete_sets_after=0 where source_type='v2_trade'",'trade_evidence_invalid'),
    ('outcome_positions',"update outcome_positions set version=version+1",'share_position_version_mismatch'),
    ('v2_fills',"update v2_fills set price_micro=price_micro+1",'trade_evidence_invalid'),
])
def test_normal_first_trade_tamper(normal_b1,monkeypatch,table,sql,code):
    from test_v2_three_mode_reconciliation_v6 import tamper
    from app.v2_three_mode_reconciliation_v6 import verify_v6_reconciliation
    c,*rest=normal_b1; monkeypatch.setattr('time.time_ns',lambda:1800000000000000000)
    maker,taker=_normal_pair(c,*rest); _execute_first(c,maker,taker)
    tamper(c,sql,tables=(table,)); before=c.total_changes,list(c.iterdump())
    r=verify_v6_reconciliation(c)
    assert r['supported_reconciliation_status']=='failed' and code in r['violation_codes'],r
    with pytest.raises(ValueError,match='reconciliation_invalid'): _execute_first(c,maker,taker)
    assert not c.in_transaction and (c.total_changes,list(c.iterdump()))==before


def test_normal_first_trade_after_mixed_operations(normal_b1,monkeypatch):
    from app.v2_three_mode_buy_v6 import reserve_buy_collateral_v6,release_buy_collateral_v6
    from app.v2_three_mode_reconciliation_v6 import verify_v6_reconciliation
    c,people,accounts,markets=normal_b1; monkeypatch.setattr('time.time_ns',lambda:1800000000000000000)
    maker,taker=_normal_pair(c,people,accounts,markets)
    a=dict(participant_id=people[0],account_id=accounts[0],market_id=markets[1],generation_id='recon-g')
    v1=reserve_buy_collateral_v6(c,**a,outcome='NO',quantity=1,limit_price_micro=1000,idempotency_key='normal-v1')
    _execute_first(c,maker,taker)
    release_buy_collateral_v6(c,reservation_id=v1['reservation_id'],reason='cancelled',idempotency_key='normal-v1-release',participant_id=people[0])
    split_complete_sets_v6(c,**a,quantity=1,idempotency_key='normal-post-split')
    response=admit_order_isolated_v6(c,**a,side='BUY',outcome='NO',quantity=1,limit_price_micro=1000,idempotency_key='normal-post-order')
    terminate_order_isolated_v6(c,order_id=response['order_id'],generation_id='recon-g',reason='cancelled',participant_id=people[0],idempotency_key='normal-post-cancel')
    r=verify_v6_reconciliation(c); assert r['supported_reconciliation_status']=='verified',r
    with pytest.raises(ValueError,match='order_not_open'): terminate_order_isolated_v6(c,order_id=taker,generation_id='recon-g',reason='cancelled',participant_id=people[0],idempotency_key='partial-not-supported')


def test_normal_first_trade_concurrent_replay(normal_b1,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app.storage import connect
    from app.v2_three_mode_reconciliation_v6 import verify_v6_reconciliation
    c,*rest=normal_b1; monkeypatch.setattr('time.time_ns',lambda:1800000000000000000)
    maker,taker=_normal_pair(c,*rest); path=c.execute('pragma database_list').fetchone()[2]; barrier=Barrier(2)
    def task():
        db=connect(path)
        try:
            # WSL may run slow under load; serialize under BEGIN IMMEDIATE.
            db.execute('pragma busy_timeout=60000'); barrier.wait(timeout=20)
            return _execute_first(db,maker,taker)
        finally: db.close()
    with ThreadPoolExecutor(max_workers=2) as ex:
        futures=[ex.submit(task) for _ in range(2)]; a,b=[f.result(timeout=120) for f in futures]
    assert a==b and c.execute('select count(*) from v2_trades').fetchone()[0]==1
    assert verify_v6_reconciliation(c)['supported_reconciliation_status']=='verified'


# B3a: pure historical reconstruction, not a multi-fill writer.
from app.v2_three_mode_orders_v6 import _normal_fill_snapshots, _normal_time


def _snapshot_fixture(side='BUY', quantity=10):
    o,r=active(side=side)
    identity=dict(engine_key='engine',account_id='account',participant_id='person',market_id='market',outcome='YES')
    unit=6000 if side=='BUY' else 1
    o.update(identity,id=11,reservation_id=21,quantity=quantity,unfilled_quantity=quantity,created_at_us=10,updated_at_us=10,expires_at_us=100)
    r.update(identity,id=21,quantity=quantity,collateral_amount=quantity*unit,remaining_collateral=quantity*unit,created_at=_normal_time(10),updated_at=_normal_time(10))
    return o,r


def _historical_fill(side='BUY', tid=1, quantity=2, us=20, price=None):
    return dict(trade_id=tid,order_id=11,side=side,outcome='YES',quantity=quantity,created_at_us=us,price_micro=price if price is not None else (5000 if side=='BUY' else 7000))


@pytest.mark.parametrize('side,unit', [('BUY',6000),('SELL',1)])
def test_b3a_historical_prefix_and_later_state(side,unit):
    o,r=_snapshot_fixture(side)
    fills=[_historical_fill(side,1,2,20),_historical_fill(side,2,3,20),_historical_fill(side,3,5,30)]
    first=_normal_fill_snapshots(o,r,fills[:1])[0]
    snapshots=_normal_fill_snapshots(o,r,fills)
    assert snapshots[0]==first
    assert [x['order_after']['filled_quantity'] for x in snapshots]==[2,5,10]
    assert [x['order_after']['fill_count'] for x in snapshots]==[1,2,3]
    assert [x['reservation_after']['remaining_collateral'] for x in snapshots]==[8*unit,5*unit,0]
    assert [x['reservation_after']['consumed_collateral'] for x in snapshots]==[2*unit,5*unit,10*unit]
    assert [x['order_after']['status'] for x in snapshots]==['PARTIALLY_FILLED','PARTIALLY_FILLED','FILLED']
    assert snapshots[-1]['reservation_after']['status']=='consumed'
    for a,b in zip(snapshots,snapshots[1:]):
        assert a['order_after']==b['order_before'] and a['reservation_after']==b['reservation_before']
    # Reconstruct the original prefix from later live rows without rewriting them.
    later_o,later_r=snapshots[-1]['order_after'],snapshots[-1]['reservation_after']
    assert _normal_fill_snapshots(later_o,later_r,fills[:1])[0]==first
    assert o['status']=='OPEN' and r['remaining_collateral']==10*unit
    assert later_o['status']=='FILLED' and later_r['remaining_collateral']==0
    snapshots[1]['order_before']['status']='changed'
    assert snapshots[0]['order_after']['status']=='PARTIALLY_FILLED'


@pytest.mark.parametrize('bad', [dict(trade_id=1),dict(order_id=12),dict(side='SELL'),dict(outcome='NO'),dict(created_at_us=19),dict(created_at_us=100),dict(quantity=9),dict(price_micro=6001)])
def test_b3a_historical_invalid_fill(bad):
    o,r=_snapshot_fixture()
    with pytest.raises(ValueError):
        _normal_fill_snapshots(o,r,[_historical_fill(),_historical_fill(tid=2,us=21)|bad])


def test_b3a_historical_fill_cap():
    o,r=_snapshot_fixture(quantity=1001)
    fills=[_historical_fill(tid=i+1,quantity=1) for i in range(1001)]
    prefix=_normal_fill_snapshots(o,r,fills[:1000])
    assert prefix[-1]['projection']['fill_limit_terminalization_required']
    assert prefix[-1]['reservation_after']['remaining_collateral']==6000
    with pytest.raises(ValueError):
        _normal_fill_snapshots(o,r,fills)
    o,r=_snapshot_fixture(quantity=1000)
    last=_normal_fill_snapshots(o,r,fills[:1000])[-1]
    assert last['order_after']['status']=='FILLED'
    assert not last['projection']['fill_limit_terminalization_required']


def _multi_orders(c, people, accounts, markets, specs):
    """Admit identified orders at the same fixture time in priority order."""
    owners = {side: dict(participant_id=people[i], account_id=accounts[i],
                         generation_id='recon-g', market_id=markets[0])
              for i, side in enumerate(('BUY', 'SELL'))}
    split_complete_sets_v6(c, **owners['SELL'], quantity=sum(q for side,q,_ in specs if side=='SELL'),
                           idempotency_key='multi-split')
    args = [dict(**owners[side], side=side, quantity=q, limit_price_micro=price,
                 outcome='YES', idempotency_key=f'multi-{i}') for i,(side,q,price) in enumerate(specs)]
    return args, [admit_order_isolated_v6(c, **a) for a in args]


def test_normal_multiple_historical_replay(normal_b1):
    from app.v2_three_mode_reconciliation_v6 import verify_v6_reconciliation
    c,*rest = normal_b1
    args, admissions = _multi_orders(c, *rest, [('SELL',1,4000),('SELL',1,5000),
                                                ('BUY',3,6000),('SELL',1,6000)])
    a,b,buyer,d = [r['order_id'] for r in admissions]
    pairs = [(a,buyer),(b,buyer),(buyer,d)]
    manifests = dict(c.execute('select * from v4_history_finalized'))
    history = list(c.execute('select * from v4_history_event order by event_seq'))
    results = []
    for maker,taker in pairs:
        results.append(_execute_first(c, maker, taker))
        current = dict(c.execute('select * from v4_history_finalized'))
        assert all(current[k] == v for k,v in manifests.items())
        manifests = current
        events = list(c.execute('select * from v4_history_event order by event_seq'))
        assert events[:-5] == history
        history = events
    assert [r['execution_key'] for r in results] == [f'v2:{buyer}:1',f'v2:{buyer}:2',f'v2:{d}:1']
    assert [r['orders'][0]['filled_quantity'] for r in results] == [1,2,3]
    assert [r[0] for r in c.execute("select delta from v2_trade_ledger_entries where role='BUY_REFUND' order by trade_id")] == [2000,1000,0]
    assert tuple(c.execute("select o.fill_count,o.version,o.filled_quantity,r.version,r.consumed_collateral,r.remaining_collateral from v2_orders o join order_collateral_reservations r on r.id=o.reservation_id where o.id=?", (buyer,)).fetchone()) == (3,3,3,3,18000,0)
    before = c.total_changes, list(c.iterdump())
    assert [_execute_first(c,*pair) for pair in pairs] == results
    assert [admit_order_isolated_v6(c, **a) for a in args] == admissions
    report = verify_v6_reconciliation(c)
    assert report['scope']=='v6_static_multiple_normal_fill_evidence' and report['supported_reconciliation_status']=='verified',report
    assert (c.total_changes,list(c.iterdump())) == before


def test_normal_multiple_pending_rollback_and_sell_continuation(normal_b1,monkeypatch):
    import app.storage as storage
    from app.v2_three_mode_reconciliation_v6 import verify_v6_reconciliation
    c,*rest = normal_b1
    _, admissions = _multi_orders(c,*rest,[('BUY',1,5000),('SELL',2,5000),('BUY',1,6000)])
    a,s,b = [r['order_id'] for r in admissions]
    original = _execute_first(c,a,s)
    before = list(c.iterdump())
    c.execute('BEGIN IMMEDIATE')
    _stage_normal(c,s,b)
    for sql in ("delete from v6_normal_trade_pending",
                "insert into v4_history_context(operation_id,guard,market_id) values ('v6-normal-1',1,'recon-m1')",
                "insert or replace into v4_history_finalized select * from v4_history_finalized where operation_id='v6-normal-1'",
                "insert or replace into v2_trades select * from v2_trades where id=1"):
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(sql)
    with pytest.raises(sqlite3.IntegrityError):
        c.commit()
    c.rollback()
    assert list(c.iterdump()) == before
    write_audit = storage.insert_audit_event
    def fail(*args,**kwargs):
        write_audit(*args,**kwargs)
        raise RuntimeError('second trade audit failure')
    with monkeypatch.context() as patcher:
        patcher.setattr(storage,'insert_audit_event',fail)
        with pytest.raises(RuntimeError,match='second trade audit failure'):
            _execute_first(c,s,b)
    assert not c.in_transaction and list(c.iterdump()) == before
    assert _execute_first(c,s,b)['orders'][1]['status'] == 'FILLED'
    assert _execute_first(c,a,s) == original
    assert verify_v6_reconciliation(c)['supported_reconciliation_status'] == 'verified'


def test_normal_multiple_competing_remainder(normal_b1):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app.storage import connect
    from app.v2_three_mode_reconciliation_v6 import verify_v6_reconciliation
    c,*rest = normal_b1
    _,admissions = _multi_orders(c,*rest,[('SELL',2,4000),('BUY',1,5000),('BUY',1,5000),('BUY',1,5000)])
    seller,first,a,b = [r['order_id'] for r in admissions]
    original = _execute_first(c,seller,first)
    path = c.execute('pragma database_list').fetchone()[2]
    gate = Barrier(2)
    def race(taker):
        db = connect(path)
        try:
            db.execute('pragma busy_timeout=60000')
            gate.wait(timeout=30)
            try:
                return _execute_first(db,seller,taker)['quantity']
            except ValueError as exc:
                assert str(exc)=='order_not_open'
                return 0
        finally:
            db.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(race,(a,b))) == 1
    assert c.execute('select count(*) from v2_trades').fetchone()[0]==2
    assert _execute_first(c,seller,first)==original
    assert verify_v6_reconciliation(c)['supported_reconciliation_status']=='verified'


def _capture_one_share_fixture(c, buyer_id, seller_id):
    """Build a one-share historical fixture through the real capture triggers.

    This fixed-price fixture has a BUY maker and SELL taker at one micro-point.
    The caller verifies the entire accumulated prefix before its only COMMIT.
    """
    from app.collateral_ledger import _payload_hash
    from app.storage import insert_audit_event
    from app.v2_three_mode_orders_v6 import _normal_trade_evidence
    buyer,seller = [c.execute('select * from v2_orders where id=?',(oid,)).fetchone()
                    for oid in (buyer_id,seller_id)]
    market,engine = buyer['market_id'],buyer['engine_key']
    us = buyer['created_at_us']
    now = _normal_time(us)
    c.execute("insert into v6_normal_trade_pending values(1,1,'recon-g',?,?,?,?)",
              (buyer_id,seller_id,us,now))
    key = f'v2:{seller_id}:1'
    tid = c.execute("""insert into v2_trades(engine_key,market_id,match_type,maker_order_id,
        taker_order_id,quantity,execution_key,taker_fill_ordinal,created_at_us)
        values(?,?,'NORMAL',?,?,1,?,1,?)""",(engine,market,buyer_id,seller_id,key,us)).lastrowid
    op = f'v6-normal-{tid}'
    after_orders = []
    reservations = []
    for o in (buyer,seller):
        c.execute("""insert into v2_fills(trade_id,order_id,side,outcome,quantity,price_micro,created_at_us)
            values(?,?,?,'YES',1,1,?)""",(tid,o['id'],o['side'],us))
        r = c.execute('select * from order_collateral_reservations where id=?',(o['reservation_id'],)).fetchone()
        state = calculate_consumption(o,r,1,1)
        assert not state['fill_limit_terminalization_required']
        reservations.append((r,state))
        after_orders.append(dict(order_id=o['id'], status=state['order_status'],
                                 filled_quantity=state['filled_quantity'], unfilled_quantity=state['unfilled_quantity']))
    point = [c.execute('select * from point_accounts where account_id=?',(o['account_id'],)).fetchone()
             for o in (buyer,seller)]
    share = [c.execute("select * from outcome_positions where account_id=? and market_id=? and outcome='YES'",
                       (o['account_id'],market)).fetchone() for o in (buyer,seller)]
    for role, asset, bucket, row, delta in (
            ('BUY_LOCKED','point','locked',point[0],-1), ('BUY_REFUND','point','available',point[0],0),
            ('SELL_PROCEEDS','point','available',point[1],1), ('SELL_SHARES','share','locked',share[1],-1),
            ('BUY_SHARES','share','available',share[0],1)):
        before = row[bucket + ('_micro' if asset=='point' else '_shares')]
        c.execute("""insert into v2_trade_ledger_entries(trade_id,account_id,market_id,outcome,role,
            asset_type,bucket,delta,balance_before,balance_after,created_at_us)
            values(?,?,?,'YES',?,?,?,?,?,?,?)""",(tid,row['account_id'],market,role,asset,bucket,delta,before,before+delta,us))
    for (r,state),row in zip(reservations,(point[0],share[1]),strict=True):
        suffix = '_micro' if r['side']=='BUY' else '_shares'
        available,locked = row['available'+suffix],row['locked'+suffix]
        fields = dict(engine_key=engine,reservation_id=r['id'],trade_id=tid,event_role=r['side']+'_CONSUME',
                      asset_type=r['collateral_type'],asset_amount=1,reservation_before=r['remaining_collateral'],
                      reservation_after=state['remaining_collateral'],consumed_before=r['consumed_collateral'],
                      consumed_after=state['consumed_collateral'])
        event = dict(fields,account_id=r['account_id'],event_type='consume',available_before=available,
                     available_after=available,locked_before=locked,locked_after=locked-1,
                     created_at=now,payload_hash=_payload_hash(dict(version='v2_consume_v1',**fields)))
        c.execute(f"insert into order_collateral_events({','.join(event)}) values({','.join('?' for _ in event)})",
                  tuple(event.values()))
    c.execute("""insert into v2_market_counter_evidence(source_type,source_id,trade_id,market_id,mode,quantity,
        reserve_before_micro,reserve_after_micro,complete_sets_before,complete_sets_after)
        select 'v2_trade',?,?,market_id,'NORMAL',1,reserve_micro,reserve_micro,net_complete_sets,net_complete_sets
        from market_reserves where market_id=?""",(tid,tid,market))
    c.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values(?,'recon-g','v2_trade',?)",
              (op,str(tid)))
    c.execute("insert into v4_history_context(operation_id,guard,market_id) values(?,1,?)",(op,market))
    for table,field,row,delta in (
            ('point_accounts','locked_micro',point[0],-1),('point_accounts','available_micro',point[1],1),
            ('outcome_positions','locked_shares',share[1],-1),('outcome_positions','available_shares',share[0],1)):
        where = 'account_id=?'
        args = [delta,now,row['account_id']]
        if table=='outcome_positions':
            where += " and market_id=? and outcome='YES'"
            args.append(market)
        assert c.execute(f'update {table} set {field}={field}+?,version=version+1,updated_at=? where {where}',args).rowcount==1
    for (r,state),o in zip(reservations,(buyer,seller),strict=True):
        c.execute("""update order_collateral_reservations set status=?,version=version+1,remaining_collateral=?,
            consumed_collateral=?,updated_at=?,consumed_at=? where id=?""",
            (state['reservation_status'],state['remaining_collateral'],state['consumed_collateral'],now,
             now if state['reservation_status']=='consumed' else None,r['id']))
        c.execute("""update v2_orders set status=?,version=version+1,filled_quantity=?,unfilled_quantity=?,
            fill_count=fill_count+1,terminal_reason=?,updated_at_us=? where id=?""",
            (state['order_status'],state['filled_quantity'],state['unfilled_quantity'],state['terminal_reason'],us,o['id']))
    response = dict(trade_id=tid,execution_key=key,quantity=1,price_micro=1,orders=after_orders)
    insert_audit_event(c,event_type='v2_normal_trade_executed',user_id='sys:normal',reference_type='v2_trade',
                       reference_id=tid,after=response)
    oid,digest,checked = _normal_trade_evidence(c,tid,'recon-g',finalized=False)
    assert oid==op and checked==response
    c.execute('insert into v4_history_finalized values(?,?)',(op,digest))
    c.execute('delete from v4_history_context where operation_id=?',(op,))
    c.execute('delete from v6_normal_trade_pending where singleton=1')


def test_normal_fill_limit_database(tmp_path,order_clock):
    from app.v2_three_mode_reconciliation_v6 import _verify_snapshot,verify_v6_reconciliation
    c,*rest = seed_checkpoint(tmp_path/'boundary.sqlite',allocation=10020000)
    try:
        _, admissions = _multi_orders(c,*rest,[('BUY',1001,1)] + [('SELL',1,1)]*1000 + [('SELL',2,1)])
        buyer,*sellers = [a['order_id'] for a in admissions]
        assert c.execute('pragma foreign_keys').fetchone()[0]==1
        c.execute('BEGIN IMMEDIATE')
        codes = set()
        _verify_snapshot(c,{},codes,evidence=True)
        assert not codes,codes
        for seller in sellers[:999]:
            _capture_one_share_fixture(c,buyer,seller)
        _verify_snapshot(c,{},codes,evidence=True)
        assert not codes,codes
        c.commit()
        assert c.execute('select fill_count from v2_orders where id=?',(buyer,)).fetchone()[0]==999
        before = list(c.iterdump())
        with pytest.raises(ValueError,match='fill_limit_terminalization_required'):
            _execute_first(c,buyer,sellers[999])
        c.execute('BEGIN IMMEDIATE')
        with pytest.raises(sqlite3.IntegrityError,match='normal pending invalid'):
            c.execute("insert into v6_normal_trade_pending values(1,1,'recon-g',?,?,?,?)",
                      (buyer,sellers[999],1800000000000000,_normal_time(1800000000000000)))
        c.rollback()
        assert list(c.iterdump())==before
        last = _execute_first(c,buyer,sellers[1000])
        assert last['orders'][0]==dict(order_id=buyer,status='FILLED',filled_quantity=1001,unfilled_quantity=0)
        assert tuple(c.execute("""select o.fill_count,o.version,r.version,r.remaining_collateral,r.consumed_collateral
            from v2_orders o join order_collateral_reservations r on r.id=o.reservation_id where o.id=?""",
            (buyer,)).fetchone())==(1000,1000,1000,0,1001)
        assert verify_v6_reconciliation(c)['supported_reconciliation_status']=='verified'
    finally:
        c.close()
