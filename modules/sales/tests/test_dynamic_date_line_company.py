# SPDX-License-Identifier: Apache-2.0
"""`D('today')` on a model whose company is a PATH — a sale order line's is its order's.

The line has no company column (`company` is `related_field="order__company"`, not stored),
so the query reaches each line's company through its order, the way company isolation does.
Two orders in companies 25 hours apart, each dated its own company's today: both lines are
"today", and neither is "yesterday".

Run: ./fullfinity-server -c config.yaml test --module sales -k test_dynamic_date_line_company
"""
from datetime import timedelta

from fullfinity.engine.base import as_company, company_today, get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.Q import D, Q
from fullfinity.engine.testing import TestCase


class TestDynamicDateLineCompany(TestCase):
    async def test_a_line_is_judged_on_its_orders_companys_day(self):
        Company, SaleOrder, SaleOrderLine = get_model("Company"), get_model("SaleOrder"), get_model("SaleOrderLine")
        customer = await get_model("Contact").create(name="Day Line Customer", is_customer=True)
        product = await get_model("Product").create(name="Day Line Widget", track_inventory=False, sale_price=10.0)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        env = env_ctx.get()
        selection = env.active_company_ids
        lines = []
        try:
            for zone in ("Pacific/Kiritimati", "Pacific/Pago Pago"):
                company = (await Company.create(name=f"Line Co {zone}", timezone=zone))[0]
                env.active_company_ids = set(env.active_company_ids) | {company.id}
                today = await company_today(company)
                with as_company(company.id):
                    order = await SaleOrder.create(contact=customer, company=company.id, date=today,
                                                   commitment_date=today, validity_date=today + timedelta(days=30))
                    line = await SaleOrderLine.create(order=order, display_type="Product", description="Widget",
                                                      product_variant=variant, quantity=1, unit_price=10.0)
                lines.append(line[0].id)

            async def matching(q):
                return {line.id for line in await SaleOrderLine.filter(Q(id__in=lines) & q).all()}

            dates = {line.order_date for line in await SaleOrderLine.filter(id__in=lines).all()}
            self.assertEqual(len(dates), 2, "the two orders are on different days")
            self.assertEqual(await matching(Q(order_date=D("today"))), set(lines))
            self.assertEqual(await matching(Q(order_date__lt=D("today"))), set())
            self.assertEqual(await matching(Q(order_date=D("today", days=-1))), set())
        finally:
            env.active_company_ids = selection
