"""Schema-only tests: directly inserted rows are not executed trades."""
import sqlite3
import pytest
from app.storage import connect, init_db
from app.v2_clob_schema import validate_v2_schema
from app.v2_three_mode_schema import validate_v3_schema
from app.v2_three_mode_schema_v4 import TABLES, INDEXES, TRIGGERS, validate_v4_schema


@pytest.fixture
def db(tmp_path):
    c=connect(str(tmp_path / 'fixture.sqlite'))
    init_db(c)
    c.execute('PRAGMA foreign_keys=OFF')
    for table in ('order_collateral_ledger_entries','order_collateral_events','order_collateral_reservations'):
        c.execute('DROP TABLE '+table)
    for sql in TABLES.values(): c.execute(sql)
    for sql in INDEXES.values(): c.execute(sql)
    for sql in TRIGGERS.values(): c.execute(sql)
    c.execute('INSERT INTO v2_priority_sequence VALUES (1,0)')
    c.execute('PRAGMA user_version=4')
    c.commit()
    c.execute('PRAGMA foreign_keys=ON')
    yield c
    c.close()


def test_version_fingerprint_readonly(db):
    before=list(db.iterdump()); changes=db.total_changes
    validate_v4_schema(db)
    assert list(db.iterdump())==before and db.total_changes==changes
    with pytest.raises(ValueError,match='schema_version_mismatch'): validate_v2_schema(db)
    with pytest.raises(ValueError,match='schema_version_mismatch'): validate_v3_schema(db)
    db.execute('PRAGMA user_version=5')
    with pytest.raises(ValueError,match='schema_version_mismatch'): validate_v4_schema(db)


@pytest.mark.parametrize('kind', ['table','index','trigger','extra_table','extra_index','extra_trigger','check','foreign_key','unique'])
def test_fingerprint_changes_rejected(db,kind):
    db.execute('PRAGMA foreign_keys=OFF')
    if kind=='table': db.execute('DROP TABLE v4_history_event')
    elif kind=='index': db.execute('DROP INDEX idx_v4_history_event_bucket')
    elif kind=='trigger': db.execute('DROP TRIGGER v4_history_sentinel_no_insert')
    elif kind=='extra_table': db.execute('CREATE TABLE surprise(id INTEGER)')
    elif kind=='extra_index': db.execute('CREATE INDEX surprise ON v4_history_event(role)')
    elif kind=='extra_trigger': db.execute('CREATE TRIGGER surprise AFTER INSERT ON v4_history_event BEGIN SELECT 1; END')
    else:
        db.execute('DROP TABLE v4_history_event')
        sql=TABLES['v4_history_event']
        if kind=='check': sql=sql.replace("CHECK(length(role)>0)",'')
        if kind=='foreign_key': sql=sql.replace('REFERENCES v4_history_bucket(bucket_id)','REFERENCES v2_trades(id)')
        if kind=='unique': sql=sql.replace('UNIQUE(operation_id,role),','')
        db.execute(sql)
    with pytest.raises(ValueError,match='schema_fingerprint_mismatch'): validate_v4_schema(db)


def _counter(db,mode,before,after,q=1):
    db.execute('PRAGMA foreign_keys=OFF')
    db.execute("insert into v2_market_counter_evidence(evidence_id,source_type,source_id,trade_id,market_id,mode,quantity,reserve_before_micro,reserve_after_micro,complete_sets_before,complete_sets_after) values (1,'v2_trade',1,1,'m',?,?,?,?,?,?)",(mode,q,before*10000,after*10000,before,after))


@pytest.mark.parametrize('mode,before,after',[('NORMAL',1,1),('MINT',0,1),('MERGE',1,0)])
def test_counter_modes(db,mode,before,after):
    _counter(db,mode,before,after)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute('update v2_market_counter_evidence set quantity=2')
    with pytest.raises(sqlite3.IntegrityError):
        db.execute('insert or replace into v2_market_counter_evidence select * from v2_market_counter_evidence')


