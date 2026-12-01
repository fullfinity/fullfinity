# SPDX-License-Identifier: Apache-2.0
"""A product category's stock accounts are each company's own, and every inventory posting
reads them as the company whose stock moved.

The accounts are company-scoped: a shared category holds a different account per company.
Company B's account was used to post company A's stock when the category had last been
loaded while B was in force — the value came off a record read for B, not for A.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory_accounting -k test_category_accounts_per_company
"""

import uuid

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.testing import TestCase


class TestCategoryAccountsPerCompany(TestCase):
    async def setUp(self):
        self.sfx = uuid.uuid4().hex[:6]
        usd = await get_model("Currency").filter(name="USD").first()
        self.books = {key: await self._company(key, usd) for key in ("A", "B")}

    async def _company(self, key, usd):
        sfx = self.sfx
        Account = get_model("Account")
        company = (await get_model("Company").create(name=f"CAC {key} {sfx}", currency=usd.id))[0]
        cid = company.id
        role_valuation = await Account.create(name=f"CAC Role Stock {key} {sfx}", code=f"V{key}{sfx}", type="Current Assets")
        role_adjustment = await Account.create(name=f"CAC Role Adj {key} {sfx}", code=f"J{key}{sfx}", type="Expense")
        category_valuation = await Account.create(name=f"CAC Cat Stock {key} {sfx}", code=f"C{key}{sfx}", type="Current Assets")
        category_adjustment = await Account.create(name=f"CAC Cat Adj {key} {sfx}", code=f"K{key}{sfx}", type="Expense")
        for account in (role_valuation, role_adjustment, category_valuation, category_adjustment):
            await account.update(companies=[["link", cid]])
        Mapping = get_model("AccountRoleMapping")
        await Mapping.set_account("stock_valuation", role_valuation, cid)
        await Mapping.set_account("stock_adjustment", role_adjustment, cid)
        seq = await get_model("Sequence").create(name=f"CAC {key} {sfx}", prefix=f"CAC{key}{sfx}-", next_number=1, size=5)
        journal = await get_model("Journal").create(
            name=f"CAC Inventory {key} {sfx}", type="Miscellaneous", company=cid, currency=usd.id,
            numbering_sequence=seq.id,
        )
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("inventory_journal", journal.id, cid)
        await CompanyConfig.set_value("perpetual_inventory", True, cid)
        warehouse = (await get_model("Warehouse").create(name=f"CAC {key} {sfx}", code=f"C{key}{sfx[:3]}", company=cid))[0]
        await warehouse.fetch_related("location_stock")
        return {
            "company": company, "stock": warehouse.location_stock,
            "role": (role_valuation, role_adjustment), "category": (category_valuation, category_adjustment),
        }

    async def _gl(self, key, account):
        with as_company(self.books[key]["company"].id):
            lines = await get_model("JournalEntryLine").filter(account=account.id).prefetch_related("entry").all()
        return round(sum(l.debit - l.credit for l in lines if l.entry and l.entry.state == "Posted"), 2)

    async def test_each_company_posts_to_its_own_category_accounts(self):
        a, b = self.books["A"], self.books["B"]
        category = (await get_model("ProductCategory").create(
            name=f"CAC Cat {self.sfx}", costing_method="FIFO"))[0]
        # Company A leaves the category's accounts blank (its Key Accounts answer);
        # company B sets its own. B is written LAST, so the category was last loaded for B.
        for key in ("A", "B"):
            book = self.books[key]
            with as_company(book["company"].id):
                record = await get_model("ProductCategory").filter(id=category.id).first()
                if key == "A":
                    await record.update(stock_valuation_account=None, stock_adjustment_account=None)
                else:
                    await record.update(
                        stock_valuation_account=book["category"][0].id,
                        stock_adjustment_account=book["category"][1].id,
                    )
        product = (await get_model("Product").create(
            name=f"CAC item {self.sfx}", track_inventory=True, tracking="None", category=category.id,
            cost_price=10.0,
        ))[0]
        variant = await get_model("ProductVariant").filter(product=product.id).first()

        # Load the variant's category while B is in force, then post A's stock with it.
        with as_company(b["company"].id):
            await variant.fetch_related("product", "product__category")
        for key, qty in (("A", 5), ("B", 3)):
            with as_company(self.books[key]["company"].id):
                await get_model("TransferMove").record(
                    product_variant=variant, quantity=qty, dest_location=self.books[key]["stock"],
                    move_type="Adjustment", unit_cost=10.0, origin="CAC count",
                )

        # A: the category has no account for A, so A's Key Accounts.
        self.assertEqual(await self._gl("A", a["role"][0]), 50.0)
        self.assertEqual(await self._gl("A", a["role"][1]), -50.0)
        self.assertEqual(await self._gl("A", b["category"][0]), 0.0)
        # B: its own category accounts.
        self.assertEqual(await self._gl("B", b["category"][0]), 30.0)
        self.assertEqual(await self._gl("B", b["category"][1]), -30.0)
        self.assertEqual(await self._gl("B", b["role"][0]), 0.0)

    async def test_a_line_cannot_point_at_another_companys_account(self):
        """The cross-company write check refuses B's account on A's journal entry."""
        from fullfinity.engine.base import ValidationError
        a, b = self.books["A"], self.books["B"]
        with as_company(a["company"].id):
            journal = await get_model("Journal").filter(company=a["company"].id, type="Miscellaneous").first()
            with self.assertRaises(ValidationError):
                await get_model("JournalEntry").create(
                    company=a["company"].id, journal=journal.id, reference="CAC cross",
                    lines=[["create", {"account": b["category"][0].id, "debit": 1.0, "credit": 0.0}],
                           ["create", {"account": a["role"][0].id, "debit": 0.0, "credit": 1.0}]],
                )

    async def test_a_category_loaded_for_one_company_answers_the_one_in_force(self):
        """The category's OWN company-scoped relation, read with no reload: a record loaded
        while B was in force answers A's account while A is in force — the value is
        resolved at read time, not when the page was built."""
        a, b = self.books["A"], self.books["B"]
        category = (await get_model("ProductCategory").create(
            name=f"CAC Own {self.sfx}", costing_method="FIFO"))[0]
        for key in ("A", "B"):
            book = self.books[key]
            with as_company(book["company"].id):
                record = await get_model("ProductCategory").filter(id=category.id).first()
                await record.update(stock_valuation_account=book["category"][0].id)

        with as_company(b["company"].id):
            loaded = await get_model("ProductCategory").filter(id=category.id).first()
            await loaded.fetch_related("stock_valuation_account")
            self.assertEqual(loaded.stock_valuation_account.id, b["category"][0].id)
        with as_company(a["company"].id):
            self.assertEqual(loaded.stock_valuation_account.id, a["category"][0].id)
            await loaded.fetch_related("stock_valuation_account")
            self.assertEqual(loaded.stock_valuation_account.name, a["category"][0].name)

    async def test_an_account_of_another_company_is_refused_naming_the_setting(self):
        """A's stock valuation set to an account only B may use: the posting is refused
        before the entry is built, naming the account, the company and the category — not
        the generic journal-entry-line message, which said nothing the user could act on."""
        from fullfinity.engine.base import UserError
        a, b = self.books["A"], self.books["B"]
        category = (await get_model("ProductCategory").create(
            name=f"CAC Wrong {self.sfx}", costing_method="FIFO"))[0]
        with as_company(a["company"].id):
            record = await get_model("ProductCategory").filter(id=category.id).first()
            await record.update(stock_valuation_account=b["category"][0].id)
        product = (await get_model("Product").create(
            name=f"CAC wrong item {self.sfx}", track_inventory=True, tracking="None",
            category=category.id, cost_price=10.0,
        ))[0]
        variant = await get_model("ProductVariant").filter(product=product.id).first()

        with as_company(a["company"].id):
            with self.assertRaises(UserError) as caught:
                await get_model("TransferMove").record(
                    product_variant=variant, quantity=2, dest_location=a["stock"],
                    move_type="Adjustment", unit_cost=10.0, origin="CAC wrong",
                )
        message = str(caught.exception)
        self.assertIn(b["category"][0].name, message)
        self.assertIn(a["company"].name, message)
        self.assertIn(f"CAC Wrong {self.sfx}", message)
