"""Stage A: isolated funded checkpoint and negative tests."""
import sqlite3
import pytest
from app.collateral_ledger import bootstrap_v2_point_supply, allocate_v2_points_to_participant, create_collateral_market, verify_collateral_invariants
from app.storage import DEMO_USER_ID, connect, init_db, store_markets
from app.v2_three_mode_schema_v6 import TABLES, INDEXES, TRIGGERS, validate_v6_schema
from app.v2_three_mode_reconciliation_v6 import checkpoint_digest_v6, verify_v6_balances_checkpoint
from app.v2_three_mode_split_v6 import split_complete_sets_v6
from app.v2_three_mode_merge_v6 import merge_complete_sets_v6
from app.v2_three_mode_reserve_v6 import reserve_sell_collateral_v6
from app.v2_three_mode_release_v6 import release_sell_collateral_v6


def seed_checkpoint(path, *, allocation=30000):
    """Build a new disposable fixture, not an operational migration."""
    c = connect(str(path))
    try:
        init_db(c)
        markets = [
            dict(market_id=m, source='sample', question=f'Fixture {m}?',
                 outcomes=['YES', 'NO'], probabilities={'YES': 0.5, 'NO': 0.5},
                 fetched_at='2026-11-28T00:00:00Z', data_source_status='sample')
            for m in ('recon-m1', 'recon-m2')
        ]
        assert len(markets) == 2
        store_markets(c, markets)
        ids = [m['market_id'] for m in markets]
        c.execute("insert into demo_users(user_id,balance) values ('recon-second',0)")
        c.commit()
        bootstrap_v2_point_supply(c, amount_micro=max(100000, 2*allocation), idempotency_key='recon-bootstrap')
        people = (DEMO_USER_ID, 'recon-second')
        accounts = [allocate_v2_points_to_participant(c, participant_id=p, amount_micro=allocation, idempotency_key='allocate-'+p)['destination_account_id'] for p in people]
        for m in ids:
            create_collateral_market(c, market_id=m)
            for a in accounts:
                for o in ('YES','NO'):
                    c.execute('insert into outcome_positions(account_id,market_id,outcome,updated_at) values (?,?,?,?)', (a,m,o,'fixture'))
        c.commit()
        assert verify_collateral_invariants(c)['integrity_status'] == 'verified'
        boundary = c.execute('select id,event_hash from demo_audit_events order by id desc limit 1').fetchone()
        rows = []
        for a,av,lk in c.execute('select account_id,available_micro,locked_micro from point_accounts'):
            rows.extend([('POINT_AVAILABLE',a,None,None,av),('POINT_LOCKED',a,None,None,lk)])
        for m,r,s in c.execute('select market_id,reserve_micro,net_complete_sets from market_reserves'):
            rows.extend([('MARKET_RESERVE',None,m,None,r),('MARKET_COMPLETE_SETS',None,m,None,s)])
        for a,m,o,av,lk in c.execute('select account_id,market_id,outcome,available_shares,locked_shares from outcome_positions'):
            rows.extend([('SHARE_AVAILABLE',a,m,o,av),('SHARE_LOCKED',a,m,o,lk)])
        c.execute('PRAGMA foreign_keys=OFF')
        for t in ('order_collateral_ledger_entries','order_collateral_events','order_collateral_reservations'): c.execute('DROP TABLE '+t)
        for sql in TABLES.values(): c.execute(sql)
        for sql in INDEXES.values(): c.execute(sql)
        for sql in TRIGGERS.values(): c.execute(sql)
        c.execute('insert into v2_priority_sequence values (1,0)')
        c.execute('insert into v4_history_generation values (?,?,?,?,?,?,1)', ('recon-g',1,len(rows),checkpoint_digest_v6('recon-g',rows),*boundary))
        c.executemany("insert into v4_history_bucket(generation_id,kind,account_id,market_id,outcome,opening_value,origin) values ('recon-g',?,?,?,?,?,'checkpoint')", rows)
        c.execute('PRAGMA user_version=6'); c.commit(); c.execute('PRAGMA foreign_keys=ON')
        validate_v6_schema(c)
        return c,people,accounts,ids
    except BaseException:
        c.close(); raise


@pytest.fixture
def funded(tmp_path):
    c,*rest=seed_checkpoint(tmp_path/'recon.sqlite')
    yield c,*rest
    c.close()


def check(c,code=None):
    before=c.total_changes,list(c.iterdump())
    r=verify_v6_balances_checkpoint(c)
    assert (c.total_changes,list(c.iterdump()))==before and not c.in_transaction
    assert r['full_reconciliation_status']=='not_verified'
    assert r['stage_a_status']==('verified' if code is None else 'failed'),r
    assert not r['violation_codes'] if code is None else code in r['violation_codes'],r
    return r


