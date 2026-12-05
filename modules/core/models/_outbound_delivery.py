# SPDX-License-Identifier: Apache-2.0
"""What outbound messages and webhook deliveries share: each send is its own background job, and
a failed one is retried on the same schedule.

Both used to be sent by a one-minute scheduled job that worked through up to 100 rows in one
transaction. A crash part-way rolled back the "Sent" marks of everything it had already sent, and
the next run sent them again. One job per row gives each send its own transaction: a send that
committed is never repeated, and one that did not affects only itself.
"""
from datetime import timedelta, timezone

from fullfinity.engine.base import enqueue, get_model, queued_job_keys, utc_now

# Minutes before retry n of a failed send (5, 10, 15 …).
RETRY_STEP_MINUTES = 5
# Rows the safety-net sweep queues per run.
SWEEP_LIMIT = 500


def delivery_key(record):
    return f"{type(record).__name__}:{record.id}"


async def queue_delivery(record, at=None):
    """Queue `record.deliver_queued()` as a background job, keyed on the record so its sends never
    overlap. Runs as the system, as the scheduled sender did: whoever queued a message, sending
    it reads mail servers, providers and settings they may not be allowed to."""
    if at is not None and at.tzinfo is not None:
        at = at.astimezone(timezone.utc).replace(tzinfo=None)   # stored times are naive UTC
    when = at if at and at > utc_now() else None
    # Three attempts cover a worker that died mid-send; a send that FAILS is not an exception —
    # it is recorded on the row and retried on the row's own schedule (failure_vals).
    await enqueue(record.deliver_queued, key=delivery_key(record), at=when, attempts=3, as_system=True)


def failure_vals(retry_count, max_retries):
    """The retry bookkeeping of a send that failed: one more retry counted, and when to try again —
    None once `max_retries` sends have been made."""
    retry = retry_count + 1
    more = retry < max_retries
    return {
        "retry_count": retry,
        "next_retry_at": (utc_now() + timedelta(minutes=RETRY_STEP_MINUTES * retry)) if more else None,
    }


async def queue_missing(model, due):
    """Queue a job for each row matching `due` that has none waiting: the safety net behind the
    jobs every send queues for itself (rows queued before sends were jobs, a job deleted by hand).
    Returns how many it queued."""
    rows = await get_model(model).filter(due).order_by("id ASC").limit(SWEEP_LIMIT).all()
    waiting = await queued_job_keys([delivery_key(r) for r in rows])
    missing = [r for r in rows if delivery_key(r) not in waiting]
    for row in missing:
        await queue_delivery(row)
    return len(missing)
