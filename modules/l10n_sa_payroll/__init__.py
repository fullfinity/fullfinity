# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def post_install():
    await _prepay_annual_leave()


async def post_update():
    await _prepay_annual_leave()


async def _prepay_annual_leave():
    """Saudi annual leave is PREPAID: Labor Law Art. 109(1) entitles the worker to "a
    prepaid annual leave", so its salary is paid before the leave starts.

    The Saudi annual leave type belongs to l10n_sa_hr, which knows nothing of payroll, so
    the policy is set from here — once per database, the first time both are installed
    (guarded by a param), so a company that has reviewed it and decided otherwise is never
    overruled by a later update."""
    from fullfinity.engine.middleware import get_param, set_param

    if await get_param("l10n_sa_leave_salary_advance_set") == "true":
        return
    annual = await get_model("TimeOffType").filter(identifier="l10n_sa_leave_annual").include_archived().first()
    if not annual:
        return  # l10n_sa_hr not installed yet: the next update sets it
    if annual.leave_salary_advance == "Never":
        await annual.update(leave_salary_advance="Always")
    await set_param("l10n_sa_leave_salary_advance_set", "true")
