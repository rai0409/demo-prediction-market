"""Tests for the isolated version-three schema definition."""
import sqlite3

import pytest

from app.v2_clob_migration import IsolatedMigrationFixture, migrate_fixture
from app.v2_clob_schema import validate_v2_schema
from app.v2_three_mode_schema import INDEXES, TABLES, validate_v3_schema


@pytest.fixture
def schema():
    with IsolatedMigrationFixture() as fixture:
        migrate_fixture(fixture)
        conn = fixture.conn
        conn.execute('PRAGMA foreign_keys=OFF')
        for table in ('order_collateral_events', 'v2_fills', 'v2_trade_ledger_entries', 'v2_trades'):
            conn.execute('DROP TABLE ' + table)
        for table in ('v2_trades', 'v2_fills', 'v2_trade_ledger_entries', 'order_collateral_events'):
            conn.execute(TABLES[table])
        for name in ('idx_order_collateral_event_reservation', 'idx_order_collateral_event_account',
                     'idx_v2_event_order', 'idx_v2_fills_order', 'idx_v2_trades_market',
                     'idx_v2_trade_ledger_account'):
            conn.execute(INDEXES[name])
        from app.v2_three_mode_schema import TRIGGERS
        for name in ('v2_legacy_event_guard', 'v2_event_immutable',
                     'v3_trade_ledger_no_update', 'v3_trade_ledger_no_delete', 'v3_trade_ledger_no_replace'):
            conn.execute(TRIGGERS[name])
        conn.execute('PRAGMA user_version=3')
        conn.commit()
        conn.execute('PRAGMA foreign_keys=ON')
        yield conn


def test_v3_is_distinct_and_validated(schema):
    validate_v3_schema(schema)
    with pytest.raises(ValueError, match='schema_version_mismatch'):
        validate_v2_schema(schema)
    schema.execute('PRAGMA user_version=4')
    with pytest.raises(ValueError, match='schema_version_mismatch'):
        validate_v3_schema(schema)


def test_v3_rejects_changed_fill_constraint(schema):
    schema.execute('DROP TABLE v2_fills')
    schema.execute(TABLES['v2_fills'].replace('UNIQUE(trade_id,order_id)', 'UNIQUE(trade_id,side)'))
    schema.execute(INDEXES['idx_v2_fills_order'])
    with pytest.raises(ValueError, match='schema_invalid_table:v2_fills'):
        validate_v3_schema(schema)


def test_complementary_fills_and_per_order_uniqueness(schema):
    # Schema-only fixture: parent identity/financial reconciliation belongs to
    # the transaction verifier, so isolate the fill constraints here.
    schema.execute('PRAGMA foreign_keys=OFF')
    fill = ('INSERT INTO v2_fills(trade_id,order_id,side,outcome,quantity,price_micro,created_at_us) '
            'VALUES (?,?,?,?,?,?,?)')
    schema.execute(fill, (1, 1, 'BUY', 'YES', 1, 9999, 1))
    schema.execute(fill, (1, 2, 'BUY', 'NO', 1, 1, 1))
    schema.execute(fill, (2, 3, 'SELL', 'YES', 1, 5000, 1))
    schema.execute(fill, (2, 4, 'SELL', 'NO', 1, 5000, 1))
    with pytest.raises(sqlite3.IntegrityError):
        schema.execute(fill, (1, 1, 'BUY', 'YES', 1, 9999, 1))
    with pytest.raises(sqlite3.IntegrityError):
        schema.execute(fill, (1, 3, 'BUY', 'NO', 1, 0, 1))
    schema.rollback()


