"""Version-five schema tests. SQL here is isolated fixture setup, not a writer."""
import sqlite3
import pytest

from app.storage import connect, init_db, insert_audit_event, verify_audit_chain
from app.collateral_ledger import _payload_hash
from app.v2_three_mode_schema_v4 import capture_buy_reservation, validate_v4_schema, point_order_payload_matches
from app.v2_clob_schema import validate_v2_schema
from app.v2_three_mode_schema_v5 import TABLES, INDEXES, TRIGGERS, validate_v5_schema


@pytest.fixture
def db(tmp_path):
    c=connect(str(tmp_path/'v5.sqlite'))
    init_db(c)
    c.execute("insert into point_accounts(account_id,engine_key,owner_type,owner_id,available_micro,locked_micro,created_at,updated_at) values ('a','collateralized_clob_v2','participant','p',10000,0,'x','x')")
    c.execute("insert into point_accounts(account_id,engine_key,owner_type,owner_id,available_micro,locked_micro,created_at,updated_at) values ('b','collateralized_clob_v2','participant','q',10000,0,'x','x')")
    c.execute("insert into collateral_markets(market_id,engine_key,status,point_scale,created_at,updated_at) values ('m','collateralized_clob_v2','open',10000,'x','x')")
    c.commit(); c.execute('PRAGMA foreign_keys=OFF')
    for table in ('order_collateral_ledger_entries','order_collateral_events','order_collateral_reservations'): c.execute('DROP TABLE '+table)
    for sql in TABLES.values(): c.execute(sql)
    for sql in INDEXES.values(): c.execute(sql)
    for sql in TRIGGERS.values(): c.execute(sql)
    c.execute('INSERT INTO v2_priority_sequence VALUES (1,0)')
    c.execute('PRAGMA user_version=5'); c.commit(); c.execute('PRAGMA foreign_keys=ON')
    yield c
    c.close()


def _audit(c, event, after, request):
    insert_audit_event(c,event_type=event,user_id='p',request_id=request,reference_type='order_collateral_reservation',reference_id=1,after=after)


def _ledger(c,event,bucket,delta,before,after,request):
    c.execute("""insert into order_collateral_ledger_entries(engine_key,reservation_id,event_id,account_id,market_id,outcome,asset_type,balance_bucket,delta,balance_before,balance_after,request_id,created_at)
      values ('collateralized_clob_v2',1,?,'a','m','YES','point',?,?,?,?,?,'x')""",(event,bucket,delta,before,after,request))


def _reserve(c):
    c.execute('BEGIN IMMEDIATE')
    c.execute("""insert into order_collateral_reservations(id,engine_key,account_id,participant_id,market_id,side,outcome,quantity,limit_price_micro,collateral_type,collateral_amount,status,created_at,updated_at,contract_version,remaining_collateral,consumed_collateral,released_collateral)
      values (1,'collateralized_clob_v2','a','p','m','BUY','YES',1,5000,'point',5000,'reserved','x','x',1,5000,0,0)""")
    p={'operation':'order_collateral_reserve','participant_id':'p','market_id':'m','side':'BUY','outcome':'YES','quantity':1,'limit_price_micro':5000}
    c.execute("""insert into order_collateral_events(id,engine_key,reservation_id,account_id,event_type,asset_type,asset_amount,available_before,available_after,locked_before,locked_after,idempotency_key,request_id,payload_hash,created_at)
      values (1,'collateralized_clob_v2',1,'a','reserve','point',5000,10000,5000,0,5000,'reserve','r1',?,'x')""",(_payload_hash(p),))
    _audit(c,'v2_order_collateral_reserved',{'market_id':'m','side':'BUY','outcome':'YES','quantity':1,'limit_price_micro':5000,'collateral_type':'point','collateral_amount':5000,'status':'reserved'},'r1')
    c.execute("insert into v4_history_generation values ('g',1,2,?,0,NULL,1)",('a'*64,))
    c.execute("insert into v4_history_bucket(bucket_id,generation_id,kind,account_id,opening_value,origin) values (1,'g','POINT_AVAILABLE','a',10000,'checkpoint')")
    c.execute("insert into v4_history_bucket(bucket_id,generation_id,kind,account_id,opening_value,origin) values (2,'g','POINT_LOCKED','a',0,'checkpoint')")
    _ledger(c,1,'available',-5000,10000,5000,'r1'); _ledger(c,1,'locked',5000,0,5000,'r1')
    capture_buy_reservation(c,1,'g'); c.commit()


