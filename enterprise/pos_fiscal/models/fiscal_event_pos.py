# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Which till an event happened at.

The register id is already inside the digested payload, so the chain records it either way.
This stores it as a column too, so "what happened at till 3" is a query rather than a re-hash
— and it lives here because `fiscal` has no registers to point at.
"""
from fullfinity.engine.base import *


class FiscalEventPos(Model):
    __inherit__ = "FiscalEvent"

    register = ManyToOne(
        "PosRegister", related_name="fiscal_events", on_delete="SET NULL", description="Register",
    )

    async def _event_columns(cls, register_id):
        columns = await super()._event_columns(register_id)
        if register_id:
            columns["register"] = register_id
        return columns
