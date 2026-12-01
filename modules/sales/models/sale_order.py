# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.utils import compare, money_is_zero, round_float
from datetime import timedelta
import logging

logger = logging.getLogger(__name__)


class SaleOrder(Model):
    _verbose_name = "Sales Order"
    # An order number is unique WITHIN its company, not across the group. Each company
    # numbers its own documents, so two companies may both hold SO-2026-00001 — a global
    # constraint said otherwise and forced every company to share one counter.
    #
    # Anything that finds records BY this number must scope to the company too; the
    # number alone no longer identifies one order (see the `origin`/`source_document`
    # lookups in sale_mrp and invoicing).
    _unique_together = [("company", "name")]
    # Numbered within the COMPANY, so each company counts its own orders from one and two
    # companies may both hold SO-2026-00001. The number is derived from the orders that
    # exist rather than from a stored counter, so an order arriving by import or API with
    # its own number simply moves the series on instead of leaving a counter behind.
    _numbering = {
        "name": {
            "when": "create",
            "sequence": "sale_order_sequence",
            "date": "date",
        },
    }
    _name_field = "name"
    _collaborate = True
    _track = True
    _follow_fields = ["user", "contact"]  # the salesperson and the customer follow the order
    _order_by = ["date DESC", "name DESC"]
    _global_search = True

    # Controlled edits when confirmed/locked.
    #
    # The two addresses stay editable after confirmation for as long as they still decide
    # something: "ship it to the other warehouse" and "bill it to head office" are ordinary
    # requests on a live order, and freezing them left re-keying the whole order as the only
    # way out. Once nothing is left to ship (or bill), the order's address is a record of
    # where the goods (or the invoices) went, and changing it would make the order name an
    # address nothing was ever sent to. Each address therefore has its own rule granting
    # that one exemption while it is still open. Exemptions of matching rules add up, so
    # `sale_confirmed` freezes the order and the address rules re-open one field each.
    # A delivery-address change follows the goods — the bridge pushes it onto every
    # picking that hasn't gone yet, and narrows `sale_delivery_address_open` to "something
    # is still to deliver" (see SaleOrderInventory in sale_inventory).
    _controlled_edits = [
        {
            "rows": False,
            "id": "sale_confirmed",
            "exclusions": ["terms_conditions", "state", "lines"],
            "condition": "Q(state__in=['Confirmed', 'Done', 'Cancelled'])",
        },
        {
            "rows": False,
            "id": "sale_delivery_address_open",
            "exclusions": ["delivery_address"],
            "condition": "Q(state='Confirmed')",
        },
        {
            "rows": False,
            # Fully Invoiced only: "Nothing to Invoice" on a confirmed order is an order
            # whose invoicing has not started (invoice-on-delivery, nothing shipped yet).
            "id": "sale_invoice_address_open",
            "exclusions": ["invoice_address"],
            "condition": "Q(state='Confirmed') & Q(invoice_status__in=['To Invoice', 'Nothing to Invoice'])",
        },
    ]

    # === Identity Fields ===
    # Unique: this is the document's identity. Nothing refused a second row carrying
    # the same number, so a concurrency bug in the generator went unnoticed until two
    # orders turned up as SO-2026-00022. The number is assigned in create(), so the
    # "Draft" placeholder is never what lands in the column.
    name = Char(
        max_length=50,
        description="Order Number",
        required=True,
        clone=False,
        # Unique per COMPANY, not globally — see `_unique_together`. `create()` replaces
        # the "Draft" placeholder with the sequence number before the row is written, so
        # the column only ever holds real numbers and the constraint holds.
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
        default=lambda self: company_today(),
    )
    validity_date = Date(
        description="Expiration",
        required=True,
        hint="Quote expires after this date",
        # The quote template's validity window, else thirty days — see
        # `compute_from_quote_template`.
        calculate="compute_from_quote_template",
        store=True,
        readonly=False,
    )
    commitment_date = Date(
        description="Commitment Date",
        hint="Promised delivery date to customer",
        required=True,
        default=lambda self: company_today(),
    )

    # === Contact & Addresses ===
    contact = ManyToOne(
        "Contact",
        related_name="sale_orders",
        required=True,
        description="Customer",
        on_delete="RESTRICT",
        # Who the document is raised for: a company, or a person — including one who
        # works at a company. Addresses need no exclusion here: a place is never flagged
        # as a customer (Contact._mirror_commercial_flags_from_company skips them), which
        # is the one rule every customer picker in the product narrows on.
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
        searchable=True,
    )
    contact_address = Text(
        description="Customer Address",
        related_field="contact__formatted_address",
        store=False,
    )
    # Both follow the customer (`compute_addresses`) on every way an order is made — the
    # form, demo/import, the portal, the shop checkout, the API — independent of the
    # "Separate Invoice & Delivery Addresses" setting, which only controls whether the fields
    # are SHOWN, never whether they are stored.
    invoice_address = ManyToOne(
        "Contact",
        related_name="sale_orders_invoice",
        description="Invoice Address",
        on_delete="SET NULL",
        calculate="compute_addresses",
        store=True,
        readonly=False,
    )
    delivery_address = ManyToOne(
        "Contact",
        related_name="sale_orders_delivery",
        description="Delivery Address",
        on_delete="SET NULL",
        calculate="compute_addresses",
        store=True,
        readonly=False,
    )

    # === Pricing ===
    pricelist = ManyToOne(
        "Pricelist",
        related_name="sale_orders",
        description="Pricelist",
        required=True,
        on_delete="RESTRICT",
        # The customer's negotiated list, else the company's default — on EVERY way an
        # order is made (form, CRM, contact, shop, import, API), and still the user's to
        # change. Payment terms and tax rule below follow the customer the same way.
        calculate="compute_pricelist",
        store=True,
        readonly=False,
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
        calculate="compute_payment_terms",
        store=True,
        readonly=False,
    )
    invoice_policy = Selection(
        choices=["Ordered Quantities", "Delivered Quantities"],
        max_length=50,
        required=True,
        default=lambda self: self._default_invoice_policy(),
        description="Invoice Policy",
        hint="Invoice on order confirmation or after delivery. A product with its own invoicing policy overrides this for its lines.",
    )
    tax_rule = ManyToOne(
        "TaxRule",
        related_name="sale_orders",
        description="Tax Rule",
        on_delete="SET NULL",
        calculate="compute_tax_rule",
        store=True,
        readonly=False,
    )

    # === Delivery ===
    # Shipping methods live in the optional `shipping` module; the
    # `shipping_method` link and Add Shipping action are added by the
    # `sale_shipping` bridge when that feature is enabled.
    incoterm = ManyToOne(
        "Incoterm",
        related_name="sale_orders",
        description="Incoterm",
        on_delete="SET NULL",
    )

    # === Sales Team ===
    # The customer's account owner, else whoever raised the order — see `compute_user`.
    user = ManyToOne(
        "User",
        related_name="sale_orders",
        description="Salesperson",
        on_delete="SET NULL",
        required=True,
        filter="Q(groups__identifier='core_internal')",
        calculate="compute_user",
        store=True,
        readonly=False,
    )

    # === Source Tracking ===
    origin = Char(
        max_length=255,
        description="Source",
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
        # Composition: the only relation on this model a duplicate should carry over.
        # Everything else hanging off a SaleOrder (subscriptions, projects, manufacturing
        # and purchase orders, registrations, returns) is an independent document that
        # merely references the order and must never be duplicated with it.
        clone=True,
    )

    # === Quote Template ===
    # Gated behind the `enable_quote_templates` setting (Sales Setup). Selecting a
    # template on a draft quotation populates its lines, terms and validity.
    quote_template = ManyToOne(
        "SaleQuoteTemplate",
        related_name="sale_orders",
        description="Quote Template",
        on_delete="SET NULL",
        hint="Start this quotation from a pre-configured template",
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
    # Cost and margin are seen by the Costs & Margins group only (Sales managers hold it):
    # a margin beside a price IS the cost, so the three are restricted together.
    total_cost = Monetary(
        description="Total Cost",
        calculate="compute_totals",
        store=True,
        currency_field="currency",
        hint="Sum of line costs (unit cost × quantity).",
        groups=["invoicing_costs_margins"],
    )
    margin = Monetary(
        description="Margin",
        calculate="compute_totals",
        store=True,
        currency_field="currency",
        hint="Untaxed revenue after all discounts, minus total cost.",
        groups=["invoicing_costs_margins"],
    )
    margin_percent = Float(
        description="Margin %",
        default=0.0,
        calculate="compute_totals",
        store=True,
        hint="Margin as a percentage of untaxed revenue.",
        groups=["invoicing_costs_margins"],
    )
    tax_breakdown = JSON(
        description="Tax Breakdown",
        calculate="compute_tax_breakdown",
        store=False,
        hint="JSON array of taxes grouped by tax name (e.g. CGST/SGST split)",
    )

    # === Progress Tracking (Computed) ===
    invoice_status = Selection(
        choices=["Nothing to Invoice", "To Invoice", "Fully Invoiced"],
        description="Invoice Status",
        calculate="compute_invoice_status",
        track=True,
        store=True,
        clone=False,
    )
    # A quote past its Expiration date can no longer be accepted ONLINE: the customer
    # portal withdraws Accept & Sign for it (the signing route refuses what the view does
    # not offer). Staff may still confirm it — honouring an expired quote is a business
    # decision, not an error. Not stored: it moves with the calendar, not with a write.
    is_expired = Boolean(
        description="Expired",
        calculate="compute_is_expired",
        store=False,
        hint="The quote's Expiration date has passed, so the customer can no longer accept it online.",
    )

    # === Related Documents (Computed) ===
    invoices_count = Integer(
        description="Invoices Count",
        calculate="compute_invoices_count",
        store=False,
    )
    returns_count = Integer(
        description="Returns Count",
        aggregate=Count("returns"),
        store=False,
    )
    down_payment_total = Monetary(
        description="Down Payments Invoiced",
        hint="Total of posted down-payment (advance) invoices for this order.",
        calculate="compute_down_payment_total",
        store=False,
        currency_field="currency",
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
            if record.invoice_address:
                if record.invoice_address.parent:
                    record.invoice_address_display_name = record.invoice_address.parent.name
                else:
                    record.invoice_address_display_name = record.invoice_address.name
            else:
                record.invoice_address_display_name = ""

    @Model.calculate("delivery_address", "delivery_address__parent")
    async def compute_delivery_address_display_name(self):
        for record in self:
            if record.delivery_address:
                if record.delivery_address.parent:
                    record.delivery_address_display_name = record.delivery_address.parent.name
                else:
                    record.delivery_address_display_name = record.delivery_address.name
            else:
                record.delivery_address_display_name = ""

    # === Content ===
    terms_conditions = Text(
        description="Terms & Conditions",
        hint="Displayed on printed quote/order",
        calculate="compute_from_quote_template",
        store=True,
        readonly=False,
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

    # === Promotions seam ===
    # Coupons, gift cards and loyalty live in the optional `promotions` module,
    # which adds the discount/gift-card fields onto SaleOrder via __inherit__ and
    # feeds them in through `get_additional_discounts()` / `_on_order_confirmed()`.

    # =========================================================================
    # UPDATE OVERRIDE
    # =========================================================================

    async def update(cls, records, **vals):
        """Carry the order's lines onto a new pricelist.

        The form's `on_pricelist_change` effect already reprices what the user is looking
        at, but the form is one of several ways the field moves: the API and importers
        write it directly, a change of customer swaps in their negotiated list, and
        ecommerce switches a cart mid-shop. A price that only follows on one of those paths
        is worse than one that never follows, so the reprice lives here too — this is the
        one place every write passes through.

        Only for orders whose pricelist genuinely MOVES — re-submitting the same one, which
        the form does on every save, changes nothing and must not silently re-fetch prices a
        salesperson has since overridden by hand.

        It runs AFTER the write, so every input pricing depends on — the pricelist, the date
        a rule is valid on, the customer a rule is keyed to, and the line edits in this same
        save — is already the value being saved rather than the one being replaced.
        """
        # Compared before and after, never "is it in vals": both follow the customer as
        # editable computes, and a compute that moves because its input moved (a new
        # customer bringing their own list and rule) is written inside this very update
        # without ever being one of its vals. Keyed on vals, a customer change repriced and
        # retaxed nothing.
        before = {r.id: r.pricelist_id for r in records}
        rule_before = {r.id: r.tax_rule_id for r in records}

        result = await super().update(records, **vals)

        # The tax rule: a new customer's rule (or one picked by hand) is what every line
        # charges from now on — see TaxRule.line_taxes.
        TaxRule = get_model("TaxRule")
        for record in records:
            if record.tax_rule_id == rule_before.get(record.id):
                continue
            await record.fetch_related("lines", "tax_rule")
            await TaxRule.rederive_line_taxes(
                record.lines or [], "Sale", record.tax_rule,
                variant_of=lambda line: line.product_variant_id,
            )

        for record in records:
            if record.pricelist_id == before.get(record.id):
                continue
            # A cart being repriced by the storefront's currency switcher degrades on a
            # missing exchange rate instead of raising — the same posture every other
            # shop surface takes, and set by the one caller that is a public page.
            strict = not record.ctx.get("storefront_pricing")
            for line, unit_price, list_price in await record.repriced_lines(
                required_rate=strict
            ):
                await line.update(unit_price=unit_price, price_unit_original=list_price)
        return result

    async def _default_invoice_policy(cls):
        """Configured invoice policy for the user's company, defaulting to Ordered.

        A class method so a sale line with no order yet (a new line on the form) can ask the
        same question — see SaleOrderLine.invoice_policy."""
        env = env_ctx.get()
        Configuration = get_model("Configuration")
        return await Configuration.get_config("sale_invoice_policy", env.default_company_id) or "Ordered Quantities"

    # =========================================================================
    # DEFAULTS
    # =========================================================================

    async def get_default_pricelist(cls, contact=None):
        """Default pricelist for the company being acted for, including global (no-company)
        pricelists: the first by `sequence` (the drag order of the Pricelists list).

        Given the customer, a pricelist limited to country groups is skipped unless the
        customer's country is in one of them (`Pricelist.allows_country`) — the restriction
        the pricelist's Country Groups declare, honoured here exactly as the storefront
        honours it. When every candidate is restricted away, the first one is still
        returned: an order cannot exist without a pricelist, and the salesperson can pick
        another on the quote.
        """
        env = env_ctx.get()
        Pricelist = get_model("Pricelist")
        country = None
        if contact is not None:
            await contact.fetch_related("country")
            country = contact.country
        # The company being ACTED FOR: the one named by an enclosing `as_company(...)` (a
        # storefront pricing a cart for its own company), else the user's default. Reading
        # `default_company_id` directly ignored that block entirely, so pricing on behalf of
        # a company always fell back to the user's own.
        company_id = env.company_id
        candidates = []
        if company_id:
            # Scoped to the company we are pricing for. Outside an `as_company` block this
            # is the user's DEFAULT company, which is not necessarily among the companies
            # they have ticked in the switcher — and Pricelist is company-scoped, so an
            # unscoped read returned nothing for exactly those users and fell through to the
            # fallback below.
            with as_company(company_id):
                candidates = (
                    await Pricelist.filter(
                        Q(company=company_id) | Q(company__isnull=True),
                        active=True,
                    )
                    .order_by("sequence ASC")
                    .all()
                )
        if not candidates:
            # Fallback: a pricelist belonging to NO company — the shipped `default_pricelist`,
            # which every install loads. Never another company's: quoting a customer at a
            # different legal entity's prices is worse than any error this can raise.
            candidates = (
                await Pricelist.filter(company__isnull=True, active=True)
                .order_by("sequence ASC")
                .all()
            )
        if not candidates:
            return None
        if contact is not None:
            for pricelist in candidates:
                if await pricelist.allows_country(country):
                    return pricelist
        else:
            # No customer to judge a country by: an unrestricted list first, as the
            # storefront does for a visitor whose market is unknown.
            for pricelist in candidates:
                if await pricelist.allows_country(None):
                    return pricelist
        return candidates[0]

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    # The customer's terms. Editable computes (readonly=False): derived when an order is
    # made without them, kept when somebody sets them, derived again when the customer or
    # company changes. One rule on the form, CRM, a contact, the shop and the API alike.

    @Model.calculate("contact", "company")
    async def compute_pricelist(self):
        for record in self:
            # Resolved for the order's own company: a customer's list private to another
            # company is skipped, and the default is that company's.
            with as_company(record.company_id):
                pricelist = await record.contact.get_customer_pricelist() if record.contact else None
                record.pricelist = pricelist or await record.get_default_pricelist(record.contact)

    @Model.calculate("contact", "company")
    async def compute_payment_terms(self):
        """The contact's terms, else the company default (PaymentTerm.for_contact)."""
        PaymentTerm = get_model("PaymentTerm")
        for record in self:
            record.payment_terms = await PaymentTerm.for_contact(
                record.contact, "Sale", record.company_id
            )

    @Model.calculate("contact")
    async def compute_addresses(self):
        """The customer's invoice and delivery addresses — resolved by Contact itself (own
        address book first, the related company's second, the contact as the last resort),
        so every document type defaults the same way."""
        for record in self:
            if not record.contact:
                record.invoice_address = None
                record.delivery_address = None
                continue
            invoice_addr, delivery_addr = await record.contact.resolve_purpose_addresses()
            record.invoice_address = invoice_addr
            record.delivery_address = delivery_addr

    @Model.calculate("contact")
    async def compute_user(self):
        """The customer's account owner, else the salesperson already on the order, else
        whoever is raising it.

        Account ownership beats whoever is logged in, which matters most where the
        logged-in user is the customer: a storefront order used to name the shopper as its
        own salesperson. An unowned account changes nothing — the order keeps the person on
        it.
        """
        records = list(self)
        owner_ids = [
            await record.contact.get_customer_salesperson_id() if record.contact else None
            for record in records
        ]
        owners = {}
        if any(owner_ids):
            # Resolved by id and read elevated: on the storefront this runs as the shopper,
            # who has no read access to User — naming the account's owner on the order is the
            # order's business, not the shopper's. One read for the page.
            with elevate():
                found = await get_model("User").filter(
                    id__in=list({i for i in owner_ids if i})
                ).all()
            owners = {user.id: user for user in found}
        for record, owner_id in zip(records, owner_ids):
            owner = owners.get(owner_id) if owner_id else None
            if owner is not None:
                record.user = owner
                continue
            record.user = record.user or await get_current_user(record)

    @Model.calculate("quote_template")
    async def compute_from_quote_template(self):
        """The template's validity window and terms; without one, thirty days and no terms.

        Only a CHANGE of template derives them again, so a date or wording somebody typed
        stands until a template is (re)picked — a deliberate "start from this template".

        The window opens on the order's company's day. `company` is deliberately not a
        dependency: re-companying an order must not re-derive a validity somebody typed.
        """
        await self.fetch_related("quote_template")
        for record in self:
            template = record.quote_template
            today = await company_today(record.company_id)
            if template and template.validity_days:
                record.validity_date = today + timedelta(days=template.validity_days)
            else:
                record.validity_date = record.validity_date or today + timedelta(days=30)
            if template and template.terms_conditions:
                record.terms_conditions = template.terms_conditions
            else:
                record.terms_conditions = record.terms_conditions

    @Model.calculate("contact", "company", "delivery_address")
    async def compute_tax_rule(self):
        TaxRule = get_model("TaxRule")
        for record in self:
            record.tax_rule = (
                await TaxRule.get_tax_rule(record.contact, record.company, delivery=record.delivery_address)
                if record.contact else None
            )

    @Model.calculate(
        "lines",
        "lines__subtotal",
        "lines__price_total",
        "lines__taxes",
        "lines__cost",
        "lines__quantity",
        "global_discount",
        "global_discount_type",
    )
    async def compute_totals(self):
        """Compute order totals from lines."""
        for record in self:
            await record._recompute_order_totals()

    async def _recompute_order_totals(self):
        """Core total computation, split out so add-ons (e.g. the promotions
        module) can re-declare `compute_totals`' dependency set and feed extra
        document-level discounts through `get_additional_discounts()` — the base
        carries no coupon/gift-card awareness."""
        await self.fetch_related("lines", "currency")

        subtotal = 0.0
        line_taxes = []  # product lines — each one's tax is scaled to its taxable base below
        total_discount = 0.0
        total_cost = 0.0

        for line in self.lines or []:
            if line.display_type == "Product":
                line_subtotal = line.subtotal
                subtotal += line_subtotal

                line_taxes.append(line)

                # Total cost = unit cost × quantity, for the margin below.
                total_cost += line.cost * line.quantity

                # Calculate discount amount
                if line.discount and line.quantity and line.unit_price:
                    original = line.quantity * line.unit_price
                    total_discount += original * (line.discount / 100)

        rounding = self.currency.rounding if self.currency else 0.01

        # Document-level (global) discount, applied on the net subtotal.
        global_discount_amount = self._compute_global_discount_amount(subtotal)

        # Additional document-level discounts (coupons, …) contributed by add-ons.
        extra_discount = await self.get_additional_discounts()
        total_discount += extra_discount + global_discount_amount

        # Every document-level discount is a price reduction (a VAT allowance, EN16931
        # §BG-20), so tax is charged on what is actually paid: each line's tax scales by
        # the fraction of its net that survives the global discount AND its share of any
        # coupon or promotion (`document_discount_allocation`). Tax is linear in the base
        # for a fixed rate, so scaling the line's own computed tax stays exact for
        # exclusive, inclusive and cumulative taxes. Gift cards are a payment, not a
        # discount, and never reach here.
        factor = self._global_discount_factor(subtotal)
        allocation = await self.document_discount_allocation()
        total_tax = sum(
            line_tax_due(line, factor, allocation, rounding) for line in line_taxes
        )

        self.subtotal = round_float(subtotal, rounding=rounding)
        self.total_tax = round_float(total_tax, rounding=rounding)
        self.total_discount = round_float(total_discount, rounding=rounding)
        self.total = round_float(
            subtotal + total_tax - extra_discount - global_discount_amount,
            rounding=rounding,
        )

        # Margin is on untaxed revenue after ALL discounts (line + global + coupon),
        # so it reconciles with the profit actually earned on the order.
        net_revenue = subtotal - extra_discount - global_discount_amount
        self.total_cost = round_float(total_cost, rounding=rounding)
        self.margin = round_float(net_revenue - total_cost, rounding=rounding)
        self.margin_percent = round(self.margin / net_revenue * 100, 2) if net_revenue else 0.0

    async def get_additional_discounts(self) -> float:
        """Seam for document-level discounts beyond line + global discount
        (coupons, promotions). Base returns nothing; the promotions module
        overrides this to subtract the applied coupon discount."""
        return 0.0

    async def document_discount_allocation(self) -> dict:
        """How much of `get_additional_discounts()` each line carries: {line id: amount}.

        A discount reduces the price of specific goods, so the tax on those goods falls
        with it — tax is charged on what the customer pays. The amounts sum to
        `get_additional_discounts()`. Base: none."""
        return {}


    @Model.calculate(
        "lines",
        "lines__taxes",
        "lines__subtotal",
        "lines__price_total",
        "global_discount",
        "global_discount_type",
    )
    async def compute_tax_breakdown(self):
        """Compute the document's tax breakdown for the form, portal and PDF.

        Delegates to Tax.compute_breakdown so split taxes (e.g. India
        CGST/SGST) render as separate component lines while single-account
        taxes collapse to one line under the tax name — the same grouping as
        invoices. Returns a JSON array of {name, amount, currency}.
        """
        Tax = get_model("Tax")

        for record in self:
            await record.fetch_related("currency")

            # Base each line on what is still taxed after the document-level discounts
            # (global, coupon, promotion) so the breakdown reconciles with total_tax —
            # see taxable_fraction.
            subtotal = sum(
                line.subtotal
                for line in (record.lines or [])
                if line.display_type == "Product"
            )
            factor = record._global_discount_factor(subtotal)
            allocation = await record.document_discount_allocation()
            rounding = (record.currency.rounding if record.currency else None) or 0.01
            line_inputs = [
                (
                    line.taxes,
                    line.subtotal * taxable_fraction(line, factor, allocation),
                    line_tax_due(line, factor, allocation, rounding),
                )
                for line in (record.lines or [])
                if line.display_type == "Product" and line.taxes
            ]
            record.tax_breakdown = await Tax.compute_breakdown(line_inputs, currency=record.currency)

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

    def _global_discount_factor(self, subtotal: float) -> float:
        """Fraction of the taxable base that survives the document-level discount.

        The global discount is a VAT allowance (EN16931 §BG-20): it reduces the
        taxable base proportionally, so both the order and the invoice created from it
        charge tax on the net amount. Returns a multiplier in [0, 1] to apply to a
        line's base (1.0 when there is no discount). Coupons and promotions reduce the
        base too, line by line (`document_discount_allocation`); gift cards are a
        payment and do not. The invoice reuses this factor to distribute the discount
        into per-line discounts, so order and invoice tax agree exactly.
        """
        if subtotal <= 0:
            return 1.0
        return 1.0 - (self._compute_global_discount_amount(subtotal) / subtotal)

    @Model.calculate(
        "lines",
        "lines__qty_delivered",
        "lines__qty_invoiced",
        "lines__quantity",
        "lines__delivery_source",
        "lines__product_variant__product__invoice_policy",
        "invoice_policy",
        "state",
    )
    async def compute_invoice_status(self):
        """Compute invoice status based on lines."""
        for record in self:
            if record.state not in ["Confirmed", "Done"]:
                record.invoice_status = "Nothing to Invoice"
                continue


            total_to_invoice = 0.0
            total_invoiced = 0.0

            for line in record.lines or []:
                if line.display_type != "Product":
                    continue

                # Basis is per-line (see SaleOrderLine.invoice_policy): the
                # product's own policy wins, then timesheet lines bill
                # delivered, then this order's policy.
                if await line.invoice_on_delivered():
                    qty_delivered = line.qty_delivered if line.qty_delivered else 0.0
                    to_invoice = qty_delivered - line.qty_invoiced
                else:  # Ordered
                    to_invoice = line.quantity - line.qty_invoiced

                total_to_invoice += max(0, to_invoice)
                total_invoiced += line.qty_invoiced

            if total_to_invoice > 0:
                record.invoice_status = "To Invoice"
            elif total_invoiced > 0:
                record.invoice_status = "Fully Invoiced"
            else:
                record.invoice_status = "Nothing to Invoice"

    @Model.calculate("state", "validity_date", "company")
    async def compute_is_expired(self):
        for record in self:
            # Expired on the order's company's day, not the server's.
            record.is_expired = bool(
                record.state in ("Quote", "Sent")
                and record.validity_date
                and record.validity_date < await company_today(record.company_id)
            )

    @Model.calculate()
    async def compute_invoices_count(self):
        """Count related invoices."""
        env = env_ctx.get()
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        for record in self:
            # Get invoice lines linked to this order's lines
            await record.fetch_related("lines")
            line_ids = [line.id for line in record.lines or []]

            if not line_ids:
                record.invoices_count = 0
                continue

            # Only the parent ids are wanted — read the column, don't build the rows.
            invoice_ids = {
                doc_id
                for doc_id in await FinancialDocumentLine.filter(sale_lines__id__in=line_ids)
                .values_list("financial_document", flat=True)
                .all()
                if doc_id
            }

            # Down-payment invoices aren't linked through order lines; include them so the
            # single "Invoices" button covers them too.
            invoice_ids |= await record._down_payment_invoice_ids()

            record.invoices_count = len(invoice_ids)

    async def _down_payment_invoice_ids(self):
        """IDs of the down-payment (advance) invoices recorded against this order."""
        SaleOrderDownPayment = get_model("SaleOrderDownPayment")
        dps = await SaleOrderDownPayment.filter(order=self.id).prefetch_related("invoice").all()
        return {dp.invoice.id for dp in dps if dp.invoice}


    @Model.calculate("down_payments", "down_payments__invoice__state", "down_payments__invoice__total_amount")
    async def compute_down_payment_total(self):
        """Total the order's posted down-payment (advance) invoices, so the order shows
        at a glance that an advance has been taken (and how much)."""
        for record in self:
            total = 0.0
            for dp in record.down_payments or []:
                await dp.fetch_related("invoice")
                inv = dp.invoice
                if inv and inv.state == "Posted":
                    total += inv.total_amount
            record.down_payment_total = total

    # =========================================================================
    # UI EFFECTS
    # =========================================================================

    @Model.ui_effect("pricelist")
    async def on_pricelist_change(self):
        """Move the order — currency, line prices, and everything derived from them — onto
        the newly chosen pricelist."""
        if not self.pricelist:
            return

        await self.fetch_related("pricelist", "pricelist__currency")
        if self.pricelist.currency:
            self.currency = self.pricelist.currency

        repriced = await self.repriced_lines()
        for line, unit_price, list_price in repriced:
            line.unit_price = unit_price
            line.price_unit_original = list_price
            # The line's `currency` mirrors `order__currency`, and the order's just moved.
            # Setting it here rather than letting it resolve through the parent is what
            # keeps the amounts rounded to the new currency AND keeps its symbol on screen:
            # a mirror left to resolve itself reads through an unfetched parent, comes back
            # empty, and the line's money renders as a bare number.
            line.currency = self.currency
        # The subtotals, margins, order total and tax breakdown follow these prices on
        # their own: a value an effect assigns re-runs what depends on it, as a write does.

    @Model.ui_effect("tax_rule")
    async def on_tax_rule_change(self):
        """Show every line under the new rule before it is saved (update() does the same
        for every other path)."""
        await self.fetch_related("lines", "tax_rule")
        TaxRule = get_model("TaxRule")
        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant_id:
                continue
            line.taxes = await TaxRule.line_taxes(line.product_variant_id, "Sale", self.tax_rule)
        # The line amounts and the order's totals follow the new taxes on their own.

    @Model.ui_effect("company")
    async def on_company_change(self):
        """Fall back to the company's currency when no pricelist supplies one. (The
        pricelist itself follows the company through compute_pricelist.)"""
        if self.company:
            await self.fetch_related("company")
            if self.company.currency and not self.currency:
                self.currency = self.company.currency

    @Model.ui_effect("quote_template")
    async def on_quote_template_change(self):
        """Populate the quotation from the selected template.

        Rebuilds the order lines and applies the template's terms, notes and
        validity — a deliberate "start from this template" action, mirroring how
        a manufacturing order rebuilds its components from a bill of materials.
        """
        if not self.quote_template:
            return

        await self.fetch_related("quote_template", "quote_template__lines")
        template = self.quote_template
        # (Its validity and terms are the order's own derivation — compute_from_quote_template.)

        # Rebuild order lines from the template lines. Relations are seeded with the
        # RECORDS, never their ids: these lines are never re-queried (the order is unsaved),
        # so an id would hydrate into an id-only stub with no name for the combo to render
        # and no columns for the order's tax/amount computes to read.
        SaleOrderLine = get_model("SaleOrderLine")
        new_lines = [
            # Values are copied verbatim from the template — don't let the line's own
            # product ui-effect overwrite the template's description.
            await SaleOrderLine.new(vals, init_mode=False)
            for vals in await self.template_line_values(template)
        ]
        self.lines = new_lines
        # The lines' cost snapshots, amounts and margin are their own derivations: rows an
        # effect creates are calculated as a create would calculate them.

    async def template_line_values(self, template) -> list:
        """The lines `template` puts on THIS order, as create values (relations as records).

        One answer for both ways a quote is started from a template — picking it on the
        form (`on_quote_template_change`) and the programmatic `action_create_quote` — so
        the two cannot drift apart on price, unit or taxes.

        - A line left at 0 has no price of its own: it takes the product's current price on
          this order's pricelist (what the template line's Unit Price hint promises).
        - A line that names no UoM takes the product's, as picking the product would.
        - The template's taxes are the product's as the template author left them; this
          customer is charged them through their own tax rule (TaxRule.applied_taxes),
          exactly as a line added on the quote would be.
        """
        TaxRule = get_model("TaxRule")
        await self.fetch_related("tax_rule", "currency")
        await template.fetch_related("lines")
        values = []
        for tline in template.lines or []:
            await tline.fetch_related(
                "product_variant", "product_variant__product", "product_variant__product__uom", "uom", "taxes"
            )
            uom = tline.uom
            if not uom and tline.product_variant and tline.product_variant.product:
                uom = tline.product_variant.product.uom
            unit_price = tline.unit_price
            if tline.display_type == "Product" and tline.product_variant and money_is_zero(unit_price, self.currency):
                unit_price = await self.product_unit_price(
                    tline.product_variant, quantity=tline.quantity, uom=uom
                )
            product = tline.product_variant.product if tline.product_variant else None
            taxes = await TaxRule.applied_taxes(
                tline.taxes, self.tax_rule, product=product,
            )
            values.append(
                {
                    "sequence": tline.sequence,
                    "display_type": tline.display_type,
                    "product_variant": tline.product_variant,
                    "description": tline.description,
                    "quantity": tline.quantity,
                    "uom": uom,
                    "unit_price": unit_price,
                    "price_unit_original": unit_price,
                    "discount": tline.discount,
                    "taxes": list(taxes),
                }
            )
        return values

    # =========================================================================
    # PRICING
    # =========================================================================

    async def product_unit_price(
        self, variant, quantity: float = 1.0, uom=None, list_price=None, required_rate: bool = True
    ) -> float:
        """The unit price this order charges for `variant` when nobody has typed one.

        The order's pricelist decides it — its rules, for this customer, on the order's
        date, in its currency — and an order with no pricelist yet takes the variant's
        list price converted into the order's currency. Every line is priced through this
        (`SaleOrderLine.page_prices`): a line's own price, a quantity break, a pricelist
        switch, a quote template's line left at 0, Add Optional Products — so they cannot
        disagree. `list_price` is the variant's list price when the caller already loaded
        it; `required_rate=False` lets a storefront degrade on a missing exchange rate.
        """
        await self.fetch_related("pricelist", "contact", "currency")
        if self.pricelist:
            return await self.pricelist.get_product_price(
                variant,
                quantity=quantity or 1.0,
                as_of_date=self.date,
                contact=self.contact,
                uom=uom,
                company_id=self.company_id,
                required_rate=required_rate,
                list_price=list_price,
            )
        return await variant.get_sale_price_in(self.currency, company_id=self.company_id)

    async def repriced_lines(self, required_rate: bool = True) -> list:
        """`[(line, unit_price, price_unit_original)]` for every line a pricelist reprices.

        Returns the figures rather than writing them, because the two callers have to apply
        them differently and one of them must not pre-apply at all. `update()` passes each
        pair to `line.update()`, and that is the whole point: a value ASSIGNED to the record
        first and then handed to `update()` has already moved, so the write has nothing to
        move, recomputes nothing, and tells no dependant — the line landed its new price with
        its own subtotal and the order total left counting the old one. The form effect, whose
        record is never written, assigns them itself.

        Prices against the order's OWN pricelist, date and customer — no override is needed
        because both callers already hold the values being saved: the form effect runs on a
        record carrying the list the user just picked, and `update` runs AFTER the write. That
        ordering is also why a rule keyed to a date applies to the date the user is moving TO;
        pricing before the write read the values being replaced.

        A pricelist is what an order's prices MEAN — its currency and its rules — so
        changing it has to carry the lines with it. `SaleOrderLine.currency` follows
        `order__currency`, so leaving them alone re-labelled the same numbers in the new
        currency: a different amount claiming to be the same one, inherited by the order
        total, the taxes and the invoice.

        Deliberately preserved: the line's `discount` (a negotiated concession, not a
        pricelist output) and its `option_price_extra` (authored per configurator option,
        so it rides on top of whatever base the new list resolves). Deliberately skipped:
        every line `is_pricelist_priced` says no to, and every line whose terms
        `is_price_settled` says are already fixed — writing one of those is exactly what
        the freeze refuses, so an order with an invoiced line would otherwise fail to save
        rather than reprice the rest.

        `required_rate=False` is the storefront's opt-out, passed via the `storefront_pricing`
        context (see `update`): a shop switching a shopper's pricelist must degrade the way
        its catalogue pages do rather than fail the request. Back-office writes stay strict.
        """
        await self.fetch_related("lines", "pricelist", "pricelist__currency", "contact")
        pricelist = self.pricelist
        if not pricelist:
            return []

        rounding = (pricelist.currency.rounding or 0.01) if pricelist.currency else 0.01
        candidates = [
            line
            for line in (self.lines or [])
            if line.is_pricelist_priced() and not line.is_price_settled()
        ]
        # The same answer a line gets when its product is picked — one pricing function.
        bases = await get_model("SaleOrderLine").page_prices(
            candidates, order=self, required_rate=required_rate
        )
        changed = []
        for line, base in zip(candidates, bases):
            if base is None:
                continue
            unit_price = base + line.option_price_extra
            if compare(unit_price, line.unit_price, rounding=rounding) == 0 and compare(
                base, line.price_unit_original, rounding=rounding
            ) == 0:
                continue
            changed.append((line, unit_price, base))
        return changed

    # =========================================================================
    # HELPER METHODS
    # =========================================================================

    async def _check_credit_limit(self):
        """Check if customer has available credit."""
        if not self.contact:
            return

        await self.fetch_related("contact")

        # Check credit limit (added by invoicing module, which sales depends on)
        result = await self.contact.check_credit_limit(self.total)
        if result.get("exceeded") or result.get("on_hold"):
            raise UserError(result.get("message", "Customer credit limit exceeded"))

    async def _on_order_confirmed(self):
        """Seam run after an order is confirmed. Base does nothing; the
        promotions module overrides this to record coupon usage, settle gift-card
        payments, and generate gift cards sold on the order."""
        return

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_add_optional_products(self):
        """Add the cross-sell / optional products of the order's products as lines.

        For each product line, looks up its variant's effective optional products
        (the product's shared cross-sell set plus any variant-specific extras), plus the
        optional products of the quote template the quote was started from, and adds any
        not already on the order (qty 1, priced by the order's pricelist). Only
        on an editable quotation. Returns the number of lines added.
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
            await line.fetch_related("product_variant")
            for opt in await line.product_variant.get_optional_variants():
                if opt.id not in existing and opt.id not in suggestions:
                    suggestions[opt.id] = opt

        # The quote template this quote was started from names add-ons of its own — the
        # template's Optional Products tab — offered beside the products' cross-sells.
        if self.quote_template_id:
            await self.fetch_related("quote_template", "quote_template__optional_products")
            for opt in (self.quote_template.optional_products if self.quote_template else None) or []:
                if opt.id not in existing and opt.id not in suggestions:
                    suggestions[opt.id] = opt

        added = 0
        for variant in suggestions.values():
            await variant.get_display_name()
            price = await self.product_unit_price(variant, quantity=1.0)
            await SaleOrderLine.create(
                order=self,
                display_type="Product",
                description=variant.display_name or variant.name or "",
                product_variant=variant,
                quantity=1.0,
                unit_price=price,
                price_unit_original=price,
            )
            added += 1
        return added

    async def report_portal_qr(self):
        """The portal URL printed as a QR on the quote/order, for `report.portal_url`.

        Returned by ReportAction.data_method; merged on top of the serialized record.

        It is the SAME magic link the "View Online" button in the covering email carries —
        deliberately, because a customer who kept the paper and a customer who kept the mail
        must not end up holding two independently-revocable ways in.

        Every state is portal-published (Quotes covers Quote/Sent, Orders covers the rest),
        so there is no type gate here as there is on the invoice. None whenever there is no
        portal page to reach — a contact we cannot name, no configured base URL. The
        template guards on it.
        """
        return {"portal_url": await get_model("PortalAccess").document_url("SaleOrder", self.id)}

    async def action_send(self):
        """Send quote/order to customer via email."""
        if self.state not in ["Quote", "Sent", "Confirmed", "Done"]:
            raise UserError("Cannot send in current state.")

        # Mark a draft quote as Sent once it has been sent to the customer.
        if self.state == "Quote":
            await self.update(state="Sent")

        EmailTemplate = get_model("EmailTemplate")
        template = await EmailTemplate.filter(identifier="sale_order_send_template").first()

        # Include the recipient directly so the frontend doesn't need to fetch. A customer
        # that is a company usually keeps no email of its own — the address belongs to the
        # person underneath it — so resolve who can actually be reached rather than handing
        # the composer a contact it will refuse to send to.
        await self.fetch_related("contact")
        contacts = await self.contact.send_message_contacts() if self.contact else []

        return {
            "type": "send_message",
            "model": "SaleOrder",
            "record_id": self.id,
            "template_id": template.id if template else None,
            "contacts": contacts,
        }

    async def amount_payment_must_cover(self) -> float:
        """How much captured payment confirms this order on its own.

        A quote is the business's own offer: the customer may accept it by signature with no
        payment, or pay any part of it, so a successful payment against it confirms it — 0.
        A channel where payment IS the acceptance (a webshop cart) answers the order total;
        see the ecommerce extension. The one answer the payment flow asks, both when a
        payment is started and when it is captured.
        """
        return 0.0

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

        # Post-confirmation processing (coupons/gift cards via promotions add-on)
        await self._on_order_confirmed()

    async def _check_cancellable(self):
        """Reject cancellation when the order has any posted billing against it.

        Two forms of real money are tied to a confirmed order: invoiced lines
        (posted customer invoices netted against the line) and posted
        down-payment (advance) invoices, which are NOT line-linked. Either one
        means cancelling would orphan a posted document, so the correct reversal
        is a credit note. Bridges (e.g. sale_inventory) call this before their
        own teardown.
        """
        await self.fetch_related("lines")
        if any(line.qty_invoiced > 0 for line in (self.lines or [])):
            raise UserError(
                "This order has invoiced lines and can't be cancelled. Issue a credit note instead."
            )

        await self.fetch_related("down_payments", "down_payments__invoice")
        if any(dp.invoice and dp.invoice.state == "Posted" for dp in (self.down_payments or [])):
            raise UserError(
                "This order has a posted down-payment invoice and can't be cancelled. "
                "Reverse it with a credit note instead."
            )

    async def action_cancel(self):
        """Cancel the order."""
        if self.state == "Done":
            raise UserError("Completed orders cannot be cancelled.")

        await self._check_cancellable()
        await self._reset_manual_delivery()
        await self.update(state="Cancelled")

    async def _reset_manual_delivery(self):
        """Clear manually-tracked delivered quantities when the order is cancelled.

        A "Manual" delivery_source line has no backing stock document — its
        qty_delivered is a number a user typed, with nothing to reconcile it
        against. Cancelling the order makes that figure meaningless, so reset it.

        Lines fed by a backing record — "Stock" (transfers) or "Timesheets"
        (logged time) — are deliberately left untouched: a delivered transfer
        stays delivered because the goods physically shipped, and cancelling the
        order doesn't un-log hours. That's physical reality, not staleness. The
        delivery_sync context flag marks this as a system-driven write so the
        sale_inventory manual-edit guard treats it as such.
        """
        await self.fetch_related("lines")
        manual_lines = [
            line
            for line in (self.lines or [])
            if line.delivery_source == "Manual" and (line.qty_delivered) != 0.0
        ]
        if manual_lines:
            SaleOrderLine = get_model("SaleOrderLine")
            await SaleOrderLine.update(manual_lines, ctx={"delivery_sync": True}, qty_delivered=0.0)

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

    async def action_add_global_discount(self):
        """Open the document-level discount wizard."""
        if self.state not in ("Quote", "Sent"):
            raise UserError("A discount can only be changed while the order is a quotation.")

        return {
            "type": "wizard",
            "model": "GlobalDiscountWizard",
            "title": "Add Global Discount",
            "ctx": {
                "active_id": self.id,
                "default_order": self.id,
            },
        }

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

        # `replace_filter`: these ids ARE the answer. Without it the resolved action's own
        # `Q(type='Customer Invoice')` is ANDed on top and strips the credit notes a return
        # raised against this order — which the button counted — back out of its own list.
        return await get_action(
            identifier="financial_document_customer_invoice_action",
            global_filter=f"Q(id__in={invoice_ids})",
            replace_filter=True,
        )

    async def action_return_items(self):
        """Open the return wizard: an editable grid of this order's returnable lines
        (product, returnable cap, return quantity) where the user picks what to send
        back and can create + confirm the return in one step. Quantities are capped at
        what's actually returnable (delivered/invoiced, minus what earlier returns took)
        — you can't return goods that never went out."""
        if self.state not in ("Confirmed", "Done"):
            raise UserError("Only confirmed orders can be returned.")

        # Don't open an empty grid — if nothing is returnable, tell the user instead.
        # Mirrors the wizard's own line filter (product lines with returnable > 0).
        await self.fetch_related("lines", "lines__product_variant")
        has_returnable = False
        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue
            if await self._line_returnable_remaining(line) > 0:
                has_returnable = True
                break
        if not has_returnable:
            raise UserError(await self._nothing_returnable_message())

        return {
            "type": "wizard",
            "model": "SaleReturnWizard",
            "title": "Return Items",
            "ctx": {
                "active_id": self.id,
                "default_order": self.id,
            },
        }

    async def _line_returnable_remaining(self, line):
        """Units of `line` still returnable — see `SaleOrderLine.returnable_remaining`,
        which is the single definition every door (this order, the wizard, the confirm
        guard) shares."""
        return await line.returnable_remaining()

    async def _nothing_returnable_message(self):
        """Explain *why* nothing is returnable, distinguishing the two cases the user
        can't tell apart from the button: lines that were never delivered/invoiced vs.
        lines that were, but whose returnable quantity earlier returns already consumed.
        Assumes `lines` (and their product_variant) are fetched."""
        delivered_but_consumed = False
        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue
            if await line.returnable_basis() > 0:
                delivered_but_consumed = True
                break
        if delivered_but_consumed:
            return t(
                "Nothing is available to return on this order — everything that was "
                "delivered or invoiced has already been returned."
            )
        return t(
            "Nothing is available to return on this order — its lines must be "
            "delivered or invoiced before they can be returned."
        )

    async def _create_return_draft(self, line_qty_map=None):
        """Build a draft SaleReturn pre-filled from this order's product lines.

        Shared by the Sales door (the Return Items wizard, line_qty_map={line: qty}) and
        the Inventory door (the delivery picking's Return action, which passes a
        {sale_order_line_id: qty} map drawn from that specific picking). Each
        line's quantity is capped at its returnable remainder either way, so
        neither door can pre-fill a return that exceeds what's returnable.
        """
        if self.state not in ("Confirmed", "Done"):
            raise UserError("Only confirmed orders can be returned.")

        await self.fetch_related("lines", "contact", "currency", "company")
        SaleReturn = get_model("SaleReturn")
        SaleReturnLine = get_model("SaleReturnLine")

        # Decide each line's pre-filled quantity before creating anything, so an
        # order with nothing returnable raises instead of leaving an empty draft.
        specs = []  # (line, qty, tax_ids)
        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue
            remaining = await self._line_returnable_remaining(line)
            qty = remaining if line_qty_map is None else min(line_qty_map.get(line.id, 0.0), remaining)
            if qty <= 0:
                continue
            await line.fetch_related("taxes")
            tax_ids = [["link", t.id] for t in (line.taxes or [])]
            specs.append((line, qty, tax_ids))

        if not specs:
            raise UserError(await self._nothing_returnable_message())

        sale_return = await SaleReturn.create(
            sale_order=self,
            contact=self.contact,
            company=self.company,
            currency=self.currency,
        )
        for line, qty, tax_ids in specs:
            await SaleReturnLine.create(
                sale_return=sale_return,
                sale_order_line=line,
                product_variant=line.product_variant,
                description=line.description,
                quantity=qty,
                discount=line.discount,
                unit_price=line.unit_price,
                taxes=tax_ids,
            )
        return sale_return

    async def action_view_returns(self):
        """View customer returns raised against this order."""
        await self.fetch_related("returns")
        return_ids = [r.id for r in (self.returns or [])]
        if not return_ids:
            raise UserError("No returns found for this order.")
        # One record opens AS that record — a count that reads "1" should not hand
        # back a one-row list to click through. Same rule as the Deliveries,
        # Purchases and Invoices buttons.
        if len(return_ids) == 1:
            return await get_action(model="SaleReturn", record_id=return_ids[0])
        return await get_action(
            identifier="sale_return_action",
            global_filter=f"Q(id__in={return_ids})",
        )


def line_tax_due(line, global_factor: float, allocation: dict, rounding: float) -> float:
    """The tax an order `line` charges once document-level discounts are taken off: its
    own rounded tax (`price_total - subtotal`, from Tax.compute_line) scaled by its
    `taxable_fraction` and rounded again. The order's total tax and its breakdown both
    sum this, so they agree to the cent."""
    tax = line.price_total - line.subtotal
    return round_float(tax * taxable_fraction(line, global_factor, allocation), rounding=rounding or 0.01)


def taxable_fraction(line, global_factor: float, allocation: dict) -> float:
    """The fraction of an order `line`'s net still taxed after document-level discounts:
    the global discount's factor, less the line's share of the others
    (`SaleOrder.document_discount_allocation`)."""
    net = line.subtotal
    if net <= 0:
        return global_factor
    taxable = net * global_factor - (allocation.get(str(line.id)) or 0.0)
    return max(0.0, taxable) / net