def _release(c,reason,commit=True):
    c.execute('BEGIN IMMEDIATE')
    payload={'operation':'order_collateral_cancel' if reason=='cancelled' else 'order_collateral_reject','reservation_id':1}
    if reason=='cancelled': payload['participant_id']='p'
    c.execute("""insert into order_collateral_events(id,engine_key,reservation_id,account_id,event_type,release_reason,asset_type,asset_amount,available_before,available_after,locked_before,locked_after,idempotency_key,request_id,payload_hash,created_at)
       values (2,'collateralized_clob_v2',1,'a','release',?,'point',5000,5000,10000,5000,0,'release','r2',?,'x')""",(reason,_payload_hash(payload)))
    event=c.execute('select * from order_collateral_events where id=2').fetchone()
    reservation=c.execute('select * from order_collateral_reservations where id=1').fetchone()
    assert point_order_payload_matches(event,reservation)
    c.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values ('release','g','order_collateral_event','2')")
    c.execute("insert into v4_history_context(operation_id,guard,source_id,account_id,market_id,reservation_id) values ('release',1,2,'a','m',1)")
    c.execute("update point_accounts set available_micro=10000,locked_micro=0,version=version+1 where account_id='a'")
    c.execute("update order_collateral_reservations set status='released',release_reason=?,released_at='x',remaining_collateral=0,released_collateral=5000 where id=1",(reason,))
    _ledger(c,2,'available',5000,5000,10000,'r2'); _ledger(c,2,'locked',-5000,5000,0,'r2')
    _audit(c,'v2_order_collateral_cancelled' if reason=='cancelled' else 'v2_order_collateral_rejected',{'market_id':'m','side':'BUY','outcome':'YES','quantity':1,'limit_price_micro':5000,'collateral_type':'point','collateral_amount':5000,'status':'released','release_reason':reason},'r2')
    assert verify_audit_chain(c)['integrity_status']=='verified'
    c.execute("insert into v4_history_finalized values ('release',?)",('a'*64,))
    c.execute("delete from v4_history_context where operation_id='release'")
    if commit: c.commit()
    else: c.rollback()


def test_schema_validation_and_versions(db):
    before=list(db.iterdump()); validate_v5_schema(db); assert list(db.iterdump())==before
    with pytest.raises(ValueError,match='schema_version_mismatch'): validate_v4_schema(db)
    with pytest.raises(ValueError,match='schema_version_mismatch'): validate_v2_schema(db)
    db.execute('pragma user_version=6')
    with pytest.raises(ValueError,match='schema_version_mismatch'): validate_v5_schema(db)


@pytest.mark.parametrize('reason',['cancelled','rejected'])
def test_reserve_release_commit_reopen(db,reason):
    _reserve(db); _release(db,reason)
    assert [tuple(r) for r in db.execute('select role,balance_before,delta,balance_after from v4_history_event order by event_seq')] == [
        ('ORDER_AVAILABLE',10000,-5000,5000),('ORDER_LOCKED',0,5000,5000),('ORDER_AVAILABLE',5000,5000,10000),('ORDER_LOCKED',5000,-5000,0)]
    path=db.execute('pragma database_list').fetchone()[2]
    reopened=connect(path)
    try:
        validate_v5_schema(reopened)
        assert reopened.execute('select count(*) from v4_history_context').fetchone()[0]==0
        assert reopened.execute('select count(*) from v4_history_event').fetchone()[0]==4
        assert verify_audit_chain(reopened)['integrity_status']=='verified'
        with pytest.raises(sqlite3.IntegrityError,match='immutable'):
            reopened.execute('delete from order_collateral_events where id=2')
        with pytest.raises(sqlite3.IntegrityError,match='immutable'):
            reopened.execute('delete from order_collateral_ledger_entries where event_id=2')
        with pytest.raises(sqlite3.IntegrityError,match='immutable'):
            reopened.execute("update demo_audit_events set note='tampered' where event_type like '%cancelled' or event_type like '%rejected'")
        with pytest.raises(sqlite3.IntegrityError):
            reopened.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values ('duplicate','g','order_collateral_event','2')")
    finally: reopened.close()


