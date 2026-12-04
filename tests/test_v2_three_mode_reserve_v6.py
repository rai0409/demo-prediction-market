"""Isolated trusted SELL reserve writer checks."""
import sqlite3
import pytest
from app.v2_three_mode_reserve_v6 import reserve_sell_collateral_v6
from app.v2_three_mode_schema_v6 import TRIGGERS, validate_v6_schema
from app.storage import insert_audit_event
from test_v2_three_mode_schema_v6 import db, _sell_checkpoint


def setup(db, outcome='YES'):
    _sell_checkpoint(db)
    db.execute('DROP TRIGGER v4_draft_market_reserves_no_insert')
    db.execute("insert into market_reserves(market_id,updated_at) values ('m','x')")
    db.execute(TRIGGERS['v4_draft_market_reserves_no_insert'])
    insert_audit_event(db,event_type='fixture_checkpoint',note='isolated test')
    db.commit()
    if outcome=='NO':
        db.execute('DROP TRIGGER v4_draft_outcome_positions_no_insert')
        db.execute("insert into outcome_positions values ('a','m','NO',2,0,0,'x')")
        db.execute(TRIGGERS['v4_draft_outcome_positions_no_insert'])
        for bid,kind,value in [(3,'SHARE_AVAILABLE',2),(4,'SHARE_LOCKED',0)]:
            db.execute("insert into v4_history_bucket(bucket_id,generation_id,kind,account_id,market_id,outcome,opening_value,origin) values (?,'g',?,'a','m','NO',?,'checkpoint')",(bid,kind,value))
        db.commit()


def call(db,**kw):
    args=dict(participant_id='p',account_id='a',market_id='m',outcome='YES',generation_id='g',quantity=1,limit_price_micro=5000,idempotency_key='one',request_id='r1')
    args.update(kw)
    return reserve_sell_collateral_v6(db,**args)


@pytest.mark.parametrize('outcome',['YES','NO'])
def test_writer_commit_replay_and_reopen(db,outcome):
    setup(db,outcome); a=call(db,outcome=outcome); assert not a['idempotent_replay']
    assert call(db,outcome=outcome)['idempotent_replay']
    b=call(db,outcome=outcome,idempotency_key='two',request_id='r2'); assert not b['idempotent_replay']
    assert call(db,outcome=outcome)['idempotent_replay']
    assert tuple(db.execute('select available_shares,locked_shares from outcome_positions where account_id=? and market_id=? and outcome=?',('a','m',outcome)).fetchone())==(0,2)
    assert db.execute('select count(*) from v4_history_event').fetchone()[0]==4
    assert db.execute('select count(*) from v4_history_context').fetchone()[0]==0
    path=db.execute('pragma database_list').fetchone()[2]
    other=sqlite3.connect(path); other.row_factory=sqlite3.Row; other.execute('pragma foreign_keys=on'); validate_v6_schema(other)
    assert other.execute('select count(*) from v4_history_finalized').fetchone()[0]==2
    other.close()


@pytest.mark.parametrize('kwargs,code',[
    ({'participant_id':'q'},'account_owner_conflict'),({'generation_id':'missing'},'generation_invalid'),
    ({'quantity':3},'insufficient_shares'),({'outcome':'NO'},'history_bucket_invalid'),
])
def test_writer_rejects_invalid(db,kwargs,code):
    setup(db)
    with pytest.raises(ValueError,match=code): call(db,**kwargs)
    assert not db.in_transaction and db.execute('select count(*) from order_collateral_events').fetchone()[0]==0


def test_writer_replay_conflict(db):
    setup(db); call(db)
    with pytest.raises(ValueError,match='idempotency_conflict'): call(db,quantity=2)
    assert db.execute('select count(*) from v4_history_event').fetchone()[0]==2


def test_writer_frozen_market(db):
    setup(db); db.execute("update collateral_markets set status='frozen' where market_id='m'"); db.commit()
    with pytest.raises(ValueError,match='market_not_open'): call(db)


def test_writer_rejects_active_transaction(db):
    setup(db); db.execute('BEGIN')
    with pytest.raises(ValueError,match='connection_invalid'): call(db)
    db.rollback()


def test_writer_broken_audit_rejected(db):
    setup(db)
    db.execute("update demo_audit_events set note='changed' where event_type='fixture_checkpoint'"); db.commit()
    with pytest.raises(ValueError,match='audit_invalid'): call(db)
    assert db.execute('select count(*) from order_collateral_events').fetchone()[0]==0


def test_writer_ledger_failure_rolls_back(db,monkeypatch):
    import app.v2_three_mode_reserve_v6 as writer
    setup(db)
    monkeypatch.setattr(writer,'_write_order_event',lambda *args,**kwargs: None)
    with pytest.raises(ValueError,match='ledger_invalid'): call(db)
    assert db.execute('select count(*) from order_collateral_events').fetchone()[0]==0
    assert tuple(db.execute("select available_shares,locked_shares from outcome_positions where account_id='a'").fetchone())==(2,0)
    assert db.execute('select count(*) from v4_history_event').fetchone()[0]==0