def _seed_orders(conn, side1, side2, outcome1, outcome2):
    conn.execute("insert into collateral_markets(market_id,engine_key,status,point_scale,created_at,updated_at) values ('m','collateralized_clob_v2','open',10000,'x','x')")
    for number, side, outcome in ((1, side1, outcome1), (2, side2, outcome2)):
        account = f'a{number}'
        conn.execute("insert into point_accounts(account_id,engine_key,owner_type,owner_id,created_at,updated_at) values (?,'collateralized_clob_v2','participant',?,'x','x')", (account, account))
        limit = 6000 if side == 'BUY' else 4000
        asset, amount = ('point', limit) if side == 'BUY' else ('share', 1)
        conn.execute("""insert into order_collateral_reservations
            (id,engine_key,account_id,participant_id,market_id,side,outcome,quantity,limit_price_micro,collateral_type,collateral_amount,status,created_at,updated_at,contract_version,remaining_collateral,consumed_collateral,released_collateral)
            values (?,'collateralized_clob_v2',?,?,'m',?,?,1,?,?,?,'reserved','x','x',2,?,0,0)""",
            (number, account, account, side, outcome, limit, asset, amount, amount))
        conn.execute("""insert into v2_orders(id,reservation_id,engine_key,account_id,participant_id,market_id,side,outcome,quantity,filled_quantity,unfilled_quantity,fill_count,limit_price_micro,status,priority_seq,created_at_us,updated_at_us,version)
            values (?,?,'collateralized_clob_v2',?,?,'m',?,?,1,0,1,0,?,'OPEN',?,1,1,0)""",
            (number, number, account, account, side, outcome, limit, number))


@pytest.mark.parametrize('mode,sides,outcomes,prices', [
    ('NORMAL', ('BUY', 'SELL'), ('YES', 'YES'), (6000, 6000)),
    ('NORMAL', ('SELL', 'BUY'), ('NO', 'NO'), (4000, 4000)),
    ('MINT', ('BUY', 'BUY'), ('YES', 'NO'), (6000, 4000)),
    ('MERGE', ('SELL', 'SELL'), ('YES', 'NO'), (4000, 6000)),
])
def test_trade_modes_with_foreign_keys(schema, mode, sides, outcomes, prices):
    _seed_orders(schema, *sides, *outcomes)
    assert schema.execute('pragma foreign_keys').fetchone()[0] == 1
    schema.execute("insert into v2_trades values (1,'collateralized_clob_v2','m',?,1,2,1,'v2:2:1',1,2)", (mode,))
    for number in (1, 2):
        schema.execute('insert into v2_fills values (?,?,?,?,?,?,?,?)',
                       (number, 1, number, sides[number-1], outcomes[number-1], 1, prices[number-1], 2))
    assert schema.execute('pragma foreign_key_check').fetchall() == []
    validate_v3_schema(schema)


def test_maker_taker_must_differ(schema):
    _seed_orders(schema, 'BUY', 'SELL', 'YES', 'YES')
    with pytest.raises(sqlite3.IntegrityError):
        schema.execute("insert into v2_trades values (1,'collateralized_clob_v2','m','NORMAL',1,1,1,'v2:1:1',1,2)")


@pytest.mark.parametrize('column,value', [('side', 'INVALID'), ('outcome', 'INVALID'),
    ('quantity', 0), ('quantity', 1000001), ('quantity', 1.5),
    ('price_micro', 0), ('price_micro', 10001), ('price_micro', 1.5), ('price_micro', None)])
def test_bad_fill_values_rejected(schema, column, value):
    schema.execute('PRAGMA foreign_keys=OFF')
    values = dict(trade_id=1, order_id=1, side='BUY', outcome='YES', quantity=1, price_micro=5000, created_at_us=1)
    values[column] = value
    with pytest.raises(sqlite3.IntegrityError):
        schema.execute('insert into v2_fills (' + ','.join(values) + ') values (' + ','.join('?' for _ in values) + ')', tuple(values.values()))


