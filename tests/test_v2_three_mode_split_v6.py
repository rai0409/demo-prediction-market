"""SPLIT stages A/B: guarded balance capture and structural finalization."""
import sqlite3

import pytest

from app.v2_three_mode_schema_v6 import TRIGGERS, validate_v6_schema
from test_v2_three_mode_schema_v6 import db, _setup_accounts, _step


STEPS = [(1, 'SET_POINT_AVAILABLE', None), (2, 'SET_MARKET_PAIR', None),
         (3, 'SET_SHARE_YES', 'YES'), (4, 'SET_SHARE_NO', 'NO')]
UPDATES = [
    "update point_accounts set available_micro=available_micro-10000,version=version+1,updated_at='y' where account_id='a'",
    "update market_reserves set reserve_micro=reserve_micro+10000,net_complete_sets=net_complete_sets+1,version=version+1,updated_at='y' where market_id='m'",
    "update outcome_positions set available_shares=available_shares+1,version=version+1,updated_at='y' where account_id='a' and market_id='m' and outcome='YES'",
    "update outcome_positions set available_shares=available_shares+1,version=version+1,updated_at='y' where account_id='a' and market_id='m' and outcome='NO'",
]


def seed(db, *, missing=None, opening=10000, position_value=0, market_sets=0,
         available=10000, locked_points=0, locked_shares=0):
    _setup_accounts(db)
    if available != 10000 or locked_points:
        db.execute('DROP TRIGGER v4_point_reserve_guard')
        db.execute("update point_accounts set available_micro=?,locked_micro=? where account_id='a'", (available, locked_points))
        db.execute(TRIGGERS['v4_point_reserve_guard'])
    db.execute('DROP TRIGGER v4_draft_market_reserves_no_insert')
    db.execute("insert into market_reserves(market_id,reserve_micro,net_complete_sets,updated_at) values ('m',?,?,'x')", (market_sets * 10000, market_sets))
    db.execute(TRIGGERS['v4_draft_market_reserves_no_insert'])
    db.execute('DROP TRIGGER v4_draft_outcome_positions_no_insert')
    for account in ('a', 'b'):
        for outcome in ('YES', 'NO'):
            db.execute("insert into outcome_positions values (?,'m',?,?,?,0,'x')", (account, outcome, position_value, locked_shares))
    db.execute(TRIGGERS['v4_draft_outcome_positions_no_insert'])
    for bid, kind, account, market, outcome, value in (
        (1, 'POINT_AVAILABLE', 'a', None, None, opening),
        (2, 'MARKET_RESERVE', None, 'm', None, market_sets * 10000),
        (3, 'MARKET_COMPLETE_SETS', None, 'm', None, market_sets),
        (4, 'SHARE_AVAILABLE', 'a', 'm', 'YES', position_value),
        (5, 'SHARE_AVAILABLE', 'a', 'm', 'NO', position_value),
    ):
        if bid != missing:
            db.execute("insert into v4_history_bucket(bucket_id,generation_id,kind,account_id,market_id,outcome,opening_value,origin) values (?,'g',?,?,?,?,?,'checkpoint')", (bid, kind, account, market, outcome, value))
    db.commit()
    validate_v6_schema(db)


def begin(db, *, quantity=1, points=10000, before=0, after=10000, kind='split', steps=4):
    db.execute('BEGIN IMMEDIATE')
    db.execute("""insert into reserve_events(id,engine_key,market_id,account_id,event_type,quantity,points_micro,reserve_before_micro,reserve_after_micro,idempotency_key,payload_hash,created_at)
        values (1,'collateralized_clob_v2','m','a',?,?,?,?,?,'split-key','hash','y')""", (kind, quantity, points, before, after))
    db.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values ('op','g','reserve_event','1')")
    db.execute("insert into v4_history_context(operation_id,guard,account_id,market_id) values ('op',1,'a','m')")
    for n, k, outcome in STEPS[:steps]:
        _step(db, n, k, outcome=outcome)


