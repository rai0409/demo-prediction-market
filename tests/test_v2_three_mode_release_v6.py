"""SELL release structural guards and trusted writer tests."""
import sqlite3

import pytest

from app.collateral_ledger import _insert_order_event, _payload_hash, _write_order_event
from app.storage import insert_audit_event, verify_audit_chain
from app.v2_three_mode_schema_v6 import validate_v6_schema
from test_v2_three_mode_reserve_v6 import call, setup
from test_v2_three_mode_schema_v6 import db, _step


def _position(db, outcome):
    return tuple(db.execute(
        "select available_shares,locked_shares,version from outcome_positions "
        "where account_id='a' and market_id='m' and outcome=?", (outcome,)
    ).fetchone())


def _stage(db, reason='cancelled', generation='g', outcome='YES', before=(1, 1), *, register=True):
    reservation = db.execute('select * from order_collateral_reservations where id=1').fetchone()
    available, locked = before
    payload = {'operation': 'order_collateral_cancel' if reason == 'cancelled' else 'order_collateral_reject',
               'reservation_id': reservation['id']}
    if reason == 'cancelled':
        payload['participant_id'] = reservation['participant_id']
    eid = _insert_order_event(db, reservation, 'release', reason, available, available+1,
                              locked, locked-1, 'release-one', _payload_hash(payload), 'release-request', 'later')
    db.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) "
               "values ('release-op',?,'order_collateral_event',?)", (generation, str(eid)))
    db.execute("insert into v4_history_context(operation_id,guard,source_id,account_id,market_id,reservation_id) "
               "values ('release-op',1,?,'a','m',1)", (eid,))
    if register:
        _step(db, 1, 'SELL_SHARE_PAIR', outcome=outcome, operation='release-op')
    return eid


def _update(db, outcome='YES', available=2, locked=0):
    db.execute("update outcome_positions set available_shares=?,locked_shares=?,version=version+1 "
               "where account_id='a' and market_id='m' and outcome=?", (available, locked, outcome))


@pytest.mark.parametrize('outcome', ['YES', 'NO'])
@pytest.mark.parametrize('reason', ['cancelled', 'rejected'])
def test_release_capture_but_incomplete_commit_rejected(db, outcome, reason):
    setup(db, outcome)
    call(db, outcome=outcome)
    before = list(db.iterdump())
    db.execute('BEGIN IMMEDIATE')
    _stage(db, reason, outcome=outcome)
    _update(db, outcome)
    assert _position(db, outcome) == (2, 0, 2)
    assert [tuple(x) for x in db.execute(
        "select role,balance_before,delta,balance_after from v4_history_event "
        "where operation_id='release-op' order by event_seq"
    )] == [('ORDER_AVAILABLE', 1, 1, 2), ('ORDER_LOCKED', 1, -1, 0)]
    with pytest.raises(sqlite3.IntegrityError, match='v6 share reserve context invalid'):
        _update(db, outcome)
    with pytest.raises(sqlite3.IntegrityError, match='v6 step context immutable'):
        db.execute("update v4_history_context set used=1 where operation_id='release-op'")
    with pytest.raises(sqlite3.IntegrityError, match='v6 finalized sell reservation immutable'):
        db.execute("update order_collateral_reservations set status='released',release_reason=?,remaining_collateral=0,"
                   "released_collateral=collateral_amount,version=1,updated_at='later',released_at='later' where id=1", (reason,))
    with pytest.raises(sqlite3.IntegrityError, match='v6 operation unavailable'):
        db.execute("insert into v4_history_finalized values ('release-op',?)", ('a'*64,))
    with pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY constraint failed'):
        db.commit()
    db.rollback()
    assert list(db.iterdump()) == before
    validate_v6_schema(db)
    assert call(db, outcome=outcome)['idempotent_replay']


def test_release_uses_live_tail_with_two_reserves(db):
    setup(db)
    call(db)
    call(db, idempotency_key='two', request_id='r2')
    before = list(db.iterdump())
    db.execute('BEGIN IMMEDIATE')
    _stage(db, before=(0, 2))
    _update(db, available=1, locked=1)
    assert _position(db, 'YES') == (1, 1, 3)
    db.rollback()
    assert list(db.iterdump()) == before


