"""Trusted isolated complete-set writers; no migration or API integration."""
import json
import sqlite3
import uuid

from app.collateral_ledger import (
    ENGINE_KEY, POINT_SCALE, SQLITE_INTEGER_MAX, CollateralLedgerError,
    _checked_micro, _get_open_market, _now, _participant_id, _payload_hash,
    _positive_integer, _record_ledger, _require_engine, _reservation_key,
    _result_from_event,
)
from app.storage import insert_audit_event, verify_audit_chain
from app.v2_three_mode_schema_v6 import validate_v6_schema


def _fail(code):
    raise CollateralLedgerError(code)


def _payload(account, market, quantity, event_type="split"):
    return _payload_hash(dict(operation=event_type, account_id=account,
                              market_id=market, quantity=quantity))


def _specs(account, market, points, quantity, event_type="split"):
    if event_type == "merge":
        points, quantity = -points, -quantity
    return (
        ('SET_POINT_AVAILABLE', 'POINT_AVAILABLE', account, None, None, -points),
        ('SET_MARKET_RESERVE', 'MARKET_RESERVE', None, market, None, points),
        ('SET_MARKET_COMPLETE_SETS', 'MARKET_COMPLETE_SETS', None, market, None, quantity),
        ('SET_SHARE_YES', 'SHARE_AVAILABLE', account, market, 'YES', quantity),
        ('SET_SHARE_NO', 'SHARE_AVAILABLE', account, market, 'NO', quantity),
    )


def _rows(conn, account, market):
    a = conn.execute('select * from point_accounts where account_id=?', (account,)).fetchone()
    m = conn.execute('select * from market_reserves where market_id=?', (market,)).fetchone()
    pos = [conn.execute('select * from outcome_positions where account_id=? and market_id=? and outcome=?', (account, market, o)).fetchone() for o in ('YES', 'NO')]
    if a is None or m is None or any(p is None for p in pos):
        _fail('balance_row_missing')
    return a, m, *pos


def _live(rows):
    a, m, y, n = rows
    values = (a['available_micro'], m['reserve_micro'], m['net_complete_sets'], y['available_shares'], n['available_shares'])
    if any(type(v) is not int or v < 0 for v in values) or values[1] != values[2] * POINT_SCALE:
        _fail('balance_invalid')
    return values


def _bucket(conn, generation, spec):
    _, kind, account, market, outcome, _ = spec
    rows = conn.execute('select * from v4_history_bucket where generation_id=? and kind=? and account_id is ? and market_id is ? and outcome is ?', (generation, kind, account, market, outcome)).fetchall()
    if len(rows) != 1:
        _fail('history_bucket_invalid')
    return rows[0]


def _tail(conn, bucket, *, before_seq=None):
    rows = conn.execute('select e.*, f.operation_id as finalized_id from v4_history_event e left join v4_history_finalized f on f.operation_id=e.operation_id where e.bucket_id=? and (? is null or e.event_seq<?) order by e.event_seq', (bucket['bucket_id'], before_seq, before_seq)).fetchall()
    value = bucket['opening_value']
    for h in rows:
        if (h['finalized_id'] is None or h['generation_id'] != bucket['generation_id'] or h['balance_before'] != value or h['balance_after'] != value + h['delta']):
            _fail('history_invalid')
        value = h['balance_after']
    return value


def _check_tails(conn, generation, specs, rows):
    for spec, value in zip(specs, _live(rows), strict=True):
        if _tail(conn, _bucket(conn, generation, spec)) != value:
            _fail('history_invalid')


