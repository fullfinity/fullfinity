# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class BooksCheckDeferred(Model):
    """Deferrals: a confirmed deferral's schedule spreads exactly its amount, and what is
    recognized plus what is still deferred is that amount — never more, never less."""

    __inherit__ = "BooksCheck"

    async def checks(cls, company):
        found = await super().checks(company)
        found += await cls._check_deferred_schedules(company)
        return found

    async def _check_deferred_schedules(cls, company):
        entries = (
            await get_model("DeferredEntry")
            .filter(company=company.id, state__in=["Running", "Closed"])
            .prefetch_related("lines", "currency")
            .all()
        )
        found = []
        for entry in entries:
            found += cls.compare(
                company, t("Deferral schedule"), entry.name,
                t("Amount to defer"), entry.total_amount,
                t("Schedule total"), sum(line.amount for line in entry.lines or []),
                "DeferredEntry", [entry.id], currency=entry.currency,
            )
            found += cls.compare(
                company, t("Deferral recognized and remaining"), entry.name,
                t("Amount to defer"), entry.total_amount,
                t("Recognized plus remaining"), entry.recognized_amount + entry.deferred_balance,
                "DeferredEntry", [entry.id], currency=entry.currency,
            )
        return found