@pytest.mark.parametrize('case', ['wrong_generation', 'extra_source', 'wrong_outcome'])
def test_release_step_rejects_wrong_identity_or_duplicate_source(db, case):
    setup(db, 'NO')
    call(db)
    before = list(db.iterdump())
    db.execute('BEGIN IMMEDIATE')
    if case == 'wrong_generation':
        db.execute("insert into v4_history_generation values ('other',1,0,?,0,NULL,1)", ('b'*64,))
    elif case == 'extra_source':
        r = db.execute('select * from order_collateral_reservations where id=1').fetchone()
        _insert_order_event(db, r, 'release', 'cancelled', 1, 2, 1, 0, 'extra', 'hash', None, 'later')
    _stage(db, generation='other' if case == 'wrong_generation' else 'g',
           outcome='NO' if case == 'wrong_outcome' else 'YES', register=False)
    with pytest.raises(sqlite3.IntegrityError, match='v6 step source invalid'):
        _step(db, 1, 'SELL_SHARE_PAIR', outcome='NO' if case == 'wrong_outcome' else 'YES', operation='release-op')
    db.rollback()
    assert list(db.iterdump()) == before


def test_release_wrong_delta_and_manual_capture_rejected(db):
    setup(db)
    call(db)
    db.execute('BEGIN IMMEDIATE')
    _stage(db)
    with pytest.raises(sqlite3.IntegrityError, match='v6 share reserve context invalid'):
        _update(db, available=1, locked=1)
    with pytest.raises(sqlite3.IntegrityError, match='v6 share event invalid'):
        db.execute("insert into v4_history_event(generation_id,operation_id,bucket_id,role,balance_before,delta,balance_after) "
                   "values ('g','release-op',1,'ORDER_AVAILABLE',1,1,2)")
    assert db.execute("select count(*) from v4_history_event where operation_id='release-op'").fetchone()[0] == 0
    db.rollback()


def _release_reservation(db, reason='cancelled', extra=''):
    db.execute("update order_collateral_reservations set status='released',release_reason=?,remaining_collateral=0,"
               "released_collateral=collateral_amount,version=1,updated_at='later',released_at='later'" + extra + " where id=1", (reason,))


def _release_evidence(db, eid, reason):
    r = db.execute('select * from order_collateral_reservations where id=1').fetchone()
    e = db.execute('select * from order_collateral_events where id=?', (eid,)).fetchone()
    _write_order_event(db, r, 'release', reason, e['available_before'], e['available_after'],
                       e['locked_before'], e['locked_after'], e['idempotency_key'], e['payload_hash'],
                       e['request_id'], e['created_at'], event_id=eid)
    after = {k:r[k] for k in ('market_id','side','outcome','quantity','limit_price_micro','collateral_type','collateral_amount','status','release_reason')}
    insert_audit_event(db, event_type='v2_order_collateral_cancelled' if reason=='cancelled' else 'v2_order_collateral_rejected',
                       user_id=r['participant_id'],request_id=e['request_id'],reference_type='order_collateral_reservation',
                       reference_id=str(r['id']),after=after,note='v2 order collateral released')


@pytest.mark.parametrize('outcome', ['YES','NO'])
@pytest.mark.parametrize('reason', ['cancelled','rejected'])
def test_structural_release_finalize_and_reopen(db, outcome, reason):
    setup(db, outcome); call(db, outcome=outcome)
    db.execute('BEGIN IMMEDIATE')
    eid = _stage(db, reason, outcome=outcome)
    _update(db, outcome)
    db.execute("update v6_history_step set used=1 where operation_id='release-op'")
    _release_reservation(db, reason)
    _release_evidence(db, eid, reason)
    assert verify_audit_chain(db)['integrity_status']=='verified'
    db.execute("update v4_history_context set used=1 where operation_id='release-op'")
    # SQL structure only; the future writer computes the canonical manifest.
    db.execute("insert into v4_history_finalized values ('release-op',?)", ('a'*64,))
    db.execute("delete from v6_history_step where operation_id='release-op'")
    db.execute("delete from v4_history_context where operation_id='release-op'")
    validate_v6_schema(db); db.commit()
    other=sqlite3.connect(db.execute('pragma database_list').fetchone()[2]); other.row_factory=sqlite3.Row
    try:
        other.execute('pragma foreign_keys=on'); validate_v6_schema(other)
        assert _position(other,outcome)==(2,0,2)
        assert tuple(other.execute('select status,release_reason,version,remaining_collateral,released_collateral from order_collateral_reservations where id=1').fetchone())==('released',reason,1,0,1)
        assert verify_audit_chain(other)['integrity_status']=='verified'
        with pytest.raises(sqlite3.IntegrityError,match='v6 finalized sell reservation immutable'):
            _release_reservation(other,reason)
    finally: other.close()