def test_release_rollback(db):
    _reserve(db); _release(db,'cancelled',commit=False)
    assert tuple(db.execute("select available_micro,locked_micro from point_accounts where account_id='a'").fetchone())==(5000,5000)
    assert db.execute('select count(*) from v4_history_event').fetchone()[0]==2
    assert db.execute('select count(*) from order_collateral_events').fetchone()[0]==1


def test_wrong_schema_objects(db):
    db.execute('create table unexpected(id integer)')
    with pytest.raises(ValueError,match='schema_fingerprint_mismatch'): validate_v5_schema(db)


def test_v4_relabel_is_rejected(tmp_path):
    from app.v2_three_mode_schema_v4 import TABLES as t4, INDEXES as i4, TRIGGERS as g4
    c=connect(str(tmp_path/'old.sqlite'));init_db(c);c.execute('pragma foreign_keys=off')
    for name in ('order_collateral_ledger_entries','order_collateral_events','order_collateral_reservations'):c.execute('drop table '+name)
    for definition in t4.values():c.execute(definition)
    for definition in i4.values():c.execute(definition)
    for definition in g4.values():c.execute(definition)
    c.execute('insert into v2_priority_sequence values(1,0)');c.execute('pragma user_version=4');c.commit();c.execute('pragma foreign_keys=on');validate_v4_schema(c)
    c.execute('pragma user_version=5')
    with pytest.raises(ValueError,match='schema_fingerprint_mismatch'): validate_v5_schema(c)
    c.close()


@pytest.mark.parametrize('kind',['table','index','trigger','extra_index','extra_trigger'])
def test_fingerprint_rejects_missing_or_extra_object(db,kind):
    if kind=='table': db.execute('drop table v4_history_event')
    elif kind=='index': db.execute('drop index idx_v4_history_event_bucket')
    elif kind=='trigger': db.execute('drop trigger v4_point_reserve_guard')
    elif kind=='extra_index': db.execute('create index surplus on v4_history_event(role)')
    else: db.execute('create trigger surplus after insert on v4_history_event begin select 1; end')
    with pytest.raises(ValueError,match='schema_fingerprint_mismatch'): validate_v5_schema(db)


def test_release_requires_right_context_and_rejects_reuse(db):
    _reserve(db); db.execute('BEGIN IMMEDIATE')
    with pytest.raises(sqlite3.IntegrityError,match='FOREIGN KEY constraint failed'):
        db.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values ('missing','g','order_collateral_event','9999')")
    with pytest.raises(sqlite3.IntegrityError,match='v4 point context invalid'):
        db.execute("update point_accounts set available_micro=10000,locked_micro=0,version=version+1 where account_id='a'")
    payload={'operation':'order_collateral_cancel','participant_id':'p','reservation_id':1}
    db.execute("""insert into order_collateral_events(id,engine_key,reservation_id,account_id,event_type,release_reason,asset_type,asset_amount,available_before,available_after,locked_before,locked_after,idempotency_key,request_id,payload_hash,created_at)
       values (2,'collateralized_clob_v2',1,'a','release','cancelled','point',5000,5000,10000,5000,0,'release','r2',?,'x')""",(_payload_hash(payload),))
    db.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values ('release','g','order_collateral_event','2')")
    db.execute("insert into v4_history_context(operation_id,guard,source_id,account_id,market_id,reservation_id) values ('release',1,2,'a','m',1)")
    with pytest.raises(sqlite3.IntegrityError,match='v4 point context invalid'):
        db.execute("update point_accounts set available_micro=10000,locked_micro=0,version=version+1 where account_id='b'")
    db.execute("insert into v4_history_context(operation_id,guard) values ('extra',1)")
    with pytest.raises(sqlite3.IntegrityError,match='v4 point context invalid'):
        db.execute("update point_accounts set available_micro=10000,locked_micro=0,version=version+1 where account_id='a'")
    db.execute("delete from v4_history_context where operation_id='extra'")
    db.execute("update point_accounts set available_micro=10000,locked_micro=0,version=version+1 where account_id='a'")
    with pytest.raises(sqlite3.IntegrityError,match='v4 point context invalid'):
        db.execute("update point_accounts set available_micro=10000,locked_micro=0,version=version+1 where account_id='a'")
    with pytest.raises(sqlite3.IntegrityError): db.commit()
    db.rollback()
    assert tuple(db.execute("select available_micro,locked_micro from point_accounts where account_id='a'").fetchone())==(5000,5000)
    assert db.execute('select count(*) from v4_history_event').fetchone()[0]==2


