"""Trusted isolated DIRECT_MERGE writer; not order matching or migration."""
from app.v2_three_mode_split_v6 import _complete_sets_v6


def merge_complete_sets_v6(conn, *, participant_id, account_id, market_id, generation_id, quantity, idempotency_key, request_id=None):
    """Consume available YES/NO pairs and atomically return their backing points."""
    return _complete_sets_v6(conn, event_type='merge', participant_id=participant_id, account_id=account_id, market_id=market_id, generation_id=generation_id, quantity=quantity, idempotency_key=idempotency_key, request_id=request_id)
