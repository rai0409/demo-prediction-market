from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import base64
import hmac
import hashlib
import json
import math
from pathlib import Path
import re
import secrets
import sqlite3
import time
from typing import Any
import uuid

DEMO_USER_ID = "participant-1"
INITIAL_DEMO_POINTS = 10000.0
USER_ID_PATTERN = re.compile(r"[^a-zA-Z0-9_.-]+")
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ACCOUNT_STATUSES = frozenset({"active", "disabled"})
PASSWORD_HASH_VERSION = "scrypt-v1"
PASSWORD_SCRYPT_N = 2**14
PASSWORD_SCRYPT_R = 8
PASSWORD_SCRYPT_P = 1
PASSWORD_HASH_LENGTH = 64
PASSWORD_SALT_BYTES = 16
SESSION_TOKEN_BYTES = 32


def connect(db_path: str) -> sqlite3.Connection:
    if db_path != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("pragma foreign_keys = on")
        if int(conn.execute("pragma foreign_keys").fetchone()[0]) != 1:
            raise RuntimeError("sqlite foreign key enforcement unavailable")
        conn.execute("pragma busy_timeout = 5000")
        if int(conn.execute("pragma busy_timeout").fetchone()[0]) != 5000:
            raise RuntimeError("sqlite busy timeout unavailable")
        return conn
    except Exception:
        if conn is not None:
            conn.close()
        raise


def _rate_limit_now_ms() -> int:
    return time.time_ns() // 1_000_000


