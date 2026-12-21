"""Isolated v6 reconciliation stage A: balances and static opening checkpoint.

Stage A checks balances; stage B verifies supported operation evidence in the
same read snapshot. Stage C exposes the integrated static-scope result.
None is an initializer, migration, or trading gate.
BUY evidence uses an explicit operation-ID format discriminator; legacy
formats remain readable without fallback from a failed new-format digest.
Version 2 order lifecycle and isolated NORMAL fills are verified against
the static opening checkpoint and canonical per-operation evidence.
"""
from collections import Counter
import hashlib
import json
import sqlite3

from app.collateral_ledger import ENGINE_KEY, POINT_SCALE, SQLITE_INTEGER_MAX, _payload_hash, _treasury_account_id, _participant_account_id
from app.storage import verify_audit_chain
from app.v2_three_mode_reserve_v6 import _evidence as _sell_reserve_evidence
from app.v2_three_mode_release_v6 import _identity, _lifecycle, _release_evidence
from app.v2_three_mode_split_v6 import _evidence as _set_evidence
from app.v2_three_mode_schema_v6 import validate_v6_schema
from app.v2_three_mode_schema_v4 import point_order_payload_matches
from app.v2_three_mode_release_v5 import _audit as _buy_audit, _ledger as _buy_ledger
from app.v2_three_mode_buy_v6 import PREFIX as BUY_PREFIX, verify_buy_evidence_v6

from app.v2_three_mode_orders_v6 import (verify_order_admission_v6, _terminal_actor, _terminal_audit_payload, _normal_trade_evidence)

MAX = SQLITE_INTEGER_MAX


def _uint(value):
    if type(value) is not int or not 0 <= value <= MAX:
        raise ValueError('integer_invalid')
    return value


def _total(values):
    return _uint(sum(_uint(v) for v in values))


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def checkpoint_digest_v6(generation_id, buckets):
    """Hash [kind, account, market, outcome, opening] rows, sorted by key.

    New draft-v6 domain, deliberately distinct from v2 balance_checkpoint_v1.
    """
    rows = [list(row) for row in buckets]
    rows.sort(key=lambda row: _json(row[:4]).encode('utf-8'))
    return hashlib.sha256(_json(['v6_balance_checkpoint_v1', generation_id, rows]).encode('utf-8')).hexdigest()


def _rows(conn, sql):
    cur = conn.execute(sql)
    names = [d[0] for d in cur.description]
    return [dict(zip(names, row, strict=True)) for row in cur]


def _balances(conn, fail):
    live = {}
    accounts = {}
    markets = {}
    for a in _rows(conn, 'select * from point_accounts'):
        key = a['account_id']
        if a['engine_key'] != ENGINE_KEY:
            fail('account_engine_invalid')
        accounts[key] = a
        _uint(a['version'])
        for kind, field in [('POINT_AVAILABLE', 'available_micro'), ('POINT_LOCKED', 'locked_micro')]:
            live[kind, key, None, None] = _uint(a[field])
    for m in _rows(conn, 'select * from collateral_markets'):
        key = m['market_id']
        markets[key] = m
        if m['engine_key'] != ENGINE_KEY or m['point_scale'] != POINT_SCALE:
            fail('market_engine_invalid')
        if m['status'] not in ('draft', 'open', 'frozen', 'closed'):
            fail('market_settlement_unsupported')
        _uint(m['version'])
    reserves = _rows(conn, 'select * from market_reserves')
    if {r['market_id'] for r in reserves} != set(markets):
        fail('market_reserve_coverage_invalid')
    for r in reserves:
        _uint(r['version'])
        for kind, field in [('MARKET_RESERVE', 'reserve_micro'), ('MARKET_COMPLETE_SETS', 'net_complete_sets')]:
            live[kind, None, r['market_id'], None] = _uint(r[field])
    for p in _rows(conn, 'select * from outcome_positions'):
        a, m, o = (p[k] for k in ('account_id', 'market_id', 'outcome'))
        if a not in accounts or m not in markets or o not in ('YES', 'NO'):
            fail('position_identity_invalid')
        _uint(p['version'])
        for kind, field in [('SHARE_AVAILABLE', 'available_shares'), ('SHARE_LOCKED', 'locked_shares')]:
            live[kind, a, m, o] = _uint(p[field])
    return live, accounts, markets


def _conservation(values, markets, supply, fail, prefix=''):
    point = _total(v for k, v in values.items() if k[0] in ('POINT_AVAILABLE', 'POINT_LOCKED'))
    reserve = _total(v for k, v in values.items() if k[0] == 'MARKET_RESERVE')
    if _total((point, reserve)) != supply:
        fail(prefix + 'global_point_conservation_failed')
    shares = Counter()
    for (kind, _, market, outcome), value in values.items():
        if kind in ('SHARE_AVAILABLE', 'SHARE_LOCKED'):
            shares[market, outcome] += value
    for market in markets:
        sets = values.get(('MARKET_COMPLETE_SETS', None, market, None))
        collateral = values.get(('MARKET_RESERVE', None, market, None))
        if sets is None or collateral is None or sets > MAX // POINT_SCALE or collateral != sets * POINT_SCALE:
            fail(prefix + 'reserve_complete_set_mismatch')
        for outcome in ('YES', 'NO'):
            if shares[market, outcome] != sets:
                fail(prefix + outcome.lower() + '_supply_mismatch')
    return point, reserve