def test_release_transition_requires_capture_and_consumption(db):
    setup(db); call(db); before=list(db.iterdump()); db.execute('BEGIN IMMEDIATE'); _stage(db)
    with pytest.raises(sqlite3.IntegrityError,match='v6 step consumption unavailable'):
        db.execute("update v6_history_step set used=1 where operation_id='release-op'")
    _update(db)
    with pytest.raises(sqlite3.IntegrityError,match='v6 finalized sell reservation immutable'):
        _release_reservation(db)
    db.execute("update v6_history_step set used=1 where operation_id='release-op'")
    for extra in (",participant_id='other'", ",created_at='different'", ",limit_price_micro=6000", ",id=2"):
        with pytest.raises(sqlite3.IntegrityError,match='v6 finalized sell reservation immutable'):
            _release_reservation(db,extra=extra)
    with pytest.raises(sqlite3.IntegrityError,match='v6 finalized sell reservation immutable'):
        _release_reservation(db,'rejected')
    _release_reservation(db)
    with pytest.raises(sqlite3.IntegrityError,match='FOREIGN KEY constraint failed'): db.commit()
    db.rollback(); assert list(db.iterdump())==before


@pytest.mark.parametrize('missing', ['ledger','audit','transition','context'])
def test_release_finalize_requires_all_structural_evidence(db, missing):
    setup(db); call(db); before=list(db.iterdump()); db.execute('BEGIN IMMEDIATE'); eid=_stage(db); _update(db)
    db.execute("update v6_history_step set used=1 where operation_id='release-op'")
    if missing!='transition': _release_reservation(db)
    _release_evidence(db,eid,'cancelled')
    if missing=='ledger': db.execute("delete from order_collateral_ledger_entries where event_id=? and balance_bucket='locked'",(eid,))
    if missing=='audit': db.execute("delete from demo_audit_events where event_type='v2_order_collateral_cancelled'")
    if missing!='context': db.execute("update v4_history_context set used=1 where operation_id='release-op'")
    with pytest.raises(sqlite3.IntegrityError,match='v6 operation unavailable'):
        db.execute("insert into v4_history_finalized values ('release-op',?)", ('a'*64,))
    with pytest.raises(sqlite3.IntegrityError,match='v6 step removal unavailable'):
        db.execute("delete from v6_history_step where operation_id='release-op'")
    db.rollback(); assert list(db.iterdump())==before


# Trusted writer tests, distinct from structural SQL checks.
from app.v2_three_mode_release_v6 import release_sell_collateral_v6


def release(db, **kwargs):
    args = dict(reservation_id=1, reason='cancelled', participant_id='p', idempotency_key='release-one', request_id='release-request')
    args.update(kwargs)
    return release_sell_collateral_v6(db, **args)


def _digest(db, eid):
    return db.execute("select f.manifest_sha256 from v4_history_operation o join v4_history_finalized f using(operation_id) where o.collateral_id=?", (eid,)).fetchone()[0]


@pytest.mark.parametrize('outcome', ['YES', 'NO'])
@pytest.mark.parametrize('reason', ['cancelled', 'rejected'])
def test_writer_release_commit_replay_reopen(db, outcome, reason):
    setup(db, outcome); call(db, outcome=outcome)
    original = _digest(db, 1)
    args = dict(reason=reason, participant_id='p' if reason=='cancelled' else None, admin_authorized=reason=='rejected')
    result = release(db, **args)
    assert result['status']=='released' and result['release_reason']==reason and not result['idempotent_replay']
    assert _position(db, outcome)==(2,0,2)
    before = list(db.iterdump()); changes = db.total_changes
    assert release(db, **args)['idempotent_replay']
    assert call(db, outcome=outcome)['status']=='released'
    assert list(db.iterdump())==before and db.total_changes==changes and _digest(db,1)==original
    assert db.execute('select count(*) from v4_history_finalized').fetchone()[0]==2
    other = sqlite3.connect(db.execute('pragma database_list').fetchone()[2]); other.row_factory = sqlite3.Row
    try:
        other.execute('pragma foreign_keys=on'); validate_v6_schema(other)
        assert verify_audit_chain(other)['integrity_status']=='verified'
        assert release(other, **args)['idempotent_replay']
        assert call(other, outcome=outcome)['idempotent_replay']
        assert _position(other,outcome)==(2,0,2)
        assert other.total_changes==0
    finally: other.close()