def test_finalize_rejects_missing_ledger(db):
    _reserve(db); db.execute('BEGIN IMMEDIATE')
    db.execute("""insert into order_collateral_events(id,engine_key,reservation_id,account_id,event_type,release_reason,asset_type,asset_amount,available_before,available_after,locked_before,locked_after,idempotency_key,request_id,payload_hash,created_at)
       values (2,'collateralized_clob_v2',1,'a','release','cancelled','point',5000,5000,10000,5000,0,'release','r2',?,'x')""",('a'*64,))
    db.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values ('release','g','order_collateral_event','2')")
    db.execute("insert into v4_history_context(operation_id,guard,source_id,account_id,market_id,reservation_id) values ('release',1,2,'a','m',1)")
    db.execute("update point_accounts set available_micro=10000,locked_micro=0,version=version+1 where account_id='a'")
    db.execute("update order_collateral_reservations set status='released',release_reason='cancelled',released_at='x',remaining_collateral=0,released_collateral=5000 where id=1")
    with pytest.raises(sqlite3.IntegrityError,match='v4 point manifest invalid'):
        db.execute("insert into v4_history_finalized values ('release',?)",('a'*64,))
    db.rollback()


def test_other_buckets_stay_denied(db):
    with pytest.raises(sqlite3.IntegrityError,match='v4 history capture unavailable'):
        db.execute("insert into outcome_positions(account_id,market_id,outcome,updated_at) values ('a','m','YES','x')")
    with pytest.raises(sqlite3.IntegrityError,match='v4 history capture unavailable'):
        db.execute("insert into market_reserves(market_id,updated_at) values ('m','x')")


def test_release_requires_finalized_reserve(db):
    db.execute('DROP TRIGGER v4_point_reserve_guard')
    db.execute("update point_accounts set locked_micro=5000 where account_id='a'")
    db.execute(TRIGGERS['v4_point_reserve_guard'])
    db.commit()
    db.execute('BEGIN IMMEDIATE')
    db.execute("""insert into order_collateral_reservations(id,engine_key,account_id,participant_id,market_id,side,outcome,quantity,limit_price_micro,collateral_type,collateral_amount,status,created_at,updated_at,contract_version,remaining_collateral,consumed_collateral,released_collateral)
      values (1,'collateralized_clob_v2','a','p','m','BUY','YES',1,5000,'point',5000,'reserved','x','x',1,5000,0,0)""")
    db.execute("""insert into order_collateral_events(id,engine_key,reservation_id,account_id,event_type,release_reason,asset_type,asset_amount,available_before,available_after,locked_before,locked_after,idempotency_key,payload_hash,created_at)
       values (2,'collateralized_clob_v2',1,'a','release','cancelled','point',5000,10000,15000,5000,0,'release',?,'x')""",('a'*64,))
    db.execute("insert into v4_history_generation values ('g',1,2,?,0,NULL,1)",('a'*64,))
    db.execute("insert into v4_history_bucket(bucket_id,generation_id,kind,account_id,opening_value,origin) values (1,'g','POINT_AVAILABLE','a',10000,'checkpoint')")
    db.execute("insert into v4_history_bucket(bucket_id,generation_id,kind,account_id,opening_value,origin) values (2,'g','POINT_LOCKED','a',5000,'checkpoint')")
    db.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values ('release','g','order_collateral_event','2')")
    db.execute("insert into v4_history_context(operation_id,guard,source_id,account_id,market_id,reservation_id) values ('release',1,2,'a','m',1)")
    with pytest.raises(sqlite3.IntegrityError,match='v4 point context invalid'):
        db.execute("update point_accounts set available_micro=15000,locked_micro=0,version=version+1 where account_id='a'")
    db.rollback()


