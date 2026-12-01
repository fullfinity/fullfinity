# SPDX-License-Identifier: Apache-2.0
"""A country's accounting package installed by any route — from Apps too — is taken up by
the companies in that country that have none yet, as when the company or Invoicing is set up.

Installing a module inside a test would rebuild the registry under every other test, so the
install's own call is made directly: `Company.adopt_installed_modules`, which every install
route makes once its modules' hooks have run (real installs, command line and Apps, are
proven by tests/localization_adopt_e2e.py). The company is staged as it
is in a database where the package arrived after it: in Bahrain, with no package adopted.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_bh -k adopt_on_install
"""

import uuid
from unittest import mock

from fullfinity.engine.base import as_company, elevate, get_model
from fullfinity.engine.testing import TestCase


class AdoptOnInstallTest(TestCase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        self.bahrain = await Country.filter(code="BHR").first()
        self.usa = await Country.filter(code="USA").first()
        self.pack = await get_model("Module").filter(identifier="l10n_bh").first()

    async def _company(self, country):
        """A company in `country` that the package has not reached — created blank and
        given its country with the country-change adoption held back, which is the state
        a company is in when its package is installed after it."""
        Company = get_model("Company")
        company = (await Company.create(name=f"Co {uuid.uuid4().hex[:6]}"))[0]
        with mock.patch.object(get_model("Configuration"), "adopt_country_localization", mock.AsyncMock()):
            await Company.update([company], country=country.id)
        self.assertIsNone(await self._localization(company))
        return company

    async def _localization(self, company):
        return await get_model("CompanyConfig").get_value("fiscal_localization", company.id)

    async def _adopted_taxes(self, company):
        with elevate(), as_company(company.id):
            return await get_model("FkTaxCompany").filter(company=company.id).count()

    async def test_the_package_is_taken_up_by_its_countrys_companies(self):
        bahraini, american = await self._company(self.bahrain), await self._company(self.usa)
        await get_model("Company").adopt_installed_modules(frozenset({"l10n_bh"}))
        self.assertEqual(await self._localization(bahraini), self.pack.id)
        self.assertGreater(await self._adopted_taxes(bahraini), 0)  # the chart and taxes, not only the setting
        # The Bahrain package never reaches a company in another country. What the American
        # company DOES hold depends on what else the install carries: adoption gives every company
        # its own country's package when one is installed, so in a shared install with l10n_us it
        # rightly holds that one, and asserting None made this pass only when run alone.
        self.assertNotEqual(await self._localization(american), self.pack.id)

    async def test_a_company_that_has_a_package_keeps_it(self):
        bahraini = await self._company(self.bahrain)
        other = await get_model("Module").filter(identifier="l10n_ae").first()
        await get_model("CompanyConfig").set_value("fiscal_localization", other.id, bahraini.id)
        await get_model("Company").adopt_installed_modules(frozenset({"l10n_bh"}))
        self.assertEqual(await self._localization(bahraini), other.id)

    async def test_installing_anything_else_adopts_nothing(self):
        bahraini = await self._company(self.bahrain)
        await get_model("Company").adopt_installed_modules(frozenset({"sales", "inventory"}))
        self.assertIsNone(await self._localization(bahraini))

    async def test_finishing_first_run_setup_adopts_the_countrys_package(self):
        # The setup screen confirmed this company is in Bahrain; the package is installed, so
        # finishing the screen adopts it for the company — chart and taxes included.
        bahraini = await self._company(self.bahrain)
        await get_model("Company").adopt_first_run_setup(bahraini)
        self.assertEqual(await self._localization(bahraini), self.pack.id)
        self.assertGreater(await self._adopted_taxes(bahraini), 0)