def test_writer_two_reserves_and_later_movement(db):
    setup(db); call(db); call(db,idempotency_key='two',request_id='r2')
    assert _position(db,'YES')==(0,2,2)
    release(db); assert _position(db,'YES')==(1,1,3)
    release(db,reservation_id=2,idempotency_key='reject-two',reason='rejected',participant_id=None,admin_authorized=True)
    assert _position(db,'YES')==(2,0,4)
    call(db,idempotency_key='three',request_id='r3')
    before=list(db.iterdump()); changes=db.total_changes
    assert release(db)['idempotent_replay'] and call(db)['status']=='released'
    assert list(db.iterdump())==before and changes==db.total_changes
    assert _position(db,'YES')==(1,1,5)


@pytest.mark.parametrize('kwargs,code', [
    ({'participant_id':'q'},'reservation_not_owned'),
    ({'reason':'rejected','participant_id':None},'admin_authorization_required'),
    ({'reason':'rejected','admin_authorized':True},'admin_authorization_required'),
    ({'reason':'other'},'invalid_release_reason'),
    ({'reservation_id':True},'invalid_reservation_id'),
    ({'reservation_id':999},'reservation_missing'),
    ({'idempotency_key':'one'},'idempotency_conflict'),
])
def test_writer_invalid_release_no_mutation(db, kwargs, code):
    setup(db); call(db); before=list(db.iterdump())
    with pytest.raises(ValueError, match=code): release(db, **kwargs)
    assert list(db.iterdump())==before and not db.in_transaction


def test_writer_frozen_and_terminal_conflicts(db):
    setup(db); call(db)
    db.execute("update collateral_markets set status='frozen' where market_id='m'"); db.commit()
    release(db); before=list(db.iterdump())
    with pytest.raises(ValueError,match='reservation_lifecycle_invalid'): release(db,idempotency_key='new')
    with pytest.raises(ValueError,match='idempotency_conflict'): release(db,reason='rejected',participant_id=None,admin_authorized=True)
    assert list(db.iterdump())==before


@pytest.mark.parametrize('failure', ['ledger','commit','audit'])
def test_writer_release_atomic_failure(db, monkeypatch, failure):
    import app.v2_three_mode_release_v6 as writer
    setup(db); call(db); before=list(db.iterdump())
    target=db; code='ledger_invalid'
    if failure=='ledger': monkeypatch.setattr(writer,'_write_order_event',lambda *a,**k: None)
    elif failure=='audit':
        monkeypatch.setattr(writer,'insert_audit_event',lambda *a,**k: None); code='audit_invalid'
    else:
        class CommitFailure:
            def __getattr__(self,name): return getattr(db,name)
            def commit(self): raise sqlite3.OperationalError('injected commit failure')
        target=CommitFailure(); code='injected commit failure'
    with pytest.raises((ValueError,sqlite3.OperationalError),match=code): release(target)
    assert list(db.iterdump())==before and not db.in_transaction


def test_writer_rejects_broken_audit(db):
    setup(db); call(db)
    db.execute("update demo_audit_events set note='broken' where event_type='fixture_checkpoint'"); db.commit()
    before=list(db.iterdump())
    with pytest.raises(ValueError, match='audit_invalid'): release(db)
    assert list(db.iterdump())==before


@pytest.mark.parametrize('kind', ['ledger','history','manifest'])
def test_both_replays_reject_corrupt_release(db,kind):
    from app.v2_three_mode_schema_v6 import TRIGGERS
    setup(db); call(db); release(db)
    if kind=='ledger':
        name='v4_final_order_ledger_no_update'; sql="update order_collateral_ledger_entries set request_id='wrong' where event_id=2 and balance_bucket='available'"
    elif kind=='history':
        name='v4_history_event_no_update'; sql="update v4_history_event set balance_before=0,delta=2 where operation_id=(select operation_id from v4_history_operation where collateral_id=2) and role='ORDER_AVAILABLE'"
    else:
        names=[n for n in TRIGGERS if 'BEFORE UPDATE ON v4_history_finalized' in TRIGGERS[n]]
        assert len(names)==1; name=names[0]; sql="update v4_history_finalized set manifest_sha256='"+'f'*64+"' where operation_id=(select operation_id from v4_history_operation where collateral_id=2)"
    db.execute('drop trigger '+name); db.execute(sql); db.execute(TRIGGERS[name]); db.commit(); before=list(db.iterdump())
    for replay in (release,call):
        with pytest.raises(ValueError,match=kind+'_invalid'): replay(db)
    assert list(db.iterdump())==before


