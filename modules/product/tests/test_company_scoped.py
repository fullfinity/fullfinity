# SPDX-License-Identifier: Apache-2.0
"""
Company-scoped pricing fields on Product.

Product.cost_price / sale_price are company_scoped (JSONB): each company stores
an independent value on the same product record. These tests live in the product
module (not core) because Product is owned by product since the catalog extraction.

Run with:
    ./fullfinity-server -c config.yaml -db <db> test --module product
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx


class TestProductCompanyScoped(TestCase):
    """company_scoped fields (JSONB) store independent values per company."""

    async def setUp(self):
        Company = get_model("Company")
        Currency = get_model("Currency")

        self.company_a = await Company.filter(identifier="test_company_a").first()
        if not self.company_a:
            usd = await Currency.filter(name="USD").first()
            self.company_a = await Company.create(
                name="Test Company A",
                identifier="test_company_a",
                currency=usd,
            )

        self.company_b = await Company.filter(identifier="test_company_b").first()
        if not self.company_b:
            eur = await Currency.filter(name="EUR").include_archived().first()
            if not eur:
                eur = await Currency.create(name="EUR", symbol="€", rounding=0.01)
            self.company_b = await Company.create(
                name="Test Company B",
                identifier="test_company_b",
                currency=eur,
            )

    async def test_cost_price_differs_per_company(self):
        """cost_price stores a separate value for each company."""
        Product = get_model("Product")
        # Shared product (no company) so it's visible under both company contexts;
        # company_scoped cost_price then stores an independent value per company.
        product = await Product.create(
            name="Multi-Company Cost Test Product",
            track_inventory=True,
            company=None,
        )

        env = env_ctx.get()
        original_company_ids = env.active_company_ids
        try:
            env.active_company_ids = [self.company_a.id]
            await product.update(cost_price=100.0)
            env.active_company_ids = [self.company_b.id]
            await product.update(cost_price=150.0)

            # Capture each company's value immediately after the scoped re-fetch
            # (a single identity-mapped instance re-hydrates its company_scoped
            # fields for whatever company is active at read time).
            env.active_company_ids = [self.company_a.id]
            cost_a = float((await Product.filter(id=product.id).first()).cost_price)
            env.active_company_ids = [self.company_b.id]
            cost_b = float((await Product.filter(id=product.id).first()).cost_price)

            self.assertAlmostEqual(cost_a, 100.0, places=2)
            self.assertAlmostEqual(cost_b, 150.0, places=2)
            self.assertNotEqual(cost_a, cost_b)
        finally:
            env.active_company_ids = original_company_ids

    async def test_sale_price_differs_per_company(self):
        """sale_price stores a separate value for each company."""
        Product = get_model("Product")
        # Shared product (no company) — visible under both company contexts.
        product = await Product.create(
            name="Multi-Company Sale Price Test",
            track_inventory=False,
            company=None,
        )

        env = env_ctx.get()
        original_company_ids = env.active_company_ids
        try:
            env.active_company_ids = [self.company_a.id]
            await product.update(sale_price=200.0)
            env.active_company_ids = [self.company_b.id]
            await product.update(sale_price=250.0)

            env.active_company_ids = [self.company_a.id]
            sale_a = float((await Product.filter(id=product.id).first()).sale_price)
            env.active_company_ids = [self.company_b.id]
            sale_b = float((await Product.filter(id=product.id).first()).sale_price)

            self.assertAlmostEqual(sale_a, 200.0, places=2)
            self.assertAlmostEqual(sale_b, 250.0, places=2)
        finally:
            env.active_company_ids = original_company_ids


class TestCompanyScopedFkPrefetch(TestCase):
    """Regression: prefetching a company-scoped M2O when the field is missing from
    _data (e.g. a partially-loaded / identity-map instance) must read the JSONB
    column, not a non-existent "<field>_id" column."""

    async def test_reload_company_scoped_fk_does_not_use_id_column(self):
        Product = get_model("Product")
        Currency = get_model("Currency")

        currency = await Currency.filter().first()
        self.assertIsNotNone(currency)

        product = await Product.create(name="CS FK Prefetch", currency=currency)

        # Simulate an instance loaded without the company-scoped currency column
        # in _data — this is the state that triggered the prefetch-reload branch
        # and previously crashed with: column "currency_id" does not exist.
        product._data.pop("currency", None)

        await product.fetch_related("currency")

        self.assertIsNotNone(product.currency)
        self.assertEqual(product.currency.id, currency.id)