def test_funded(funded):
    c,*_=funded
    r=check(c)
    assert (r['issued_micro'],r['account_micro'],r['reserve_micro'],r['market_count'],r['checkpoint_bucket_count'])==(100000,100000,0,2,26)


def test_round_trip(funded):
    c,people,accounts,markets=funded
    args=dict(participant_id=people[0],account_id=accounts[0],market_id=markets[0],generation_id='recon-g')
    split_complete_sets_v6(c,**args,quantity=3,idempotency_key='split')
    assert check(c)['reserve_micro']==30000
    r=reserve_sell_collateral_v6(c,**args,outcome='YES',quantity=1,limit_price_micro=5000,idempotency_key='sell')
    check(c)
    release_sell_collateral_v6(c,reservation_id=r['reservation_id'],reason='cancelled',participant_id=people[0],idempotency_key='release')
    check(c)
    merge_complete_sets_v6(c,**args,quantity=3,idempotency_key='merge')
    assert check(c)['reserve_micro']==0


@pytest.mark.parametrize('trigger,sql,code',[
 ('v4_point_reserve_guard','update point_accounts set available_micro=available_micro+1','global_point_conservation_failed'),
 ('v4_point_reserve_guard','update point_accounts set available_micro=available_micro-1,locked_micro=locked_micro+1','buy_locked_points_mismatch'),
 ('v4_draft_outcome_positions_no_update',"update outcome_positions set available_shares=1 where outcome='YES'",'yes_supply_mismatch'),
 ('v4_draft_outcome_positions_no_update',"update outcome_positions set available_shares=1 where outcome='NO'",'no_supply_mismatch'),
 ('v4_draft_outcome_positions_no_update',"update outcome_positions set locked_shares=1 where outcome='YES'",'sell_locked_shares_mismatch'),
 ('v4_history_generation_no_update','update v4_history_generation set checkpoint_count=0','checkpoint_digest_or_count_invalid'),
 ('v4_history_generation_no_update',"update v4_history_generation set checkpoint_sha256='"+'a'*64+"'",'checkpoint_digest_or_count_invalid'),
 ('v4_history_generation_no_update',"update v4_history_generation set audit_boundary_hash='invalid'",'checkpoint_audit_boundary_invalid'),
 ('v4_history_bucket_no_delete',"delete from v4_history_bucket where kind='POINT_LOCKED'",'checkpoint_bucket_coverage_invalid'),
 ('v4_history_bucket_no_update',"update v4_history_bucket set opening_value=opening_value+1 where kind='POINT_AVAILABLE'",'checkpoint_global_point_conservation_failed'),
 ('v4_draft_market_reserves_no_delete','delete from market_reserves','market_reserve_coverage_invalid'),
])
def test_corruption(funded,trigger,sql,code):
    c,*_=funded
    c.execute('drop trigger '+trigger); c.execute(sql); c.execute(TRIGGERS[trigger]); c.commit()
    validate_v6_schema(c); check(c,code)


def test_supply_mismatch(funded):
    c,*_=funded
    c.execute('update point_supply_state set issued_micro=issued_micro+1'); c.commit()
    check(c,'supply_source_mismatch')


def test_other_generation(funded):
    c,*_=funded
    c.execute("insert into v4_history_generation values ('other',1,0,?,0,null,1)",('a'*64,)); c.commit()
    check(c,'checkpoint_generation_invalid')


def test_idle_fk(funded):
    c,*_=funded
    c.execute('BEGIN'); assert verify_v6_balances_checkpoint(c)['violation_codes']==['idle_connection_required']; assert c.in_transaction
    c.rollback(); c.execute('pragma foreign_keys=off'); check(c,'foreign_keys_disabled')


def test_readonly(funded):
    c,*_=funded
    r=sqlite3.connect('file:'+c.execute('pragma database_list').fetchone()[2]+'?mode=ro',uri=True)
    try:
        r.execute('pragma foreign_keys=on'); check(r)
    finally: r.close()


def test_wrong_schema(funded):
    c,*_=funded
    c.execute('pragma user_version=5'); c.commit(); check(c,'schema_or_integrity_invalid')


def test_digest_order():
    rows=[('POINT_AVAILABLE','é',None,None,10),('MARKET_COMPLETE_SETS',None,'m',None,0)]
    assert checkpoint_digest_v6('g',rows)==checkpoint_digest_v6('g',rows[::-1])
    assert checkpoint_digest_v6('g',rows)!=checkpoint_digest_v6('g2',rows)
    assert checkpoint_digest_v6('g',rows)!=checkpoint_digest_v6('g',[(*rows[0][:4],11),rows[1]])