def events(db):
    return [tuple(r) for r in db.execute('select bucket_id,role,balance_before,delta,balance_after from v4_history_event where operation_id=\'op\' order by event_seq')]


def balances(db):
    return (tuple(db.execute("select available_micro,locked_micro,version from point_accounts where account_id='a'").fetchone()),
            tuple(db.execute("select reserve_micro,net_complete_sets,version from market_reserves where market_id='m'").fetchone()),
            [tuple(r) for r in db.execute("select outcome,available_shares,locked_shares,version from outcome_positions where account_id='a' order by outcome desc")])


def test_split_four_updates_capture_five_events_and_rollback(db):
    seed(db)
    initial = balances(db)
    begin(db)
    for sql in UPDATES:
        assert db.execute(sql).rowcount == 1
    assert balances(db) == ((0, 0, 1), (10000, 1, 1), [('YES', 1, 0, 1), ('NO', 1, 0, 1)])
    assert events(db) == [(1, 'SET_POINT_AVAILABLE', 10000, -10000, 0),
                          (2, 'SET_MARKET_RESERVE', 0, 10000, 10000),
                          (3, 'SET_MARKET_COMPLETE_SETS', 0, 1, 1),
                          (4, 'SET_SHARE_YES', 0, 1, 1), (5, 'SET_SHARE_NO', 0, 1, 1)]
    assert db.execute('select sum(used) from v6_history_step').fetchone()[0] == 0
    with pytest.raises(sqlite3.IntegrityError, match='v6 step consumption unavailable'):
        db.execute('update v6_history_step set used=1 where step_number=1')
    with pytest.raises(sqlite3.IntegrityError, match='v6 operation unavailable'):
        db.execute("insert into v4_history_finalized values ('op',?)", ('a'*64,))
    with pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY constraint failed'):
        db.commit()
    db.rollback()
    assert balances(db) == initial
    assert not events(db)
    assert db.execute('select count(*) from reserve_events').fetchone()[0] == 0
    validate_v6_schema(db)


@pytest.mark.parametrize('stage', [1, 2, 3])
def test_out_of_order_update_rejected(db, stage):
    seed(db); begin(db)
    with pytest.raises(sqlite3.IntegrityError, match='v6 split balance invalid'):
        db.execute(UPDATES[stage])
    assert not events(db)
    db.rollback()


@pytest.mark.parametrize('stage,sql', [
    (0, UPDATES[0].replace('-10000', '-9999')),
    (0, UPDATES[0].replace('version=version+1', 'version=version+2')),
    (0, UPDATES[0].replace('version=version+1', 'locked_micro=1,version=version+1')),
    (0, UPDATES[0].replace("account_id='a'", "account_id='b'")),
    (1, UPDATES[1].replace('net_complete_sets+1', 'net_complete_sets+2')),
    (2, UPDATES[2].replace('available_shares+1', 'available_shares+2')),
    (2, UPDATES[2].replace('version=version+1', 'locked_shares=1,version=version+1')),
    (2, UPDATES[2].replace("account_id='a'", "account_id in ('a','b')")),
    (3, UPDATES[3].replace("outcome='NO'", "outcome='YES'")),
])
def test_incorrect_delta_identity_or_version_rejected_atomically(db, stage, sql):
    seed(db); begin(db)
    for q in UPDATES[:stage]: db.execute(q)
    previous = events(db), balances(db)
    with pytest.raises(sqlite3.IntegrityError, match='v6 split balance invalid'):
        db.execute(sql)
    assert (events(db), balances(db)) == previous
    db.rollback()


@pytest.mark.parametrize('missing,stage', [(1,0),(2,1),(3,1),(4,2),(5,3)])
def test_missing_bucket_rejected(db, missing, stage):
    seed(db, missing=missing); begin(db)
    for sql in UPDATES[:stage]: db.execute(sql)
    previous = events(db), balances(db)
    with pytest.raises(sqlite3.IntegrityError, match='v6 split balance invalid'):
        db.execute(UPDATES[stage])
    assert (events(db), balances(db)) == previous
    db.rollback()


