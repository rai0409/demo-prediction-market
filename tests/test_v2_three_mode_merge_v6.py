"""DIRECT_MERGE stages A/B: guarded capture and structural finalization."""
import sqlite3

import pytest

from app.v2_three_mode_schema_v6 import validate_v6_schema
from app.storage import insert_audit_event
from test_v2_three_mode_schema_v6 import db, _step
from test_v2_three_mode_split_v6 import STEPS, seed, balances, events, _writer_seed, _call_split


def begin_merge(db, *, quantity=1, points=None, before=10000, after=None, steps=4):
    points = quantity * 10000 if points is None else points
    after = before - points if after is None else after
    db.execute('BEGIN IMMEDIATE')
    db.execute("""insert into reserve_events(id,engine_key,market_id,account_id,event_type,quantity,points_micro,
        reserve_before_micro,reserve_after_micro,idempotency_key,payload_hash,created_at)
        values (100,'collateralized_clob_v2','m','a','merge',?,?,?,?,'merge-key','hash','y')""",
        (quantity, points, before, after))
    db.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values ('op','g','reserve_event','100')")
    db.execute("insert into v4_history_context(operation_id,guard,account_id,market_id) values ('op',1,'a','m')")
    for n, kind, outcome in STEPS[:steps]:
        _step(db, n, kind, outcome=outcome)


def updates(q=1):
    return [
        f"update point_accounts set available_micro=available_micro+{q*10000},version=version+1,updated_at='y' where account_id='a'",
        f"update market_reserves set reserve_micro=reserve_micro-{q*10000},net_complete_sets=net_complete_sets-{q},version=version+1,updated_at='y' where market_id='m'",
        *[f"update outcome_positions set available_shares=available_shares-{q},version=version+1,updated_at='y' where account_id='a' and market_id='m' and outcome='{outcome}'" for outcome in ('YES','NO')],
    ]


def assert_unfinalized(db):
    for sql, error in (
        ('update v6_history_step set used=1 where step_number=1', 'v6 step consumption unavailable'),
        ("update v4_history_context set used=1 where operation_id='op'", 'v6 step context immutable'),
        ("delete from v6_history_step where operation_id='op'", 'v6 step removal unavailable'),
        ("insert into v4_history_finalized values ('op','" + 'a'*64 + "')", 'v6 operation unavailable'),
    ):
        with pytest.raises(sqlite3.IntegrityError, match=error):
            db.execute(sql)
    with pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY constraint failed'):
        db.commit()
    db.rollback()


@pytest.mark.parametrize('quantity', [1, 2])
def test_direct_merge_capture_and_rollback(db, quantity):
    seed(db, opening=30000, available=30000, position_value=3, market_sets=4, locked_points=5000, locked_shares=2)
    initial = balances(db)
    begin_merge(db, quantity=quantity, before=40000)
    for sql in updates(quantity):
        assert db.execute(sql).rowcount == 1
    q = quantity
    assert balances(db) == ((30000+10000*q,5000,1), ((4-q)*10000,4-q,1), [('YES',3-q,2,1),('NO',3-q,2,1)])
    assert events(db) == [(1,'SET_POINT_AVAILABLE',30000,q*10000,30000+q*10000),
                          (2,'SET_MARKET_RESERVE',40000,-q*10000,(4-q)*10000),
                          (3,'SET_MARKET_COMPLETE_SETS',4,-q,4-q),
                          (4,'SET_SHARE_YES',3,-q,3-q),(5,'SET_SHARE_NO',3,-q,3-q)]
    assert db.execute('select sum(used) from v6_history_step').fetchone()[0] == 0
    assert_unfinalized(db)
    assert balances(db) == initial and events(db) == []
    assert db.execute('select count(*) from reserve_events where id=100').fetchone()[0] == 0
    validate_v6_schema(db)


def test_merge_after_real_split_uses_finalized_tail(db):
    _writer_seed(db, opening=30000, available=30000)
    _call_split(db, quantity=2)
    initial = balances(db)
    begin_merge(db, before=20000)
    for sql in updates():
        db.execute(sql)
    assert balances(db) == ((20000,0,2),(10000,1,2),[('YES',1,0,2),('NO',1,0,2)])
    assert [r[2:] for r in events(db)] == [(10000,10000,20000),(20000,-10000,10000),(2,-1,1),(2,-1,1),(2,-1,1)]
    assert_unfinalized(db)
    assert balances(db) == initial
    assert _call_split(db, quantity=2)['idempotent_replay']
    validate_v6_schema(db)


