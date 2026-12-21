"""Tests for the fail-closed v6 draft; no financial operation is executed."""
import sqlite3
import pytest
from app.storage import connect, init_db
from app.v2_three_mode_schema_v5 import validate_v5_schema
from app.v2_three_mode_schema_v6 import TABLES, INDEXES, TRIGGERS, validate_v6_schema


@pytest.fixture
def db(tmp_path):
    conn=connect(str(tmp_path/'v6.sqlite'))
    init_db(conn); conn.execute('PRAGMA foreign_keys=OFF')
    for table in ('order_collateral_ledger_entries','order_collateral_events','order_collateral_reservations'):
        conn.execute('DROP TABLE '+table)
    for sql in TABLES.values(): conn.execute(sql)
    for sql in INDEXES.values(): conn.execute(sql)
    for sql in TRIGGERS.values(): conn.execute(sql)
    conn.execute('INSERT INTO v2_priority_sequence VALUES (1,0)')
    conn.execute('PRAGMA user_version=6');conn.commit();conn.execute('PRAGMA foreign_keys=ON')
    yield conn
    conn.close()


def test_schema_is_readonly_and_versioned(db):
    before=list(db.iterdump());changes=db.total_changes
    validate_v6_schema(db)
    assert before==list(db.iterdump()) and db.total_changes==changes
    with pytest.raises(ValueError,match='schema_version_mismatch'): validate_v5_schema(db)
    db.execute('PRAGMA user_version=7')
    with pytest.raises(ValueError,match='schema_version_mismatch'): validate_v6_schema(db)


def test_v5_relabel_rejected(db):
    db.execute('DROP TRIGGER v6_step_foreign_keys_required')
    db.execute('DROP TABLE v6_history_step')
    with pytest.raises(ValueError,match='schema_fingerprint_mismatch'): validate_v6_schema(db)


def test_unknown_schema_object_rejected(db):
    db.execute('CREATE TABLE unexpected(id INTEGER)')
    with pytest.raises(ValueError,match='schema_fingerprint_mismatch'): validate_v6_schema(db)


def test_share_and_market_remain_fail_closed(db):
    db.execute("insert into collateral_markets(market_id,engine_key,status,point_scale,created_at,updated_at) values ('m','collateralized_clob_v2','open',10000,'x','x')")
    with pytest.raises(sqlite3.IntegrityError,match='v4 history capture unavailable'):
        db.execute("insert into market_reserves(market_id,updated_at) values ('m','x')")
    with pytest.raises(sqlite3.IntegrityError,match='v4 history capture unavailable'):
        db.execute("insert into outcome_positions(account_id,market_id,outcome,updated_at) values ('missing','m','YES','x')")


def test_step_cannot_survive_commit(db):
    _setup_set_source(db)
    _step(db,1,'SET_POINT_AVAILABLE')
    with pytest.raises(sqlite3.IntegrityError,match='FOREIGN KEY constraint failed'): db.commit()
    db.rollback()
    assert db.execute('select count(*) from v6_history_step').fetchone()[0]==0


def _setup_accounts(db):
    if not db.in_transaction:
        db.execute('BEGIN')
    db.execute('DROP TRIGGER v4_draft_point_accounts_no_insert')
    for account,owner in [('a','p'),('b','q')]:
        db.execute("insert into point_accounts(account_id,engine_key,owner_type,owner_id,available_micro,created_at,updated_at) values (?,'collateralized_clob_v2','participant',?,10000,'x','x')",(account,owner))
    db.execute(TRIGGERS['v4_draft_point_accounts_no_insert'])
    for market in ('m','n'):
        db.execute("insert into collateral_markets(market_id,engine_key,status,point_scale,created_at,updated_at) values (?,'collateralized_clob_v2','open',10000,'x','x')",(market,))
    db.execute("insert into v4_history_generation values ('g',1,0,?,0,NULL,1)",('a'*64,))


def _setup_set_source(db):
    _setup_accounts(db)
    db.execute("""insert into reserve_events(id,engine_key,market_id,account_id,event_type,quantity,points_micro,reserve_before_micro,reserve_after_micro,idempotency_key,payload_hash,created_at)
               values (1,'collateralized_clob_v2','m','a','split',1,10000,0,10000,'key','hash','x')""")
    db.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values ('op','g','reserve_event','1')")
    db.execute("insert into v4_history_context(operation_id,guard,account_id,market_id) values ('op',1,'a','m')")


