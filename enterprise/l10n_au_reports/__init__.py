# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
# Australian statutory reports module initialization
from fullfinity.engine.base import *


async def _ensure_report_menus():
    """Re-sync Reports-menu entries for the AU statutory reports (idempotent).

    Mirrors the accounting module's healing hook: standard reports are seeded with
    apply_once:true, so on an instance where they were seeded before menu generation
    existed, a module update would otherwise leave them without a menu.
    """
    FinancialReport = get_model("FinancialReport")
    reports = await FinancialReport.filter(
        code__in=["au_profit_loss"], show_in_menu=True, active=True
    ).all()
    for report in reports:
        await report._sync_report_menu()


async def post_install():
    await _ensure_report_menus()


async def post_update():
    await _ensure_report_menus()
