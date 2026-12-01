# SPDX-License-Identifier: Apache-2.0
"""A country's payroll package installed by any route — from Apps too — is taken up by the
companies in that country that have none yet, as when the company or Payroll is set up.

The install's own call is made directly (`Company.adopt_installed_modules`; real installs are
proven by tests/localization_adopt_e2e.py): installing a module inside a test would rebuild the
registry under every other test.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_qa_payroll -k adopt_on_install
"""

import uuid
from unittest import mock

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class AdoptOnInstallTest(TestCase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        self.qatar = await Country.filter(code="QAT").first()
        self.usa = await Country.filter(code="USA").first()
        self.pack = await get_model("Module").filter(identifier="l10n_qa_payroll").first()

    async def _company(self, country):
        """A company in `country` the package has not reached — the state a company is in
        when its package is installed after it."""
        Company = get_model("Company")
        company = (await Company.create(name=f"Co {uuid.uuid4().hex[:6]}"))[0]
        with mock.patch.object(Company, "adopt_country_payroll_localization", mock.AsyncMock()):
            await Company.update([company], country=country.id)
        self.assertIsNone(await self._localization(company))
        return company

    async def _localization(self, company):
        return await get_model("CompanyConfig").get_value("payroll_localization", company.id)

    async def test_the_package_is_taken_up_by_its_countrys_companies(self):
        qatari, american = await self._company(self.qatar), await self._company(self.usa)
        await get_model("Company").adopt_installed_modules(frozenset({"l10n_qa_hr", "l10n_qa_payroll"}))
        self.assertEqual(await self._localization(qatari), self.pack.id)
        # Qatar's rules never reach a company in another country. Whether the American company
        # holds a package of its OWN depends on what else the install carries, so that is not
        # asserted here — None held only while no US payroll package was installed beside it.
        self.assertNotEqual(await self._localization(american), self.pack.id)

    async def test_a_company_that_has_a_package_keeps_it(self):
        qatari = await self._company(self.qatar)
        other = await get_model("Module").filter(identifier="l10n_ae_payroll").first()
        await get_model("CompanyConfig").set_value("payroll_localization", other.id, qatari.id)
        await get_model("Company").adopt_installed_modules(frozenset({"l10n_qa_payroll"}))
        self.assertEqual(await self._localization(qatari), other.id)

    async def test_installing_anything_else_adopts_nothing(self):
        qatari = await self._company(self.qatar)
        await get_model("Company").adopt_installed_modules(frozenset({"hr_payroll", "sales"}))
        self.assertIsNone(await self._localization(qatari))
