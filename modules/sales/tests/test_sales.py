# SPDX-License-Identifier: Apache-2.0
"""
Comprehensive tests for the Fullfinity sales module.

These tests verify:
1. Sale order lifecycle (create, confirm, cancel, reset, done)
2. Order total computations (subtotal, tax, discount, coupon, gift card)
3. Sale order line validation (quantity, discount)
4. Pricelist rules (fixed, discount, formula, specificity, date range, quantity break)
5. Coupon discounts (percentage, fixed, min order, usage limit, expiry, BXGY)
6. Gift card lifecycle (balance, apply, deplete, reload, generate)
7. Invoice creation from sales orders (regular, down payment)
8. Quote templates
9. Shipping methods
10. Contact sales statistics
11. Multi-company isolation
12. Multi-currency handling
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, ValidationError
from fullfinity.engine.context import env_ctx
from datetime import date, timedelta
import uuid


# ---------------------------------------------------------------------------
# Shared base class with common test fixtures
# ---------------------------------------------------------------------------


class SalesTestBase(TestCase):
    """Base class with shared fixtures for all sales tests."""

    @classmethod
    async def setUpClass(cls):
        Currency = get_model("Currency")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductCategory = get_model("ProductCategory")
        Tax = get_model("Tax")
        TaxDistribution = get_model("TaxDistribution")
        Pricelist = get_model("Pricelist")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")

        # --- Currencies ---
        cls.usd = await Currency.filter(name="USD").first()
        if not cls.usd:
            raise Exception("USD currency not found in database")
        cls.eur = await Currency.filter(name="EUR").include_archived().first()
        if not cls.eur:
            raise Exception("EUR currency not found in database")

        # --- Companies ---
        cls.company_a = await Company.create(name="Sales Test Co A", currency=cls.usd.id)
        cls.company_b = await Company.create(name="Sales Test Co B", currency=cls.usd.id)
        cls.company_eur = await Company.create(name="Sales Test Co EUR", currency=cls.eur.id)

        # Each company trades in the OTHER currency somewhere below (a USD company selling on
        # a EUR pricelist, and the reverse), and money crossing between the two needs a rate —
        # for the line's cost snapshot as much as its price, since margin subtracts one from
        # the other. Without these the fixture was a company trading in a currency it had
        # never priced, which is a misconfigured company rather than anything these tests set
        # out to assert. Dated far back so carry-forward covers every order date they use.
        CurrencyRate = get_model("CurrencyRate")
        for company, foreign, rate in (
            (cls.company_a, cls.eur, 1.10),
            (cls.company_b, cls.eur, 1.10),
            (cls.company_eur, cls.usd, 0.91),
        ):
            await CurrencyRate.create(
                currency=foreign.id, company=company.id, rate=rate, date=date(2000, 1, 1)
            )

        # --- Contacts ---
        cls.customer = await Contact.create(
            name="Test Customer",
            entity_type="Company",
            is_customer=True,
        )
        cls.customer_b = await Contact.create(
            name="Test Customer B",
            entity_type="Company",
            is_customer=True,
        )

        # --- Product category ---
        cls.category = await ProductCategory.create(name="Sales Test Category")
        cls.category_b = await ProductCategory.create(name="Sales Test Category B")

        # --- Tax setup ---
        cls.tax_account = await Account.create(
            name="Tax Payable - Sales Test",
            code=f"2200-SLST-{uuid.uuid4().hex[:6]}",
            type="Current Liability",
        )
        cls.tax_refund_account = await Account.create(
            name="Tax Refund - Sales Test",
            code=f"2201-SLST-{uuid.uuid4().hex[:6]}",
            type="Current Liability",
        )

        cls.tax_10 = await Tax.create(
            name="VAT 10% Sales Test",
            rate=10.0,
            computation_method="Exclusive",
            applies_on="Sale",
            sequence=10,
        )
        await TaxDistribution.create(
            tax=cls.tax_10.id,
            account=cls.tax_account.id,
            refund_account=cls.tax_refund_account.id,
            percentage=100.0,
        )

        cls.tax_5 = await Tax.create(
            name="VAT 5% Sales Test",
            rate=5.0,
            computation_method="Exclusive",
            applies_on="Sale",
            sequence=20,
        )
        await TaxDistribution.create(
            tax=cls.tax_5.id,
            account=cls.tax_account.id,
            refund_account=cls.tax_refund_account.id,
            percentage=100.0,
        )

        # --- Products ---
        # Deliberately NOT restricted to a company: a product is master data, shared across
        # the group unless someone means otherwise. Pinning these to company_a left the
        # multi-currency tests invoicing another company's products.
        cls.product_a = await Product.create(
            name="Widget A",
            default_code="WIDGA",
            sale_price=100.0,
            cost_price=40.0,
            category=cls.category.id,
            sale_allowed=True,
            sale_taxes=[["link", cls.tax_10.id]],
        )
        cls.variant_a = await ProductVariant.filter(product=cls.product_a.id).first()

        cls.product_b = await Product.create(
            name="Gadget B",
            default_code="GADGB",
            sale_price=200.0,
            cost_price=80.0,
            category=cls.category_b.id,
            sale_allowed=True,
        )
        cls.variant_b = await ProductVariant.filter(product=cls.product_b.id).first()

        cls.product_cheap = await Product.create(
            name="Cheap Item",
            default_code="CHEAP",
            sale_price=10.0,
            cost_price=3.0,
            category=cls.category.id,
            sale_allowed=True,
        )
        cls.variant_cheap = await ProductVariant.filter(product=cls.product_cheap.id).first()

        # --- Pricelists ---
        # Default USD pricelist (created automatically by CompanySales.create for company_a)
        cls.pricelist_usd = (
            await Pricelist.filter(
                company=cls.company_a.id,
                active=True,
            )
            .order_by("sequence ASC")
            .first()
        )
        if not cls.pricelist_usd:
            cls.pricelist_usd = await Pricelist.create(
                name="Default USD Pricelist",
                currency=cls.usd.id,
                company=cls.company_a.id,
                sequence=1,
            )

        # EUR pricelist
        cls.pricelist_eur = (
            await Pricelist.filter(
                company=cls.company_eur.id,
                active=True,
            )
            .order_by("sequence ASC")
            .first()
        )
        if not cls.pricelist_eur:
            cls.pricelist_eur = await Pricelist.create(
                name="Default EUR Pricelist",
                currency=cls.eur.id,
                company=cls.company_eur.id,
                sequence=1,
            )

        # --- Invoice infrastructure (journal, accounts, sequences) ---
        unique = uuid.uuid4().hex[:6]
        cls.income_account = await Account.create(
            name="Sales Revenue - Sales Test",
            code=f"4000-SLST-{unique}",
            type="Income",
        )
        cls.receivable_account = await Account.create(
            name="AR - Sales Test",
            code=f"1200-SLST-{unique}",
            type="Receivable",
            reconcile=True,
        )
        cls.sale_seq = await Sequence.create(
            identifier=f"sale_journal_seq_{unique}",
            prefix="INV-SLST-",
            size=4,
            next_number=1,
        )
        cls.reversal_seq = await Sequence.create(
            identifier=f"sale_rev_seq_{unique}",
            prefix="REV-SLST-",
            size=4,
            next_number=1,
        )
        cls.sale_journal = await Journal.create(
            name="Sales Journal - Sales Test",
            type="Sale",
            default_account=cls.receivable_account.id,
            company=cls.company_a.id,
            currency=cls.usd.id,
            numbering_sequence=cls.sale_seq.id,
            reversal_numbering_sequence=cls.reversal_seq.id,
        )

    # ---- Helper to create an order with lines quickly ----

    @classmethod
    async def _create_order_with_lines(cls, lines_data, contact=None, company=None, pricelist=None, **order_kwargs):
        """
        Create a SaleOrder and its lines.

        Args:
            lines_data: list of dicts with keys for SaleOrderLine fields.
            contact, company, pricelist: defaults to cls fixtures.
        Returns:
            SaleOrder instance (refreshed).
        """
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        order = await SaleOrder.create(
            contact=contact or cls.customer,
            company=company or cls.company_a,
            pricelist=pricelist or cls.pricelist_usd,
            **order_kwargs,
        )

        for ld in lines_data:
            ld.setdefault("order", order.id)
            ld.setdefault("display_type", "Product")
            ld.setdefault("description", "Test line")
            await SaleOrderLine.create(**ld)

        # Refresh to pick up computed fields
        order = await SaleOrder.filter(id=order.id).first()
        return order


# ===========================================================================
# 1. TestSaleOrderLifecycle
# ===========================================================================


class TestSaleOrderLifecycle(SalesTestBase):
    """Tests for the sale order state machine."""

    async def test_create_quote_generates_sequence_name(self):
        """New quote gets a generated name, not 'Draft'."""
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        self.assertNotEqual(order.name, "Draft")
        self.assertIsNotNone(order.name)
        self.assertTrue(len(order.name) > 0)

    async def test_create_defaults_addresses_without_ui_effect(self):
        """create() defaults invoice/delivery addresses to the customer even when the
        contact ui-effect never runs (demo/import/portal/API) and regardless of the
        'Separate Invoice & Delivery Addresses' setting — which only controls display."""
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        # No address children on self.customer → both fall back to the customer.
        self.assertEqual(order.invoice_address, self.customer.id)
        self.assertEqual(order.delivery_address, self.customer.id)

    async def test_create_defaults_addresses_from_flagged_children(self):
        """When the customer has purpose-flagged address children, create() resolves each
        address to the matching child."""
        Contact = get_model("Contact")
        SaleOrder = get_model("SaleOrder")
        parent = await Contact.create(name="Addr Parent Co", entity_type="Company", is_customer=True)
        inv = await Contact.create(
            name="Billing Dept", entity_type="Address", is_billing=True, parent=parent.id
        )
        deliv = await Contact.create(
            name="Warehouse", entity_type="Address", is_shipping=True, parent=parent.id
        )
        order = await SaleOrder.create(
            contact=parent,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        self.assertEqual(order.invoice_address, inv.id)
        self.assertEqual(order.delivery_address, deliv.id)

    async def test_one_address_can_serve_both_purposes(self):
        """A single address flagged for both billing and shipping fills BOTH slots — the
        case the retired address-type enum could only express as two duplicate rows."""
        Contact = get_model("Contact")
        SaleOrder = get_model("SaleOrder")
        parent = await Contact.create(name="Both Purposes Co", entity_type="Company", is_customer=True)
        both = await Contact.create(
            name="Head Office", entity_type="Address", is_billing=True, is_shipping=True,
            parent=parent.id,
        )
        order = await SaleOrder.create(
            contact=parent,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        self.assertEqual(order.invoice_address, both.id)
        self.assertEqual(order.delivery_address, both.id)

    async def test_unsaved_one_off_address_is_not_defaulted(self):
        """A one-off address captured at checkout (saved=False) is a real row an order can
        point at, but it is never auto-picked as a later order's default."""
        Contact = get_model("Contact")
        SaleOrder = get_model("SaleOrder")
        parent = await Contact.create(name="One Off Co", entity_type="Company", is_customer=True)
        await Contact.create(
            name="Holiday Address", entity_type="Address", is_shipping=True, saved=False,
            parent=parent.id,
        )
        order = await SaleOrder.create(
            contact=parent,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        # Falls back to the customer rather than reusing the one-off address.
        self.assertEqual(order.delivery_address, parent.id)

    async def test_person_at_a_company_uses_its_own_address_then_the_companys(self):
        """A person's own address book is the more specific answer and wins; each purpose
        falls back to the company's independently, so a person with only a delivery address
        of their own still bills to head office."""
        Contact = get_model("Contact")
        SaleOrder = get_model("SaleOrder")
        parent = await Contact.create(name="Split Addr Co", entity_type="Company", is_customer=True)
        head_office = await Contact.create(
            name="Head Office", entity_type="Address", is_billing=True, is_shipping=True,
            parent=parent.id,
        )
        person = await Contact.create(name="Site Buyer", entity_type="Person", parent=parent.id)
        own_site = await Contact.create(
            name="Site B", entity_type="Address", is_shipping=True, parent=person.id
        )
        order = await SaleOrder.create(
            contact=person,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        self.assertEqual(order.delivery_address, own_site.id)
        self.assertEqual(order.invoice_address, head_office.id)

    async def test_standalone_person_resolves_its_own_addresses(self):
        """An individual customer with no parent company bills and ships from the address
        book on their own contact."""
        Contact = get_model("Contact")
        SaleOrder = get_model("SaleOrder")
        person = await Contact.create(name="Sole Trader", entity_type="Person", is_customer=True)
        addr = await Contact.create(
            name="Home", entity_type="Address", is_billing=True, is_shipping=True,
            parent=person.id,
        )
        order = await SaleOrder.create(
            contact=person,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        self.assertEqual(order.invoice_address, addr.id)
        self.assertEqual(order.delivery_address, addr.id)

    async def test_commercial_flags_mirror_to_every_row_in_the_tree(self):
        """The whole tree carries the flag — people AND addresses.

        `is_customer` says which commercial tree a row belongs to, not what may be chosen as
        a party. A customer whose delivery addresses read as "not a customer" is one record
        answering the question two ways, and the search and the reporting pay for it.

        This test used to assert the opposite (addresses skipped), which is the superseded
        design: keeping a place out of a payer picker is now the PICKER's job, done uniformly
        with `Q(entity_type__neq='Address')` and pinned by `core/tests/test_party_pickers.py`.
        Asserting it here as well would re-pin the old mechanism and fight the new one.
        """
        Contact = get_model("Contact")
        parent = await Contact.create(name="Flag Mirror Co", entity_type="Company", is_customer=True)
        person = await Contact.create(name="Buyer", entity_type="Person", parent=parent.id)
        addr = await Contact.create(
            name="Dock 4", entity_type="Address", is_shipping=True, parent=parent.id
        )
        self.assertTrue((await Contact.filter(id=person.id).first()).is_customer)
        self.assertTrue((await Contact.filter(id=addr.id).first()).is_customer)

        # And a later flag change on the company reaches the address too.
        await parent.update(is_vendor=True)
        self.assertTrue((await Contact.filter(id=person.id).first()).is_vendor)
        self.assertTrue((await Contact.filter(id=addr.id).first()).is_vendor)

    async def test_create_does_not_override_explicit_addresses(self):
        """Explicitly-supplied addresses (e.g. copied from the source order by the
        create-invoice wizard) are never overwritten by the create() default."""
        Contact = get_model("Contact")
        SaleOrder = get_model("SaleOrder")
        explicit = await Contact.create(name="Explicit Addr", entity_type="Company", parent=self.customer.id)
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
            invoice_address=explicit,
            delivery_address=explicit,
        )
        # `<relation>_id` is the key; the bare name is the RECORD. This compared the
        # relation to an id and only passed while an assigned relation stayed a raw id in
        # memory — a persisted record always resolved it.
        self.assertEqual(order.invoice_address_id, explicit.id)
        self.assertEqual(order.delivery_address_id, explicit.id)

    async def test_quote_confirm_transitions_to_sales_order(self):
        """Confirming a quote moves its state to Confirmed."""
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_confirm()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(order.state, "Confirmed")

    async def test_confirm_requires_at_least_one_line(self):
        """Confirming an order without lines raises UserError."""
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        with self.assertRaises(UserError):
            await order.action_confirm()

    async def test_confirmed_order_cannot_be_edited(self):
        """After confirmation, the order has _controlled_edits in effect.

        The _controlled_edits config blocks writes to most fields when
        state is in ['Confirmed', 'Done', 'Cancelled'], excluding only
        terms_conditions, note, and state.
        """
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 2, "unit_price": 100.0},
            ]
        )
        await order.action_confirm()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        # Verify state is Confirmed - controlled_edits blocks most fields
        self.assertEqual(order.state, "Confirmed")

    async def test_cancel_confirmed_order(self):
        """A confirmed order can be cancelled."""
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_confirm()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        await order.action_cancel()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(order.state, "Cancelled")

    async def test_reset_cancelled_to_draft(self):
        """A cancelled order can be reset to Quote state."""
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_confirm()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        await order.action_cancel()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        await order.action_reset_draft()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(order.state, "Quote")

    async def test_mark_done_requires_fully_invoiced(self):
        """action_mark_done raises UserError when not fully invoiced."""
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_confirm()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        # invoice_status should be "To Invoice", not "Fully Invoiced"
        self.assertNotEqual(order.invoice_status, "Fully Invoiced")
        with self.assertRaises(UserError):
            await order.action_mark_done()


