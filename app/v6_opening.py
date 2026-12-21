"""Read-only validation of the two independent v1 economies at the cutover."""
from collections import Counter, defaultdict
from decimal import Decimal
import json

from app import collateral_ledger as ledger
from app.demo_points import estimated_simulation_return
from app.settlement_evidence import evidence_hash
from app.storage import (
    INITIAL_DEMO_POINTS, get_market, normalize_demo_user_id, validate_market_record, verify_audit_chain,
)


class MigrationError(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise MigrationError(reason)


def _markets(conn):
    sources = {}
    for table in ("markets", "market_snapshots"):
        for key, payload in conn.execute(f"SELECT market_id, payload FROM {table}"):
            market = json.loads(payload)
            validate_market_record(market)
            source = market.get("source")
            require(market["market_id"] == key and isinstance(source, str) and source.strip(),
                    "market_identity_invalid")
            if table == "markets":
                sources[key] = source
            else:
                require(sources.get(key) == source, "market_source_mismatch")


def _demo_ledger(conn, users):
    require(not conn.execute("""
        SELECT 1 FROM demo_point_ledger
        WHERE idempotency_key IS NOT NULL AND idempotency_key != ''
        GROUP BY user_id, entry_type, idempotency_key HAVING count(*) > 1 LIMIT 1
    """).fetchone(), "duplicate_demo_command")
    balances = {}
    originals = {}
    reversed_ids = set()
    actions = {"prediction": "demo_prediction_created", "settlement_win": "settlement_paid",
               "settlement_loss": "settlement_loss", "demo_point_add": "demo_point_add_created",
               "demo_balance_reset": "demo_balance_reset_created",
               "correction_reversal": "correction_reversal_created"}
    audits = Counter()
    for event in conn.execute("SELECT * FROM demo_audit_events"):
        action = event["event_type"]
        if action not in actions.values():
            continue
        previous = json.loads(event["before_json"])
        current = json.loads(event["after_json"])
        audits[action, event["user_id"], event["reference_type"], event["reference_id"],
               event["request_id"], previous["balance"], current["balance"]] += 1
    for row in conn.execute("SELECT * FROM demo_point_ledger ORDER BY id"):
        uid, kind = row["user_id"], row["entry_type"]
        amount, before, after = row["amount"], row["balance_before"], row["balance_after"]
        require(uid in users and Decimal(str(amount)).is_finite() and Decimal(str(after)).is_finite(),
                "demo_amount_invalid")
        if kind == "initial":
            require(uid not in balances and amount == INITIAL_DEMO_POINTS and before in (None, 0),
                    "demo_initial_invalid")
            balances[uid] = Decimal(0)
        else:
            require(kind in actions and uid in balances and before is not None, "demo_history_invalid")
            ref, ident = row["reference_type"], row["reference_id"]
            if kind == "correction_reversal":
                require(ref == "demo_point_ledger" and ident not in reversed_ids and
                        originals.get(ident) == (uid, -amount, row["market_id"]), "demo_reversal_invalid")
                reversed_ids.add(ident)
            elif kind in ("demo_balance_reset", "demo_point_add"):
                require(ref == "demo_point_wallet" and
                        (after == INITIAL_DEMO_POINTS if kind == "demo_balance_reset" else amount > 0),
                        "demo_wallet_invalid")
            if kind in ("demo_balance_reset", "demo_point_add", "correction_reversal"):
                ref, ident = "demo_point_ledger", str(row["id"])
            audits[actions[kind], uid, ref, ident, row["request_id"], before, after] -= 1
        if kind != "correction_reversal":
            originals[str(row["id"])] = uid, amount, row["market_id"]
        require(before is None or Decimal(str(before)) == balances[uid], "demo_history_invalid")
        balances[uid] += Decimal(str(amount))
        require(balances[uid] == Decimal(str(after)) and after >= 0, "demo_history_invalid")
    require(not any(audits.values()), "demo_audit_coverage_invalid")
    require(balances == {u: Decimal(str(v)) for u, v in users.items()}, "demo_balance_invalid")


def _settlement_evidence(conn):
    # v1 appends the evidence and its audit record in one writer transaction.
    # A valid hash chain alone does not detect a deleted final audit record.
    latest = {}
    audits = iter(conn.execute("""
        SELECT * FROM demo_audit_events WHERE event_type IN
        ('settlement_checked','settlement_evidence_not_confirmed') ORDER BY id
    """))
    for e in conn.execute("""
        SELECT e.*, s.user_id, s.status, s.market_id AS expected_market
        FROM settlement_evidence e LEFT JOIN demo_settlements s ON s.id=e.settlement_id ORDER BY e.id
    """):
        sid = e["settlement_id"]
        audit = next(audits, None)
        require(e["market_id"] == e["expected_market"] and e["resolution_status"] == e["validation_status"]
                and evidence_hash(json.loads(e["normalized_evidence_json"])) == e["evidence_hash"],
                "settlement_evidence_invalid")
        require(sid not in latest or latest[sid]["validation_status"] != "confirmed", "duplicate_settlement")
        latest[sid] = e
        payload = dict(market_id=e["market_id"], evidence_hash=e["evidence_hash"], fetched_at=e["fetched_at"])
        if e["validation_status"] == "confirmed":
            action = "settlement_checked"
            payload.update(status=e["status"], winning_outcome=e["winning_outcome"],
                           winning_token_id=e["winning_token_id"])
        else:
            action = "settlement_evidence_not_confirmed"
            payload.update(status=e["validation_status"], failure_codes=json.loads(e["validation_failure_codes_json"]))
        require(audit and audit["event_type"] == action and audit["reference_type"] == "demo_settlement"
                and audit["reference_id"] == str(sid) and audit["user_id"] == e["user_id"]
                and json.loads(audit["after_json"]) == payload, "settlement_audit_invalid")
    require(next(audits, None) is None, "settlement_audit_invalid")
    return latest


def _demo(conn):
    _markets(conn)
    users = dict(conn.execute("SELECT user_id, balance FROM demo_users"))
    participants = set(users) | {r[0] for r in conn.execute("SELECT participant_id FROM user_accounts")}
    require(all(isinstance(uid, str) and uid == normalize_demo_user_id(uid) for uid in participants),
            "participant_identity_invalid")
    for table in ("user_accounts", "user_sessions"):
        require(not conn.execute(f"""
            SELECT 1 FROM {table} WHERE typeof(id) != 'text' OR trim(id) = '' LIMIT 1
        """).fetchone(), "authentication_identity_invalid")
    _demo_ledger(conn, users)
    for table in ("simulated_orders", "simulated_positions", "demo_settlements"):
        require(not conn.execute(f"""
            SELECT 1 FROM {table} x LEFT JOIN markets m ON m.market_id=x.market_id
            LEFT JOIN demo_users u ON u.user_id=x.user_id
            WHERE m.market_id IS NULL OR u.user_id IS NULL LIMIT 1
        """).fetchone(), "demo_reference_invalid")
    require(not conn.execute("""
        SELECT 1 FROM demo_settlements s LEFT JOIN simulated_positions p ON s.position_id=p.id
        WHERE p.id IS NULL OR s.user_id!=p.user_id OR s.market_id!=p.market_id OR s.outcome!=p.outcome
        OR s.stake!=p.stake OR s.probability!=p.probability OR s.estimated_return!=p.estimated_return
    """).fetchone(), "settlement_reference_invalid")
    history = "user_id,market_id,outcome,stake,probability,idempotency_key,request_id"
    orders, positions = (Counter(map(tuple, conn.execute(f"SELECT {history} FROM {table}")))
                         for table in ("simulated_orders", "simulated_positions"))
    require(orders == positions, "demo_order_history_invalid")
    require(not conn.execute("""
        SELECT 1 FROM demo_point_ledger l JOIN simulated_positions p
        ON l.reference_id = CAST(p.id AS TEXT)
        WHERE l.entry_type = 'prediction'
        AND (l.idempotency_key IS NOT p.idempotency_key OR l.request_id IS NOT p.request_id)
        LIMIT 1
    """).fetchone(), "demo_command_mismatch")
    require(not conn.execute("""
        SELECT p.id FROM simulated_positions p LEFT JOIN demo_settlements s ON s.position_id=p.id
        GROUP BY p.id HAVING count(s.id) != 1
    """).fetchone(), "settlement_coverage_invalid")
    ledger_events = Counter(map(tuple, conn.execute("""
        SELECT entry_type,user_id,market_id,reference_type,reference_id,amount FROM demo_point_ledger
        WHERE entry_type IN ('prediction','settlement_win','settlement_loss')
    """)))
    expected = Counter(map(tuple, conn.execute("""
        SELECT 'prediction',user_id,market_id,'simulated_position',CAST(id AS text),-stake
        FROM simulated_positions
    """)))
    evidence = _settlement_evidence(conn)
    for s in conn.execute("SELECT * FROM demo_settlements"):
        require(s["stake"] > 0 and 0 <= s["probability"] <= 1 and
                s["estimated_return"] == estimated_simulation_return(s["stake"], s["probability"]),
                "demo_position_invalid")
        latest = evidence.get(s["id"])
        if s["status"] in ("settled_win", "settled_loss"):
            require(latest is not None and latest["validation_status"] == "confirmed"
                    and latest["winning_outcome"] == s["winning_outcome"] and s["settled_at"],
                    "settlement_evidence_invalid")
            win = s["status"] == "settled_win"
            require(s["winning_outcome"] is not None and (s["winning_outcome"] == s["outcome"]) == win
                    and s["payout"] == (s["estimated_return"] if win else 0), "settlement_payout_invalid")
            kind = "settlement_win" if win else "settlement_loss"
            expected[kind, s["user_id"], s["market_id"], "demo_settlement", str(s["id"]), s["payout"]] += 1
        else:
            status = "pending"
            if latest is not None:
                require(latest["validation_status"] != "confirmed", "settlement_state_invalid")
                status = ("settlement_unknown" if latest["validation_status"] in ("conflict", "invalid")
                          else "settlement_pending")
            require(s["status"] == status and s["payout"] == 0 and s["winning_outcome"] is None
                    and s["settled_at"] is None, "settlement_state_invalid")
    require(ledger_events == expected, "demo_ledger_coverage_invalid")
    return participants


def _sources(conn):
    """Index each immutable financial event by its unique audit reference."""
    sources = {}
    for table, ref, action in (
        ("point_supply_events", "point_supply_event", "v2_point_supply_bootstrapped"),
        ("point_allocation_events", "point_allocation_event", "v2_participant_points_allocated"),
        ("collateral_markets", "collateral_market", "v2_collateral_market_created"),
        ("reserve_events", "reserve_event", None),
        ("order_collateral_events", "order_collateral_reservation", None),
    ):
        for row in conn.execute(f"SELECT * FROM {table}"):
            require(row["engine_key"] == ledger.ENGINE_KEY, "engine_invalid")
            event = action
            if ref == "order_collateral_reservation":
                ident = row["reservation_id"]
                event = "v2_order_collateral_" + (row["release_reason"] or "reserved")
            elif ref == "reserve_event":
                ident = row["id"]
                event = "v2_complete_sets_" + ("split" if row["event_type"] == "split" else "merged")
            else:
                ident = row["market_id"] if ref == "collateral_market" else row["id"]
            key = ref, str(ident), event
            require(key not in sources, "duplicate_source")
            sources[key] = row
    return sources


def _reservation(row, event, available, locked, active):
    rid = row["id"]
    owner = row["participant_id"]
    fields = ("market_id", "side", "outcome", "quantity", "limit_price_micro")
    spec = {k: row[k] for k in fields}
    after = dict(spec, collateral_type=row["collateral_type"], collateral_amount=row["collateral_amount"])
    buy = row["side"] == "BUY"
    key = row["account_id"] if buy else (row["account_id"], row["market_id"], row["outcome"])
    amount = row["quantity"] * (row["limit_price_micro"] if buy else 1)
    reason = event["release_reason"]
    require(row["version"] == int(row["status"] == "released"), "reservation_version_invalid")
    require(row["account_id"] == ledger._participant_account_id(owner)
            and event["account_id"] == row["account_id"]
            and row["collateral_type"] == event["asset_type"] == ("point" if buy else "share")
            and amount == row["collateral_amount"] == event["asset_amount"], "reservation_invalid")
    require(row["updated_at"] == (row["released_at"] or row["created_at"]) and
            event["created_at"] == (row["created_at"] if event["event_type"] == "reserve" else row["released_at"]),
            "reservation_time_invalid")
    if event["event_type"] == "reserve":
        require(rid not in active and reason is None, "reserve_invalid")
        active.add(rid)
        payload = dict(spec, operation="order_collateral_reserve", participant_id=owner)
        after["status"] = "reserved"
    else:
        require(rid in active and row["release_reason"] == reason and reason in ("cancelled", "rejected"),
                "release_invalid")
        active.remove(rid)
        payload = dict(reservation_id=rid, operation="order_collateral_reject")
        if reason == "cancelled":
            payload.update(operation="order_collateral_cancel", participant_id=owner)
        after.update(status="released", release_reason=reason)
        amount = -amount
    require((event["available_before"], event["locked_before"]) == (available[key], locked[key]),
            "lock_history_invalid")
    available[key] -= amount
    locked[key] += amount
    require((event["available_after"], event["locked_after"]) == (available[key], locked[key])
            and min(available[key], locked[key]) >= 0, "lock_history_invalid")
    return payload, owner, after


def verify_opening(conn):
    """Reconcile v1 sources in audit order without inventing pre-checkpoint V6 events."""
    require(conn.execute("""SELECT 1 FROM prediction_engines
        WHERE engine_key=? AND engine_version=2 AND status='available'""",
        (ledger.ENGINE_KEY,)).fetchone(), "engine_unsupported")
    require(verify_audit_chain(conn)["integrity_status"] in ("empty", "verified"), "audit_invalid")
    users = _demo(conn)
    sources = _sources(conn)
    entries = defaultdict(list)
    for r in conn.execute("SELECT * FROM collateral_ledger_entries ORDER BY id"):
        entries[r["reference_type"], r["reference_id"]].append(r)
    reservations = {r["id"]: r for r in conn.execute("SELECT * FROM order_collateral_reservations")}
    available, locked, reserves = Counter(), Counter(), Counter()
    versions = Counter()
    market_versions = Counter()
    share_versions = {}
    active, markets = set(), set()
    treasury = ledger._treasury_account_id()
    accounts = {}
    for audit in conn.execute("SELECT * FROM demo_audit_events ORDER BY id"):
        ref, ident, action = (audit[k] for k in ("reference_type", "reference_id", "event_type"))
        src = sources.pop((ref, ident, action), None)
        if src is None:
            require(not action.startswith("v2_") and ref not in (
                "collateral_market", "order_collateral_reservation", "reserve_event",
                "point_supply_event", "point_allocation_event", "v2_trade"), "audit_source_invalid")
            continue
        actor = market = None
        expected = []
        if ref == "collateral_market":
            require((get_market(conn, ident) or {}).get("outcomes") == ["YES", "NO"]
                    and src["status"] == "open" and src["version"] == 0, "market_unsupported")
            markets.add(ident)
            after = dict(engine_key=ledger.ENGINE_KEY, status="open")
        elif ref in ("point_supply_event", "point_allocation_event"):
            amount, dest = src["amount_micro"], src["destination_account_id"]
            after = dict(engine_key=ledger.ENGINE_KEY, amount_micro=amount)
            if ref == "point_supply_event":
                require(dest == treasury and not accounts, "supply_invalid")
                accounts[dest] = ("operator", "operator-treasury")
                payload = dict(operation="bootstrap", amount_micro=amount)
                expected = [(dest, "bootstrap_issue", amount, 0, amount, None, None)]
            else:
                actor = src["participant_id"]
                require(actor in users and src["source_account_id"] == treasury
                        and dest == ledger._participant_account_id(actor), "allocation_invalid")
                accounts[dest] = ("participant", actor)
                payload = dict(operation="participant_allocation", participant_id=actor, amount_micro=amount)
                a, b = available[treasury], available[dest]
                require((src["source_before_micro"], src["source_after_micro"], src["destination_before_micro"],
                         src["destination_after_micro"]) == (a, a-amount, b, b+amount) and a >= amount,
                        "allocation_history_invalid")
                expected = [(treasury, "participant_allocation_debit", -amount, a, a-amount, None, None),
                            (dest, "participant_allocation_credit", amount, b, b+amount, None, None)]
                available[treasury] -= amount
                versions[treasury] += 1
            available[dest] += amount
            versions[dest] += 1
        elif ref == "reserve_event":
            aid, market, qty, op = (src[k] for k in ("account_id", "market_id", "quantity", "event_type"))
            require(aid in accounts and market in markets and op in ("split", "merge"), "set_source_invalid")
            payload = dict(operation=op, account_id=aid, market_id=market, quantity=qty)
            after = dict(market_id=market, quantity=qty)
            delta = qty if op == "split" else -qty
            amount = delta * ledger.POINT_SCALE
            a, b = available[aid], reserves[market]
            require(src["points_micro"] == abs(amount) and
                    (src["reserve_before_micro"], src["reserve_after_micro"]) == (b, b+amount),
                    "reserve_history_invalid")
            available[aid] -= amount
            versions[aid] += 1
            reserves[market] += amount
            market_versions[market] += 1
            for outcome in ("YES", "NO"):
                # v1 inserts the first split at version 0. Later changes increment once.
                key = aid, market, outcome
                share_versions[key] = share_versions.get(key, -1) + 1
                available[key] += delta
                require(min(available[aid, market, outcome], available[aid], reserves[market]) >= 0,
                        "set_history_invalid")
            expected = [(aid, "split_account_debit", -amount, a, a-amount, None, None),
                        (aid, "split_reserve_credit", amount, None, None, b, b+amount)] if delta > 0 else [
                        (aid, "merge_reserve_debit", amount, None, None, b, b+amount),
                        (aid, "merge_account_credit", -amount, a, a-amount, None, None)]
        else:
            row = reservations[src["reservation_id"]]
            require(row["market_id"] in markets and row["account_id"] in accounts, "reservation_owner_invalid")
            payload, actor, after = _reservation(row, src, available, locked, active)
            if row["side"] == "BUY":
                versions[row["account_id"]] += 1
            else:
                key = row["account_id"], row["market_id"], row["outcome"]
                require(key in share_versions, "position_missing")
                share_versions[key] += 1
        if ref != "collateral_market":
            require(src["payload_hash"] == ledger._payload_hash(payload)
                    and src["request_id"] == audit["request_id"], "payload_invalid")
        require(actor == audit["user_id"] and json.loads(audit["after_json"]) == after, "audit_payload_invalid")
        if expected:
            rows = entries.pop((ref, ident), [])
            fields = ("account_id", "entry_type", "amount_micro", "account_available_before_micro",
                      "account_available_after_micro", "reserve_before_micro", "reserve_after_micro")
            require([tuple(r[k] for k in fields) for r in rows] == expected and all(
                (r["engine_key"], r["market_id"], r["request_id"], r["created_at"]) ==
                (ledger.ENGINE_KEY, market, src["request_id"], src["created_at"]) for r in rows),
                "ledger_history_invalid")
    require(not sources and not entries, "orphan_source")
    # Recheck the v1 event legs on the sealed V6 image too. The public v1
    # collateral verifier deliberately rejects other schema versions.
    require(not conn.execute("""
        SELECT 1 FROM order_collateral_events e
        JOIN order_collateral_reservations r ON r.id=e.reservation_id
        LEFT JOIN order_collateral_ledger_entries l ON l.event_id=e.id
        GROUP BY e.id
        HAVING count(l.id)!=2 OR sum(
            l.engine_key!=e.engine_key OR l.reservation_id!=r.id OR l.account_id!=r.account_id
            OR l.asset_type!=e.asset_type OR l.market_id!=r.market_id OR l.outcome!=r.outcome
            OR l.created_at!=e.created_at OR l.request_id IS NOT e.request_id
            OR l.balance_before!=CASE l.balance_bucket WHEN 'available' THEN e.available_before ELSE e.locked_before END
            OR l.balance_after!=CASE l.balance_bucket WHEN 'available' THEN e.available_after ELSE e.locked_after END
        )!=0
    """).fetchone(), "order_history_invalid")
    require(active == {i for i, r in reservations.items() if r["status"] == "reserved"}, "lock_invalid")
    for r in conn.execute("SELECT * FROM point_accounts"):
        aid = r["account_id"]
        require(accounts.pop(aid, None) == (r["owner_type"], r["owner_id"])
                and (r["available_micro"], r["locked_micro"], r["version"]) ==
                (available[aid], locked[aid], versions[aid]), "account_history_invalid")
    require(not accounts, "account_missing")
    for a, m, o, av, lk, version in conn.execute(
            "SELECT account_id,market_id,outcome,available_shares,locked_shares,version FROM outcome_positions"):
        key = a, m, o
        require((av, lk, version) == (available[key], locked[key], share_versions.pop(key, None)),
                "position_history_invalid")
    require(not share_versions, "position_missing")
    require(not conn.execute("SELECT 1 FROM point_supply_state WHERE version != bootstrap_completed").fetchone(),
            "supply_version_invalid")
    for m, reserve, version in conn.execute("SELECT market_id,reserve_micro,version FROM market_reserves"):
        require(reserve == reserves[m] and version == market_versions[m], "reserve_history_invalid")