@pytest.mark.parametrize('kwargs', [dict(quantity=2,points=10000), dict(after=20000), dict(steps=3), dict(quantity=2,points=20000,after=20000)])
def test_invalid_source_or_incomplete_steps_or_insufficient_points(db, kwargs):
    seed(db); begin(db, **kwargs)
    with pytest.raises(sqlite3.IntegrityError, match='v6 split balance invalid'):
        db.execute(UPDATES[0].replace('-10000','-20000') if kwargs.get('points') == 20000 else UPDATES[0])
    assert not events(db)
    db.rollback()


def test_duplicate_updates_and_manual_events_rejected(db):
    seed(db); begin(db)
    sql = "insert into v4_history_event(generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after) values ('g','op',?,?,?,?,?)"
    for record in [(1,'SET_POINT_AVAILABLE',10000,-10000,0), (1,'FAKE',10000,-10000,0)]:
        with pytest.raises(sqlite3.IntegrityError, match='v6 split event invalid'):
            db.execute(sql, record)
    db.execute(UPDATES[0])
    with pytest.raises(sqlite3.IntegrityError, match='v6 split balance invalid'):
        db.execute(UPDATES[0])
    with pytest.raises(sqlite3.IntegrityError, match='v6 split event invalid'):
        db.execute(sql, (2,'SET_MARKET_RESERVE',0,10000,10000))
    assert len(events(db)) == 1
    db.rollback()


def test_market_frozen_and_invalid_direct_merge_remain_denied(db):
    seed(db); begin(db)
    db.execute("update collateral_markets set status='frozen' where market_id='m'")
    with pytest.raises(sqlite3.IntegrityError, match='v6 split balance invalid'):
        db.execute(UPDATES[0])
    db.rollback()
    begin(db, kind='merge', before=10000, after=0)
    before = balances(db)
    with pytest.raises(sqlite3.IntegrityError, match='v6 split event invalid'):
        db.execute("insert into v4_history_event(generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after) values ('g','op',1,'SET_POINT_AVAILABLE',10000,10000,20000)")
    db.execute(UPDATES[0].replace('-10000','+10000'))
    with pytest.raises(sqlite3.IntegrityError, match='v6 split balance invalid'):
        db.execute(UPDATES[1].replace('+10000','-10000').replace('+1','-1',1))
    with pytest.raises(sqlite3.IntegrityError, match='v6 operation unavailable'):
        db.execute("insert into v4_history_finalized values ('op',?)", ('a'*64,))
    db.rollback()
    assert balances(db) == before


def test_checkpoint_mismatch(db):
    seed(db, opening=20000); begin(db)
    with pytest.raises(sqlite3.IntegrityError, match='v6 split balance invalid'):
        db.execute(UPDATES[0])
    db.rollback()


def test_share_integer_overflow_rejected(db):
    seed(db, position_value=9223372036854775807); begin(db)
    for sql in UPDATES[:2]: db.execute(sql)
    with pytest.raises(sqlite3.IntegrityError, match='v6 split balance invalid'):
        db.execute(UPDATES[2])
    assert len(events(db)) == 3
    db.rollback()


def test_market_integer_overflow_rejected(db):
    sets=922337203685477
    seed(db, market_sets=sets)
    begin(db, before=sets*10000, after=(sets+1)*10000.0)
    # Source after overflow is REAL (SQLite INTEGER cannot hold it).
    with pytest.raises(sqlite3.IntegrityError, match='v6 split balance invalid'):
        db.execute(UPDATES[0])
    db.rollback()


def test_active_split_source_cannot_be_replaced_via_other_row(db):
    seed(db); begin(db)
    db.execute("pragma recursive_triggers=off")
    db.execute("""insert into reserve_events(id,engine_key,market_id,account_id,event_type,quantity,points_micro,reserve_before_micro,reserve_after_micro,idempotency_key,payload_hash,created_at)
        values (2,'collateralized_clob_v2','m','a','split',2,20000,0,20000,'other','hash','y')""")
    db.execute(UPDATES[0])
    for sql in ("update or replace reserve_events set id=1 where id=2",
                "update or replace reserve_events set idempotency_key='split-key' where id=2",
                "update reserve_events set quantity=2 where id=1"):
        with pytest.raises(sqlite3.IntegrityError, match='v6 step source immutable'):
            db.execute(sql)
    assert tuple(db.execute('select quantity,points_micro from reserve_events where id=1').fetchone()) == (1,10000)
    db.rollback()