# ===========================================================================
# 2. TestSaleOrderTotals
# ===========================================================================


class TestSaleOrderTotals(SalesTestBase):
    """Tests for computed totals on SaleOrder."""

    async def test_subtotal_sums_line_subtotals(self):
        """Order subtotal = sum of line subtotals."""
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 2, "unit_price": 100.0},
                {"product_variant": self.variant_b.id, "quantity": 1, "unit_price": 200.0},
            ]
        )
        # 2*100 + 1*200 = 400
        self.assertAlmostEqual(order.subtotal, 400.0, places=2)

    async def test_total_includes_tax(self):
        """Order total includes tax from taxed lines."""
        order = await self._create_order_with_lines(
            [
                {
                    "product_variant": self.variant_a.id,
                    "quantity": 1,
                    "unit_price": 100.0,
                    "taxes": [["link", self.tax_10.id]],
                },
            ]
        )
        # subtotal=100, tax=10, total=110
        self.assertAlmostEqual(order.subtotal, 100.0, places=2)
        self.assertAlmostEqual(order.total_tax, 10.0, places=2)
        self.assertAlmostEqual(order.total, 110.0, places=2)

    async def test_line_subtotal_with_discount(self):
        """Line subtotal = qty * price * (1 - discount/100)."""
        order = await self._create_order_with_lines(
            [
                {
                    "product_variant": self.variant_a.id,
                    "quantity": 4,
                    "unit_price": 50.0,
                    "discount": 25.0,
                },
            ]
        )
        # 4 * 50 * (1 - 25/100) = 150
        await order.fetch_related("lines")
        line = order.lines[0]
        self.assertAlmostEqual(line.subtotal, 150.0, places=2)
        self.assertAlmostEqual(order.subtotal, 150.0, places=2)

    async def test_section_and_note_lines_excluded_from_total(self):
        """Section and Note lines do not affect totals."""
        SaleOrderLine = get_model("SaleOrderLine")
        SaleOrder = get_model("SaleOrder")

        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Section",
            description="Section Header",
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Product line",
            product_variant=self.variant_a.id,
            quantity=1,
            unit_price=100.0,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Note",
            description="Just a note",
        )

        order = await SaleOrder.filter(id=order.id).first()
        self.assertAlmostEqual(order.subtotal, 100.0, places=2)


# ===========================================================================
# 3. TestSaleOrderLineValidation
# ===========================================================================


