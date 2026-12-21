from app.storage import get_market, list_markets, list_snapshots, store_markets


def test_snapshot_storage(db_conn, sample_markets):
    market_id = sample_markets[0]["market_id"]
    store_markets(db_conn, sample_markets[:1])
    assert len(list_snapshots(db_conn, market_id)) == 1
    changed = dict(sample_markets[0], title="Revised market")
    store_markets(db_conn, [changed])
    assert [row["market"] for row in list_snapshots(db_conn, market_id)] == [changed, sample_markets[0]]
    assert get_market(db_conn, market_id)["market_id"] == market_id
    assert len(list_markets(db_conn)) >= 3
    assert len(list_snapshots(db_conn, market_id)) == 2