@pytest.mark.parametrize('mode,before,after', [('MINT',1,1),('MERGE',0,1),('NORMAL',0,1),('MINT',922337203685477,922337203685478)])
def test_bad_counter_rejected(db,mode,before,after):
    with pytest.raises((sqlite3.IntegrityError,OverflowError)): _counter(db,mode,before,after)


def _generation(db):
    db.execute("insert into v4_history_generation values ('g',1,0,?,0,NULL,1)",('a'*64,))
    db.commit()


def test_unfinalized_and_context_cannot_commit(db):
    _generation(db)
    db.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values ('op','g','bucket_create','identity')")
    with pytest.raises(sqlite3.IntegrityError): db.commit()
    db.rollback()
    db.execute("insert into v4_history_context(operation_id,guard) values ('op',1)")
    with pytest.raises(sqlite3.IntegrityError): db.commit()
    db.rollback()
    assert db.execute('select count(*) from v4_history_operation').fetchone()[0]==0
    assert db.execute('select count(*) from v4_history_context').fetchone()[0]==0


def test_finalized_history_immutable(db):
    _generation(db)
    db.execute("insert into collateral_markets(market_id,engine_key,status,point_scale,created_at,updated_at) values ('m','collateralized_clob_v2','open',10000,'x','x')")
    db.execute("insert into v4_history_context(operation_id,guard) values ('op',1)")
    db.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values ('op','g','bucket_create','identity')")
    db.execute("insert into v4_history_bucket(bucket_id,generation_id,kind,market_id,opening_value,origin) values (1,'g','MARKET_COMPLETE_SETS','m',0,'checkpoint')")
    db.execute("insert into v4_history_event(generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after) values ('g','op',1,'SETS',0,1,1)")
    db.execute("insert into v4_history_finalized values ('op',?)",('a'*64,))
    db.execute("delete from v4_history_context where operation_id='op'")
    db.commit()
    for sql in ('UPDATE v4_history_event SET delta=2', 'DELETE FROM v4_history_event'):
        with pytest.raises(sqlite3.IntegrityError): db.execute(sql)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("insert into v4_history_event(generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after) values ('g','op',1,'OTHER',1,1,2)")
    validate_v4_schema(db)


def test_draft_blocks_unrecorded_point_mutations(db):
    # Seed a row on the isolated fixture before restoring the guard, modelling
    # a balance present at the checkpoint boundary.
    db.execute('DROP TRIGGER v4_draft_point_accounts_no_insert')
    db.execute("insert into point_accounts(account_id,engine_key,owner_type,owner_id,created_at,updated_at) values ('a','collateralized_clob_v2','participant','a','x','x')")
    db.execute(TRIGGERS['v4_draft_point_accounts_no_insert'])
    for sql in ("update point_accounts set available_micro=1 where account_id='a'",
                "delete from point_accounts where account_id='a'",
                "insert or replace into point_accounts(account_id,engine_key,owner_type,owner_id,created_at,updated_at) values ('a','collateralized_clob_v2','participant','a','x','x')"):
        with pytest.raises(sqlite3.IntegrityError,match='v4 (point context invalid|history capture unavailable)'):
            db.execute(sql)
    assert db.execute("select available_micro from point_accounts where account_id='a'").fetchone()[0]==0
    validate_v4_schema(db)