def test_checkpoint_fixed_vector():
    rows=[('POINT_AVAILABLE','é',None,None,10),('MARKET_COMPLETE_SETS',None,'m',None,0)]
    assert checkpoint_digest_v6('g',rows)=='a3ab6cf8aed6b6835ce96fcdb6bba2d2e27ea7f3881ff839b744cda07828b22d'


def test_multiple_accounts_and_markets(funded):
    c,people,accounts,markets=funded
    for i in range(2):
        split_complete_sets_v6(c,participant_id=people[i],account_id=accounts[i],market_id=markets[i],generation_id='recon-g',quantity=i+1,idempotency_key='split-'+str(i))
    r=check(c)
    assert (r['account_micro'],r['reserve_micro'])==(70000,30000)


# Stage B tests. The SQL fixture below deliberately exercises the historical
# BUY capture/finalize protocol; it is not a new public v6 BUY writer.
from app.v2_three_mode_reconciliation_v6 import verify_v6_operation_evidence
from app.v2_three_mode_schema_v4 import capture_buy_reservation
from app.collateral_ledger import _now, _payload_hash, _insert_order_event, _write_order_event
from app.storage import insert_audit_event


def check_b(c, code=None):
    old_factory = c.row_factory
    before = c.total_changes, list(c.iterdump())
    r = verify_v6_operation_evidence(c)
    assert c.row_factory is old_factory and not c.in_transaction
    assert (c.total_changes, list(c.iterdump())) == before
    assert r['stage_a_status'] == 'verified', r
    assert r['full_reconciliation_status'] == 'not_verified'
    assert r['stage_b_status'] == ('verified' if code is None else 'failed'), r
    assert not r['violation_codes'] if code is None else code in r['violation_codes'], r
    return r


def buy_fixture(c, participant, account, market, *, reason=None, fake_manifest=False, key_prefix='buy'):
    now = _now()
    c.execute('BEGIN IMMEDIATE')
    rid = c.execute("""insert into order_collateral_reservations(engine_key,account_id,participant_id,market_id,side,outcome,quantity,limit_price_micro,collateral_type,collateral_amount,status,created_at,updated_at,contract_version,remaining_collateral,consumed_collateral,released_collateral) values ('collateralized_clob_v2',?,?,?,'BUY','YES',1,5000,'point',5000,'reserved',?,?,1,5000,0,0)""", (account,participant,market,now,now)).lastrowid
    r = c.execute('select * from order_collateral_reservations where id=?',(rid,)).fetchone()
    before, locked = c.execute('select available_micro,locked_micro from point_accounts where account_id=?',(account,)).fetchone()
    payload = _payload_hash(dict(operation='order_collateral_reserve',participant_id=participant,market_id=market,side='BUY',outcome='YES',quantity=1,limit_price_micro=5000))
    eid = _insert_order_event(c,r,'reserve',None,before,before-5000,locked,locked+5000,key_prefix+'-r',payload,None,now)
    _write_order_event(c,r,'reserve',None,before,before-5000,locked,locked+5000,key_prefix+'-r',payload,None,now,event_id=eid)
    after = {k:r[k] for k in ('market_id','side','outcome','quantity','limit_price_micro','collateral_type','collateral_amount')}
    insert_audit_event(c,event_type='v2_order_collateral_reserved',user_id=participant,reference_type='order_collateral_reservation',reference_id=str(rid),after=dict(after,status='reserved'))
    capture_buy_reservation(c,eid,'recon-g'); c.commit()
    if reason is None:
        return
    now = _now(); c.execute('BEGIN IMMEDIATE')
    data = dict(operation='order_collateral_cancel' if reason=='cancelled' else 'order_collateral_reject',reservation_id=rid)
    if reason=='cancelled': data['participant_id']=participant
    payload = _payload_hash(data)
    eid = _insert_order_event(c,r,'release',reason,before-5000,before,locked+5000,locked,key_prefix+'-release',payload,None,now)
    op = 'fixture-'+key_prefix+'-release'
    c.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values (?,'recon-g','order_collateral_event',?)",(op,str(eid)))
    c.execute('insert into v4_history_context(operation_id,guard,source_id,account_id,market_id,reservation_id) values (?,1,?,?,?,?)',(op,eid,account,market,rid))
    c.execute('update point_accounts set available_micro=?,locked_micro=?,version=version+1,updated_at=? where account_id=?',(before,locked,now,account))
    c.execute("update order_collateral_reservations set status='released',release_reason=?,released_at=?,updated_at=?,version=version+1,remaining_collateral=0,released_collateral=collateral_amount where id=?",(reason,now,now,rid))
    _write_order_event(c,r,'release',reason,before-5000,before,locked+5000,locked,key_prefix+'-release',payload,None,now,event_id=eid)
    insert_audit_event(c,event_type='v2_order_collateral_'+reason,user_id=participant,reference_type='order_collateral_reservation',reference_id=str(rid),after=dict(after,status='released',release_reason=reason))
    current = c.execute('select * from order_collateral_reservations where id=?',(rid,)).fetchone()
    source = c.execute('select * from order_collateral_events where id=?',(eid,)).fetchone()
    history = c.execute('select * from v4_history_event where operation_id=? order by event_seq',(op,)).fetchall()
    digest = _payload_hash(dict(format='v5_release_manifest_v1',operation_id=op,source=dict(source),reservation=dict(current),history=[dict(h) for h in history]))
    c.execute('insert into v4_history_finalized values (?,?)',(op,'a'*64 if fake_manifest else digest))
    c.execute('delete from v4_history_context where operation_id=? and used=1',(op,)); c.commit()


