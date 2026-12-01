# SPDX-License-Identifier: Apache-2.0
"""Saudi annual leave is PREPAID (Labor Law Art. 109(1)): installing Saudi payroll sets the
Saudi annual leave type to pay its salary in advance — once, so a company that later
decides otherwise is not overruled by an update."""
from fullfinity.engine.base import get_model
from fullfinity.engine.middleware import get_param, set_param
from fullfinity.engine.testing import TestCase
from fullfinity.modules.l10n_sa_payroll import _prepay_annual_leave

_PARAM = "l10n_sa_leave_salary_advance_set"


class TestPrepaidAnnualLeave(TestCase):
    async def _saudi_annual(self):
        """The Saudi annual leave type l10n_sa_hr ships, as it stands before payroll."""
        TimeOffType = get_model("TimeOffType")
        annual = await TimeOffType.filter(identifier="l10n_sa_leave_annual").include_archived().first()
        if annual is None:  # l10n_sa_hr is not a dependency of this module's own test run
            annual = (await TimeOffType.create(
                name="Annual", identifier="l10n_sa_leave_annual", unit="Day", is_paid=True,
            ))[0]
        await annual.update(leave_salary_advance="Never")
        await set_param(_PARAM, None)
        return annual

    async def test_installing_saudi_payroll_pays_annual_leave_in_advance(self):
        annual = await self._saudi_annual()
        await _prepay_annual_leave()
        fresh = await get_model("TimeOffType").filter(id=annual.id).first()
        self.assertEqual(fresh.leave_salary_advance, "Always")
        self.assertEqual(await get_param(_PARAM), "true")

    async def test_a_later_update_does_not_overrule_the_company(self):
        annual = await self._saudi_annual()
        await _prepay_annual_leave()
        await annual.update(leave_salary_advance="On Request")  # the company's decision
        await _prepay_annual_leave()  # the next update
        fresh = await get_model("TimeOffType").filter(id=annual.id).first()
        self.assertEqual(fresh.leave_salary_advance, "On Request")
