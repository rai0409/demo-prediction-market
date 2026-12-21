"""Trusted static-scope BUY lifecycle and independent evidence verification."""
import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest
from app.collateral_ledger import CollateralLedgerError
from app.storage import connect
from app.v2_three_mode_buy_v6 import reserve_buy_collateral_v6, release_buy_collateral_v6
from app.v2_three_mode_reconciliation_v6 import verify_v6_reconciliation
from test_v2_three_mode_reconciliation_v6 import funded, tamper, buy_fixture


def args(data, **overrides):
    _,people,accounts,markets=data
    return dict(participant_id=people[0],account_id=accounts[0],market_id=markets[0],
                generation_id='recon-g',outcome='YES',quantity=2,limit_price_micro=4000,
                idempotency_key='reserve-buy',request_id='request-reserve') | overrides


def reserve(data, **overrides):
    return reserve_buy_collateral_v6(data[0], **args(data,**overrides))


def release(data, r, **overrides):
    return release_buy_collateral_v6(data[0], **(dict(reservation_id=r['reservation_id'],reason='cancelled',participant_id=data[1][0],idempotency_key='release-buy',request_id='request-release') | overrides))


def balances(data):
    return tuple(data[0].execute('select available_micro,locked_micro,version from point_accounts where account_id=?',(data[2][0],)).fetchone())


def verified(c):
    result=verify_v6_reconciliation(c)
    assert result['supported_reconciliation_status']=='verified', result
    assert result['full_reconciliation_status']=='not_verified'


@pytest.mark.parametrize('reason',['cancelled','rejected'])
def test_buy_roundtrip_reopen_replay(funded,reason):
    c,*_=funded; initial=balances(funded)
    r=reserve(funded); assert not r['idempotent_replay']; assert r['collateral_amount']==8000
    assert balances(funded)==(22000,8000,initial[2]+1)
    verified(c)
    auth={} if reason=='cancelled' else dict(reason=reason,participant_id=None,admin_authorized=True)
    x=release(funded,r,**auth); assert x['status']=='released' and not x['idempotent_replay']
    assert balances(funded)==(30000,0,initial[2]+2)
    verified(c)
    reserve(funded,idempotency_key='later',quantity=1,outcome='NO')
    from pathlib import Path
    path=Path(c.execute('pragma database_list').fetchone()[2]); before=path.read_bytes()
    reopened=connect(str(path))
    try:
        data=(reopened,*funded[1:]); assert reserve(data)['idempotent_replay']; assert release(data,r,**auth)['idempotent_replay']
        assert reopened.total_changes==0
    finally: reopened.close()
    ro=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True);ro.execute('pragma foreign_keys=on');ro.execute('pragma query_only=on')
    try:
        verified(ro); assert ro.total_changes==0
    finally: ro.close()
    assert path.read_bytes()==before


@pytest.mark.parametrize('overrides,error',[
    (dict(quantity=True),'invalid_quantity'),(dict(quantity=0),'invalid_quantity'),(dict(quantity=1000001),'invalid_quantity'),
    (dict(limit_price_micro=True),'invalid_limit_price'),(dict(limit_price_micro=10001),'invalid_limit_price'),
    (dict(outcome='bad'),'invalid_input'),(dict(idempotency_key=' x'),'invalid_idempotency_key'),
    (dict(generation_id='missing'),'generation_invalid'),(dict(quantity=8),'insufficient_points'),
])
def test_buy_invalid_inputs(funded,overrides,error):
    c,*_=funded; before=list(c.iterdump())
    with pytest.raises(CollateralLedgerError,match=error): reserve(funded,**overrides)
    assert list(c.iterdump())==before and not c.in_transaction


def test_buy_owner_and_release_auth(funded):
    c,people,accounts,_=funded
    with pytest.raises(CollateralLedgerError,match='account_owner_conflict'): reserve(funded,account_id=accounts[1])
    r=reserve(funded); before=list(c.iterdump())
    for overrides,error in [(dict(participant_id=people[1]),'reservation_not_owned'),(dict(reason='rejected',participant_id=None),'admin_authorization_required'),(dict(reason='rejected',admin_authorized=True),'admin_authorization_required'),(dict(reason='expired'),'invalid_release_reason')]:
        with pytest.raises(CollateralLedgerError,match=error): release(funded,r,**overrides)
    assert list(c.iterdump())==before