def _setup_sell_source(db, participant='p', available_before=2, locked_after=2, release=False, accounts=True):
    if accounts:
        _setup_accounts(db)
    db.execute("""insert into order_collateral_reservations(id,engine_key,account_id,participant_id,market_id,side,outcome,quantity,limit_price_micro,collateral_type,collateral_amount,status,created_at,updated_at,contract_version,remaining_collateral,consumed_collateral,released_collateral)
      values (1,'collateralized_clob_v2','a',?,'m','SELL','YES',2,5000,'share',2,'reserved','x','x',1,2,0,0)""", (participant,))
    db.execute("""insert into order_collateral_events(id,engine_key,reservation_id,account_id,event_type,release_reason,asset_type,asset_amount,available_before,available_after,locked_before,locked_after,idempotency_key,payload_hash,created_at)
      values (1,'collateralized_clob_v2',1,'a',?,?,'share',2,?,?,?,?,'key','hash','x')""",
      ('release' if release else 'reserve', 'cancelled' if release else None,
       0 if release else available_before, 2 if release else 0, 2 if release else 0, 0 if release else locked_after))
    db.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values ('op','g','order_collateral_event','1')")
    db.execute("insert into v4_history_context(operation_id,guard,source_id,account_id,market_id,reservation_id) values ('op',1,1,'a','m',1)")


def _step(db,number,kind,account='a',market='m',outcome=None,operation='op'):
    db.execute('insert into v6_history_step(operation_id,step_number,guard,step_kind,account_id,market_id,outcome) values (?,?,1,?,?,?,?)',
               (operation,number,kind,account,market,outcome))


def test_sell_step_maps_two_roles_and_is_immutable(db):
    _setup_sell_source(db)
    _step(db,1,'SELL_SHARE_PAIR',outcome='YES')
    assert tuple(db.execute('select role_one,role_two,used from v6_history_step').fetchone())==('ORDER_AVAILABLE','ORDER_LOCKED',0)
    assert tuple(db.execute('select bucket_one,bucket_two from v6_history_step').fetchone())==('SHARE_AVAILABLE','SHARE_LOCKED')
    with pytest.raises(sqlite3.IntegrityError,match='v6 step consumption unavailable'):
        db.execute('update v6_history_step set used=1')
    with pytest.raises(sqlite3.IntegrityError,match='v6 step removal unavailable'):
        db.execute('delete from v6_history_step')
    with pytest.raises(sqlite3.IntegrityError,match='v6 step context immutable'):
        db.execute("update v4_history_context set account_id='b' where operation_id='op'")
    with pytest.raises(sqlite3.IntegrityError,match='v6 step source immutable'):
        db.execute('delete from order_collateral_events where id=1')
    with pytest.raises(sqlite3.IntegrityError,match='v6 step source immutable'):
        db.execute('insert or replace into order_collateral_reservations select * from order_collateral_reservations where id=1')
    with pytest.raises(sqlite3.IntegrityError):
        _step(db,1,'SELL_SHARE_PAIR',outcome='YES')
    with pytest.raises(sqlite3.IntegrityError,match='v6 operation unavailable'):
        db.execute("insert into v4_history_finalized values ('op',?)",('a'*64,))
    with pytest.raises(sqlite3.IntegrityError,match='FOREIGN KEY constraint failed'): db.commit()
    db.rollback()
    assert db.execute('select count(*) from v6_history_step').fetchone()[0]==0


def test_complete_set_step_order_and_roles(db):
    _setup_set_source(db)
    with pytest.raises(sqlite3.IntegrityError,match='v6 step order invalid'):
        _step(db,2,'SET_MARKET_PAIR')
    for number,kind,outcome in [(1,'SET_POINT_AVAILABLE',None),(2,'SET_MARKET_PAIR',None),(3,'SET_SHARE_YES','YES'),(4,'SET_SHARE_NO','NO')]:
        _step(db,number,kind,outcome=outcome)
    for sql in ("update reserve_events set market_id='n' where id=1",'delete from reserve_events where id=1','insert or replace into reserve_events select * from reserve_events where id=1'):
        with pytest.raises(sqlite3.IntegrityError,match='v6 step source immutable'):
            db.execute(sql)
    assert [tuple(row) for row in db.execute('select step_number,role_one,role_two from v6_history_step order by step_number')] == [
        (1,'SET_POINT_AVAILABLE',None),(2,'SET_MARKET_RESERVE','SET_MARKET_COMPLETE_SETS'),(3,'SET_SHARE_YES',None),(4,'SET_SHARE_NO',None)]
    assert [tuple(row) for row in db.execute('select step_number,bucket_one,bucket_two from v6_history_step order by step_number')] == [
        (1,'POINT_AVAILABLE',None),(2,'MARKET_RESERVE','MARKET_COMPLETE_SETS'),(3,'SHARE_AVAILABLE',None),(4,'SHARE_AVAILABLE',None)]
    with pytest.raises(sqlite3.IntegrityError,match='v6 operation unavailable'):
        db.execute("insert into v4_history_finalized values ('op',?)",('a'*64,))
    db.rollback()