@pytest.mark.parametrize('role,asset,bucket,delta,outcome', [
    ('BUY_LOCKED','point','locked',-1,'YES'), ('BUY_REFUND','point','available',0,'YES'),
    ('SELL_PROCEEDS','point','available',1,'YES'), ('SELL_SHARES','share','locked',-1,'YES'),
    ('BUY_SHARES','share','available',1,'YES'), ('YES_BUY_LOCKED','point','locked',-1,'YES'),
    ('YES_BUY_REFUND','point','available',0,'YES'), ('NO_BUY_LOCKED','point','locked',-1,'NO'),
    ('NO_BUY_REFUND','point','available',0,'NO'), ('YES_BUY_SHARES','share','available',1,'YES'),
    ('NO_BUY_SHARES','share','available',1,'NO'), ('YES_SELL_SHARES','share','locked',-1,'YES'),
    ('NO_SELL_SHARES','share','locked',-1,'NO'), ('YES_SELL_PROCEEDS','point','available',1,'YES'),
    ('NO_SELL_PROCEEDS','point','available',1,'NO'), ('MARKET_RESERVE','point','reserve',1,None),
    ('MARKET_RESERVE','point','reserve',-1,None),
])
def test_ledger_role_shapes(schema, role, asset, bucket, delta, outcome):
    schema.execute('PRAGMA foreign_keys=OFF')
    before = 1 if delta < 0 else 0
    account = None if role == 'MARKET_RESERVE' else 'a'
    schema.execute('insert into v2_trade_ledger_entries values (1,1,?,?,?,?,?,?,?,?,?,?)',
                   (account, 'm', outcome, role, asset, bucket, delta, before, before + delta, 1))
    with pytest.raises(sqlite3.IntegrityError, match='trade ledger immutable'):
        schema.execute('delete from v2_trade_ledger_entries')
    with pytest.raises(sqlite3.IntegrityError, match='trade ledger immutable'):
        schema.execute('insert or replace into v2_trade_ledger_entries values (1,1,?,?,?,?,?,?,?,?,?,?)',
                       (account, 'm', outcome, role, asset, bucket, delta, before, before + delta, 1))


def test_ledger_overflow_and_invalid_role_rejected(schema):
    schema.execute('PRAGMA foreign_keys=OFF')
    sql = 'insert into v2_trade_ledger_entries values (1,1,?,?,?,?,?,?,?,?,?,?)'
    for row in [('a','m','YES','BUY_REFUND','point','available',1,9223372036854775807,0,1),
                ('a','m','YES','YES_BUY_SHARES','point','available',1,0,1,1),
                ('a','m','NO','YES_BUY_SHARES','share','available',1,0,1,1)]:
        with pytest.raises(sqlite3.IntegrityError):
            schema.execute(sql, row)


@pytest.mark.parametrize('mutation', ['table', 'column', 'fk', 'check', 'unique', 'index', 'trigger', 'extra_index', 'extra_trigger'])
def test_modified_schema_rejected(schema, mutation):
    schema.execute('PRAGMA foreign_keys=OFF')
    if mutation in ('table', 'column', 'fk', 'check', 'unique'):
        schema.execute('DROP TABLE v2_fills')
        if mutation != 'table':
            sql = TABLES['v2_fills']
            substitutions = {'column': ('outcome TEXT NOT NULL', 'outcome2 TEXT NOT NULL'),
                             'fk': ('REFERENCES v2_trades(id)', 'REFERENCES v2_orders(id)'),
                             'check': ("CHECK(side IN ('BUY','SELL'))", ''),
                             'unique': ('UNIQUE(trade_id,order_id)', '')}
            old, new = substitutions[mutation]
            if mutation == 'column':
                sql = sql.replace('outcome TEXT NOT NULL', 'outcome TEXT')
            elif mutation == 'unique':
                sql = sql.replace(',\n    UNIQUE(trade_id,order_id)', '')
            else:
                sql = sql.replace(old, new)
            schema.execute(sql)
            schema.execute(INDEXES['idx_v2_fills_order'])
    elif mutation == 'index':
        schema.execute('DROP INDEX idx_v2_fills_order')
    elif mutation == 'trigger':
        schema.execute('DROP TRIGGER v3_trade_ledger_no_delete')
    elif mutation == 'extra_index':
        schema.execute('CREATE INDEX surprise ON v2_fills(side)')
    else:
        schema.execute("CREATE TRIGGER surprise AFTER INSERT ON v2_fills BEGIN SELECT 1; END")
    with pytest.raises(ValueError, match='schema_(invalid|unexpected)'):
        validate_v3_schema(schema)


def test_validator_is_read_only_and_rejects_v2(schema):
    before = list(schema.iterdump())
    changes = schema.total_changes
    validate_v3_schema(schema)
    assert list(schema.iterdump()) == before
    assert schema.total_changes == changes
    schema.execute('PRAGMA user_version=2')
    with pytest.raises(ValueError, match='schema_version_mismatch'):
        validate_v3_schema(schema)
