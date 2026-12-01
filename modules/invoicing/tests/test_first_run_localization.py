# SPDX-License-Identifier: Apache-2.0
"""The first-run setup screen is where the administrator confirms the company's country, so
finishing it installs and adopts that country's accounting package — including when Invoicing
was installed before the country was confirmed, the case a plain country change deliberately
leaves alone (editing a company never installs a module as a side effect).

Installing a module inside a test would rebuild the registry under every other test, so the
install itself is not run here: what is pinned is that this hook — and only this one — asks for
it. Real adoption of an installed package through the hook is in
l10n_bh/tests/test_adopt_on_install.py.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k first_run_localization
"""
import uuid
from unittest import mock

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class FirstRunLocalizationTest(TestCase):
    async def test_finishing_setup_may_install_the_countrys_package(self):
        Company = get_model("Company")
        company = (await Company.create(name=f"Co {uuid.uuid4().hex[:6]}"))[0]
        adopt = mock.AsyncMock()
        with mock.patch.object(get_model("Configuration"), "adopt_country_localization", adopt):
            await Company.adopt_first_run_setup(company)
        adopt.assert_awaited_once()
        self.assertEqual(adopt.await_args.args[0].id, company.id)
        self.assertTrue(adopt.await_args.kwargs.get("allow_install"))

    async def test_a_country_change_alone_installs_nothing(self):
        Company = get_model("Company")
        company = (await Company.create(name=f"Co {uuid.uuid4().hex[:6]}"))[0]
        germany = await get_model("Country").filter(code="DEU").first()
        adopt = mock.AsyncMock()
        with mock.patch.object(get_model("Configuration"), "adopt_country_localization", adopt):
            await Company.update([company], country=germany.id)
        adopt.assert_awaited_once()
        self.assertFalse(adopt.await_args.kwargs.get("allow_install"))
