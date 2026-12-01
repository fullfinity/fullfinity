# SPDX-License-Identifier: Apache-2.0
"""Company isolation for taxes.

Taxes are shared master records scoped to companies via the `Tax.companies` M2M (a
company adopts its country's taxes when it selects a fiscal localization). Isolation is
enforced by the `tax_company_isolation_rule` record rule — a user sees a tax only if one
of their active companies has adopted it, or it is global (adopted by no company). These
tests pin that behavior: the exact bug that motivated it was an Indian company's tax
pickers listing a US company's taxes and vice-versa.
"""

from datetime import datetime

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.Q import Q
from fullfinity.engine.utils import epoch_seconds, utc_now
import uuid


class TestTaxCompanyIsolation(TestCase):
    @classmethod
    async def setUpClass(cls):
        Company = get_model("Company")
        Tax = get_model("Tax")

        # A unique tag so these fixtures don't collide with seeded/demo taxes when the
        # de-elevated query below reads the whole (rule-filtered) Tax set.
        cls.tag = f"ISO-{epoch_seconds(utc_now())}-{uuid.uuid4().hex[:6]}"

        cls.company_a = await Company.create(name=f"Tax Iso Co A {cls.tag}")
        cls.company_b = await Company.create(name=f"Tax Iso Co B {cls.tag}")

        cls.tax_a = await Tax.create(
            name=f"Tax A {cls.tag}", rate=18.0,
            computation_method="Exclusive", applies_on="Sale",
        )
        await cls.tax_a.update(companies=[["link", cls.company_a.id]])

        cls.tax_b = await Tax.create(
            name=f"Tax B {cls.tag}", rate=7.0,
            computation_method="Exclusive", applies_on="Sale",
        )
        await cls.tax_b.update(companies=[["link", cls.company_b.id]])

        # Global tax — adopted by no company, so visible to everyone.
        cls.tax_global = await Tax.create(
            name=f"Tax Global {cls.tag}", rate=0.0,
            computation_method="Exclusive", applies_on="Both",
        )

    async def test_adoption_populates_companies_m2m(self):
        """Adopting a tax links it to the company via the FkTaxCompany junction."""
        FkTaxCompany = get_model("FkTaxCompany")
        rows = await FkTaxCompany.filter(tax__id=self.tax_a.id).all()
        self.assertEqual([r.company_id for r in rows], [self.company_a.id])

        await self.tax_a.fetch_related("companies")
        self.assertEqual([c.id for c in self.tax_a.companies], [self.company_a.id])

    async def test_isolation_predicate(self):
        """The rule's own predicate returns adopted-by-A + global for A, never B's."""
        Tax = get_model("Tax")
        visible_to_a = await Tax.filter(
            Q(companies__id__in=[self.company_a.id]) | Q(companies__isnull=True),
            name__contains=self.tag,
        ).all()
        ids = {t.id for t in visible_to_a}
        self.assertIn(self.tax_a.id, ids)
        self.assertIn(self.tax_global.id, ids)
        self.assertNotIn(self.tax_b.id, ids, "Company A must not see Company B's tax")

    async def test_record_rule_enforced_for_invoicing_user(self):
        """End-to-end: an invoicing_user with company A active sees A's tax + global,
        but NOT company B's — enforced by the record rule, not a hand-written filter."""
        Tax = get_model("Tax")
        env = type(self).env
        async with self.act_as_role("invoicing_user"):
            env.active_company_ids = [self.company_a.id]
            visible = await Tax.filter(name__contains=self.tag).all()
            ids = {t.id for t in visible}
        self.assertIn(self.tax_a.id, ids)
        self.assertIn(self.tax_global.id, ids)
        self.assertNotIn(
            self.tax_b.id, ids,
            "Record rule must hide company B's tax from a company-A invoicing user",
        )