def test_split_uses_latest_finalized_tail_instead_of_opening(db):
    seed(db, opening=20000)
    db.execute('BEGIN')
    db.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values ('fixture','g','bucket_create','fixture')")
    db.execute("insert into v4_history_context(operation_id,guard) values ('fixture',1)")
    db.execute("insert into v4_history_event(generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after) values ('g','fixture',1,'FIXTURE',20000,-10000,10000)")
    db.execute("insert into v4_history_finalized values ('fixture',?)",('a'*64,))
    db.execute("delete from v4_history_context where operation_id='fixture'")
    db.commit()
    begin(db)
    for sql in UPDATES: db.execute(sql)
    assert events(db)[0] == (1,'SET_POINT_AVAILABLE',10000,-10000,0)
    db.rollback()


def test_nonzero_market_and_locked_balances_preserved_for_quantity_two(db):
    seed(db, opening=30000, available=30000, locked_points=5000, locked_shares=1,
         position_value=2, market_sets=3)
    initial = balances(db)
    begin(db, quantity=2, points=20000, before=30000, after=50000)
    for sql in (UPDATES[0].replace('-10000','-20000'),
                UPDATES[1].replace('+10000','+20000').replace('net_complete_sets+1','net_complete_sets+2'),
                UPDATES[2].replace('available_shares+1','available_shares+2'),
                UPDATES[3].replace('available_shares+1','available_shares+2')):
        assert db.execute(sql).rowcount == 1
    assert balances(db) == ((10000, 5000, 1), (50000, 5, 1), [('YES',4,1,1),('NO',4,1,1)])
    assert [r[3] for r in events(db)] == [-20000,20000,2,2,2]
    db.rollback()
    assert balances(db) == initial


# Structural fixture: canonical manifest and trusted writer are stage C.
def _capture_split(db):
    seed(db); begin(db)
    for sql in UPDATES:
        assert db.execute(sql).rowcount == 1


def _split_evidence(db, missing=None, wrong=None):
    if missing != 'counter':
        db.execute("""insert into v2_market_counter_evidence(source_type,source_id,reserve_event_id,market_id,mode,quantity,
          reserve_before_micro,reserve_after_micro,complete_sets_before,complete_sets_after)
          values ('reserve_event',1,1,'m','SPLIT',1,?,?,?,?)""", (10000,20000,1,2) if wrong=='counter' else (0,10000,0,1))
    for kind, amount, ab, aa, rb, ra in (
        ('split_account_debit',-10000,10000,0,None,None),('split_reserve_credit',10000,None,None,0,10000)):
        if missing == kind:
            continue
        db.execute("""insert into collateral_ledger_entries(engine_key,account_id,market_id,entry_type,amount_micro,
          account_available_before_micro,account_available_after_micro,reserve_before_micro,reserve_after_micro,
          reference_type,reference_id,created_at) values ('collateralized_clob_v2',?,'m',?,?,?,?,?,?,'reserve_event','1','y')""",
          ('b' if wrong=='ledger' else 'a',kind,amount,ab,aa,rb,ra))
    if missing != 'audit':
        from app.storage import insert_audit_event
        insert_audit_event(db, event_type='v2_complete_sets_split', reference_type='reserve_event',reference_id='1',
                           after={'market_id':'m','quantity':2 if wrong=='audit' else 1})


def _consume_split(db):
    for n in range(1,5):
        assert db.execute("update v6_history_step set used=1 where operation_id='op' and step_number=?",(n,)).rowcount==1
    assert db.execute("update v4_history_context set used=1 where operation_id='op'").rowcount==1