def set_roundtrip(c, people, accounts, markets, *, reason='cancelled', release=True):
    args=dict(participant_id=people[0],account_id=accounts[0],market_id=markets[0],generation_id='recon-g')
    split_complete_sets_v6(c,**args,quantity=3,idempotency_key='b-split')
    r=reserve_sell_collateral_v6(c,**args,outcome='YES',quantity=1,limit_price_micro=5000,idempotency_key='b-sell')
    if release:
        auth=dict(participant_id=people[0]) if reason=='cancelled' else dict(admin_authorized=True)
        release_sell_collateral_v6(c,reservation_id=r['reservation_id'],reason=reason,idempotency_key='b-release',**auth)
        merge_complete_sets_v6(c,**args,quantity=3,idempotency_key='b-merge')


def test_b_opening(funded):
    c,*_=funded
    r=check_b(c)
    assert (r['operation_count'],r['history_event_count'])==(0,0)


@pytest.mark.parametrize('reason',['cancelled','rejected'])
def test_b_roundtrip(funded,reason):
    c,*rest=funded
    set_roundtrip(c,*rest,reason=reason)
    r=check_b(c)
    assert (r['operation_count'],r['history_event_count'])==(4,14)


def test_b_active_sell(funded):
    c,*rest=funded
    set_roundtrip(c,*rest,release=False)
    assert check_b(c)['operation_count']==2


@pytest.mark.parametrize('reason',[None,'cancelled','rejected'])
def test_b_legacy_buy(funded,reason):
    c,people,accounts,markets=funded
    buy_fixture(c,people[0],accounts[0],markets[0],reason=reason)
    assert check_b(c)['operation_count']==(1 if reason is None else 2)


def test_b_reject_placeholder_buy_manifest(funded):
    c,people,accounts,markets=funded
    buy_fixture(c,people[0],accounts[0],markets[0],reason='cancelled',fake_manifest=True)
    check_b(c,'buy_evidence_invalid')


def test_b_interleaved_operations(funded):
    c,people,accounts,markets=funded
    buy_fixture(c,people[1],accounts[1],markets[1],reason='rejected')
    set_roundtrip(c,people,accounts,markets)
    split_complete_sets_v6(c,participant_id=people[1],account_id=accounts[1],market_id=markets[1],generation_id='recon-g',quantity=2,idempotency_key='split-b-other')
    r=check_b(c)
    assert (r['operation_count'],r['history_event_count'],r['reserve_micro'])==(7,23,20000)


def tamper(c,sql,params=(),*,tables=()):
    # Deliberately model offline corruption and restore exact schema before check.
    triggers=[(r[0],r[1]) for r in c.execute("select name,sql from sqlite_master where type='trigger' and tbl_name in ("+','.join('?' for _ in tables)+')',tables)] if tables else []
    for name,_ in triggers: c.execute('drop trigger '+name)
    c.execute(sql,params)
    for _,ddl in triggers: c.execute(ddl)
    c.commit(); validate_v6_schema(c)


def test_b_balanced_live_corruption(funded):
    c,people,accounts,markets=funded
    tamper(c,'update point_accounts set available_micro=available_micro+case when account_id=? then 1 else -1 end where account_id in (?,?)',(accounts[0],*accounts),tables=('point_accounts',))
    check(c); check_b(c,'history_live_balance_mismatch')


