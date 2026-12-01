# SPDX-License-Identifier: Apache-2.0
"""Tests for the carrier interface (shipping_carrier).

Covers the provider-agnostic surface with no carrier installed: the base hook
defaults, and the enabled-integration discovery helpers.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module shipping_carrier
"""

import httpx

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.testing import TestCase


def _http_error(status, body=None):
    """An httpx failure shaped like the one a carrier raises."""
    request = httpx.Request("POST", "https://carrier.example/rates")
    response = httpx.Response(status, json=body if body is not None else {}, request=request)
    return httpx.HTTPStatusError("boom", request=request, response=response)


class TestShippingInterfaceDefaults(TestCase):
    """Base hooks are safe no-ops until a provider overrides them."""

    async def test_base_capability_probes(self):
        Integration = get_model("Integration")
        integ = await Integration.create(name="Bare Shipping", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"))
        integ = await Integration.filter(id=integ.id).prefetch_related("module").first()
        self.assertFalse(await integ.supports_shipping())
        self.assertEqual(await integ.carrier_services(), [])
        self.assertFalse(await integ.supports_address_validation())

    async def test_base_hooks_raise_not_implemented(self):
        Integration = get_model("Integration")
        integ = await Integration.create(name="Bare Shipping 2", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"))
        integ = await Integration.filter(id=integ.id).prefetch_related("module").first()
        with self.assertRaises(NotImplementedError):
            await integ.get_rates({})
        with self.assertRaises(NotImplementedError):
            await integ.create_label({}, "svc")


class TestShippingDiscovery(TestCase):
    """available_shipping_integrations / shipping_integration_for reflect the
    company-scoped `enabled` flag and the Shipping category."""

    async def test_only_enabled_shipping_integrations_returned(self):
        Integration = get_model("Integration")
        integ = await Integration.create(name="Disabled Carrier", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"))

        found = await Integration.available_shipping_integrations()
        self.assertNotIn(integ.id, [i.id for i in found])

        await integ.update(enabled=True)
        found = await Integration.available_shipping_integrations()
        self.assertIn(integ.id, [i.id for i in found])

        resolved = await Integration.shipping_integration_for(integration_id=integ.id)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.id, integ.id)

    async def test_non_shipping_category_excluded(self):
        Integration = get_model("Integration")
        integ = await Integration.create(name="Payment Thing", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments"))
        await integ.update(enabled=True)
        found = await Integration.available_shipping_integrations()
        self.assertNotIn(integ.id, [i.id for i in found])


class TestCarrierErrors(TestCase):
    """A carrier saying "no" must arrive as something the user can act on.

    Left alone an httpx error is an unhandled 500 — the traceback modal names
    `raise_for_status` and a URL, which says nothing about the API key being wrong.
    These are the messages that replace it, and which repair each one points at.
    """

    async def _integration(self, name="Test Carrier"):
        Integration = get_model("Integration")
        integ = await Integration.create(name=name, integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"))
        return await Integration.filter(id=integ.id).prefetch_related("module").first()

    async def test_a_rejected_credential_says_so(self):
        integ = await self._integration("Creds Carrier")
        message = integ._carrier_error_message(_http_error(401))

        self.assertIn("Creds Carrier", message)
        self.assertIn("credentials", message.lower())
        # And it points at the specific settings to check, including the sandbox trap.
        self.assertIn("Shipping Mode", message)
        self.assertNotIn("raise_for_status", message)

    async def test_a_rejected_shipment_points_at_the_shipment(self):
        integ = await self._integration("Shipment Carrier")
        message = integ._carrier_error_message(_http_error(422))
        self.assertIn("addresses", message.lower())

    async def test_the_carriers_own_reason_is_included(self):
        integ = await self._integration("Detail Carrier")
        message = integ._carrier_error_message(
            _http_error(400, {"detail": "Postal code is not valid for the destination country."})
        )
        self.assertIn("Postal code is not valid", message)

    async def test_a_list_of_reasons_is_summarized(self):
        """A bad address can produce dozens of field errors; the toast stays readable."""
        integ = await self._integration("Verbose Carrier")
        body = {"additionalDetails": [f"Problem {i}" for i in range(30)]}
        message = integ._carrier_error_message(_http_error(400, body))

        self.assertIn("Problem 0", message)
        self.assertIn("more", message)
        self.assertNotIn("Problem 29", message)

    async def test_an_unreachable_carrier_is_a_user_error(self):
        """The network failing is not a bug to show a traceback for."""
        integ = await self._integration("Offline Carrier")
        with self.assertRaises(UserError):
            # No route to a reserved-for-documentation host, so httpx raises a transport error.
            await integ.carrier_request("GET", "https://192.0.2.1/rates", timeout=0.3)


class TestCarrierServiceSync(TestCase):
    """Service levels are synced from the provider, never typed by hand."""

    async def _integration(self, name):
        Integration = get_model("Integration")
        integ = await Integration.create(name=name, integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"))
        return await Integration.filter(id=integ.id).prefetch_related("module").first()

    async def _sync(self, integration, services):
        Integration = type(integration)
        original = Integration.carrier_services

        async def _services(self):
            return services

        Integration.carrier_services = _services
        try:
            return await get_model("CarrierService").sync_for(integration)
        finally:
            Integration.carrier_services = original

    async def test_services_become_pickable_records(self):
        CarrierService = get_model("CarrierService")
        integ = await self._integration("Sync Carrier")

        count = await self._sync(integ, [{"code": "P", "name": "Express Worldwide"},
                                         {"code": "N", "name": "Domestic Express"}])
        self.assertEqual(count, 2)

        services = await CarrierService.filter(integration=integ.id).all()
        self.assertEqual({s.code: s.name for s in services},
                         {"P": "Express Worldwide", "N": "Domestic Express"})

    async def test_resyncing_renames_in_place(self):
        """A provider updating its catalog must not duplicate what methods point at."""
        CarrierService = get_model("CarrierService")
        integ = await self._integration("Rename Carrier")

        await self._sync(integ, [{"code": "P", "name": "Express"}])
        original = await CarrierService.filter(integration=integ.id, code="P").first()

        await self._sync(integ, [{"code": "P", "name": "Express Worldwide"}])

        services = await CarrierService.filter(integration=integ.id).all()
        self.assertEqual(len(services), 1, "re-syncing must not duplicate a service")
        self.assertEqual(services[0].id, original.id)
        self.assertEqual(services[0].name, "Express Worldwide")

    async def test_a_withdrawn_service_is_archived_not_deleted(self):
        """A shipping method may still name it, and a shipped delivery certainly does."""
        CarrierService = get_model("CarrierService")
        integ = await self._integration("Withdraw Carrier")

        await self._sync(integ, [{"code": "P", "name": "Express"}, {"code": "OLD", "name": "Retired"}])
        await self._sync(integ, [{"code": "P", "name": "Express"}])

        live = await CarrierService.filter(integration=integ.id).all()
        self.assertEqual([s.code for s in live], ["P"])

        retired = await CarrierService.filter(integration=integ.id, code="OLD").include_archived().first()
        self.assertIsNotNone(retired, "a withdrawn service must survive as an archived record")
        self.assertFalse(retired.active)


class TestSaleOrderShipment(TestCase):
    """The order-side shipment payload — the input every live rate quote is built from.

    Rating a quote reads each line's variant to weigh it, and the lines come off the
    order unfetched, so this exercises the whole `_build_shipment` traversal rather
    than the parcel arithmetic alone.
    """

    async def _order(self, weight=2.5, qty=3.0):
        Contact = get_model("Contact")
        Currency = get_model("Currency")
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Carrier Quote PL", currency=currency)

        contact = await Contact.create(name="Carrier Quote Customer", city="Berlin", zip="10115")
        order = await SaleOrder.create(contact=contact.id, pricelist=pricelist.id)

        product = await Product.create(name="Carrier Quote Widget", track_inventory=True, weight=weight)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Carrier Quote Line",
            product_variant=variant.id,
            quantity=qty,
            unit_price=40.0,
        )
        # Re-read the order the way the wizard does, so nothing arrives pre-fetched.
        return await SaleOrder.filter(id=order.id).first()

    async def test_shipment_weighs_the_ordered_variants(self):
        order = await self._order(weight=2.5, qty=3.0)

        shipment = await order._build_shipment()
        parcels = shipment["packages"]

        self.assertEqual(len(parcels), 1)
        self.assertAlmostEqual(parcels[0]["weight"], 7.5, places=2)
        self.assertAlmostEqual(parcels[0]["value"], 120.0, places=2)
        self.assertEqual(shipment["ship_to"]["zip"], "10115")

    async def test_weightless_order_still_rates_a_parcel(self):
        """A carrier will not quote a zero-weight parcel, so the floor applies."""
        order = await self._order(weight=0.0, qty=2.0)

        parcels = (await order._build_shipment())["packages"]

        self.assertEqual(len(parcels), 1)
        self.assertAlmostEqual(parcels[0]["weight"], 1.0, places=2)


class TestWizardQuotePreview(TestCase):
    """The Add Shipping dialog quotes the carrier on selection.

    Before this, a live-rate method priced at 0.00 in the dialog and the first sight
    of a real number was a line on the order after Apply — there was no way to look
    before committing, and a carrier refusing surfaced as a traceback.
    """

    async def _wizard(self, order, method):
        AddShippingWizard = get_model("AddShippingWizard")
        wizard = await AddShippingWizard.new({"order": order.id, "shipping_method": method.id})
        return wizard

    async def _order_and_method(self, free_over=0.0, order_total=200.0):
        Contact = get_model("Contact")
        Currency = get_model("Currency")
        Integration = get_model("Integration")
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        ShippingMethod = get_model("ShippingMethod")

        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Quote Preview PL", currency=currency)
        contact = await Contact.create(name="Quote Preview Customer")
        order = await SaleOrder.create(contact=contact.id, pricelist=pricelist.id)

        goods = await Product.create(name="Quote Preview Goods", track_inventory=True)
        variant = await get_model("ProductVariant").filter(product=goods.id).first()
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="Quote Preview Line",
            product_variant=variant.id, quantity=1, unit_price=order_total,
        )

        integ = await Integration.create(name="Preview Carrier", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"))
        product = await Product.create(name="Quote Preview Delivery")
        method = await ShippingMethod.create(
            name="Preview Live", delivery_type="Live Carrier Rate", product=product.id,
            shipping_integration=integ.id, free_over=free_over,
        )
        order = await SaleOrder.filter(id=order.id).first()
        method = await ShippingMethod.filter(id=method.id).first()
        return order, method

    async def _with_rate(self, order, result, fn):
        """Stand in for the carrier quote — the seam the preview calls."""
        SaleOrder = type(order)
        original = SaleOrder._resolve_live_rate

        async def _resolve(self, method):
            if isinstance(result, Exception):
                raise result
            return result

        SaleOrder._resolve_live_rate = _resolve
        try:
            return await fn()
        finally:
            SaleOrder._resolve_live_rate = original

    async def test_the_dialog_reports_the_live_price_and_service(self):
        order, method = await self._order_and_method()
        wizard = await self._wizard(order, method)

        await self._with_rate(order, (24.5, "P", "Express Worldwide"),
                              wizard.on_shipping_method_change)

        self.assertAlmostEqual(wizard.shipping_price, 24.5, places=2)
        self.assertIn("Express Worldwide", wizard.carrier_quote)

    async def test_a_refusing_carrier_is_reported_in_the_dialog(self):
        """A failed quote is what the user opened the dialog to find out — it belongs
        on screen, not in a traceback, and not blocking the dialog."""
        order, method = await self._order_and_method()
        wizard = await self._wizard(order, method)

        await self._with_rate(
            order,
            UserError("Preview Carrier: the carrier rejected these credentials."),
            wizard.on_shipping_method_change,
        )

        self.assertEqual(wizard.shipping_price, 0.0)
        self.assertIn("credentials", wizard.carrier_quote)

    async def test_free_shipping_still_says_what_the_carrier_charged(self):
        """0.00 with no explanation reads as a broken quote."""
        order, method = await self._order_and_method(free_over=50.0, order_total=200.0)
        wizard = await self._wizard(order, method)

        await self._with_rate(order, (31.0, "P", "Express Worldwide"),
                              wizard.on_shipping_method_change)

        self.assertEqual(wizard.shipping_price, 0.0)
        self.assertIn("31.00", wizard.carrier_quote)
        self.assertIn("free", wizard.carrier_quote.lower())


class TestLabelDelivery(TestCase):
    """Generating a label has to HAND OVER the label.

    Storing it in a field on the record and reporting a tracking number reads as the
    label never having been produced — which is exactly how it was reported.
    """

    async def _delivery(self):
        Company = get_model("Company")
        Integration = get_model("Integration")
        Location = get_model("Location")
        Transfer = get_model("Transfer")
        TransferType = get_model("TransferType")
        Warehouse = get_model("Warehouse")

        company = await Company.create(name="Label Co")
        src = await Location.create(name="Label Src", location_type="Storage")
        dst = await Location.create(name="Label Dst", location_type="Customer")
        warehouse = await Warehouse.create(name="Label WH", code="LBLWH", company=company)
        tt = await TransferType.create(
            name="Label Out", code="LBLOUT", direction="Outbound", move_type="Delivery",
            warehouse=warehouse, default_source_location=src, default_dest_location=dst,
        )
        integration = await Integration.create(name="Label Carrier", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"))
        await integration.update(enabled=True)
        transfer = await Transfer.create(
            transfer_type=tt.id, warehouse=warehouse.id, source_location=src.id,
            dest_location=dst.id, company=company.id, shipping_integration=integration.id,
        )
        return await Transfer.filter(id=transfer.id).first()

    async def _with_label(self, transfer, label, fn):
        Integration = type(await get_model("Integration").filter(id=transfer.shipping_integration_id).first())
        original = Integration.create_label

        async def _create_label(self, shipment, service):
            return label

        Integration.create_label = _create_label
        try:
            return await fn()
        finally:
            Integration.create_label = original

    async def test_the_label_is_handed_to_the_user(self):
        transfer = await self._delivery()
        result = await self._with_label(
            transfer,
            {"tracking_number": "TRK123", "label_data": "QkFTRTY0", "label_format": "PDF",
             "cost": 12.5, "carrier_shipment_id": "TRK123"},
            transfer.action_buy_shipping_label,
        )

        self.assertEqual(result["type"], "file_download")
        self.assertEqual(result["content"], "QkFTRTY0")
        self.assertEqual(result["mimetype"], "application/pdf")
        self.assertIn("TRK123", result["message"])
        # The tracking number and cost just changed behind the dialog.
        self.assertTrue(result["reload"])

    async def test_the_label_is_filed_on_the_record(self):
        """A download is gone when the tab closes, and the warehouse prints from another
        machine — so it is posted to the delivery's messages too."""
        transfer = await self._delivery()
        await self._with_label(
            transfer,
            {"tracking_number": "TRK456", "label_data": "QkFTRTY0", "label_format": "PDF",
             "cost": 9.0, "carrier_shipment_id": "TRK456"},
            transfer.action_buy_shipping_label,
        )

        messages = await get_model("Message").filter(model="Transfer", document=transfer.id).all()
        self.assertTrue(messages, "the label must be posted to the delivery's messages")
        attachments = await get_model("Attachment").filter(model="Transfer", record=transfer.id).all()
        self.assertTrue(any(a.name.endswith(".pdf") for a in attachments))

    async def test_a_carrier_that_returns_no_label_still_reports(self):
        """Some carriers book a shipment without returning a document — that is a result,
        not a silence."""
        transfer = await self._delivery()
        result = await self._with_label(
            transfer,
            {"tracking_number": "TRK789", "label_data": "", "cost": 4.0},
            transfer.action_buy_shipping_label,
        )
        self.assertEqual(result["type"], "notify")
        self.assertIn("TRK789", result["message"])

    async def test_a_thermal_label_keeps_its_own_type(self):
        """A ZPL label downloaded as application/pdf opens as garbage."""
        transfer = await self._delivery()
        result = await self._with_label(
            transfer,
            {"tracking_number": "TRK999", "label_data": "Xlha", "label_format": "ZPL"},
            transfer.action_buy_shipping_label,
        )
        self.assertEqual(result["mimetype"], "text/plain")
        self.assertTrue(result["filename"].endswith(".zpl"))


class TestShipmentParcels(TestCase):
    """A transfer's parcels: real boxes once packed, an estimate from the packs before."""

    async def _delivery(self, name, packaging=None, qty=24.0, unit_weight=0.5):
        Company = get_model("Company")
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")
        Warehouse = get_model("Warehouse")

        company = await Company.create(name=f"Ship Co {name}")
        src = await Location.create(name=f"Ship Src {name}", location_type="Storage")
        dst = await Location.create(name=f"Ship Dst {name}", location_type="Customer")
        warehouse = await Warehouse.create(name=f"Ship WH {name}", code=f"SH{abs(hash(name)) % 9999}", company=company)
        tt = await TransferType.create(
            name=f"Ship Out {name}",
            code=f"SHOUT{abs(hash(name)) % 9999}",
            direction="Outbound",
            move_type="Delivery",
            warehouse=warehouse,
            default_source_location=src,
            default_dest_location=dst,
        )
        if packaging is not None:
            await packaging.fetch_related("product")
            product = packaging.product
            await product.update(weight=unit_weight)
        else:
            product = await Product.create(name=f"Ship Product {name}", track_inventory=True, weight=unit_weight)
        variant = await ProductVariant.filter(product=product).first()

        transfer = await Transfer.create(
            transfer_type=tt.id, warehouse=warehouse.id, source_location=src.id, dest_location=dst.id, company=company.id
        )
        await TransferPlan.create(
            transfer=transfer.id,
            product_variant=variant.id,
            quantity=qty,
            packaging=packaging.id if packaging else None,
            packaging_qty=(qty / (packaging.qty or 1)) if packaging else 0.0,
        )
        return transfer, variant, src, dst

    async def test_unpacked_transfer_estimates_one_parcel_per_pack(self):
        """Ordered in cases → rated as that many cases, at the case's dimensions."""
        from fullfinity.modules.shipping_carrier.models._shipment_helpers import build_shipment_from_transfer

        PackageType = get_model("PackageType")
        Product = get_model("Product")
        ProductPackaging = get_model("ProductPackaging")

        ptype = await PackageType.create(
            name="Ship Carton", length=40.0, width=30.0, height=25.0, base_weight=0.6
        )
        product = await Product.create(name="Ship Cased Goods", track_inventory=True, weight=0.5)
        packaging = await ProductPackaging.create(
            name="Case of 12", product=product.id, qty=12.0, package_type=ptype.id
        )
        transfer, *_ = await self._delivery("packs", packaging=packaging, qty=24.0, unit_weight=0.5)

        shipment = await build_shipment_from_transfer(transfer)
        parcels = shipment["packages"]

        # 24 units / 12 per case = 2 cases, each carrying its contents plus the tare.
        self.assertEqual(len(parcels), 2)
        for parcel in parcels:
            self.assertAlmostEqual(parcel["length"], 40.0, places=2)
            self.assertAlmostEqual(parcel["width"], 30.0, places=2)
            self.assertAlmostEqual(parcel["height"], 25.0, places=2)
            self.assertAlmostEqual(parcel["weight"], 12 * 0.5 + 0.6, places=2)

    async def test_unpacked_transfer_without_packaging_is_one_parcel(self):
        """No packaging → the old single dimensionless parcel, unchanged."""
        from fullfinity.modules.shipping_carrier.models._shipment_helpers import build_shipment_from_transfer

        transfer, *_ = await self._delivery("loose", qty=10.0, unit_weight=0.25)
        parcels = (await build_shipment_from_transfer(transfer))["packages"]

        self.assertEqual(len(parcels), 1)
        self.assertAlmostEqual(parcels[0]["weight"], 2.5, places=2)
        self.assertAlmostEqual(parcels[0]["length"], 0.0, places=2)

    async def test_packed_transfer_rates_the_real_boxes(self):
        """Once packed, the parcels are the packages the lines were packed into —
        this is what a scan-to-pack or Put in Pack flow writes."""
        from fullfinity.modules.shipping_carrier.models._shipment_helpers import build_shipment_from_transfer

        Package = get_model("Package")
        PackageType = get_model("PackageType")
        TransferLine = get_model("TransferLine")

        transfer, variant, src, dst = await self._delivery("packed", qty=6.0, unit_weight=1.0)
        ptype = await PackageType.create(
            name="Ship Packed Box", length=20.0, width=15.0, height=10.0, base_weight=0.4
        )
        package = await Package.create(name="PKG-SHIP-001", package_type=ptype.id)
        await TransferLine.create(
            transfer=transfer.id,
            product_variant=variant.id,
            planned_qty=6,
            done_qty=6,
            source_location=src.id,
            dest_location=dst.id,
            result_package=package.id,
        )

        transfer = await get_model("Transfer").filter(id=transfer.id).first()
        parcels = (await build_shipment_from_transfer(transfer))["packages"]

        self.assertEqual(len(parcels), 1)
        self.assertAlmostEqual(parcels[0]["length"], 20.0, places=2)
        self.assertAlmostEqual(parcels[0]["height"], 10.0, places=2)


class TestSupportsTestModeOptIn(TestCase):
    """The Mode / Sandbox URL controls are declared on Integration and shown only where a
    category opts in. Asserted here, where this category's interface is installed."""

    async def test_this_category_opts_in(self):
        Integration = get_model("Integration")
        integ = await Integration.create(
            name="Test Mode Probe (Shipping)", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping")
        )
        integ = await Integration.filter(id=integ.id).first()
        self.assertTrue(integ.supports_test_mode)

    async def test_another_category_is_untouched(self):
        """The override narrows to its own records and delegates the rest, so installing a
        carrier interface must not switch the control on for everything else."""
        Integration = get_model("Integration")
        integ = await Integration.create(
            name="Other Category Probe (Shipping)", integration_category="Communication"
        )
        integ = await Integration.filter(id=integ.id).first()
        self.assertFalse(integ.supports_test_mode)


async def _currency(code):
    return await get_model("Currency").filter(name=code).include_archived().first()


async def _rate(currency, company, rate):
    """1 `currency` = `rate` units of `company`'s currency, from long ago."""
    from datetime import date
    await get_model("CurrencyRate").create(currency=currency.id, company=company.id,
                                           date=date(2000, 1, 1), rate=rate)


class TestCarrierCurrency(TestCase):
    """A carrier bills in ITS currency: a GBP DHL account rates a EUR order in GBP. The
    number has to land in the order's (or the delivery company's) currency, converted —
    copying it across is the same amount wearing the wrong symbol."""

    async def _order(self):
        Company = get_model("Company")
        Contact = get_model("Contact")
        Integration = get_model("Integration")
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")
        SaleOrder = get_model("SaleOrder")
        ShippingMethod = get_model("ShippingMethod")

        eur, gbp = await _currency("EUR"), await _currency("GBP")
        company = await Company.create(name="Carrier FX Co", currency=eur.id)
        await _rate(gbp, company, 1.20)  # 1 GBP = 1.20 EUR
        pricelist = await Pricelist.create(name="Carrier FX PL", currency=eur.id, company=company.id)
        contact = await Contact.create(name="Carrier FX Customer")
        order = await SaleOrder.create(contact=contact.id, pricelist=pricelist.id, company=company.id,
                                       currency=eur.id)
        integ = await Integration.create(name="FX Carrier", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"))
        delivery = await Product.create(name="Carrier FX Delivery")
        method = await ShippingMethod.create(name="FX Live", delivery_type="Live Carrier Rate",
                                             product=delivery.id, shipping_integration=integ.id)
        return (await SaleOrder.filter(id=order.id).first(),
                await ShippingMethod.filter(id=method.id).first(), integ)

    async def _with_rates(self, integ, rates, fn):
        Integration = type(await get_model("Integration").filter(id=integ.id).first())
        original = Integration.get_rates

        async def _get_rates(self, shipment):
            return rates

        Integration.get_rates = _get_rates
        try:
            return await fn()
        finally:
            Integration.get_rates = original

    async def test_a_foreign_currency_quote_is_converted_to_the_order(self):
        order, method, integ = await self._order()
        price, service, _name = await self._with_rates(
            integ, [{"service": "P", "service_name": "Worldwide", "price": 50.0, "currency": "GBP"}],
            lambda: order._resolve_live_rate(method))
        self.assertEqual(service, "P")
        self.assertAlmostEqual(price, 60.0, places=2)

    async def test_the_cheapest_is_compared_in_one_currency(self):
        """30 GBP (36 EUR) is dearer than 35 EUR — compared raw it would win."""
        order, method, integ = await self._order()
        _price, service, _name = await self._with_rates(integ, [
            {"service": "GBP30", "service_name": "A", "price": 30.0, "currency": "GBP"},
            {"service": "EUR35", "service_name": "B", "price": 35.0, "currency": "EUR"},
        ], lambda: order._resolve_live_rate(method))
        self.assertEqual(service, "EUR35")

    async def test_an_unknown_currency_is_refused(self):
        order, method, integ = await self._order()
        with self.assertRaises(UserError) as caught:
            await self._with_rates(
                integ, [{"service": "P", "service_name": "W", "price": 5.0, "currency": "XQZ"}],
                lambda: order._resolve_live_rate(method))
        self.assertIn("XQZ", str(caught.exception))

    async def test_a_label_cost_is_booked_in_the_company_currency(self):
        Company = get_model("Company")
        Integration = get_model("Integration")
        Location = get_model("Location")
        Transfer = get_model("Transfer")
        TransferType = get_model("TransferType")
        Warehouse = get_model("Warehouse")

        eur, gbp = await _currency("EUR"), await _currency("GBP")
        company = await Company.create(name="Label FX Co", currency=eur.id)
        await _rate(gbp, company, 1.20)
        src = await Location.create(name="FX Src", location_type="Storage")
        dst = await Location.create(name="FX Dst", location_type="Customer")
        warehouse = await Warehouse.create(name="FX WH", code="FXWH", company=company)
        tt = await TransferType.create(
            name="FX Out", code="FXOUT", direction="Outbound", move_type="Delivery",
            warehouse=warehouse, default_source_location=src, default_dest_location=dst,
        )
        integ = await Integration.create(name="FX Label Carrier", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"))
        await integ.update(enabled=True)
        transfer = await Transfer.create(
            transfer_type=tt.id, warehouse=warehouse.id, source_location=src.id,
            dest_location=dst.id, company=company.id, shipping_integration=integ.id,
        )
        transfer = await Transfer.filter(id=transfer.id).first()
        IntegrationClass = type(await Integration.filter(id=integ.id).first())
        original = IntegrationClass.create_label

        async def _create_label(self, shipment, service):
            return {"tracking_number": "FX1", "label_data": "QkFTRTY0", "label_format": "PDF",
                    "cost": 10.0, "currency": "GBP", "carrier_shipment_id": "FX1"}

        IntegrationClass.create_label = _create_label
        try:
            await transfer.action_buy_shipping_label()
        finally:
            IntegrationClass.create_label = original
        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertAlmostEqual(transfer.shipping_cost, 12.0, places=2)


class TestCustomsDeclaration(TestCase):
    """The goods, as customs sees them: built from the delivery, checked before a label."""

    async def _international_delivery(self, hs_code="851671", origin="ITA"):
        Company = get_model("Company")
        Contact = get_model("Contact")
        Country = get_model("Country")
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")
        Warehouse = get_model("Warehouse")

        # `Country.code` is alpha-3; the shipment carries alpha-2.
        de = await Country.filter(code="DEU").first()
        us = await Country.filter(code="USA").first()
        origin_country = await Country.filter(code=origin).first() if origin else None
        company = await Company.create(name="Customs Co")
        sender = await Contact.create(name="Customs Depot", street="1 Depot Rd", city="Berlin",
                                      zip="10115", country=de.id)
        receiver = await Contact.create(name="Customs Buyer", street="5 High St", city="New York",
                                        zip="10001", country=us.id)
        src = await Location.create(name="Customs Src", location_type="Storage")
        dst = await Location.create(name="Customs Dst", location_type="Customer")
        warehouse = await Warehouse.create(name="Customs WH", code="CUWH", company=company,
                                           contact=sender.id)
        tt = await TransferType.create(
            name="Customs Out", code="CUOUT", direction="Outbound", move_type="Delivery",
            warehouse=warehouse, default_source_location=src, default_dest_location=dst,
        )
        product = await Product.create(
            name="Espresso Machine", track_inventory=True, weight=4.75,
            hs_code=hs_code, origin_country=origin_country.id if origin_country else None,
        )
        # The list price is company-scoped: set it for the company that ships.
        from fullfinity.engine.base import as_company
        with as_company(company.id):
            await product.update(sale_price=180.0)
        service = await Product.create(name="Installation", supply_type="Services")
        transfer = await Transfer.create(
            transfer_type=tt.id, warehouse=warehouse.id, source_location=src.id,
            dest_location=dst.id, company=company.id, contact=receiver.id,
        )
        for prod, qty in ((product, 2.0), (service, 1.0)):
            variant = await ProductVariant.filter(product=prod.id).first()
            await TransferPlan.create(transfer=transfer.id, product_variant=variant.id, quantity=qty)
        return await Transfer.filter(id=transfer.id).first()

    async def test_a_delivery_declares_its_goods(self):
        from fullfinity.modules.shipping_carrier.models._shipment_helpers import build_shipment_from_transfer

        transfer = await self._international_delivery()
        shipment = await build_shipment_from_transfer(transfer)
        customs = shipment["customs"]

        self.assertEqual((shipment["ship_from"]["country_code"], shipment["ship_to"]["country_code"]),
                         ("DE", "US"), "carriers take ISO alpha-2 country codes")
        self.assertTrue(customs["required"], "DE -> US crosses a customs border")
        self.assertEqual(len(customs["lines"]), 1, "a service is not declared to customs")
        line = customs["lines"][0]
        self.assertEqual((line["hs_code"], line["origin_country"]), ("851671", "IT"))
        self.assertAlmostEqual(line["quantity"], 2.0)
        self.assertAlmostEqual(line["unit_value"], 180.0, places=2)
        self.assertAlmostEqual(line["weight"], 9.5, places=2)
        self.assertEqual(customs["incoterm"], "DAP")
        self.assertTrue(customs["currency"])

    async def test_inside_the_eu_nothing_is_declared(self):
        Integration = get_model("Integration")
        integ = await Integration.create(name="Customs Probe", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"))
        shipment = {"ship_from": {"country_code": "DE"}, "ship_to": {"country_code": "FR"}}
        self.assertFalse(integ.crosses_customs_border(shipment))
        shipment["ship_to"]["country_code"] = "CH"
        self.assertTrue(integ.crosses_customs_border(shipment))

    async def test_a_line_missing_its_origin_is_refused_by_name(self):
        from fullfinity.modules.shipping_carrier.models._shipment_helpers import build_shipment_from_transfer

        transfer = await self._international_delivery(origin=None)
        shipment = await build_shipment_from_transfer(transfer)
        integ = await get_model("Integration").create(name="Customs Carrier", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"))
        with self.assertRaises(UserError) as caught:
            integ.customs_declaration(shipment)
        self.assertIn("no country of origin on Espresso Machine", str(caught.exception))

    async def test_customs_papers_are_filed_with_the_label(self):
        """A commercial invoice travels with the parcel: it is filed on the delivery beside
        the label, not dropped."""
        Integration = get_model("Integration")
        transfer = await self._international_delivery()
        integ = await Integration.create(name="Papers Carrier", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"))
        await integ.update(enabled=True)
        await transfer.update(shipping_integration=integ.id)
        IntegrationClass = type(await Integration.filter(id=integ.id).first())
        original = IntegrationClass.create_label

        async def _create_label(self, shipment, service):
            return {"tracking_number": "INT1", "label_data": "QkFTRTY0", "label_format": "PDF",
                    "carrier_shipment_id": "INT1",
                    "documents": [{"name": "commercial_invoice", "data": "SU5WT0lDRQ==", "format": "PDF"}]}

        IntegrationClass.create_label = _create_label
        try:
            await (await get_model("Transfer").filter(id=transfer.id).first()).action_buy_shipping_label()
        finally:
            IntegrationClass.create_label = original
        names = [a.name for a in await get_model("Attachment").filter(model="Transfer", record=transfer.id).all()]
        self.assertTrue(any(n.startswith("commercial_invoice") for n in names), names)
        self.assertTrue(any(n.startswith("label_") for n in names), names)