def test_other_four_buckets_remain_denied(db):
    db.execute('DROP TRIGGER v4_draft_point_accounts_no_insert')
    db.execute("insert into point_accounts(account_id,engine_key,owner_type,owner_id,created_at,updated_at) values ('a','collateralized_clob_v2','participant','a','x','x')")
    db.execute(TRIGGERS['v4_draft_point_accounts_no_insert'])
    db.execute("insert into collateral_markets(market_id,engine_key,status,point_scale,created_at,updated_at) values ('m','collateralized_clob_v2','open',10000,'x','x')")
    for table in ('outcome_positions','market_reserves'):
        db.execute('DROP TRIGGER v4_draft_'+table+'_no_insert')
    db.execute("insert into outcome_positions(account_id,market_id,outcome,updated_at) values ('a','m','YES','x')")
    db.execute("insert into market_reserves(market_id,updated_at) values ('m','x')")
    for table in ('outcome_positions','market_reserves'):
        db.execute(TRIGGERS['v4_draft_'+table+'_no_insert'])
    for sql in ("update outcome_positions set available_shares=1 where account_id='a'",
                "update outcome_positions set locked_shares=1 where account_id='a'",
                "update market_reserves set reserve_micro=10000,net_complete_sets=1 where market_id='m'",
                "delete from market_reserves where market_id='m'"):
        with pytest.raises(sqlite3.IntegrityError,match='v4 history capture unavailable'):
            db.execute(sql)
    validate_v4_schema(db)


@pytest.mark.parametrize('event_type,reason,payload', [
    ('reserve',None,{'operation':'order_collateral_reserve','participant_id':'p','market_id':'m','side':'BUY','outcome':'YES','quantity':2,'limit_price_micro':5000}),
    ('release','cancelled',{'operation':'order_collateral_cancel','participant_id':'p','reservation_id':1}),
    ('release','rejected',{'operation':'order_collateral_reject','reservation_id':1}),
])
def test_point_order_payload_hash_matches_existing_contract(event_type,reason,payload):
    from app.collateral_ledger import _payload_hash
    from app.v2_three_mode_schema_v4 import point_order_payload_matches
    reservation={'id':1,'side':'BUY','collateral_type':'point','participant_id':'p','account_id':'a',
                 'engine_key':'collateralized_clob_v2','market_id':'m','outcome':'YES',
                 'quantity':2,'limit_price_micro':5000}
    event={'event_type':event_type,'release_reason':reason,'asset_type':'point','reservation_id':1,
           'account_id':'a','engine_key':'collateralized_clob_v2','payload_hash':_payload_hash(payload)}
    assert point_order_payload_matches(event,reservation)
    assert not point_order_payload_matches(event | {'payload_hash':'0'*64},reservation)
    assert not point_order_payload_matches(event | {'account_id':'other'},reservation)
    assert not point_order_payload_matches(event,reservation | {'side':'SELL'})