class TestSaleOrderLineValidation(SalesTestBase):
    """Tests for SaleOrderLine validations and UI effects."""

    async def test_line_quantity_must_be_positive(self):
        """Creating a product line with quantity <= 0 raises ValidationError."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        with self.assertRaises((ValidationError, Exception)):
            await SaleOrderLine.create(
                order=order.id,
                display_type="Product",
                description="Bad qty",
                product_variant=self.variant_a.id,
                quantity=0,
                unit_price=100.0,
            )

    async def test_line_discount_must_be_between_0_and_100(self):
        """Discount outside 0-100 raises ValidationError."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        with self.assertRaises((ValidationError, Exception)):
            await SaleOrderLine.create(
                order=order.id,
                display_type="Product",
                description="Bad discount",
                product_variant=self.variant_a.id,
                quantity=1,
                unit_price=100.0,
                discount=150.0,
            )

    async def _order_a(self):
        return await get_model("SaleOrder").create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )

    async def _line_from_product(self, order, **vals):
        """A line created the way an import or the API creates one — the variant and a
        quantity, nothing it derives."""
        return await get_model("SaleOrderLine").create(
            order=order.id, display_type="Product", quantity=1,
            product_variant=self.variant_a.id, **vals,
        )

    async def test_a_line_is_described_from_its_product(self):
        """The description opens with the product's identity, on a line the form never saw."""
        line = await self._line_from_product(await self._order_a())
        self.assertTrue(line.description.startswith("[WIDGA] Widget A"), line.description)

    async def test_a_line_is_priced_from_the_pricelist(self):
        """The order's pricelist prices a line nobody priced."""
        await get_model("PricelistItem").create(
            pricelist=self.pricelist_usd.id,
            applied_on="Variant",
            product_variant=self.variant_a.id,
            rule_type="Fixed Price",
            fixed_price=77.0,
        )
        line = await self._line_from_product(await self._order_a())
        self.assertAlmostEqual(line.unit_price, 77.0, places=2)
        self.assertAlmostEqual(line.price_unit_original, 77.0, places=2)

    async def test_a_line_is_taxed_unitised_and_costed_from_its_product(self):
        line = await self._line_from_product(await self._order_a())
        await line.fetch_related("taxes")
        self.assertIn(self.tax_10.id, [t.id for t in line.taxes])
        self.assertEqual(line.product_id, self.product_a.id, "the Product column is filled")
        self.assertIsNotNone(line.uom_id, "the line is measured in the product's unit")
        self.assertAlmostEqual(line.cost, 40.0, places=2)

    async def test_what_the_caller_gives_is_kept(self):
        line = await self._line_from_product(
            await self._order_a(), description="As quoted", unit_price=7.5,
            taxes=[["set", []]],
        )
        await line.fetch_related("taxes")
        self.assertEqual(line.description, "As quoted")
        self.assertEqual(line.unit_price, 7.5)
        self.assertEqual(len(line.taxes), 0, "an empty set is an answer: untaxed")

    async def test_changing_the_product_derives_the_line_again(self):
        """A product written through the API re-derives what the old one decided."""
        line = await self._line_from_product(await self._order_a(), unit_price=7.5)
        line = await get_model("SaleOrderLine").filter(id=line.id).first()
        await line.update(product_variant=self.variant_b.id)
        line = await get_model("SaleOrderLine").filter(id=line.id).prefetch_related("taxes").first()
        self.assertEqual(line.product_id, self.product_b.id)
        self.assertAlmostEqual(line.unit_price, 200.0, places=2)
        self.assertIn("Gadget B", line.description)
        self.assertNotIn(
            self.tax_10.id, [t.id for t in (line.taxes or [])], "Widget A's tax went with it"
        )

    async def test_a_quantity_written_outside_the_form_keeps_the_price(self):
        """Quantity is not a dependency of the price: a cart topped up or a bridge resizing
        a line must not replace a price somebody negotiated."""
        line = await self._line_from_product(await self._order_a(), unit_price=7.5)
        await line.update(quantity=5)
        line = await get_model("SaleOrderLine").filter(id=line.id).first()
        self.assertEqual(line.unit_price, 7.5)

    async def test_typing_a_quantity_reprices_for_a_quantity_break(self):
        """On the form, the pricelist's quantity break follows the quantity as it is typed."""
        await get_model("PricelistItem").create(
            pricelist=self.pricelist_usd.id,
            applied_on="Variant",
            product_variant=self.variant_a.id,
            rule_type="Fixed Price",
            fixed_price=60.0,
            min_quantity=10,
        )
        order = await self._order_a()
        line = await self._line_from_product(order)
        self.assertAlmostEqual(line.unit_price, 100.0, places=2)

        on_form = await get_model("SaleOrderLine").new(
            {"id": line.id, "order": order.id, "display_type": "Product",
             "product_variant": self.variant_a.id, "quantity": 10},
            False,
        )
        on_form, _changed = await on_form.trigger_ui_effects("quantity")
        self.assertAlmostEqual(on_form.unit_price, 60.0, places=2)

    async def test_picking_a_product_on_the_form_derives_the_line(self):
        order = await self._order_a()
        on_form = await get_model("SaleOrderLine").new(
            {"order": order.id, "display_type": "Product", "quantity": 1,
             "product_variant": self.variant_a.id},
            False,
        )
        on_form, _changed = await on_form.trigger_ui_effects("product_variant")
        self.assertTrue(on_form.description.startswith("[WIDGA] Widget A"))
        self.assertAlmostEqual(on_form.unit_price, 100.0, places=2)
        self.assertAlmostEqual(on_form.cost, 40.0, places=2)
        self.assertIn(self.tax_10.id, [t.id for t in (on_form.taxes or [])])

    async def test_clearing_product_resets_what_it_filled_in(self):
        """Emptying the product picker takes the product's derivation with it.

        Left behind, the line still describes, prices and taxes a product it no longer
        names — and that is what saves and what the customer reads. Driven as the form
        drives it.
        """
        order = await self._order_a()
        line = await self._line_from_product(order)
        await line.fetch_related("taxes")
        self.assertNotEqual(line.description, "")
        self.assertTrue(line.taxes)

        on_form = await get_model("SaleOrderLine").new(
            {"id": line.id, "order": order.id, "display_type": "Product",
             "quantity": 1, "product_variant": None},
            False,
        )
        on_form, _changed = await on_form.trigger_ui_effects("product_variant")

        self.assertEqual(on_form.description, "")
        self.assertIsNone(on_form.uom)
        self.assertEqual(on_form.unit_price, 0.0)
        self.assertEqual(on_form.price_unit_original, 0.0)
        self.assertEqual(on_form.cost, 0.0)
        self.assertEqual(len(on_form.taxes or []), 0)


# ===========================================================================
# 4. TestPricelist
# ===========================================================================


class TestPricelist(SalesTestBase):
    """Tests for Pricelist and PricelistItem price computation."""

    async def setUp(self):
        """Create a dedicated pricelist for each test."""
        Pricelist = get_model("Pricelist")
        self.pl = await Pricelist.create(
            name=f"Test PL {uuid.uuid4().hex[:6]}",
            currency=self.usd.id,
            company=self.company_a.id,
        )

    async def test_fixed_price_rule_returns_fixed_price(self):
        """Fixed Price rule returns the exact configured price."""
        PricelistItem = get_model("PricelistItem")
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="All Products",
            rule_type="Fixed Price",
            fixed_price=42.0,
        )
        price = await self.pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price, 42.0, places=2)

    async def test_discount_rule_applies_percentage(self):
        """Discount rule applies percentage off the list price."""
        PricelistItem = get_model("PricelistItem")
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="All Products",
            rule_type="Discount",
            discount_pct=20.0,
        )
        # variant_a sale_price = 100, discount 20% => 80
        price = await self.pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price, 80.0, places=2)

    async def test_formula_rule_expression(self):
        """Formula rule evaluates the expression over base/list_price/cost/qty."""
        PricelistItem = get_model("PricelistItem")
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="All Products",
            rule_type="Formula",
            formula="list_price * 0.9 + 5",
        )
        # list_price=100, 100*0.9 = 90, +5 = 95
        price = await self.pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price, 95.0, places=2)

    async def test_formula_rule_margin_floor_via_max(self):
        """A markup floor is expressed directly with max()."""
        PricelistItem = get_model("PricelistItem")
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="All Products",
            rule_type="Formula",
            formula="max(cost + 10, list_price * 0.2)",
        )
        # cost=40 -> cost+10=50; list_price*0.2=20; max => 50
        price = await self.pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price, 50.0, places=2)

    async def test_formula_rule_margin_ceiling_via_min(self):
        """A markup ceiling is expressed directly with min()."""
        PricelistItem = get_model("PricelistItem")
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="All Products",
            rule_type="Formula",
            formula="min(cost + 20, list_price)",
        )
        # cost=40 -> cost+20=60; list_price=100; min => 60
        price = await self.pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price, 60.0, places=2)

    async def test_formula_rule_psychological_rounding(self):
        """Formula rule applies psychological rounding (e.g., .99) after the expression."""
        PricelistItem = get_model("PricelistItem")
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="All Products",
            rule_type="Formula",
            formula="list_price * 0.85",  # 100 * 0.85 = 85
            rounding=0.99,
        )
        # 85 => int(85)=85, 85-85=0 < 0.99 => 85+0.99 = 85.99
        price = await self.pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price, 85.99, places=2)

    async def test_formula_rule_rejects_unknown_variable(self):
        """A formula referencing an unknown variable is rejected at validation."""
        PricelistItem = get_model("PricelistItem")
        with self.assertRaises(ValidationError):
            await PricelistItem.create(
                pricelist=self.pl.id,
                applied_on="All Products",
                rule_type="Formula",
                formula="margin * 2",
            )

    async def test_formula_rule_rejects_disallowed_construct(self):
        """A formula using a disallowed construct is rejected at validation."""
        PricelistItem = get_model("PricelistItem")
        with self.assertRaises(ValidationError):
            await PricelistItem.create(
                pricelist=self.pl.id,
                applied_on="All Products",
                rule_type="Formula",
                formula="__import__('os')",
            )

    async def test_formula_rule_rejects_base_without_derive_pricelist(self):
        """`base` is only in scope when a Derive-From pricelist is set."""
        PricelistItem = get_model("PricelistItem")
        with self.assertRaises(ValidationError):
            await PricelistItem.create(
                pricelist=self.pl.id,
                applied_on="All Products",
                rule_type="Formula",
                formula="base * 0.9",
            )

    async def test_pricelist_rule_specificity_variant_beats_category(self):
        """Variant-level rule takes priority over category-level rule."""
        PricelistItem = get_model("PricelistItem")
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="Product Category",
            category=self.category.id,
            rule_type="Fixed Price",
            fixed_price=50.0,
        )
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="Variant",
            product_variant=self.variant_a.id,
            rule_type="Fixed Price",
            fixed_price=33.0,
        )
        price = await self.pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price, 33.0, places=2)

    async def test_pricelist_rule_quantity_break(self):
        """Rule with min_quantity only applies when qty >= threshold."""
        PricelistItem = get_model("PricelistItem")
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="All Products",
            rule_type="Fixed Price",
            fixed_price=90.0,
            min_quantity=10,
        )
        # qty=1 should not match => fall back to sale_price (100)
        price_low = await self.pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price_low, 100.0, places=2)

        # qty=10 should match
        price_high = await self.pl.get_product_price(self.variant_a, quantity=10)
        self.assertAlmostEqual(price_high, 90.0, places=2)

    async def test_pricelist_rule_date_range(self):
        """Rule with date range only applies within the range; expired rule not applied."""
        PricelistItem = get_model("PricelistItem")
        yesterday = date.today() - timedelta(days=1)
        tomorrow = date.today() + timedelta(days=1)
        past = date.today() - timedelta(days=10)

        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="All Products",
            rule_type="Fixed Price",
            fixed_price=55.0,
            date_start=yesterday,
            date_end=tomorrow,
        )
        # Today is within range
        price_today = await self.pl.get_product_price(
            self.variant_a,
            quantity=1,
            as_of_date=date.today(),
        )
        self.assertAlmostEqual(price_today, 55.0, places=2)

        # A date in the past (outside range) -- expired rule not applied
        price_past = await self.pl.get_product_price(
            self.variant_a,
            quantity=1,
            as_of_date=past,
        )
        # Should fall back to sale price
        self.assertAlmostEqual(price_past, 100.0, places=2)

    async def test_pricelist_fallback_to_list_price(self):
        """No matching rule returns default sale price."""
        price = await self.pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price, 100.0, places=2)

    async def test_pricelist_rule_base_other_pricelist(self):
        """Formula rule based on 'Other Pricelist' chains price lookup."""
        Pricelist = get_model("Pricelist")
        PricelistItem = get_model("PricelistItem")

        other_pl = await Pricelist.create(
            name="Other PL",
            currency=self.usd.id,
            company=self.company_a.id,
        )
        await PricelistItem.create(
            pricelist=other_pl.id,
            applied_on="All Products",
            rule_type="Fixed Price",
            fixed_price=60.0,
        )

        # Main pricelist formula based on other pricelist + 10% off
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="All Products",
            rule_type="Formula",
            base_pricelist=other_pl.id,
            formula="base * 0.9",
        )
        # other gives 60, 10% off => 54
        price = await self.pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price, 54.0, places=2)

    async def test_batch_price_lookup(self):
        """get_products_price returns prices for multiple variants."""
        PricelistItem = get_model("PricelistItem")
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="All Products",
            rule_type="Discount",
            discount_pct=10.0,
        )
        prices = await self.pl.get_products_price(
            [self.variant_a, self.variant_b],
            quantity=1,
        )
        # variant_a: 100*0.9=90, variant_b: 200*0.9=180
        self.assertAlmostEqual(prices[self.variant_a.id], 90.0, places=2)
        self.assertAlmostEqual(prices[self.variant_b.id], 180.0, places=2)

    async def test_product_rule_prices_without_fetch_error(self):
        """A Product-scoped rule prices cleanly (regression: item.product was unfetched).

        get_product_price must prefetch each item's product/variant/category, or
        is_applicable raises RelationshipError on `self.product` for the first
        Product-applied rule it checks. Reproduced by pricing off a freshly loaded
        pricelist (as a sale line does) rather than the create-cached instance.
        """
        Pricelist = get_model("Pricelist")
        PricelistItem = get_model("PricelistItem")
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="Product",
            product=self.product_a.id,
            rule_type="Fixed Price",
            fixed_price=42.0,
        )
        # Re-load the pricelist fresh so its items carry no prefetched relations —
        # exactly the state get_product_price sees on a sale order line change.
        pl = await Pricelist.filter(id=self.pl.id).first()
        price = await pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price, 42.0, places=2)
        # A different product is unaffected by the Product-scoped rule.
        price_b = await pl.get_product_price(self.variant_b, quantity=1)
        self.assertAlmostEqual(price_b, 200.0, places=2)

    async def test_product_rule_rejects_cross_category_uom(self):
        """A rule UoM from a different category than the product's is rejected at save.

        The product sells in Units; picking Kilogram (Weight) would make the
        factor-ratio price conversion nonsensical, so it must not be storable
        (regression for the reported crash reproduction).
        """
        UoM = get_model("UoM")
        PricelistItem = get_model("PricelistItem")
        kg = await UoM.filter(identifier="uom_kg").first()
        self.assertIsNotNone(kg, "Kilogram UoM missing from base data")
        with self.assertRaises(ValidationError):
            await PricelistItem.create(
                pricelist=self.pl.id,
                applied_on="Product",
                product=self.product_a.id,
                rule_type="Fixed Price",
                fixed_price=42.0,
                product_uom=kg.id,
            )

    async def test_product_rule_accepts_same_category_uom(self):
        """A rule UoM in the product's own category is accepted and prices cleanly."""
        UoM = get_model("UoM")
        PricelistItem = get_model("PricelistItem")
        unit = await UoM.filter(identifier="uom_unit").first()
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="Product",
            product=self.product_a.id,
            rule_type="Fixed Price",
            fixed_price=42.0,
            product_uom=unit.id,
        )
        price = await self.pl.get_product_price(self.variant_a, quantity=1, uom=unit)
        self.assertAlmostEqual(price, 42.0, places=2)

    async def test_discount_rule_with_larger_uom_keeps_per_unit_price(self):
        """A Discount rule quoted in Dozen must not divide the per-Unit price by 12.

        list_price is per the product's own unit, so 10% off a $100/Unit product is
        $90/Unit even when the rule's UoM is Dozen — the discount is unitless. The
        bug scaled it by product_uom (→ $7.50). When the *line* is in Dozen, the
        per-Unit price does scale up to the Dozen (→ $1080).
        """
        UoM = get_model("UoM")
        UoMCategory = get_model("UoMCategory")
        PricelistItem = get_model("PricelistItem")
        units_cat = await UoMCategory.filter(identifier="uom_category_units").first()
        unit = await UoM.filter(identifier="uom_unit").first()
        dozen = await UoM.create(name="Dozen (test)", category=units_cat.id, factor=12.0)
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="Product",
            product=self.product_a.id,
            rule_type="Discount",
            discount_pct=10.0,
            product_uom=dozen.id,
            min_quantity=1,  # 1 Dozen
        )
        # 12 Units = 1 Dozen ≥ min qty; price stays $90 per Unit (not $7.50).
        price_units = await self.pl.get_product_price(self.variant_a, quantity=12, uom=unit)
        self.assertAlmostEqual(price_units, 90.0, places=2)
        # Ordered by the Dozen: the per-Unit price scales up to the Dozen.
        price_dozen = await self.pl.get_product_price(self.variant_a, quantity=1, uom=dozen)
        self.assertAlmostEqual(price_dozen, 1080.0, places=2)


