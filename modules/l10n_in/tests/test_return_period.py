# SPDX-License-Identifier: Apache-2.0
"""India files GSTR-3B monthly: adopting the pack suggests a monthly tax return period, and
never overrides one the company already chose.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_in -k return_period
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class IndiaReturnPeriodTest(TestCase):
    async def _company(self, **settings):
        inr = await get_model("Currency").filter(name="INR").include_archived().first()
        company = (await get_model("Company").create(name=f"Pune Co {uuid.uuid4().hex[:6]}", currency=inr.id))[0]
        for key, value in settings.items():
            await get_model("CompanyConfig").set_value(key, value, company.id)
        return company

    async def test_the_pack_suggests_monthly_and_a_choice_stands(self):
        india = await get_model("Module").filter(identifier="l10n_in").first()
        Configuration = get_model("Configuration")
        CompanyConfig = get_model("CompanyConfig")
        fresh = await self._company()
        await Configuration._apply_localization_defaults(india, fresh.id)
        self.assertEqual(await CompanyConfig.get_value("tax_return_period", fresh.id), "Monthly")
        chosen = await self._company(tax_return_period="Quarterly")
        await Configuration._apply_localization_defaults(india, chosen.id)
        self.assertEqual(await CompanyConfig.get_value("tax_return_period", chosen.id), "Quarterly")