@pytest.mark.parametrize('stage', [1,2,3])
def test_merge_out_of_order(db, stage):
    seed(db, position_value=2, market_sets=2); begin_merge(db, before=20000)
    with pytest.raises(sqlite3.IntegrityError, match='v6 split balance invalid'):
        db.execute(updates()[stage])
    assert not events(db)
    db.rollback()


@pytest.mark.parametrize('stage,original,replacement', [
    (0,'+10000','-10000'), (0,'+10000','+9999'), (0,'version+1','version+2'),
    (0,'version=version+1','locked_micro=1,version=version+1'),
    (0,"account_id='a'","account_id='b'"),
    (1,'reserve_micro-10000','reserve_micro+10000'), (1,'net_complete_sets-1','net_complete_sets-2'),
    (2,'available_shares-1','available_shares+1'), (2,'available_shares-1','available_shares-2'),
    (2,'version=version+1','locked_shares=1,version=version+1'),
    (2,"account_id='a'","account_id in ('a','b')"),
    (3,"outcome='NO'","outcome='YES'"),
])
def test_merge_invalid_delta_identity_or_version(db, stage, original, replacement):
    seed(db, position_value=3, market_sets=3); begin_merge(db, before=30000)
    for sql in updates()[:stage]:
        db.execute(sql)
    prev = balances(db), events(db)
    sql = updates()[stage]
    assert original in sql
    with pytest.raises(sqlite3.IntegrityError, match='v6 split balance invalid'):
        db.execute(sql.replace(original,replacement))
    assert (balances(db), events(db)) == prev
    db.rollback()


@pytest.mark.parametrize('missing,stage', [(1,0),(2,1),(3,1),(4,2),(5,3)])
def test_merge_missing_checkpoint(db, missing, stage):
    seed(db, position_value=2, market_sets=2, missing=missing); begin_merge(db, before=20000)
    for sql in updates()[:stage]:
        db.execute(sql)
    prev = balances(db), events(db)
    with pytest.raises(sqlite3.IntegrityError, match='v6 split balance invalid'):
        db.execute(updates()[stage])
    assert (balances(db), events(db)) == prev
    db.rollback()


@pytest.mark.parametrize('seed_args,stage,before', [
    ({'position_value':0,'locked_shares':3,'market_sets':2},2,20000),
    ({'position_value':2,'market_sets':0},1,10000),
    ({'position_value':2,'market_sets':2,'opening':9223372036854775807,'available':9223372036854775807},0,20000),
    ({'position_value':2,'market_sets':2,'opening':0},0,20000),
])
def test_merge_insufficient_or_overflow(db, seed_args, stage, before):
    seed(db, **seed_args); begin_merge(db, before=before)
    for sql in updates()[:stage]:
        db.execute(sql)
    previous = balances(db), events(db)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(updates()[stage])
    assert (balances(db), events(db)) == previous
    db.rollback()


@pytest.mark.parametrize('kwargs', [dict(quantity=2,points=10000),dict(after=20000),dict(steps=3)])
def test_merge_invalid_source_or_incomplete_steps(db, kwargs):
    seed(db, position_value=2, market_sets=2); begin_merge(db, before=20000, **kwargs)
    with pytest.raises(sqlite3.IntegrityError, match='v6 split balance invalid'):
        db.execute(updates()[0])
    assert not events(db)
    db.rollback()


def test_merge_frozen_market(db):
    seed(db, position_value=2, market_sets=2); begin_merge(db, before=20000)
    db.execute("update collateral_markets set status='frozen' where market_id='m'")
    with pytest.raises(sqlite3.IntegrityError, match='v6 split balance invalid'):
        db.execute(updates()[0])
    assert not events(db)
    db.rollback()


def test_merge_manual_history_and_repeat_denied(db):
    seed(db, position_value=2, market_sets=2); begin_merge(db, before=20000)
    stmt = "insert into v4_history_event(generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after) values ('g','op',?,?,?,?,?)"
    for record in [(1,'SET_POINT_AVAILABLE',10000,10000,20000),(1,'OTHER',10000,10000,20000)]:
        with pytest.raises(sqlite3.IntegrityError, match='v6 split event invalid'):
            db.execute(stmt, record)
    db.execute(updates()[0])
    with pytest.raises(sqlite3.IntegrityError, match='v6 split balance invalid'):
        db.execute(updates()[0])
    with pytest.raises(sqlite3.IntegrityError, match='v6 split event invalid'):
        db.execute(stmt,(2,'SET_MARKET_RESERVE',20000,-10000,10000))
    assert len(events(db))==1
    db.rollback()