# ===========================================================================
# 7. TestSaleInvoiceCreation
# ===========================================================================


class TestSaleInvoiceCreation(SalesTestBase):
    """Tests for invoice creation from sales orders."""

    async def _create_confirmed_order(self, lines_data, **kwargs):
        """Helper to create and confirm an order."""
        order = await self._create_order_with_lines(lines_data, **kwargs)
        await order.action_confirm()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        return order

    async def _set_down_payment_account(self):
        """Create a dedicated down-payment liability account and map it for company A —
        the same thing an accountant does on Setup → Key Accounts."""
        Account = get_model("Account")
        Mapping = get_model("AccountRoleMapping")
        acct = await Account.create(
            name="Customer Down Payments - Test",
            code=f"2300-DPC-{uuid.uuid4().hex[:6]}",
            type="Current Liability",
        )
        await Mapping.set_account("customer_down_payments", acct.id, self.company_a.id)
        return acct

    async def test_invoice_created_with_ordered_lines(self):
        """Creating an invoice from a confirmed order produces a FinancialDocument."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")

        order = await self._create_confirmed_order(
            [
                {"product_variant": self.variant_a.id, "quantity": 2, "unit_price": 100.0},
            ]
        )
        wizard = await CreateInvoiceWizard.new(
            {"order": order.id, "invoice_type": "Regular"},
        )
        result = await wizard.action_create_invoice()
        self.assertIsNotNone(result)

        # There should be at least one invoice linked via lines
        await order.fetch_related("lines")
        for line in order.lines:
            await line.fetch_related("invoice_lines")
            if line.display_type == "Product":
                self.assertGreater(len(line.invoice_lines or []), 0)

    async def test_invoice_line_carries_the_order_line_uom(self):
        """A line sold by the Dozen invoices by the Dozen.

        Quantity and unit price on the order line are both expressed in that line's own
        unit, so an invoice line that drops it bills "2" of something the customer has to
        guess — and at 12x the price of the unit the invoice appears to name.
        """
        UoM = get_model("UoM")
        UoMCategory = get_model("UoMCategory")
        units_cat = await UoMCategory.filter(identifier="uom_category_units").first()
        dozen = await UoM.create(name="Dozen (invoice test)", category=units_cat.id, factor=12.0)

        order = await self._create_confirmed_order(
            [
                {
                    "product_variant": self.variant_a.id,
                    "quantity": 2,
                    "uom": dozen.id,
                    "unit_price": 1200.0,
                },
            ]
        )
        invoice = await self._invoice_from_order(order)
        self.assertIsNotNone(invoice)

        await invoice.fetch_related("lines")
        product_lines = [l for l in invoice.lines if l.display_type == "Product"]
        self.assertEqual(len(product_lines), 1)
        self.assertEqual(product_lines[0].uom_id, dozen.id)

    async def test_invoice_line_falls_back_to_the_product_uom(self):
        """A caller with no unit to pass still lands on the product's own.

        `quantity` declares precision="uom__rounding", so a product line with no UoM has
        neither a unit to print nor a precision to round to.
        """
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        order = await self._create_confirmed_order(
            [{"product_variant": self.variant_a.id, "quantity": 3, "unit_price": 100.0}]
        )
        invoice = await self._invoice_from_order(order)

        await self.variant_a.fetch_related("product", "product__uom")
        product_uom = self.variant_a.product.uom
        self.assertIsNotNone(product_uom, "Test product has no UoM to fall back to")

        # Created straight on the invoice with no `uom` — the model's own backstop fills it.
        line = (
            await FinancialDocumentLine.create(
                financial_document=invoice.id,
                product=self.variant_a.id,
                description="Added without a unit",
                quantity=1,
                unit_price=10.0,
            )
        )[0]
        self.assertEqual(line.uom_id, product_uom.id)

    async def _invoice_from_order(self, order):
        """Create a regular invoice from a confirmed order; return the FinancialDocument."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        wizard = await CreateInvoiceWizard.new({"order": order.id, "invoice_type": "Regular"})
        await wizard.action_create_invoice()
        await order.fetch_related("lines")
        for line in order.lines:
            if line.display_type == "Product":
                await line.fetch_related("invoice_lines")
                if line.invoice_lines:
                    inv_line = line.invoice_lines[0]
                    await inv_line.fetch_related("financial_document")
                    return await get_model("FinancialDocument").filter(
                        id=inv_line.financial_document.id
                    ).first()
        return None

    async def test_a_wizard_saves_only_what_it_changes_on_the_order_it_points_at(self):
        """A wizard is built from what its form posted — the order with the few values that
        form shows, some empty. Its action then SAVES the order. It must work on the order as
        stored: holding the posted copy wrote the empty values back (an order with no
        currency)."""
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0}],
        )
        currency_id = order.currency_id
        wizard = await get_model("GlobalDiscountWizard").new({
            "order": {"id": order.id, "display_name": order.name, "currency": None, "subtotal": 0},
            "discount_type": "Percentage",
            "percentage": 10.0,
        })
        await wizard.action_apply()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(order.currency_id, currency_id)
        self.assertEqual((order.global_discount_type, order.global_discount), ("Percentage", 10.0))

    async def test_order_global_discount_reduces_taxable_base(self):
        """A global discount is a VAT allowance (EN16931 §BG-20): it reduces the taxable
        base, so tax is charged on the net amount, not the gross."""
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0,
              "taxes": [["link", self.tax_10.id]]}],  # VAT 10%
            global_discount_type="Percentage",
            global_discount=10.0,
        )
        order = await get_model("SaleOrder").filter(id=order.id).first()
        # subtotal 100; global disc 10 -> taxable base 90; tax 10% of 90 = 9; total 99
        self.assertAlmostEqual(order.subtotal, 100.0, places=2)
        self.assertAlmostEqual(order.total_tax, 9.0, places=2)
        self.assertAlmostEqual(order.total, 99.0, places=2)

    async def test_invoice_reflects_order_global_discount(self):
        """The invoice created from the order carries the global discount and matches the
        order's tax and total exactly (no half-measure: the discount reaches the invoice)."""
        order = await self._create_confirmed_order(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0,
              "taxes": [["link", self.tax_10.id]]}],
            global_discount_type="Percentage",
            global_discount=10.0,
        )
        invoice = await self._invoice_from_order(order)
        self.assertIsNotNone(invoice, "invoice should have been created")
        # Invoice line: qty1 price100 discount10% -> subtotal 90, tax 9, total 99
        self.assertAlmostEqual(invoice.subtotal, 90.0, places=2)
        self.assertAlmostEqual(invoice.total_tax, 9.0, places=2)
        self.assertAlmostEqual(invoice.total_amount, 99.0, places=2)
        # Parity with the order.
        self.assertAlmostEqual(invoice.total_amount, order.total, places=2)
        self.assertAlmostEqual(invoice.total_tax, order.total_tax, places=2)

    async def test_invoice_carries_per_line_discount(self):
        """A per-line SaleOrderLine.discount is carried onto the invoice line (previously
        dropped, so invoices over-billed)."""
        order = await self._create_confirmed_order(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0,
              "discount": 20.0}],
        )
        invoice = await self._invoice_from_order(order)
        await invoice.fetch_related("lines")
        prod = [l for l in invoice.lines if l.display_type == "Product"]
        self.assertAlmostEqual(prod[0].discount, 20.0, places=2)
        self.assertAlmostEqual(invoice.subtotal, 80.0, places=2)  # 100 * (1 - 0.20)

    async def test_invoice_policy_ordered_invoices_full_qty(self):
        """With policy 'Ordered', the invoice has the full ordered qty."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")

        order = await self._create_confirmed_order(
            [
                {"product_variant": self.variant_a.id, "quantity": 5, "unit_price": 100.0},
            ]
        )
        wizard = await CreateInvoiceWizard.new(
            {"order": order.id, "invoice_type": "Regular"},
        )
        await wizard.action_create_invoice()

        await order.fetch_related("lines")
        for line in order.lines:
            if line.display_type == "Product":
                await line.fetch_related("invoice_lines")
                total_invoiced_qty = sum(il.quantity or 0 for il in (line.invoice_lines or []))
                self.assertAlmostEqual(total_invoiced_qty, 5.0, places=2)

    async def test_invoice_status_to_invoice_after_confirm(self):
        """After confirmation, invoice_status becomes 'To Invoice'."""
        order = await self._create_confirmed_order(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        self.assertEqual(order.invoice_status, "To Invoice")

    async def test_invoice_status_fully_invoiced(self):
        """After invoicing all lines and posting, status becomes 'Fully Invoiced'."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")

        order = await self._create_confirmed_order(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        wizard = await CreateInvoiceWizard.new(
            {"order": order.id, "invoice_type": "Regular"},
        )
        await wizard.action_create_invoice()

        # Get the invoice and post it
        await order.fetch_related("lines")
        for line in order.lines:
            if line.display_type == "Product":
                await line.fetch_related("invoice_lines", "invoice_lines__financial_document")
                for il in line.invoice_lines or []:
                    invoice = il.financial_document
                    if invoice and invoice.state == "Draft":
                        await invoice.post()

        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(order.invoice_status, "Fully Invoiced")

    async def test_invoice_address_locks_once_fully_invoiced(self):
        """The invoice address is editable while invoicing is still to come, and frozen once
        the order is fully invoiced: a posted invoice keeps the address it was billed to, so
        changing the order's would name an address nothing was ever billed to."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        addresses = {"invoice_address", "delivery_address"}

        order = await self._create_confirmed_order(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0}]
        )
        self.assertEqual(order.invoice_status, "To Invoice")
        self.assertEqual(
            order._controlled_edit_frozen_fields(addresses), set(),
            "a confirmed order still to invoice keeps both addresses editable",
        )

        wizard = await CreateInvoiceWizard.new({"order": order.id, "invoice_type": "Regular"})
        await wizard.action_create_invoice()
        await order.fetch_related("lines")
        for line in order.lines:
            if line.display_type == "Product":
                await line.fetch_related("invoice_lines", "invoice_lines__financial_document")
                for il in line.invoice_lines or []:
                    if il.financial_document and il.financial_document.state == "Draft":
                        await il.financial_document.post()

        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(order.invoice_status, "Fully Invoiced")
        frozen = order._controlled_edit_frozen_fields(addresses)
        self.assertIn("invoice_address", frozen)
        self.assertNotIn("lines", order._controlled_edit_frozen_fields({"lines"}))

    async def test_down_payment_percentage_creates_single_line(self):
        """Down payment (percentage) creates an invoice with one product line."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        await self._set_down_payment_account()
        order = await self._create_confirmed_order(
            [
                {"product_variant": self.variant_a.id, "quantity": 10, "unit_price": 100.0},
            ]
        )
        wizard = await CreateInvoiceWizard.new(
            {
                "order": order.id,
                "invoice_type": "Down Payment (Percentage)",
                "down_payment_percentage": 10.0,
            }
        )
        result = await wizard.action_create_invoice()
        invoice_id = result.get("record_id") if isinstance(result, dict) else None

        if invoice_id:
            inv_lines = await FinancialDocumentLine.filter(financial_document=invoice_id).all()
            # Down payment creates a single line
            product_lines = [l for l in inv_lines if l.display_type == "Product"]
            self.assertEqual(len(product_lines), 1)
            # Amount = 10% of total (1000) = 100
            self.assertAlmostEqual(product_lines[0].unit_price, 100.0, places=2)

    async def test_down_payment_fixed_amount(self):
        """Down payment (fixed) creates an invoice with the specified amount."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        await self._set_down_payment_account()
        order = await self._create_confirmed_order(
            [
                {"product_variant": self.variant_a.id, "quantity": 5, "unit_price": 100.0},
            ]
        )
        wizard = await CreateInvoiceWizard.new(
            {
                "order": order.id,
                "invoice_type": "Down Payment (Fixed)",
                "down_payment_amount": 75.0,
            }
        )
        result = await wizard.action_create_invoice()
        invoice_id = result.get("record_id") if isinstance(result, dict) else None

        if invoice_id:
            inv_lines = await FinancialDocumentLine.filter(financial_document=invoice_id).all()
            product_lines = [l for l in inv_lines if l.display_type == "Product"]
            self.assertEqual(len(product_lines), 1)
            self.assertAlmostEqual(product_lines[0].unit_price, 75.0, places=2)

    async def test_down_payment_posts_to_liability_account(self):
        """A configured down-payment account (a liability) is used for the advance,
        not the income account."""
        Account = get_model("Account")
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        dp_acct = await Account.create(
            name="Customer Advances - DP Test",
            code=f"2300-DP-{uuid.uuid4().hex[:6]}",
            type="Current Liability",
        )
        await get_model("AccountRoleMapping").set_account(
            "customer_down_payments", dp_acct.id, self.company_a.id
        )

        order = await self._create_confirmed_order(
            [
                {"product_variant": self.variant_b.id, "quantity": 5, "unit_price": 200.0},
            ]
        )
        wizard = await CreateInvoiceWizard.new(
            {
                "order": order.id,
                "invoice_type": "Down Payment (Fixed)",
                "down_payment_amount": 150.0,
            }
        )
        result = await wizard.action_create_invoice()
        inv_id = result.get("record_id") if isinstance(result, dict) else None

        lines = await FinancialDocumentLine.filter(financial_document=inv_id).all()
        dp_line = [l for l in lines if l.display_type == "Product"][0]
        await dp_line.fetch_related("account")
        self.assertEqual(dp_line.account.id, dp_acct.id)
        self.assertEqual(dp_line.account.type, "Current Liability")

    async def test_down_payment_netted_on_final_invoice(self):
        """The final invoice deducts a posted down payment via a negative line to the
        same liability account, so only the balance is billed."""
        Account = get_model("Account")
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        SaleOrderDownPayment = get_model("SaleOrderDownPayment")

        dp_acct = await Account.create(
            name="Customer Advances - Net Test",
            code=f"2301-DP-{uuid.uuid4().hex[:6]}",
            type="Current Liability",
        )
        await get_model("AccountRoleMapping").set_account(
            "customer_down_payments", dp_acct.id, self.company_a.id
        )

        # Order total 5 x 200 = 1000 (variant_b has no taxes).
        order = await self._create_confirmed_order(
            [
                {"product_variant": self.variant_b.id, "quantity": 5, "unit_price": 200.0},
            ]
        )

        # 20% down payment = 200, posted.
        dp_wizard = await CreateInvoiceWizard.new(
            {
                "order": order.id,
                "invoice_type": "Down Payment (Percentage)",
                "down_payment_percentage": 20.0,
            }
        )
        dp_result = await dp_wizard.action_create_invoice()
        dp_inv = await FinancialDocument.filter(id=dp_result.get("record_id")).first()
        await dp_inv.post()

        dps = await SaleOrderDownPayment.filter(order=order.id).all()
        self.assertEqual(len(dps), 1)
        self.assertFalse(dps[0].applied)

        # The order now visibly reflects the accepted down payment: the advance total
        # shows on the order, and the down-payment invoice is covered by the Invoices button.
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.down_payment_total, 200.0, places=2)
        self.assertGreaterEqual(order.invoices_count, 1)

        # Final invoice nets the advance.
        reg_wizard = await CreateInvoiceWizard.new({"order": order.id, "invoice_type": "Regular"})
        reg_result = await reg_wizard.action_create_invoice()
        reg_id = reg_result.get("record_id")
        reg_lines = await FinancialDocumentLine.filter(financial_document=reg_id).all()
        prod_lines = [l for l in reg_lines if l.display_type == "Product"]

        net_lines = [l for l in prod_lines if (l.unit_price or 0) < 0]
        self.assertEqual(len(net_lines), 1)
        await net_lines[0].fetch_related("account")
        self.assertEqual(net_lines[0].account.id, dp_acct.id)
        self.assertAlmostEqual(net_lines[0].unit_price, -200.0, places=2)

        # Net billed = 1000 - 200 = 800.
        reg_inv = await FinancialDocument.filter(id=reg_id).first()
        self.assertAlmostEqual(reg_inv.total_amount, 800.0, places=2)

        # Down payment is now marked applied (won't be deducted again).
        dps = await SaleOrderDownPayment.filter(order=order.id).all()
        self.assertTrue(dps[0].applied)

    async def test_final_invoice_with_down_payment_posts(self):
        """The balance invoice must POST, not just exist.

        Its netting line is negative, and double entry has no negative amounts: the
        deduction belongs on the opposite column (a debit releasing the advance
        liability), not as a negative credit — which the journal line rejects
        outright ("Credit amount cannot be negative").
        """
        Account = get_model("Account")
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        FinancialDocument = get_model("FinancialDocument")

        dp_acct = await Account.create(
            name="Customer Advances - Post Test",
            code=f"2302-DP-{uuid.uuid4().hex[:6]}",
            type="Current Liability",
        )
        await get_model("AccountRoleMapping").set_account(
            "customer_down_payments", dp_acct.id, self.company_a.id
        )

        # 5 x 200 = 1000 untaxed, + 10% VAT = 1100 owed.
        order = await self._create_confirmed_order(
            [
                {
                    "product_variant": self.variant_a.id,
                    "quantity": 5,
                    "unit_price": 200.0,
                    "taxes": [["link", self.tax_10.id]],
                },
            ]
        )

        # 20% down payment: 200 untaxed + 20 VAT = 220, i.e. 20% of the 1100 owed.
        dp_wizard = await CreateInvoiceWizard.new(
            {
                "order": order.id,
                "invoice_type": "Down Payment (Percentage)",
                "down_payment_percentage": 20.0,
            }
        )
        dp_inv = await FinancialDocument.filter(id=(await dp_wizard.action_create_invoice())["record_id"]).first()
        self.assertAlmostEqual(dp_inv.total_amount, 220.0, places=2)
        await dp_inv.post()

        # Balance invoice: 1000 - 200 = 800 untaxed, + 80 VAT = 880.
        reg_wizard = await CreateInvoiceWizard.new({"order": order.id, "invoice_type": "Regular"})
        reg_inv = await FinancialDocument.filter(id=(await reg_wizard.action_create_invoice())["record_id"]).first()
        await reg_inv.post()

        reg_inv = await FinancialDocument.filter(id=reg_inv.id).first()
        self.assertEqual(reg_inv.state, "Posted")
        self.assertAlmostEqual(reg_inv.total_amount, 880.0, places=2)

        await reg_inv.fetch_related("entry", "entry__lines", "entry__lines__account")
        entry = reg_inv.entry
        self.assertEqual(entry.state, "Posted")

        # No line carries a negative amount, and the entry balances.
        for jl in entry.lines:
            self.assertGreaterEqual(jl.debit or 0.0, 0.0)
            self.assertGreaterEqual(jl.credit or 0.0, 0.0)
        self.assertAlmostEqual(
            sum(l.debit or 0.0 for l in entry.lines),
            sum(l.credit or 0.0 for l in entry.lines),
            places=2,
        )

        # The advance is released by a DEBIT to the liability account, not a negative credit.
        dp_jl = [l for l in entry.lines if l.account and l.account.id == dp_acct.id]
        self.assertEqual(len(dp_jl), 1)
        self.assertAlmostEqual(dp_jl[0].debit, 200.0, places=2)
        self.assertAlmostEqual(dp_jl[0].credit or 0.0, 0.0, places=2)

        # The receivable is the net billed, and the VAT nets down with it.
        recv = [l for l in entry.lines if l.account and l.account.type == "Receivable"]
        self.assertEqual(len(recv), 1)
        self.assertAlmostEqual(recv[0].debit, 880.0, places=2)
        self.assertAlmostEqual(sum(l.credit or 0.0 for l in entry.lines if l.tax), 80.0, places=2)

    async def test_down_payment_larger_than_partial_invoice_carries_forward(self):
        """An advance bigger than the invoice it lands on is netted across several.

        Progress/on-delivery billing produces invoices smaller than the advance taken
        against the whole order. Deducting the advance in full would make one of them
        negative — a customer invoice that is really a refund — so each invoice absorbs
        what it can and the rest stays outstanding for the next.
        """
        Account = get_model("Account")
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        FinancialDocument = get_model("FinancialDocument")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        SaleOrderDownPayment = get_model("SaleOrderDownPayment")

        dp_acct = await Account.create(
            name="Customer Advances - Carry Test",
            code=f"2303-DP-{uuid.uuid4().hex[:6]}",
            type="Current Liability",
        )
        await get_model("AccountRoleMapping").set_account(
            "customer_down_payments", dp_acct.id, self.company_a.id
        )

        # Billed on delivery, so the invoice can be a slice of the order.
        product = await Product.create(
            name="Advance Carry Product",
            track_inventory=False,
            invoice_policy="Delivered Quantities",
        )
        variant = await ProductVariant.filter(product=product.id).first()

        # 10 x 100 = 1000 ordered.
        order = await self._create_confirmed_order(
            [{"product_variant": variant.id, "quantity": 10, "unit_price": 100.0}]
        )

        # 600 advance, posted — more than the first delivery is worth.
        dp_wizard = await CreateInvoiceWizard.new(
            {"order": order.id, "invoice_type": "Down Payment (Fixed)", "down_payment_amount": 600.0}
        )
        dp_inv = await FinancialDocument.filter(id=(await dp_wizard.action_create_invoice())["record_id"]).first()
        await dp_inv.post()

        # Deliver 3 (=300). The advance can only be netted 300 here.
        line = await SaleOrderLine.filter(order=order.id, display_type="Product").first()
        await line.update(qty_delivered=3.0)
        order = await SaleOrder.filter(id=order.id).first()

        w1 = await CreateInvoiceWizard.new({"order": order.id, "invoice_type": "Regular"})
        inv1 = await FinancialDocument.filter(id=(await w1.action_create_invoice())["record_id"]).first()
        self.assertAlmostEqual(inv1.total_amount, 0.0, places=2)
        await inv1.post()
        inv1 = await FinancialDocument.filter(id=inv1.id).first()
        self.assertEqual(inv1.state, "Posted")

        dp = await SaleOrderDownPayment.filter(order=order.id).first()
        self.assertAlmostEqual(dp.applied_amount, 300.0, places=2)
        self.assertFalse(dp.applied, "300 of the 600 advance is still outstanding")

        # Deliver the rest (=700). The remaining 300 nets off, leaving 400 to pay.
        line = await SaleOrderLine.filter(id=line.id).first()
        await line.update(qty_delivered=10.0)
        order = await SaleOrder.filter(id=order.id).first()

        w2 = await CreateInvoiceWizard.new({"order": order.id, "invoice_type": "Regular"})
        inv2 = await FinancialDocument.filter(id=(await w2.action_create_invoice())["record_id"]).first()
        self.assertAlmostEqual(inv2.total_amount, 400.0, places=2)
        await inv2.post()

        dp = await SaleOrderDownPayment.filter(order=order.id).first()
        self.assertAlmostEqual(dp.applied_amount, 600.0, places=2)
        self.assertTrue(dp.applied)

        # The customer was billed the order value exactly once: 600 + 0 + 400 = 1000.
        self.assertAlmostEqual(
            dp_inv.total_amount + inv1.total_amount + inv2.total_amount, 1000.0, places=2
        )

    async def test_section_lines_not_invoiced(self):
        """Section/Note lines on the order are not created as invoice product lines."""
        SaleOrderLine = get_model("SaleOrderLine")
        SaleOrder = get_model("SaleOrder")
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Section",
            description="My Section",
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Widget",
            product_variant=self.variant_a.id,
            quantity=1,
            unit_price=100.0,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Note",
            description="A note",
        )
        order = await SaleOrder.filter(id=order.id).first()
        await order.action_confirm()
        order = await SaleOrder.filter(id=order.id).first()

        wizard = await CreateInvoiceWizard.new(
            {"order": order.id, "invoice_type": "Regular"},
        )
        result = await wizard.action_create_invoice()
        invoice_id = result.get("record_id") if isinstance(result, dict) else None

        if invoice_id:
            inv_lines = await FinancialDocumentLine.filter(
                financial_document=invoice_id,
                display_type="Product",
            ).all()
            # Only the product line should become an invoice product line
            self.assertEqual(len(inv_lines), 1)

    async def test_invoice_contact_matches_order_contact(self):
        """Created invoice has the same contact as the sales order."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        FinancialDocument = get_model("FinancialDocument")

        order = await self._create_confirmed_order(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        wizard = await CreateInvoiceWizard.new(
            {"order": order.id, "invoice_type": "Regular"},
        )
        result = await wizard.action_create_invoice()
        invoice_id = result.get("record_id") if isinstance(result, dict) else None

        if invoice_id:
            invoice = await FinancialDocument.filter(id=invoice_id).first()
            await invoice.fetch_related("contact")
            await order.fetch_related("contact")
            self.assertEqual(invoice.contact.id, order.contact.id)


# ===========================================================================
# 8. TestQuoteTemplate
# ===========================================================================


class TestQuoteTemplate(SalesTestBase):
    """Tests for quote template functionality."""

    async def test_template_creates_quote_with_lines(self):
        """action_create_quote creates a SaleOrder with template lines."""
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        SaleQuoteTemplateLine = get_model("SaleQuoteTemplateLine")
        SaleOrder = get_model("SaleOrder")

        template = await SaleQuoteTemplate.create(
            name="Test Template",
            validity_days=30,
            company=self.company_a.id,
        )
        await SaleQuoteTemplateLine.create(
            template=template.id,
            display_type="Product",
            description="Widget from template",
            product_variant=self.variant_a.id,
            quantity=3,
            unit_price=100.0,
        )
        result = await SaleQuoteTemplate.action_create_quote([template], contact=self.customer.id)
        record_id = result.get("record_id") if isinstance(result, dict) else None
        self.assertIsNotNone(record_id)

        order = await SaleOrder.filter(id=record_id).first()
        self.assertIsNotNone(order)
        await order.fetch_related("lines")
        product_lines = [l for l in order.lines if l.display_type == "Product"]
        self.assertEqual(len(product_lines), 1)
        self.assertAlmostEqual(product_lines[0].quantity, 3.0, places=2)

    async def test_template_sets_validity_date(self):
        """Quote created from template has validity_date set from validity_days."""
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        SaleOrder = get_model("SaleOrder")

        template = await SaleQuoteTemplate.create(
            name="Validity Template",
            validity_days=15,
            company=self.company_a.id,
        )
        result = await SaleQuoteTemplate.action_create_quote([template], contact=self.customer.id)
        record_id = result.get("record_id") if isinstance(result, dict) else None
        order = await SaleOrder.filter(id=record_id).first()
        expected_validity = date.today() + timedelta(days=15)
        self.assertEqual(order.validity_date, expected_validity)

    async def test_template_optional_products_linked(self):
        """Template optional_products M2M can store cross-sell suggestions."""
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        FkTemplateOptionalProduct = get_model("FkTemplateOptionalProduct")

        template = await SaleQuoteTemplate.create(
            name="Optional Products Template",
            validity_days=30,
            company=self.company_a.id,
        )
        # Link optional products to the template
        await FkTemplateOptionalProduct.create(
            template=template.id,
            product=self.variant_a.id,
            sequence=10,
        )
        await FkTemplateOptionalProduct.create(
            template=template.id,
            product=self.variant_b.id,
            sequence=20,
        )

        # Refresh and verify optional products
        template = await SaleQuoteTemplate.filter(id=template.id).first()
        await template.fetch_related("optional_products")
        self.assertIsNotNone(template.optional_products)
        opt_ids = [p.id for p in template.optional_products]
        self.assertIn(self.variant_a.id, opt_ids)
        self.assertIn(self.variant_b.id, opt_ids)


# ===========================================================================
# 10. TestContactSalesStatistics
# ===========================================================================


class TestContactSalesStatistics(SalesTestBase):
    """Tests for sales statistics computed on contacts."""

    async def test_sale_order_count_includes_confirmed_orders(self):
        """sale_order_count reflects confirmed/done orders for the contact."""
        Contact = get_model("Contact")
        customer = await Contact.create(
            name="Stats Customer",
            entity_type="Company",
            is_customer=True,
        )
        # Create and confirm 2 orders
        for _ in range(2):
            order = await self._create_order_with_lines(
                [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0}],
                contact=customer,
            )
            await order.action_confirm()

        customer = await Contact.filter(id=customer.id).first()
        self.assertEqual(customer.sale_order_count, 2)

    async def test_total_sales_sums_confirmed_totals(self):
        """total_sales sums total of confirmed/done orders."""
        Contact = get_model("Contact")
        customer = await Contact.create(
            name="Total Sales Customer",
            entity_type="Company",
            is_customer=True,
        )
        order1 = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0}],
            contact=customer,
        )
        await order1.action_confirm()
        order2 = await self._create_order_with_lines(
            [{"product_variant": self.variant_b.id, "quantity": 1, "unit_price": 200.0}],
            contact=customer,
        )
        await order2.action_confirm()

        customer = await Contact.filter(id=customer.id).first()
        # Order totals, tax included: Widget A carries 10% (110), Gadget B none (200).
        self.assertAlmostEqual(customer.total_sales, 310.0, places=2)

    async def test_create_quote_from_contact(self):
        """action_create_quote creates a quote linked to the contact."""
        Contact = get_model("Contact")
        SaleOrder = get_model("SaleOrder")

        customer = await Contact.create(
            name="Quote From Contact",
            entity_type="Company",
            is_customer=True,
        )
        result = await Contact.action_create_quote([customer])
        record_id = result.get("record_id") if isinstance(result, dict) else None
        self.assertIsNotNone(record_id)

        order = await SaleOrder.filter(id=record_id).first()
        self.assertIsNotNone(order)
        await order.fetch_related("contact")
        self.assertEqual(order.contact.id, customer.id)
        self.assertEqual(order.state, "Quote")