def test_b_forged_checkpoint(funded):
    c,people,accounts,markets=funded
    # Change an otherwise balanced checkpoint and recompute its self digest.
    tamper(c,"update v4_history_bucket set opening_value=opening_value+case when account_id=? then 1 else -1 end where kind='POINT_AVAILABLE' and account_id in (?,?)",(accounts[0],*accounts),tables=('v4_history_bucket',))
    rows=c.execute('select kind,account_id,market_id,outcome,opening_value from v4_history_bucket').fetchall()
    tamper(c,'update v4_history_generation set checkpoint_sha256=?',(checkpoint_digest_v6('recon-g',rows),),tables=('v4_history_generation',))
    check(c); check_b(c,'opening_provenance_mismatch')


def test_b_precheckpoint_ledger_tamper(funded):
    c,*_=funded
    tamper(c,"update collateral_ledger_entries set amount_micro=amount_micro+1 where entry_type='bootstrap_issue'",tables=('collateral_ledger_entries',))
    check(c); check_b(c,'opening_ledger_invalid')


def test_b_precheckpoint_payload_tamper(funded):
    c,*_=funded
    tamper(c,"update point_allocation_events set payload_hash=? where id=1",('a'*64,),tables=('point_allocation_events',))
    check(c); check_b(c,'opening_allocation_invalid')


def test_b_audit_chain_tamper(funded):
    c,*_=funded
    tamper(c,"update demo_audit_events set note='corrupt' where id=1",tables=('demo_audit_events',))
    check(c); check_b(c,'audit_chain_invalid')


def test_b_orphan_audit_valid_chain(funded):
    c,*_=funded
    insert_audit_event(c,event_type='v2_complete_sets_split',reference_type='reserve_event',reference_id='999',after={'market_id':'recon-m1','quantity':1}); c.commit()
    check_b(c,'orphan_or_unsupported_audit_evidence')


def test_b_orphan_ledger(funded):
    c,*_=funded
    c.execute("insert into collateral_ledger_entries(engine_key,entry_type,amount_micro,reference_type,reference_id,created_at) values ('collateralized_clob_v2','bootstrap_issue',1,'point_supply_event','999','x')"); c.commit()
    check_b(c,'orphan_ledger_evidence')


@pytest.mark.parametrize('kind,code',[('manifest','complete_set_evidence_invalid'),('history','history_chain_invalid'),('ledger','complete_set_evidence_invalid'),('counter','complete_set_evidence_invalid')])
def test_b_complete_set_evidence_tamper(funded,kind,code):
    c,*rest=funded
    set_roundtrip(c,*rest)
    if kind=='manifest':
        tamper(c,"update v4_history_finalized set manifest_sha256=? where operation_id=(select operation_id from v4_history_operation where source_type='reserve_event' and reserve_id=1)",('a'*64,),tables=('v4_history_finalized',))
    elif kind=='history':
        tamper(c,'update v4_history_event set balance_before=balance_before+1,balance_after=balance_after+1 where event_seq=1',tables=('v4_history_event',))
    elif kind=='ledger':
        tamper(c,"update collateral_ledger_entries set amount_micro=amount_micro+1 where entry_type='split_account_debit'",tables=('collateral_ledger_entries',))
    else:
        tamper(c,'delete from v2_market_counter_evidence where reserve_event_id=1',tables=('v2_market_counter_evidence',))
    check(c); check_b(c,code)


def test_b_sell_manifest_tamper(funded):
    c,*rest=funded
    set_roundtrip(c,*rest)
    tamper(c,"update v4_history_finalized set manifest_sha256=? where operation_id=(select operation_id from v4_history_operation where source_type='order_collateral_event' and collateral_id=1)",('b'*64,),tables=('v4_history_finalized',))
    check_b(c,'sell_evidence_invalid')


def test_b_readonly_tuple_factory(funded):
    c,*rest=funded; set_roundtrip(c,*rest)
    path=c.execute('pragma database_list').fetchone()[2]
    r=sqlite3.connect('file:'+path+'?mode=ro',uri=True)
    try:
        r.execute('pragma foreign_keys=on'); assert check_b(r)['operation_count']==4
    finally: r.close()


def test_b_caller_transaction_not_ended(funded):
    c,*_=funded; c.execute('BEGIN'); r=verify_v6_operation_evidence(c)
    assert r['violation_codes']==['idle_connection_required'] and c.in_transaction
    c.rollback()


def test_b_boundary_cannot_cover_post_checkpoint_operation(funded):
    c,*rest=funded
    set_roundtrip(c,*rest)
    boundary=c.execute('select id,event_hash from demo_audit_events order by id desc limit 1').fetchone()
    tamper(c,'update v4_history_generation set audit_boundary_id=?,audit_boundary_hash=?',tuple(boundary),tables=('v4_history_generation',))
    check(c); check_b(c,'audit_source_invalid')