def test_merge_source_cannot_be_modified_replaced_or_deleted(db):
    seed(db, position_value=2, market_sets=2); begin_merge(db, before=20000)
    db.execute('pragma recursive_triggers=off')
    db.execute(updates()[0])
    for sql in ('update reserve_events set quantity=2 where id=100', 'delete from reserve_events where id=100',
                'insert or replace into reserve_events select * from reserve_events where id=100'):
        with pytest.raises(sqlite3.IntegrityError, match='v6 step source immutable'):
            db.execute(sql)
    db.rollback()


def _merge_evidence(db, missing=None, wrong=None):
    if missing != "counter":
        db.execute("""insert into v2_market_counter_evidence(source_type,source_id,reserve_event_id,market_id,mode,quantity,
        reserve_before_micro,reserve_after_micro,complete_sets_before,complete_sets_after)
        values ('reserve_event',100,100,'m','DIRECT_MERGE',1,?,?,?,?)""",
            (30000,20000,3,2) if wrong=='counter' else (20000,10000,2,1))
    for kind,amount,ab,aa,rb,ra in (
        ('merge_reserve_debit',-10000,None,None,20000,10000), ('merge_account_credit',10000,10000,20000,None,None)):
        if missing == kind: continue
        if wrong == 'ledger_type': kind = 'split_account_debit' if ab is not None else 'split_reserve_credit'
        db.execute("""insert into collateral_ledger_entries(engine_key,account_id,market_id,entry_type,amount_micro,
          account_available_before_micro,account_available_after_micro,reserve_before_micro,reserve_after_micro,
          reference_type,reference_id,created_at) values ('collateralized_clob_v2',?,'m',?,?,?,?,?,?,'reserve_event','100','y')""", ('b' if wrong=='ledger' else 'a',kind,amount,ab,aa,rb,ra))
    if missing != 'audit':
        insert_audit_event(db, event_type='v2_complete_sets_split' if wrong=='audit_type' else 'v2_complete_sets_merged',reference_type='reserve_event',reference_id='100',after={'market_id':'m','quantity':2 if wrong=='audit' else 1})


def _capture_merge(db):
    seed(db, position_value=2, market_sets=2)
    begin_merge(db,before=20000)
    for sql in updates():
        assert db.execute(sql).rowcount==1


def _finish_merge(db):
    from test_v2_three_mode_split_v6 import _consume_split, _finalize_split
    _consume_split(db); _finalize_split(db); db.commit()


def test_merge_structural_finalize_commit_reopen(db):
    _capture_merge(db); _merge_evidence(db); _finish_merge(db)
    from app.storage import connect, verify_audit_chain
    other=connect(db.execute('pragma database_list').fetchone()[2])
    try:
        validate_v6_schema(other)
        assert balances(other)==((20000,0,1),(10000,1,1),[('YES',1,0,1),('NO',1,0,1)])
        assert len(events(other))==5
        assert other.execute('select count(*) from v4_history_finalized').fetchone()[0]==1
        assert other.execute('select count(*) from v2_market_counter_evidence').fetchone()[0]==1
        assert other.execute("select count(*) from collateral_ledger_entries where reference_type='reserve_event'").fetchone()[0]==2
        assert verify_audit_chain(other)['integrity_status']=='verified'
        assert other.execute('select count(*) from v6_history_step').fetchone()[0]==0
        assert other.execute('select count(*) from v4_history_context').fetchone()[0]==0
    finally: other.close()


@pytest.mark.parametrize('missing,wrong',[(x,None) for x in ('counter','merge_reserve_debit','merge_account_credit','audit')]+[(None,x) for x in ('audit','ledger_type','audit_type','counter','ledger')])
def test_merge_finalize_invalid_evidence_denied(db, missing, wrong):
    _capture_merge(db); _merge_evidence(db,missing,wrong)
    assert_unfinalized(db)
    assert balances(db)==((10000,0,0),(20000,2,0),[('YES',2,0,0),('NO',2,0,0)])
    assert not events(db)