@pytest.mark.parametrize('kind,number,account,market,outcome',[
    ('SET_POINT_AVAILABLE',1,'b','m',None),('SET_POINT_AVAILABLE',1,'a','n',None),
    ('SET_MARKET_PAIR',1,'a','m',None),('SET_SHARE_YES',3,'a','m','NO'),
    ('SET_SHARE_YES',3,'a','m',None),('SELL_SHARE_PAIR',1,'a','m','YES'),
])
def test_step_rejects_invalid_source_or_identity(db,kind,number,account,market,outcome):
    _setup_set_source(db)
    with pytest.raises(sqlite3.IntegrityError):
        _step(db,number,kind,account,market,outcome)
    db.rollback()


@pytest.mark.parametrize('account,market,outcome',[('b','m','YES'),('a','n','YES'),('a','m','NO')])
def test_sell_step_rejects_wrong_identity(db,account,market,outcome):
    _setup_sell_source(db)
    with pytest.raises(sqlite3.IntegrityError,match='v6 step source invalid'):
        _step(db,1,'SELL_SHARE_PAIR',account,market,outcome)
    db.rollback()


def test_sell_step_rejects_wrong_reservation_owner(db):
    _setup_sell_source(db, participant='q')
    with pytest.raises(sqlite3.IntegrityError, match='v6 step source invalid'):
        _step(db, 1, 'SELL_SHARE_PAIR', outcome='YES')
    db.rollback()


@pytest.mark.parametrize('kwargs', [{'available_before': 3}, {'locked_after': 1}])
def test_sell_event_check_rejects_inconsistent_amounts(db, kwargs):
    with pytest.raises(sqlite3.IntegrityError, match='CHECK constraint failed'):
        _setup_sell_source(db, **kwargs)
    db.rollback()


def test_sell_release_step_requires_finalized_reserve_in_generation(db):
    _setup_sell_source(db, release=True)
    with pytest.raises(sqlite3.IntegrityError, match='v6 step source invalid'):
        _step(db, 1, 'SELL_SHARE_PAIR', outcome='YES')
    db.rollback()


def test_incomplete_source_finalization_rejected_without_steps(db):
    _setup_set_source(db)
    with pytest.raises(sqlite3.IntegrityError,match='v6 operation unavailable'):
        db.execute("insert into v4_history_finalized values ('op',?)",('a'*64,))
    db.rollback()
    _setup_sell_source(db)
    with pytest.raises(sqlite3.IntegrityError,match='v6 operation unavailable'):
        db.execute("insert into v4_history_finalized values ('op',?)",('a'*64,))
    db.rollback()


def test_step_rejects_direct_used_insert(db):
    _setup_set_source(db)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("insert into v6_history_step(operation_id,step_number,guard,step_kind,account_id,market_id,used) values ('op',1,1,'SET_POINT_AVAILABLE','a','m',1)")
    db.rollback()


@pytest.mark.parametrize('reason',['cancelled','rejected'])
def test_v5_buy_sql_protocol_still_works(db,reason):
    from test_v2_three_mode_schema_v5 import _reserve, _release
    db.execute('DROP TRIGGER v4_draft_point_accounts_no_insert')
    db.execute("insert into point_accounts(account_id,engine_key,owner_type,owner_id,available_micro,locked_micro,created_at,updated_at) values ('a','collateralized_clob_v2','participant','p',10000,0,'x','x')")
    db.execute(TRIGGERS['v4_draft_point_accounts_no_insert'])
    db.execute("insert into collateral_markets(market_id,engine_key,status,point_scale,created_at,updated_at) values ('m','collateralized_clob_v2','open',10000,'x','x')")
    db.commit(); _reserve(db); _release(db,reason)
    assert db.execute('select count(*) from v4_history_event').fetchone()[0]==4
    validate_v6_schema(db)


