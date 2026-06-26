# Accounting module initialization
from fullfinity.engine.base import *


async def _ensure_report_menus():
    """Reconcile financial-report Reports-menu entries.

    Standard (is_system) reports — the built-in statements AND statutory variants like the
    UK P&L — are surfaced through the curated Reports menus, which resolve to the right
    variant at runtime. They must NOT carry their own auto-menu (that produced duplicates:
    "Profit & Loss" + "Profit & Loss (UK Statutory)"). Because the seeds use
    ``apply_once: true``, a module update won't re-write an existing report, so old
    instances keep the stale duplicate until we remove it here.
    """
    FinancialReport = get_model("FinancialReport")

    # Strip any auto-menu from every standard report (built-in + statutory).
    for rep in await FinancialReport.filter(is_system=True).all():
        await rep._remove_report_menu()
        if rep.show_in_menu:
            await rep.update(show_in_menu=False)

    # Ensure auto-menus exist for user-created custom reports (the only ones that get one).
    for rep in await FinancialReport.filter(is_system=False, show_in_menu=True, active=True).all():
        await rep._sync_report_menu()


async def post_install():
    await _ensure_report_menus()


async def post_update():
    await _ensure_report_menus()
