from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.utils import round_float
from datetime import date, timedelta
import logging

logger = logging.getLogger(__name__)


class SaleOrder(Model):
    _verbose_name = "Sales Order"
    _name_field = "name"
    _collaborate = True
    _track = True
    _collaborate_contact = ["contact"]
    _order_by = ["date DESC", "name DESC"]
    _global_search = True

    # Controlled edits when confirmed/locked
    _controlled_edits = {
        "exclusions": ["terms_conditions", "note", "state"],
        "condition": "Q(state__in=['Confirmed', 'Done', 'Cancelled'])",
    }

    # === Identity Fields ===
    name = Char(
        max_length=50,
        description="Order Number",
        required=True,
        default="Draft",
        clone=False,
    )

    # === State Machine ===
    state = Selection(
        choices=["Quote", "Sent", "Confirmed", "Done", "Cancelled"],
        default="Quote",
        description="Status",
        clone=False,
    )

    # === Dates ===
    date = Date(
        description="Order Date",
        required=True,
        default=lambda self: date.today(),
    )
    validity_date = Date(
        description="Expiration",
        required=True,
        default=lambda self: date.today() + timedelta(days=30),
        hint="Quote expires after this date",
    )
    commitment_date = Date(
        description="Commitment Date",
        hint="Promised delivery date to customer",
        required=True,
        default=lambda self: date.today(),
    )

    # === Contact & Addresses ===
    contact = ManyToOne(
        "Contact",
        related_name="sale_orders",
        required=True,
        description="Customer",
        on_delete="RESTRICT",
    )
    contact_address = Text(
        description="Customer Address",
        related_field="contact__formatted_address",
        store=False,
    )
    different_address = Boolean(
        description="Use Different Addresses",
        default=False,
        hint="Enable to set separate invoice and delivery addresses",
    )
    invoice_address = ManyToOne(
        "Contact",
        related_name="sale_orders_invoice",
        description="Invoice Address",
        on_delete="SET NULL",
    )
    delivery_address = ManyToOne(
        "Contact",
        related_name="sale_orders_delivery",
        description="Delivery Address",
        on_delete="SET NULL",
    )

    # === Pricing ===
    pricelist = ManyToOne(
        "Pricelist",
        related_name="sale_orders",
        description="Pricelist",
        required=True,
        on_delete="RESTRICT",
        default=lambda self: self.get_default_pricelist(),
    )
    currency = ManyToOne(
        "Currency",
        related_name="sale_orders",
        required=True,
        description="Currency",
        on_delete="RESTRICT",
        related_field="pricelist__currency",
    )

    # === Payment & Invoicing ===
    payment_terms = ManyToOne(
        "PaymentTerm",
        related_name="sale_orders",
        description="Payment Terms",
        on_delete="SET NULL",
    )
    invoice_policy = Selection(
        choices=["Ordered Quantities", "Delivered Quantities"],
        max_length=50,
        default="Ordered Quantities",
        description="Invoice Policy",
        hint="Invoice on order confirmation or after delivery",
    )
    tax_rule = ManyToOne(
        "TaxRule",
        related_name="sale_orders",
        description="Tax Rule",
        on_delete="SET NULL",
    )

    # === Delivery ===
    shipping_method = ManyToOne(
        "ShippingMethod",
        related_name="sale_orders",
        description="Shipping Method",
        on_delete="SET NULL",
    )
    incoterm = ManyToOne(
        "Incoterm",
        related_name="sale_orders",
        description="Incoterm",
        on_delete="SET NULL",
    )

    # === Sales Team ===
    user = ManyToOne(
        "User",
        related_name="sale_orders",
        description="Salesperson",
        on_delete="SET NULL",
        required=True,
        default=lambda self: get_current_user(self),
    )

    # === Source Tracking ===
    origin = Char(
        max_length=255,
        description="Source Document",
        hint="Reference to originating document",
    )

    # === Company ===
    company = ManyToOne(
        "Company",
        related_name="sale_orders",
        required=True,
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )

    # === Lines ===
    lines = OneToMany(
        "SaleOrderLine",
        related_name="order",
        description="Order Lines",
    )

    # === Totals (Computed) ===
    subtotal = Monetary(
        description="Subtotal",
        calculate="compute_totals",
        store=True,
        currency_field="currency",
    )
    total_discount = Monetary(
        description="Total Discount",
        calculate="compute_totals",
        store=True,
        currency_field="currency",
    )
    total_tax = Monetary(
        description="Total Tax",
        calculate="compute_totals",
        store=True,
        currency_field="currency",
    )
    total = Monetary(
        description="Total",
        calculate="compute_totals",
        store=True,
        currency_field="currency",
    )

    # === Progress Tracking (Computed) ===
    invoice_status = Selection(
        choices=["Nothing to Invoice", "To Invoice", "Fully Invoiced"],
        description="Invoice Status",
        calculate="compute_invoice_status",
        store=True,
        clone=False,
    )
    # === Related Documents (Computed) ===
    invoices_count = Integer(
        description="Invoices Count",
        calculate="compute_invoices_count",
        store=False,
    )
    down_payment_total = Monetary(
        description="Down Payments Invoiced",
        hint="Total of posted down-payment (advance) invoices for this order.",
        calculate="compute_down_payment_total",
        store=False,
        currency_field="currency",
    )

    # === Online Payment ===
    can_pay_online = Boolean(
        description="Can Pay Online",
        calculate="compute_can_pay_online",
        store=False,
    )

    # === Address Formatting (for Portal) ===
    invoice_address_display_name = Char(
        description="Invoice Address Display Name",
        calculate="compute_invoice_address_display_name",
        store=False,
    )
    invoice_address_formatted = Text(
        description="Invoice Address Formatted",
        related_field="invoice_address__formatted_address",
        store=False,
    )
    delivery_address_display_name = Char(
        description="Delivery Address Display Name",
        calculate="compute_delivery_address_display_name",
        store=False,
    )
    delivery_address_formatted = Text(
        description="Delivery Address Formatted",
        related_field="delivery_address__formatted_address",
        store=False,
    )

    @Model.calculate("invoice_address", "invoice_address__parent")
    async def compute_invoice_address_display_name(self):
        for record in self:
            await record.fetch_related("invoice_address", "invoice_address__parent")
            if record.invoice_address:
                if record.invoice_address.parent:
                    record.invoice_address_display_name = record.invoice_address.parent.name
                else:
                    record.invoice_address_display_name = record.invoice_address.name

    @Model.calculate("delivery_address", "delivery_address__parent")
    async def compute_delivery_address_display_name(self):
        for record in self:
            await record.fetch_related("delivery_address", "delivery_address__parent")
            if record.delivery_address:
                if record.delivery_address.parent:
                    record.delivery_address_display_name = record.delivery_address.parent.name
                else:
                    record.delivery_address_display_name = record.delivery_address.name

    # === Content ===
    note = Text(description="Internal Notes")
    terms_conditions = Text(
        description="Terms & Conditions",
        hint="Displayed on printed quote/order",
    )

    # === Customer Signature ===
    signature = File(
        description="Customer Signature",
        hint="Digital signature from customer",
        clone=False,
    )
    signed_by = Char(
        max_length=255,
        description="Signed By",
        clone=False,
    )
    signed_on = Datetime(
        description="Signed On",
        clone=False,
    )

    # === Document-level Discount ===
    global_discount_type = Selection(
        choices=["Percentage", "Fixed"],
        description="Discount Type",
    )
    global_discount = Float(
        description="Document Discount",
        default=0.0,
    )

    # === Coupon (Unified Promo Codes + Gift Cards) ===
    coupon_code_input = Char(
        max_length=50,
        description="Enter Coupon Code",
        store=False,
        hint="Enter a coupon or gift card code",
    )

    # Discount coupon (reduces order total)
    discount_coupon = ManyToOne(
        "Coupon",
        related_name="discount_orders",
        description="Discount Coupon",
        on_delete="SET NULL",
        hint="Applied discount coupon",
    )
    coupon_discount = Monetary(
        description="Coupon Discount",
        calculate="compute_coupon_discount",
        store=True,
        currency_field="currency",
    )

    # Gift card coupons (payment method)
    applied_coupons = OneToMany(
        "SaleOrderCoupon",
        related_name="order",
        description="Gift Cards Applied",
    )
    gift_card_amount = Monetary(
        description="Gift Card Amount",
        calculate="compute_gift_card_amount",
        store=True,
        currency_field="currency",
    )
    amount_due = Monetary(
        description="Amount Due",
        calculate="compute_amount_due",
        store=True,
        currency_field="currency",
        hint="Total minus gift cards applied",
    )

    # Generated coupons (gift cards sold on this order)
    generated_coupons = OneToMany(
        "Coupon",
        related_name="source_order",
        description="Generated Gift Cards",
    )

    # =========================================================================
    # CREATE OVERRIDE
    # =========================================================================

    async def create(cls, records):
        """Override create to generate sequence number and set defaults."""
        env = env_ctx.get()
        Sequence = get_model("Sequence")

        for record in records:
            # Generate sequence number if name is not provided or is "Draft"
            if not record.get("name") or record.get("name") == "Draft":
                record_date = record.get("date") or date.today()
                if isinstance(record_date, str):
                    record_date = date.fromisoformat(record_date)

                record["name"] = await Sequence.get_next("sale_order_sequence", record_date)

            # Apply default pricelist if not provided (async default can't be resolved by ORM)
            if not record.get("pricelist"):
                default_pricelist = await cls.get_default_pricelist()
                if default_pricelist:
                    record["pricelist"] = default_pricelist.id

            # Apply default invoice policy from configuration if not provided
            if not record.get("invoice_policy"):
                Configuration = get_model("Configuration")
                company_id = env.default_company_id
                policy = await Configuration.get_config("sale_invoice_policy", company_id)
                if policy:
                    record["invoice_policy"] = policy

        return await super().create(records)

    # =========================================================================
    # DEFAULTS
    # =========================================================================

    async def get_default_pricelist(cls):
        """Get default pricelist for the user's company, including global (no-company) pricelists."""
        env = env_ctx.get()
        Pricelist = get_model("Pricelist")
        company_id = env.default_company_id
        if company_id:
            pricelist = (
                await Pricelist.filter(
                    Q(company=company_id) | Q(company__isnull=True),
                    active=True,
                )
                .order_by("sequence ASC")
                .first()
            )
            if pricelist:
                return pricelist
        # Fallback: any active pricelist regardless of company
        return await Pricelist.filter(active=True).order_by("sequence ASC").first()

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate(
        "lines",
        "lines__subtotal",
        "lines__price_total",
        "lines__taxes",
        "coupon_discount",
        "global_discount",
        "global_discount_type",
    )
    async def compute_totals(self):
        """Compute order totals from lines."""
        await self.fetch_related("lines", "currency")

        subtotal = 0.0
        total_tax = 0.0
        total_discount = 0.0

        for line in self.lines or []:
            if line.display_type == "Product":
                line_subtotal = line.subtotal or 0.0
                subtotal += line_subtotal

                # Derive tax from line's already-computed price_total
                # (price_total = subtotal + tax, computed by SaleOrderLine.compute_amounts)
                total_tax += (line.price_total or 0.0) - line_subtotal

                # Calculate discount amount
                if line.discount and line.quantity and line.unit_price:
                    original = line.quantity * line.unit_price
                    total_discount += original * (line.discount / 100)

        rounding = self.currency.rounding if self.currency else 0.01

        # Document-level (global) discount, applied on the net subtotal.
        global_discount_amount = self._compute_global_discount_amount(subtotal)

        # Add coupon + global discounts to the displayed discount total
        total_discount += (self.coupon_discount or 0.0) + global_discount_amount

        self.subtotal = round_float(subtotal, rounding=rounding)
        self.total_tax = round_float(total_tax, rounding=rounding)
        self.total_discount = round_float(total_discount, rounding=rounding)
        self.total = round_float(
            subtotal + total_tax - (self.coupon_discount or 0.0) - global_discount_amount,
            rounding=rounding,
        )

    def _compute_global_discount_amount(self, subtotal: float) -> float:
        """Resolve the document-level discount to an absolute amount.

        Percentage discounts apply to the net subtotal; fixed discounts are
        taken as-is. Capped so the discount can't exceed the subtotal.
        """
        if not self.global_discount:
            return 0.0
        if self.global_discount_type == "Percentage":
            amount = subtotal * (self.global_discount / 100.0)
        elif self.global_discount_type == "Fixed":
            amount = self.global_discount
        else:
            return 0.0
        return max(0.0, min(amount, subtotal))

    @Model.calculate("discount_coupon", "lines", "lines__subtotal")
    async def compute_coupon_discount(self):
        """Compute discount from applied discount coupon."""
        for record in self:
            if not record.discount_coupon:
                record.coupon_discount = 0.0
                continue

            await record.fetch_related("discount_coupon")
            discount = await record.discount_coupon.calculate_discount(record)

            await record.fetch_related("currency")
            rounding = record.currency.rounding if record.currency else 0.01
            record.coupon_discount = round_float(discount, rounding=rounding)

    @Model.calculate("applied_coupons", "applied_coupons__amount")
    async def compute_gift_card_amount(self):
        """Compute total gift card coupon amount applied."""
        await self.fetch_related("applied_coupons")

        total = 0.0
        for gc in self.applied_coupons or []:
            total += gc.amount or 0.0

        await self.fetch_related("currency")
        rounding = self.currency.rounding if self.currency else 0.01
        self.gift_card_amount = round_float(total, rounding=rounding)

    @Model.calculate("total", "gift_card_amount")
    async def compute_amount_due(self):
        """Compute amount due after gift cards."""
        for record in self:
            total = record.total or 0.0
            gc_amount = record.gift_card_amount or 0.0

            await record.fetch_related("currency")
            rounding = record.currency.rounding if record.currency else 0.01
            record.amount_due = round_float(max(0, total - gc_amount), rounding=rounding)

    @Model.calculate("lines", "lines__qty_invoiced", "lines__quantity", "invoice_policy", "state")
    async def compute_invoice_status(self):
        """Compute invoice status based on lines."""
        if self.state not in ["Confirmed", "Done"]:
            self.invoice_status = "Nothing to Invoice"
            return

        await self.fetch_related("lines")

        total_to_invoice = 0.0
        total_invoiced = 0.0

        for line in self.lines or []:
            if line.display_type != "Product":
                continue

            if self.invoice_policy == "Delivered Quantities":
                # qty_delivered is added by sale_inventory module via __inherit__
                qty_delivered = line.qty_delivered if line.qty_delivered else 0.0
                to_invoice = qty_delivered - (line.qty_invoiced or 0.0)
            else:  # Ordered
                to_invoice = (line.quantity or 0.0) - (line.qty_invoiced or 0.0)

            total_to_invoice += max(0, to_invoice)
            total_invoiced += line.qty_invoiced or 0.0

        if total_to_invoice > 0:
            self.invoice_status = "To Invoice"
        elif total_invoiced > 0:
            self.invoice_status = "Fully Invoiced"
        else:
            self.invoice_status = "Nothing to Invoice"

    @Model.calculate()
    async def compute_invoices_count(self):
        """Count related invoices."""
        env = env_ctx.get()
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        # Get invoice lines linked to this order's lines
        await self.fetch_related("lines")
        line_ids = [line.id for line in self.lines or []]

        if not line_ids:
            self.invoices_count = 0
            return

        # Count unique invoices
        invoice_lines = (
            await FinancialDocumentLine.filter(sale_lines__id__in=line_ids).prefetch_related("financial_document").all()
        )

        invoice_ids = set()
        for il in invoice_lines:
            if il.financial_document:
                invoice_ids.add(il.financial_document.id)

        # Down-payment invoices aren't linked through order lines; include them so the
        # single "Invoices" button covers them too.
        invoice_ids |= await self._down_payment_invoice_ids()

        self.invoices_count = len(invoice_ids)

    async def _down_payment_invoice_ids(self):
        """IDs of the down-payment (advance) invoices recorded against this order."""
        SaleOrderDownPayment = get_model("SaleOrderDownPayment")
        dps = await SaleOrderDownPayment.filter(order=self.id).prefetch_related("invoice").all()
        return {dp.invoice.id for dp in dps if dp.invoice}

    @Model.calculate("down_payments", "down_payments__invoice__state", "down_payments__invoice__total_amount")
    async def compute_down_payment_total(self):
        """Total the order's posted down-payment (advance) invoices, so the order shows
        at a glance that an advance has been taken (and how much)."""
        await self.fetch_related("down_payments")
        total = 0.0
        for dp in self.down_payments or []:
            await dp.fetch_related("invoice")
            inv = dp.invoice
            if inv and inv.state == "Posted":
                total += inv.total_amount or 0.0
        self.down_payment_total = total

    @Model.calculate()
    async def compute_can_pay_online(self):
        """Check if online payment is available (payment integrations configured)."""
        for record in self:
            if record.state not in ("Quote", "Sent"):
                record.can_pay_online = False
                continue

            try:
                Integration = get_model("Integration")
                integrations = await Integration.get_payment_integrations()
                record.can_pay_online = len(integrations) > 0
            except Exception:
                record.can_pay_online = False

    # =========================================================================
    # UI EFFECTS
    # =========================================================================

    @Model.ui_effect("contact")
    async def on_contact_change(self):
        """Auto-populate fields when customer changes."""
        if not self.contact:
            return

        await self.fetch_related("contact", "contact__pricelist", "contact__tax_rule", "contact__parent")
        env = env_ctx.get()

        # Set pricelist from customer
        if self.contact.pricelist:
            self.pricelist = self.contact.pricelist
            await self.fetch_related("pricelist")
            if self.pricelist and self.pricelist.currency:
                self.currency = self.pricelist.currency

        # Set payment terms from customer
        if self.contact.customer_payment_terms:
            self.payment_terms = self.contact.customer_payment_terms

        # Set tax rule from customer or auto-detect
        if self.contact.tax_rule:
            self.tax_rule = self.contact.tax_rule
        else:
            # Try to auto-detect tax rule
            TaxRule = get_model("TaxRule")
            fp = await TaxRule.get_tax_rule(self.contact, self.company)
            if fp:
                self.tax_rule = fp

        # Check if the contact's related company has specific address children
        Contact = get_model("Contact")
        lookup_contact = self.contact.parent if self.contact.parent else self.contact
        addresses = await Contact.filter(parent=lookup_contact).all()

        has_invoice_addr = any(a.type == "Invoice Address" for a in addresses)
        has_delivery_addr = any(a.type == "Delivery Address" for a in addresses)

        if has_invoice_addr or has_delivery_addr:
            self.different_address = True
            await self._set_default_addresses()
        else:
            self.different_address = False
            self.invoice_address = self.contact
            self.delivery_address = self.contact

    @Model.ui_effect("different_address")
    async def on_different_address_change(self):
        """Toggle address fields based on the different address switch."""
        if not self.contact:
            return

        if self.different_address:
            await self._set_default_addresses()
        else:
            self.invoice_address = self.contact
            self.delivery_address = self.contact

    @Model.ui_effect("pricelist")
    async def on_pricelist_change(self):
        """Update currency when pricelist changes."""
        if self.pricelist:
            await self.fetch_related("pricelist", "pricelist__currency")
            if self.pricelist.currency:
                self.currency = self.pricelist.currency

    @Model.ui_effect("company")
    async def on_company_change(self):
        """Update defaults when company changes."""
        if self.company:
            await self.fetch_related("company")

            # Set default pricelist for the company
            if not self.pricelist:
                env = env_ctx.get()
                Pricelist = get_model("Pricelist")
                default_pricelist = (
                    await Pricelist.filter(
                        company=self.company,
                        active=True,
                    )
                    .order_by("sequence ASC")
                    .first()
                )
                if default_pricelist:
                    self.pricelist = default_pricelist
                    await self.fetch_related("pricelist")
                    if self.pricelist.currency:
                        self.currency = self.pricelist.currency
                        return  # Currency set from pricelist

            # Fallback to company currency if no pricelist
            if self.company.currency and not self.currency:
                self.currency = self.company.currency

    async def action_add_shipping(self):
        """Open wizard to add or change shipping method."""
        return {
            "type": "wizard",
            "model": "AddShippingWizard",
            "title": "Add Shipping",
            "ctx": {"default_order": self.id},
        }

    @Model.ui_effect("coupon_code_input")
    async def on_coupon_code_input(self):
        """Apply coupon when code is entered (auto-detects type)."""
        if not self.coupon_code_input:
            return

        env = env_ctx.get()
        Coupon = get_model("Coupon")

        code_str = self.coupon_code_input.upper().strip()

        # Find the coupon
        coupon = await Coupon.filter(code=code_str, active=True).first()

        if not coupon:
            raise UserError("Invalid coupon code.")

        # Validate the coupon
        await self.fetch_related("contact")
        is_valid, error = await coupon.is_valid(self, self.contact)
        if not is_valid:
            raise UserError(error)

        if coupon.coupon_type == "Discount":
            # Apply as discount coupon
            if self.discount_coupon:
                raise UserError("A discount coupon is already applied. Remove it first.")
            self.discount_coupon = coupon
        else:
            # Gift Card - will be handled by action method
            # Show message to user about the gift card balance
            await coupon.fetch_related("currency")
            raise UserError(
                f"This is a gift card with balance {coupon.current_balance} {coupon.currency.symbol if coupon.currency else ''}. "
                f"Use the 'Apply Gift Card' button to use it as payment."
            )

        self.coupon_code_input = ""  # Clear the input

    # =========================================================================
    # HELPER METHODS
    # =========================================================================

    async def _set_default_addresses(self):
        """Set default invoice and delivery addresses from contact.

        Looks up the related company (via parent field) to find typed address
        children. If the contact IS the company (no parent), looks at its own
        children. Falls back to the contact itself if no typed address found.
        """
        if not self.contact:
            return

        env = env_ctx.get()
        Contact = get_model("Contact")

        await self.fetch_related("contact__parent")
        lookup_contact = self.contact.parent if self.contact.parent else self.contact

        # Find address children of the company
        addresses = await Contact.filter(parent=lookup_contact).all()

        invoice_addr = None
        delivery_addr = None

        for addr in addresses:
            if addr.type == "Invoice Address" and not invoice_addr:
                invoice_addr = addr
            elif addr.type == "Delivery Address" and not delivery_addr:
                delivery_addr = addr

        # Set addresses, defaulting to main contact if no specific address
        self.invoice_address = invoice_addr or self.contact
        self.delivery_address = delivery_addr or self.contact

    async def _check_credit_limit(self):
        """Check if customer has available credit."""
        if not self.contact:
            return

        await self.fetch_related("contact")

        # Check credit limit (added by invoicing module, which sales depends on)
        result = await self.contact.check_credit_limit(self.total or 0)
        if result.get("exceeded") or result.get("on_hold"):
            raise UserError(result.get("message", "Customer credit limit exceeded"))

    async def _generate_order_number(self):
        """Generate order number from sequence."""
        Sequence = get_model("Sequence")
        return await Sequence.get_next("sale_order_sequence", self.date)

    async def _record_coupon_usage(self):
        """Record discount coupon usage on order confirmation."""
        if not self.discount_coupon:
            return

        env = env_ctx.get()
        CouponUsage = get_model("CouponUsage")

        await self.fetch_related("discount_coupon", "contact")

        await CouponUsage.create(
            coupon=self.discount_coupon,
            order=self,
            contact=self.contact,
            discount_amount=self.coupon_discount or 0.0,
            company=self.company,
        )

    async def _process_gift_card_payments(self):
        """Process gift card coupon payments on order confirmation."""
        await self.fetch_related("applied_coupons")

        if not self.applied_coupons:
            return

        env = env_ctx.get()
        Coupon = get_model("Coupon")

        for application in self.applied_coupons:
            await application.fetch_related("coupon")
            if application.coupon and application.amount:
                # Deduct from gift card balance
                await Coupon.use_balance(
                    [application.coupon],
                    amount=application.amount,
                    order=self,
                    description=f"Payment for order {self.name}",
                )

    async def _generate_gift_cards(self):
        """Generate gift card coupons for gift card products in the order."""
        await self.fetch_related("lines")

        env = env_ctx.get()
        Coupon = get_model("Coupon")

        for line in self.lines or []:
            if line.display_type != "Product":
                continue

            await line.fetch_related("product_variant", "product_variant__product")
            if not line.product_variant:
                continue

            product = line.product_variant.product

            # Check if product is a gift card type
            if product and product.is_gift_card:
                # Generate one gift card coupon per unit ordered
                for _ in range(int(line.quantity or 1)):
                    await Coupon.create_gift_card_from_order_line(line)

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_add_optional_products(self):
        """Add the cross-sell / optional products of the order's products as lines.

        For each product line, looks up its product's `optional_products` and adds
        any not already on the order (qty 1, at the variant's sale price). Only on
        an editable quotation. Returns the number of lines added.
        """
        if self.state not in ["Quote", "Sent"]:
            raise UserError("Optional products can only be added to a draft quotation.")

        await self.fetch_related("lines")
        SaleOrderLine = get_model("SaleOrderLine")

        existing = {
            l.product_variant_id for l in (self.lines or []) if l.display_type == "Product" and l.product_variant_id
        }

        suggestions = {}
        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant_id:
                continue
            await line.fetch_related("product_variant", "product_variant__optional_products")
            for opt in line.product_variant.optional_products or []:
                if opt.id not in existing and opt.id not in suggestions:
                    suggestions[opt.id] = opt

        added = 0
        for variant in suggestions.values():
            await variant.get_display_name()
            price = await variant.get_sale_price()
            await SaleOrderLine.create(
                order=self,
                display_type="Product",
                description=variant.display_name or variant.name or "",
                product_variant=variant,
                quantity=1.0,
                unit_price=price or 0.0,
            )
            added += 1
        return added

    async def action_send(self):
        """Send quote/order to customer via email."""
        if self.state not in ["Quote", "Sent", "Confirmed", "Done"]:
            raise UserError("Cannot send in current state.")

        # Mark a draft quote as Sent once it has been sent to the customer.
        if self.state == "Quote":
            await self.update(state="Sent")

        EmailTemplate = get_model("EmailTemplate")
        template = await EmailTemplate.filter(identifier="sale_order_send_template").first()

        # Include contact directly so frontend doesn't need to fetch
        await self.fetch_related("contact")
        contacts = []
        if self.contact:
            contacts.append(
                {
                    "id": self.contact.id,
                    "name": self.contact.name,
                    "email": self.contact.email,
                }
            )

        return {
            "type": "send_message",
            "model": "SaleOrder",
            "record_id": self.id,
            "template_id": template.id if template else None,
            "contacts": contacts,
        }

    async def action_confirm(self):
        """Confirm the quote as a sales order."""
        if self.state not in ("Quote", "Sent"):
            raise UserError("Only draft quotes can be confirmed.")

        await self.fetch_related("lines")
        if not self.lines:
            raise UserError("Cannot confirm an order without lines.")

        # Check credit limit
        await self._check_credit_limit()

        await self.update(state="Confirmed")

        # Post-confirmation processing
        await self._record_coupon_usage()
        await self._process_gift_card_payments()
        await self._generate_gift_cards()

    async def action_cancel(self):
        """Cancel the order."""
        if self.state == "Done":
            raise UserError("Completed orders cannot be cancelled.")

        await self.update(state="Cancelled")

    async def action_reset_draft(self):
        """Reset cancelled order to draft."""
        if self.state != "Cancelled":
            raise UserError("Only cancelled orders can be reset to draft.")

        await self.update(state="Quote")

    async def action_mark_done(self):
        """Mark order as done when all invoices are complete."""
        if self.state != "Confirmed":
            raise UserError("Only confirmed orders can be marked as done.")

        if self.invoice_status != "Fully Invoiced":
            raise UserError("Order has pending invoices.")

        await self.update(state="Done")

    async def action_create_invoice(self):
        """Open invoice creation wizard."""
        if self.state != "Confirmed":
            raise UserError("Only confirmed orders can be invoiced.")

        if self.invoice_status == "Fully Invoiced":
            raise UserError("This order is already fully invoiced.")

        return {
            "type": "wizard",
            "model": "CreateInvoiceWizard",
            "title": "Create Invoice",
            "ctx": {
                "active_id": self.id,
                "default_order": self.id,
            },
        }

    async def action_view_invoices(self):
        """View related invoices."""
        await self.fetch_related("lines")

        # Get invoice IDs through line links
        env = env_ctx.get()
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        line_ids = [line.id for line in self.lines or []]
        if not line_ids:
            raise UserError("No order lines found.")

        invoice_lines = (
            await FinancialDocumentLine.filter(sale_lines__id__in=line_ids).prefetch_related("financial_document").all()
        )

        invoice_ids = set(il.financial_document.id for il in invoice_lines if il.financial_document)
        # Down-payment invoices are linked via SaleOrderDownPayment, not order lines.
        invoice_ids |= await self._down_payment_invoice_ids()
        invoice_ids = list(invoice_ids)

        if not invoice_ids:
            raise UserError("No invoices found for this order.")

        # Return single invoice directly, or list for multiple
        if len(invoice_ids) == 1:
            return await get_action(
                model="FinancialDocument",
                record_id=invoice_ids[0],
            )

        return await get_action(
            identifier="financial_document_customer_invoice_action",
            global_filter=f"Q(id__in={invoice_ids})",
        )

    async def action_create_return(self):
        """Create a draft customer return (RMA) pre-filled from this order's
        product lines. Quantities default to the ordered amount — the user trims
        them to what was actually returned, then confirms to issue a credit note."""
        if self.state not in ("Confirmed", "Done"):
            raise UserError("Only confirmed orders can be returned.")

        await self.fetch_related("lines", "contact", "currency", "company")
        SaleReturn = get_model("SaleReturn")
        SaleReturnLine = get_model("SaleReturnLine")

        sale_return = await SaleReturn.create(
            sale_order=self,
            contact=self.contact,
            company=self.company,
            currency=self.currency,
        )

        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue
            await line.fetch_related("taxes")
            tax_ids = [["L", t.id] for t in (line.taxes or [])]
            await SaleReturnLine.create(
                sale_return=sale_return,
                sale_order_line=line,
                product_variant=line.product_variant,
                description=line.description,
                quantity=line.quantity or 0.0,
                unit_price=line.unit_price or 0.0,
                taxes=tax_ids,
            )

        return await get_action(model="SaleReturn", record_id=sale_return.id)

    async def action_view_returns(self):
        """View customer returns raised against this order."""
        await self.fetch_related("returns")
        return_ids = [r.id for r in (self.returns or [])]
        if not return_ids:
            raise UserError("No returns found for this order.")
        return await get_action(
            identifier="sale_return_action",
            global_filter=f"Q(id__in={return_ids})",
        )

    async def action_apply_coupon(self, code: str):
        """
        Apply a coupon to the order (auto-detects discount vs gift card).

        Args:
            code: Coupon code string to apply
        """
        if self.state not in ("Quote", "Sent"):
            raise UserError("Coupons can only be applied to draft orders.")

        env = env_ctx.get()
        Coupon = get_model("Coupon")
        SaleOrderCoupon = get_model("SaleOrderCoupon")

        # Find the coupon (case-insensitive search)
        coupon = await Coupon.filter(
            code__iexact=code.strip(),
            active=True,
        ).first()

        if not coupon:
            raise UserError("Invalid coupon code.")

        # Validate the coupon
        await self.fetch_related("contact")
        is_valid, error = await coupon.is_valid(self, self.contact)
        if not is_valid:
            raise UserError(error)

        if coupon.coupon_type == "Discount":
            # Apply as discount coupon
            if self.discount_coupon:
                raise UserError("A discount coupon is already applied. Remove it first.")

            await self.update(discount_coupon=coupon)

            return {
                "type": "notification",
                "message": f"Discount coupon '{code}' applied!",
            }

        else:
            # Gift Card - apply as payment
            # Check currency match
            await coupon.fetch_related("currency")
            await self.fetch_related("currency")
            if coupon.currency and self.currency:
                if coupon.currency.id != self.currency.id:
                    raise UserError("Gift card currency does not match order currency.")

            # Check if already applied
            await self.fetch_related("applied_coupons")
            for ac in self.applied_coupons or []:
                await ac.fetch_related("coupon")
                if ac.coupon and ac.coupon.id == coupon.id:
                    raise UserError("This gift card is already applied to this order.")

            # Determine amount to apply
            remaining = (self.total or 0.0) - (self.gift_card_amount or 0.0)
            usable = await coupon.get_usable_amount(remaining)

            if usable <= 0:
                raise UserError("No amount to apply from this gift card.")

            # Create the application record
            await SaleOrderCoupon.create(
                order=self,
                coupon=coupon,
                amount=usable,
                company=self.company,
            )

            return {
                "type": "notification",
                "message": f"Gift card applied! Amount: {usable}",
            }

    async def action_remove_discount_coupon(self):
        """Remove the applied discount coupon."""
        if self.state not in ("Quote", "Sent"):
            raise UserError("Coupons can only be removed from draft orders.")

        await self.update(discount_coupon=None)

    async def action_remove_gift_card(self, coupon_id: int):
        """Remove a gift card coupon from the order."""
        if self.state not in ("Quote", "Sent"):
            raise UserError("Gift cards can only be removed from draft orders.")

        env = env_ctx.get()
        SaleOrderCoupon = get_model("SaleOrderCoupon")

        # Find and delete the application
        application = await SaleOrderCoupon.filter(
            order=self,
            coupon__id=coupon_id,
        ).first()

        if application:
            await SaleOrderCoupon.delete([application])

    async def action_pay_online(self, amount: float = None):
        """
        Portal action: Initiate online payment for a quote.

        Only available in Quote state. Amount is editable but capped at order total.

        Args:
            amount: Payment amount (defaults to order total, max is order total)
        """
        if self.state not in ("Quote", "Sent"):
            raise UserError("Online payment is only available for quotes (Quote state).")

        await self.fetch_related("currency", "company", "contact")

        # Determine payment amount (default to total, cap at total)
        max_amount = float(self.total or 0)
        if amount is None:
            amount = max_amount
        else:
            amount = float(amount)
            if amount <= 0:
                raise UserError("Payment amount must be greater than zero.")
            if amount > max_amount:
                raise UserError(f"Payment amount cannot exceed the order total ({max_amount}).")

        # Get available payment integrations
        env = env_ctx.get()
        try:
            Integration = get_model("Integration")
            integrations = await Integration.get_payment_integrations()
        except Exception:
            integrations = []

        if not integrations:
            raise UserError("No payment methods are configured. Please contact support.")

        # If only one integration, initiate payment directly
        if len(integrations) == 1:
            integration = integrations[0]
            return await self._initiate_payment_with_integration(integration, amount)

        # Multiple integrations - return data for frontend modal
        integration_list = []
        for i in integrations:
            integration_list.append(
                {
                    "id": i.id,
                    "name": i.name,
                    "display_name": i.get_payment_display_name(),
                }
            )

        return {
            "type": "payment_selection",
            "integrations": integration_list,
            "amount": amount,
            "max_amount": max_amount,
            "currency": self.currency.name if self.currency else "",
            "document_id": self.id,
            "document_model": "SaleOrder",
            "editable_amount": True,
        }

    async def _initiate_payment_with_integration(self, integration, amount: float, signature_data: dict = None):
        """
        Initiate payment with a specific integration.
        Creates transaction and returns redirect URL.

        Args:
            integration: The payment integration to use
            amount: Payment amount
            signature_data: Optional signature data to store for post-payment confirmation
        """
        env = env_ctx.get()
        PaymentTransaction = get_model("PaymentTransaction")

        await self.fetch_related("company", "currency", "contact")

        # Prepare pending action data (for post-payment order confirmation)
        pending_action_data = None
        if signature_data:
            pending_action_data = {"signature_data": signature_data}

        # Create transaction with return_path for post-payment redirect
        transaction = await PaymentTransaction.create(
            integration=integration.id,
            document_model="SaleOrder",
            document_id=self.id,
            amount=amount,
            currency=self.currency.id if self.currency else None,
            contact=self.contact.id if self.contact else None,
            company=self.company.id if self.company else None,
            pending_action_data=pending_action_data,
            # Ecommerce carts return to the shop's thankyou page; portal/quote
            # payments return to the portal document.
            return_path=(
                f"/shop/checkout/thankyou/{self.id}" if self.origin == "Ecommerce" else f"/portal/quotes/{self.id}"
            ),
        )

        base_url = await get_app_config("base_url", self.company.id if self.company else None) or ""

        return_url = f"{base_url}/api/online_payment/return"
        cancel_url = f"{base_url}/api/online_payment/cancel"

        # Initiate with integration
        result = await transaction.initiate_payment(
            return_url=return_url,
            cancel_url=cancel_url,
        )

        # Handle based on integration type
        redirect_url = result.get("redirect_url") or result.get("checkout_url")
        if redirect_url:
            return {"type": "url", "url": redirect_url}

        # For embedded JS or other types, return the full result
        return {
            "type": "payment_initiated",
            "transaction_id": transaction.id,
            "reference": transaction.reference,
            **result,
        }

    async def action_accept_and_pay(self, amount: float = None):
        """
        Portal action: Accept (sign) the quote AND initiate payment in one step.

        This is called from the portal signature modal. The flow is:
        1. Validate the order can be confirmed (Quote state, has lines)
        2. Initiate payment (order stays in Quote)
        3. Order is confirmed ONLY when payment succeeds (via webhook/return)

        This prevents orders from being confirmed when payment is cancelled.

        Returns redirect URL to payment gateway.
        """
        # Validate the order CAN be confirmed (but don't confirm yet)
        if self.state not in ("Quote", "Sent"):
            raise UserError("Only quotes can be accepted.")

        await self.fetch_related("lines")
        if not self.lines:
            raise UserError("Cannot accept a quote without lines.")

        # Check credit limit before proceeding
        await self._check_credit_limit()

        await self.fetch_related("currency", "company", "contact")

        # Capture signature data (saved by portal route before calling this method)
        # This will be stored in the transaction and applied when payment succeeds
        signature_data = {
            "signature": self.signature,
            "signed_by": self.signed_by,
        }

        # Determine payment amount (default to total, cap at total)
        max_amount = float(self.total or 0)
        if amount is None:
            amount = max_amount
        else:
            amount = float(amount)
            if amount <= 0:
                raise UserError("Payment amount must be greater than zero.")
            if amount > max_amount:
                raise UserError(f"Payment amount cannot exceed the order total ({max_amount}).")

        # Get available payment integrations
        env = env_ctx.get()
        try:
            Integration = get_model("Integration")
            integrations = await Integration.get_payment_integrations()
        except Exception:
            integrations = []

        if not integrations:
            # No payment integrations - confirm immediately (fallback to old behavior)
            await self.action_confirm()
            return {"type": "success", "message": "Order confirmed successfully."}

        # If only one integration, initiate payment directly
        if len(integrations) == 1:
            integration = integrations[0]
            return await self._initiate_payment_with_integration(integration, amount, signature_data=signature_data)

        # Multiple integrations - return data for frontend modal
        # Note: For multiple providers, confirmation happens on payment success
        integration_list = []
        for i in integrations:
            integration_list.append(
                {
                    "id": i.id,
                    "name": i.name,
                    "display_name": i.get_payment_display_name(),
                }
            )

        return {
            "type": "payment_selection",
            "integrations": integration_list,
            "amount": amount,
            "max_amount": max_amount,
            "currency": self.currency.name if self.currency else "",
            "document_id": self.id,
            "document_model": "SaleOrder",
            "editable_amount": True,
            "signature_data": signature_data,  # Pass to frontend for later use
        }