def test_writer_rejects_active_caller_transaction(db):
    setup(db); call(db); db.execute('BEGIN')
    with pytest.raises(ValueError,match='connection_invalid'): release(db)
    assert db.in_transaction
    db.rollback()


@pytest.mark.parametrize('kind', ['reserve_manifest','extra_release','tail','overflow'])
def test_writer_invalid_prerequisite(db,kind):
    from app.v2_three_mode_schema_v6 import TRIGGERS
    setup(db); call(db)
    if kind=='reserve_manifest':
        name='v4_history_finalized_no_update'; sql="update v4_history_finalized set manifest_sha256='"+'f'*64+"'"; code='manifest_invalid'
    elif kind=='extra_release':
        r=db.execute('select * from order_collateral_reservations where id=1').fetchone()
        _insert_order_event(db,r,'release','cancelled',1,2,1,0,'extra','bad',None,'later'); name=None; code='reservation_lifecycle_invalid'
    elif kind=='tail':
        name='v4_draft_outcome_positions_no_update'; sql="update outcome_positions set available_shares=2,locked_shares=0 where account_id='a'"; code='history_invalid'
    else:
        name='v4_draft_outcome_positions_no_update'; sql="update outcome_positions set version=9223372036854775807 where account_id='a'"; code='integer_overflow'
    if name:
        db.execute('drop trigger '+name); db.execute(sql); db.execute(TRIGGERS[name])
    db.commit(); before=list(db.iterdump())
    with pytest.raises(ValueError,match=code): release(db)
    assert list(db.iterdump())==before


@pytest.mark.parametrize('same_key',[True,False])
def test_writer_competing_release_connections(db,same_key):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    setup(db); call(db); path=db.execute('pragma database_list').fetchone()[2]; barrier=Barrier(2)
    def run(key):
        c=sqlite3.connect(path,timeout=10); c.row_factory=sqlite3.Row; c.execute('pragma foreign_keys=on')
        try:
            barrier.wait(timeout=10)
            try:
                r=release(c,idempotency_key=key)
                return 'replay' if r['idempotent_replay'] else 'committed'
            except ValueError as exc:
                return str(exc)
        finally: c.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1=pool.submit(run,'first'); f2=pool.submit(run,'first' if same_key else 'second')
        results=sorted([f1.result(timeout=20),f2.result(timeout=20)])
    assert results==['committed','replay' if same_key else 'reservation_lifecycle_invalid']
    assert _position(db,'YES')==(2,0,2)
    assert db.execute("select count(*) from order_collateral_events where event_type='release'").fetchone()[0]==1
    validate_v6_schema(db)


def test_writer_rejects_linked_legacy_reservation(db):
    setup(db); call(db)
    # Ordinary SQL must reject the invalid legacy link. Deliberately bypass
    # only this guard in the isolated fixture, then restore the fingerprint
    # to exercise the writer defense in depth.
    from app.v2_three_mode_schema_v6 import TRIGGERS
    with pytest.raises(sqlite3.IntegrityError,match="v6 order staging invalid"):
        db.execute("""insert into v2_orders(id,reservation_id,engine_key,account_id,participant_id,market_id,side,outcome,quantity,filled_quantity,unfilled_quantity,fill_count,limit_price_micro,status,priority_seq,created_at_us,updated_at_us,version)
            values (1,1,'collateralized_clob_v2','a','p','m','SELL','YES',1,0,1,0,5000,'OPEN',1,1,1,0)""")
    db.execute("DROP TRIGGER v6_order_insert_guard")
    db.execute("""insert into v2_orders(id,reservation_id,engine_key,account_id,participant_id,market_id,side,outcome,quantity,filled_quantity,unfilled_quantity,fill_count,limit_price_micro,status,priority_seq,created_at_us,updated_at_us,version)
        values (1,1,'collateralized_clob_v2','a','p','m','SELL','YES',1,0,1,0,5000,'OPEN',1,1,1,0)""")
    db.execute(TRIGGERS["v6_order_insert_guard"])
    db.commit(); before=list(db.iterdump())
    with pytest.raises(ValueError,match='reservation_linked'): release(db)
    assert list(db.iterdump())==before


def test_terminal_reserve_replay_rejects_wrong_generation(db):
    setup(db); call(db); release(db)
    db.execute("insert into v4_history_generation values ('other',1,0,?,0,NULL,1)",('b'*64,)); db.commit()
    before=list(db.iterdump())
    with pytest.raises(ValueError,match='history_invalid'): call(db,generation_id='other')
    assert list(db.iterdump())==before