def test_unfinalized_operation_and_context_cannot_commit(db):
    db.execute("insert into v4_history_generation values ('g',1,0,?,0,NULL,1)",('a'*64,)); db.commit()
    db.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values ('unfinalized','g','bucket_create','x')")
    with pytest.raises(sqlite3.IntegrityError): db.commit()
    db.rollback()
    db.execute("insert into v4_history_context(operation_id,guard) values ('unfinished',1)")
    with pytest.raises(sqlite3.IntegrityError): db.commit()
    db.rollback()
    assert db.execute('select count(*) from v4_history_context').fetchone()[0]==0


def test_partially_consumed_reservation_cannot_release_full_amount(db):
    _reserve(db)
    # Isolated tampering: preserve the committed fixture's schema fingerprint
    # while modelling an order-aware, partly consumed reservation.
    db.execute('DROP TRIGGER v2_reservation_immutable')
    db.execute('PRAGMA ignore_check_constraints=ON')
    db.execute("update order_collateral_reservations set contract_version=2,remaining_collateral=2500,consumed_collateral=2500 where id=1")
    db.execute('PRAGMA ignore_check_constraints=OFF')
    db.execute(TRIGGERS['v2_reservation_immutable'])
    db.execute("""insert into order_collateral_events(id,engine_key,reservation_id,account_id,event_type,release_reason,asset_type,asset_amount,available_before,available_after,locked_before,locked_after,idempotency_key,request_id,payload_hash,created_at)
       values (2,'collateralized_clob_v2',1,'a','release','cancelled','point',5000,5000,10000,5000,0,'release','r2',?,'x')""",('a'*64,))
    db.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values ('release','g','order_collateral_event','2')")
    db.execute("insert into v4_history_context(operation_id,guard,source_id,account_id,market_id,reservation_id) values ('release',1,2,'a','m',1)")
    with pytest.raises(sqlite3.IntegrityError,match='v4 point context invalid'):
        db.execute("update point_accounts set available_micro=10000,locked_micro=0,version=version+1 where account_id='a'")
    db.rollback()


def test_fingerprint_preserves_whitespace_inside_literals(db):
    db.execute('DROP TRIGGER v4_point_reserve_guard')
    db.execute(TRIGGERS['v4_point_reserve_guard'].replace('v4 point context invalid','v4  point context invalid'))
    with pytest.raises(ValueError,match='schema_fingerprint_mismatch'):
        validate_v5_schema(db)