def test_writer_commit_exception_rolls_back(db):
    class CommitFailure:
        def __init__(self,inner): self.inner=inner
        def __getattr__(self,name): return getattr(self.inner,name)
        def commit(self): raise sqlite3.OperationalError('injected commit failure')
    setup(db)
    with pytest.raises(sqlite3.OperationalError,match='injected commit failure'): call(CommitFailure(db))
    assert not db.in_transaction
    assert db.execute('select count(*) from order_collateral_events').fetchone()[0]==0
    assert tuple(db.execute("select available_shares,locked_shares from outcome_positions where account_id='a'").fetchone())==(2,0)


def test_writer_generation_replay_conflict(db):
    setup(db); call(db)
    db.execute("insert into v4_history_generation values ('other',1,0,?,0,NULL,1)",('b'*64,)); db.commit()
    with pytest.raises(ValueError,match='history_invalid'): call(db,generation_id='other')


@pytest.mark.parametrize('kind', ['payload','ledger','history'])
def test_writer_replay_rejects_tampered_evidence(db,kind):
    setup(db); call(db)
    if kind=='payload':
        names=['v2_event_immutable','v4_final_order_source_no_update']
        sql="update order_collateral_events set payload_hash='bad' where id=1"
    elif kind=='ledger':
        names=['v4_final_order_ledger_no_update']
        sql="update order_collateral_ledger_entries set request_id='wrong' where event_id=1 and balance_bucket='available'"
    else:
        names=['v4_history_event_no_update']
        sql="update v4_history_event set balance_before=3,delta=-2 where role='ORDER_AVAILABLE'"
    for name in names: db.execute('drop trigger '+name)
    db.execute(sql)
    for name in names: db.execute(TRIGGERS[name])
    db.commit()
    with pytest.raises(ValueError,match='idempotency_conflict|ledger_invalid|history_invalid'): call(db)
    assert db.execute('select count(*) from order_collateral_events').fetchone()[0]==1


def test_step_cannot_be_forged_or_finalized_without_evidence(db):
    from test_v2_three_mode_schema_v6 import _begin_sell
    setup(db); _begin_sell(db)
    with pytest.raises(sqlite3.IntegrityError,match='v6 step consumption unavailable'):
        db.execute("update v6_history_step set used=1 where operation_id='op'")
    with pytest.raises(sqlite3.IntegrityError,match='v6 step source invalid'):
        db.execute("insert or replace into v6_history_step(operation_id,step_number,guard,step_kind,account_id,market_id,outcome,used) values ('op',1,1,'SELL_SHARE_PAIR','a','m','YES',1)")
    with pytest.raises(sqlite3.IntegrityError,match='v6 step context immutable'):
        db.execute("update v4_history_context set used=1 where operation_id='op'")
    with pytest.raises(sqlite3.IntegrityError,match='v6 step context immutable'):
        db.execute("insert or replace into v4_history_context(operation_id,guard,source_id,account_id,market_id,reservation_id,used) values ('op',1,1,'a','m',1,1)")
    with pytest.raises(sqlite3.IntegrityError,match='v6 operation unavailable'):
        db.execute("insert into v4_history_finalized values ('op',?)",('a'*64,))
    db.rollback()


def test_duplicate_finalization_rejected(db):
    setup(db); call(db)
    operation=db.execute('select operation_id from v4_history_finalized').fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError): db.execute('insert into v4_history_finalized values (?,?)',(operation,'a'*64))
    db.rollback()


def test_captured_step_cannot_be_deleted_or_finalized_without_ledger_and_audit(db):
    from test_v2_three_mode_schema_v6 import _begin_sell
    setup(db); _begin_sell(db)
    db.execute("update outcome_positions set available_shares=0,locked_shares=2,version=version+1 where account_id='a' and market_id='m' and outcome='YES'")
    db.execute("update v6_history_step set used=1 where operation_id='op'")
    with pytest.raises(sqlite3.IntegrityError,match='v6 step removal unavailable'):
        db.execute("delete from v6_history_step where operation_id='op'")
    db.execute("update v4_history_context set used=1 where operation_id='op'")
    with pytest.raises(sqlite3.IntegrityError,match='v6 operation unavailable'):
        db.execute("insert into v4_history_finalized values ('op',?)",('a'*64,))
    with pytest.raises(sqlite3.IntegrityError,match='FOREIGN KEY constraint failed'): db.commit()
    db.rollback()


def _manifest_inputs(db):
    event = db.execute('select * from order_collateral_events where event_type=\'reserve\'').fetchone()
    reservation = db.execute('select * from order_collateral_reservations where id=?',(event['reservation_id'],)).fetchone()
    operation = db.execute('select operation_id from v4_history_operation where collateral_id=?',(event['id'],)).fetchone()[0]
    history = db.execute('select event_seq,generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after from v4_history_event where operation_id=? order by event_seq',(operation,)).fetchall()
    return event, reservation, operation, history