def _finalize_split(db):
    db.execute("insert into v4_history_finalized values ('op',?)",('a'*64,))
    assert db.execute("delete from v6_history_step where operation_id='op'").rowcount==4
    assert db.execute("delete from v4_history_context where operation_id='op'").rowcount==1


def test_split_structural_finalize_commit_reopen(db):
    _capture_split(db); _split_evidence(db)
    _consume_split(db); _finalize_split(db); db.commit()
    from app.storage import connect, verify_audit_chain
    reopened=connect(db.execute('pragma database_list').fetchone()[2])
    try:
        validate_v6_schema(reopened)
        assert balances(reopened)==((0,0,1),(10000,1,1),[('YES',1,0,1),('NO',1,0,1)])
        assert len(events(reopened))==5
        assert reopened.execute('select count(*) from v4_history_finalized').fetchone()[0]==1
        assert reopened.execute('select count(*) from v2_market_counter_evidence').fetchone()[0]==1
        assert reopened.execute("select count(*) from collateral_ledger_entries where reference_type='reserve_event'").fetchone()[0]==2
        assert verify_audit_chain(reopened)['integrity_status']=='verified'
        assert reopened.execute('select count(*) from v6_history_step').fetchone()[0]==0
        assert reopened.execute('select count(*) from v4_history_context').fetchone()[0]==0
    finally:
        reopened.close()


@pytest.mark.parametrize('missing,wrong', [(x,None) for x in ('counter','split_account_debit','split_reserve_credit','audit')]+[(None,x) for x in ('counter','ledger','audit')])
def test_split_finalize_invalid_evidence_denied(db, missing, wrong):
    _capture_split(db); _split_evidence(db,missing,wrong)
    with pytest.raises(sqlite3.IntegrityError,match='v6 step consumption unavailable'):
        db.execute('update v6_history_step set used=1 where step_number=1')
    with pytest.raises(sqlite3.IntegrityError,match='v6 operation unavailable'):
        db.execute("insert into v4_history_finalized values ('op',?)",('a'*64,))
    with pytest.raises(sqlite3.IntegrityError,match='FOREIGN KEY constraint failed'):
        db.commit()
    db.rollback()
    assert balances(db)==((10000,0,0),(0,0,0),[('YES',0,0,0),('NO',0,0,0)])


def test_split_consumption_order_and_immutable_steps(db):
    _capture_split(db); _split_evidence(db)
    for sql in ('update v6_history_step set used=1 where step_number=2',
                "update v6_history_step set used=1,account_id='b' where step_number=1"):
        with pytest.raises(sqlite3.IntegrityError,match='v6 step consumption unavailable'):
            db.execute(sql)
    with pytest.raises(sqlite3.IntegrityError,match='v6 step context immutable'):
        db.execute('update v4_history_context set used=1')
    db.execute('update v6_history_step set used=1 where step_number=1')
    with pytest.raises(sqlite3.IntegrityError,match='v6 step removal unavailable'):
        db.execute('delete from v6_history_step where step_number=1')
    with pytest.raises(sqlite3.IntegrityError,match='v6 operation unavailable'):
        db.execute("insert into v4_history_finalized values ('op',?)",('a'*64,))
    db.rollback()


def test_split_finalize_rechecks_evidence_after_consumption(db):
    _capture_split(db); _split_evidence(db); _consume_split(db)
    db.execute("update collateral_ledger_entries set amount_micro=-9999 where entry_type='split_account_debit'")
    with pytest.raises(sqlite3.IntegrityError,match='v6 operation unavailable'):
        db.execute("insert into v4_history_finalized values ('op',?)",('a'*64,))
    db.rollback()


def test_split_finalize_requires_cleanup_and_rolls_back(db):
    _capture_split(db); _split_evidence(db); _consume_split(db)
    db.execute("insert into v4_history_finalized values ('op',?)",('a'*64,))
    with pytest.raises(sqlite3.IntegrityError,match='FOREIGN KEY constraint failed'):
        db.commit()
    db.rollback()
    assert not events(db)
    assert balances(db)==((10000,0,0),(0,0,0),[('YES',0,0,0),('NO',0,0,0)])