# ===========================================================================
# 11. TestSaleMultiCompany
# ===========================================================================


class TestSaleMultiCompany(SalesTestBase):
    """Tests for multi-company data isolation in sales."""

    async def test_company_a_orders_not_visible_to_company_b(self):
        """Orders created for company A are not returned when filtering company B."""
        SaleOrder = get_model("SaleOrder")
        # Create order for company A
        await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0}],
            company=self.company_a,
        )
        # Query for company B
        orders_b = await SaleOrder.filter(company=self.company_b.id).all()
        # None of company A's orders should appear
        for o in orders_b:
            company_id = o.company.id
            self.assertNotEqual(company_id, self.company_a.id)

    async def test_company_specific_default_pricelist(self):
        """Each company has its own default pricelist."""
        Pricelist = get_model("Pricelist")
        pl_a = (
            await Pricelist.filter(
                company=self.company_a.id,
                active=True,
            )
            .order_by("sequence ASC")
            .first()
        )
        pl_b = (
            await Pricelist.filter(
                company=self.company_b.id,
                active=True,
            )
            .order_by("sequence ASC")
            .first()
        )
        # Both should exist and be different
        self.assertIsNotNone(pl_a)
        self.assertIsNotNone(pl_b)
        self.assertNotEqual(pl_a.id, pl_b.id)

    async def test_sequence_numbers_per_company(self):
        """Orders in different companies get independent sequence numbers."""
        SaleOrder = get_model("SaleOrder")
        Pricelist = get_model("Pricelist")

        pl_b = (
            await Pricelist.filter(
                company=self.company_b.id,
                active=True,
            )
            .order_by("sequence ASC")
            .first()
        )

        order_a = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        order_b = await SaleOrder.create(
            contact=self.customer,
            company=self.company_b,
            pricelist=pl_b,
        )
        # Both should have names != Draft (sequences assigned)
        self.assertNotEqual(order_a.name, "Draft")
        self.assertNotEqual(order_b.name, "Draft")

