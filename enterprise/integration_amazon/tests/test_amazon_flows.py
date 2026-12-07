# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Amazon flow tests — import orders, publish, push inventory — against the real ORM.

The SP-API wire layer is replaced with a fake client (patched onto `_get_client`), so
these exercise the actual ORM effects: draft sales orders + idempotent mapping, the
barcode→ASIN→needs-id identifier resolution, Amazon's rejection reasons landing on the
product, and the FBM-only / FBA-skip inventory push.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module integration_amazon
"""

from unittest.mock import patch

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError

from fullfinity.enterprise.integration_amazon.models._sp_api import AmazonSPAPIError


class FakeSPClient:
    """Records calls and returns canned SP-API payloads."""

    def __init__(self, **canned):
        self.canned = canned
        self.calls = []

    async def search_orders(self, **kwargs):
        self.calls.append(("search_orders", kwargs))
        pages = self.canned.get("pages")
        if pages:
            return pages[kwargs.get("pagination_token") or "first"]
        return self.canned.get("orders", {"orders": [], "pagination": {}})

    async def get_order(self, order_id):
        self.calls.append(("get_order", order_id))
        return self.canned.get("order", {})

    async def search_product_types(self, **kwargs):
        return self.canned.get("product_types", {"productTypes": [{"name": "PRODUCT"}]})

    async def put_listings_item(self, sku, **kwargs):
        self.calls.append(("put_listings_item", sku, kwargs))
        return self.canned.get("put_result", {"status": "ACCEPTED", "issues": []})

    async def get_listings_item(self, sku, **kwargs):
        return self.canned.get(
            "listing",
            {"summaries": [{"asin": "B00FAKEASIN"}],
             "fulfillmentAvailability": [{"fulfillmentChannelCode": "DEFAULT"}]},
        )

    async def set_fbm_quantity(self, sku, **kwargs):
        self.calls.append(("set_fbm_quantity", sku, kwargs))
        if self.canned.get("push_raises"):
            raise AmazonSPAPIError("Amazon rejected the quantity", errors=[{"message": "bad qty"}])
        return {"status": "ACCEPTED"}


class AmazonFlowBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Integration = get_model("Integration")
        cls.integration = await Integration.filter(identifier="integration_amazon").first()
        assert cls.integration is not None, "integration_amazon must be installed"
        await cls.integration.update(
            amazon_marketplace="Amazon.com — United States",
            amazon_seller_id="SELLER1",
            amazon_lwa_client_id="cid",
            amazon_lwa_client_secret="secret",
            amazon_refresh_token="Atzr|token",
            amazon_auto_confirm=False,
        )

    async def integ(self):
        return await get_model("Integration").filter(identifier="integration_amazon").first()

    def with_client(self, fake):
        async def _fake_get_client(self):
            return fake
        return patch.object(get_model("Integration"), "_get_client", _fake_get_client)

    async def make_variant(self, name, **kwargs):
        created = await get_model("ProductVariant").create(name=name, **kwargs)
        return created[0]


def _money(amount, currency="USD"):
    return {"amount": str(amount), "currencyCode": currency}


def _v2026_order(order_id, sku="AMZ-SKU-1", qty=2, item_total="39.98", currency="USD", status="UNSHIPPED",
                 item_tax=None, shipping=None, facilitator=False, recipient=None, buyer=True):
    """An order as Orders API v2026-01-01 returns it (items, buyer, recipient, proceeds)."""
    breakdowns = [{"type": "ITEM", "subtotal": _money(item_total, currency)}]
    if shipping:
        breakdowns.append({"type": "SHIPPING", "subtotal": _money(shipping, currency)})
    if item_tax:
        breakdowns.append({"type": "TAX", "subtotal": _money(item_tax, currency),
                           "detailedBreakdowns": [{"subtype": "ITEM", "value": _money(item_tax, currency)}]})
    item = {
        "orderItemId": "1",
        "quantityOrdered": qty,
        "product": {"sellerSku": sku, "title": "Imported Widget", "asin": "B000TEST",
                    "price": {"unitPrice": _money(float(item_total) / qty, currency)}},
        "proceeds": {"proceedsTotal": _money(item_total, currency), "breakdowns": breakdowns},
    }
    if facilitator:
        item["tax"] = {"taxCollections": [{"model": "MARKETPLACE_FACILITATOR", "responsibleParty": "Amazon Services, Inc."}]}
    order = {
        "orderId": order_id,
        "fulfillment": {"fulfillmentStatus": status, "fulfilledBy": "MERCHANT"},
        "orderItems": [item],
    }
    if buyer:
        order["buyer"] = {"buyerEmail": f"{order_id}@marketplace.amazon.com", "buyerName": "A. Buyer"}
    if recipient:
        order["recipient"] = {"deliveryAddress": recipient}
    return {"orders": {"orders": [order], "pagination": {}, "lastUpdatedBefore": "2026-11-23T10:00:00Z"}}


class TestImportOrders(AmazonFlowBase):
    def _order_payload(self, order_id="111-2223334-5556667"):
        return _v2026_order(order_id)

    async def test_import_creates_draft_order_and_mapping(self):
        # A known product for the SKU so the line resolves to it.
        await self.make_variant("Imported Widget", default_code="AMZ-SKU-1")
        fake = FakeSPClient(**self._order_payload("111-0000001-0000001"))
        integration = await self.integ()
        with self.with_client(fake):
            touched = await integration.import_orders()

        self.assertEqual(touched, 1)
        Mapper = get_model("IntegrationMapper")
        mapping = await Mapper.filter(model="SaleOrder", remote_id="111-0000001-0000001").first()
        self.assertIsNotNone(mapping)
        order = await get_model("SaleOrder").filter(id=int(mapping.local_id)).prefetch_related("lines").first()
        self.assertEqual(order.state, "Quote")  # draft by default — not auto-confirmed
        self.assertIn("111-0000001-0000001", order.origin)
        self.assertEqual(len(order.lines), 1)

    async def test_import_is_idempotent(self):
        await self.make_variant("Imported Widget 2", default_code="AMZ-SKU-2")
        payload = _v2026_order("111-0000002-0000002", sku="AMZ-SKU-2")
        fake = FakeSPClient(**payload)
        integration = await self.integ()
        with self.with_client(fake):
            await integration.import_orders()
            second = await integration.import_orders()
        self.assertEqual(second, 0, "an already-imported order must not be duplicated")
        orders = await get_model("SaleOrder").filter(origin__icontains="111-0000002-0000002").all()
        self.assertEqual(len(orders), 1)

    async def test_unknown_sku_creates_product(self):
        payload = _v2026_order("111-0000003-0000003", sku="BRAND-NEW-SKU")
        fake = FakeSPClient(**payload)
        integration = await self.integ()
        with self.with_client(fake):
            await integration.import_orders()
        variant = await get_model("ProductVariant").filter(default_code="BRAND-NEW-SKU").first()
        self.assertIsNotNone(variant, "an unknown SKU should materialise a product")

    async def test_auto_confirm_calls_confirm(self):
        await self.make_variant("Auto Widget", default_code="AMZ-AUTO-1")
        payload = _v2026_order("111-0000004-0000004", sku="AMZ-AUTO-1")
        integration = await self.integ()
        await integration.update(amazon_auto_confirm=True)
        integration = await self.integ()

        confirmed = {"n": 0}

        async def spy_confirm(self):
            confirmed["n"] += 1

        fake = FakeSPClient(**payload)
        with self.with_client(fake), patch.object(get_model("SaleOrder"), "action_confirm", spy_confirm):
            await integration.import_orders()
        self.assertEqual(confirmed["n"], 1)
        await integration.update(amazon_auto_confirm=False)


    async def _import_one(self, payload):
        fake = FakeSPClient(**payload)
        integration = await self.integ()
        with self.with_client(fake):
            await integration.import_orders()
        order_id = payload["orders"]["orders"][0]["orderId"]
        mapping = await get_model("IntegrationMapper").filter(model="SaleOrder", remote_id=order_id).first()
        self.assertIsNotNone(mapping, "the order was not imported")
        order = await get_model("SaleOrder").filter(id=int(mapping.local_id)).prefetch_related(
            "lines", "lines__taxes", "currency", "delivery_address", "contact").first()
        return order, fake

    async def test_us_order_books_net_price_and_clears_facilitator_tax(self):
        # US: Amazon collects and remits the sales tax (marketplace facilitator). The seller
        # books the pre-tax price and no tax of their own.
        await self.make_variant("US Widget", default_code="AMZ-US-1")
        order, fake = await self._import_one(_v2026_order(
            "111-0000005-0000005", sku="AMZ-US-1", qty=2, item_total="40.00", item_tax="3.20",
            shipping="5.00", facilitator=True))
        product_lines = [l for l in order.lines if not l.is_shipping_line]
        self.assertEqual(product_lines[0].unit_price, 20.0)
        self.assertEqual(list(product_lines[0].taxes), [])
        shipping = [l for l in order.lines if l.is_shipping_line]
        self.assertEqual(len(shipping), 1)
        self.assertEqual(shipping[0].unit_price, 5.0)
        # Orders v2026-01-01, with the request window passed as the cursor.
        self.assertEqual(fake.calls[0][0], "search_orders")

    async def test_paginated_search_follows_next_token(self):
        await self.make_variant("Paged Widget", default_code="AMZ-PAGE-1")
        first = _v2026_order("111-0000006-0000006", sku="AMZ-PAGE-1")["orders"]
        first["pagination"] = {"nextToken": "tok2"}
        second = _v2026_order("111-0000007-0000007", sku="AMZ-PAGE-1")["orders"]
        fake = FakeSPClient(pages={"first": first, "tok2": second})
        integration = await self.integ()
        with self.with_client(fake):
            touched = await integration.import_orders()
        self.assertEqual(touched, 2)
        self.assertEqual(fake.calls[1][1]["pagination_token"], "tok2")

    async def test_delivery_address_lands_on_the_order(self):
        await self.make_variant("Ship Widget", default_code="AMZ-SHIP-1")
        order, _ = await self._import_one(_v2026_order(
            "111-0000008-0000008", sku="AMZ-SHIP-1", recipient={
                "name": "Jordan Doe", "addressLine1": "1 Main St", "addressLine2": "Apt 2",
                "city": "Seattle", "stateOrRegion": "WA", "postalCode": "98101", "countryCode": "US",
            }))
        self.assertIsNotNone(order.delivery_address)
        self.assertEqual(order.delivery_address.street, "1 Main St")
        self.assertEqual(order.delivery_address.zip, "98101")
        self.assertEqual(order.delivery_address.parent_id, order.contact.id)
        # Amazon sends ISO alpha-2 and the region's own code: both must land.
        await order.delivery_address.fetch_related("country", "state")
        self.assertEqual(order.delivery_address.country.iso_alpha_2(), "US")
        self.assertEqual(order.delivery_address.state.code, "US-WA")

    async def test_order_in_a_currency_without_a_price_list_is_refused(self):
        # A EUR order must not be booked as if it were in the company's currency.
        await self.make_variant("Euro Widget", default_code="AMZ-EUR-1")
        fake = FakeSPClient(**_v2026_order("111-0000009-0000009", sku="AMZ-EUR-1", currency="XTS"))
        integration = await self.integ()
        with self.with_client(fake), self.assertRaises(UserError) as caught:
            await integration.import_orders()
        self.assertIn("XTS", str(caught.exception))

    async def test_cancelled_order_is_skipped(self):
        await self.make_variant("Cancel Widget", default_code="AMZ-CXL-1")
        fake = FakeSPClient(**_v2026_order("111-0000010-0000010", sku="AMZ-CXL-1", status="CANCELLED"))
        integration = await self.integ()
        with self.with_client(fake):
            self.assertEqual(await integration.import_orders(), 0)


class TestPublish(AmazonFlowBase):
    async def test_no_identifier_needs_id(self):
        variant = await self.make_variant("No ID Product", default_code="NOID-1")
        integration = await self.integ()
        fake = FakeSPClient()
        with self.with_client(fake):
            await integration.publish_variant(variant)
        variant = await get_model("ProductVariant").filter(id=variant.id).first()
        self.assertEqual(variant.amazon_state, "Needs ID")
        self.assertTrue(variant.amazon_issue)
        # Amazon was never called — nothing to publish without an identifier.
        self.assertFalse(any(c[0] == "put_listings_item" for c in fake.calls))

    async def test_barcode_publishes_and_captures_asin(self):
        variant = await self.make_variant("Barcoded Product", default_code="BC-1", barcode="012345678905")
        integration = await self.integ()
        fake = FakeSPClient()
        with self.with_client(fake):
            await integration.publish_variant(variant)
        variant = await get_model("ProductVariant").filter(id=variant.id).first()
        self.assertEqual(variant.amazon_state, "Listed")
        self.assertEqual(variant.amazon_asin, "B00FAKEASIN")
        self.assertEqual(variant.amazon_fulfillment, "FBM")
        self.assertTrue(variant.amazon_publish)

    async def test_amazon_rejection_lands_on_product(self):
        variant = await self.make_variant("Rejected Product", default_code="REJ-1", barcode="012345678905")
        integration = await self.integ()
        fake = FakeSPClient(
            put_result={"status": "INVALID", "issues": [
                {"severity": "ERROR", "message": "Missing required attribute: material_type"}
            ]}
        )
        with self.with_client(fake):
            await integration.publish_variant(variant)
        variant = await get_model("ProductVariant").filter(id=variant.id).first()
        self.assertEqual(variant.amazon_state, "Error")
        self.assertIn("material_type", variant.amazon_issue)

    async def test_asin_match_builds_merchant_suggested_asin(self):
        variant = await self.make_variant("ASIN Match", default_code="ASIN-1")
        variant = await get_model("ProductVariant").filter(id=variant.id).first()
        await variant.update(amazon_asin="B00MATCHME")
        integration = await self.integ()
        attrs = integration._build_listing_attributes(variant, 19.99, "PRODUCT")
        self.assertIn("merchant_suggested_asin", attrs)
        self.assertEqual(attrs["merchant_suggested_asin"][0]["value"], "B00MATCHME")
        self.assertNotIn("externally_assigned_product_identifier", attrs)
        # item_name must carry a language_tag or Amazon rejects the listing.
        self.assertEqual(attrs["item_name"][0]["language_tag"], "en_US")
        self.assertIn("value_with_tax", attrs["purchasable_offer"][0]["our_price"][0]["schedule"][0])


class TestPushInventory(AmazonFlowBase):
    async def test_fbm_pushes_computed_quantity(self):
        variant = await self.make_variant("FBM Stock", default_code="FBM-1")
        variant = await get_model("ProductVariant").filter(id=variant.id).first()
        await variant.update(amazon_publish=True, amazon_state="Listed", amazon_fulfillment="FBM")
        integration = await self.integ()

        fake = FakeSPClient()

        async def fake_avail(self, v, wh):
            return 5

        async def fake_wh(self):
            return object()

        with self.with_client(fake), \
             patch.object(get_model("Integration"), "_warehouse_available", fake_avail), \
             patch.object(get_model("Integration"), "_resolve_warehouse", fake_wh):
            pushed = await integration.push_inventory(variants=[variant])

        self.assertEqual(pushed, 1)
        push_calls = [c for c in fake.calls if c[0] == "set_fbm_quantity"]
        self.assertEqual(len(push_calls), 1)
        self.assertEqual(push_calls[0][2]["quantity"], 5)
        variant = await get_model("ProductVariant").filter(id=variant.id).first()
        self.assertEqual(variant.amazon_synced_qty, 5)

    async def test_fba_is_skipped(self):
        variant = await self.make_variant("FBA Stock", default_code="FBA-1")
        variant = await get_model("ProductVariant").filter(id=variant.id).first()
        await variant.update(amazon_publish=True, amazon_state="Listed", amazon_fulfillment="FBA")
        integration = await self.integ()

        fake = FakeSPClient()

        async def fake_wh(self):
            return object()

        with self.with_client(fake), patch.object(get_model("Integration"), "_resolve_warehouse", fake_wh):
            pushed = await integration.push_inventory(variants=[variant])

        self.assertEqual(pushed, 0)
        self.assertFalse(any(c[0] == "set_fbm_quantity" for c in fake.calls),
                         "FBA stock is Amazon-managed and must never be pushed")

    async def test_push_error_marks_product(self):
        variant = await self.make_variant("Push Fail", default_code="PF-1")
        variant = await get_model("ProductVariant").filter(id=variant.id).first()
        await variant.update(amazon_publish=True, amazon_state="Listed", amazon_fulfillment="FBM")
        integration = await self.integ()

        fake = FakeSPClient(push_raises=True)

        async def fake_avail(self, v, wh):
            return 3

        async def fake_wh(self):
            return object()

        with self.with_client(fake), \
             patch.object(get_model("Integration"), "_warehouse_available", fake_avail), \
             patch.object(get_model("Integration"), "_resolve_warehouse", fake_wh):
            await integration.push_inventory(variants=[variant])

        variant = await get_model("ProductVariant").filter(id=variant.id).first()
        self.assertEqual(variant.amazon_state, "Error")
        self.assertTrue(variant.amazon_issue)


class TestStaticHelpers(AmazonFlowBase):
    async def test_item_amounts_split_vat_out_of_an_inclusive_price(self):
        # EU: the ITEM amount includes VAT; the line's net price is the amount less its tax.
        integration = await self.integ()
        item = _v2026_order("x", qty=2, item_total="24.00", item_tax="4.00", currency="EUR")["orders"]["orders"][0]["orderItems"][0]
        amounts = integration._item_amounts(item, 2, inclusive=True)
        self.assertEqual(amounts["unit_net"], 10.0)
        self.assertEqual(amounts["unit_gross"], 12.0)
        exclusive = integration._item_amounts(item, 2, inclusive=False)
        self.assertEqual(exclusive["unit_net"], 12.0)

    async def test_jpy_listing_price_is_whole_yen(self):
        from fullfinity.enterprise.integration_amazon.models._sp_api import round_price

        self.assertEqual(round_price(999.5, "JPY"), 1000)
        self.assertIsInstance(round_price(999.5, "JPY"), int)
        self.assertEqual(round_price(19.999, "USD"), 20.0)
        # Half up, never to the even neighbour: 998.5 is 999 (Python's round() made it 998),
        # and $1.005 is 1.01 (round() read the float's binary 1.00499… as 1.00).
        self.assertEqual(round_price(998.5, "JPY"), 999)
        self.assertEqual(round_price(1.005, "USD"), 1.01)

    async def test_barcode_type_by_length(self):
        Integration = get_model("Integration")
        self.assertEqual(Integration._barcode_type("012345678905"), "upc")   # 12
        self.assertEqual(Integration._barcode_type("0123456789012"), "ean")  # 13
        self.assertEqual(Integration._barcode_type("01234567890123"), "gtin")  # 14

    async def test_marketplace_currency(self):
        integration = await self.integ()
        self.assertEqual(integration._marketplace_currency(), "USD")

    async def test_detect_fulfillment(self):
        Integration = get_model("Integration")
        fbm = {"fulfillmentAvailability": [{"fulfillmentChannelCode": "DEFAULT"}]}
        fba = {"fulfillmentAvailability": [{"fulfillmentChannelCode": "AMAZON_NA"}]}
        self.assertEqual(Integration._detect_fulfillment(fbm), "FBM")
        self.assertEqual(Integration._detect_fulfillment(fba), "FBA")