def _evidence(conn, event, participant, generation, *, finalized, event_type="split"):
    merging = event_type == "merge"
    direction = -1 if merging else 1
    account, market, quantity, points = (event[k] for k in ('account_id', 'market_id', 'quantity', 'points_micro'))
    if (event['engine_key'] != ENGINE_KEY or event['event_type'] != event_type
            or type(quantity) is not int or quantity <= 0 or points != _checked_micro(quantity)
            or event['payload_hash'] != _payload(account, market, quantity, event_type)
            or event['reserve_after_micro'] - event['reserve_before_micro'] != direction * points):
        _fail('source_invalid')
    ops = conn.execute("select * from v4_history_operation where source_type='reserve_event' and reserve_id=?", (event['id'],)).fetchall()
    if len(ops) != 1 or ops[0]['generation_id'] != generation:
        _fail('history_invalid')
    op = ops[0]['operation_id']
    history = conn.execute('select * from v4_history_event where operation_id=? order by event_seq', (op,)).fetchall()
    specs = _specs(account, market, points, quantity, event_type)
    if len(history) != len(specs):
        _fail('history_invalid')
    for h, spec in zip(history, specs, strict=True):
        b = _bucket(conn, generation, spec)
        if (h['role'] != spec[0] or h['generation_id'] != generation or h['bucket_id'] != b['bucket_id'] or h['delta'] != spec[-1]
                or h['balance_before'] != _tail(conn, b, before_seq=h['event_seq']) or h['balance_after'] != h['balance_before'] + h['delta']):
            _fail('history_invalid')
    rb, ra = event['reserve_before_micro'], event['reserve_after_micro']
    if (history[1]['balance_before'], history[1]['balance_after'], history[2]['balance_before'], history[2]['balance_after']) != (rb, ra, rb // POINT_SCALE, ra // POINT_SCALE) or rb % POINT_SCALE:
        _fail('counter_invalid')
    counter = conn.execute('select * from v2_market_counter_evidence where reserve_event_id=?', (event['id'],)).fetchall()
    fields = ('source_type', 'source_id', 'trade_id', 'market_id', 'mode', 'quantity', 'reserve_before_micro', 'reserve_after_micro', 'complete_sets_before', 'complete_sets_after')
    if len(counter) != 1 or tuple(counter[0][k] for k in fields) != ('reserve_event', event['id'], None, market, 'DIRECT_MERGE' if merging else 'SPLIT', quantity, rb, ra, rb // POINT_SCALE, ra // POINT_SCALE):
        _fail('counter_invalid')
    ledger = conn.execute("select * from collateral_ledger_entries where reference_type='reserve_event' and reference_id=? order by id", (str(event['id']),)).fetchall()
    fields = ('entry_type', 'amount_micro', 'account_available_before_micro', 'account_available_after_micro', 'reserve_before_micro', 'reserve_after_micro')
    expected = {('merge_account_credit' if merging else 'split_account_debit', -direction * points, history[0]['balance_before'], history[0]['balance_after'], None, None), ('merge_reserve_debit' if merging else 'split_reserve_credit', direction * points, None, None, rb, ra)}
    if (len(ledger) != 2 or {tuple(l[k] for k in fields) for l in ledger} != expected
            or any((l['engine_key'], l['account_id'], l['market_id'], l['request_id'], l['created_at']) != (ENGINE_KEY, account, market, event['request_id'], event['created_at']) for l in ledger)):
        _fail('ledger_invalid')
    audits = conn.execute("select * from demo_audit_events where reference_type='reserve_event' and reference_id=?", (str(event['id']),)).fetchall()
    if len(audits) != 1:
        _fail('audit_invalid')
    au = audits[0]
    try:
        if (au['event_type'], au['user_id'], au['request_id']) != ('v2_complete_sets_merged' if merging else 'v2_complete_sets_split', participant, event['request_id']) or json.loads(au['after_json']) != {'market_id': market, 'quantity': quantity}:
            _fail('audit_invalid')
    except (TypeError, json.JSONDecodeError):
        _fail('audit_invalid')
    digest = _payload_hash({'format': 'v6_direct_merge_manifest_v1' if merging else 'v6_split_manifest_v1', 'source': dict(event), 'operation_id': op, 'generation_id': generation, 'history': [dict(h) for h in history], 'counter': dict(counter[0]), 'ledger': [dict(l) for l in ledger], 'audit': dict(au)})
    if finalized:
        f = conn.execute('select manifest_sha256 from v4_history_finalized where operation_id=?', (op,)).fetchone()
        if f is None or f[0] != digest:
            _fail('manifest_invalid')
    return op, digest


def split_complete_sets_v6(conn, *, participant_id, account_id, market_id, generation_id, quantity, idempotency_key, request_id=None):
    """Issue a fully backed set using existing rows/checkpoints, atomically."""
    return _complete_sets_v6(conn, event_type='split', participant_id=participant_id, account_id=account_id, market_id=market_id, generation_id=generation_id, quantity=quantity, idempotency_key=idempotency_key, request_id=request_id)


def _complete_sets_v6(conn, *, event_type, participant_id, account_id, market_id, generation_id, quantity, idempotency_key, request_id=None):
    if event_type not in ('split', 'merge'):
        _fail('invalid_input')
    merging = event_type == 'merge'
    direction = -1 if merging else 1
    if conn.row_factory is not sqlite3.Row or conn.in_transaction or conn.execute('pragma foreign_keys').fetchone()[0] != 1:
        _fail('connection_invalid')
    participant = _participant_id(participant_id)
    key = _reservation_key(idempotency_key)
    points = _checked_micro(_positive_integer(quantity, 'invalid_quantity'))
    if not all(isinstance(v, str) and v for v in (account_id, market_id, generation_id)):
        _fail('invalid_input')
    if request_id is not None and not isinstance(request_id, str):
        _fail('invalid_input')
    payload = _payload(account_id, market_id, quantity, event_type)
    specs = _specs(account_id, market_id, points, quantity, event_type)
    try:
        conn.execute('BEGIN IMMEDIATE')
        validate_v6_schema(conn)
        if verify_audit_chain(conn)['integrity_status'] != 'verified':
            _fail('audit_invalid')
        account = conn.execute('select * from point_accounts where account_id=?', (account_id,)).fetchone()
        if account is None or (account['engine_key'], account['owner_type'], account['owner_id']) != (ENGINE_KEY, 'participant', participant):
            _fail('account_owner_conflict')
        if conn.execute('select 1 from v4_history_generation where generation_id=? and finalized=1', (generation_id,)).fetchone() is None:
            _fail('generation_invalid')
        prior = conn.execute('select * from reserve_events where engine_key=? and account_id=? and idempotency_key=?', (ENGINE_KEY, account_id, key)).fetchone()
        if prior is not None:
            if prior['event_type'] != event_type or prior['payload_hash'] != payload:
                _fail('idempotency_conflict')
            _evidence(conn, prior, participant, generation_id, finalized=True, event_type=event_type)
            _check_tails(conn, generation_id, specs, _rows(conn, account_id, market_id))
            result = _result_from_event(prior, replay=True)
            conn.commit()
            return result
        _require_engine(conn)
        _get_open_market(conn, market_id)
        rows = _rows(conn, account_id, market_id)
        _check_tails(conn, generation_id, specs, rows)
        a, m, y, n = rows
        ab, rb, sets, ya, na = _live(rows)
        if merging:
            for value, row, outcome in ((ya, y, 'yes'), (na, n, 'no')):
                if value < quantity:
                    _fail('locked_shares_present' if row['locked_shares'] > 0 else 'insufficient_' + outcome + '_shares')
            if rb < points or sets < quantity:
                _fail('invariant_violation')
        elif ab < points:
            _fail('insufficient_points')
        after = (ab-direction*points, rb+direction*points, sets+direction*quantity, ya+direction*quantity, na+direction*quantity)
        if any(type(r['version']) is not int or not 0 <= r['version'] < SQLITE_INTEGER_MAX for r in rows) or any(v > SQLITE_INTEGER_MAX for v in after):
            _fail('integer_overflow')
        aa, ra, sa, yy, nn = after
        now = _now()
        eid = conn.execute('insert into reserve_events(engine_key,market_id,account_id,event_type,quantity,points_micro,reserve_before_micro,reserve_after_micro,idempotency_key,request_id,payload_hash,created_at) values (?,?,?,?,?,?,?,?,?,?,?,?)', (ENGINE_KEY, market_id, account_id, event_type, quantity, points, rb, ra, key, request_id, payload, now)).lastrowid
        event = conn.execute('select * from reserve_events where id=?', (eid,)).fetchone()
        op = uuid.uuid4().hex
        conn.execute("insert into v4_history_operation(operation_id,generation_id,source_type,source_id) values (?,?,'reserve_event',?)", (op, generation_id, str(eid)))
        conn.execute('insert into v4_history_context(operation_id,guard,account_id,market_id) values (?,1,?,?)', (op, account_id, market_id))
        for i, kind, outcome in ((1, 'SET_POINT_AVAILABLE', None), (2, 'SET_MARKET_PAIR', None), (3, 'SET_SHARE_YES', 'YES'), (4, 'SET_SHARE_NO', 'NO')):
            conn.execute('insert into v6_history_step(operation_id,step_number,guard,step_kind,account_id,market_id,outcome) values (?,?,1,?,?,?,?)', (op, i, kind, account_id, market_id, outcome))
        updates = [
            ('update point_accounts set available_micro=?,version=version+1,updated_at=? where account_id=? and version=?', (aa, now, account_id, a['version'])),
            ('update market_reserves set reserve_micro=?,net_complete_sets=?,version=version+1,updated_at=? where market_id=? and version=?', (ra, sa, now, market_id, m['version'])),
            ('update outcome_positions set available_shares=?,version=version+1,updated_at=? where account_id=? and market_id=? and outcome=? and version=?', (yy, now, account_id, market_id, 'YES', y['version'])),
            ('update outcome_positions set available_shares=?,version=version+1,updated_at=? where account_id=? and market_id=? and outcome=? and version=?', (nn, now, account_id, market_id, 'NO', n['version'])),
        ]
        for sql, args in updates:
            if conn.execute(sql, args).rowcount != 1:
                _fail('concurrent_update')
        conn.execute("insert into v2_market_counter_evidence(source_type,source_id,reserve_event_id,market_id,mode,quantity,reserve_before_micro,reserve_after_micro,complete_sets_before,complete_sets_after) values ('reserve_event',?,?,?,?,?,?,?,?,?)", (eid, eid, market_id, 'DIRECT_MERGE' if merging else 'SPLIT', quantity, rb, ra, sets, sa))
        ledger_specs = (('split_account_debit', -points, ab, aa, None, None), ('split_reserve_credit', points, None, None, rb, ra))
        if merging:
            ledger_specs = (('merge_reserve_debit', -points, None, None, rb, ra), ('merge_account_credit', points, ab, aa, None, None))
        for kind, amount, before_a, after_a, before_r, after_r in ledger_specs:
            _record_ledger(conn, account_id=account_id, market_id=market_id, entry_type=kind, amount_micro=amount, account_before=before_a, account_after=after_a, reserve_before=before_r, reserve_after=after_r, reference_type='reserve_event', reference_id=str(eid), request_id=request_id, now=now)
        insert_audit_event(conn, event_type='v2_complete_sets_merged' if merging else 'v2_complete_sets_split', user_id=participant, request_id=request_id, reference_type='reserve_event', reference_id=str(eid), after={'market_id': market_id, 'quantity': quantity}, note='v2 complete-set operation')
        if verify_audit_chain(conn)['integrity_status'] != 'verified':
            _fail('audit_invalid')
        actual_op, digest = _evidence(conn, event, participant, generation_id, finalized=False, event_type=event_type)
        if actual_op != op:
            _fail('history_invalid')
        for step in range(1, 5):
            if conn.execute('update v6_history_step set used=1 where operation_id=? and step_number=?', (op, step)).rowcount != 1:
                _fail('history_invalid')
        if conn.execute('update v4_history_context set used=1 where operation_id=?', (op,)).rowcount != 1:
            _fail('history_invalid')
        conn.execute('insert into v4_history_finalized values (?,?)', (op, digest))
        if conn.execute('delete from v6_history_step where operation_id=? and used=1', (op,)).rowcount != 4 or conn.execute('delete from v4_history_context where operation_id=? and used=1', (op,)).rowcount != 1:
            _fail('history_invalid')
        validate_v6_schema(conn)
        _evidence(conn, event, participant, generation_id, finalized=True, event_type=event_type)
        _check_tails(conn, generation_id, specs, _rows(conn, account_id, market_id))
        result = _result_from_event(event, replay=False)
        conn.commit()
        return result
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