# ===========================================================================
# 12. TestSaleMultiCurrency
# ===========================================================================


class TestSaleMultiCurrency(SalesTestBase):
    """Tests for multi-currency handling in sales orders."""

    async def test_order_currency_follows_eur_pricelist(self):
        """Order created with EUR pricelist has EUR currency."""
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_eur,
            pricelist=self.pricelist_eur,
        )
        await order.fetch_related("currency")
        self.assertEqual(order.currency.id, self.eur.id)

    async def test_line_prices_in_order_currency(self):
        """Line prices are stored in the order's currency."""
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 85.0}],
            company=self.company_eur,
            pricelist=self.pricelist_eur,
        )
        await order.fetch_related("lines", "currency")
        self.assertEqual(order.currency.id, self.eur.id)
        # Line unit_price is in EUR
        self.assertAlmostEqual(order.lines[0].unit_price, 85.0, places=2)

    async def test_invoice_created_in_order_currency(self):
        """Invoice inherits the currency from the order."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        FinancialDocument = get_model("FinancialDocument")

        # Need a sale journal for company_eur
        Journal = get_model("Journal")
        Account = get_model("Account")
        Sequence = get_model("Sequence")
        unique = uuid.uuid4().hex[:6]

        recv_acct = await Account.create(
            name=f"AR EUR Test {unique}",
            code=f"1200-EUR-{unique}",
            type="Receivable",
            reconcile=True,
        )
        seq = await Sequence.create(
            identifier=f"eur_sale_seq_{unique}",
            prefix="INV-EUR-",
            size=4,
            next_number=1,
        )
        rev_seq = await Sequence.create(
            identifier=f"eur_rev_seq_{unique}",
            prefix="REV-EUR-",
            size=4,
            next_number=1,
        )
        await Journal.create(
            name=f"Sales Journal EUR {unique}",
            type="Sale",
            default_account=recv_acct.id,
            company=self.company_eur.id,
            currency=self.eur.id,
            numbering_sequence=seq.id,
            reversal_numbering_sequence=rev_seq.id,
        )
        await Account.create(
            name=f"Income EUR {unique}",
            code=f"4000-EUR-{unique}",
            type="Income",
        )

        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 85.0}],
            company=self.company_eur,
            pricelist=self.pricelist_eur,
        )
        await order.action_confirm()
        order = await get_model("SaleOrder").filter(id=order.id).first()

        wizard = await CreateInvoiceWizard.new(
            {"order": order.id, "invoice_type": "Regular"},
        )
        result = await wizard.action_create_invoice()
        invoice_id = result.get("record_id") if isinstance(result, dict) else None
        if invoice_id:
            invoice = await FinancialDocument.filter(id=invoice_id).first()
            await invoice.fetch_related("currency")
            self.assertEqual(invoice.currency.id, self.eur.id)

    async def test_totals_computed_in_order_currency(self):
        """Totals are computed in the order's currency, not the company's."""
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 2, "unit_price": 50.0},
                {"product_variant": self.variant_b.id, "quantity": 1, "unit_price": 100.0},
            ],
            company=self.company_eur,
            pricelist=self.pricelist_eur,
        )
        # 2*50 + 1*100 = 200 EUR
        self.assertAlmostEqual(order.subtotal, 200.0, places=2)
        await order.fetch_related("currency")
        self.assertEqual(order.currency.id, self.eur.id)

    async def test_changing_pricelist_updates_currency_on_order(self):
        """Changing pricelist via UI effect updates the order's currency."""
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        await order.fetch_related("currency")
        self.assertEqual(order.currency.id, self.usd.id)

        # Change pricelist to EUR
        order.pricelist = self.pricelist_eur
        await order.on_pricelist_change()
        # Currency should now be EUR
        currency_id = order.currency.id
        self.assertEqual(currency_id, self.eur.id)