def test_step_rejects_wrong_order_source_type_and_missing_source(db):
    _setup_sell_source(db)
    with pytest.raises(sqlite3.IntegrityError,match='v6 step source invalid'):
        _step(db,1,'SET_POINT_AVAILABLE')
    db.rollback()
    _setup_accounts(db)
    with pytest.raises(sqlite3.IntegrityError,match='FOREIGN KEY constraint failed'):
        db.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values ('bad','g','reserve_event','999')")
    db.rollback()


@pytest.mark.parametrize('kind',['check','fk','trigger'])
def test_modified_step_schema_is_rejected(db,kind):
    if kind=='trigger':
        db.execute('DROP TRIGGER v6_step_no_update')
    else:
        db.execute('DROP TABLE v6_history_step')
        sql=TABLES['v6_history_step']
        if kind=='check':
            original=sql
            sql=sql.replace("CHECK(typeof(used)='integer' AND used IN (0,1))","CHECK(used IN (0,1,2))")
            assert sql != original
        else: sql=sql.replace('REFERENCES v4_history_context(operation_id)','REFERENCES v4_history_operation(operation_id)')
        db.execute(sql)
        for name in ('v6_step_foreign_keys_required','v6_step_source_guard','v6_step_no_update','v6_step_no_delete'):
            db.execute(TRIGGERS[name])
    with pytest.raises(ValueError,match='schema_fingerprint_mismatch'):
        validate_v6_schema(db)


def test_actual_v5_schema_cannot_be_relabelled(tmp_path):
    from app.v2_three_mode_schema_v5 import TABLES as old_tables, INDEXES as old_indexes, TRIGGERS as old_triggers
    c=connect(str(tmp_path/'v5.sqlite'));init_db(c);c.execute('PRAGMA foreign_keys=OFF')
    for table in ('order_collateral_ledger_entries','order_collateral_events','order_collateral_reservations'):
        c.execute('DROP TABLE '+table)
    for sql in old_tables.values(): c.execute(sql)
    for sql in old_indexes.values(): c.execute(sql)
    for sql in old_triggers.values(): c.execute(sql)
    c.execute('INSERT INTO v2_priority_sequence VALUES (1,0)');c.execute('PRAGMA user_version=5');c.commit();c.execute('PRAGMA foreign_keys=ON')
    validate_v5_schema(c)
    c.execute('PRAGMA user_version=6')
    with pytest.raises(ValueError,match='schema_fingerprint_mismatch'): validate_v6_schema(c)
    c.close()


def test_mixed_contexts_cannot_register_a_step(db):
    _setup_set_source(db)
    db.execute("insert into v4_history_context(operation_id,guard) values ('other',1)")
    with pytest.raises(sqlite3.IntegrityError,match='v6 step source invalid'):
        _step(db,1,'SET_POINT_AVAILABLE')
    db.rollback()


def _sell_checkpoint(db, opening=2, locked_bucket=True):
    _setup_accounts(db)
    db.execute('DROP TRIGGER v4_draft_outcome_positions_no_insert')
    db.execute("insert into outcome_positions values ('a','m','YES',2,0,0,'x')")
    db.execute("insert into outcome_positions values ('b','m','YES',2,0,0,'x')")
    db.execute(TRIGGERS['v4_draft_outcome_positions_no_insert'])
    db.execute("insert into v4_history_bucket(bucket_id,generation_id,kind,account_id,market_id,outcome,opening_value,origin) values (1,'g','SHARE_AVAILABLE','a','m','YES',?,'checkpoint')",(opening,))
    if locked_bucket:
        db.execute("insert into v4_history_bucket(bucket_id,generation_id,kind,account_id,market_id,outcome,opening_value,origin) values (2,'g','SHARE_LOCKED','a','m','YES',0,'checkpoint')")
    db.commit()


def _begin_sell(db):
    db.execute('BEGIN IMMEDIATE')
    _setup_sell_source(db, accounts=False)
    _step(db,1,'SELL_SHARE_PAIR',outcome='YES')