@pytest.mark.parametrize('sql',[
    "update reserve_events set payload_hash='tampered' where id=1",
    'delete from reserve_events where id=1',
    'insert or replace into reserve_events select * from reserve_events where id=1',
    "update collateral_ledger_entries set amount_micro=7 where reference_type='reserve_event'",
    "delete from collateral_ledger_entries where reference_type='reserve_event'",
    "insert or replace into collateral_ledger_entries select * from collateral_ledger_entries where reference_type='reserve_event'",
    "update demo_audit_events set after_json='{}' where reference_type='reserve_event'",
    "delete from demo_audit_events where reference_type='reserve_event'",
    "insert or replace into demo_audit_events select * from demo_audit_events where reference_type='reserve_event'",
])
def test_final_split_evidence_immutable(db,sql):
    _capture_split(db); _split_evidence(db); _consume_split(db); _finalize_split(db); db.commit()
    db.execute('pragma recursive_triggers=off')
    before=list(db.iterdump())
    with pytest.raises(sqlite3.IntegrityError,match='v6 split evidence immutable'):
        db.execute(sql)
    db.rollback()
    assert list(db.iterdump())==before


@pytest.mark.parametrize('table', ['reserve_events','collateral_ledger_entries','demo_audit_events'])
def test_final_split_evidence_rejects_replace_from_other_row(db, table):
    _capture_split(db); _split_evidence(db); _consume_split(db); _finalize_split(db); db.commit()
    db.execute('pragma recursive_triggers=off')
    if table=='reserve_events':
        db.execute("""insert into reserve_events(id,engine_key,market_id,account_id,event_type,quantity,points_micro,reserve_before_micro,reserve_after_micro,idempotency_key,payload_hash,created_at)
          values (9,'collateralized_clob_v2','m','a','split',1,10000,10000,20000,'other','hash','z')""")
        protected_id=1
    elif table=='collateral_ledger_entries':
        protected_id=db.execute("select id from collateral_ledger_entries where reference_type='reserve_event' order by id limit 1").fetchone()[0]
        db.execute("""insert into collateral_ledger_entries(id,engine_key,entry_type,amount_micro,reference_type,reference_id,created_at)
          values (999,'collateralized_clob_v2','split_account_debit',-10000,'reserve_event','9','z')""")
    else:
        protected_id=db.execute("select id from demo_audit_events where reference_type='reserve_event'").fetchone()[0]
        from app.storage import insert_audit_event
        insert_audit_event(db,event_type='unrelated',reference_type='reserve_event',reference_id='9',after={})
    db.commit()
    other_id=db.execute(f'select max(id) from {table}').fetchone()[0]
    assert other_id!=protected_id
    before=list(db.iterdump())
    with pytest.raises(sqlite3.IntegrityError,match='v6 split evidence immutable'):
        db.execute(f'update or replace {table} set id=? where id=?',(protected_id,other_id))
    db.rollback()
    assert list(db.iterdump())==before


def test_final_split_counter_evidence_is_immutable(db):
    _capture_split(db); _split_evidence(db); _consume_split(db); _finalize_split(db); db.commit()
    for sql in ('update v2_market_counter_evidence set quantity=2', 'delete from v2_market_counter_evidence',
                'insert or replace into v2_market_counter_evidence select * from v2_market_counter_evidence'):
        with pytest.raises(sqlite3.IntegrityError,match='immutable evidence'):
            db.execute(sql)
        db.rollback()


# Stage C uses real writer, real audit hashes and independently reopened DB.
from app.v2_three_mode_split_v6 import split_complete_sets_v6
from app.storage import insert_audit_event, verify_audit_chain


def _writer_seed(db, **kw):
    seed(db, **kw)
    insert_audit_event(db, event_type='fixture_checkpoint', note='isolated SPLIT fixture')
    db.commit()