def test_b_buy_ledger_corruption(funded):
    c,people,accounts,markets=funded
    buy_fixture(c,people[0],accounts[0],markets[0])
    tamper(c,"update order_collateral_ledger_entries set request_id='corrupt' where balance_bucket='available'",tables=('order_collateral_ledger_entries',))
    check(c); check_b(c,'buy_evidence_invalid')


# Stage C: mixed, non-zero terminal balances with both active and released locks.
from app.v2_three_mode_reconciliation_v6 import verify_v6_reconciliation


def integrated_operations(c, people, accounts, markets):
    for i in range(2):
        args = dict(participant_id=people[i], account_id=accounts[i],
                    market_id=markets[i], generation_id='recon-g')
        prefix = 'integrated-'+str(i)
        split_complete_sets_v6(c, **args, quantity=3-i, idempotency_key=prefix+'-split')
        r = reserve_sell_collateral_v6(c, **args, outcome='YES', quantity=1,
                                      limit_price_micro=5000, idempotency_key=prefix+'-sell')
        auth = dict(participant_id=people[i]) if i == 0 else dict(admin_authorized=True)
        release_sell_collateral_v6(c, reservation_id=r['reservation_id'],
                                   reason='cancelled' if i == 0 else 'rejected',
                                   idempotency_key=prefix+'-release', **auth)
        merge_complete_sets_v6(c, **args, quantity=1, idempotency_key=prefix+'-merge')
        if i == 0:
            reserve_sell_collateral_v6(c, **args, outcome='YES', quantity=1,
                                       limit_price_micro=5000, idempotency_key=prefix+'-active-sell')
    from app.v2_three_mode_buy_v6 import reserve_buy_collateral_v6, release_buy_collateral_v6
    for i in range(2):
        r = reserve_buy_collateral_v6(c, participant_id=people[i], account_id=accounts[i], market_id=markets[i],
                                     generation_id='recon-g', outcome='YES', quantity=1, limit_price_micro=5000,
                                     idempotency_key='integrated-buy-'+str(i))
        if i==0:
            release_buy_collateral_v6(c, reservation_id=r['reservation_id'], reason='cancelled',
                                      participant_id=people[i], idempotency_key='integrated-buy-release')


def assert_integrated(c):
    r = verify_v6_reconciliation(c)
    assert r['supported_reconciliation_status'] == 'verified', r
    assert r['full_reconciliation_status'] == 'not_verified', r
    assert r['stage_a_status'] == r['stage_b_status'] == 'verified', r
    assert not r['violation_codes'], r
    assert (r['issued_micro'], r['burned_micro'], r['account_micro'], r['reserve_micro'],
            r['market_count'], r['checkpoint_bucket_count'], r['operation_count'],
            r['history_event_count']) == (100000, 0, 70000, 30000, 2, 26, 12, 36), r
    assert [tuple(x) for x in c.execute('select status,side,count(*) from order_collateral_reservations group by status,side order by status,side')] == [
        ('released','BUY',1), ('released','SELL',2), ('reserved','BUY',1), ('reserved','SELL',1)]
    assert [tuple(x) for x in c.execute('select reserve_micro,net_complete_sets from market_reserves order by market_id')] == [(20000,2),(10000,1)]
    assert c.execute('select sum(locked_micro) from point_accounts').fetchone()[0] == 5000
    assert c.execute('select sum(locked_shares) from outcome_positions').fetchone()[0] == 1
    return r


def test_c_integrated_readonly(funded):
    c,*rest = funded
    integrated_operations(c,*rest)
    from pathlib import Path
    path = Path(c.execute('pragma database_list').fetchone()[2])
    c.commit()
    before = path.read_bytes()
    r = sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)
    try:
        r.execute('pragma foreign_keys=on')
        r.execute('pragma query_only=on')
        assert_integrated(r)
        assert r.total_changes == 0 and not r.in_transaction and r.row_factory is None
    finally:
        r.close()
    assert path.read_bytes() == before


def test_c_integrated_tamper(funded):
    c,*rest = funded
    integrated_operations(c,*rest)
    assert_integrated(c)
    tamper(c, "update v4_history_finalized set manifest_sha256=? where operation_id=(select operation_id from v4_history_operation where source_type='reserve_event' and reserve_id=1)", ('a'*64,), tables=('v4_history_finalized',))
    r = verify_v6_reconciliation(c)
    assert r['stage_a_status'] == 'verified' and r['supported_reconciliation_status'] == 'failed'
    assert 'complete_set_evidence_invalid' in r['violation_codes']


