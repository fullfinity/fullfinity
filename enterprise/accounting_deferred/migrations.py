# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Deferral data migrations — hooks referenced by `data` ledger entries (schema_changes.yaml)."""
import logging
from datetime import timedelta

from fullfinity.engine.base import as_company, elevate, get_model

logger = logging.getLogger(__name__)


async def reclassify_document_deferrals(env):
    """`data` id=1: post the reclassification a document's deferral never got.

    Deferring a posted invoice moves its net out of income into the deferral account, and
    recognition brings it back a slice at a time. Before the reclassification existed, a
    deferral confirmed from a document posted only the recognitions: the invoice had already
    credited income in full, so every slice credited it AGAIN (revenue counted twice) and
    debited a deferral account nothing had ever credited. The release that added the
    reclassification left those entries as they were — and its monthly recognition kept
    adding slices to them, deepening both errors every month after the upgrade.

    So each running or closed deferral of a document with no reclassification gets the one
    it should have had, through the entry's own `_post_reclassification` (the same entry the
    Confirm button posts): on the document's date, so income and the deferral account read
    right in every period since — or, where that date is in a period the books have locked,
    on the first day after the lock, so a closed period is never changed. Idempotent: an
    entry that has its reclassification is left alone.
    """
    DeferredEntry = get_model("DeferredEntry")
    with elevate():
        legacy = await DeferredEntry.filter(
            source_document__isnull=False, reclass_entry__isnull=True, state__in=["Running", "Closed"],
        ).prefetch_related("source_document").order_by("id").all()
        for entry in legacy:
            with as_company(entry.company_id):
                on_date = entry.source_document.date
                locked = await get_model("JournalEntry").locked_through(entry.company_id)
                if locked and on_date <= locked:
                    on_date = locked + timedelta(days=1)
                await entry._post_reclassification(on_date=on_date)
    if legacy:
        logger.info("Posted the missing reclassification of %s document deferral(s)", len(legacy))