@pytest.mark.parametrize('reason',['cancelled','rejected'])
def test_release_writer_commit_replay_and_reopen(db,reason):
    from app.v2_three_mode_release_v5 import release_buy_collateral_v5
    from app.collateral_ledger import CollateralLedgerError
    _reserve(db)
    args={'participant_id':'p'} if reason=='cancelled' else {'admin_authorized':True}
    result=release_buy_collateral_v5(db,reservation_id=1,reason=reason,idempotency_key='release',request_id='r2',**args)
    assert result['status']=='released' and result['release_reason']==reason and not result['idempotent_replay']
    assert tuple(db.execute("select event_type,release_reason,asset_amount from order_collateral_events where idempotency_key='release'").fetchone()) == ('release',reason,5000)
    assert [tuple(r) for r in db.execute("select balance_bucket,delta,balance_before,balance_after from order_collateral_ledger_entries where event_id=(select id from order_collateral_events where idempotency_key='release') order by id")] == [('available',5000,5000,10000),('locked',-5000,5000,0)]
    assert tuple(db.execute("select available_micro,locked_micro from point_accounts where account_id='a'").fetchone())==(10000,0)
    assert tuple(db.execute('select remaining_collateral,consumed_collateral,released_collateral from order_collateral_reservations where id=1').fetchone())==(0,0,5000)
    assert [tuple(r) for r in db.execute('select role,balance_before,delta,balance_after from v4_history_event order by event_seq')]==[('ORDER_AVAILABLE',10000,-5000,5000),('ORDER_LOCKED',0,5000,5000),('ORDER_AVAILABLE',5000,5000,10000),('ORDER_LOCKED',5000,-5000,0)]
    before=db.total_changes
    replay=release_buy_collateral_v5(db,reservation_id=1,reason=reason,idempotency_key='release',request_id='different',**args)
    assert replay['idempotent_replay'] and db.total_changes==before
    with pytest.raises(CollateralLedgerError):
        release_buy_collateral_v5(db,reservation_id=1,reason=reason,idempotency_key='other',**args)
    with pytest.raises(CollateralLedgerError,match='idempotency_conflict'):
        release_buy_collateral_v5(db,reservation_id=1,reason=reason,idempotency_key='reserve',**args)
    other='rejected' if reason=='cancelled' else 'cancelled'
    otherargs={'admin_authorized':True} if other=='rejected' else {'participant_id':'p'}
    with pytest.raises(CollateralLedgerError):
        release_buy_collateral_v5(db,reservation_id=1,reason=other,idempotency_key='release',**otherargs)
    path=db.execute('pragma database_list').fetchone()[2]; reopened=connect(path)
    try:
        validate_v5_schema(reopened)
        assert reopened.execute('select count(*) from v4_history_event').fetchone()[0]==4
        assert reopened.execute('select count(*) from v4_history_context').fetchone()[0]==0
        assert reopened.execute("select count(*) from order_collateral_ledger_entries where event_id=(select id from order_collateral_events where idempotency_key='release')").fetchone()[0]==2
        assert verify_audit_chain(reopened)['integrity_status']=='verified'
    finally: reopened.close()


def test_release_writer_authorization_and_frozen_market(db):
    from app.v2_three_mode_release_v5 import release_buy_collateral_v5
    from app.collateral_ledger import CollateralLedgerError
    _reserve(db)
    with pytest.raises(CollateralLedgerError,match='reservation_not_owned'):
        release_buy_collateral_v5(db,reservation_id=1,reason='cancelled',idempotency_key='x',participant_id='q')
    with pytest.raises(CollateralLedgerError,match='admin_authorization_required'):
        release_buy_collateral_v5(db,reservation_id=1,reason='rejected',idempotency_key='x')
    db.execute("update collateral_markets set status='frozen' where market_id='m'");db.commit()
    result=release_buy_collateral_v5(db,reservation_id=1,reason='cancelled',idempotency_key='x',participant_id='p')
    assert result['status']=='released'


def test_release_writer_never_replays_unfinalized_source(db):
    from app.v2_three_mode_release_v5 import release_buy_collateral_v5
    from app.collateral_ledger import CollateralLedgerError
    _reserve(db)
    payload={'operation':'order_collateral_cancel','participant_id':'p','reservation_id':1}
    db.execute("""insert into order_collateral_events(id,engine_key,reservation_id,account_id,event_type,release_reason,asset_type,asset_amount,available_before,available_after,locked_before,locked_after,idempotency_key,payload_hash,created_at)
       values (2,'collateralized_clob_v2',1,'a','release','cancelled','point',5000,5000,10000,5000,0,'release',?,'x')""",(_payload_hash(payload),))
    db.commit(); before=list(db.iterdump())
    with pytest.raises(CollateralLedgerError,match='release_unfinalized'):
        release_buy_collateral_v5(db,reservation_id=1,reason='cancelled',idempotency_key='release',participant_id='p')
    assert list(db.iterdump())==before


@pytest.mark.parametrize('failure_stage',['ledger','audit'])
def test_release_writer_failure_rolls_back_all(db,monkeypatch,failure_stage):
    import app.v2_three_mode_release_v5 as writer
    _reserve(db)
    before=list(db.iterdump())
    def fail(*args,**kwargs): raise RuntimeError('injected '+failure_stage)
    monkeypatch.setattr(writer,'_write_order_event' if failure_stage=='ledger' else 'insert_audit_event',fail)
    with pytest.raises(RuntimeError,match='injected'):
        writer.release_buy_collateral_v5(db,reservation_id=1,reason='cancelled',idempotency_key='release',participant_id='p')
    assert list(db.iterdump())==before
    assert not db.in_transaction
    validate_v5_schema(db)


