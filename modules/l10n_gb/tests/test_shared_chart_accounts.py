# SPDX-License-Identifier: Apache-2.0
"""A chart account no company holds stays every company's when one company adopts a chart.

An update seeds a new chart account (Production Variance arrived that way) as SHARED: no
company holds it, every company reads it, and each company's Key Accounts get mapped to it.
The next company to adopt a chart that lists it used to link only itself, which made the
account that company's alone — the others lost it while their Key Accounts still named it,
and their next posting to it was refused as another company's account (an unbuild could not
book its production variance).

- adopting a localization keeps such an account linked to every company;
- so does a new company adopting the base chart;
- a database where an adoption already took one gets it back for each company that uses it
  (the ledger entry this file is the fixture for).

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_gb -k test_shared_chart_accounts
"""

from fullfinity.engine.base import as_company, elevate, get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase
from fullfinity.modules.invoicing.migrations import return_accounts_taken_by_another_adoption


class SharedChartAccountsTest(TestCase):
    async def setUp(self):
        await super().setUp()
        self.uk = await get_model("Country").filter(code="GBR").first()
        self.Fk = get_model("FkAccountCompany")
        self.home = await self._company("Harrow Fabrication Ltd")
        self.account = await get_model("Account").filter(identifier="production_variance").first()
        self.assertIsNotNone(self.account, "the base chart ships a Production Variance account")

    async def _company(self, name):
        return (await get_model("Company").create(name=name, country=self.uk.id))[0]

    async def _holders(self, account_id):
        await self.Fk.flush("FkAccountCompany")
        rows = await env_ctx.get().conn.fetch(
            "SELECT company_id FROM fkaccountcompany WHERE account_id = $1", account_id
        )
        return {row["company_id"] for row in rows}

    async def _all_company_ids(self):
        return set(await get_model("Company").filter().include_archived().values_list("id", flat=True).all())

    async def _unlink(self, account_id, company_ids):
        with elevate():
            for company_id in company_ids:
                with as_company(company_id):
                    await self.Fk.filter(account__id=account_id, company__id=company_id).delete()

    async def _seeded_by_an_update(self):
        """The account as an update leaves it: held by no company."""
        await self._unlink(self.account.id, await self._holders(self.account.id))
        self.assertEqual(await self._holders(self.account.id), set())

    async def test_adopting_a_localization_keeps_an_unheld_account_shared(self):
        await self._seeded_by_an_update()
        module = await get_model("Module").filter(identifier="l10n_gb").first()
        with elevate():
            await get_model("Configuration").adopt_localization(module, self.home.id)
        self.assertEqual(await self._holders(self.account.id), await self._all_company_ids())

    async def test_a_new_company_keeps_an_unheld_account_shared(self):
        await self._seeded_by_an_update()
        await self._company("Leeds Assembly Ltd")
        self.assertEqual(await self._holders(self.account.id), await self._all_company_ids())

    async def test_an_account_another_adoption_took_is_given_back(self):
        """The repair: `home` maps its Production Variance key account to an account only
        another company holds, as the old adoption left it."""
        other = await self._company("Meridian Works Ltd")
        with elevate(), as_company(self.home.id):
            mapping = await get_model("AccountRoleMapping").filter(
                company__id=self.home.id, role__identifier="production_variance"
            ).first()
            if mapping:
                await mapping.update(account=self.account.id)
            else:
                role = await get_model("AccountRole").filter(identifier="production_variance").get()
                await get_model("AccountRoleMapping").create(
                    company=self.home.id, role=role.id, account=self.account.id
                )
        await self._unlink(self.account.id, (await self._holders(self.account.id)) - {other.id})
        self.assertEqual(await self._holders(self.account.id), {other.id})

        await return_accounts_taken_by_another_adoption(env_ctx.get())
        # Every company whose Key Accounts name it gets it back — `home`, and any other
        # company in the database mapped the same way.
        holders = await self._holders(self.account.id)
        self.assertIn(self.home.id, holders)
        self.assertIn(other.id, holders)

        # Idempotent: nothing left to give back.
        await return_accounts_taken_by_another_adoption(env_ctx.get())
        self.assertEqual(await self._holders(self.account.id), holders)