def test_buy_conflict_and_double_release(funded):
    c,*_=funded; r=reserve(funded)
    with pytest.raises(CollateralLedgerError,match='idempotency_conflict'): reserve(funded,quantity=1)
    with pytest.raises(CollateralLedgerError,match='idempotency_conflict'): release(funded,r,idempotency_key='reserve-buy')
    release(funded,r); before=list(c.iterdump())
    with pytest.raises(CollateralLedgerError,match='invalid_reservation'): release(funded,r,idempotency_key='new-release')
    assert list(c.iterdump())==before


def test_buy_frozen_reserve_denied_release_allowed(funded):
    c,*_=funded; r=reserve(funded)
    c.execute('update collateral_markets set status=\'frozen\' where market_id=?',(funded[3][0],));c.commit()
    with pytest.raises(CollateralLedgerError,match='market_not_open'): reserve(funded,idempotency_key='new')
    assert reserve(funded)['idempotent_replay']
    assert release(funded,r)['status']=='released'
    verified(c)


@pytest.mark.parametrize('sql',[
    "update order_collateral_reservations set status='released',release_reason='cancelled',released_at='x',updated_at='x',version=1,remaining_collateral=0,released_collateral=collateral_amount",
    'update order_collateral_reservations set version=5',
    'delete from order_collateral_reservations',
    'insert or replace into order_collateral_reservations select * from order_collateral_reservations',
    "update order_collateral_events set idempotency_key='changed'",
    'insert or replace into order_collateral_events select * from order_collateral_events',
    'delete from order_collateral_ledger_entries',
])
def test_buy_finalized_protection(funded,sql):
    c,*_=funded; reserve(funded); before=list(c.iterdump())
    with pytest.raises(sqlite3.IntegrityError): c.execute(sql)
    c.rollback(); assert list(c.iterdump())==before; verified(c)


@pytest.mark.parametrize('terminal',[False,True])
def test_buy_idempotency_tamper_detected(funded,terminal):
    c,*_=funded; r=reserve(funded)
    if terminal: release(funded,r)
    tamper(c,"update order_collateral_events set idempotency_key='changed' where event_type='reserve'",tables=('order_collateral_events',))
    result=verify_v6_reconciliation(c)
    assert 'buy_evidence_invalid' in result['violation_codes'] and result['supported_reconciliation_status']=='failed'
    with pytest.raises(CollateralLedgerError,match='manifest_invalid'): reserve(funded,idempotency_key='changed')


def test_buy_no_digest_fallback(funded):
    c,*_=funded;reserve(funded)
    op,eid=c.execute('select operation_id,collateral_id from v4_history_operation').fetchone()
    rows=[tuple(h) for h in c.execute('select role,balance_before,delta,balance_after from v4_history_event order by event_seq')]
    old=hashlib.sha256(json.dumps([op,eid,rows],separators=(',',':')).encode()).hexdigest()
    tamper(c,'update v4_history_finalized set manifest_sha256=?',(old,),tables=('v4_history_finalized',))
    assert 'buy_evidence_invalid' in verify_v6_reconciliation(c)['violation_codes']
    with pytest.raises(CollateralLedgerError,match='manifest_invalid'): reserve(funded)


def test_buy_legacy_readonly_compatibility(funded):
    c,people,accounts,markets=funded
    buy_fixture(c,people[0],accounts[0],markets[0],key_prefix='old')
    verified(c)
    with pytest.raises(CollateralLedgerError,match='buy_format_invalid'): reserve(funded,idempotency_key='old-r',quantity=1,limit_price_micro=5000)
    rid=c.execute('select id from order_collateral_reservations').fetchone()[0]
    with pytest.raises(CollateralLedgerError,match='buy_format_invalid'): release(funded,dict(reservation_id=rid))
    verified(c)