def _call_split(db, **kw):
    args = dict(participant_id='p', account_id='a', market_id='m', generation_id='g', quantity=1, idempotency_key='split-one', request_id='request-one')
    args.update(kw)
    return split_complete_sets_v6(db, **args)


def test_split_writer_commit_replay_reopen_and_later_movement(db):
    _writer_seed(db, opening=30000, available=30000)
    first = _call_split(db)
    assert not first['idempotent_replay']
    second = _call_split(db, quantity=2, idempotency_key='split-two')
    assert not second['idempotent_replay']
    assert balances(db) == ((0,0,2),(30000,3,2), [('YES',3,0,2),('NO',3,0,2)])
    before = list(db.iterdump()); changes = db.total_changes
    assert _call_split(db)['idempotent_replay']
    assert list(db.iterdump()) == before and db.total_changes == changes
    path = db.execute('pragma database_list').fetchone()[2]
    with sqlite3.connect(path) as other:
        other.row_factory = sqlite3.Row; other.execute('pragma foreign_keys=on')
        assert _call_split(other, quantity=2, idempotency_key='split-two')['idempotent_replay']
        validate_v6_schema(other)
        assert verify_audit_chain(other)['integrity_status'] == 'verified'
        assert other.execute('select count(*) from v4_history_finalized').fetchone()[0] == 2
        assert other.execute('select count(*) from v4_history_event').fetchone()[0] == 10
        assert other.execute('select count(*) from collateral_ledger_entries').fetchone()[0] == 4
    other.close()


@pytest.mark.parametrize('kwargs,code', [({'participant_id':'q'},'account_owner_conflict'), ({'generation_id':'missing'},'generation_invalid'), ({'quantity':2},'insufficient_points'), ({'quantity':True},'invalid_quantity'), ({'quantity':922337203685478},'integer_overflow')])
def test_split_writer_invalid_inputs_no_writes(db, kwargs, code):
    _writer_seed(db)
    before = list(db.iterdump())
    with pytest.raises(ValueError, match=code): _call_split(db, **kwargs)
    assert not db.in_transaction and list(db.iterdump()) == before


def test_split_writer_conflict(db):
    _writer_seed(db); _call_split(db)
    before = list(db.iterdump())
    with pytest.raises(ValueError, match='idempotency_conflict'): _call_split(db, quantity=2)
    assert list(db.iterdump()) == before


def test_split_writer_no_implicit_checkpoint(db):
    _writer_seed(db, missing=5)
    before = list(db.iterdump())
    with pytest.raises(ValueError, match='history_bucket_invalid'): _call_split(db)
    assert list(db.iterdump()) == before


def test_split_writer_frozen_market(db):
    _writer_seed(db)
    db.execute("update collateral_markets set status='frozen' where market_id='m'"); db.commit()
    before = list(db.iterdump())
    with pytest.raises(ValueError, match='market_not_open'): _call_split(db)
    assert list(db.iterdump()) == before


def test_split_writer_empty_audit(db):
    seed(db)
    before = list(db.iterdump())
    with pytest.raises(ValueError, match='audit_invalid'): _call_split(db)
    assert list(db.iterdump()) == before


def test_split_writer_rollback_midflight(db, monkeypatch):
    import app.v2_three_mode_split_v6 as writer
    _writer_seed(db)
    before = list(db.iterdump())
    def fail(*args, **kwargs): raise RuntimeError('injected audit failure')
    monkeypatch.setattr(writer, 'insert_audit_event', fail)
    with pytest.raises(RuntimeError, match='injected'): _call_split(db)
    assert not db.in_transaction and list(db.iterdump()) == before


def test_split_writer_rejects_untrusted_structural_manifest(db):
    _capture_split(db); _split_evidence(db); _consume_split(db); _finalize_split(db); db.commit()
    # Structural fixture is not a valid canonical writer operation.
    with pytest.raises(ValueError): _call_split(db, idempotency_key='split-key')


