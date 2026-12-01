# SPDX-License-Identifier: Apache-2.0
"""
Sale Quote Template Tests

Tests for:
- Template creation with lines
- Optional products (M2M)
- Quote creation from template
- Validity days calculation
- Line tax copying
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestQuoteTemplateCreation(TestCase):
    """Test quote template creation."""

    async def test_create_basic_template(self):
        """Test creating a basic quote template."""
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")

        template = await SaleQuoteTemplate.create(
            name="Standard Quote",
            validity_days=30,
        )
        self.assertIsNotNone(template.id)
        self.assertEqual(template.validity_days, 30)

    async def test_template_with_terms(self):
        """Test template with terms and conditions."""
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")

        template = await SaleQuoteTemplate.create(
            name="Terms Quote",
            validity_days=15,
            terms_conditions="Payment due within 30 days.",
        )
        self.assertEqual(template.terms_conditions, "Payment due within 30 days.")

    async def test_default_validity(self):
        """Test default validity days is 30."""
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")

        template = await SaleQuoteTemplate.create(name="Default Validity Test")
        self.assertEqual(template.validity_days, 30)


class TestQuoteTemplateLines(TestCase):
    """Test quote template lines."""

    async def test_create_template_with_lines(self):
        """Test creating a template with product lines."""
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        SaleQuoteTemplateLine = get_model("SaleQuoteTemplateLine")
        ProductVariant = get_model("ProductVariant")

        template = await SaleQuoteTemplate.create(name="Lines Template")

        variant = await ProductVariant.filter().first()
        if not variant:
            # Create line without product
            line = await SaleQuoteTemplateLine.create(
                template=template,
                description="Custom Service",
                quantity=1.0,
                unit_price=500.0,
            )
        else:
            line = await SaleQuoteTemplateLine.create(
                template=template,
                product_variant=variant,
                description="Product Line",
                quantity=2.0,
                unit_price=100.0,
            )

        await template.fetch_related("lines")
        self.assertEqual(len(template.lines), 1)

    async def test_product_change_sets_uom_via_form_path(self):
        """Reproduces the quote-template UoM bug through the real form path.

        The frontend sends a combo selection as a partial dict
        ({"id", "display_name"}), so Model.new() builds a *partial* variant whose
        `product` (and therefore product.uom) is unknown. on_product_change must
        resolve the UoM and the result must serialize without raising
        RelationshipError on the unhydrated uom relation."""
        from fullfinity.engine.utils import serialize

        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        SaleQuoteTemplateLine = get_model("SaleQuoteTemplateLine")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        UoM = get_model("UoM")

        uom = await UoM.filter().first()
        if not uom:
            self.skipTest("no uom fixture")
        product = await Product.create(name="Repro Widget", uom=uom.id, sale_price=10.0)
        variant = await ProductVariant.filter(product=product.id).first()
        if not variant:
            variant = await ProductVariant.create(product=product.id, name="Repro Widget")
        await variant.get_display_name()

        template = await SaleQuoteTemplate.create(name="Repro Template")

        # Exactly what the UI-effect endpoint does: build the line from form vals
        # where product_variant arrives as a partial combo dict.
        vals = {
            "template": {"id": template.id},
            "description": "",
            "quantity": 1.0,
            "unit_price": 0.0,
            "product_variant": {
                "id": variant.id,
                "display_name": variant.display_name,
                "product": {"id": product.id, "display_name": "Repro Widget"},
            },
            "uom": None,
        }
        line = await SaleQuoteTemplateLine.new(vals, init_mode=False)
        line, fields = await line.trigger_ui_effects("product_variant")

        # self.uom must be a concrete value, never an unhydrated LazyRelation
        # (which is what caused "Field 'uom' on Product not fetched" at serialize).
        from fullfinity.engine.models import LazyRelation

        self.assertFalse(isinstance(line._data.get("uom"), LazyRelation))

        # And it must serialize without raising.
        result = await serialize(line, list(fields) + ["uom"])
        self.assertIsNotNone(result.get("uom"), "uom missing from serialized effect result")
        self.assertEqual(result["uom"].get("id"), uom.id)

    async def test_section_and_note_lines(self):
        """Test section and note display types."""
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        SaleQuoteTemplateLine = get_model("SaleQuoteTemplateLine")

        template = await SaleQuoteTemplate.create(name="Section Note Template")

        section = await SaleQuoteTemplateLine.create(
            template=template,
            display_type="Section",
            description="Services Section",
            sequence=10,
        )
        note = await SaleQuoteTemplateLine.create(
            template=template,
            display_type="Note",
            description="Additional notes here.",
            sequence=20,
        )

        self.assertEqual(section.display_type, "Section")
        self.assertEqual(note.display_type, "Note")


class TestQuoteCreationFromTemplate(TestCase):
    """The template's Create Quote button opens a new quote started from the template.

    It used to create the quote itself and demand a customer the template form had no
    way to supply, so the button failed every time it was clicked.
    """

    async def _template(self, name, unit_price=150.0, validity_days=14):
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        SaleQuoteTemplateLine = get_model("SaleQuoteTemplateLine")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        product = await Product.create(name=f"{name} Product", track_inventory=False, sale_price=80.0)
        variant = await ProductVariant.filter(product=product.id).first()
        template = await SaleQuoteTemplate.create(name=name, validity_days=validity_days)
        await SaleQuoteTemplateLine.create(
            template=template,
            product_variant=variant.id,
            description=f"{name} line",
            quantity=2.0,
            unit_price=unit_price,
        )
        return template, variant

    async def _new_quote_from(self, action):
        """What the client does with the action: open the new-record form with its ctx,
        whose defaulted fields run their effects (`_apply_ui_effect`, init mode)."""
        SaleOrder = get_model("SaleOrder")
        ctx = action.get("ctx") or {}
        order = await SaleOrder.new({"lines": []}, ctx=ctx)
        order, _fields = await order.trigger_ui_effects("quote_template")
        return order

    async def test_button_needs_no_customer(self):
        """Clicked with no customer in hand, the button answers with a new-quote form."""
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        template, _variant = await self._template("Button Template")

        action = await SaleQuoteTemplate.action_create_quote([template])

        self.assertEqual(action.get("record_id"), "new", action)
        self.assertEqual((action.get("ctx") or {}).get("default_quote_template"), template.id)

    async def test_new_quote_is_prefilled_from_template(self):
        from datetime import date, timedelta

        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        template, variant = await self._template("Prefill Template", validity_days=7)

        order = await self._new_quote_from(await SaleQuoteTemplate.action_create_quote([template]))

        self.assertEqual(order.quote_template_id, template.id)
        self.assertEqual(order.validity_date, date.today() + timedelta(days=7))
        self.assertEqual(len(order.lines or []), 1)
        line = order.lines[0]
        self.assertEqual(line.product_variant.id, variant.id)
        self.assertEqual(line.quantity, 2.0)
        self.assertAlmostEqual(line.unit_price, 150.0, places=2)

    async def test_zero_price_line_takes_current_price(self):
        """A template line left at 0 is priced at the product's current price on the
        quote's pricelist — it used to be copied onto the quote as 0."""
        SaleOrder = get_model("SaleOrder")
        Contact = get_model("Contact")
        template, variant = await self._template("Zero Price Template", unit_price=0.0)
        customer = await Contact.create(name="Zero Price Customer", is_customer=True)

        order = await SaleOrder.new({"contact": {"id": customer.id}, "quote_template": {"id": template.id}})
        order, _fields = await order.trigger_ui_effects("quote_template")

        await order.fetch_related("pricelist")
        expected = await order.pricelist.get_product_price(variant, quantity=2.0, contact=customer)
        self.assertGreater(expected, 0)
        self.assertAlmostEqual(order.lines[0].unit_price, expected, places=2)

    async def test_explicit_price_is_kept(self):
        SaleOrder = get_model("SaleOrder")
        Contact = get_model("Contact")
        template, _variant = await self._template("Explicit Price Template", unit_price=42.0)
        customer = await Contact.create(name="Explicit Price Customer", is_customer=True)

        order = await SaleOrder.new({"contact": {"id": customer.id}, "quote_template": {"id": template.id}})
        order, _fields = await order.trigger_ui_effects("quote_template")

        self.assertAlmostEqual(order.lines[0].unit_price, 42.0, places=2)