def _supply(conn, fail):
    state = _rows(conn, 'select * from point_supply_state')
    if len(state) != 1 or state[0]['engine_key'] != ENGINE_KEY:
        raise ValueError('supply_state_invalid')
    s = state[0]
    issued, burned = _uint(s['issued_micro']), _uint(s['burned_micro'])
    _uint(s['version'])
    events = _rows(conn, 'select * from point_supply_events')
    issues = [e for e in events if e['event_type'] == 'bootstrap_issue']
    # No v6 post-checkpoint supply writer or burn protocol exists yet.
    if (len(issues) != len(events) or len(issues) > 1 or burned != 0
            or any(e['engine_key'] != ENGINE_KEY or _uint(e['amount_micro']) == 0 for e in events)
            or _total(e['amount_micro'] for e in issues) != issued
            or s['bootstrap_completed'] != int(bool(issues))):
        fail('supply_source_mismatch')
    return issued, burned


def _reservations(conn, live, accounts, markets, fail):
    locks = Counter()
    for r in _rows(conn, 'select * from order_collateral_reservations'):
        a, m, o = r['account_id'], r['market_id'], r['outcome']
        account = accounts.get(a)
        if (r['engine_key'] != ENGINE_KEY or account is None or m not in markets
                or account['owner_type'] != 'participant' or account['owner_id'] != r['participant_id']
                or o not in ('YES', 'NO')):
            fail('reservation_identity_invalid')
        qty, price, amount, remaining, consumed, released = (_uint(r[k]) for k in (
            'quantity', 'limit_price_micro', 'collateral_amount', 'remaining_collateral', 'consumed_collateral', 'released_collateral'))
        _uint(r['version'])
        if r['side'] == 'BUY' and r['collateral_type'] == 'point':
            key = ('POINT_LOCKED', a, None, None)
            expected = qty * price
        elif r['side'] == 'SELL' and r['collateral_type'] == 'share':
            key = ('SHARE_LOCKED', a, m, o)
            expected = qty
        else:
            fail('reservation_identity_invalid')
            continue
        if r['contract_version']==2 and consumed>0:
            # Exact first-fill quantities, links and manifests are verified in
            # _unfilled_orders / _verify_evidence. Legacy rules remain strict.
            if (not qty or not 1<=price<=POINT_SCALE or amount!=expected or amount>MAX
                or remaining+consumed!=amount or released!=0 or r['release_reason'] is not None or r['released_at'] is not None
                or (r['status']=='consumed' and (remaining!=0 or r['consumed_at'] is None))
                or (r['status']=='reserved' and (remaining==0 or r['consumed_at'] is not None))
                or r['status'] not in ('reserved','consumed')):
                fail('reservation_state_invalid_or_unsupported')
            if r['status']=='reserved': locks[key]+=remaining
            continue
        if (not qty or not 1 <= price <= POINT_SCALE or amount != expected or amount > MAX
                or r['contract_version'] not in (1, 2) or consumed != 0 or r['consumed_at'] is not None
                or (r['status'] == 'reserved' and (remaining != amount or released != 0 or r['release_reason'] is not None or r['released_at'] is not None))
                or (r['status'] == 'released' and (remaining != 0 or released != amount or r['release_reason'] not in (('cancelled', 'rejected', 'expired') if r['contract_version'] == 2 else ('cancelled', 'rejected')) or r['released_at'] is None))
                or r['status'] not in ('reserved', 'released')):
            fail('reservation_state_invalid_or_unsupported')
        if r['status'] == 'reserved':
            locks[key] += remaining
    for kind, code in [('POINT_LOCKED', 'buy_locked_points_mismatch'), ('SHARE_LOCKED', 'sell_locked_shares_mismatch')]:
        keys = {k for k in live.keys() | locks.keys() if k[0] == kind}
        if any(k not in live or live[k] != locks[k] for k in keys):
            fail(code)


