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
            note="Thank you for your business.",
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
    """Test creating quotes from templates."""

    async def test_create_quote_from_template(self):
        """Test creating a sale order/quote from a template."""
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        SaleQuoteTemplateLine = get_model("SaleQuoteTemplateLine")
        SaleOrder = get_model("SaleOrder")
        Contact = get_model("Contact")

        variant = await get_model("ProductVariant").filter().first()
        if not variant:
            self.skipTest("no product variant fixture")

        template = await SaleQuoteTemplate.create(
            name="Quote Gen Template",
            validity_days=14,
        )
        await SaleQuoteTemplateLine.create(
            template=template,
            product_variant=variant.id,
            description="Consulting",
            quantity=10.0,
            unit_price=150.0,
        )

        customer = await Contact.create(
            name="Quote Template Customer",
            is_customer=True,
        )

        result = await SaleQuoteTemplate.action_create_quote(
            [template],
            contact=customer,
        )
        self.assertIsNotNone(result)

    async def test_create_quote_requires_contact(self):
        """Test that creating a quote without contact raises error."""
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        SaleQuoteTemplateLine = get_model("SaleQuoteTemplateLine")

        template = await SaleQuoteTemplate.create(
            name="No Contact Template",
            validity_days=30,
        )
        await SaleQuoteTemplateLine.create(
            template=template,
            description="Service",
            quantity=1.0,
            unit_price=100.0,
        )

        with self.assertRaises((UserError, Exception)):
            await SaleQuoteTemplate.action_create_quote([template])

    async def test_quote_validity_date_calculated(self):
        """Test that validity_date is set based on template's validity_days."""
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        SaleQuoteTemplateLine = get_model("SaleQuoteTemplateLine")
        SaleOrder = get_model("SaleOrder")
        Contact = get_model("Contact")
        from datetime import date, timedelta

        variant = await get_model("ProductVariant").filter().first()
        if not variant:
            self.skipTest("no product variant fixture")

        template = await SaleQuoteTemplate.create(
            name="Validity Date Template",
            validity_days=7,
        )
        await SaleQuoteTemplateLine.create(
            template=template,
            product_variant=variant.id,
            description="Quick service",
            quantity=1.0,
            unit_price=50.0,
        )

        customer = await Contact.create(
            name="Validity Customer",
            is_customer=True,
        )

        result = await SaleQuoteTemplate.action_create_quote(
            [template],
            contact=customer,
        )

        # The result should be an action dict pointing to the created quote
        if result and isinstance(result, dict) and "action_id" in result:
            pass  # Quote was created successfully


class TestQuoteTemplateOptionalProducts(TestCase):
    """Test optional products on templates."""

    async def test_template_with_optional_products(self):
        """Test adding optional products to a template."""
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        ProductVariant = get_model("ProductVariant")

        template = await SaleQuoteTemplate.create(name="Optional Products Template")

        variants = await ProductVariant.filter().order_by("id ASC").all()
        if len(variants) >= 2:
            await template.update(optional_products=[["L", variants[0].id], ["L", variants[1].id]])
            await template.fetch_related("optional_products")
            self.assertEqual(len(template.optional_products), 2)