def test_merge_consume_order_and_recheck(db):
    from test_v2_three_mode_split_v6 import _consume_split
    _capture_merge(db); _merge_evidence(db)
    with pytest.raises(sqlite3.IntegrityError,match='v6 step consumption unavailable'):
        db.execute('update v6_history_step set used=1 where step_number=2')
    with pytest.raises(sqlite3.IntegrityError,match='v6 step context immutable'):
        db.execute('update v4_history_context set used=1')
    _consume_split(db)
    db.execute("update collateral_ledger_entries set amount_micro=9999 where entry_type='merge_account_credit'")
    with pytest.raises(sqlite3.IntegrityError,match='v6 operation unavailable'):
        db.execute("insert into v4_history_finalized values ('op',?)",('a'*64,))
    db.rollback()


def test_merge_finalize_requires_cleanup(db):
    from test_v2_three_mode_split_v6 import _consume_split
    _capture_merge(db); _merge_evidence(db); _consume_split(db)
    db.execute("insert into v4_history_finalized values ('op',?)",('a'*64,))
    with pytest.raises(sqlite3.IntegrityError,match='FOREIGN KEY constraint failed'):
        db.commit()
    db.rollback()
    assert not events(db)
    assert balances(db)==((10000,0,0),(20000,2,0),[('YES',2,0,0),('NO',2,0,0)])


@pytest.mark.parametrize('sql',[
    "update reserve_events set payload_hash='tampered' where id=100",
    'delete from reserve_events where id=100',
    'insert or replace into reserve_events select * from reserve_events where id=100',
    "update collateral_ledger_entries set amount_micro=7 where reference_type='reserve_event'",
    "delete from collateral_ledger_entries where reference_type='reserve_event'",
    "insert or replace into collateral_ledger_entries select * from collateral_ledger_entries where reference_type='reserve_event'",
    "update demo_audit_events set after_json='{}' where reference_type='reserve_event'",
    "delete from demo_audit_events where reference_type='reserve_event'",
    "insert or replace into demo_audit_events select * from demo_audit_events where reference_type='reserve_event'",
])
def test_final_merge_evidence_immutable(db, sql):
    _capture_merge(db); _merge_evidence(db); _finish_merge(db)
    db.execute('pragma recursive_triggers=off')
    before=list(db.iterdump())
    with pytest.raises(sqlite3.IntegrityError,match='v6 split evidence immutable'):
        db.execute(sql)
    db.rollback()
    assert list(db.iterdump())==before


def test_final_merge_counter_evidence_immutable(db):
    _capture_merge(db); _merge_evidence(db); _finish_merge(db)
    for sql in ('update v2_market_counter_evidence set quantity=2','delete from v2_market_counter_evidence',
                'insert or replace into v2_market_counter_evidence select * from v2_market_counter_evidence'):
        with pytest.raises(sqlite3.IntegrityError,match='immutable evidence'):
            db.execute(sql)
        db.rollback()


def test_merge_finalize_after_real_split_and_split_replay(db):
    _writer_seed(db, opening=30000, available=30000)
    _call_split(db,quantity=2)
    begin_merge(db,before=20000)
    for sql in updates(): db.execute(sql)
    _merge_evidence(db); _finish_merge(db)
    assert balances(db)==((20000,0,2),(10000,1,2),[('YES',1,0,2),('NO',1,0,2)])
    before=list(db.iterdump())
    assert _call_split(db,quantity=2)['idempotent_replay']
    assert list(db.iterdump())==before
    validate_v6_schema(db)