def _checkpoint(conn, live, markets, supply, fail):
    gens = _rows(conn, 'select * from v4_history_generation')
    if len(gens) != 1:
        fail('checkpoint_generation_invalid')
        return 0
    g = gens[0]
    gid = g['generation_id']
    if not isinstance(gid, str) or not gid or g['format_version'] != 1 or g['finalized'] != 1:
        fail('checkpoint_generation_invalid')
    opening = {}
    for b in _rows(conn, 'select * from v4_history_bucket'):
        key = tuple(b[k] for k in ('kind', 'account_id', 'market_id', 'outcome'))
        # Static checkpoint only until the bucket-create writer is implemented.
        if key in opening or b['generation_id'] != gid or b['origin'] != 'checkpoint' or b['creation_operation_id'] is not None:
            fail('checkpoint_bucket_invalid_or_unsupported')
        opening[key] = _uint(b['opening_value'])
    if set(opening) != set(live):
        fail('checkpoint_bucket_coverage_invalid')
    if g['checkpoint_count'] != len(opening) or g['checkpoint_sha256'] != checkpoint_digest_v6(gid, [(*k, v) for k, v in opening.items()]):
        fail('checkpoint_digest_or_count_invalid')
    boundary = _uint(g['audit_boundary_id'])
    if boundary == 0:
        if g['audit_boundary_hash'] is not None:
            fail('checkpoint_audit_boundary_invalid')
    elif conn.execute('select 1 from demo_audit_events where id=? and event_hash=?', (boundary, g['audit_boundary_hash'])).fetchone() is None:
        fail('checkpoint_audit_boundary_invalid')
    # Each ordered pair and its financial sources belong to one NORMAL trade.
    if conn.execute("select 1 from v4_history_operation where source_type not in ('reserve_event','order_collateral_event','v2_trade') limit 1").fetchone() is not None:
        fail('operation_type_unsupported')
    trades=_rows(conn,'select * from v2_trades')
    trade_ids={t['id'] for t in trades}
    if (len({(t['maker_order_id'], t['taker_order_id']) for t in trades}) != len(trades)
            or any(t['match_type']!='NORMAL' for t in trades)):
        fail('matching_unsupported')
    for table,count in (('v2_fills',2),('v2_trade_ledger_entries',5),('v2_market_counter_evidence',1),('order_collateral_events',2)):
        where=" where event_type='consume'" if table=='order_collateral_events' else (" where source_type='v2_trade'" if table=='v2_market_counter_evidence' else '')
        rows=conn.execute('select trade_id from '+table+where).fetchall()
        if Counter(r[0] for r in rows) != {tid: count for tid in trade_ids}:
            fail('matching_unsupported')
    if {r[0] for r in conn.execute("select trade_id from v4_history_operation where source_type='v2_trade'")}!=trade_ids:
        fail('matching_unsupported')
    _unfilled_orders(conn, fail)
    _conservation(opening, markets, supply, fail, 'checkpoint_')
    return len(opening)


def _unfilled_orders(conn, fail):
    """Structural coverage; canonical evidence is checked in stage B."""
    orders = _rows(conn, 'select * from v2_orders order by priority_seq')
    reservations = {r['id']: r for r in _rows(conn, 'select * from order_collateral_reservations')}
    linked = {o['reservation_id'] for o in orders}
    if linked != {rid for rid, r in reservations.items() if r['contract_version'] == 2} or len(linked) != len(orders):
        fail('order_reservation_coverage_invalid')
    sequence = conn.execute('select last_value from v2_priority_sequence where id=1').fetchone()[0]
    if sequence != len(orders) or any(o['priority_seq'] != i for i, o in enumerate(orders, 1)):
        fail('order_priority_invalid')
    statuses = {'OPEN': ('reserved', None, 0), 'CANCELLED': ('released', 'cancelled', 1),
                'REJECTED': ('released', 'rejected', 1), 'EXPIRED': ('released', 'expired', 1)}
    filled_links = {oid: (count, qty) for oid, count, qty in conn.execute(
        'select order_id,count(*),sum(quantity) from v2_fills group by order_id')}
    for o in orders:
        if o['id'] in filled_links:
            r=reservations.get(o['reservation_id']); count,q=filled_links[o['id']]
            unit=o['limit_price_micro'] if o['side']=='BUY' else 1
            if (r is None or r['contract_version']!=2 or any(o[k]!=r[k] for k in ('engine_key','account_id','participant_id','market_id','side','outcome','quantity','limit_price_micro'))
                or o['filled_quantity']!=q or o['fill_count']!=count or o['version']!=count
                or count>1000 or (count==1000 and q!=o['quantity']) or o['unfilled_quantity']!=o['quantity']-q
                or o['status']!=('FILLED' if q==o['quantity'] else 'PARTIALLY_FILLED') or o['terminal_reason']!=('fully_filled' if q==o['quantity'] else None)
                or r['version']!=count or r['consumed_collateral']!=q*unit or r['remaining_collateral']!=o['unfilled_quantity']*unit or r['status']!=('consumed' if q==o['quantity'] else 'reserved')):
                fail('order_reservation_state_invalid')
            continue
        if o['filled_quantity'] != 0 or o['fill_count'] != 0 or o['status'] not in statuses:
            fail('matching_unsupported')
            continue
        r = reservations.get(o['reservation_id'])
        status, reason, version = statuses[o['status']]
        if (r is None or r['contract_version'] != 2
                or any(o[k] != r[k] for k in ('engine_key', 'account_id', 'participant_id', 'market_id', 'side', 'outcome', 'quantity', 'limit_price_micro'))
                or o['unfilled_quantity'] != o['quantity'] or o['version'] != version or o['terminal_reason'] != reason
                or r['consumed_collateral']!=0 or r['consumed_at'] is not None
                or (r['status'], r['release_reason'], r['version']) != (status, reason, version)):
            fail('order_reservation_state_invalid')


