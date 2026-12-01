# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class JournalEntryDeferred(Model):
    """A deferral's reclassification and recognition entries belong to the deferral: its
    recognized amount and balance are computed from them, and they are cancelled with it
    when its source document is cancelled. A recognition entry names the DEFERRAL, not its
    schedule line."""

    __inherit__ = "JournalEntry"

    async def _entry_owners(cls, entry_ids) -> dict:
        owners = await super()._entry_owners(entry_ids)
        if entry_ids:
            ids = list(entry_ids)
            await cls._add_entry_owners(
                owners, entry_ids,
                get_model("DeferredEntry").filter(reclass_entry__in=ids),
                lambda deferral: [deferral.reclass_entry_id],
            )
            await cls._add_entry_owners(
                owners, entry_ids,
                get_model("DeferredRecognitionLine").filter(journal_entry__in=ids).prefetch_related("deferred"),
                lambda line: [line.journal_entry_id],
                owner_of=lambda line: line.deferred,
            )
        return owners
