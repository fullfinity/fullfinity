# SPDX-License-Identifier: Apache-2.0
"""TEMPORARY: the same form-effect cost on a model the sales fix never touched."""

import time
import uuid

from fullfinity.engine.Q import Q
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestInvoiceFormCost(TestCase):
    async def test_invoice_with_many_lines(self):
        from fullfinity.engine.action_builder import process_views
        from fullfinity.engine.api.api import build_record_payload
        from fullfinity.engine.reports import convert_to_serializable, to_dict

        Currency = get_model("Currency")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductCategory = get_model("ProductCategory")
        Tax = get_model("Tax")
        Journal = get_model("Journal")
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        UiView = get_model("UiView")

        u = uuid.uuid4().hex[:6]
        usd = await Currency.filter(name="USD").first()
        company = await Company.create(name=f"Inv Co {u}", currency=usd.id)
        customer = await Contact.create(name=f"Inv Cust {u}", entity_type="Company", is_customer=True)
        cat = await ProductCategory.create(name=f"Inv Cat {u}")
        tax = await Tax.filter(Q(applies_on="Sale") | Q(applies_on="Both")).first()
        journal = await Journal.resolve_default(company.id, "Sales")
        if not journal:
            self.skipTest("no sales journal")

        products = []
        for i in range(8):
            products.append(await Product.create(
                name=f"Inv P{i} {u}", default_code=f"IV{i}{u}", sale_price=100.0 + i,
                cost_price=50.0 + i, category=cat.id, sale_allowed=True,
            ))

        doc = await FinancialDocument.create(
            contact=customer, company=company, journal=journal,
            document_type="Customer Invoice", currency=usd.id,
        )
        for i in range(120):
            line = await FinancialDocumentLine.create(
                financial_document=doc.id, display_type="Product",
                description=f"Line {i}", product=products[i % 8].id,
                quantity=1 + (i % 3), unit_price=100.0 + i,
            )
            if tax:
                await line.update(taxes=[["link", [tax.id]]])

        view = (
            await UiView.filter(model="FinancialDocument", type="Form")
            .order_by("priority ASC", "id ASC").first()
        )
        _a, fields = await process_views(view.arch, view_model="FinancialDocument", view_type="Form")
        payload = await build_record_payload("FinancialDocument", doc.id, list(fields))
        vals = convert_to_serializable(to_dict(payload))
        vals.pop("_updatable", None)
        vals["id"] = doc.id
        template = dict((vals["lines"] or [{}])[0])
        for key in ("id", "identifier", "created_date", "updated_date", "display_name"):
            template.pop(key, None)
        template["description"] = "Newly added line"
        vals["lines"] = list(vals["lines"]) + [template]

        hyd, effs = [], []
        for _ in range(4):
            t0 = time.perf_counter()
            inst = await FinancialDocument.new(dict(vals), None, ctx={})
            hyd.append((time.perf_counter() - t0) * 1000)
            t0 = time.perf_counter()
            await inst.trigger_ui_effects("lines")
            effs.append((time.perf_counter() - t0) * 1000)

        inst = await FinancialDocument.new(dict(vals), None, ctx={})
        async with self.count_queries() as q:
            await inst.trigger_ui_effects("lines")
        repeats = {}
        for stmt in q:
            repeats[stmt] = repeats.get(stmt, 0) + 1
        worst = max(repeats.values(), default=0)

        print(f"\n[inv] 120-line invoice | hydrate {min(hyd):.0f}ms | effect {min(effs):.0f}ms "
              f"| {len(q)} queries | worst repeat x{worst}")
        for stmt, c in sorted(repeats.items(), key=lambda kv: -kv[1])[:3]:
            print(f"[inv]    x{c}  {stmt[:110]}")