class TestApplyTemplateToOrder(TestCase):
    """Test selecting a template on a quote populates it (the on_quote_template ui-effect)."""

    async def test_selecting_template_populates_order(self):
        """Setting quote_template on a draft order rebuilds lines + terms + validity."""
        from datetime import date, timedelta

        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        SaleQuoteTemplateLine = get_model("SaleQuoteTemplateLine")
        SaleOrder = get_model("SaleOrder")
        Contact = get_model("Contact")

        variant = await get_model("ProductVariant").filter().first()
        if not variant:
            self.skipTest("no product variant fixture")

        template = await SaleQuoteTemplate.create(
            name="Apply Template",
            validity_days=21,
            terms_conditions="Net 30.",
        )
        await SaleQuoteTemplateLine.create(
            template=template,
            product_variant=variant.id,
            description="Templated line",
            quantity=3.0,
            unit_price=99.0,
        )

        customer = await Contact.create(name="Apply Template Customer", is_customer=True)

        # Mirror the form path: build the order with the template as a combo dict,
        # then fire the ui-effect the frontend triggers on selection.
        order = await SaleOrder.new({"contact": {"id": customer.id}, "quote_template": {"id": template.id}})
        order, _fields = await order.trigger_ui_effects("quote_template")

        self.assertEqual(order.terms_conditions, "Net 30.")
        self.assertEqual(order.validity_date, date.today() + timedelta(days=21))
        self.assertEqual(len(order.lines or []), 1)
        self.assertEqual(order.lines[0].description, "Templated line")
        self.assertEqual(order.lines[0].quantity, 3.0)

    async def test_selecting_template_with_taxes_computes_breakdown(self):
        """A templated line's taxes must be usable by the order's computes.

        The effect rebuilds the lines from the template, so every relation it seeds
        must carry the target's columns — the order's tax breakdown compute reads
        `tax.rate` off the line's taxes, and the line's combos need a label to render.
        A by-reference (id-only) member satisfies neither.
        """
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        SaleQuoteTemplateLine = get_model("SaleQuoteTemplateLine")
        SaleOrder = get_model("SaleOrder")
        Contact = get_model("Contact")
        Tax = get_model("Tax")

        variant = await get_model("ProductVariant").filter().first()
        if not variant:
            self.skipTest("no product variant fixture")

        tax = await Tax.create(name="Template VAT 10%", rate=10.0, applies_on="Sale")
        account = await get_model("Account").filter().first()
        if not account:
            self.skipTest("no account fixture")
        await get_model("TaxDistribution").create(
            tax=tax.id, account=account.id, refund_account=account.id, percentage=100.0
        )

        template = await SaleQuoteTemplate.create(name="Taxed Template", validity_days=10)
        line = await SaleQuoteTemplateLine.create(
            template=template,
            product_variant=variant.id,
            description="Taxed line",
            quantity=2.0,
            unit_price=100.0,
        )
        await line.update(taxes=[["link", tax.id]])

        customer = await Contact.create(name="Taxed Template Customer", is_customer=True)

        # The form posts every field it draws, the (still empty) line grid included.
        order = await SaleOrder.new(
            {"contact": {"id": customer.id}, "quote_template": {"id": template.id}, "lines": []}
        )
        order, _fields = await order.trigger_ui_effects("quote_template")

        self.assertEqual(len(order.lines or []), 1)
        self.assertEqual(len(order.lines[0].taxes or []), 1)
        # The tax's own columns must be readable off the in-memory line.
        self.assertEqual(order.lines[0].taxes[0].rate, 10.0)
        # The line's own amounts must be computed in memory, or the order's totals
        # (and the breakdown below) read zeros off a fully-priced quote.
        self.assertAlmostEqual(order.lines[0].subtotal, 200.0, places=2)
        breakdown = order.tax_breakdown or []
        self.assertEqual(len(breakdown), 1, f"expected one breakdown line, got {breakdown}")
        self.assertAlmostEqual(breakdown[0]["amount"], 20.0, places=2)

        # Every relation the effect seeded must serialize with a LABEL — an unnamed
        # {id, name: ""} stub is what makes the line's DataCombo refuse to render.
        from fullfinity.engine.utils import serialize

        payload = await serialize(order, ["lines", "lines__uom", "lines__product_variant", "lines__taxes"])
        line_payload = (payload.get("lines") or [])[0]
        for rel in ("uom", "product_variant"):
            ref = line_payload.get(rel)
            self.assertTrue(ref, f"{rel} missing from the seeded line")
            self.assertTrue(
                (ref.get("display_name") or ref.get("name")),
                f"{rel} serialized as an unnamed stub: {ref}",
            )

    async def test_template_lines_survive_when_the_form_did_not_post_lines(self):
        """An effect that builds a new order's lines must send them back even when the request
        did not post `lines`. Pinning only POSTED collections (to stop an unsaved record's
        untouched collection reading as None) dropped the effect's lines from the response;
        the unposted collection is now pinned EMPTY instead, so the effect fills it."""
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        variant = await get_model("ProductVariant").filter().first()
        if not variant:
            self.skipTest("no product variant fixture")
        template = await SaleQuoteTemplate.create(name="Unposted Lines Template", validity_days=10)
        await get_model("SaleQuoteTemplateLine").create(
            template=template, product_variant=variant.id, description="From the template",
            quantity=1.0, unit_price=5.0)
        customer = await get_model("Contact").create(name="Unposted Lines Customer", is_customer=True)

        order = await get_model("SaleOrder").new(
            {"contact": {"id": customer.id}, "quote_template": {"id": template.id}})
        order, _fields = await order.trigger_ui_effects("quote_template")

        from fullfinity.engine.utils import serialize

        payload = await serialize(order, ["lines"])
        self.assertEqual([l["description"] for l in payload.get("lines") or []], ["From the template"])

    async def test_clearing_template_is_noop(self):
        """Clearing the template leaves the order untouched (no wipe)."""
        SaleOrder = get_model("SaleOrder")
        Contact = get_model("Contact")

        customer = await Contact.create(name="Noop Customer", is_customer=True)
        order = await SaleOrder.new({"contact": {"id": customer.id}, "quote_template": None})
        order, _fields = await order.trigger_ui_effects("quote_template")
        self.assertEqual(len(order.lines or []), 0)


