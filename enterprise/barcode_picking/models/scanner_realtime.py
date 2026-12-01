# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.websocket import current_db_name, publish_broadcast

# Push, don't poll: when a transfer / count / batch enters or leaves the set the scanner home
# screens list, broadcast a lightweight "work list changed" signal so any mounted scanner list
# refetches immediately. The scanner also refetches on arrival, so this only has to cover the
# operator who's *sitting on the list* waiting for new work — the one case arrival can't serve.
#
# These sets MIRROR the ui_transfers / ui_batches / ui_counts filters in barcode_picking.py —
# keep them in sync with those queries.
_TRANSFER_STATES = frozenset(("Ready", "In Progress"))
_BATCH_STATES = frozenset(("In Progress", "Waiting", "Draft"))
_COUNT_STATES = frozenset(("In Progress",))


async def _notify_scanner(scope):
    """Broadcast a signal (no record data) that the given scanner list changed; the client
    refetches through the normal API. Best-effort — publish_broadcast swallows transport
    errors, and the scanner refetches on arrival anyway, so a dropped frame is harmless.

    Scoped to this database: the socket registry is worker-wide and shared by every tenant
    on the server, so an unscoped broadcast makes every other tenant's mounted scanner
    list refetch because THIS one moved a transfer."""
    await publish_broadcast({"type": "scanner_refresh", "scope": scope}, db_name=current_db_name())


def _membership_changed(records, vals, states):
    """True when a state write flips any record's membership in the scannable set — a card
    should appear (entered) or disappear (left). Compares the pre-write state on each record
    against the incoming state in vals; a same-set transition (Ready→In Progress) is not a
    list change, so it doesn't fire."""
    if "state" not in vals:
        return False
    new_in = vals["state"] in states
    return any((r.state in states) != new_in for r in records)


class TransferScannerRealtime(Model):
    __inherit__ = "Transfer"

    async def create(cls, records):
        result = await super().create(records)
        if any((r.state in _TRANSFER_STATES) for r in result):
            await _notify_scanner("transfers")
        return result

    async def update(cls, records, **vals):
        changed = _membership_changed(records, vals, _TRANSFER_STATES)
        result = await super().update(records, **vals)
        if changed:
            await _notify_scanner("transfers")
        return result


class PickingBatchScannerRealtime(Model):
    __inherit__ = "PickingBatch"

    async def create(cls, records):
        result = await super().create(records)
        if any((r.state in _BATCH_STATES) for r in result):
            await _notify_scanner("batches")
        return result

    async def update(cls, records, **vals):
        changed = _membership_changed(records, vals, _BATCH_STATES)
        result = await super().update(records, **vals)
        if changed:
            await _notify_scanner("batches")
        return result


class InventoryCountScannerRealtime(Model):
    __inherit__ = "InventoryCount"

    async def create(cls, records):
        result = await super().create(records)
        if any((r.state in _COUNT_STATES) for r in result):
            await _notify_scanner("counts")
        return result

    async def update(cls, records, **vals):
        changed = _membership_changed(records, vals, _COUNT_STATES)
        result = await super().update(records, **vals)
        if changed:
            await _notify_scanner("counts")
        return result
