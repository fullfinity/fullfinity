# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Document series — the unit fiscal numbering is gapless WITHIN.

Every regime this module serves numbers documents per series rather than per company: a
series is "receipts issued by till 3 in 2026", and its numbers must run 1, 2, 3 with no holes
and no repeats. Portugal goes further and gives the series itself a registered code, which is
why `validation_code` exists here rather than in the Portuguese module — the shape is common
even where only one country fills it in.

Allocation delegates to core `Sequence`, which already locks its own row before reading the
counter (`select_for_update`). That is exactly what gaplessness needs, and it is a fix this
module must not re-derive: two overlapping requests that both read N both hand N out, and a
fiscal chain with a repeated number is worse than one with a hole.
"""
from fullfinity.engine.base import *


class FiscalSeries(Model):
    _verbose_name = "Fiscal Series"
    _name_field = "name"
    _track = True

    name = Char(max_length=120, required=True, description="Name")
    code = Char(
        max_length=20,
        required=True,
        description="Series Code",
        hint="Short prefix the document number carries, e.g. 'FT 2026'.",
    )
    document_type = Selection(
        # Readable values, and the set a regime distinguishes for numbering purposes. A
        # country module widens this with `_selection_add` where its authority separates
        # document types the base does not.
        choices=["Sale", "Refund", "Session Report"],
        default="Sale",
        max_length=30,
        description="Document Type",
        hint="What this series numbers. Each type runs its own uninterrupted count.",
    )
    company = ManyToOne(
        "Company",
        related_name="pos_fiscal_series",
        required=True,
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )
    sequence = ManyToOne(
        "Sequence",
        related_name="pos_fiscal_series",
        required=True,
        on_delete="RESTRICT",
        description="Numbering Sequence",
        hint="Where the gapless counter lives. Created with the series.",
    )
    validation_code = Char(
        max_length=40,
        description="Validation Code",
        hint="Code the tax authority issued for this series, where one is required "
        "(Portugal's e-Séries returns one; most regimes leave this blank).",
    )
    active = Boolean(default=True, description="Active")

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        return defaults

    async def create(cls, records):
        """A series without a counter cannot number anything, so one is created with it.

        Derived, not a default the caller may override: the sequence belongs to this series
        and nothing else should point at it.
        """
        Sequence = get_model("Sequence")
        for record in records:
            if record.get("sequence"):
                continue
            code = (record.get("code") or record.get("name") or "POS").strip()
            created = await Sequence.create(
                name=f"POS Fiscal — {code}",
                prefix=f"{code}/",
                size=5,
                next_number=1,
            )
            record["sequence"] = created[0].id
        return await super().create(records)

    async def next_number(self):
        """The next number in this series, allocated under the sequence's row lock.

        Returns the integer counter rather than the formatted string: the chain stores the
        ordinal (what "gapless" is asserted over) and each regime formats its own document
        reference from it.
        """
        await self.fetch_related("sequence")
        if not self.sequence:
            raise ConfigurationError(
                t("Fiscal series '{name}' has no numbering sequence.", name=self.name)
            )
        locked = await get_model("Sequence").filter(id=self.sequence_id).select_for_update().first()
        number = locked.next_number or 1
        await locked.update(next_number=number + 1)
        return number

    async def resolve(cls, company_id, document_type="Sale", register_id=None):
        """The series a document of this type belongs to.

        A register-specific series wins over the company-wide one, so an install can start
        company-wide and move to per-till without renumbering what already exists. Returns
        None when the company runs no fiscal series — every caller treats that as "this
        company is not fiscalized", which is the normal state for most of the world.
        """
        if not company_id:
            return None
        # `register_id` is accepted and IGNORED here. A series scoped to one till is a POS
        # concern, and this module knows nothing about tills — `pos_fiscal` overrides this to
        # honour it. The argument stays in the signature so a caller that has a register need
        # not know which module is installed.
        return await cls.filter(
            company=company_id, document_type=document_type, active=True,
        ).order_by("id ASC").first()
