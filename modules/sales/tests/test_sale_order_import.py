# SPDX-License-Identifier: Apache-2.0
"""End-to-end import tests for SaleOrder + its O2M lines: create with lines
(single and streamed batches) and update lines by id / identifier, add a line,
and the cross-order safety guard.

Subclasses SalesTestBase to reuse its products/customer/pricelist fixtures.
Orders are left in the default 'Quote' state so line prices remain freely editable
(SaleOrderLine._controlled_edits freezes financial fields once a line is invoiced, and
the whole line once the order is Done/Cancelled).
"""

import os
import csv as _csv
import tempfile
import uuid as _uuid

from fullfinity.modules.sales.tests.test_sales import SalesTestBase
from fullfinity.engine.base import get_model
from fullfinity.engine.api.api import (
    import_file,
    _parse_upload_to_store,
    import_batch,
    _cleanup_import_session,
)


class SaleOrderImportTest(SalesTestBase):
    # ------------------------------------------------------------------ create
    async def test_create_order_with_two_lines(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        va = self.variant_a.display_name
        vb = self.variant_b.display_name

        body = {
            "fields": [
                "contact", "company", "pricelist",
                "lines/description", "lines/product_variant", "lines/quantity", "lines/unit_price",
            ],
            "data": [
                ["Customer", "Company", "Pricelist", "Line", "Product", "Qty", "Price"],
                [self.customer.name, self.company_a.name, self.pricelist_usd.name, "Desk", va, "2", "100"],
                ["", "", "", "Chair", vb, "3", "50"],
            ],
        }
        result = await import_file("SaleOrder", body)
        assert result["summary"]["created"] == 1, result["details"]
        assert result["summary"]["errors"] == 0, result["details"]

        order = await SaleOrder.filter(contact=self.customer.id).order_by("id DESC").first()
        lines = await SaleOrderLine.filter(order=order.id).order_by("id ASC").all()
        assert len(lines) == 2, [l.description for l in lines]
        by_price = sorted(lines, key=lambda l: l.unit_price)
        assert by_price[0].unit_price == 50.0 and by_price[0].quantity == 3
        assert by_price[1].unit_price == 100.0 and by_price[1].quantity == 2
        assert order.subtotal == 350.0  # 2*100 + 3*50, pre-tax

    async def test_create_orders_streamed_in_batches(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        va = self.variant_a.display_name
        vb = self.variant_b.display_name

        fd, path = tempfile.mkstemp(suffix=".csv")
        with os.fdopen(fd, "w", newline="") as f:
            w = _csv.writer(f)
            w.writerow(["Customer", "Company", "Pricelist", "Line", "Product", "Qty", "Price"])
            # Order 1 with two lines (continuation row), order 2 with one line.
            w.writerow([self.customer.name, self.company_a.name, self.pricelist_usd.name, "A1", va, "1", "10"])
            w.writerow(["", "", "", "A2", vb, "2", "20"])
            w.writerow([self.customer_b.name, self.company_a.name, self.pricelist_usd.name, "B1", va, "1", "30"])
        token = _uuid.uuid4().hex
        fields = [
            "contact", "company", "pricelist",
            "lines/description", "lines/product_variant", "lines/quantity", "lines/unit_price",
        ]
        try:
            _parse_upload_to_store(path, ".csv", token)
            created = 0
            offset = 0
            # batch_size=1 record -> forces each order (incl. its continuation line) to
            # be its own batch, proving groups aren't split.
            while True:
                res = await import_batch(
                    "SaleOrder", token, {"fields": fields, "offset": offset, "batch_size": 1}
                )
                created += res["summary"]["created"]
                offset = res["next_offset"]
                if res["done"]:
                    break
            assert created == 2
            o2 = await SaleOrder.filter(contact=self.customer_b.id).order_by("id DESC").first()
            assert o2 is not None
            assert len(await SaleOrderLine.filter(order=o2.id).all()) == 1
        finally:
            _cleanup_import_session(token)
            os.remove(path)

    # ------------------------------------------------------------------ update
    async def test_update_line_unit_price_by_id(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await self._create_order_with_lines([
            {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            {"product_variant": self.variant_b.id, "quantity": 1, "unit_price": 50.0},
        ])
        lines = await SaleOrderLine.filter(order=order.id).order_by("id ASC").all()
        target, other = lines[0], lines[1]

        body = {
            "fields": ["name", "company", "lines/id", "lines/unit_price"],
            "data": [["Order", "Company", "Line ID", "Price"],
                     [order.name, self.company_a.name, str(target.id), "123"]],
            # An order number identifies an order only WITHIN its company — each company
            # numbers its own, so two may hold SO-2026-00001 and matching on the number
            # alone is ambiguous. The importer refuses that rather than picking one.
            "match_fields": ["name", "company"],
        }
        result = await import_file("SaleOrder", body)
        assert result["summary"]["updated"] == 1, result["details"]
        assert result["summary"]["errors"] == 0, result["details"]
        assert (await SaleOrderLine.filter(id=target.id).first()).unit_price == 123.0
        assert (await SaleOrderLine.filter(id=other.id).first()).unit_price == 50.0  # untouched

    async def test_update_line_unit_price_by_identifier(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.customer, company=self.company_a, pricelist=self.pricelist_usd
        )
        line = await SaleOrderLine.create(
            order=order.id, display_type="Product", description="L",
            product_variant=self.variant_a.id, quantity=1, unit_price=10.0, identifier="zzq_soline_ident_1",
        )
        body = {
            "fields": ["name", "company", "lines/identifier", "lines/unit_price"],
            "data": [["Order", "Company", "LineIdent", "Price"],
                     [order.name, self.company_a.name, "zzq_soline_ident_1", "99"]],
            "match_fields": ["name", "company"],
        }
        result = await import_file("SaleOrder", body)
        assert result["summary"]["updated"] == 1, result["details"]
        assert (await SaleOrderLine.filter(id=line.id).first()).unit_price == 99.0

    async def test_update_edits_existing_line_and_adds_new_line(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await self._create_order_with_lines([
            {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
        ])
        existing = (await SaleOrderLine.filter(order=order.id).all())[0]
        vb = self.variant_b.display_name

        body = {
            "fields": ["name", "company", "lines/id", "lines/product_variant", "lines/description", "lines/quantity", "lines/unit_price"],
            "data": [
                ["Order", "Company", "Line ID", "Product", "Desc", "Qty", "Price"],
                [order.name, self.company_a.name, str(existing.id), "", "", "", "77"],  # edit existing (id set)
                ["", "", "", vb, "Added Line", "2", "20"],                              # new line (no id -> create)
            ],
            "match_fields": ["name", "company"],
        }
        result = await import_file("SaleOrder", body)
        assert result["summary"]["updated"] == 1, result["details"]
        lines = await SaleOrderLine.filter(order=order.id).order_by("id ASC").all()
        assert len(lines) == 2, [l.description for l in lines]
        assert (await SaleOrderLine.filter(id=existing.id).first()).unit_price == 77.0
        added = await SaleOrderLine.filter(order=order.id, description="Added Line").first()
        assert added is not None and added.unit_price == 20.0

    async def test_cannot_edit_line_belonging_to_another_order(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order_a = await self._create_order_with_lines([
            {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
        ])
        line_a = (await SaleOrderLine.filter(order=order_a.id).all())[0]
        order_b = await SaleOrder.create(
            contact=self.customer, company=self.company_a, pricelist=self.pricelist_usd
        )
        # Try to edit order A's line under order B -> rejected by the ORM.
        body = {
            "fields": ["name", "lines/id", "lines/unit_price"],
            "data": [["Order", "Line ID", "Price"], [order_b.name, str(line_a.id), "5"]],
            "match_fields": ["name"],
        }
        result = await import_file("SaleOrder", body)
        assert result["summary"]["errors"] == 1, result["details"]
        # Order A's line price is unchanged.
        assert (await SaleOrderLine.filter(id=line_a.id).first()).unit_price == 100.0