def test_release_writer_nested_savepoint_rolls_back(db,monkeypatch):
    import app.v2_three_mode_release_v5 as writer
    _reserve(db); db.execute('BEGIN IMMEDIATE')
    before=list(db.iterdump())
    def fail(*args,**kwargs): raise RuntimeError('injected audit')
    monkeypatch.setattr(writer,'insert_audit_event',fail)
    with pytest.raises(RuntimeError,match='injected audit'):
        writer.release_buy_collateral_v5(db,reservation_id=1,reason='cancelled',idempotency_key='release',participant_id='p')
    assert db.in_transaction and list(db.iterdump())==before
    db.rollback()


def test_release_writer_rejects_broken_audit(db):
    from app.v2_three_mode_release_v5 import release_buy_collateral_v5
    from app.collateral_ledger import CollateralLedgerError
    _reserve(db)
    db.execute('DROP TRIGGER v4_final_order_audit_no_update')
    db.execute("update demo_audit_events set note='tampered' where reference_id='1'")
    db.execute(TRIGGERS['v4_final_order_audit_no_update']);db.commit()
    before=list(db.iterdump())
    with pytest.raises(CollateralLedgerError,match='audit_invalid'):
        release_buy_collateral_v5(db,reservation_id=1,reason='cancelled',idempotency_key='release',participant_id='p')
    assert list(db.iterdump())==before


def test_release_writer_rejects_bad_reserve_payload(db):
    from app.v2_three_mode_release_v5 import release_buy_collateral_v5
    from app.collateral_ledger import CollateralLedgerError
    _reserve(db)
    db.execute('DROP TRIGGER v4_final_order_source_no_update')
    db.execute('DROP TRIGGER v2_event_immutable')
    db.execute("update order_collateral_events set payload_hash=? where id=1",('0'*64,))
    db.execute(TRIGGERS['v4_final_order_source_no_update']); db.execute(TRIGGERS['v2_event_immutable']); db.commit()
    before=list(db.iterdump())
    with pytest.raises(CollateralLedgerError,match='reserve_source_invalid'):
        release_buy_collateral_v5(db,reservation_id=1,reason='cancelled',idempotency_key='release',participant_id='p')
    assert list(db.iterdump())==before


def test_release_writer_rejects_tampered_reserve_ledger(db):
    from app.v2_three_mode_release_v5 import release_buy_collateral_v5
    from app.collateral_ledger import CollateralLedgerError
    _reserve(db)
    db.execute('DROP TRIGGER v4_final_order_ledger_no_update')
    db.execute("update order_collateral_ledger_entries set balance_before=balance_before+1,balance_after=balance_after+1 where event_id=1 and balance_bucket='available'")
    db.execute(TRIGGERS['v4_final_order_ledger_no_update']); db.commit()
    before=list(db.iterdump())
    with pytest.raises(CollateralLedgerError,match='ledger_invalid'):
        release_buy_collateral_v5(db,reservation_id=1,reason='cancelled',idempotency_key='release',participant_id='p')
    assert list(db.iterdump())==before


def test_release_writer_rejects_partial_and_old_version(db):
    from app.v2_three_mode_release_v5 import release_buy_collateral_v5
    from app.collateral_ledger import CollateralLedgerError
    _reserve(db)
    db.execute('DROP TRIGGER v2_reservation_immutable')
    db.execute("update order_collateral_reservations set contract_version=2,remaining_collateral=2500,consumed_collateral=2500 where id=1")
    db.execute(TRIGGERS['v2_reservation_immutable']); db.commit()
    before=list(db.iterdump())
    with pytest.raises(CollateralLedgerError,match='invalid_reservation'):
        release_buy_collateral_v5(db,reservation_id=1,reason='cancelled',idempotency_key='release',participant_id='p')
    assert list(db.iterdump())==before
    db.execute('pragma user_version=4')
    with pytest.raises(CollateralLedgerError,match='schema_invalid'):
        release_buy_collateral_v5(db,reservation_id=1,reason='cancelled',idempotency_key='release',participant_id='p')
