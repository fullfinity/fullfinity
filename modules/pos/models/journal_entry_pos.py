# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class JournalEntryPos(Model):
    """A register session's closing entry belongs to the session: it is the session's
    summary of what the register took, reconciled against the drawer count."""

    __inherit__ = "JournalEntry"

    async def _entry_owners(cls, entry_ids) -> dict:
        owners = await super()._entry_owners(entry_ids)
        if entry_ids:
            await cls._add_entry_owners(
                owners, entry_ids,
                get_model("RegisterSession").filter(entry__in=list(entry_ids)),
                lambda session: [session.entry_id],
            )
        return owners