@pytest.mark.parametrize('commit_capture',[False,True])
def test_buy_source_validation_in_transaction(db,commit_capture):
    from app.collateral_ledger import _payload_hash
    from app.storage import insert_audit_event
    from app.v2_three_mode_schema_v4 import validate_buy_reservation_source
    db.execute('DROP TRIGGER v4_draft_point_accounts_no_insert')
    db.execute("insert into point_accounts(account_id,engine_key,owner_type,owner_id,available_micro,locked_micro,created_at,updated_at) values ('a','collateralized_clob_v2','participant','p',10000,0,'x','x')")
    db.execute("insert into point_accounts(account_id,engine_key,owner_type,owner_id,available_micro,locked_micro,created_at,updated_at) values ('b','collateralized_clob_v2','participant','other',10000,0,'x','x')")
    db.execute(TRIGGERS['v4_draft_point_accounts_no_insert'])
    db.execute("insert into collateral_markets(market_id,engine_key,status,point_scale,created_at,updated_at) values ('m','collateralized_clob_v2','open',10000,'x','x')")
    db.commit()
    db.execute('BEGIN IMMEDIATE')
    db.execute("""insert into order_collateral_reservations(id,engine_key,account_id,participant_id,market_id,side,outcome,quantity,limit_price_micro,collateral_type,collateral_amount,status,created_at,updated_at,contract_version,remaining_collateral,consumed_collateral,released_collateral)
               values (1,'collateralized_clob_v2','a','p','m','BUY','YES',1,5000,'point',5000,'reserved','x','x',1,5000,0,0)""")
    payload={'operation':'order_collateral_reserve','participant_id':'p','market_id':'m','side':'BUY','outcome':'YES','quantity':1,'limit_price_micro':5000}
    db.execute("""insert into order_collateral_events(id,engine_key,reservation_id,account_id,event_type,asset_type,asset_amount,available_before,available_after,locked_before,locked_after,idempotency_key,request_id,payload_hash,created_at)
               values (1,'collateralized_clob_v2',1,'a','reserve','point',5000,10000,5000,0,5000,'key','req',?,'x')""",(_payload_hash(payload),))
    after={'market_id':'m','side':'BUY','outcome':'YES','quantity':1,'limit_price_micro':5000,'collateral_type':'point','collateral_amount':5000,'status':'reserved'}
    insert_audit_event(db,event_type='v2_order_collateral_reserved',user_id='p',request_id='req',reference_type='order_collateral_reservation',reference_id=1,after=after)
    before=db.total_changes
    validate_buy_reservation_source(db,1)
    assert db.total_changes==before
    db.execute("""insert into order_collateral_events(id,engine_key,reservation_id,account_id,event_type,asset_type,asset_amount,available_before,available_after,locked_before,locked_after,idempotency_key,request_id,payload_hash,created_at)
               values (2,'collateralized_clob_v2',1,'a','reserve','point',5000,10000,5000,0,5000,'bad','req',?,'x')""",('0'*64,))
    with pytest.raises(ValueError,match='invalid_source'):
        validate_buy_reservation_source(db,2)
    with pytest.raises(ValueError,match='invalid_source'):
        validate_buy_reservation_source(db,1)
    db.execute('delete from order_collateral_events where id=2')
    with pytest.raises(ValueError,match='invalid_source'):
        validate_buy_reservation_source(db,999)
    db.execute('SAVEPOINT invalid_audit')
    db.execute("update demo_audit_events set note='tampered' where reference_id='1'")
    with pytest.raises(ValueError,match='invalid_audit'):
        validate_buy_reservation_source(db,1)
    db.execute('ROLLBACK TO invalid_audit')
    db.execute('RELEASE invalid_audit')
    db.execute("insert into v4_history_generation values ('g',1,2,?,0,NULL,1)",('a'*64,))
    db.execute("insert into v4_history_bucket(bucket_id,generation_id,kind,account_id,opening_value,origin) values (1,'g','POINT_AVAILABLE','a',10000,'checkpoint')")
    db.execute("insert into v4_history_bucket(bucket_id,generation_id,kind,account_id,opening_value,origin) values (2,'g','POINT_LOCKED','a',0,'checkpoint')")
    for bucket,delta,before_value,after_value in [('available',-5000,10000,5000),('locked',5000,0,5000)]:
        db.execute("""insert into order_collateral_ledger_entries(engine_key,reservation_id,event_id,account_id,market_id,outcome,asset_type,balance_bucket,delta,balance_before,balance_after,request_id,created_at)
                      values ('collateralized_clob_v2',1,1,'a','m','YES','point',?,?,?,?,'req','x')""",(bucket,delta,before_value,after_value))
    from app.v2_three_mode_schema_v4 import capture_buy_reservation
    db.execute('SAVEPOINT context_probe')
    db.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values ('probe','g','order_collateral_event','1')")
    db.execute("insert into v4_history_context(operation_id,guard,source_id,account_id,market_id,reservation_id) values ('probe',1,1,'a','m',1)")
    with pytest.raises(sqlite3.IntegrityError,match='v4 point event invalid'):
        db.execute("insert into v4_history_event(generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after) values ('g','probe',1,'ORDER_AVAILABLE',10000,-5000,5000)")
    with pytest.raises(sqlite3.IntegrityError,match='v4 point context invalid'):
        db.execute("update point_accounts set available_micro=5000,locked_micro=5000,version=version+1 where account_id in ('a','b')")
    assert tuple(db.execute("select available_micro,locked_micro from point_accounts where account_id='a'").fetchone()) == (10000,0)
    assert db.execute("select count(*) from v4_history_event where operation_id='probe'").fetchone()[0]==0
    db.execute("update point_accounts set available_micro=5000,locked_micro=5000,version=version+1 where account_id='a'")
    with pytest.raises(sqlite3.IntegrityError,match='v4 point context invalid'):
        db.execute("update point_accounts set available_micro=5000,locked_micro=5000,version=version+1 where account_id='a'")
    db.execute('DROP TRIGGER v4_history_event_no_delete')
    db.execute("delete from v4_history_event where operation_id='probe' and role='ORDER_LOCKED'")
    db.execute(TRIGGERS['v4_history_event_no_delete'])
    with pytest.raises(sqlite3.IntegrityError,match='v4 point manifest invalid'):
        db.execute("insert into v4_history_finalized values ('probe',?)",('a'*64,))
    db.execute('ROLLBACK TO context_probe')
    db.execute('RELEASE context_probe')
    db.execute('SAVEPOINT invalid_ledger')
    db.execute("delete from order_collateral_ledger_entries where balance_bucket='locked'")
    with pytest.raises(ValueError,match='invalid_ledger'):
        capture_buy_reservation(db,1,'g')
    db.execute('ROLLBACK TO invalid_ledger')
    db.execute('RELEASE invalid_ledger')
    op=capture_buy_reservation(db,1,'g')
    assert [tuple(row) for row in db.execute('select role,balance_before,delta,balance_after from v4_history_event where operation_id=? order by event_seq',(op,))] == [('ORDER_AVAILABLE',10000,-5000,5000),('ORDER_LOCKED',0,5000,5000)]
    assert tuple(db.execute("select available_micro,locked_micro from point_accounts where account_id='a'").fetchone()) == (5000,5000)
    assert db.execute('select count(*) from v4_history_context').fetchone()[0]==0
    from app.v2_three_mode_schema_v4 import validate_buy_release_candidate
    changes=db.total_changes
    validate_buy_release_candidate(db,1,reason='cancelled',participant_id='p')
    validate_buy_release_candidate(db,1,reason='rejected',admin_authorized=True)
    assert db.total_changes == changes
    with pytest.raises(ValueError,match='reservation_not_owned'):
        validate_buy_release_candidate(db,1,reason='cancelled',participant_id='other')
    with pytest.raises(ValueError,match='admin_authorization_required'):
        validate_buy_release_candidate(db,1,reason='rejected')
    db.execute('SAVEPOINT released_candidate')
    db.execute("update order_collateral_reservations set status='released',release_reason='cancelled',released_at='x',remaining_collateral=0,released_collateral=5000 where id=1")
    with pytest.raises(ValueError,match='invalid_reservation'):
        validate_buy_release_candidate(db,1,reason='cancelled',participant_id='p')
    db.execute('ROLLBACK TO released_candidate')
    db.execute('RELEASE released_candidate')
    with pytest.raises(sqlite3.IntegrityError):
        capture_buy_reservation(db,1,'g')
    if commit_capture:
        db.commit()
        path=db.execute('pragma database_list').fetchone()[2]
        reopened=connect(path)
        try:
            validate_v4_schema(reopened)
            assert [tuple(row) for row in reopened.execute('select role,balance_before,delta,balance_after from v4_history_event where operation_id=? order by event_seq',(op,))] == [('ORDER_AVAILABLE',10000,-5000,5000),('ORDER_LOCKED',0,5000,5000)]
            assert reopened.execute('select count(*) from v4_history_context').fetchone()[0]==0
        finally:
            reopened.close()
        db.execute('BEGIN IMMEDIATE')
    with pytest.raises(sqlite3.IntegrityError,match='v4 source immutable'):
        db.execute("update demo_audit_events set note='tampered' where reference_id='1'")
    db.rollback()
    if not commit_capture:
        assert tuple(db.execute("select available_micro,locked_micro from point_accounts where account_id='a'").fetchone()) == (10000,0)
        assert db.execute('select count(*) from v4_history_event').fetchone()[0]==0
    with pytest.raises(ValueError,match='transaction_or_foreign_keys_required'):
        validate_buy_reservation_source(db,1)