def _verify_snapshot(conn, result, codes, *, evidence, allow_opening=False):
    """Internal shared verification; caller owns the coherent snapshot."""
    if not conn.in_transaction:
        raise ValueError("snapshot_required")
    fail = codes.add
    try:
        validate_v6_schema(conn)
    except (ValueError, sqlite3.Error):
        fail('schema_or_integrity_invalid')
    if not codes:
        live, accounts, markets = _balances(conn, fail)
        issued, burned = _supply(conn, fail)
        point, reserve = _conservation(live, markets, issued - burned, fail)
        _reservations(conn, live, accounts, markets, fail)
        count = _checkpoint(conn, live, markets, issued - burned, fail)
        result.update(market_count=len(markets), issued_micro=issued,
                      burned_micro=burned, account_micro=point, reserve_micro=reserve,
                      checkpoint_bucket_count=count)
        if not codes:
            result['stage_a_status'] = 'verified'
        if evidence and not codes:
            # A sealed migration is a separate evidence format. Never use it
            # as a fallback for failed operation evidence or to authorize a writer.
            generation = conn.execute("SELECT generation_id FROM v4_history_generation").fetchone()[0]
            if generation.startswith("v1-opening-"):
                if not allow_opening:
                    fail("sealed_opening_requires_readonly_verification")
                    return
                from app.v6_migration import verify_sealed_evidence
                verify_sealed_evidence(conn)
                result.update(scope="v6_sealed_v1_opening", operation_count=0, history_event_count=0)
                return
            result.update(_verify_evidence(conn, live, accounts, markets, fail))
            if not codes and conn.execute('select 1 from v2_trades limit 1').fetchone():
                result['scope'] = ('v6_static_multiple_normal_fill_evidence'
                                   if conn.execute('select 1 from v2_trades limit 1 offset 1').fetchone()
                                   else 'v6_static_first_normal_fill_evidence')


def _verify(conn, *, evidence=False, allow_opening=False):
    """Own one read snapshot; never write or end a caller's transaction.

    Requires idle connection with foreign keys enabled. No full-reconciliation
    status is emitted; stage B/C are mandatory before a product gate.
    """
    codes = set()
    fail = codes.add
    result = dict(scope='v6_balances_checkpoint_only', stage_a_status='failed',
                  full_reconciliation_status='not_verified', market_count=0,
                  issued_micro=0, burned_micro=0, account_micro=0,
                  reserve_micro=0, checkpoint_bucket_count=0)
    if evidence:
        result.update(scope='v6_static_supported_operation_evidence', stage_b_status='failed',
                      operation_count=0, history_event_count=0)
    own = False
    old_factory = conn.row_factory
    try:
        if conn.in_transaction:
            fail('idle_connection_required')
        elif conn.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
            fail('foreign_keys_disabled')
        else:
            if evidence:
                conn.row_factory = sqlite3.Row
            conn.execute('BEGIN')
            own = True
            _verify_snapshot(conn, result, codes, evidence=evidence, allow_opening=allow_opening)
    except (sqlite3.Error, ValueError, TypeError, KeyError, IndexError, ArithmeticError):
        fail('reconciliation_data_invalid')
    finally:
        try:
            if own and conn.in_transaction:
                conn.rollback()
        finally:
            if evidence:
                conn.row_factory = old_factory
    result.update(violation_codes=sorted(codes), violation_count=len(codes))
    if evidence:
        result['stage_b_status'] = 'failed' if codes else 'verified'
    return result


def verify_v6_balances_checkpoint(conn):
    """Stage A contract unchanged; no full reconciliation claim."""
    return _verify(conn)


def verify_v6_operation_evidence(conn):
    """Read one snapshot for A+B. Static zero-share opening only.

    Unsupported operations fail closed; a verified result is not a release
    gate. No authentication or repair is performed.
    """
    return _verify(conn, evidence=True)