def _require_clean_rate_limit_connection(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        raise RuntimeError("rate limit operation requires clean connection")


def _rate_limit_retry_after_ms(conn: sqlite3.Connection, *, limiter_type: str, action: str, key_hash: str, now_ms: int) -> int | None:
    row = conn.execute(
        """select min(expires_at_ms) from rate_limit_events
           where limiter_type = ? and action = ? and key_hash = ? and expires_at_ms > ?""",
        (limiter_type, action, key_hash, now_ms),
    ).fetchone()
    if row is None or row[0] is None:
        return None
    return max(1, (int(row[0]) - now_ms + 999) // 1000)


def check_rate_limit(
    conn: sqlite3.Connection,
    *,
    limiter_type: str,
    action: str,
    key_hash: str,
    limit: int,
    now_ms: int | None = None,
) -> int | None:
    """Return retry-after seconds when an active bucket is full without consuming a slot."""
    _require_clean_rate_limit_connection(conn)
    current = _rate_limit_now_ms() if now_ms is None else now_ms
    conn.execute("begin immediate")
    try:
        conn.execute("delete from rate_limit_events where expires_at_ms <= ?", (current,))
        count = int(conn.execute(
            """select count(*) from rate_limit_events
               where limiter_type = ? and action = ? and key_hash = ? and expires_at_ms > ?""",
            (limiter_type, action, key_hash, current),
        ).fetchone()[0])
        retry_after = _rate_limit_retry_after_ms(
            conn, limiter_type=limiter_type, action=action, key_hash=key_hash, now_ms=current
        ) if count >= limit else None
        conn.commit()
        return retry_after
    except Exception:
        conn.rollback()
        raise


def consume_rate_limit_slot(
    conn: sqlite3.Connection,
    *,
    limiter_type: str,
    action: str,
    key_hash: str,
    limit: int,
    window_ms: int,
    now_ms: int | None = None,
) -> int | None:
    """Atomically consume one slot, returning retry-after seconds when limited."""
    _require_clean_rate_limit_connection(conn)
    current = _rate_limit_now_ms() if now_ms is None else now_ms
    conn.execute("begin immediate")
    try:
        conn.execute("delete from rate_limit_events where expires_at_ms <= ?", (current,))
        count = int(conn.execute(
            """select count(*) from rate_limit_events
               where limiter_type = ? and action = ? and key_hash = ? and expires_at_ms > ?""",
            (limiter_type, action, key_hash, current),
        ).fetchone()[0])
        if count >= limit:
            retry_after = _rate_limit_retry_after_ms(
                conn, limiter_type=limiter_type, action=action, key_hash=key_hash, now_ms=current
            )
            conn.commit()
            return retry_after
        conn.execute(
            """insert into rate_limit_events(
                limiter_type, action, key_hash, occurred_at_ms, expires_at_ms
            ) values (?, ?, ?, ?, ?)""",
            (limiter_type, action, key_hash, current, current + window_ms),
        )
        conn.commit()
        return None
    except Exception:
        conn.rollback()
        raise


def clear_rate_limit_bucket(
    conn: sqlite3.Connection,
    *,
    limiter_type: str,
    action: str,
    key_hash: str,
    now_ms: int | None = None,
) -> None:
    _require_clean_rate_limit_connection(conn)
    current = _rate_limit_now_ms() if now_ms is None else now_ms
    conn.execute("begin immediate")
    try:
        conn.execute("delete from rate_limit_events where expires_at_ms <= ?", (current,))
        conn.execute(
            "delete from rate_limit_events where limiter_type = ? and action = ? and key_hash = ?",
            (limiter_type, action, key_hash),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


LEGACY_SCHEMA_VERSION = 0
CURRENT_SCHEMA_VERSION = 1
CLOB_SCHEMA_VERSION = 2


V1_SCHEMA_SQL = """
        create table if not exists markets (
            market_id text primary key,
            payload text not null,
            updated_at text not null
        );
        create table if not exists market_snapshots (
            id integer primary key autoincrement,
            market_id text not null,
            payload text not null,
            fetched_at text not null
        );
        create table if not exists market_realtime_updates (
            id integer primary key autoincrement,
            market_id text,
            asset_id text,
            event_type text not null,
            best_bid real,
            best_ask real,
            last_trade_price real,
            price real,
            size real,
            side text,
            spread real,
            winning_outcome text,
            winning_asset_id text,
            raw_event_json text not null,
            event_timestamp text,
            received_at text not null default current_timestamp
        );
        create table if not exists fetch_runs (
            id integer primary key autoincrement,
            fetched_at text not null,
            status text not null,
            market_count integer not null
        );
        create table if not exists market_sync_runs (
            id integer primary key autoincrement,
            provider text not null,
            attempted_at text not null,
            successful_at text,
            status text not null,
            error_code text,
            requested integer not null,
            received integer not null,
            valid integer not null,
            inserted integer not null,
            updated integer not null,
            unchanged integer not null,
            skipped integer not null,
            failed integer not null,
            error_counts_json text not null
        );
        create table if not exists market_translations (
            market_id text not null,
            language text not null,
            translated_title text,
            translated_question text,
            translated_description text,
            source_title_hash text not null,
            source_question_hash text not null,
            source_description_hash text not null,
            translation_provider text not null,
            translation_model text not null,
            translation_status text not null,
            translated_at text not null,
            error_message text,
            primary key (market_id, language)
        );
        create table if not exists market_translation_attempts (
            id integer primary key autoincrement,
            market_id text not null,
            target_language text not null,
            translation_provider text not null,
            translation_model text not null,
            source_title_hash text not null,
            source_question_hash text not null,
            source_description_hash text not null,
            translated_title text,
            translated_question text,
            translated_description text,
            quality_status text not null,
            quality_failure_codes_json text not null,
            quality_details_json text not null,
            latency_ms integer,
            metered_characters integer,
            provider_request_id text,
            attempted_at text not null
        );
        create index if not exists idx_market_translation_attempts_market_attempted
            on market_translation_attempts(market_id, attempted_at desc, id desc);
        create index if not exists idx_market_translation_attempts_quality_attempted
            on market_translation_attempts(quality_status, attempted_at desc, id desc);
        create index if not exists idx_market_translation_attempts_provider_attempted
            on market_translation_attempts(translation_provider, attempted_at desc, id desc);
        create table if not exists demo_users (
            user_id text primary key,
            balance real not null
        );
        create table if not exists demo_point_ledger (
            id integer primary key autoincrement,
            user_id text not null,
            market_id text,
            amount real not null,
            balance_before real,
            balance_after real not null,
            entry_type text not null,
            note text not null,
            reference_type text,
            reference_id text,
            idempotency_key text,
            request_id text,
            created_at text not null default current_timestamp
        );
        create table if not exists demo_audit_events (
            id integer primary key autoincrement,
            event_type text not null,
            user_id text,
            route text,
            request_id text,
            reference_type text,
            reference_id text,
            before_json text,
            after_json text,
            note text,
            previous_event_hash text,
            event_hash text,
            integrity_payload_json text,
            created_at text not null default current_timestamp
        );
        create table if not exists simulated_orders (
            id integer primary key autoincrement,
            user_id text not null,
            market_id text not null,
            outcome text not null,
            stake real not null,
            probability real not null,
            idempotency_key text,
            request_id text,
            created_at text not null default current_timestamp
        );
        create table if not exists simulated_positions (
            id integer primary key autoincrement,
            user_id text not null,
            market_id text not null,
            outcome text not null,
            stake real not null,
            probability real not null,
            estimated_return real not null,
            idempotency_key text,
            request_id text,
            created_at text not null default current_timestamp
        );
        create table if not exists demo_settlements (
            id integer primary key autoincrement,
            user_id text not null,
            market_id text not null,
            position_id integer not null,
            outcome text not null,
            stake real not null,
            probability real not null,
            estimated_return real not null,
            status text not null,
            winning_outcome text,
            payout real not null default 0,
            settlement_source text,
            settlement_note text,
            settled_at text,
            created_at text not null default current_timestamp
        );
        create table if not exists settlement_evidence (
            id integer primary key autoincrement,
            market_id text not null,
            settlement_id integer,
            source_type text not null,
            fetched_at text not null,
            upstream_updated_at text,
            evidence_hash text not null,
            normalized_evidence_json text not null,
            resolution_status text not null,
            winning_outcome text,
            winning_token_id text,
            validation_status text not null,
            validation_failure_codes_json text not null,
            created_at text not null
        );
        create index if not exists idx_settlement_evidence_market_hash
            on settlement_evidence(market_id, evidence_hash);
        create index if not exists idx_settlement_evidence_settlement_id
            on settlement_evidence(settlement_id, id desc);
        create table if not exists user_accounts (
            id text primary key,
            email_normalized text not null unique,
            email_display text not null,
            password_hash text not null,
            participant_id text not null unique,
            account_status text not null check(account_status in ('active', 'disabled')),
            created_at text not null,
            updated_at text not null,
            password_changed_at text not null,
            last_login_at text
        );
        create table if not exists user_sessions (
            id text primary key,
            user_id text not null,
            token_hash text not null unique,
            created_at text not null,
            expires_at text not null,
            last_seen_at text not null,
            revoked_at text,
            revoke_reason text,
            user_agent_hash text,
            foreign key(user_id) references user_accounts(id)
        );
        create index if not exists idx_user_sessions_user_id on user_sessions(user_id);
        create index if not exists idx_user_sessions_expires_at on user_sessions(expires_at);
        create index if not exists idx_user_sessions_revoked_at on user_sessions(revoked_at);
        create table if not exists rate_limit_events (
            id integer primary key autoincrement,
            limiter_type text not null check(limiter_type in ('post', 'auth')),
            action text not null,
            key_hash text not null,
            occurred_at_ms integer not null check(occurred_at_ms >= 0),
            expires_at_ms integer not null check(expires_at_ms > occurred_at_ms)
        );
        create index if not exists idx_rate_limit_events_bucket_expiry
            on rate_limit_events(limiter_type, action, key_hash, expires_at_ms, id);
        create index if not exists idx_rate_limit_events_expiry
            on rate_limit_events(expires_at_ms, id);
        create table if not exists prediction_engines (
            engine_key text primary key,
            engine_version integer not null,
            status text not null check(status in ('legacy', 'available', 'disabled')),
            created_at text not null
        );
        create table if not exists point_supply_state (
            engine_key text primary key,
            issued_micro integer not null default 0 check(issued_micro >= 0),
            burned_micro integer not null default 0 check(burned_micro >= 0),
            bootstrap_completed integer not null default 0 check(bootstrap_completed in (0, 1)),
            version integer not null default 0 check(version >= 0),
            updated_at text not null,
            foreign key(engine_key) references prediction_engines(engine_key)
        );
        create table if not exists point_supply_events (
            id integer primary key autoincrement,
            engine_key text not null,
            event_type text not null check(event_type in ('bootstrap_issue', 'burn')),
            destination_account_id text,
            amount_micro integer not null check(amount_micro > 0),
            idempotency_key text not null,
            request_id text,
            payload_hash text not null,
            created_at text not null,
            unique(engine_key, idempotency_key),
            foreign key(engine_key) references prediction_engines(engine_key)
        );
        create table if not exists point_accounts (
            account_id text primary key,
            engine_key text not null,
            owner_type text not null check(owner_type in ('participant', 'operator', 'system')),
            owner_id text not null,
            available_micro integer not null default 0 check(available_micro >= 0),
            locked_micro integer not null default 0 check(locked_micro >= 0),
            version integer not null default 0 check(version >= 0),
            created_at text not null,
            updated_at text not null,
            unique(engine_key, owner_type, owner_id),
            foreign key(engine_key) references prediction_engines(engine_key)
        );
        create table if not exists collateral_markets (
            market_id text primary key,
            engine_key text not null,
            status text not null check(status in ('draft', 'open', 'frozen', 'closed', 'resolved', 'void')),
            point_scale integer not null check(point_scale = 10000),
            version integer not null default 0 check(version >= 0),
            created_at text not null,
            updated_at text not null,
            foreign key(engine_key) references prediction_engines(engine_key)
        );
        create table if not exists market_reserves (
            market_id text primary key,
            reserve_micro integer not null default 0 check(reserve_micro >= 0),
            net_complete_sets integer not null default 0 check(net_complete_sets >= 0),
            version integer not null default 0 check(version >= 0),
            updated_at text not null,
            check(reserve_micro = net_complete_sets * 10000),
            foreign key(market_id) references collateral_markets(market_id)
        );
        create table if not exists outcome_positions (
            account_id text not null,
            market_id text not null,
            outcome text not null check(outcome in ('YES', 'NO')),
            available_shares integer not null default 0 check(available_shares >= 0),
            locked_shares integer not null default 0 check(locked_shares >= 0),
            version integer not null default 0 check(version >= 0),
            updated_at text not null,
            primary key(account_id, market_id, outcome),
            foreign key(account_id) references point_accounts(account_id),
            foreign key(market_id) references collateral_markets(market_id)
        );
        create table if not exists reserve_events (
            id integer primary key autoincrement,
            engine_key text not null,
            market_id text not null,
            account_id text not null,
            event_type text not null check(event_type in ('split', 'merge')),
            quantity integer not null check(quantity > 0),
            points_micro integer not null check(points_micro > 0),
            reserve_before_micro integer not null check(reserve_before_micro >= 0),
            reserve_after_micro integer not null check(reserve_after_micro >= 0),
            idempotency_key text not null,
            request_id text,
            payload_hash text not null,
            created_at text not null,
            unique(engine_key, account_id, idempotency_key),
            foreign key(engine_key) references prediction_engines(engine_key),
            foreign key(market_id) references collateral_markets(market_id),
            foreign key(account_id) references point_accounts(account_id)
        );
        create table if not exists collateral_ledger_entries (
            id integer primary key autoincrement,
            engine_key text not null,
            account_id text,
            market_id text,
            entry_type text not null check(entry_type in (
                'bootstrap_issue', 'split_account_debit', 'split_reserve_credit',
                'merge_reserve_debit', 'merge_account_credit',
                'participant_allocation_debit', 'participant_allocation_credit'
            )),
            amount_micro integer not null,
            account_available_before_micro integer,
            account_available_after_micro integer,
            reserve_before_micro integer,
            reserve_after_micro integer,
            reference_type text not null,
            reference_id text not null,
            request_id text,
            created_at text not null,
            foreign key(engine_key) references prediction_engines(engine_key)
        );
        create table if not exists point_allocation_events (
            id integer primary key autoincrement,
            engine_key text not null,
            source_account_id text not null,
            destination_account_id text not null,
            participant_id text not null,
            amount_micro integer not null check(amount_micro > 0),
            source_before_micro integer not null check(source_before_micro >= 0),
            source_after_micro integer not null check(source_after_micro >= 0),
            destination_before_micro integer not null check(destination_before_micro >= 0),
            destination_after_micro integer not null check(destination_after_micro >= 0),
            idempotency_key text not null,
            request_id text,
            payload_hash text not null,
            created_at text not null,
            check(source_account_id <> destination_account_id),
            check(source_before_micro - amount_micro = source_after_micro),
            check(destination_before_micro + amount_micro = destination_after_micro),
            unique(engine_key, idempotency_key),
            foreign key(engine_key) references prediction_engines(engine_key),
            foreign key(source_account_id) references point_accounts(account_id),
            foreign key(destination_account_id) references point_accounts(account_id)
        );
        create table if not exists order_collateral_reservations (
            id integer primary key autoincrement, engine_key text not null, account_id text not null,
            participant_id text not null, market_id text not null, side text not null check(side in ('BUY','SELL')),
            outcome text not null check(outcome in ('YES','NO')), quantity integer not null check(quantity > 0),
            limit_price_micro integer not null check(limit_price_micro between 1 and 10000),
            collateral_type text not null check(collateral_type in ('point','share')),
            collateral_amount integer not null check(collateral_amount > 0),
            status text not null check(status in ('reserved','released')),
            release_reason text check(release_reason is null or release_reason in ('cancelled','rejected')),
            version integer not null default 0 check(version >= 0), created_at text not null, updated_at text not null, released_at text,
            check((side = 'BUY' and collateral_type = 'point' and collateral_amount = quantity * limit_price_micro) or (side = 'SELL' and collateral_type = 'share' and collateral_amount = quantity)),
            check((status = 'reserved' and release_reason is null and released_at is null) or (status = 'released' and release_reason is not null and released_at is not null)),
            foreign key(engine_key) references prediction_engines(engine_key), foreign key(account_id) references point_accounts(account_id), foreign key(market_id) references collateral_markets(market_id)
        );
        create table if not exists order_collateral_events (
            id integer primary key autoincrement, engine_key text not null, reservation_id integer not null, account_id text not null,
            event_type text not null check(event_type in ('reserve','release')), release_reason text check(release_reason is null or release_reason in ('cancelled','rejected')),
            asset_type text not null check(asset_type in ('point','share')), asset_amount integer not null check(asset_amount > 0),
            available_before integer not null check(available_before >= 0), available_after integer not null check(available_after >= 0),
            locked_before integer not null check(locked_before >= 0), locked_after integer not null check(locked_after >= 0),
            idempotency_key text not null, request_id text, payload_hash text not null, created_at text not null,
            check((event_type = 'reserve' and release_reason is null and available_after = available_before - asset_amount and locked_after = locked_before + asset_amount) or (event_type = 'release' and release_reason is not null and available_after = available_before + asset_amount and locked_after = locked_before - asset_amount)),
            unique(engine_key, account_id, idempotency_key), foreign key(engine_key) references prediction_engines(engine_key), foreign key(reservation_id) references order_collateral_reservations(id), foreign key(account_id) references point_accounts(account_id)
        );
        CREATE INDEX IF NOT EXISTS idx_order_collateral_event_reservation
        ON order_collateral_events(reservation_id);
        CREATE INDEX IF NOT EXISTS idx_order_collateral_event_account
        ON order_collateral_events(account_id);
        create table if not exists order_collateral_ledger_entries (
            id integer primary key autoincrement, engine_key text not null, reservation_id integer not null, event_id integer not null,
            account_id text not null, market_id text not null, outcome text not null check(outcome in ('YES','NO')),
            asset_type text not null check(asset_type in ('point','share')), balance_bucket text not null check(balance_bucket in ('available','locked')),
            delta integer not null check(delta <> 0), balance_before integer not null check(balance_before >= 0), balance_after integer not null check(balance_after >= 0), request_id text, created_at text not null,
            check(balance_before + delta = balance_after), unique(event_id, balance_bucket),
            foreign key(engine_key) references prediction_engines(engine_key), foreign key(reservation_id) references order_collateral_reservations(id), foreign key(event_id) references order_collateral_events(id), foreign key(account_id) references point_accounts(account_id), foreign key(market_id) references collateral_markets(market_id)
        );
        CREATE INDEX IF NOT EXISTS idx_order_collateral_ledger_reservation
        ON order_collateral_ledger_entries(reservation_id);
        CREATE INDEX IF NOT EXISTS idx_order_collateral_ledger_event
        ON order_collateral_ledger_entries(event_id);
        CREATE INDEX IF NOT EXISTS idx_order_collateral_ledger_account
        ON order_collateral_ledger_entries(account_id);
        CREATE INDEX IF NOT EXISTS idx_order_collateral_ledger_market
        ON order_collateral_ledger_entries(market_id);
        create index if not exists idx_point_accounts_owner
            on point_accounts(engine_key, owner_type, owner_id);
        create index if not exists idx_outcome_positions_market_outcome
            on outcome_positions(market_id, outcome);
        create index if not exists idx_reserve_events_market_created
            on reserve_events(market_id, created_at, id);
        create index if not exists idx_collateral_ledger_reference
            on collateral_ledger_entries(reference_type, reference_id);
        create index if not exists idx_collateral_ledger_market_created
            on collateral_ledger_entries(market_id, created_at, id);
        create index if not exists idx_point_allocation_participant_created
            on point_allocation_events(participant_id, created_at, id);
        create index if not exists idx_point_allocation_source_created
            on point_allocation_events(source_account_id, created_at, id);
        create index if not exists idx_point_allocation_destination_created
            on point_allocation_events(destination_account_id, created_at, id);
        create index if not exists idx_order_collateral_reservation_account on order_collateral_reservations(account_id, created_at, id);
        create index if not exists idx_order_collateral_reservation_participant on order_collateral_reservations(participant_id, created_at, id);
        create index if not exists idx_order_collateral_reservation_market on order_collateral_reservations(market_id, created_at, id);
"""


CURRENT_SCHEMA_REQUIRED_TABLES = frozenset({
    "markets", "market_snapshots", "market_realtime_updates", "fetch_runs", "market_sync_runs",
    "market_translations", "market_translation_attempts", "demo_users", "demo_point_ledger",
    "demo_audit_events", "simulated_orders", "simulated_positions", "demo_settlements",
    "settlement_evidence", "user_accounts", "user_sessions", "rate_limit_events",
    "prediction_engines", "point_supply_state", "point_supply_events", "point_accounts",
    "collateral_markets", "market_reserves", "outcome_positions", "reserve_events",
    "collateral_ledger_entries", "point_allocation_events", "order_collateral_reservations",
    "order_collateral_events", "order_collateral_ledger_entries",
})

CURRENT_SCHEMA_REQUIRED_INDEXES = frozenset({
    "idx_market_translation_attempts_market_attempted", "idx_market_translation_attempts_quality_attempted",
    "idx_market_translation_attempts_provider_attempted", "idx_settlement_evidence_market_hash",
    "idx_settlement_evidence_settlement_id", "idx_user_sessions_user_id", "idx_user_sessions_expires_at",
    "idx_user_sessions_revoked_at", "idx_rate_limit_events_bucket_expiry", "idx_rate_limit_events_expiry",
    "idx_point_accounts_owner", "idx_outcome_positions_market_outcome", "idx_reserve_events_market_created",
    "idx_collateral_ledger_reference", "idx_collateral_ledger_market_created",
    "idx_point_allocation_participant_created", "idx_point_allocation_source_created",
    "idx_point_allocation_destination_created", "idx_order_collateral_event_reservation",
    "idx_order_collateral_event_account", "idx_order_collateral_ledger_reservation",
    "idx_order_collateral_ledger_event", "idx_order_collateral_ledger_account",
    "idx_order_collateral_ledger_market", "idx_order_collateral_reservation_account",
    "idx_order_collateral_reservation_participant", "idx_order_collateral_reservation_market",
})

CURRENT_SCHEMA_COLUMNS = {
    "markets": ("market_id", "payload", "updated_at"),
    "market_translations": ("market_id", "language", "translated_title", "translated_question", "translated_description", "source_title_hash", "source_question_hash", "source_description_hash", "translation_provider", "translation_model", "translation_status", "translated_at", "error_message"),
    "demo_users": ("user_id", "balance"),
    "demo_point_ledger": ("id", "user_id", "market_id", "amount", "balance_before", "balance_after", "entry_type", "note", "reference_type", "reference_id", "idempotency_key", "request_id", "created_at"),
    "demo_audit_events": ("id", "event_type", "user_id", "route", "request_id", "reference_type", "reference_id", "before_json", "after_json", "note", "previous_event_hash", "event_hash", "integrity_payload_json", "created_at"),
    "simulated_orders": ("id", "user_id", "market_id", "outcome", "stake", "probability", "idempotency_key", "request_id", "created_at"),
    "simulated_positions": ("id", "user_id", "market_id", "outcome", "stake", "probability", "estimated_return", "idempotency_key", "request_id", "created_at"),
    "user_accounts": ("id", "email_normalized", "email_display", "password_hash", "participant_id", "account_status", "created_at", "updated_at", "password_changed_at", "last_login_at"),
    "user_sessions": ("id", "user_id", "token_hash", "created_at", "expires_at", "last_seen_at", "revoked_at", "revoke_reason", "user_agent_hash"),
    "rate_limit_events": ("id", "limiter_type", "action", "key_hash", "occurred_at_ms", "expires_at_ms"),
    "collateral_ledger_entries": ("id", "engine_key", "account_id", "market_id", "entry_type", "amount_micro", "account_available_before_micro", "account_available_after_micro", "reserve_before_micro", "reserve_after_micro", "reference_type", "reference_id", "request_id", "created_at"),
    "order_collateral_reservations": ("id", "engine_key", "account_id", "participant_id", "market_id", "side", "outcome", "quantity", "limit_price_micro", "collateral_type", "collateral_amount", "status", "release_reason", "version", "created_at", "updated_at", "released_at"),
    "order_collateral_events": ("id", "engine_key", "reservation_id", "account_id", "event_type", "release_reason", "asset_type", "asset_amount", "available_before", "available_after", "locked_before", "locked_after", "idempotency_key", "request_id", "payload_hash", "created_at"),
    "order_collateral_ledger_entries": ("id", "engine_key", "reservation_id", "event_id", "account_id", "market_id", "outcome", "asset_type", "balance_bucket", "delta", "balance_before", "balance_after", "request_id", "created_at"),
}


def _schema_statements(sql: str):
    statement = ""
    for line in sql.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            yield statement
            statement = ""
    if statement.strip():
        raise RuntimeError("incomplete schema statement")


def _validate_schema_v1(conn: sqlite3.Connection) -> None:
    tables = {row[0] for row in conn.execute("select name from sqlite_master where type = 'table'")}
    missing_tables = CURRENT_SCHEMA_REQUIRED_TABLES.difference(tables)
    if missing_tables:
        raise RuntimeError(f"schema v1 missing tables: {sorted(missing_tables)}")
    indexes = {row[0] for row in conn.execute("select name from sqlite_master where type = 'index'")}
    missing_indexes = CURRENT_SCHEMA_REQUIRED_INDEXES.difference(indexes)
    if missing_indexes:
        raise RuntimeError(f"schema v1 missing indexes: {sorted(missing_indexes)}")
    for table, expected_columns in CURRENT_SCHEMA_COLUMNS.items():
        columns = tuple(row["name"] for row in conn.execute(f"pragma table_info({table})"))
        if len(columns) != len(expected_columns) or set(columns) != set(expected_columns):
            raise RuntimeError(f"schema v1 invalid columns for {table}")
    if conn.execute("pragma foreign_key_check").fetchone() is not None:
        raise RuntimeError("schema v1 foreign key check failed")



def _backfill_fully_legacy_audit_chain(conn: sqlite3.Connection) -> int:
    """Backfill integrity metadata only for a fully legacy-unhashed audit chain."""
    rows = conn.execute(
        "select * from demo_audit_events order by id asc"
    ).fetchall()

    if not rows:
        return 0

    legacy_rows = []
    hashed_rows = []

    for row in rows:
        previous_hash = row["previous_event_hash"] or ""
        event_hash = row["event_hash"] or ""
        payload_json = row["integrity_payload_json"] or ""

        if not previous_hash and not event_hash and not payload_json:
            legacy_rows.append(row)
            continue

        if event_hash and payload_json:
            hashed_rows.append(row)
            continue

        raise RuntimeError(
            "audit integrity metadata partially populated; explicit reconciliation required"
        )

    if legacy_rows and hashed_rows:
        raise RuntimeError(
            "mixed legacy and hashed audit chain; explicit reconciliation required"
        )

    if hashed_rows:
        result = verify_audit_chain(conn)
        if result["integrity_status"] != "verified":
            raise RuntimeError("existing audit chain verification failed")
        return 0

    previous_hash = ""

    for row in legacy_rows:
        reference_id = (
            str(row["reference_id"])
            if row["reference_id"] is not None
            else None
        )

        payload_json = _canonical_json(
            _audit_integrity_payload(
                event_type=row["event_type"],
                user_id=row["user_id"],
                route=row["route"],
                request_id=row["request_id"],
                reference_type=row["reference_type"],
                reference_id=reference_id,
                before_json=row["before_json"],
                after_json=row["after_json"],
                note=row["note"],
                created_at=row["created_at"],
            )
        )

        event_hash = _audit_event_hash(previous_hash, payload_json)

        cursor = conn.execute(
            """
            update demo_audit_events
            set previous_event_hash = ?,
                event_hash = ?,
                integrity_payload_json = ?
            where id = ?
              and (previous_event_hash is null or previous_event_hash = '')
              and (event_hash is null or event_hash = '')
              and (integrity_payload_json is null or integrity_payload_json = '')
            """,
            (
                previous_hash,
                event_hash,
                payload_json,
                row["id"],
            ),
        )

        if cursor.rowcount != 1:
            raise RuntimeError(
                "legacy audit row changed during integrity backfill"
            )

        previous_hash = event_hash

    insert_audit_event(
        conn,
        event_type="audit_integrity_backfilled",
        reference_type="schema_migration",
        reference_id=f"{LEGACY_SCHEMA_VERSION}->{CURRENT_SCHEMA_VERSION}",
        after={
            "backfilled_rows": len(legacy_rows),
            "schema_version": CURRENT_SCHEMA_VERSION,
        },
        note="legacy audit integrity metadata backfilled",
    )

    result = verify_audit_chain(conn)
    if result["integrity_status"] != "verified":
        raise RuntimeError("audit integrity backfill verification failed")

    return len(legacy_rows)

def init_db(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        raise RuntimeError("schema migration requires clean connection")
    conn.execute("begin immediate")
    try:
        version = int(conn.execute("pragma user_version").fetchone()[0])
        if version == LEGACY_SCHEMA_VERSION:
            for statement in _schema_statements(V1_SCHEMA_SQL):
                conn.execute(statement)
            _migrate_collateral_ledger_entries(conn)
            _ensure_column(conn, "demo_point_ledger", "balance_before", "real")
            _ensure_column(conn, "demo_point_ledger", "reference_type", "text")
            _ensure_column(conn, "demo_point_ledger", "reference_id", "text")
            _ensure_column(conn, "demo_point_ledger", "idempotency_key", "text")
            _ensure_column(conn, "demo_point_ledger", "request_id", "text")
            _ensure_column(conn, "demo_audit_events", "previous_event_hash", "text")
            _ensure_column(conn, "demo_audit_events", "event_hash", "text")
            _ensure_column(conn, "demo_audit_events", "integrity_payload_json", "text")
            _ensure_column(conn, "simulated_orders", "idempotency_key", "text")
            _ensure_column(conn, "simulated_orders", "request_id", "text")
            _ensure_column(conn, "simulated_positions", "idempotency_key", "text")
            _ensure_column(conn, "simulated_positions", "request_id", "text")
            _backfill_fully_legacy_audit_chain(conn)
            now = datetime.now(timezone.utc).isoformat()
            conn.execute("insert or ignore into prediction_engines(engine_key, engine_version, status, created_at) values (?, ?, ?, ?)", ("fixed_odds_v1", 1, "legacy", now))
            conn.execute("insert or ignore into prediction_engines(engine_key, engine_version, status, created_at) values (?, ?, ?, ?)", ("collateralized_clob_v2", 2, "available", now))
            conn.execute("insert or ignore into point_supply_state(engine_key, updated_at) values (?, ?)", ("collateralized_clob_v2", now))
            if conn.execute("select user_id from demo_users where user_id = ?", (DEMO_USER_ID,)).fetchone() is None:
                conn.execute("insert into demo_users(user_id, balance) values (?, ?)", (DEMO_USER_ID, INITIAL_DEMO_POINTS))
                conn.execute("insert into demo_point_ledger(user_id, amount, balance_after, entry_type, note) values (?, ?, ?, ?, ?)", (DEMO_USER_ID, INITIAL_DEMO_POINTS, INITIAL_DEMO_POINTS, "initial", "initial demo points"))
        elif version != CURRENT_SCHEMA_VERSION:
            raise RuntimeError(f"unsupported schema version: {version}")
        _validate_schema_v1(conn)
        if version == LEGACY_SCHEMA_VERSION:
            conn.execute(f"pragma user_version = {CURRENT_SCHEMA_VERSION}")
            if int(conn.execute("pragma user_version").fetchone()[0]) != CURRENT_SCHEMA_VERSION:
                raise RuntimeError("schema version update failed")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _migrate_collateral_ledger_entries(conn: sqlite3.Connection) -> None:
    """Add allocation entry types without altering existing ledger rows or IDs."""
    row = conn.execute(
        "select sql from sqlite_master where type = 'table' and name = 'collateral_ledger_entries'"
    ).fetchone()
    if row is None:
        raise RuntimeError("collateral ledger table missing")
    if "participant_allocation_debit" in (row["sql"] or "") and "participant_allocation_credit" in (row["sql"] or ""):
        return
    columns = [item["name"] for item in conn.execute("pragma table_info(collateral_ledger_entries)")]
    expected = [
        "id", "engine_key", "account_id", "market_id", "entry_type", "amount_micro",
        "account_available_before_micro", "account_available_after_micro", "reserve_before_micro",
        "reserve_after_micro", "reference_type", "reference_id", "request_id", "created_at",
    ]
    if columns != expected:
        raise RuntimeError("unsupported collateral ledger schema")
    conn.execute(
        """
        create table collateral_ledger_entries_migrating (
            id integer primary key autoincrement,
            engine_key text not null,
            account_id text,
            market_id text,
            entry_type text not null check(entry_type in (
                'bootstrap_issue', 'split_account_debit', 'split_reserve_credit',
                'merge_reserve_debit', 'merge_account_credit',
                'participant_allocation_debit', 'participant_allocation_credit'
            )),
            amount_micro integer not null,
            account_available_before_micro integer,
            account_available_after_micro integer,
            reserve_before_micro integer,
            reserve_after_micro integer,
            reference_type text not null,
            reference_id text not null,
            request_id text,
            created_at text not null,
            foreign key(engine_key) references prediction_engines(engine_key)
        );
        """
    )
    column_list = ", ".join(expected)
    conn.execute(
        f"insert into collateral_ledger_entries_migrating ({column_list}) "
        f"select {column_list} from collateral_ledger_entries"
    )
    conn.execute("drop table collateral_ledger_entries")
    conn.execute("alter table collateral_ledger_entries_migrating rename to collateral_ledger_entries")
    conn.execute(
        "create index if not exists idx_collateral_ledger_reference "
        "on collateral_ledger_entries(reference_type, reference_id)"
    )
    conn.execute(
        "create index if not exists idx_collateral_ledger_market_created "
        "on collateral_ledger_entries(market_id, created_at, id)"
    )


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, declaration: str) -> None:
    columns = {row["name"] for row in conn.execute(f"pragma table_info({table})").fetchall()}
    if column not in columns:
        conn.execute(f"alter table {table} add column {column} {declaration}")


_TRANSLATION_ATTEMPT_STATUSES = frozenset({"passed", "failed"})
_TRANSLATION_ATTEMPT_LIMIT_MAX = 200


def _required_translation_attempt_text(value: str | None, field: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise ValueError(f"{field} must not be empty")
    return normalized


def _canonical_translation_attempt_json(value: Any, *, field: str, expected_type: type) -> str:
    if not isinstance(value, expected_type):
        raise ValueError(f"{field} must be a JSON {expected_type.__name__}")
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be JSON-compatible") from exc


def _normalize_failure_codes(value: list[str] | tuple[str, ...]) -> list[str]:
    if not isinstance(value, (list, tuple)):
        raise ValueError("quality_failure_codes must be a JSON array")
    normalized: list[str] = []
    for code in value:
        if not isinstance(code, str) or not code.strip():
            raise ValueError("quality_failure_codes must contain non-empty strings")
        code = code.strip()
        if code not in normalized:
            normalized.append(code)
    return normalized


def _validate_translation_attempt(
    *,
    market_id: str,
    target_language: str,
    translation_provider: str,
    translation_model: str,
    source_title_hash: str,
    source_question_hash: str,
    source_description_hash: str,
    quality_status: str,
    quality_failure_codes: list[str] | tuple[str, ...],
    quality_details: dict[str, Any],
    latency_ms: int | None,
    metered_characters: int | None,
) -> tuple[dict[str, str], list[str], str]:
    values = {
        "market_id": _required_translation_attempt_text(market_id, "market_id"),
        "target_language": _required_translation_attempt_text(target_language, "target_language"),
        "translation_provider": _required_translation_attempt_text(translation_provider, "translation_provider"),
        "translation_model": _required_translation_attempt_text(translation_model, "translation_model"),
        "source_title_hash": _required_translation_attempt_text(source_title_hash, "source_title_hash"),
        "source_question_hash": _required_translation_attempt_text(source_question_hash, "source_question_hash"),
        "source_description_hash": _required_translation_attempt_text(source_description_hash, "source_description_hash"),
    }
    if quality_status not in _TRANSLATION_ATTEMPT_STATUSES:
        raise ValueError("quality_status must be passed or failed")
    failure_codes = _normalize_failure_codes(quality_failure_codes)
    if quality_status == "passed" and failure_codes:
        raise ValueError("passed attempts must not have quality failure codes")
    if quality_status == "failed" and not failure_codes:
        raise ValueError("failed attempts must have quality failure codes")
    for field, metric in (("latency_ms", latency_ms), ("metered_characters", metered_characters)):
        if metric is not None and (isinstance(metric, bool) or not isinstance(metric, int) or metric < 0):
            raise ValueError(f"{field} must be null or a non-negative integer")
    # quality_details must never include credentials, HTTP headers, or raw request/response payloads.
    details_json = _canonical_translation_attempt_json(quality_details, field="quality_details", expected_type=dict)
    return values, failure_codes, details_json


def _decode_translation_attempt(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    item = dict(row)
    item["quality_failure_codes"] = json.loads(item.pop("quality_failure_codes_json"))
    item["quality_details"] = json.loads(item.pop("quality_details_json"))
    return item


def insert_market_translation_attempt(
    conn: sqlite3.Connection,
    *,
    market_id: str,
    target_language: str,
    translation_provider: str,
    translation_model: str,
    source_title_hash: str,
    source_question_hash: str,
    source_description_hash: str,
    translated_title: str | None,
    translated_question: str | None,
    translated_description: str | None,
    quality_status: str,
    quality_failure_codes: list[str] | tuple[str, ...],
    quality_details: dict[str, Any],
    latency_ms: int | None = None,
    metered_characters: int | None = None,
    provider_request_id: str | None = None,
    attempted_at: str | None = None,
) -> dict[str, Any]:
    """Save one evaluated attempt without committing the caller's transaction.

    ``quality_details`` must not contain credentials, HTTP headers, or raw request/response payloads.
    """
    values, failure_codes, details_json = _validate_translation_attempt(
        market_id=market_id,
        target_language=target_language,
        translation_provider=translation_provider,
        translation_model=translation_model,
        source_title_hash=source_title_hash,
        source_question_hash=source_question_hash,
        source_description_hash=source_description_hash,
        quality_status=quality_status,
        quality_failure_codes=quality_failure_codes,
        quality_details=quality_details,
        latency_ms=latency_ms,
        metered_characters=metered_characters,
    )
    timestamp = attempted_at or datetime.now(timezone.utc).isoformat()
    try:
        parsed_timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("attempted_at must be an ISO 8601 timestamp") from exc
    if parsed_timestamp.tzinfo is None or parsed_timestamp.utcoffset() != timezone.utc.utcoffset(parsed_timestamp):
        raise ValueError("attempted_at must be a UTC ISO 8601 timestamp")
    cursor = conn.execute(
        """
        insert into market_translation_attempts(
            market_id, target_language, translation_provider, translation_model,
            source_title_hash, source_question_hash, source_description_hash,
            translated_title, translated_question, translated_description,
            quality_status, quality_failure_codes_json, quality_details_json,
            latency_ms, metered_characters, provider_request_id, attempted_at
        ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            values["market_id"], values["target_language"], values["translation_provider"], values["translation_model"],
            values["source_title_hash"], values["source_question_hash"], values["source_description_hash"],
            translated_title, translated_question, translated_description, quality_status,
            _canonical_translation_attempt_json(failure_codes, field="quality_failure_codes", expected_type=list), details_json,
            latency_ms, metered_characters, provider_request_id, timestamp,
        ),
    )
    return get_market_translation_attempt(conn, int(cursor.lastrowid)) or {}


def get_market_translation_attempt(conn: sqlite3.Connection, attempt_id: int) -> dict[str, Any] | None:
    return _decode_translation_attempt(
        conn.execute("select * from market_translation_attempts where id = ?", (attempt_id,)).fetchone()
    )


def list_market_translation_attempts(
    conn: sqlite3.Connection,
    *,
    market_id: str | None = None,
    target_language: str | None = None,
    translation_provider: str | None = None,
    quality_status: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")
    if quality_status is not None and quality_status not in _TRANSLATION_ATTEMPT_STATUSES:
        raise ValueError("quality_status must be passed or failed")
    clauses: list[str] = []
    params: list[Any] = []
    for column, value in (
        ("market_id", market_id),
        ("target_language", target_language),
        ("translation_provider", translation_provider),
        ("quality_status", quality_status),
    ):
        if value is not None:
            clauses.append(f"{column} = ?")
            params.append(_required_translation_attempt_text(value, column))
    where = f" where {' and '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"select * from market_translation_attempts{where} order by attempted_at desc, id desc limit ?",
        [*params, min(limit, _TRANSLATION_ATTEMPT_LIMIT_MAX)],
    ).fetchall()
    return [_decode_translation_attempt(row) for row in rows if row is not None]


def _upsert_accepted_market_translation(
    conn: sqlite3.Connection,
    *,
    market_id: str,
    language: str,
    translated_title: str | None,
    translated_question: str | None,
    translated_description: str | None,
    source_title_hash: str,
    source_question_hash: str,
    source_description_hash: str,
    provider: str,
    model: str,
) -> None:
    """Match the existing translation cache upsert without committing an outer transaction."""
    conn.execute(
        """
        insert into market_translations(
            market_id, language, translated_title, translated_question, translated_description,
            source_title_hash, source_question_hash, source_description_hash,
            translation_provider, translation_model, translation_status, translated_at, error_message
        ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        on conflict(market_id, language) do update set
            translated_title = excluded.translated_title,
            translated_question = excluded.translated_question,
            translated_description = excluded.translated_description,
            source_title_hash = excluded.source_title_hash,
            source_question_hash = excluded.source_question_hash,
            source_description_hash = excluded.source_description_hash,
            translation_provider = excluded.translation_provider,
            translation_model = excluded.translation_model,
            translation_status = excluded.translation_status,
            translated_at = excluded.translated_at,
            error_message = excluded.error_message
        """,
        (
            market_id, language, translated_title, translated_question, translated_description,
            source_title_hash, source_question_hash, source_description_hash,
            provider, model, "success", datetime.now(timezone.utc).isoformat(), None,
        ),
    )


def record_translation_evaluation(
    conn: sqlite3.Connection,
    **attempt: Any,
) -> dict[str, Any]:
    """Atomically retain an evaluation attempt and adopt only a passed translation cache entry."""
    outer_transaction = conn.in_transaction
    savepoint = f"translation_evaluation_{id(conn)}"
    if outer_transaction:
        conn.execute(f"savepoint {savepoint}")
    try:
        saved_attempt = insert_market_translation_attempt(conn, **attempt)
        if attempt["quality_status"] == "passed":
            _upsert_accepted_market_translation(
                conn,
                market_id=saved_attempt["market_id"],
                language=saved_attempt["target_language"],
                translated_title=saved_attempt["translated_title"],
                translated_question=saved_attempt["translated_question"],
                translated_description=saved_attempt["translated_description"],
                source_title_hash=saved_attempt["source_title_hash"],
                source_question_hash=saved_attempt["source_question_hash"],
                source_description_hash=saved_attempt["source_description_hash"],
                provider=saved_attempt["translation_provider"],
                model=saved_attempt["translation_model"],
            )
        if outer_transaction:
            conn.execute(f"release savepoint {savepoint}")
        else:
            conn.commit()
    except Exception:
        if outer_transaction:
            conn.execute(f"rollback to savepoint {savepoint}")
            conn.execute(f"release savepoint {savepoint}")
        else:
            conn.rollback()
        raise
    return {"attempt": saved_attempt, "accepted": attempt["quality_status"] == "passed"}


def normalize_demo_user_id(value: str | None) -> str:
    text = (value or DEMO_USER_ID).strip()
    if not text:
        text = DEMO_USER_ID
    normalized = USER_ID_PATTERN.sub("-", text)[:40].strip(".-_")
    return normalized or DEMO_USER_ID


def ensure_demo_user(conn: sqlite3.Connection, user_id: str) -> str:
    normalized = normalize_demo_user_id(user_id)
    existing = conn.execute("select user_id from demo_users where user_id = ?", (normalized,)).fetchone()
    if existing is None:
        conn.execute("insert into demo_users(user_id, balance) values (?, ?)", (normalized, INITIAL_DEMO_POINTS))
        conn.execute(
            """
            insert into demo_point_ledger(user_id, amount, balance_before, balance_after, entry_type, note)
            values (?, ?, ?, ?, ?, ?)
            """,
            (normalized, INITIAL_DEMO_POINTS, 0.0, INITIAL_DEMO_POINTS, "initial", "initial demo points"),
        )
        conn.commit()
    return normalized


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(value: datetime | None = None) -> str:
    return (value or _utc_now()).astimezone(timezone.utc).isoformat()


def _parse_utc_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def normalize_email(email: str | None) -> str:
    normalized = str(email or "").strip().casefold()
    if not normalized or not EMAIL_PATTERN.fullmatch(normalized):
        raise ValueError("invalid email")
    return normalized


def validate_password(password: str | None, *, minimum_length: int, maximum_length: int) -> str:
    if not isinstance(password, str):
        raise ValueError("invalid password")
    if minimum_length < 1 or maximum_length < minimum_length:
        raise ValueError("invalid password policy")
    # Count Unicode code points consistently before the costly KDF.
    if not minimum_length <= len(password) <= maximum_length:
        raise ValueError("password does not meet length requirements")
    return password


def hash_password(password: str, *, n: int = PASSWORD_SCRYPT_N, r: int = PASSWORD_SCRYPT_R, p: int = PASSWORD_SCRYPT_P) -> str:
    """Return a self-describing scrypt hash; never log or persist the input password."""
    salt = secrets.token_bytes(PASSWORD_SALT_BYTES)
    derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=PASSWORD_HASH_LENGTH)
    salt_text = base64.urlsafe_b64encode(salt).decode("ascii")
    hash_text = base64.urlsafe_b64encode(derived).decode("ascii")
    return f"{PASSWORD_HASH_VERSION}${n}${r}${p}${salt_text}${hash_text}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        version, n_text, r_text, p_text, salt_text, digest_text = encoded.split("$")
        if version != PASSWORD_HASH_VERSION:
            return False
        n, r, p = int(n_text), int(r_text), int(p_text)
        if n < 2**10 or n > 2**18 or n & (n - 1) or not (1 <= r <= 32 and 1 <= p <= 16):
            return False
        salt = base64.urlsafe_b64decode(salt_text.encode("ascii"))
        expected = base64.urlsafe_b64decode(digest_text.encode("ascii"))
        if not salt or len(expected) != PASSWORD_HASH_LENGTH:
            return False
        actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(expected))
        return hmac.compare_digest(actual, expected)
    except (AttributeError, ValueError, TypeError, UnicodeError, MemoryError):
        return False


def _public_account(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    account = dict(row)
    account.pop("password_hash", None)
    return account


def get_user_account_by_id(conn: sqlite3.Connection, user_id: str) -> dict[str, Any] | None:
    return _public_account(conn.execute("select * from user_accounts where id = ?", (user_id,)).fetchone())


def get_user_account_by_email(conn: sqlite3.Connection, email: str) -> dict[str, Any] | None:
    return _public_account(conn.execute("select * from user_accounts where email_normalized = ?", (normalize_email(email),)).fetchone())


def create_user_account(conn: sqlite3.Connection, *, email: str, password: str, participant_id: str, password_min_length: int = 12, password_max_length: int = 256) -> dict[str, Any]:
    email_normalized = normalize_email(email)
    password = validate_password(password, minimum_length=password_min_length, maximum_length=password_max_length)
    participant_id = normalize_demo_user_id(participant_id)
    if not participant_id:
        raise ValueError("participant_id must not be empty")
    timestamp = _utc_iso()
    try:
        conn.execute(
            """insert into user_accounts(id, email_normalized, email_display, password_hash, participant_id, account_status, created_at, updated_at, password_changed_at)
               values (?, ?, ?, ?, ?, 'active', ?, ?, ?)""",
            (str(uuid.uuid4()), email_normalized, str(email).strip(), hash_password(password), participant_id, timestamp, timestamp, timestamp),
        )
    except sqlite3.IntegrityError as exc:
        raise ValueError("account already exists") from exc
    return get_user_account_by_email(conn, email_normalized) or {}


def verify_user_credentials(conn: sqlite3.Connection, *, email: str, password: str) -> dict[str, Any] | None:
    try:
        normalized = normalize_email(email)
    except ValueError:
        # Preserve a similar KDF cost for malformed/non-existent identities.
        verify_password(password if isinstance(password, str) else "", hash_password("credential-padding"))
        return None
    row = conn.execute("select * from user_accounts where email_normalized = ?", (normalized,)).fetchone()
    if row is None:
        verify_password(password if isinstance(password, str) else "", hash_password("credential-padding"))
        return None
    if row["account_status"] != "active" or not verify_password(password if isinstance(password, str) else "", row["password_hash"]):
        return None
    return _public_account(row)


def _session_token_hash(token: str) -> str | None:
    if not isinstance(token, str) or len(token) < 40 or len(token) > 512:
        return None
    return hashlib.sha256(token.encode("ascii")).hexdigest() if token.isascii() else None


def create_user_session(conn: sqlite3.Connection, *, user_id: str, ttl_seconds: int, user_agent_hash: str | None = None) -> tuple[dict[str, Any], str]:
    if not 1 <= ttl_seconds <= 60 * 60 * 24 * 31:
        raise ValueError("invalid session lifetime")
    account = get_user_account_by_id(conn, user_id)
    if account is None or account["account_status"] != "active":
        raise ValueError("account is not active")
    now = _utc_now()
    expires_at = _utc_iso(now + timedelta(seconds=ttl_seconds))
    for _ in range(5):
        token = secrets.token_urlsafe(SESSION_TOKEN_BYTES)
        token_hash = _session_token_hash(token)
        try:
            conn.execute(
                """insert into user_sessions(id, user_id, token_hash, created_at, expires_at, last_seen_at, user_agent_hash)
                   values (?, ?, ?, ?, ?, ?, ?)""",
                (str(uuid.uuid4()), user_id, token_hash, _utc_iso(now), expires_at, _utc_iso(now), user_agent_hash),
            )
            row = conn.execute("select * from user_sessions where token_hash = ?", (token_hash,)).fetchone()
            return dict(row), token
        except sqlite3.IntegrityError:
            continue
    raise RuntimeError("could not create session")


def resolve_user_session(conn: sqlite3.Connection, token: str, *, now: datetime | None = None) -> dict[str, Any] | None:
    outer_transaction = conn.in_transaction
    token_hash = _session_token_hash(token)
    if token_hash is None:
        return None
    row = conn.execute(
        """select s.*, a.email_display, a.participant_id, a.account_status
           from user_sessions s join user_accounts a on a.id = s.user_id where s.token_hash = ?""",
        (token_hash,),
    ).fetchone()
    if row is None or row["revoked_at"] or row["account_status"] != "active":
        return None
    current = now or _utc_now()
    try:
        if _parse_utc_timestamp(row["expires_at"]) <= current:
            return None
    except ValueError:
        return None
    # Avoid a write on every request while retaining an operational last-seen value.
    if current - _parse_utc_timestamp(row["last_seen_at"]) >= timedelta(minutes=5):
        conn.execute("update user_sessions set last_seen_at = ? where id = ?", (_utc_iso(current), row["id"]))
        if not outer_transaction:
            conn.commit()
    return dict(row)


def revoke_user_session(conn: sqlite3.Connection, token: str, *, user_id: str | None = None, reason: str = "logout") -> bool:
    token_hash = _session_token_hash(token)
    if token_hash is None:
        return False
    sql = "update user_sessions set revoked_at = ?, revoke_reason = ? where token_hash = ? and revoked_at is null"
    params: list[Any] = [_utc_iso(), reason, token_hash]
    if user_id is not None:
        sql += " and user_id = ?"
        params.append(user_id)
    return conn.execute(sql, params).rowcount > 0


def revoke_all_user_sessions(conn: sqlite3.Connection, user_id: str, *, reason: str = "account_disabled") -> int:
    return conn.execute(
        "update user_sessions set revoked_at = ?, revoke_reason = ? where user_id = ? and revoked_at is null",
        (_utc_iso(), reason, user_id),
    ).rowcount


def disable_user_account(conn: sqlite3.Connection, user_id: str) -> dict[str, Any] | None:
    account = get_user_account_by_id(conn, user_id)
    if account is None:
        return None
    now = _utc_iso()
    conn.execute("update user_accounts set account_status = 'disabled', updated_at = ? where id = ?", (now, user_id))
    revoke_all_user_sessions(conn, user_id, reason="account_disabled")
    disabled = get_user_account_by_id(conn, user_id)
    if disabled is not None:
        insert_audit_event(
            conn, event_type="account_disabled", user_id=user_id,
            reference_type="participant", reference_id=disabled["participant_id"],
        )
    return disabled


def update_user_last_login(conn: sqlite3.Connection, user_id: str) -> None:
    now = _utc_iso()
    conn.execute("update user_accounts set last_login_at = ?, updated_at = ? where id = ?", (now, now, user_id))


MARKET_FEEDS = ("polymarket", "sample")


@contextmanager
def market_transaction(conn: sqlite3.Connection, *, write: bool):
    """Lock before reading current ownership. Never commit the caller's work."""
    nested = conn.in_transaction
    if nested:
        conn.execute("savepoint market_batch")
    else:
        conn.execute("begin immediate" if write else "begin")
    try:
        yield
        if nested:
            conn.execute("release market_batch")
        else:
            conn.commit()
    except BaseException:
        if nested and conn.in_transaction:
            conn.execute("rollback to market_batch")
            conn.execute("release market_batch")
        elif not nested:
            conn.rollback()
        raise


def validate_market_record(market: dict[str, Any], *, expected_source: str | None = None) -> None:
    if not isinstance(market, dict):
        raise ValueError("invalid market")
    for field in ("market_id", "question", "fetched_at", "data_source_status"):
        if not isinstance(market.get(field), str) or not market[field].strip():
            raise ValueError(f"invalid market {field}")
    key = market["market_id"]
    if key.strip() != key or "\x00" in key:
        raise ValueError("invalid market_id")
    if expected_source is not None and market.get("source") != expected_source:
        raise ValueError("unexpected market source")
    if market.get("source") == "polymarket" and market.get("external_market_id", key) != key:
        raise ValueError("inconsistent external market ID")
    if not isinstance(market.get("outcomes"), list) or not market["outcomes"]:
        raise ValueError("invalid outcomes")
    if not isinstance(market.get("probabilities"), dict) or not market["probabilities"]:
        raise ValueError("invalid probabilities")
    if market.get("source") == "polymarket":
        if datetime.fromisoformat(market["fetched_at"]).tzinfo is None:
            raise ValueError("missing observation timezone")
        if not all(isinstance(market.get(k), bool) for k in ("active", "closed")):
            raise ValueError("invalid market state")
        for label in market["outcomes"]:
            if not isinstance(label, str) or not label.strip():
                raise ValueError("invalid outcome")
            price = market["probabilities"].get(label)
            if type(price) not in (int, float) or not 0 <= price <= 1:
                raise ValueError("invalid outcome price")
    json.dumps(market, allow_nan=False)


def _has_market_history(conn: sqlite3.Connection, key: str) -> bool:
    # Older refreshes could delete a market while leaving its references behind.
    # An import must not silently assign that identity to an unrelated feed.
    return conn.execute("""
        select 1 from market_snapshots where market_id=:key
        union all select 1 from simulated_orders where market_id=:key
        union all select 1 from simulated_positions where market_id=:key
        union all select 1 from demo_settlements where market_id=:key
        union all select 1 from demo_point_ledger where market_id=:key
        union all select 1 from collateral_markets where market_id=:key
        union all select 1 from market_realtime_updates where market_id=:key
        union all select 1 from market_translations where market_id=:key
        limit 1
    """, {"key": key}).fetchone() is not None


def _observation(record: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in record.items() if k not in ("fetched_at", "data_source_status")}


def import_market(conn: sqlite3.Connection, market: dict[str, Any], *, dry_run: bool = False) -> str:
    """Apply one validated record in the caller's batch. The incumbent keeps its ID."""
    if not conn.in_transaction:
        raise RuntimeError("market transaction required")
    key, source = market["market_id"], market.get("source")
    row = conn.execute("select payload, updated_at from markets where market_id=?", (key,)).fetchone()
    if row is None and source in MARKET_FEEDS and _has_market_history(conn, key):
        return "market_id_conflict"
    if row is not None:
        old = json.loads(row[0])
        if (source not in MARKET_FEEDS or old.get("source") != source
                or old.get("market_id") != key
                or old.get("external_market_id", key) != key
                or market.get("external_market_id", key) != key):
            return "market_id_conflict"
        # An earlier HTTP request may finish after a later one. Keep the high-water
        # mark even when two observations had identical price data.
        if source == "polymarket":
            incoming = datetime.fromisoformat(market["fetched_at"])
            try:
                previous = datetime.fromisoformat(row[1])
            except (ValueError, TypeError):
                return "market_id_conflict"
            if previous.tzinfo is None:
                return "market_id_conflict"
            if incoming < previous:
                return "unchanged"

        # A retry can have a new retrieval timestamp without a new observation.
        if _observation(old) == _observation(market):
            if source == "polymarket" and incoming > previous and not dry_run:
                conn.execute("update markets set updated_at=? where market_id=?", (market["fetched_at"], key))
            return "unchanged"

    action = "inserted" if row is None else "updated"
    if dry_run:
        return action
    payload = json.dumps(market, ensure_ascii=False, allow_nan=False)
    if row is None:
        conn.execute("insert into markets(market_id,payload,updated_at) values (?,?,?)",
                     (key, payload, market["fetched_at"]))
    else:
        conn.execute("update markets set payload=?,updated_at=? where market_id=?",
                     (payload, market["fetched_at"], key))
    conn.execute("insert into market_snapshots(market_id,payload,fetched_at) values (?,?,?)",
                 (key, payload, market["fetched_at"]))
    return action


def store_markets(conn: sqlite3.Connection, markets: list[dict[str, Any]], *,
                  expected_source: str | None = None, seed_only: bool = False) -> list[str]:
    """Keep absent markets and references. Return IDs rejected due to ownership conflicts."""
    unique = {}
    for market in markets:
        validate_market_record(market, expected_source=expected_source)
        key = market["market_id"]
        if key in unique and unique[key] != market:
            raise ValueError("conflicting duplicate market_id")
        unique[key] = market
    if not unique:
        return []
    with market_transaction(conn, write=True):
        if seed_only and conn.execute("select 1 from markets limit 1").fetchone():
            return []
        conflicts = []
        accepted = []
        for key, market in unique.items():
            if import_market(conn, market) == "market_id_conflict":
                conflicts.append(key)
            else:
                accepted.append(market)
        if accepted:
            first = accepted[0]
            conn.execute("insert into fetch_runs(fetched_at,status,market_count) values (?,?,?)",
                         (first["fetched_at"], first["data_source_status"], len(accepted)))
        return conflicts


def record_market_sync_run(conn: sqlite3.Connection, summary: dict[str, Any], *, commit: bool = True) -> None:
    """Persist safe, aggregate state for a one-shot external market sync."""
    conn.execute(
        """insert into market_sync_runs(
            provider, attempted_at, successful_at, status, error_code,
            requested, received, valid, inserted, updated, unchanged, skipped,
            failed, error_counts_json
        ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            str(summary["provider"]),
            str(summary["retrieved_at"]),
            summary.get("last_sync_success_at"),
            str(summary["status"]),
            summary.get("error_code"),
            int(summary["requested"]),
            int(summary["received"]),
            int(summary["valid"]),
            int(summary["inserted"]),
            int(summary["updated"]),
            int(summary["unchanged"]),
            int(summary["skipped"]),
            int(summary["failed"]),
            json.dumps(summary["error_counts"], ensure_ascii=False, sort_keys=True),
        ),
    )
    if commit:
        conn.commit()


def get_latest_market_sync_run(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute("select * from market_sync_runs order by id desc limit 1").fetchone()
    if row is None:
        return None
    result = dict(row)
    try:
        result["error_counts"] = json.loads(result.pop("error_counts_json"))
    except (TypeError, ValueError, json.JSONDecodeError):
        result["error_counts"] = {}
    return result


def get_last_successful_market_sync_run(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        "select * from market_sync_runs where successful_at is not null order by id desc limit 1"
    ).fetchone()
    if row is None:
        return None
    result = dict(row)
    try:
        result["error_counts"] = json.loads(result.pop("error_counts_json"))
    except (TypeError, ValueError, json.JSONDecodeError):
        result["error_counts"] = {}
    return result


def replace_markets(conn: sqlite3.Connection, markets: list[dict[str, Any]], *,
                    expected_source: str | None = None, seed_only: bool = False) -> list[str]:
    """Replace matching feed records only. A limited feed is never a deletion list."""
    if any(not isinstance(m, dict) or m.get("source") not in MARKET_FEEDS for m in markets):
        raise ValueError("unexpected market source")
    return store_markets(conn, markets, expected_source=expected_source, seed_only=seed_only)


def list_markets(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("select payload from markets order by json_extract(payload, '$.volume_24hr') desc").fetchall()
    return [json.loads(row["payload"]) for row in rows]


def list_markets_for_translation(conn: sqlite3.Connection, limit: int, market_id: str | None = None) -> list[dict[str, Any]]:
    if market_id:
        market = get_market(conn, market_id)
        return [market] if market else []
    rows = conn.execute(
        "select payload from markets order by updated_at desc, market_id asc limit ?",
        (max(1, min(int(limit), 50)),),
    ).fetchall()
    return [json.loads(row["payload"]) for row in rows]


CATALOG_SORT_SQL = {
    "volume_24h": "cast(coalesce(json_extract(payload, '$.volume_24hr'), 0) as real)",
    "liquidity": "cast(coalesce(json_extract(payload, '$.liquidity'), 0) as real)",
    "end_date": "coalesce(datetime(json_extract(payload, '$.end_date')), '')",
    "probability": "cast(coalesce((select value from json_each(markets.payload, '$.probabilities') where key = json_extract(markets.payload, '$.outcomes[0]') limit 1), 0) as real)",
    "updated": "updated_at",
}


def _catalog_like_query(query: str) -> str:
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped.lower()}%"


def list_market_catalog(
    conn: sqlite3.Connection,
    query: str,
    status: str,
    sort: str,
    order: str,
    limit: int,
    offset: int,
) -> dict[str, Any]:
    """Return one user-facing market catalog page with SQL-side filtering and paging."""
    normalized_status = status if status in {"active", "closed", "all"} else "active"
    sort_sql = CATALOG_SORT_SQL.get(sort, CATALOG_SORT_SQL["volume_24h"])
    order_sql = "asc" if order == "asc" else "desc"
    limit = max(1, min(int(limit), 50))
    offset = max(0, int(offset))

    active_sql = """
        coalesce(json_extract(payload, '$.active'), 0) = 1
        and coalesce(json_extract(payload, '$.closed'), 0) = 0
        and (json_extract(payload, '$.end_date') is null
             or datetime(json_extract(payload, '$.end_date')) > datetime('now'))
    """
    closed_sql = f"not ({active_sql})"
    where: list[str] = []
    params: list[Any] = []
    if normalized_status == "active":
        where.append(active_sql)
    elif normalized_status == "closed":
        where.append(closed_sql)
    if query:
        where.append(
            "("
            "lower(coalesce(json_extract(payload, '$.title'), '')) like ? escape '\\' "
            "or lower(coalesce(json_extract(payload, '$.question'), '')) like ? escape '\\' "
            "or lower(coalesce(json_extract(payload, '$.slug'), '')) like ? escape '\\'"
            ")"
        )
        like_query = _catalog_like_query(query)
        params.extend([like_query, like_query, like_query])

    where_sql = f" where {' and '.join(where)}" if where else ""
    with market_transaction(conn, write=False):
        total_count = int(conn.execute(f"select count(*) as count from markets{where_sql}", params).fetchone()["count"])
        rows = conn.execute(
            f"select payload from markets{where_sql} order by {sort_sql} {order_sql}, market_id asc limit ? offset ?",
            [*params, limit, offset],
        ).fetchall()
    return {
        "markets": [json.loads(row["payload"]) for row in rows],
        "total_count": total_count,
        "total_pages": math.ceil(total_count / limit) if total_count else 0,
    }


def get_last_fetch_run(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute("select * from fetch_runs order by id desc limit 1").fetchone()
    return dict(row) if row else None


def get_market(conn: sqlite3.Connection, market_id: str) -> dict[str, Any] | None:
    row = conn.execute("select payload from markets where market_id = ?", (market_id,)).fetchone()
    return json.loads(row["payload"]) if row else None


def list_markets_by_ids(conn: sqlite3.Connection, market_ids: list[str]) -> list[dict[str, Any]]:
    if not market_ids:
        return []
    placeholders = ", ".join("?" for _ in market_ids)
    rows = conn.execute(
        f"select market_id, payload from markets where market_id in ({placeholders})",
        market_ids,
    ).fetchall()
    by_id = {str(row["market_id"]): json.loads(row["payload"]) for row in rows}
    return [by_id[market_id] for market_id in market_ids if market_id in by_id]


def list_snapshots(conn: sqlite3.Connection, market_id: str, limit: int = 20) -> list[dict[str, Any]]:
    rows = conn.execute(
        "select payload, fetched_at from market_snapshots where market_id = ? order by id desc limit ?",
        (market_id, limit),
    ).fetchall()
    return [{"fetched_at": row["fetched_at"], "market": json.loads(row["payload"])} for row in rows]


def insert_realtime_update(conn: sqlite3.Connection, update: dict[str, Any]) -> dict[str, Any]:
    cursor = conn.execute(
        """
        insert into market_realtime_updates(
            market_id, asset_id, event_type, best_bid, best_ask, last_trade_price, price,
            size, side, spread, winning_outcome, winning_asset_id, raw_event_json, event_timestamp
        ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            update.get("market_id"),
            update.get("asset_id"),
            update["event_type"],
            update.get("best_bid"),
            update.get("best_ask"),
            update.get("last_trade_price"),
            update.get("price"),
            update.get("size"),
            update.get("side"),
            update.get("spread"),
            update.get("winning_outcome"),
            update.get("winning_asset_id"),
            update["raw_event_json"],
            update.get("event_timestamp"),
        ),
    )
    row = conn.execute("select * from market_realtime_updates where id = ?", (cursor.lastrowid,)).fetchone()
    return dict(row)


def get_latest_realtime_update(conn: sqlite3.Connection, market_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        select * from market_realtime_updates
        where market_id = ?
        order by datetime(coalesce(event_timestamp, received_at)) desc, id desc
        limit 1
        """,
        (market_id,),
    ).fetchone()
    return dict(row) if row else None


def list_latest_realtime_updates(conn: sqlite3.Connection, market_ids: list[str]) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for market_id in market_ids:
        update = get_latest_realtime_update(conn, market_id)
        if update:
            latest[market_id] = update
    return latest


def latest_realtime_status(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute(
        """
        select max(coalesce(event_timestamp, received_at)) as latest_update_at,
               count(*) as update_count,
               count(distinct market_id) as market_update_count
        from market_realtime_updates
        """
    ).fetchone()
    return {
        "latest_update_at": row["latest_update_at"] if row else None,
        "update_count": int(row["update_count"] or 0) if row else 0,
        "market_update_count": int(row["market_update_count"] or 0) if row else 0,
    }


def list_resolution_candidate_updates(
    conn: sqlite3.Connection,
    market_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    sql = """
        select * from market_realtime_updates
        where event_type = 'market_resolved'
          and (winning_outcome is not null or winning_asset_id is not null)
    """
    params: list[Any] = []
    if market_id is not None:
        sql += " and market_id = ?"
        params.append(market_id)
    sql += " order by datetime(coalesce(event_timestamp, received_at)) desc, id desc limit ?"
    params.append(limit)
    rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def get_latest_resolution_candidate(conn: sqlite3.Connection, market_id: str) -> dict[str, Any] | None:
    candidates = list_resolution_candidate_updates(conn, market_id=market_id, limit=1)
    return candidates[0] if candidates else None


def count_resolution_candidates(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        """
        select count(*) as count from market_realtime_updates
        where event_type = 'market_resolved'
          and (winning_outcome is not null or winning_asset_id is not null)
        """
    ).fetchone()
    return int(row["count"] or 0)


def list_markets_with_resolution_candidates(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        """
        select distinct market_id from market_realtime_updates
        where event_type = 'market_resolved'
          and market_id is not null
          and (winning_outcome is not null or winning_asset_id is not null)
        order by market_id
        """
    ).fetchall()
    return [str(row["market_id"]) for row in rows]


def get_balance(conn: sqlite3.Connection, user_id: str = DEMO_USER_ID) -> float:
    row = conn.execute("select balance from demo_users where user_id = ?", (user_id,)).fetchone()
    if row is None:
        raise ValueError("demo user missing")
    return float(row["balance"])


def insert_ledger_entry(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    amount: float,
    balance_after: float,
    entry_type: str,
    note: str,
    market_id: str | None = None,
    balance_before: float | None = None,
    reference_type: str | None = None,
    reference_id: str | int | None = None,
    idempotency_key: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    cursor = conn.execute(
        """
        insert into demo_point_ledger(
            user_id, market_id, amount, balance_before, balance_after, entry_type, note,
            reference_type, reference_id, idempotency_key, request_id
        ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            user_id,
            market_id,
            float(amount),
            balance_before,
            float(balance_after),
            entry_type,
            note,
            reference_type,
            str(reference_id) if reference_id is not None else None,
            idempotency_key,
            request_id,
        ),
    )
    row = conn.execute("select * from demo_point_ledger where id = ?", (cursor.lastrowid,)).fetchone()
    return dict(row)


def get_ledger_entry(conn: sqlite3.Connection, ledger_entry_id: int) -> dict[str, Any] | None:
    row = conn.execute("select * from demo_point_ledger where id = ?", (ledger_entry_id,)).fetchone()
    return dict(row) if row else None


def find_ledger_by_idempotency_key(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    entry_type: str,
    idempotency_key: str,
) -> dict[str, Any] | None:
    row = conn.execute(
        """
        select * from demo_point_ledger
        where user_id = ? and entry_type = ? and idempotency_key = ?
        order by id desc limit 1
        """,
        (user_id, entry_type, idempotency_key),
    ).fetchone()
    return dict(row) if row else None


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _latest_audit_event_hash(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        """
        select event_hash from demo_audit_events
        where event_hash is not null and event_hash != ''
        order by id desc limit 1
        """
    ).fetchone()
    return str(row["event_hash"]) if row else ""


def _audit_integrity_payload(
    *,
    event_type: str,
    user_id: str | None,
    route: str | None,
    request_id: str | None,
    reference_type: str | None,
    reference_id: str | None,
    before_json: str | None,
    after_json: str | None,
    note: str | None,
    created_at: str,
) -> dict[str, Any]:
    return {
        "after_json": after_json,
        "before_json": before_json,
        "created_at": created_at,
        "event_type": event_type,
        "note": note,
        "reference_id": reference_id,
        "reference_type": reference_type,
        "request_id": request_id,
        "route": route,
        "user_id": user_id,
    }


def _audit_event_hash(previous_event_hash: str, integrity_payload_json: str) -> str:
    return hashlib.sha256((previous_event_hash + integrity_payload_json).encode("utf-8")).hexdigest()


def insert_audit_event(
    conn: sqlite3.Connection,
    *,
    event_type: str,
    user_id: str | None = None,
    route: str | None = None,
    request_id: str | None = None,
    reference_type: str | None = None,
    reference_id: str | int | None = None,
    before: Any = None,
    after: Any = None,
    note: str | None = None,
) -> dict[str, Any]:
    reference_id_text = str(reference_id) if reference_id is not None else None
    before_json = json.dumps(before, ensure_ascii=False) if before is not None else None
    after_json = json.dumps(after, ensure_ascii=False) if after is not None else None
    created_at = datetime.now(timezone.utc).isoformat()
    previous_event_hash = _latest_audit_event_hash(conn)
    integrity_payload_json = _canonical_json(
        _audit_integrity_payload(
            event_type=event_type,
            user_id=user_id,
            route=route,
            request_id=request_id,
            reference_type=reference_type,
            reference_id=reference_id_text,
            before_json=before_json,
            after_json=after_json,
            note=note,
            created_at=created_at,
        )
    )
    event_hash = _audit_event_hash(previous_event_hash, integrity_payload_json)
    cursor = conn.execute(
        """
        insert into demo_audit_events(
            event_type, user_id, route, request_id, reference_type, reference_id,
            before_json, after_json, note, previous_event_hash, event_hash,
            integrity_payload_json, created_at
        ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event_type,
            user_id,
            route,
            request_id,
            reference_type,
            reference_id_text,
            before_json,
            after_json,
            note,
            previous_event_hash,
            event_hash,
            integrity_payload_json,
            created_at,
        ),
    )
    row = conn.execute("select * from demo_audit_events where id = ?", (cursor.lastrowid,)).fetchone()
    return dict(row)


def verify_audit_chain(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute("select * from demo_audit_events order by id asc").fetchall()
    checked_count = len(rows)
    verified_count = 0
    missing_hash_count = 0
    broken_count = 0
    first_broken_event_id: int | None = None
    expected_previous_hash = ""

    for row in rows:
        event_hash = row["event_hash"]
        previous_event_hash = row["previous_event_hash"]
        integrity_payload_json = row["integrity_payload_json"]
        if not event_hash or not integrity_payload_json:
            missing_hash_count += 1
            continue

        reference_id = str(row["reference_id"]) if row["reference_id"] is not None else None
        expected_payload_json = _canonical_json(
            _audit_integrity_payload(
                event_type=row["event_type"],
                user_id=row["user_id"],
                route=row["route"],
                request_id=row["request_id"],
                reference_type=row["reference_type"],
                reference_id=reference_id,
                before_json=row["before_json"],
                after_json=row["after_json"],
                note=row["note"],
                created_at=row["created_at"],
            )
        )
        expected_event_hash = _audit_event_hash(previous_event_hash or "", integrity_payload_json)
        valid = (
            integrity_payload_json == expected_payload_json
            and (previous_event_hash or "") == expected_previous_hash
            and event_hash == expected_event_hash
        )
        if valid:
            verified_count += 1
            expected_previous_hash = event_hash
            continue
        broken_count += 1
        if first_broken_event_id is None:
            first_broken_event_id = int(row["id"])

    if checked_count == 0:
        integrity_status = "empty"
    elif broken_count:
        integrity_status = "broken"
    elif missing_hash_count:
        integrity_status = "partial_legacy_rows"
    else:
        integrity_status = "verified"
    return {
        "checked_count": checked_count,
        "verified_count": verified_count,
        "missing_hash_count": missing_hash_count,
        "broken_count": broken_count,
        "first_broken_event_id": first_broken_event_id,
        "integrity_status": integrity_status,
    }


def list_audit_events(conn: sqlite3.Connection, limit: int = 100) -> list[dict[str, Any]]:
    rows = conn.execute(
        "select * from demo_audit_events order by id desc limit ?",
        (limit,),
    ).fetchall()
    return [dict(row) for row in rows]


def list_admin_audit_events(
    conn: sqlite3.Connection,
    *,
    user_id: str | None = None,
    event_type: str | None = None,
    reference_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    sql = "select * from demo_audit_events where 1 = 1"
    params: list[Any] = []
    if user_id:
        sql += " and user_id = ?"
        params.append(user_id)
    if event_type:
        sql += " and event_type = ?"
        params.append(event_type)
    if reference_id:
        sql += " and reference_id = ?"
        params.append(reference_id)
    if date_from:
        sql += " and created_at >= ?"
        params.append(date_from)
    if date_to:
        sql += " and created_at <= ?"
        params.append(date_to)
    sql += " order by id desc limit ? offset ?"
    params.extend([limit, offset])
    rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def list_admin_ledger_entries(
    conn: sqlite3.Connection,
    *,
    user_id: str | None = None,
    market_id: str | None = None,
    reference_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    sql = "select * from demo_point_ledger where 1 = 1"
    params: list[Any] = []
    if user_id:
        sql += " and user_id = ?"
        params.append(user_id)
    if market_id:
        sql += " and market_id = ?"
        params.append(market_id)
    if reference_id:
        sql += " and reference_id = ?"
        params.append(reference_id)
    if date_from:
        sql += " and created_at >= ?"
        params.append(date_from)
    if date_to:
        sql += " and created_at <= ?"
        params.append(date_to)
    sql += " order by id desc limit ? offset ?"
    params.extend([limit, offset])
    rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def list_admin_settlements(
    conn: sqlite3.Connection,
    *,
    user_id: str | None = None,
    market_id: str | None = None,
    position_id: str | None = None,
    settled: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    sql = "select * from demo_settlements where 1 = 1"
    params: list[Any] = []
    if user_id:
        sql += " and user_id = ?"
        params.append(user_id)
    if market_id:
        sql += " and market_id = ?"
        params.append(market_id)
    if position_id:
        sql += " and position_id = ?"
        params.append(position_id)
    if settled == "settled":
        sql += " and status in ('settled_win', 'settled_loss')"
    elif settled == "unsettled":
        sql += " and status not in ('settled_win', 'settled_loss')"
    if date_from:
        sql += " and created_at >= ?"
        params.append(date_from)
    if date_to:
        sql += " and created_at <= ?"
        params.append(date_to)
    sql += " order by id desc limit ? offset ?"
    params.extend([limit, offset])
    rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def list_demo_user_overview(conn: sqlite3.Connection, limit: int = 100) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        select
            user_id,
            balance,
            (select count(*) from simulated_positions where simulated_positions.user_id = demo_users.user_id) as position_count,
            (select count(*) from demo_point_ledger where demo_point_ledger.user_id = demo_users.user_id) as history_count,
            (select count(*) from demo_settlements where demo_settlements.user_id = demo_users.user_id) as result_count
        from demo_users
        order by user_id
        limit ?
        """,
        (limit,),
    ).fetchall()
    return [dict(row) for row in rows]


def ledger_summary(conn: sqlite3.Connection, user_id: str = DEMO_USER_ID) -> dict[str, Any]:
    rows = list_ledger(conn, user_id)
    return {
        "total_added": round(sum(float(row["amount"]) for row in rows if row["entry_type"] == "demo_point_add"), 2),
        "total_used_for_demo_participation": round(
            abs(sum(float(row["amount"]) for row in rows if row["entry_type"] == "prediction")),
            2,
        ),
        "total_settled": round(
            sum(float(row["amount"]) for row in rows if row["entry_type"] in {"settlement_win", "settlement_loss"}),
            2,
        ),
        "total_adjusted": round(sum(float(row["amount"]) for row in rows if row["entry_type"] == "demo_balance_reset"), 2),
        "ledger_count": len(rows),
    }


def list_positions(conn: sqlite3.Connection, user_id: str = DEMO_USER_ID) -> list[dict[str, Any]]:
    rows = conn.execute(
        "select * from simulated_positions where user_id = ? order by id desc",
        (user_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def get_position_by_id(conn: sqlite3.Connection, position_id: int) -> dict[str, Any] | None:
    row = conn.execute("select * from simulated_positions where id = ?", (position_id,)).fetchone()
    return dict(row) if row else None


def get_position_by_idempotency_key(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    idempotency_key: str,
) -> dict[str, Any] | None:
    row = conn.execute(
        """
        select * from simulated_positions
        where user_id = ? and idempotency_key = ?
        order by id desc limit 1
        """,
        (user_id, idempotency_key),
    ).fetchone()
    return dict(row) if row else None


def get_settlement_by_position_id(conn: sqlite3.Connection, position_id: int) -> dict[str, Any] | None:
    row = conn.execute("select * from demo_settlements where position_id = ? order by id desc limit 1", (position_id,)).fetchone()
    return dict(row) if row else None


def get_demo_settlement(conn: sqlite3.Connection, settlement_id: int) -> dict[str, Any] | None:
    row = conn.execute("select * from demo_settlements where id = ?", (settlement_id,)).fetchone()
    return dict(row) if row else None


def create_pending_settlement_for_position(conn: sqlite3.Connection, position: dict[str, Any]) -> dict[str, Any]:
    existing = get_settlement_by_position_id(conn, int(position["id"]))
    if existing:
        return existing
    cursor = conn.execute(
        """
        insert into demo_settlements(
            user_id, market_id, position_id, outcome, stake, probability, estimated_return,
            status, winning_outcome, payout, settlement_source, settlement_note, settled_at
        ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            position["user_id"],
            position["market_id"],
            int(position["id"]),
            position["outcome"],
            float(position["stake"]),
            float(position["probability"]),
            float(position["estimated_return"]),
            "pending",
            None,
            0.0,
            "local_demo",
            "明確な結果をまだ確認できていません。",
            None,
        ),
    )
    row = conn.execute("select * from demo_settlements where id = ?", (cursor.lastrowid,)).fetchone()
    return dict(row)


def ensure_pending_settlements(conn: sqlite3.Connection, user_id: str = DEMO_USER_ID) -> None:
    for position in list_positions(conn, user_id):
        create_pending_settlement_for_position(conn, position)
    conn.commit()


def list_demo_results(conn: sqlite3.Connection, user_id: str = DEMO_USER_ID) -> list[dict[str, Any]]:
    ensure_pending_settlements(conn, user_id)
    rows = conn.execute(
        "select * from demo_settlements where user_id = ? order by id desc",
        (user_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def list_pending_settlements(conn: sqlite3.Connection, user_id: str = DEMO_USER_ID) -> list[dict[str, Any]]:
    ensure_pending_settlements(conn, user_id)
    rows = conn.execute(
        """
        select * from demo_settlements
        where user_id = ? and status in ('pending', 'settlement_pending', 'settlement_unknown')
        order by id asc
        """,
        (user_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def update_demo_settlement(
    conn: sqlite3.Connection,
    settlement_id: int,
    *,
    status: str,
    winning_outcome: str | None,
    payout: float,
    settlement_source: str | None,
    settlement_note: str | None,
    settled_at: str | None,
) -> dict[str, Any]:
    conn.execute(
        """
        update demo_settlements
        set status = ?,
            winning_outcome = ?,
            payout = ?,
            settlement_source = ?,
            settlement_note = ?,
            settled_at = ?
        where id = ?
        """,
        (status, winning_outcome, float(payout), settlement_source, settlement_note, settled_at, settlement_id),
    )
    updated = get_demo_settlement(conn, settlement_id)
    if updated is None:
        raise ValueError("demo settlement missing")
    return updated


def settlement_ledger_entry_exists(conn: sqlite3.Connection, settlement_id: int) -> bool:
    marker = f"settlement_id={settlement_id}"
    row = conn.execute(
        "select id from demo_point_ledger where note like ? limit 1",
        (f"%{marker}%",),
    ).fetchone()
    return row is not None


def insert_settlement_evidence(
    conn: sqlite3.Connection,
    *,
    market_id: str,
    settlement_id: int | None,
    evidence: dict[str, Any],
    evidence_hash: str,
    validation: dict[str, Any],
) -> dict[str, Any]:
    """Append a canonical, credential-free evidence record without committing."""
    normalized_json = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    failure_json = json.dumps(validation["failure_codes"], ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    timestamp = datetime.now(timezone.utc).isoformat()
    cursor = conn.execute(
        """
        insert into settlement_evidence(
            market_id, settlement_id, source_type, fetched_at, upstream_updated_at,
            evidence_hash, normalized_evidence_json, resolution_status, winning_outcome,
            winning_token_id, validation_status, validation_failure_codes_json, created_at
        ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            market_id, settlement_id, str(evidence.get("source_type") or "unknown"), evidence.get("fetched_at"),
            evidence.get("upstream_updated_at"), evidence_hash, normalized_json, validation["status"],
            validation.get("winning_outcome"), validation.get("winning_token_id"), validation["status"], failure_json, timestamp,
        ),
    )
    return dict(conn.execute("select * from settlement_evidence where id = ?", (cursor.lastrowid,)).fetchone())


def list_settlement_evidence(conn: sqlite3.Connection, market_id: str) -> list[dict[str, Any]]:
    rows = conn.execute("select * from settlement_evidence where market_id = ? order by id asc", (market_id,)).fetchall()
    return [dict(row) for row in rows]


def list_orders(conn: sqlite3.Connection, user_id: str = DEMO_USER_ID) -> list[dict[str, Any]]:
    rows = conn.execute("select * from simulated_orders where user_id = ? order by id desc", (user_id,)).fetchall()
    return [dict(row) for row in rows]


def list_ledger(conn: sqlite3.Connection, user_id: str = DEMO_USER_ID) -> list[dict[str, Any]]:
    rows = conn.execute("select * from demo_point_ledger where user_id = ? order by id desc", (user_id,)).fetchall()
    return [dict(row) for row in rows]