def test_point_account_version_tamper(funded):
    c,*_=funded; reserve(funded)
    tamper(c,'update point_accounts set version=version+1 where account_id=?',(funded[2][0],),tables=('point_accounts',))
    assert 'point_account_version_mismatch' in verify_v6_reconciliation(c)['violation_codes']


@pytest.mark.parametrize('release_mode',[False,True])
def test_buy_commit_failure(funded,release_mode):
    c,*_=funded; r=reserve(funded) if release_mode else None; before=list(c.iterdump())
    class FailingCommit(sqlite3.Connection):
        def commit(self): raise sqlite3.OperationalError('injected commit failure')
    f=sqlite3.connect(c.execute('pragma database_list').fetchone()[2],factory=FailingCommit)
    f.row_factory=sqlite3.Row; f.execute('pragma foreign_keys=on')
    try:
        with pytest.raises(sqlite3.OperationalError,match='injected commit failure'):
            release((f,*funded[1:]),r) if release_mode else reserve((f,*funded[1:]))
        assert not f.in_transaction
    finally: f.close()
    assert list(c.iterdump())==before; verified(c)


@pytest.mark.parametrize('same_key',[False,True])
@pytest.mark.parametrize('release_mode',[False,True])
def test_buy_concurrent(funded,same_key,release_mode):
    c,*_=funded; r=reserve(funded,quantity=6) if release_mode else None
    path=c.execute('pragma database_list').fetchone()[2]
    def worker(i):
        f=connect(path)
        try:
            data=(f,*funded[1:]); key='concurrent-'+str(0 if same_key else i)
            try:
                result=release(data,r,idempotency_key=key) if release_mode else reserve(data,quantity=6,idempotency_key=key)
                return 'replay' if result['idempotent_replay'] else 'committed'
            except CollateralLedgerError as exc: return str(exc)
        finally: f.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        result=list(pool.map(worker,range(2)))
    assert sorted(result)==sorted(['committed','replay' if same_key else 'invalid_reservation' if release_mode else 'insufficient_points'])
    verified(c)


def test_buy_finalized_ledger_alternate_reference_replacement(funded):
    c,*_=funded; reserve(funded); before=list(c.iterdump())
    from app.collateral_ledger import _insert_order_event
    r=c.execute('select * from order_collateral_reservations').fetchone()
    e=c.execute('select * from order_collateral_events').fetchone()
    c.execute('BEGIN IMMEDIATE')
    eid=_insert_order_event(c,r,'reserve',None,e['available_before'],e['available_after'],e['locked_before'],e['locked_after'],'orphan',e['payload_hash'],None,e['created_at'])
    cols=[x[1] for x in c.execute('pragma table_info(order_collateral_ledger_entries)')]
    selected=','.join('?' if x=='event_id' else x for x in cols)
    with pytest.raises(sqlite3.IntegrityError,match='immutable'):
        c.execute(f'insert or replace into order_collateral_ledger_entries({",".join(cols)}) select {selected} from order_collateral_ledger_entries limit 1',(eid,))
    c.rollback(); assert list(c.iterdump())==before; verified(c)


def test_buy_finalized_audit_alternate_reference_replacement(funded):
    c,*_=funded; reserve(funded); before=list(c.iterdump())
    cols=[x[1] for x in c.execute('pragma table_info(demo_audit_events)')]
    selected=','.join("'unrelated'" if x=='reference_type' else x for x in cols)
    with pytest.raises(sqlite3.IntegrityError,match='immutable'):
        c.execute(f"insert or replace into demo_audit_events({','.join(cols)}) select {selected} from demo_audit_events where event_type='v2_order_collateral_reserved'")
    c.rollback(); assert list(c.iterdump())==before; verified(c)


def test_buy_release_manifest_tamper(funded):
    c,*_=funded; r=reserve(funded); release(funded,r)
    tamper(c,"update order_collateral_events set idempotency_key='changed-release' where event_type='release'",tables=('order_collateral_events',))
    assert 'buy_evidence_invalid' in verify_v6_reconciliation(c)['violation_codes']
    with pytest.raises(CollateralLedgerError,match='manifest_invalid'): release(funded,r,idempotency_key='changed-release')