def _verify_evidence(conn, live, accounts, markets, fail):
    gen = conn.execute('select * from v4_history_generation').fetchone()
    gid, boundary = gen['generation_id'], gen['audit_boundary_id']
    buckets = {b['bucket_id']: b for b in _rows(conn, 'select * from v4_history_bucket')}
    key = lambda b: tuple(b[k] for k in ('kind', 'account_id', 'market_id', 'outcome'))
    opening = {key(b): b['opening_value'] for b in buckets.values()}
    ops = {o['operation_id']: o for o in _rows(conn, 'select * from v4_history_operation')}
    events = _rows(conn, 'select * from v4_history_event order by event_seq')
    groups = {}
    tails = {bid: b['opening_value'] for bid, b in buckets.items()}
    previous = None
    for e in events:
        bid, op = e['bucket_id'], e['operation_id']
        if (bid not in tails or op not in ops or e['generation_id'] != gid or
                type(e['delta']) is not int or e['balance_before'] != tails.get(bid) or
                _uint(e['balance_before']) + e['delta'] != _uint(e['balance_after'])):
            fail('history_chain_invalid')
        if previous != op and op in groups:
            fail('history_operation_interleaved')
        tails[bid] = e['balance_after']
        groups.setdefault(op, []).append(e)
        previous = op
    if any(tails[bid] != live.get(key(b)) for bid, b in buckets.items()):
        fail('history_live_balance_mismatch')
    finalized = {r['operation_id'] for r in _rows(conn, 'select * from v4_history_finalized')}
    if set(groups) != set(ops) or finalized != set(ops) or any(o['generation_id'] != gid for o in ops.values()):
        fail('history_operation_coverage_invalid')
    audit = _rows(conn, 'select * from demo_audit_events order by id')
    if verify_audit_chain(conn)['integrity_status'] not in ('verified', 'empty'):
        fail('audit_chain_invalid')
    audit_index = {}
    market_audits = {}
    for a in audit:
        audit_index.setdefault((a['reference_type'], a['reference_id'], a['event_type']), []).append(a)
        if a['reference_type'] == 'collateral_market':
            market_audits.setdefault(a['reference_id'], []).append(a)
    audit_used = set()
    ledger_used = set()
    order_ledger_used = set()
    counter_used = set()
    audit_order = {}

    def audit_ref(typ, ident, event_type, *, pre, user, request, after):
        rows = audit_index.get((typ, str(ident), event_type), [])
        if len(rows) != 1:
            fail('audit_source_coverage_invalid')
            return None
        a = rows[0]
        audit_used.add(a['id'])
        if ((a['id'] <= boundary) != pre or a['user_id'] != user or a['request_id'] != request or
                json.loads(a['after_json']) != after):
            fail('audit_source_invalid')
        return a['id']

    def ledger_ref(typ, src, expected):
        rows = conn.execute('select * from collateral_ledger_entries where reference_type=? and reference_id=? order by id', (typ, str(src['id']))).fetchall()
        ledger_used.update(r['id'] for r in rows)
        actual = [(r['account_id'], r['entry_type'], r['amount_micro'], r['account_available_before_micro'], r['account_available_after_micro']) for r in rows]
        if (actual != expected or any((r['engine_key'], r['market_id'], r['reserve_before_micro'], r['reserve_after_micro'], r['request_id'], r['created_at']) != (ENGINE_KEY, None, None, None, src['request_id'], src['created_at']) for r in rows)):
            fail('opening_ledger_invalid')

    # Establish the opening snapshot from issuance and allocation, not just its
    # self-reported digest. Older populated checkpoints require a separate contract.
    start = {a: 0 for a in accounts}
    treasury = _treasury_account_id()
    provenance = []
    for src in _rows(conn, 'select * from point_supply_events'):
        a, amount = src['destination_account_id'], src['amount_micro']
        owner = accounts.get(a, {})
        if (a != treasury or (owner.get('owner_type'), owner.get('owner_id')) != ('operator', 'operator-treasury') or
                src['payload_hash'] != _payload_hash({'operation': 'bootstrap', 'amount_micro': amount})):
            fail('opening_supply_invalid')
        au = audit_ref('point_supply_event', src['id'], 'v2_point_supply_bootstrapped', pre=True,
                       user=None, request=src['request_id'], after={'engine_key': ENGINE_KEY, 'amount_micro': amount})
        ledger_ref('point_supply_event', src, [(a, 'bootstrap_issue', amount, 0, amount)])
        provenance.append((au, [(a, 0, amount)]))
    for src in _rows(conn, 'select * from point_allocation_events'):
        a, b, amount = src['source_account_id'], src['destination_account_id'], _uint(src['amount_micro'])
        participant = src['participant_id']
        owner = accounts.get(b, {})
        if (a != treasury or b != _participant_account_id(participant) or
                (owner.get('owner_type'), owner.get('owner_id')) != ('participant', participant) or
                src['engine_key'] != ENGINE_KEY or not amount or
                src['payload_hash'] != _payload_hash({'operation': 'participant_allocation', 'participant_id': participant, 'amount_micro': amount})):
            fail('opening_allocation_invalid')
        ab, aa, bb, ba = (_uint(src[k]) for k in ('source_before_micro', 'source_after_micro', 'destination_before_micro', 'destination_after_micro'))
        if ab - amount != aa or bb + amount != ba:
            fail('opening_allocation_invalid')
        au = audit_ref('point_allocation_event', src['id'], 'v2_participant_points_allocated', pre=True,
                       user=participant, request=src['request_id'], after={'engine_key': ENGINE_KEY, 'amount_micro': amount})
        ledger_ref('point_allocation_event', src, [(a, 'participant_allocation_debit', -amount, ab, aa), (b, 'participant_allocation_credit', amount, bb, ba)])
        provenance.append((au, [(a, ab, aa), (b, bb, ba)]))
    point_versions = Counter()
    for au, changes in sorted(provenance, key=lambda item: item[0] or 0):
        for a, before, after in changes:
            point_versions[a] += 1
            if a not in start or start[a] != before:
                fail('opening_history_invalid')
            start[a] = after
    # In this static domain, bootstrap/allocation and each operation touching
    # a point account increment its row version exactly once (not per bucket).
    for group in groups.values():
        point_versions.update({buckets[h['bucket_id']]['account_id'] for h in group
                               if h['bucket_id'] in buckets and buckets[h['bucket_id']]['kind'] in ('POINT_AVAILABLE','POINT_LOCKED')})
    if any(a['version'] != point_versions[aid] for aid,a in accounts.items()):
        fail('point_account_version_mismatch')
    if conn.execute('select 1 from v2_trades limit 1').fetchone():
        share_versions=Counter(); reserve_versions=Counter()
        for group in groups.values():
            share_versions.update({(buckets[h['bucket_id']]['account_id'],buckets[h['bucket_id']]['market_id'],buckets[h['bucket_id']]['outcome']) for h in group if h['bucket_id'] in buckets and buckets[h['bucket_id']]['kind'].startswith('SHARE_')})
            reserve_versions.update({buckets[h['bucket_id']]['market_id'] for h in group if h['bucket_id'] in buckets and buckets[h['bucket_id']]['kind'] in ('MARKET_RESERVE','MARKET_COMPLETE_SETS')})
        if any(r['version']!=share_versions[r['account_id'],r['market_id'],r['outcome']] for r in _rows(conn,'select * from outcome_positions')):
            fail('share_position_version_mismatch')
        if any(r['version']!=reserve_versions[r['market_id']] for r in _rows(conn,'select * from market_reserves')):
            fail('market_reserve_version_mismatch')

    for k, value in opening.items():
        if value != (start.get(k[1], 0) if k[0] == 'POINT_AVAILABLE' else 0):
            fail('opening_provenance_mismatch')
    for m in markets:
        rows = market_audits.get(m, [])
        if len(rows) != 1:
            fail('opening_market_audit_invalid')
        else:
            audit_ref('collateral_market', m, 'v2_collateral_market_created', pre=True, user=None,
                      request=rows[0]['request_id'], after={'engine_key': ENGINE_KEY, 'status': 'open'})

    by_source = {(o['source_type'], o['source_id']): o['operation_id'] for o in ops.values()}
    seen = set()
    order_by_reservation = {o['reservation_id']: o for o in _rows(conn, 'select * from v2_orders')}
    command_used = set()
    priorities = []
    for src in conn.execute('select * from reserve_events order by id'):
        ref = ('reserve_event', str(src['id']))
        seen.add(ref)
        op = by_source.get(ref)
        owner = accounts.get(src['account_id'], {})
        typ = src['event_type']
        if typ not in ('split', 'merge') or owner.get('owner_type') != 'participant':
            fail('complete_set_source_invalid')
            continue
        try:
            _set_evidence(conn, src, owner['owner_id'], gid, finalized=True, event_type=typ)
        except ValueError:
            fail('complete_set_evidence_invalid')
        au = audit_ref(*ref, 'v2_complete_sets_split' if typ == 'split' else 'v2_complete_sets_merged', pre=False,
                       user=owner['owner_id'], request=src['request_id'], after={'market_id': src['market_id'], 'quantity': src['quantity']})
        audit_order[op] = au
        ledger_used.update(r[0] for r in conn.execute("select id from collateral_ledger_entries where reference_type='reserve_event' and reference_id=?", (ref[1],)))
        counter_used.update(tuple(r) for r in conn.execute('select source_type,source_id from v2_market_counter_evidence where reserve_event_id=?', (src['id'],)))
    snapshots = {}
    consumed_used=set()
    for tr in conn.execute('select * from v2_trades'):
        ref=('v2_trade',str(tr['id'])); seen.add(ref); op=by_source.get(ref)
        try:
            _,_,response=_normal_trade_evidence(conn,tr['id'],gid,finalized=True,snapshots=snapshots)
        except ValueError:
            fail('trade_evidence_invalid'); continue
        au=audit_ref(*ref,'v2_normal_trade_executed',pre=False,user='sys:normal',request=None,after=response)
        audit_order[op]=au
        counter_used.update(tuple(row) for row in conn.execute('select source_type,source_id from v2_market_counter_evidence where trade_id=?',(tr['id'],)))
        consumed_used.update(row[0] for row in conn.execute("select id from order_collateral_events where trade_id=? and event_type='consume'",(tr['id'],)))
    for r in conn.execute('select * from order_collateral_reservations order by id'):
        srcs = conn.execute('select * from order_collateral_events where reservation_id=? order by id', (r['id'],)).fetchall()
        terminal = r['status'] == 'released'
        consumed=r['contract_version']==2 and r['consumed_collateral']>0
        order = order_by_reservation.get(r['id'])
        expected_events = ['reserve', 'release'] if terminal else ['reserve']
        if consumed and order:
            expected_events += ['consume'] * order['fill_count']
        if [e['event_type'] for e in srcs] != expected_events:
            fail('reservation_source_coverage_invalid')
            continue
        try:
            if r['contract_version'] == 2:
                if order is None:
                    raise ValueError('order_missing')
                # Admission verification also checks terminal evidence for a terminal order.
                if consumed:
                    # Every fill and its admission digest were verified in the trade loop.
                    if order['id'] not in snapshots:
                        raise ValueError('trade_fill_invalid')
                else:
                    verify_order_admission_v6(conn, order_id=order['id'], generation_id=gid)
            elif r['side'] == 'BUY':
                _verify_buy_evidence(conn, r, srcs, gid, terminal)
            else:
                _identity(conn, r)
                _lifecycle(r, srcs[-1], terminal)
                _, digest = _sell_reserve_evidence(conn, srcs[0], r, gid, finalized=True)
                if terminal:
                    _release_evidence(conn, srcs[1], r, gid, digest, finalized=True)
        except ValueError:
            fail('order_evidence_invalid' if r['contract_version'] == 2 else ('buy_evidence_invalid' if r['side'] == 'BUY' else 'sell_evidence_invalid'))
        for e in srcs:
            if e['event_type']=='consume':
                if e['id'] not in consumed_used: fail('trade_consume_invalid')
                continue
            ref = ('order_collateral_event', str(e['id']))
            seen.add(ref)
            op = by_source.get(ref)
            reason = e['release_reason']
            after = {k: r[k] for k in ('market_id','side','outcome','quantity','limit_price_micro','collateral_type','collateral_amount')}
            after['status'] = 'reserved' if e['event_type'] == 'reserve' else 'released'
            if e['event_type'] == 'release':
                after['release_reason'] = reason
            actor = r['participant_id']
            if r['contract_version'] == 2:
                if e['event_type'] == 'reserve':
                    operation = 'place'
                    if op in groups:
                        priorities.append((groups[op][0]['event_seq'], order['priority_seq']))
                else:
                    actor = _terminal_actor(order, reason)
                    after = _terminal_audit_payload(order, r, reason)
                    operation = {'cancelled': 'cancel', 'rejected': 'reject', 'expired': None}[reason]
                if operation is not None:
                    key = (r['engine_key'], actor, operation, e['idempotency_key'])
                    if key in command_used:
                        fail('command_coverage_invalid')
                    command_used.add(key)
            au = audit_ref('order_collateral_reservation', r['id'], 'v2_order_collateral_' + (reason or 'reserved'), pre=False,
                           user=actor, request=e['request_id'], after=after)
            audit_order[op] = au
            rows = conn.execute('select id,created_at from order_collateral_ledger_entries where event_id=?', (e['id'],)).fetchall()
            order_ledger_used.update(x['id'] for x in rows)
            if any(x['created_at'] != e['created_at'] for x in rows):
                fail('order_ledger_timestamp_invalid')
        if terminal:
            a, b = [by_source.get(('order_collateral_event', str(e['id']))) for e in srcs]
            if a not in groups or b not in groups or groups[a][-1]['event_seq'] >= groups[b][0]['event_seq']:
                fail('reservation_source_order_invalid')
    if (seen != set(by_source) or {str(e[0]) for e in conn.execute("select id from order_collateral_events where event_type<>'consume'")} != {i for t,i in seen if t == 'order_collateral_event'}):
        fail('history_source_coverage_invalid')
    if command_used != {tuple(row) for row in conn.execute('select engine_key,actor_id,operation,idempotency_key from v2_command_results')}:
        fail('command_coverage_invalid')
    if any(priority != i for i, (_, priority) in enumerate(sorted(priorities), 1)) or len(priorities) != len(order_by_reservation):
        fail('order_priority_invalid')
    chronological = [audit_order.get(op) for op in groups]
    if any(a is None for a in chronological) or chronological != sorted(set(chronological)):
        fail('history_audit_order_invalid')
    if ledger_used != {r[0] for r in conn.execute('select id from collateral_ledger_entries')} or order_ledger_used != {r[0] for r in conn.execute('select id from order_collateral_ledger_entries')}:
        fail('orphan_ledger_evidence')
    if counter_used != {tuple(r) for r in conn.execute('select source_type,source_id from v2_market_counter_evidence')}:
        fail('orphan_counter_evidence')
    for a in audit:
        if (a['event_type'].startswith('v2_') or a['reference_type'] in ('point_supply_event','point_allocation_event','reserve_event','order_collateral_reservation','collateral_market','v2_trade')) and a['id'] not in audit_used:
            fail('orphan_or_unsupported_audit_evidence')
    return dict(operation_count=len(ops), history_event_count=len(events))