@pytest.mark.parametrize('same_key', [True, False])
def test_split_writer_concurrent_connections(db, same_key):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    _writer_seed(db)
    path = db.execute('pragma database_list').fetchone()[2]
    barrier = Barrier(2)
    def run(key):
        c = sqlite3.connect(path, timeout=10)
        c.row_factory = sqlite3.Row; c.execute('pragma foreign_keys=on')
        try:
            barrier.wait(timeout=10)
            try:
                result = _call_split(c, idempotency_key=key)
                return 'replay' if result['idempotent_replay'] else 'committed'
            except ValueError as exc:
                return str(exc)
        finally:
            c.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(run, 'one'); b = pool.submit(run, 'one' if same_key else 'two')
        assert sorted([a.result(timeout=20), b.result(timeout=20)]) == ['committed', 'replay' if same_key else 'insufficient_points']
    assert db.execute('select count(*) from reserve_events').fetchone()[0] == 1
    assert balances(db) == ((0,0,1),(10000,1,1), [('YES',1,0,1),('NO',1,0,1)])
    validate_v6_schema(db)


def test_split_writer_commit_failure_rolls_back(db):
    _writer_seed(db)
    class FailingCommit(sqlite3.Connection):
        def commit(self):
            raise sqlite3.OperationalError('injected commit failure')
    path = db.execute('pragma database_list').fetchone()[2]
    c = sqlite3.connect(path, factory=FailingCommit)
    c.row_factory = sqlite3.Row; c.execute('pragma foreign_keys=on')
    before = list(db.iterdump())
    try:
        with pytest.raises(sqlite3.OperationalError, match='injected commit failure'): _call_split(c)
        assert not c.in_transaction
    finally:
        c.close()
    assert list(db.iterdump()) == before
    assert not _call_split(db)['idempotent_replay']


def test_split_writer_interoperates_with_sell_reserve_and_release(db):
    from app.v2_three_mode_reserve_v6 import reserve_sell_collateral_v6
    from app.v2_three_mode_release_v6 import release_sell_collateral_v6
    _writer_seed(db)
    db.execute("insert into v4_history_bucket(bucket_id,generation_id,kind,account_id,market_id,outcome,opening_value,origin) values (6,'g','SHARE_LOCKED','a','m','YES',0,'checkpoint')")
    db.commit()
    _call_split(db)
    args = dict(participant_id='p', account_id='a', market_id='m', outcome='YES', generation_id='g', quantity=1, limit_price_micro=5000, idempotency_key='sell-one')
    reserved = reserve_sell_collateral_v6(db, **args)
    assert _call_split(db)['idempotent_replay']
    assert balances(db)[2] == [('YES',0,1,2),('NO',1,0,1)]
    release_sell_collateral_v6(db, reservation_id=reserved['reservation_id'], reason='cancelled', participant_id='p', idempotency_key='release-one')
    assert _call_split(db)['idempotent_replay']
    assert reserve_sell_collateral_v6(db, **args)['idempotent_replay']
    assert balances(db)[2] == [('YES',1,0,3),('NO',1,0,1)]
    validate_v6_schema(db)


def test_split_writer_replay_wrong_existing_generation(db):
    _writer_seed(db); _call_split(db)
    db.execute("insert into v4_history_generation values ('other',1,0,?,0,NULL,1)",('b'*64,)); db.commit()
    with pytest.raises(ValueError, match='history_invalid'): _call_split(db, generation_id='other')


def test_split_writer_rejects_canonical_source_with_wrong_manifest(db, monkeypatch):
    import app.v2_three_mode_split_v6 as writer
    _writer_seed(db)
    # Simulate a writer with a different canonical format; database structure
    # remains valid, but replay using the real manifest contract must reject.
    real = writer._evidence
    def wrong(*args, **kwargs):
        if kwargs['finalized']:
            return None, None
        op, _ = real(*args, **kwargs)
        return op, 'f'*64
    with monkeypatch.context() as m:
        m.setattr(writer, '_evidence', wrong)
        _call_split(db)
    before = list(db.iterdump())
    with pytest.raises(ValueError, match='manifest_invalid'): _call_split(db)
    assert list(db.iterdump()) == before