def test_c_opening_and_scope(funded):
    c,*_ = funded
    r = verify_v6_reconciliation(c)
    assert r['supported_reconciliation_status'] == 'verified'
    assert r['full_reconciliation_status'] == 'not_verified'
    assert r['unsupported_scope'] == ['dynamic_checkpoints','post_checkpoint_supply_or_allocation','matching_and_consumption','market_settlement','populated_checkpoint_migration']
    c.execute('BEGIN')
    r = verify_v6_reconciliation(c)
    assert r['supported_reconciliation_status'] == 'failed' and c.in_transaction
    assert r['violation_codes'] == ['idle_connection_required']
    c.rollback()


def test_c_single_snapshot(funded, monkeypatch):
    import app.v2_three_mode_reconciliation_v6 as recon
    c,people,accounts,markets = funded
    c.execute('pragma journal_mode=wal')
    original = recon._verify_evidence
    writer = connect(c.execute('pragma database_list').fetchone()[2])
    def interleave(conn, *args):
        split_complete_sets_v6(writer, participant_id=people[0], account_id=accounts[0],
                               market_id=markets[0], generation_id='recon-g', quantity=1,
                               idempotency_key='snapshot-interleaved')
        return original(conn,*args)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(recon,'_verify_evidence',interleave)
            r = recon.verify_v6_reconciliation(c)
        assert r['supported_reconciliation_status'] == 'verified', r
        assert (r['operation_count'],r['reserve_micro']) == (0,0)
        r = recon.verify_v6_reconciliation(c)
        assert r['supported_reconciliation_status'] == 'verified', r
        assert (r['operation_count'],r['reserve_micro']) == (1,10000)
    finally:
        writer.close()


# NORMAL A4: mixed v1/v2 operations in one committed snapshot.
def a4_orders(c, people, accounts, markets, *, mixed=False):
    from unittest.mock import patch
    from app.v2_three_mode_orders_v6 import admit_order_isolated_v6, terminate_order_isolated_v6
    import time
    def args(i):
        return dict(participant_id=people[i], account_id=accounts[i], market_id=markets[0], generation_id='recon-g')
    split_complete_sets_v6(c, **args(0), quantity=2, idempotency_key='a4-split')
    if mixed:
        from app.v2_three_mode_buy_v6 import reserve_buy_collateral_v6, release_buy_collateral_v6
        buy_fixture(c, people[1], accounts[1], markets[0], reason='rejected', key_prefix='a4-legacy')
        b=reserve_buy_collateral_v6(c, **args(1), outcome='NO', quantity=1, limit_price_micro=2000, idempotency_key='a4-v1-buy')
        release_buy_collateral_v6(c,reservation_id=b['reservation_id'],reason='cancelled',participant_id=people[1],idempotency_key='a4-v1-buy-release')
        s=reserve_sell_collateral_v6(c, **args(0),outcome='NO',quantity=1,limit_price_micro=4000,idempotency_key='a4-v1-sell')
        release_sell_collateral_v6(c,reservation_id=s['reservation_id'],reason='rejected',admin_authorized=True,idempotency_key='a4-v1-sell-release')
    now=time.time_ns()//1000
    for side,i in [('BUY',1),('SELL',0)]:
        for reason in ('cancelled','rejected','expired',None):
            now+=2_000_000
            key='a4-'+side+'-'+str(reason)
            with patch('time.time_ns',return_value=now*1000):
                o=admit_order_isolated_v6(c,**args(i),side=side,outcome='YES',quantity=1,limit_price_micro=4000,idempotency_key=key,expires_at_us=now+1_000_000 if reason=='expired' else None)
            if reason is not None:
                auth={'cancelled':dict(participant_id=people[i],idempotency_key=key+'-terminal'),'rejected':dict(admin_authorized=True,idempotency_key=key+'-terminal'),'expired':{}}[reason]
                with patch('time.time_ns',return_value=(now+1_000_000)*1000):
                    terminate_order_isolated_v6(c,order_id=o['order_id'],generation_id='recon-g',reason=reason,**auth)
    if mixed:
        merge_complete_sets_v6(c,**args(0),quantity=1,idempotency_key='a4-merge')


def test_a4_mixed_readonly(funded):
    from pathlib import Path
    c,*rest=funded
    a4_orders(c,*rest,mixed=True)
    path=Path(c.execute('pragma database_list').fetchone()[2]); before=path.read_bytes()
    ro=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
    try:
        ro.execute('pragma foreign_keys=on'); ro.execute('pragma query_only=on')
        r=verify_v6_reconciliation(ro)
        assert r['supported_reconciliation_status']=='verified' and r['full_reconciliation_status']=='not_verified',r
        assert r['violation_codes']==[] and (r['operation_count'],r['history_event_count'])==(22,50),r
        assert (r['issued_micro'],r['account_micro'],r['reserve_micro'])==(100000,90000,10000)
        assert [tuple(x) for x in ro.execute('select contract_version,count(*) from order_collateral_reservations group by contract_version')]==[(1,3),(2,8)]
        assert ro.total_changes==0 and ro.row_factory is None and not ro.in_transaction
    finally: ro.close()
    assert path.read_bytes()==before


