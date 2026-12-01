# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Per-till series — the POS dimension on the neutral fiscal series.

A document series is a company-and-document-type thing; scoping one to a single register is
particular to a shop with several tills, which is why `fiscal` knows nothing about it. This
adds the register back and teaches `resolve` to prefer a till's own series.
"""
from fullfinity.engine.base import *


class FiscalSeriesPos(Model):
    __inherit__ = "FiscalSeries"

    register = ManyToOne(
        "PosRegister",
        related_name="fiscal_series",
        on_delete="RESTRICT",
        description="Register",
        hint=(
            "Scope this series to one till. Leave empty for a series the whole company "
            "numbers from — the usual case, and the one to start with."
        ),
    )

    async def resolve(cls, company_id, document_type="Sale", register_id=None):
        """A till's own series wins over the company-wide one.

        So an install can start company-wide and move to per-till later without renumbering
        what already exists.
        """
        if not company_id:
            return None
        if register_id:
            own = await cls.filter(
                company=company_id, document_type=document_type,
                register=register_id, active=True,
            ).order_by("id ASC").first()
            if own:
                return own
        return await cls.filter(
            company=company_id, document_type=document_type,
            register__isnull=True, active=True,
        ).order_by("id ASC").first()