def test_sell_reserve_capture_and_rollback(db):
    _sell_checkpoint(db)
    _begin_sell(db)
    db.execute("update outcome_positions set available_shares=0,locked_shares=2,version=version+1 where account_id='a' and market_id='m' and outcome='YES'")
    assert [tuple(x) for x in db.execute('select generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after from v4_history_event order by event_seq')] == [
        ('g','op',1,'ORDER_AVAILABLE',2,-2,0), ('g','op',2,'ORDER_LOCKED',0,2,2)]
    assert db.execute('select used from v6_history_step').fetchone()[0]==0
    assert db.execute('select used from v4_history_context').fetchone()[0]==0
    with pytest.raises(sqlite3.IntegrityError,match='v6 share reserve context invalid'):
        db.execute("update outcome_positions set version=version+1 where account_id='a'")
    with pytest.raises(sqlite3.IntegrityError,match='v6 operation unavailable'):
        db.execute("insert into v4_history_finalized values ('op',?)",('a'*64,))
    with pytest.raises(sqlite3.IntegrityError,match='FOREIGN KEY constraint failed'):
        db.commit()
    db.rollback()
    assert tuple(db.execute("select available_shares,locked_shares,version from outcome_positions where account_id='a'").fetchone())==(2,0,0)
    for table in ('order_collateral_events','v4_history_event','v6_history_step','v4_history_context'):
        assert db.execute('select count(*) from '+table).fetchone()[0]==0
    validate_v6_schema(db)


@pytest.mark.parametrize('assignment', [
    'available_shares=0,locked_shares=2,version=0',
    'available_shares=1,locked_shares=1,version=version+1',
    "account_id='b',available_shares=0,locked_shares=2,version=version+1",
    'available_shares=2,locked_shares=0,version=version+1',
])
def test_sell_rejects_invalid_updates(db, assignment):
    _sell_checkpoint(db); _begin_sell(db)
    with pytest.raises(sqlite3.IntegrityError,match='v6 share reserve context invalid'):
        db.execute("update outcome_positions set "+assignment+" where account_id='a'")
    assert db.execute('select count(*) from v4_history_event').fetchone()[0]==0
    db.rollback()


def test_sell_multirow_update_rolls_back_statement(db):
    _sell_checkpoint(db); _begin_sell(db)
    with pytest.raises(sqlite3.IntegrityError,match='v6 share reserve context invalid'):
        db.execute('update outcome_positions set available_shares=0,locked_shares=2,version=version+1')
    assert db.execute('select count(*) from v4_history_event').fetchone()[0]==0
    assert tuple(db.execute("select available_shares,locked_shares from outcome_positions where account_id='a'").fetchone())==(2,0)
    db.rollback()


def test_sell_manual_history_before_update_is_rejected(db):
    _sell_checkpoint(db); _begin_sell(db)
    with pytest.raises(sqlite3.IntegrityError,match='v6 share event invalid'):
        db.execute("insert into v4_history_event(generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after) values ('g','op',1,'ORDER_AVAILABLE',2,-2,0)")
    db.rollback()


@pytest.mark.parametrize('kwargs', [{'opening': 3}, {'locked_bucket': False}])
def test_sell_rejects_missing_bucket_or_checkpoint_mismatch(db, kwargs):
    _sell_checkpoint(db, **kwargs); _begin_sell(db)
    with pytest.raises(sqlite3.IntegrityError,match='v6 share reserve context invalid'):
        db.execute("update outcome_positions set available_shares=0,locked_shares=2,version=version+1 where account_id='a'")
    assert db.execute('select count(*) from v4_history_event').fetchone()[0]==0
    db.rollback()


def test_sell_update_without_context_and_delete_remain_denied(db):
    _sell_checkpoint(db)
    with pytest.raises(sqlite3.IntegrityError,match='v6 share reserve context invalid'):
        db.execute("update outcome_positions set available_shares=0,locked_shares=2,version=version+1 where account_id='a'")
    with pytest.raises(sqlite3.IntegrityError,match='v4 history capture unavailable'):
        db.execute("delete from outcome_positions where account_id='a'")


def test_sell_reserve_uses_latest_finalized_bucket_history(db):
    _sell_checkpoint(db, opening=3)
    # A fixture-only earlier bucket event establishes a last value distinct
    # from the checkpoint; it is not a finalized SELL reservation.
    db.execute('BEGIN')
    db.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values ('fixture','g','bucket_create','fixture')")
    db.execute("insert into v4_history_context(operation_id,guard) values ('fixture',1)")
    db.execute("insert into v4_history_event(generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after) values ('g','fixture',1,'FIXTURE',3,-1,2)")
    db.execute("insert into v4_history_finalized values ('fixture',?)",('a'*64,))
    db.execute("delete from v4_history_context where operation_id='fixture'")
    db.commit()
    _begin_sell(db)
    db.execute("update outcome_positions set available_shares=0,locked_shares=2,version=version+1 where account_id='a'")
    assert [tuple(r) for r in db.execute("select balance_before,delta,balance_after from v4_history_event where operation_id='op' order by event_seq")]==[(2,-2,0),(0,2,2)]
    db.rollback()