@pytest.mark.parametrize('table', ['reserve_events','collateral_ledger_entries','demo_audit_events'])
def test_final_merge_evidence_rejects_replace_from_other_row(db, table):
    _capture_merge(db); _merge_evidence(db); _finish_merge(db)
    db.execute('pragma recursive_triggers=off')
    if table=='reserve_events':
        db.execute("""insert into reserve_events(id,engine_key,market_id,account_id,event_type,quantity,points_micro,reserve_before_micro,reserve_after_micro,idempotency_key,payload_hash,created_at)
          values (101,'collateralized_clob_v2','m','a','merge',1,10000,10000,0,'other','hash','z')""")
        protected_id=100
    elif table=='collateral_ledger_entries':
        protected_id=db.execute("select id from collateral_ledger_entries where reference_type='reserve_event' order by id limit 1").fetchone()[0]
        db.execute("""insert into collateral_ledger_entries(id,engine_key,entry_type,amount_micro,reference_type,reference_id,created_at)
          values (999,'collateralized_clob_v2','merge_account_credit',10000,'reserve_event','101','z')""")
    else:
        protected_id=db.execute("select id from demo_audit_events where reference_type='reserve_event'").fetchone()[0]
        from app.storage import insert_audit_event
        insert_audit_event(db,event_type='unrelated',reference_type='reserve_event',reference_id='101',after={})
    db.commit()
    other_id=db.execute(f'select max(id) from {table}').fetchone()[0]
    assert other_id!=protected_id
    before=list(db.iterdump())
    with pytest.raises(sqlite3.IntegrityError,match='v6 split evidence immutable'):
        db.execute(f'update or replace {table} set id=? where id=?',(protected_id,other_id))
    db.rollback()
    assert list(db.iterdump())==before


from app.v2_three_mode_merge_v6 import merge_complete_sets_v6
from app.storage import verify_audit_chain


def _call_merge(db, **kw):
    args = dict(participant_id='p', account_id='a', market_id='m', generation_id='g', quantity=1, idempotency_key='merge-one', request_id='merge-request')
    args.update(kw)
    return merge_complete_sets_v6(db, **args)


def test_merge_writer_commit_replay_reopen(db):
    _writer_seed(db, opening=30000, available=30000)
    _call_split(db, quantity=3)
    first = _call_merge(db)
    second = _call_merge(db, quantity=2, idempotency_key='merge-two')
    assert first['event_type'] == second['event_type'] == 'merge'
    assert not first['idempotent_replay'] and not second['idempotent_replay']
    assert balances(db) == ((30000,0,3),(0,0,3),[('YES',0,0,3),('NO',0,0,3)])
    other = sqlite3.connect(db.execute('pragma database_list').fetchone()[2])
    try:
        other.row_factory = sqlite3.Row; other.execute('pragma foreign_keys=on')
        validate_v6_schema(other)
        assert _call_merge(other)['idempotent_replay']
        assert _call_merge(other, quantity=2, idempotency_key='merge-two')['idempotent_replay']
        assert _call_split(other, quantity=3)['idempotent_replay']
        assert other.total_changes == 0
        assert verify_audit_chain(other)['integrity_status'] == 'verified'
        assert other.execute('select count(*) from v4_history_event').fetchone()[0] == 15
    finally: other.close()


@pytest.mark.parametrize('kwargs,code', [({'participant_id':'q'},'account_owner_conflict'), ({'generation_id':'missing'},'generation_invalid'), ({'quantity':2},'insufficient_yes_shares'), ({'quantity':True},'invalid_quantity'), ({'quantity':922337203685478},'integer_overflow'), ({'idempotency_key':'split-one'},'idempotency_conflict')])
def test_merge_writer_invalid_inputs(db, kwargs, code):
    _writer_seed(db); _call_split(db)
    before = list(db.iterdump())
    with pytest.raises(ValueError, match=code): _call_merge(db, **kwargs)
    assert not db.in_transaction and list(db.iterdump()) == before


@pytest.mark.parametrize('kwargs,code', [({'missing':5},'history_bucket_invalid'), ({'position_value':2,'market_sets':1},'invariant_violation'), ({'opening':9223372036854775807,'available':9223372036854775807,'position_value':1,'market_sets':1},'integer_overflow')])
def test_merge_writer_invalid_financial_state(db, kwargs, code):
    _writer_seed(db, **kwargs)
    before = list(db.iterdump())
    with pytest.raises(ValueError, match=code): _call_merge(db, quantity=2 if code=='invariant_violation' else 1)
    assert not db.in_transaction and list(db.iterdump()) == before


def test_merge_writer_frozen_market(db):
    _writer_seed(db); _call_split(db)
    db.execute("update collateral_markets set status='frozen' where market_id='m'"); db.commit()
    before = list(db.iterdump())
    with pytest.raises(ValueError, match='market_not_open'): _call_merge(db)
    assert list(db.iterdump()) == before


def test_merge_writer_empty_audit(db):
    seed(db, position_value=1, market_sets=1)
    before = list(db.iterdump())
    with pytest.raises(ValueError, match='audit_invalid'): _call_merge(db)
    assert list(db.iterdump()) == before