class TestQuoteTemplateOptionalProducts(TestCase):
    """Test optional products on templates."""

    async def test_template_optionals_reach_the_quote(self):
        """Add Optional Products on a quote started from a template adds the template's
        optional products — the tab used to be stored and never read."""
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        main = await Product.create(name="Tpl Main", track_inventory=False, sale_price=100.0)
        main_v = await ProductVariant.filter(product=main.id).first()
        extra = await Product.create(name="Tpl Extra", track_inventory=False, sale_price=30.0)
        extra_v = await ProductVariant.filter(product=extra.id).first()
        template = await SaleQuoteTemplate.create(name="Tpl With Optionals")
        await template.update(optional_products=[["link", extra_v.id]])

        customer = await Contact.create(name="Tpl Optionals Customer", is_customer=True)
        order = await SaleOrder.create(contact=customer, quote_template=template.id)
        await SaleOrderLine.create(
            order=order, display_type="Product", description="Main",
            product_variant=main_v, quantity=1, unit_price=100.0,
        )

        added = await order.action_add_optional_products()
        self.assertEqual(added, 1)
        line = await SaleOrderLine.filter(order=order.id, product_variant=extra_v.id).first()
        self.assertIsNotNone(line)
        await order.fetch_related("pricelist")
        expected = await order.pricelist.get_product_price(extra_v, quantity=1.0, contact=customer)
        self.assertAlmostEqual(line.unit_price, expected, places=2)

    async def test_template_with_optional_products(self):
        """Test adding optional products to a template."""
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        ProductVariant = get_model("ProductVariant")

        template = await SaleQuoteTemplate.create(name="Optional Products Template")

        variants = await ProductVariant.filter().order_by("id ASC").all()
        if len(variants) >= 2:
            await template.update(optional_products=[["link", variants[0].id], ["link", variants[1].id]])
            await template.fetch_related("optional_products")
            self.assertEqual(len(template.optional_products), 2)