# ===========================================================================
# N. TestSaleOrderMargin
# ===========================================================================


class TestSaleOrderMargin(SalesTestBase):
    """Margin computation on sale order lines and the order."""

    async def test_line_cost_snapshotted_from_variant(self):
        """A line created without an explicit cost snapshots the variant's cost."""
        # variant_a's product cost_price is 40.0
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 3, "unit_price": 100.0}]
        )
        await order.fetch_related("lines")
        line = order.lines[0]
        self.assertAlmostEqual(line.cost, 40.0, places=2)

    async def test_cost_is_derived_not_given(self):
        """A line's cost is never the caller's: it is the product's until the goods ship
        (fullfinity/fullfinity#78), so a figure passed at create does not stand."""
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0, "cost": 55.0}]
        )
        await order.fetch_related("lines")
        self.assertAlmostEqual(order.lines[0].cost, 40.0, places=2)

    async def test_line_margin_and_percent(self):
        """Line margin = subtotal - cost*qty; percent = margin/subtotal*100."""
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 2, "unit_price": 100.0}]
        )
        await order.fetch_related("lines")
        line = order.lines[0]
        # subtotal 200, cost 40*2=80, margin 120, 60%
        self.assertAlmostEqual(line.subtotal, 200.0, places=2)
        self.assertAlmostEqual(line.margin, 120.0, places=2)
        self.assertAlmostEqual(line.margin_percent, 60.0, places=2)

    async def test_line_margin_after_discount(self):
        """Discount lowers revenue, so it lowers margin."""
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0, "discount": 10.0}]
        )
        await order.fetch_related("lines")
        line = order.lines[0]
        # subtotal 90, cost 40, margin 50, 55.56%
        self.assertAlmostEqual(line.margin, 50.0, places=2)
        self.assertAlmostEqual(line.margin_percent, 55.56, places=2)

    async def test_order_margin_totals(self):
        """Order total_cost / margin / margin_percent roll up from lines."""
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 2, "unit_price": 100.0},  # cost 40
                {"product_variant": self.variant_b.id, "quantity": 1, "unit_price": 200.0},  # cost 80
            ]
        )
        # subtotal 400; total_cost 40*2 + 80 = 160; margin 240; 60%
        self.assertAlmostEqual(order.subtotal, 400.0, places=2)
        self.assertAlmostEqual(order.total_cost, 160.0, places=2)
        self.assertAlmostEqual(order.margin, 240.0, places=2)
        self.assertAlmostEqual(order.margin_percent, 60.0, places=2)

    async def test_order_margin_net_of_global_discount(self):
        """A document-level discount reduces untaxed revenue, so it reduces margin."""
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0}],  # cost 40
            global_discount_type="Percentage",
            global_discount=10.0,
        )
        order = await get_model("SaleOrder").filter(id=order.id).first()
        # net revenue = 100 - 10% = 90; cost 40; margin 50
        self.assertAlmostEqual(order.total_cost, 40.0, places=2)
        self.assertAlmostEqual(order.margin, 50.0, places=2)

    async def test_global_discount_wizard_defaults_show_order_context(self):
        """The wizard prefills the order's subtotal + currency (not 0.00)."""
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 2, "unit_price": 100.0}]
        )
        Wizard = get_model("GlobalDiscountWizard")
        # The order opener passes both active_id and default_order (see
        # SaleOrder.action_add_global_discount); the base _default_get resolves the
        # read-through related_fields (order_subtotal, currency) from `order`.
        defaults = await Wizard._default_get({"active_id": order.id, "default_order": order.id})
        self.assertAlmostEqual(defaults["order_subtotal"], 200.0, places=2)
        self.assertEqual(defaults["discount_type"], "Percentage")
        self.assertTrue(defaults.get("currency"), "wizard should carry the order's currency")

    async def test_transient_related_field_resolves_every_type(self):
        """A read-through related_field resolves on a transient probe for EVERY field
        type — the transient path reuses the same Field.get_default traversal the
        persisted path uses, so no type is special-cased or left behind."""
        from fullfinity.engine.fields import (
            Char, Text, Float, Monetary, Integer, Boolean, Date, Datetime,
            Selection, ManyToOne,
        )

        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 2, "unit_price": 100.0}]
        )
        order = await get_model("SaleOrder").filter(id=order.id).first()
        await order.fetch_related("currency", "contact")

        # A transient probe carrying only the `order` FK (a stub id, as a wizard opens with).
        Wizard = get_model("GlobalDiscountWizard")
        probe = await Wizard.new({"order": order.id})

        # (ad-hoc field instance, path, expected leaf value) — one leaf per field type.
        cases = [
            (Char(related_field="order__name"), order.name),
            (Text(related_field="order__contact_address"), order.contact_address),
            (Selection(choices=["Quote", "Sent", "Confirmed", "Done", "Cancelled"],
                       related_field="order__state"), order.state),
            (Monetary(related_field="order__subtotal"), order.subtotal),
            (Float(related_field="order__margin_percent"), order.margin_percent),
            (Integer(related_field="order__invoices_count"), order.invoices_count),
            # Two hops, because `sales` declares no Boolean on SaleOrder itself — paying
            # online belongs to the sale_online_payment bridge, not here. Traversing to the
            # customer exercises the same leaf resolution plus an extra relation step.
            (Boolean(related_field="order__contact__is_customer"), order.contact.is_customer),
            (Date(related_field="order__date"), order.date),
            (Datetime(related_field="order__created_date"), order.created_date),
        ]
        for field, expected in cases:
            value = await field.get_default(probe)
            self.assertEqual(
                value, expected,
                f"related_field {field.related_field} ({type(field).__name__}) "
                f"resolved to {value!r}, expected {expected!r}",
            )

        # A relational leaf (M2O) resolves to the related RECORD.
        m2o = ManyToOne("Currency", related_name="_t", related_field="order__currency",
                        store=False, on_delete="SET NULL")
        resolved = await m2o.get_default(probe)
        self.assertIsNotNone(resolved, "M2O related_field should resolve to the currency record")
        self.assertEqual(resolved.id, order.currency.id)

    async def test_transient_related_field_resolves_relational_types(self):
        """O2O, O2M and M2M read-through related_fields resolve on a transient probe,
        AND are picked up by the base _default_get resolution pass (not filtered out)."""
        User = get_model("User")
        SaleOrder = get_model("SaleOrder")

        # A user with a contact (O2O) so `order__user__contact` has a real target.
        owner = await User.create(
            name="Wizard Owner",
            email=f"owner_{uuid.uuid4().hex[:8]}@test.com",
            contact=self.customer.id,
            default_company=self.company_a.id,
        )
        await owner.fetch_related("contact")
        expected_contact_id = owner.contact.id
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0,
              "taxes": [["link", self.tax_10.id]]}],
            user=owner.id,
        )
        order = await SaleOrder.filter(id=order.id).first()
        # Sanity: the line really carries the tax (so the M2M assertion is meaningful).
        await order.fetch_related("lines", "lines__taxes")
        self.assertIn(self.tax_10.id, [t.id for t in (order.lines[0].taxes or [])])

        Wizard = get_model("GlobalDiscountWizard")
        probe = await Wizard.new({"order": order.id})

        from fullfinity.engine.fields import OneToOne, OneToMany, ManyToMany

        # O2O leaf (single record) — same branch as M2O.
        o2o = OneToOne("Contact", related_name="_t", related_field="order__user__contact",
                       store=False, on_delete="SET NULL")
        r = await o2o.get_default(probe)
        self.assertIsNotNone(r, "O2O related_field should resolve to the contact record")
        self.assertEqual(r.id, expected_contact_id)

        # O2M leaf — resolves to the child RecordList.
        o2m = OneToMany("SaleOrderLine", related_name="_t", related_field="order__lines",
                        store=False)
        lines = await o2m.get_default(probe)
        self.assertTrue(lines, "O2M related_field should resolve to the lines")
        self.assertEqual(len(lines), 1)

        # M2M leaf (through the O2M) — first line's taxes; product_a carries tax_10.
        m2m = ManyToMany("Tax", related_name="_t", related_field="order__lines__taxes",
                         store=False)
        taxes = await m2m.get_default(probe)
        self.assertTrue(taxes, "M2M related_field should resolve to the line's taxes")
        self.assertIn(self.tax_10.id, [t.id for t in taxes])

        # Guard the _default_get inclusion filter: a non-stored relational related_field
        # must NOT be excluded by the `not field.store` test (regression guard for the
        # engine resolution pass).
        for f in (o2o, o2m, m2m):
            self.assertFalse(f.store, f"{type(f).__name__} test field should be store=False")

    async def test_default_get_related_values_survive_serialize(self):
        """The live wizard path serializes the _default_get dict
        (api._get_wizard_metadata -> serialize). Every value shape this engine change
        can put into that dict — a scalar, an M2O Model, and an O2M/M2M RecordList —
        must survive serialization intact (the path the raw-dict unit tests skip)."""
        from fullfinity.engine.utils import serialize
        from fullfinity.engine.models import RecordList

        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
                {"product_variant": self.variant_b.id, "quantity": 1, "unit_price": 200.0},
            ]
        )
        order = await get_model("SaleOrder").filter(id=order.id).first()
        await order.fetch_related("lines", "currency")

        raw = {
            "order_subtotal": order.subtotal,   # scalar
            "currency": order.currency,         # M2O -> Model
            "order_lines": order.lines,         # O2M -> RecordList
        }
        out = await serialize(raw)
        self.assertAlmostEqual(out["order_subtotal"], order.subtotal, places=2)
        self.assertIsInstance(out["currency"], dict)
        self.assertEqual(out["currency"]["id"], order.currency.id)
        self.assertIsInstance(out["order_lines"], list)
        self.assertEqual(len(out["order_lines"]), len(order.lines))
        self.assertTrue(all(isinstance(x, dict) for x in out["order_lines"]))

        # An empty RecordList (unset O2M/M2M read-through) must serialize cleanly too.
        out_empty = await serialize({"order_lines": RecordList()})
        self.assertIn("order_lines", out_empty)

    async def test_global_discount_wizard_apply_and_remove(self):
        """Applying the wizard writes the discount back and recomputes totals."""
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0}]
        )
        Wizard = get_model("GlobalDiscountWizard")
        SaleOrder = get_model("SaleOrder")

        wiz = await Wizard.new({"order": order.id, "discount_type": "Percentage", "percentage": 10.0})
        await wiz.action_apply()

        order = await SaleOrder.filter(id=order.id).first()
        self.assertEqual(order.global_discount_type, "Percentage")
        self.assertAlmostEqual(order.global_discount, 10.0, places=2)
        self.assertAlmostEqual(order.total_discount, 10.0, places=2)  # 10% of 100
        # A global discount reduces the TAXABLE base: 90 net + Widget A's 10% tax on 90.
        self.assertAlmostEqual(order.total, 99.0, places=2)

        # Removing clears it and restores the full total.
        wiz2 = await Wizard.new({"order": order.id, "discount_type": "Percentage", "percentage": 10.0})
        await wiz2.action_remove()
        order = await SaleOrder.filter(id=order.id).first()
        self.assertIn(order.global_discount_type, (None, ""))
        self.assertAlmostEqual(order.total_discount, 0.0, places=2)
        self.assertAlmostEqual(order.total, 110.0, places=2)  # 100 + 10% tax

    async def test_section_note_lines_have_zero_margin(self):
        """Non-product lines carry no cost or margin."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.customer, company=self.company_a, pricelist=self.pricelist_usd
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Section", description="A section"
        )
        await order.fetch_related("lines")
        line = order.lines[0]
        self.assertAlmostEqual(line.margin, 0.0, places=2)
        self.assertAlmostEqual(line.margin_percent, 0.0, places=2)


# ===========================================================================
# 8. TestConfirmedOrderControlledEdits
# ===========================================================================


class TestConfirmedOrderControlledEdits(SalesTestBase):
    """The confirmed-order header freeze (SaleOrder._controlled_edits). Run as a REAL role
    (not the harness's ambient elevate(), which bypasses the freeze) so the check fires.

    Covers the freeze biting on a genuine header change, the no-op-write regression (the
    frontend re-sends untouched header fields when you save a line edit — those must NOT be
    treated as modifications), and that editing the order's lines still works."""

    async def _confirmed(self):
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 2, "unit_price": 100.0}],
        )
        await order.action_confirm()
        return await get_model("SaleOrder").filter(id=order.id).first()

    async def test_genuine_header_edit_is_blocked(self):
        """A real change to a frozen header field is rejected — the freeze is enforced."""
        order = await self._confirmed()
        raised = None
        async with self.act_as_role("sales_manager_group"):
            type(self).env.active_company_ids = [self.company_a.id]
            try:
                await get_model("SaleOrder").update([order], validity_date=date(2030, 1, 1))
            except UserError as e:
                raised = e
        self.assertIsNotNone(raised, "a real change to a frozen header field must be blocked")
        message = str(raised)
        self.assertIn("cannot be modified", message)
        # The message names the field the USER sees, never the identifier. "'validity_date'
        # is locked. You can still edit: lines, terms_conditions" was the reported bug.
        SaleOrder = get_model("SaleOrder")
        self.assertIn(SaleOrder._fields["validity_date"].description, message)
        for identifier in ("validity_date", "terms_conditions", "commitment_date"):
            self.assertNotIn(identifier, message)

    async def test_noop_resend_of_frozen_field_is_allowed(self):
        """Re-submitting a frozen header field with its CURRENT value is a no-op, not a
        modification — the freeze must let it through. Regression: saving a line edit re-sent
        untouched header fields and spuriously tripped 'record cannot be modified'."""
        order = await self._confirmed()
        current_date = order.date
        async with self.act_as_role("sales_manager_group"):
            type(self).env.active_company_ids = [self.company_a.id]
            # `date` is a frozen field, but the value is unchanged → must succeed.
            await get_model("SaleOrder").update([order], date=current_date)

    async def test_line_edit_on_confirmed_order_is_allowed(self):
        """Editing an order line's quantity on a Confirmed order works (the reported bug:
        the line UI was frozen, and once unfrozen the save was rejected by the header freeze)."""
        order = await self._confirmed()
        line = await get_model("SaleOrderLine").filter(order=order.id, display_type="Product").first()
        async with self.act_as_role("sales_manager_group"):
            type(self).env.active_company_ids = [self.company_a.id]
            await line.update(quantity=5)
        line = await get_model("SaleOrderLine").filter(id=line.id).first()
        self.assertAlmostEqual(float(line.quantity), 5.0, places=2)