@pytest.mark.parametrize('reason',['cancelled','rejected'])
def test_historical_manifest_stable(db,reason):
    from app.v2_three_mode_reserve_v6 import _manifest
    setup(db); call(db)
    event, row, operation, history = _manifest_inputs(db)
    original = _manifest(event,row,operation,history)
    released = dict(row); released.update(status='released',release_reason=reason,version=1,updated_at='later',released_at='later',remaining_collateral=0,released_collateral=row['collateral_amount'])
    assert _manifest(event,released,operation,history)==original
    changed = dict(released); changed['market_id']='different'
    assert _manifest(event,changed,operation,history)!=original
    changed = dict(event); changed['created_at']='different'
    with pytest.raises(ValueError,match='source_invalid'): _manifest(changed,released,operation,history)


def test_original_manifest_compatibility():
    import json
    from app.v2_three_mode_reserve_v6 import _manifest
    vector = json.loads('{"event":{"account_id":"a","asset_amount":1,"asset_type":"share","available_after":1,"available_before":2,"consumed_after":null,"consumed_before":null,"created_at":"2026-11-24T13:50:41.065761+00:00","engine_key":"collateralized_clob_v2","event_role":null,"event_type":"reserve","id":1,"idempotency_key":"one","locked_after":1,"locked_before":0,"payload_hash":"b900f2ccc5751dd5c8bc2d86a387bd8a38bd70f2b3932b55154814ca8b0949bc","release_reason":null,"request_id":"r1","reservation_after":null,"reservation_before":null,"reservation_id":1,"trade_id":null},"expected_sha256":"23619a6504bdc59f0879b98f55fec249dcb814c92ff9986794e8983f585725df","history":[{"balance_after":1,"balance_before":2,"bucket_id":1,"delta":-1,"event_seq":1,"generation_id":"g","operation_id":"b0d9408f752f4ee9adc5ad5474478b1b","role":"ORDER_AVAILABLE"},{"balance_after":1,"balance_before":0,"bucket_id":2,"delta":1,"event_seq":2,"generation_id":"g","operation_id":"b0d9408f752f4ee9adc5ad5474478b1b","role":"ORDER_LOCKED"}],"operation":"b0d9408f752f4ee9adc5ad5474478b1b","reservation":{"account_id":"a","collateral_amount":1,"collateral_type":"share","consumed_at":null,"consumed_collateral":0,"contract_version":1,"created_at":"2026-11-24T13:50:41.065761+00:00","engine_key":"collateralized_clob_v2","id":1,"limit_price_micro":5000,"market_id":"m","outcome":"YES","participant_id":"p","quantity":1,"release_reason":null,"released_at":null,"released_collateral":0,"remaining_collateral":1,"side":"SELL","status":"reserved","updated_at":"2026-11-24T13:50:41.065761+00:00","version":0}}')
    assert _manifest(vector['event'], vector['reservation'], vector['operation'], vector['history']) == vector['expected_sha256']


def _state(db):
    tables=('order_collateral_reservations','outcome_positions','order_collateral_events','order_collateral_ledger_entries','v4_history_operation','v4_history_event','v4_history_finalized','demo_audit_events')
    return {t:[tuple(r) for r in db.execute('select * from '+t)] for t in tables}


@pytest.mark.parametrize('action',['cancelled','rejected','delete','insert_replace','update_replace','id'])
def test_final_reservation_guard(db,action):
    setup(db); call(db); db.execute('pragma recursive_triggers=off')
    if action=='update_replace':
        db.execute("insert into order_collateral_reservations select 2,engine_key,account_id,participant_id,market_id,side,outcome,quantity,limit_price_micro,collateral_type,collateral_amount,status,release_reason,version,created_at,updated_at,released_at,contract_version,remaining_collateral,consumed_collateral,released_collateral,consumed_at from order_collateral_reservations where id=1")
        db.commit()
    before=_state(db)
    if action in ('cancelled','rejected'):
        sql="update order_collateral_reservations set status='released',release_reason=?,remaining_collateral=0,released_collateral=collateral_amount,version=version+1,updated_at='later',released_at='later' where id=1"; args=(action,)
    elif action=='delete': sql='delete from order_collateral_reservations where id=1'; args=()
    elif action=='insert_replace': sql='insert or replace into order_collateral_reservations select * from order_collateral_reservations where id=1'; args=()
    elif action=='update_replace': sql='update or replace order_collateral_reservations set id=1 where id=2'; args=()
    else: sql='update order_collateral_reservations set id=3 where id=1'; args=()
    with pytest.raises(sqlite3.IntegrityError,match='v6 finalized sell reservation immutable'): db.execute(sql,args)
    db.rollback(); assert _state(db)==before


@pytest.mark.parametrize('reason',['cancelled','rejected'])
def test_replay_rejects_corrupt_lifecycle(db,reason):
    setup(db); call(db)
    db.execute('drop trigger v6_final_sell_reservation_no_update')
    db.execute("update order_collateral_reservations set status='released',release_reason=?,remaining_collateral=0,released_collateral=collateral_amount,version=1,updated_at='later',released_at='later' where id=1",(reason,))
    db.execute(TRIGGERS['v6_final_sell_reservation_no_update']); db.commit()
    with pytest.raises(ValueError,match='reservation_lifecycle_invalid'): call(db)