@pytest.fixture
def a4_open(funded):
    from app.v2_three_mode_orders_v6 import admit_order_isolated_v6
    c,people,accounts,markets=funded
    admit_order_isolated_v6(c,participant_id=people[0],account_id=accounts[0],market_id=markets[0],generation_id='recon-g',side='BUY',outcome='YES',quantity=1,limit_price_micro=4000,idempotency_key='a4-open')
    assert verify_v6_reconciliation(c)['supported_reconciliation_status']=='verified'
    return funded


@pytest.mark.parametrize('table,sql,code',[
    ('v2_priority_sequence','update v2_priority_sequence set last_value=2','order_priority_invalid'),
    ('v2_orders','delete from v2_orders','order_reservation_coverage_invalid'),
    ('v2_orders','update v2_orders set version=1','order_reservation_state_invalid'),
    ('v4_history_finalized',"update v4_history_finalized set manifest_sha256='"+'a'*64+"'",'order_evidence_invalid'),
    ('v2_command_results','delete from v2_command_results','command_coverage_invalid'),
    ('v2_command_results',"update v2_command_results set response_json='{}'",'order_evidence_invalid'),
    ('v2_command_results',"insert into v2_command_results(engine_key,actor_id,operation,idempotency_key,payload_hash,response_status,response_json,created_at_us) select engine_key,actor_id,operation,'orphan',payload_hash,response_status,response_json,created_at_us from v2_command_results",'command_coverage_invalid'),
    ('v2_orders',"update v2_orders set status='FILLED',filled_quantity=quantity,unfilled_quantity=0,fill_count=1,terminal_reason='fully_filled'",'matching_unsupported'),
    ('order_collateral_ledger_entries',"delete from order_collateral_ledger_entries where balance_bucket='locked'",'order_evidence_invalid'),
])
def test_a4_open_tamper(a4_open,table,sql,code):
    c,*_=a4_open
    tamper(c,sql,tables=(table,))
    before=c.total_changes,list(c.iterdump())
    r=verify_v6_reconciliation(c)
    assert r['supported_reconciliation_status']=='failed' and code in r['violation_codes'],r
    assert r['full_reconciliation_status']=='not_verified'
    assert (c.total_changes,list(c.iterdump()))==before and not c.in_transaction


@pytest.mark.parametrize('side,reason',[('BUY','cancelled'),('BUY','rejected'),('SELL','expired')])
def test_a4_terminal_manifest_tamper(funded,side,reason):
    c,*rest=funded
    a4_orders(c,*rest)
    assert verify_v6_reconciliation(c)['supported_reconciliation_status']=='verified'
    tamper(c,"update v4_history_finalized set manifest_sha256=? where operation_id=(select op.operation_id from v4_history_operation op join order_collateral_events e on e.id=op.collateral_id join order_collateral_reservations r on r.id=e.reservation_id where e.event_type='release' and r.side=? and e.release_reason=?)",('f'*64,side,reason),tables=('v4_history_finalized',))
    r=verify_v6_reconciliation(c)
    assert r['supported_reconciliation_status']=='failed' and 'order_evidence_invalid' in r['violation_codes'],r


def test_a4_single_snapshot(funded,monkeypatch):
    import app.v2_three_mode_reconciliation_v6 as recon
    from app.v2_three_mode_orders_v6 import admit_order_isolated_v6
    c,people,accounts,markets=funded
    c.execute('pragma journal_mode=wal')
    original=recon._verify_evidence
    writer=connect(c.execute('pragma database_list').fetchone()[2])
    def interleave(conn,*args):
        admit_order_isolated_v6(writer,participant_id=people[0],account_id=accounts[0],market_id=markets[0],generation_id='recon-g',side='BUY',outcome='YES',quantity=1,limit_price_micro=1000,idempotency_key='a4-interleave')
        return original(conn,*args)
    try:
        with monkeypatch.context() as m:
            m.setattr(recon,'_verify_evidence',interleave)
            r=recon.verify_v6_reconciliation(c)
        assert r['supported_reconciliation_status']=='verified' and r['operation_count']==0,r
        r=recon.verify_v6_reconciliation(c)
        assert r['supported_reconciliation_status']=='verified' and r['operation_count']==1,r
    finally: writer.close()
