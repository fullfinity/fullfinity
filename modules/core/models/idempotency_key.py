# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class IdempotencyKey(Model):
    """Dedup ledger for offline mutation replay.

    When the client flushes its offline mutation queue after a flaky reconnect it may
    re-send the same create/update/method call. Each queued mutation carries a
    client-minted UUID; on success the generic mutation routes record the UUID and the
    serialized result here, then short-circuit any repeat submission to the stored result
    instead of applying it twice. This generalises PosSale.checkout's upsert-by-uuid to
    every route (create/update/execute) without a per-model uuid column.

    Only *successful* operations are recorded — a failure must stay retryable, so a bounced
    offline action is simply absent from the ledger and re-runs on the next flush. Rows are
    disposable once the client has confirmed the sync; a reaper purges keys older than the
    replay horizon (the client never replays ancient mutations).
    """

    _verbose_name = "Idempotency Key"
    _name_field = "client_uuid"

    # Rows older than this are dead weight - the offline client never replays a mutation that
    # old - so a daily cron (core/data/offline_idempotency_cron.yaml) drops them.
    REPLAY_HORIZON_DAYS = 7

    client_uuid = Char(
        max_length=64,
        index=True,
        unique=True,
        required=True,
        description="Client Mutation UUID",
    )
    user = ManyToOne(
        "User",
        required=True,
        on_delete="CASCADE",
        related_name="idempotency_keys",
        description="User",
    )
    # Operation descriptor, e.g. "create:SalesOrder" or "execute:SalesOrder.action_confirm".
    # Recorded for observability and to scope a replay to the same operation shape.
    operation = Char(max_length=255, description="Operation")
    # The serialized response returned to the original caller, replayed verbatim on a
    # duplicate submission (so the client sees the same created id / method result).
    result = JSON(description="Stored Result")

    async def purge_stale(cls):
        """Cron: delete ledger rows past the replay horizon (dead offline keys)."""
        from datetime import datetime, timezone, timedelta

        # created_date is stored tz-naive (timestamp without time zone), so the
        # horizon must be naive UTC too — binding a tz-aware value against a naive
        # column raises "can't subtract offset-naive and offset-aware datetimes".
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        horizon = now - timedelta(days=cls.REPLAY_HORIZON_DAYS)
        await cls.filter(created_date__lt=horizon).delete()