def test_merge_writer_locked_shares_and_sell_interoperation(db):
    from app.v2_three_mode_reserve_v6 import reserve_sell_collateral_v6
    from app.v2_three_mode_release_v6 import release_sell_collateral_v6
    _writer_seed(db, opening=20000, available=20000)
    db.execute("insert into v4_history_bucket(bucket_id,generation_id,kind,account_id,market_id,outcome,opening_value,origin) values (6,'g','SHARE_LOCKED','a','m','YES',0,'checkpoint')"); db.commit()
    _call_split(db, quantity=2)
    args = dict(participant_id='p', account_id='a', market_id='m', outcome='YES', generation_id='g', quantity=1, limit_price_micro=5000, idempotency_key='sell-one')
    reserved = reserve_sell_collateral_v6(db, **args)
    before = list(db.iterdump())
    with pytest.raises(ValueError, match='locked_shares_present'): _call_merge(db, quantity=2)
    assert list(db.iterdump()) == before
    _call_merge(db)
    assert balances(db)[2] == [('YES',0,1,3),('NO',1,0,2)]
    release_sell_collateral_v6(db, reservation_id=reserved['reservation_id'], reason='cancelled', participant_id='p', idempotency_key='release-one')
    _call_merge(db, idempotency_key='merge-two')
    assert _call_merge(db)['idempotent_replay']
    assert _call_split(db, quantity=2)['idempotent_replay']
    assert reserve_sell_collateral_v6(db, **args)['idempotent_replay']


def test_merge_writer_midflight_failure(db, monkeypatch):
    import app.v2_three_mode_split_v6 as writer
    _writer_seed(db); _call_split(db)
    before = list(db.iterdump())
    def fail(*args, **kwargs): raise RuntimeError('injected audit failure')
    monkeypatch.setattr(writer, 'insert_audit_event', fail)
    with pytest.raises(RuntimeError, match='injected'): _call_merge(db)
    assert not db.in_transaction and list(db.iterdump()) == before


@pytest.mark.parametrize('same_key', [True, False])
def test_merge_writer_concurrent_connections(db, same_key):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    _writer_seed(db); _call_split(db)
    path = db.execute('pragma database_list').fetchone()[2]
    barrier = Barrier(2)
    def run(key):
        c = sqlite3.connect(path, timeout=10)
        c.row_factory = sqlite3.Row; c.execute('pragma foreign_keys=on')
        try:
            barrier.wait(timeout=10)
            try:
                result = _call_merge(c, idempotency_key=key)
                return 'replay' if result['idempotent_replay'] else 'committed'
            except ValueError as exc: return str(exc)
        finally: c.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        a=pool.submit(run,'one'); b=pool.submit(run,'one' if same_key else 'two')
        assert sorted([a.result(timeout=20),b.result(timeout=20)]) == ['committed','replay' if same_key else 'insufficient_yes_shares']
    assert db.execute("select count(*) from reserve_events where event_type='merge'").fetchone()[0] == 1
    assert balances(db) == ((10000,0,2),(0,0,2),[('YES',0,0,2),('NO',0,0,2)])


def test_merge_writer_commit_failure(db):
    _writer_seed(db); _call_split(db)
    class FailingCommit(sqlite3.Connection):
        def commit(self): raise sqlite3.OperationalError('injected commit failure')
    c=sqlite3.connect(db.execute('pragma database_list').fetchone()[2],factory=FailingCommit)
    c.row_factory=sqlite3.Row; c.execute('pragma foreign_keys=on')
    before=list(db.iterdump())
    try:
        with pytest.raises(sqlite3.OperationalError,match='injected commit failure'): _call_merge(c)
        assert not c.in_transaction
    finally: c.close()
    assert list(db.iterdump()) == before
    assert not _call_merge(db)['idempotent_replay']


def test_merge_writer_wrong_manifest(db, monkeypatch):
    import app.v2_three_mode_split_v6 as writer
    _writer_seed(db); _call_split(db)
    real=writer._evidence
    def wrong(*args,**kwargs):
        if kwargs['finalized']: return None,None
        op,_=real(*args,**kwargs)
        return op,'f'*64
    with monkeypatch.context() as m:
        m.setattr(writer,'_evidence',wrong)
        _call_merge(db)
    before=list(db.iterdump())
    with pytest.raises(ValueError,match='manifest_invalid'): _call_merge(db)
    assert list(db.iterdump())==before
