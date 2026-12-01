# SPDX-License-Identifier: Apache-2.0
"""`use_outstanding_accounts` is an opt-in, invoicing-owned toggle (default off).

When on, payments post to the in-transit clearing (undeposited-funds) account; the
user drains it to Bank via bank reconciliation or a manual journal entry. When off
(the default) payments post straight to Bank. No dependency on any other module."""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestUseOutstandingToggle(TestCase):
    async def _company(self):
        Currency = get_model("Currency")
        Company = get_model("Company")
        usd = await Currency.filter(name="USD").first()
        if not usd:
            usd = (await Currency.create(name="USD", symbol="$", rounding=0.01, active=True))[0]
        return (await Company.create(name=f"UO {uuid.uuid4().hex[:6]}", currency=usd.id))[0]

    async def test_defaults_off(self):
        Configuration = get_model("Configuration")
        company = await self._company()
        self.assertFalse(await Configuration.use_outstanding_for(company.id))

    async def test_explicit_setting_wins(self):
        Configuration = get_model("Configuration")
        CompanyConfig = get_model("CompanyConfig")
        company = await self._company()
        await CompanyConfig.set_value("use_outstanding_accounts", True, company.id)
        self.assertTrue(await Configuration.use_outstanding_for(company.id))
        await CompanyConfig.set_value("use_outstanding_accounts", False, company.id)
        self.assertFalse(await Configuration.use_outstanding_for(company.id))