def _verify_buy_evidence(conn, r, sources, generation, terminal):
    """Dispatch by immutable operation ID, never by failed digest fallback."""
    ids = [conn.execute("select operation_id from v4_history_operation where source_type='order_collateral_event' and collateral_id=?", (e['id'],)).fetchone() for e in sources]
    if any(row is None for row in ids):
        raise ValueError('buy_operation_invalid')
    formats = [row[0].startswith(BUY_PREFIX) for row in ids]
    if any(formats):
        if not all(formats):
            raise ValueError('buy_format_invalid')
        verify_buy_evidence_v6(conn, r, sources, generation)
        return
    # Explicit legacy path: the original v4/v5 digests, not a downgrade.

    _lifecycle(r, sources[-1], terminal)
    if r['created_at'] != sources[0]['created_at']:
        raise ValueError('buy_created_at_invalid')
    for event in sources:
        reserve = event['event_type'] == 'reserve'
        direction = -1 if reserve else 1
        amount = r['collateral_amount']
        if not point_order_payload_matches(event, r) or event['asset_amount'] != amount:
            raise ValueError('buy_source_invalid')
        expected = [('ORDER_AVAILABLE', event['available_before'], direction*amount, event['available_after']),
                    ('ORDER_LOCKED', event['locked_before'], -direction*amount, event['locked_after'])]
        op = conn.execute("select * from v4_history_operation where source_type='order_collateral_event' and collateral_id=?", (event['id'],)).fetchone()
        if op is None or op['generation_id'] != generation:
            raise ValueError('buy_operation_invalid')
        oid = op['operation_id']
        rows = conn.execute('select * from v4_history_event where operation_id=? order by event_seq', (oid,)).fetchall()
        if [(h['role'], h['balance_before'], h['delta'], h['balance_after']) for h in rows] != expected:
            raise ValueError('buy_history_invalid')
        keys = conn.execute('select b.kind,b.account_id,b.market_id,b.outcome,b.generation_id from v4_history_event h join v4_history_bucket b on b.bucket_id=h.bucket_id where h.operation_id=? order by h.event_seq', (oid,)).fetchall()
        if [tuple(k) for k in keys] != [(k,r['account_id'],None,None,generation) for k in ('POINT_AVAILABLE','POINT_LOCKED')]:
            raise ValueError('buy_bucket_invalid')
        _buy_ledger(conn, event, r, direction)
        _buy_audit(conn, event, r, 'reserve' if reserve else event['release_reason'])
        if reserve:
            data = json.dumps([oid, event['id'], expected], separators=(',', ':'))
        else:
            data = json.dumps({'format':'v5_release_manifest_v1','operation_id':oid,'source':dict(event),
                               'reservation':dict(r),'history':[dict(h) for h in rows]},
                              sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        digest = hashlib.sha256(data.encode()).hexdigest()
        actual = conn.execute('select manifest_sha256 from v4_history_finalized where operation_id=?', (oid,)).fetchone()
        if actual is None or actual[0] != digest:
            raise ValueError('buy_manifest_invalid')


def verify_v6_reconciliation(conn):
    """Integrated verification of the supported static-checkpoint v6 domain.

    Sealed v1 migrations cover the verified boundary only, with no later operations.
    The separate static operation format covers the zero-share opening, initial bootstrap
    and allocation, BUY evidence (new and legacy), SELL reserve/release, and direct
    complete-set operations, version 2 unfilled order admission/terminal
    evidence and isolated NORMAL fills. It is not a general trading or deployment gate.
    A/B public result contracts are retained; unsupported future features
    remain explicitly unverified. A and B run inside one read snapshot.
    """
    result = _verify(conn, evidence=True, allow_opening=True)
    result['supported_reconciliation_status'] = (
        'verified' if result['stage_a_status'] == result['stage_b_status'] == 'verified'
        and not result['violation_codes'] else 'failed')
    result['unsupported_scope'] = [
        'dynamic_checkpoints', 'post_checkpoint_supply_or_allocation',
        'matching_and_consumption', 'market_settlement', 'populated_checkpoint_migration',
    ]
    if result['scope'] == 'v6_sealed_v1_opening':
        result['unsupported_scope'][-1] = 'post_migration_operations'
    elif result['scope']=='v6_static_first_normal_fill_evidence':
        result['unsupported_scope'][2:3]=['automatic_matching','multiple_trades_or_partial_fill_continuation','complementary_matching']
    elif result['scope'] == 'v6_static_multiple_normal_fill_evidence':
        result['unsupported_scope'][2:3] = ['partial_fill_termination', 'fill_limit_remainder_release',
                                            'automatic_matching', 'complementary_matching']
    return result
