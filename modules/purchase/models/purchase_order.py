# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.utils import compare, money_is_zero, round_float
from datetime import date, timedelta
import logging

logger = logging.getLogger(__name__)


def _as_date(value):
    """A Date as a `date` — a form round trip hands it over as ISO text."""
    if isinstance(value, str):
        return date.fromisoformat(value[:10])
    return value


class PurchaseOrder(Model):
    _verbose_name = "Purchase Order"
    # Unique within the COMPANY, matching how it is numbered: each company
    # counts its own, so two may hold the same reference.
    _unique_together = [("company", "name")]
    # Numbered from the documents that exist, not a stored counter — see
    # `_numbering`. Scope is stated rather than assumed.
    _numbering = {
        "name": {
            "when": "create",
            "sequence": "purchase_order_sequence",
            "date": "date",
        },
    }
    _name_field = "name"
    _collaborate = True
    _track = True
    _follow_fields = ["user", "vendor"]  # the buyer and the vendor follow the order
    _order_by = ["date DESC", "name DESC"]
    _global_search = True

    # Controlled edits when confirmed/locked
    _controlled_edits = [{
        "rows": False,
        "exclusions": ["terms_conditions", "state"],
        "condition": "Q(state__in=['Purchase Order', 'Done', 'Cancelled'])",
    }]

    # === Identity Fields ===
    # Unique: this is the document's identity. Nothing refused a second row carrying
    # the same number, so a concurrency bug in the generator went unnoticed until two
    # orders turned up as SO-2026-00022. The engine fills it from `_numbering` before the
    # row is written, and the column carries NO `default=`: `_fill_numbered_fields` skips
    # a column that already holds a value, so a "Draft" placeholder is what every row
    # would land with — and the second one dies on this constraint.
    name = Char(
        max_length=50,
        description="Order Number",
        required=True,
        clone=False,
    )

    # === State Machine ===
    state = Selection(
        choices=["RFQ", "Sent", "Purchase Order", "Done", "Cancelled"],
        default="RFQ",
        description="Status",
        clone=False,
    )

    # === Dates ===
    date = Date(
        description="Order Date",
        required=True,
        default=lambda self: company_today(),
    )
    expected_date = Date(
        description="Expected Date",
        hint="Expected receipt date from vendor",
        # The vendor's lead time from the order date, pushed out as slower lines arrive —
        # on every path (see `compute_expected_date`); a date the buyer types stands.
        calculate="compute_expected_date",
        store=True,
        readonly=False,
    )

    # === Vendor ===
    vendor = ManyToOne(
        "Contact",
        related_name="purchase_orders",
        required=True,
        description="Vendor",
        on_delete="RESTRICT",
        # Who the document is placed with: a company, or a person — including a rep who
        # works at one. Addresses need no exclusion here: a place is never flagged as a
        # vendor (Contact._mirror_commercial_flags_from_company skips them), which is the
        # one rule every vendor picker in the product narrows on.
        filter="Q(is_vendor=True) & Q(entity_type__neq='Address')",
        searchable=True,
    )
    vendor_reference = Char(
        max_length=255,
        description="Vendor Reference",
        hint="Vendor's reference or bill number",
        searchable=True,
    )
    agreement = ManyToOne(
        "PurchaseAgreement",
        related_name="orders",
        description="Blanket Agreement",
        on_delete="SET NULL",
        hint="The blanket/framework agreement this order was generated from.",
    )

    # === Pricing ===
    currency = ManyToOne(
        "Currency",
        related_name="purchase_orders",
        required=True,
        description="Currency",
        on_delete="RESTRICT",
        # The vendor's currency, else the company's. Like payment terms and tax rule below,
        # an editable compute: every way a PO is raised (form, replenishment, a sale order,
        # a tender, an agreement) gets the vendor's terms, and the buyer can still change them.
        calculate="compute_currency",
        store=True,
        readonly=False,
    )

    # === Payment & Invoicing ===
    bill_policy = Selection(
        choices=["Ordered Quantities", "Received Quantities"],
        max_length=50,
        required=True,
        default=lambda self: self._default_bill_policy(),
        description="Billing Policy",
        hint="Bill on ordered quantities or after receipt. A product with its own billing policy overrides this for its lines.",
    )
    payment_terms = ManyToOne(
        "PaymentTerm",
        related_name="purchase_orders",
        description="Payment Terms",
        on_delete="SET NULL",
        calculate="compute_payment_terms",
        store=True,
        readonly=False,
    )
    tax_rule = ManyToOne(
        "TaxRule",
        related_name="purchase_orders",
        description="Tax Rule",
        on_delete="SET NULL",
        calculate="compute_tax_rule",
        store=True,
        readonly=False,
    )

    # === Shipping ===
    incoterm = ManyToOne(
        "Incoterm",
        related_name="purchase_orders",
        description="Incoterm",
        on_delete="SET NULL",
    )

    # === Buyer ===
    # Whoever raises the order is its buyer unless they say otherwise — as a sale order's
    # salesperson is. With no default the buyer was blank, and a purchase user, who may only
    # create orders they are the buyer of, was refused every order they did not fill this in
    # on by hand, including every RFQ a tender or agreement raises for them.
    user = ManyToOne(
        "User",
        related_name="purchase_orders",
        description="Buyer",
        on_delete="SET NULL",
        default=lambda self: get_current_user(self),
        filter="Q(groups__identifier='core_internal')",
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
        related_name="purchase_orders",
        required=True,
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )

    # === Lines ===
    lines = OneToMany(
        "PurchaseOrderLine",
        related_name="order",
        description="Order Lines",
        clone=True,
    )

    # === Totals (Computed) ===
    subtotal = Monetary(
        description="Subtotal",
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
    tax_breakdown = JSON(
        description="Tax Breakdown",
        calculate="compute_tax_breakdown",
        store=False,
        hint="JSON array of taxes grouped by tax name (e.g. CGST/SGST split)",
    )

    # === Progress Tracking (Computed) ===
    bill_status = Selection(
        choices=["Nothing to Bill", "To Bill", "Fully Billed"],
        description="Bill Status",
        calculate="compute_bill_status",
        track=True,
        store=True,
        clone=False,
    )
    bills_count = Integer(
        description="Bills Count",
        calculate="compute_bills_count",
        store=False,
    )

    # === Content ===
    terms_conditions = Text(
        description="Terms & Conditions",
        hint="Displayed on printed purchase order",
        default=lambda self: self._default_terms_conditions(),
    )

    # =========================================================================
    # CREATE OVERRIDE
    # =========================================================================

    # The vendor's terms. Editable computes (readonly=False): derived when an order is
    # raised without them, kept when the buyer sets them, derived again when the vendor or
    # company changes.

    @Model.calculate("vendor", "company")
    async def compute_currency(self):
        for record in self:
            await record.fetch_related("company__currency")
            if record.vendor:
                await record.vendor.fetch_related("vendor_currency")
            if record.vendor and record.vendor.vendor_currency:
                record.currency = record.vendor.vendor_currency
            elif record.company and record.company.currency:
                record.currency = record.company.currency
            else:
                company = await get_user_company(record)
                await company.fetch_related("currency")
                record.currency = company.currency

    @Model.calculate("vendor", "company")
    async def compute_payment_terms(self):
        """The vendor's terms, else the company default (PaymentTerm.for_contact)."""
        PaymentTerm = get_model("PaymentTerm")
        for record in self:
            record.payment_terms = await PaymentTerm.for_contact(
                record.vendor, "Purchase", record.company_id
            )

    @Model.calculate("vendor", "company")
    async def compute_tax_rule(self):
        TaxRule = get_model("TaxRule")
        for record in self:
            record.tax_rule = (
                await TaxRule.get_tax_rule(record.vendor, record.company) if record.vendor else None
            )

    async def _default_bill_policy(self):
        """Configured billing policy for the company being acted for, defaulting to Ordered."""
        env = env_ctx.get()
        Configuration = get_model("Configuration")
        return await Configuration.get_config("purchase_bill_policy", env.company_id) or "Ordered Quantities"

    async def _default_terms_conditions(self):
        """Configured default purchase terms & conditions."""
        Configuration = get_model("Configuration")
        return await Configuration.get_config("purchase_terms_conditions")

    async def update(cls, records, **vals):
        """Carry the order's lines onto a new vendor.

        The form's `on_vendor_change` effect already reprices what the user is looking at, but
        the form is one of several ways the field moves: the API and importers write it
        directly, and a requisition or replenishment run can retarget an order. A price that
        only follows on one of those paths is worse than one that never follows, so the
        reprice lives here too — this is the one place every write passes through.

        It runs AFTER the write, so every input pricing depends on — the vendor, the currency
        the vendor sets, the order date a vendor entry is valid on, and the line edits in this
        same save — is already the value being saved rather than the one being replaced. And
        only for orders whose vendor genuinely MOVES: the form re-submits the field on every
        save, and re-fetching prices then would overwrite a buyer's negotiated figure.
        """
        repricing = "vendor" in vals
        before = {r.id: r.vendor_id for r in records} if repricing else {}
        # The tax rule follows the vendor as an editable compute, so it moves inside this
        # update without being one of its vals: compare, never test `in vals`.
        rule_before = {r.id: r.tax_rule_id for r in records}

        confirming = vals.get("state") == "Purchase Order"
        state_before = {r.id: r.state for r in records} if confirming else {}

        result = await super().update(records, **vals)

        # Confirmation, by whichever path reaches it (the button, procurement's
        # auto-confirm, an approval), is what the vendor price list learns from.
        if confirming:
            confirmed = [r for r in records if state_before.get(r.id) in ("RFQ", "Sent")]
            if confirmed:
                await get_model("ProductVendor").learn_from_orders(confirmed)

        TaxRule = get_model("TaxRule")
        for record in records:
            if record.tax_rule_id == rule_before.get(record.id):
                continue
            await record.fetch_related("lines", "tax_rule")
            await TaxRule.rederive_line_taxes(
                record.lines or [], "Purchase", record.tax_rule,
                variant_of=lambda line: line.product_variant_id,
            )

        if repricing:
            for record in records:
                if record.vendor_id == before.get(record.id):
                    continue
                # An agreement is a contract with ONE vendor; the order leaves it with the
                # vendor. The lines are re-sourced below, landing on the incoming vendor's
                # own agreement where there is one.
                if record.agreement_id:
                    await record.update(agreement=None)
                for line, unit_price, agreement_line in await record.repriced_lines():
                    await line.update(unit_price=unit_price, agreement_line=agreement_line)
        return result

    # `create` is not overridden: its only job was numbering, which the model
    # now declares in `_numbering` and the engine fills.

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate("lines", "lines__subtotal", "lines__price_total", "lines__taxes", "currency")
    async def compute_totals(self):
        """Compute order totals from lines."""
        for record in self:

            subtotal = 0.0
            total_tax = 0.0

            for line in record.lines or []:
                if line.display_type == "Product":
                    line_subtotal = line.subtotal
                    subtotal += line_subtotal

                    # Derive tax from line's already-computed price_total
                    total_tax += line.price_total - line_subtotal

            rounding = record.currency.rounding if record.currency else 0.01
            record.subtotal = round_float(subtotal, rounding=rounding)
            record.total_tax = round_float(total_tax, rounding=rounding)
            record.total = round_float(subtotal + total_tax, rounding=rounding)

    @Model.calculate("lines", "lines__taxes", "lines__subtotal", "lines__price_total")
    async def compute_tax_breakdown(self):
        """Compute the document's tax breakdown for the form, portal and PDF.

        Delegates to Tax.compute_breakdown so split taxes (e.g. India
        CGST/SGST) render as separate component lines while single-account
        taxes collapse to one line under the tax name — the same grouping as
        sales orders and invoices. Returns a JSON array of {name, amount, currency}.
        """
        Tax = get_model("Tax")

        for record in self:
            await record.fetch_related("currency")

            # Each line's net and its own rounded tax (Tax.compute_line), so the breakdown
            # adds up to total_tax exactly.
            line_inputs = [
                (line.taxes, line.subtotal, line.price_total - line.subtotal)
                for line in (record.lines or [])
                if line.display_type == "Product" and line.taxes
            ]
            record.tax_breakdown = await Tax.compute_breakdown(line_inputs, currency=record.currency)

    @Model.calculate(
        "lines",
        "lines__qty_billed",
        "lines__quantity",
        "lines__product_variant__product__bill_policy",
        "bill_policy",
        "state",
    )
    async def compute_bill_status(self):
        """Compute bill status based on lines."""
        for record in self:
            await record._recompute_bill_status()

    async def _recompute_bill_status(self):
        """Per-record bill-status logic (`self` is a single record).

        Split out of `compute_bill_status` so the purchase_inventory bridge can
        re-register the compute with an extra `lines__qty_received` dependency
        and reuse this exact logic without a `super()` call — the engine invokes
        compute methods with a RecordList as `self`, which zero-arg `super()`
        cannot bind to.
        """
        if self.state not in ["Purchase Order", "Done"]:
            self.bill_status = "Nothing to Bill"
            return

        await self.fetch_related("lines")

        total_to_bill = 0.0
        total_billed = 0.0

        for line in self.lines or []:
            if line.display_type != "Product":
                continue

            billable = await self._get_billable_qty(line)
            to_bill = billable - line.qty_billed
            total_to_bill += max(0, to_bill)
            total_billed += line.qty_billed

        if total_to_bill > 0:
            self.bill_status = "To Bill"
        elif total_billed > 0:
            self.bill_status = "Fully Billed"
        else:
            self.bill_status = "Nothing to Bill"

    async def _get_billable_qty(self, line):
        """The quantity of `line` the vendor may bill — the line's own answer
        (`PurchaseOrderLine.billable_qty`), which resolves the basis per line:
        the product's policy first, then this order's. Kept as the order-level
        seam the Create Bill wizard calls.
        """
        return await line.billable_qty()

    @Model.calculate()
    async def compute_bills_count(self):
        """Count related vendor bills."""
        env = env_ctx.get()
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        for record in self:
            await record.fetch_related("lines")
            line_ids = [line.id for line in record.lines or []]

            if not line_ids:
                record.bills_count = 0
                continue

            # Only the parent ids are wanted — read the column, don't build the rows.
            bill_ids = {
                doc_id
                for doc_id in await FinancialDocumentLine.filter(purchase_lines__id__in=line_ids)
                .values_list("financial_document", flat=True)
                .all()
                if doc_id
            }

            record.bills_count = len(bill_ids)

    # =========================================================================
    # UI EFFECTS
    # =========================================================================

    async def repriced_lines(self, vendor=None) -> list:
        """`[(line, unit_price, agreement_line)]` for every line a change of vendor reprices.

        `agreement_line` is the incoming vendor's agreed item covering the line, or None —
        a line priced by the previous vendor's agreement must stop drawing it down.

        Returns the figures rather than writing them, because the two callers apply them
        differently and one must not pre-apply at all: a value assigned to the record and then
        handed to `update()` has already moved, so the write moves nothing, recomputes nothing
        and tells no dependant — the line lands its new price while the order total goes on
        counting the old one.

        A vendor IS the price list here. Switching one and leaving the lines alone keeps the
        previous vendor's prices on the order, and since `PurchaseOrderLine.currency` follows
        `order__currency` — which the vendor also sets — they are relabelled in the new
        vendor's currency: the same numbers asserting a different amount, inherited by the
        order total, its taxes and the bill raised from it.

        Skipped: every line `is_vendor_priced` says no to, and every line whose terms
        `is_price_settled` says are fixed. A vendor with no entry for a product falls back to
        cost, exactly as picking the product would.
        """
        await self.fetch_related("lines", "vendor", "currency")
        vendor = vendor or self.vendor
        if not vendor:
            return []

        changed = []
        for line in self.lines or []:
            if not line.is_vendor_priced() or line.is_price_settled():
                continue
            terms = await line.vendor_terms_for(vendor, as_of_date=self.date)
            if terms is None:
                continue
            price, agreement_line = terms["unit_price"], terms["agreement_line"]
            same_price = money_is_zero((price or 0.0) - line.unit_price, self.currency)
            same_link = (agreement_line.id if agreement_line else None) == line.agreement_line_id
            if same_price and same_link:
                continue
            changed.append((line, price, agreement_line))
        return changed

    async def _vendor_lead_days(self):
        """How long this order will take to arrive, in days — see `_page_vendor_lead_days`."""
        return (await self._page_vendor_lead_days([self]))[0]

    async def _page_vendor_lead_days(cls, orders) -> list:
        """How long each order will take to arrive, in days, aligned with `orders`.

        The order arrives as one receipt, so the slowest line sets the date — a
        same-day item ordered alongside a six-week one still arrives in six weeks.
        Each line's lead time comes from the vendor pricelist entry that actually
        applies to it (this vendor, this quantity, today's validity window), so a
        line big enough to hit a different price tier picks up that tier's lead
        time too. Plus the company's Receipt Buffer, for planning the vendor late.

        One vendor-entry lookup for every line of every order, and one buffer read per
        company — a page of orders is not a query per line.
        """
        Configuration = get_model("Configuration")
        requests, owners = [], []
        for index, order in enumerate(orders):
            await order.fetch_related("lines", "lines__product_variant")
            for line in order.lines or []:
                if not line.product_variant_id or not line.product_variant.product_id:
                    continue
                requests.append({
                    "product": line.product_variant.product_id,
                    "product_variant": line.product_variant_id,
                    "vendor": order.vendor_id,
                    "quantity": line.quantity or 1.0,
                })
                owners.append(index)
        entries = await get_model("ProductVendor").best_entries(requests) if requests else []
        leads = [0] * len(orders)
        for index, entry in zip(owners, entries):
            if entry:
                leads[index] = max(leads[index], entry.lead_time)

        buffers = {}
        for order in orders:
            if order.company_id not in buffers:
                buffers[order.company_id] = await Configuration.get_config(
                    "purchase_receipt_buffer_days", order.company_id
                )
        return [lead + (buffers[order.company_id] or 0) for lead, order in zip(leads, orders)]

    @Model.calculate(
        "vendor", "date", "company", "lines", "lines__product_variant", "lines__quantity"
    )
    async def compute_expected_date(self):
        """The Expected Date from the vendor's own lead time.

        Pushes out only. The expected date on a purchase order is the date the whole
        receipt lands, so adding a slower line moves it later; but a buyer who has
        spoken to the vendor and typed a real date is not overruled by a pricelist
        estimate, and neither is a date already agreed on a partly-built order. It used
        to be the form's alone, so an order raised through the API or an import carried
        no Expected Date at all.
        """
        orders = list(self)
        if not orders:
            return
        await self.fetch_related("lines", "lines__product_variant")
        priced = [order for order in orders if order.vendor_id]
        leads = dict(zip(
            [id(order) for order in priced],
            await self._page_vendor_lead_days(priced) if priced else [],
        ))
        for order in orders:
            current = _as_date(order.expected_date)
            if not order.vendor_id:
                order.expected_date = current   # nothing to estimate from yet
                continue
            expected = (_as_date(order.date) or await company_today(order.company_id)) + timedelta(days=leads[id(order)])
            order.expected_date = expected if current is None or current < expected else current

    @Model.ui_effect("vendor")
    async def on_vendor_change(self):
        """Carry the lines across to the new vendor. (Currency, payment terms and tax rule
        follow the vendor on every path — they are editable computes, recalculated before
        this runs.)"""
        if not self.vendor:
            return
        await self.fetch_related("vendor", "agreement")

        # The vendor IS the price list: carry the lines across with it. The subtotals and the
        # order total follow the new prices on their own, as they would a write.
        if self.agreement and self.agreement.vendor_id != self.vendor.id:
            self.agreement = None
        repriced = await self.repriced_lines()
        for line, unit_price, agreement_line in repriced:
            line.unit_price = unit_price
            line.agreement_line = agreement_line

    @Model.ui_effect("tax_rule")
    async def on_tax_rule_change(self):
        """Show every line under the new rule before it is saved (update() does the same
        for every other path)."""
        await self.fetch_related("lines", "tax_rule")
        TaxRule = get_model("TaxRule")
        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant_id:
                continue
            line.taxes = await TaxRule.line_taxes(
                line.product_variant_id, "Purchase", self.tax_rule
            )
        # The line amounts and the order's totals follow the new taxes on their own.

    @Model.ui_effect("company")
    async def on_company_change(self):
        """Update defaults when company changes."""
        if self.company:
            await self.fetch_related("company")
            if self.company.currency and not self.currency:
                self.currency = self.company.currency

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_send(self):
        """Send RFQ/PO to vendor via email."""
        if self.state not in ["RFQ", "Sent", "Purchase Order", "Done"]:
            raise UserError("Cannot send in current state.")

        # Mark an RFQ as Sent once it has been emailed to the vendor.
        if self.state == "RFQ":
            await self.update(state="Sent")

        EmailTemplate = get_model("EmailTemplate")
        template = await EmailTemplate.filter(identifier="purchase_order_send_template").first()

        await self.fetch_related("vendor")
        # A vendor that is a company usually keeps no email of its own — the address
        # belongs to the person underneath it — so resolve who can actually be reached.
        contacts = await self.vendor.send_message_contacts() if self.vendor else []

        return {
            "type": "send_message",
            "model": "PurchaseOrder",
            "record_id": self.id,
            "template_id": template.id if template else None,
            "contacts": contacts,
        }

    async def action_confirm(self):
        """Confirm the RFQ as a purchase order."""
        if self.state not in ["RFQ", "Sent"]:
            raise UserError("Only RFQs can be confirmed.")

        await self.fetch_related("lines")
        if not self.lines:
            raise UserError("Cannot confirm an order without lines.")

        await self._assert_lines_meet_vendor_minimums()
        problem = await self._agreement_problem()
        if problem:
            raise UserError(problem)

        await self.update(state="Purchase Order")

    async def auto_confirm_from_procurement(self):
        """Confirm an RFQ that procurement raised automatically, or leave it for the buyer.

        Auto-Confirm is a convenience for orders needing no human judgement; it is not a
        promise that every order can be committed. A vendor minimum the demand does not
        reach needs a decision — buy more, or renegotiate the line — and this runs inside a
        SALE confirmation, so raising here would refuse a customer's order over a purchasing
        term the salesperson can do nothing about. The RFQ stays an RFQ instead, which is
        already where a buyer looks for orders wanting attention.

        Returns True when the order was confirmed.
        """
        short = await self._lines_below_vendor_minimums()
        if short:
            logger.info(
                "Purchase order %s left as an RFQ — below the vendor's minimum: %s",
                self.name or self.id,
                "; ".join(short),
            )
            return False
        problem = await self._agreement_problem()
        if problem:
            logger.info("Purchase order %s left as an RFQ — %s", self.name or self.id, problem)
            return False
        await self.action_confirm()
        return True

    async def _agreement_problem(self):
        """Why this order cannot be committed under its agreement, or None.

        Returned rather than raised for the same reason vendor minimums are: procurement
        confirms orders inside a SALE confirmation, where the salesperson can do nothing
        about a purchasing contract — `auto_confirm_from_procurement` leaves the RFQ for a
        buyer instead.

        An RFQ may ask for anything — like a vendor minimum, the agreement is read where the
        question becomes an order. Confirming is the commitment, so this is where an
        expired agreement, one with another vendor, or a quantity beyond what is left stops
        being a draft and is refused. The quantity check counts every open call-off: two
        RFQs each claiming the last 40 units cannot both be confirmed.
        """
        await self.fetch_related("lines", "agreement")
        drawn = [line for line in (self.lines or []) if line.agreement_line_id]
        if not drawn and not self.agreement:
            return None

        AgreementLine = get_model("PurchaseAgreementLine")
        items = await AgreementLine.filter(
            id__in=list({line.agreement_line_id for line in drawn})
        ).prefetch_related("agreement", "product_variant", "product_variant__uom").all()

        agreements = {item.agreement_id: item.agreement for item in items}
        if self.agreement:
            agreements[self.agreement.id] = self.agreement
        if len(agreements) > 1:
            return (
                "An order can be drawn against one agreement only. Split these lines into "
                "separate orders, one per agreement."
            )

        order_date = self.date or await company_today(self.company_id)
        if isinstance(order_date, str):
            order_date = date.fromisoformat(order_date[:10])
        for agreement in agreements.values():
            if agreement.vendor_id != self.vendor_id:
                return (
                    t(
                        "This order is drawn against {agreement}, which is an agreement with "
                        "another vendor. Remove the agreement from the order, or order from "
                        "that vendor.",
                        agreement=agreement.name,
                    )
                )
            if not agreement.is_running(order_date):
                return (
                    t(
                        "Agreement {agreement} does not cover this order's date — it is not "
                        "confirmed, or the order date falls outside its validity period.",
                        agreement=agreement.name,
                    )
                )

        overdrawn = []
        ordered_by_item = await AgreementLine.ordered_for(items)
        for item in items:
            rounding = (item.product_variant.uom.rounding if item.product_variant.uom else None) or 0.0001
            ordered = ordered_by_item.get(item.id, 0.0)
            if compare(ordered, item.quantity, rounding=rounding) > 0:
                overdrawn.append(
                    t(
                        "{product} ({ordered} ordered of {agreed} agreed)",
                        product=item.product_variant.display_name,
                        ordered=f"{ordered:g}",
                        agreed=f"{item.quantity:g}",
                    )
                )
        if overdrawn:
            return (
                t(
                    "This order takes more than the agreement has left: {lines}. Lower the "
                    "quantities, or revise the agreement — Reset to Draft, raise the agreed "
                    "quantity, and confirm it again.",
                    lines=summarize_list(overdrawn),
                )
            )
        return None

    async def _assert_lines_meet_vendor_minimums(self):
        """Refuse to commit to quantities the vendor does not sell."""
        short = await self._lines_below_vendor_minimums()
        if short:
            raise UserError(
                t(
                    "This vendor does not supply these quantities: {lines}. Raise the "
                    "quantity to the minimum, or change the minimum on the vendor line in "
                    "the product's Purchase tab.",
                    lines=summarize_list(short),
                )
            )

    async def _lines_below_vendor_minimums(self):
        """Lines asking for less than the vendor sells, described for a person to read.

        An RFQ may ask for anything — putting 5 to a vendor whose list starts at 50 is a
        normal request, and one they may well accept. Confirming is where the question stops
        being a question and becomes an order, so the vendor's terms are read HERE rather
        than back where the demand was raised. That is also the only screen carrying both
        fixes: the buyer can raise the quantity, or amend the vendor line. Refusing at
        procurement time refused a salesperson confirming a customer order, who can do
        neither, and who was told to add the vendor that was already there.
        """
        ProductVendor = get_model("ProductVendor")

        await self.fetch_related("lines", "vendor")
        short = []
        for line in self.lines or []:
            if not line.product_variant_id:
                continue
            await line.fetch_related("product_variant", "product_variant__product", "uom")
            product = line.product_variant.product
            if not product:
                continue

            floor = await ProductVendor.get_supply_floor(
                product=product,
                vendor=self.vendor,
                product_variant=line.product_variant,
            )
            if not floor or not floor.min_qty:
                continue

            # `min_qty` is quoted in the vendor's own unit and the line may be written in
            # another, so compare them in one unit rather than as bare numbers.
            await floor.fetch_related("vendor_uom")
            ordered = line.quantity
            terms_uom = floor.vendor_uom
            if terms_uom and line.uom and line.uom.id != terms_uom.id:
                ordered = await line.uom.convert(ordered, terms_uom)

            if ordered >= floor.min_qty:
                continue

            short.append(
                t(
                    "{product} (minimum {minimum}, {ordered} ordered)",
                    product=product.name,
                    minimum=await floor.floor_description(),
                    ordered=f"{ordered:g}",
                )
            )

        return short

    async def action_cancel(self):
        """Cancel the order — only while nothing has happened against it.

        Cancelling says the purchase never took place. Once the vendor has billed part of
        it (or, with inventory, delivered part of it) that is no longer true: the bill and
        the goods are real, and a Cancelled order beside them drops out of every open-orders
        list while still owing or holding them. Such an order is finished another way —
        returned, or closed short with what arrived.
        """
        await self._assert_cancellable()
        await self.update(state="Cancelled")

    async def _assert_cancellable(self):
        """Raise if this order can no longer be cancelled.

        Extended by the inventory bridge to refuse an order with received goods; every
        override of `action_cancel` that tears something down calls this FIRST, so nothing
        is undone for an order the base then refuses to cancel.
        """
        if self.state == "Done":
            raise UserError("Completed orders cannot be cancelled.")
        await self.fetch_related("lines")
        billed = [
            line for line in (self.lines or [])
            if line.display_type == "Product" and line.qty_billed > 0
        ]
        if billed:
            raise UserError(
                t(
                    "This order has already been billed, so it cannot be cancelled. Record a "
                    "vendor credit note against the bill first (or return the goods with "
                    "Return Items); an order that will not be completed can then be cancelled."
                )
            )

    async def action_reset_draft(self):
        """Reset cancelled order to draft."""
        if self.state != "Cancelled":
            raise UserError("Only cancelled orders can be reset to draft.")

        await self.update(state="RFQ")

    async def action_mark_done(self):
        """Mark order as done when all bills are complete."""
        if self.state != "Purchase Order":
            raise UserError("Only confirmed purchase orders can be marked as done.")

        if self.bill_status != "Fully Billed":
            raise UserError("Order has pending bills.")

        await self.update(state="Done")

    async def action_create_bill(self):
        """Open bill creation wizard."""
        if self.state != "Purchase Order":
            raise UserError("Only confirmed purchase orders can be billed.")

        if self.bill_status == "Fully Billed":
            raise UserError("This order is already fully billed.")
        if self.bill_status != "To Bill":
            raise UserError(await self._nothing_to_bill_message())

        return {
            "type": "wizard",
            "model": "CreateBillWizard",
            "title": "Create Bill",
            "ctx": {
                "active_id": self.id,
                "default_order": self.id,
            },
        }

    async def _nothing_to_bill_message(self):
        """Why a confirmed order has nothing the vendor may bill yet, for a person to read.

        The basis is per line (`PurchaseOrderLine.bill_policy`): a line billed on received
        quantities has nothing to bill until goods arrive, and one billed on ordered
        quantities is billable at once — so the reason names whichever applies.
        """
        await self.fetch_related("lines")
        product_lines = [line for line in (self.lines or []) if line.display_type == "Product"]
        if not product_lines:
            return t("This order has no product lines, so there is nothing to bill.")
        for line in product_lines:
            if await line.bill_policy() == "Received Quantities":
                return t(
                    "Nothing on this order can be billed yet — it is billed on received "
                    "quantities, and nothing has been received. Receive the goods first."
                )
        return t("Everything on this order has already been billed.")

    async def action_view_bills(self):
        """View related vendor bills."""
        await self.fetch_related("lines")

        env = env_ctx.get()
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        line_ids = [line.id for line in self.lines or []]
        if not line_ids:
            raise UserError("No order lines found.")

        bill_lines = (
            await FinancialDocumentLine.filter(purchase_lines__id__in=line_ids)
            .prefetch_related("financial_document")
            .all()
        )

        bill_ids = list(set(bl.financial_document.id for bl in bill_lines if bl.financial_document))

        if not bill_ids:
            raise UserError("No bills found for this order.")

        if len(bill_ids) == 1:
            return await get_action(
                model="FinancialDocument",
                record_id=bill_ids[0],
            )

        # `replace_filter`: these ids ARE the answer. The action's own
        # `Q(type='Vendor Bill')` would strip any vendor credit note the button counted.
        return await get_action(
            identifier="financial_document_vendor_bill_action",
            global_filter=f"Q(id__in={bill_ids})",
            replace_filter=True,
        )

    async def action_return_items(self):
        """Open the Return Items wizard for this order.

        The wizard lists what's actually returnable (received/billed, minus what earlier
        returns already took) and creates nothing until the user commits — the earlier
        behaviour minted a numbered PurchaseReturn just for opening the screen, which then
        had to be pruned or cancelled.
        """
        if self.state not in ("Purchase Order", "Done"):
            raise UserError("Only confirmed purchase orders can be returned.")

        # Don't open an empty grid — if nothing is returnable, say why instead.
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
            "model": "PurchaseReturnWizard",
            "title": "Return Items",
            "ctx": {
                "active_id": self.id,
                "default_order": self.id,
            },
        }

    async def _nothing_returnable_message(self):
        """Explain *why* nothing is returnable, distinguishing the two cases the user
        can't tell apart from the button: lines that were never received/billed vs. lines
        that were, but whose returnable quantity earlier returns already took back.
        Assumes `lines` (and their product_variant) are fetched."""
        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue
            if await line._returnable_basis() > 0:
                return t(
                    "Nothing is available to return on this order — everything that was "
                    "received or billed has already been returned to the vendor."
                )
        return t(
            "Nothing is available to return on this order — its lines must be "
            "received or billed before they can be returned to the vendor."
        )

    async def _line_returnable_remaining(self, line):
        """Units of `line` still returnable to the vendor — see
        `PurchaseOrderLine.returnable_remaining`, the single definition this door and
        the confirm guard both read."""
        return await line.returnable_remaining()

    async def _create_return_draft(self, line_qty_map=None, line_segments=None):
        """Build a draft PurchaseReturn pre-filled from this order's product lines.

        Shared by the Return Items wizard (which passes a {purchase_order_line_id: qty}
        map plus, per line, the breakdown the user picked) and by callers that just want
        everything returnable pre-filled (an import, a script, `line_qty_map=None`). Each
        line's quantity is capped at its returnable remainder either way.

        `line_segments` is {purchase_order_line_id: [(extra_vals, qty)]} — the caller's own
        split of a line's quantity into return lines, applied verbatim. Without it the
        split is derived instead (see `_return_line_vals`).
        """
        if self.state not in ("Purchase Order", "Done"):
            raise UserError("Only confirmed purchase orders can be returned.")

        await self.fetch_related("lines", "vendor", "currency", "company")
        PurchaseReturn = get_model("PurchaseReturn")
        PurchaseReturnLine = get_model("PurchaseReturnLine")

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

        purchase_return = await PurchaseReturn.create(
            purchase_order=self,
            vendor=self.vendor,
            company=self.company,
            currency=self.currency,
        )
        for line, qty, tax_ids in specs:
            base_vals = {
                "purchase_return": purchase_return,
                "purchase_order_line": line,
                "product_variant": line.product_variant,
                "description": line.description,
                "quantity": qty,
                "unit_price": line.unit_price,
                "taxes": tax_ids,
            }
            segments = (line_segments or {}).get(line.id)
            for vals in await self._return_line_vals(line, base_vals, segments):
                await PurchaseReturnLine.create(**vals)
        return purchase_return

    async def _return_line_vals(self, line, vals, segments=None):
        """The return line(s) one order line contributes to a draft return.

        `segments` is the caller's own breakdown — `[(extra_vals, qty)]` — used when the
        return comes from the Return Items wizard, where the user already said how the
        quantity splits and which unit each part is. It is applied verbatim: base purchase
        never has to know what the extra values mean, and the user's choice is not
        second-guessed by re-deriving it.

        With no breakdown it is one line: base purchase returns a quantity and has nothing
        to identify individual units by. The inventory bridge derives the split from the
        move ledger there, so a caller that only passes quantities still gets per-lot
        lines.
        """
        if not segments:
            return [vals]
        rows = []
        budget = vals.get("quantity") or 0.0
        for extra, seg_qty in segments:
            if budget <= 0:
                break
            take = min(seg_qty, budget)
            budget -= take
            rows.append({**vals, **extra, "quantity": take})
        # The line was capped below what the breakdown accounted for (an earlier return
        # took some in the meantime); the remainder still goes back, just unattributed.
        if budget > 0:
            rows.append({**vals, "quantity": budget})
        return rows

    async def action_vendor_confirm(self):
        """Portal action: Vendor confirms/accepts the RFQ."""
        if self.state not in ["RFQ", "Sent"]:
            raise UserError("Only RFQs can be confirmed.")

        # One confirmation, whoever presses it: the vendor's Confirm Order commits to the
        # same order the buyer's Confirm does, so it passes the same checks (vendor
        # minimums, the agreement's remaining quantity and validity) and has the same
        # consequences (receipts, subcontracting) — every module extends `action_confirm`.
        await self.action_confirm()

        # `success` is not a type the client dispatches on — it falls through to the
        # generic "All done!" and the message below never reaches the user.
        return {
            "type": "notify",
            "color": "green",
            "message": "Order confirmed successfully.",
        }
