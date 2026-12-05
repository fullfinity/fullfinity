# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.template_compiler import format_monetary
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.utils import compare, money_is_zero, round_float

from ._conditions import worst_condition
from datetime import timedelta
import logging

logger = logging.getLogger(__name__)

# What a line's price is computed for: the rental window, and for a rental billed by the
# period the period's length and the days it charges. A change to any of them reprices.
PRICING_FIELDS = ("rental_start", "rental_end", "billing_cycle", "billing_interval_days",
                  "charging_calendar", "work_schedule")


class RentalOrder(Model):
    _verbose_name = "Rental Order"
    # Unique within the COMPANY, matching how it is numbered: each company
    # counts its own, so two may hold the same reference.
    _unique_together = [("company", "name")]
    # Numbered from the documents that exist, not a stored counter — see
    # `_numbering`. Scope is stated rather than assumed.
    _numbering = {
        "name": {
            "when": "create",
            "sequence": "rental_order_sequence",
            "date": "date",
        },
    }
    _name_field = "name"
    _collaborate = True
    _track = True
    _follow_fields = ["user", "contact"]
    _order_by = ["rental_start DESC", "name DESC"]
    _global_search = True

    # Once out for pickup the customer, dates and financial terms are locked; only
    # lines (return quantities/condition), state, and what the rental's own actions record
    # still move: the return stamp, the deposit status (Collect Deposit works on a picked-up
    # rental, Refund Deposit on a returned or cancelled one) and the late fee (accrued while
    # out, settled at return, marked invoiced). Those are consequences of an action the user
    # may take, not edits — locking them refused Collect Deposit after pickup, Refund Deposit
    # and a late return to everyone but an elevated caller.
    _controlled_edits = [{
        "exclusions": ["state", "lines", "returned_at", "deposit_status", "is_overdue",
                       "late_fee_amount", "late_fee_invoiced", "late_fee_returned",
                       # What the billing run records as it goes (see rental_order_billing).
                       "next_billing_date", "billing_due", "billing_settled"],
        "condition": "Q(state__in=['Picked Up', 'Returned', 'Done', 'Cancelled'])",
    }]

    # === Identity ===
    # Unique: this is the document's identity. Nothing refused a second row carrying
    # the same number, so a concurrency bug in the generator went unnoticed until two
    # orders turned up as SO-2026-00022. The engine fills it from `_numbering` before the
    # row is written, and the column carries NO `default=`: `_fill_numbered_fields` skips
    # a column that already holds a value, so a "Draft" placeholder is what every row
    # would land with — and the second one dies on this constraint.
    name = Char(max_length=50, description="Order Number", required=True, clone=False)

    # === State Machine ===
    # Quote → Sent → Confirmed (stock reserved) → Picked Up (goods out) →
    # Returned (goods back) → Done (settled). Cancelled from any pre-pickup state.
    state = Selection(
        choices=["Quote", "Sent", "Confirmed", "Picked Up", "Returned", "Done", "Cancelled"],
        default="Quote",
        description="Status",
        clone=False,
    )

    # === Dates ===
    date = Date(description="Order Date", required=True, default=lambda self: company_today())
    rental_start = Datetime(
        description="Rental Start",
        required=True,
        default=lambda self: company_day_start(),   # the company's midnight, as an instant
        hint="When the customer takes the goods.",
    )
    rental_end = Datetime(
        description="Rental End",
        default=lambda self: self._default_rental_end(),
        hint="When the goods are due back. An open-ended rental leaves it blank until the "
        "customer gives notice.",
    )
    # The return date isn't known when the goods go out — scaffolding on a building site, a
    # generator until the mains are connected. Such a rental is billed by the period until the
    # goods come back (see `billing_cycle`), holds its units with no end, and is overdue only
    # once a Rental End has been set and passed.
    is_open_ended = Boolean(
        default=False,
        description="Open-Ended",
        hint="The return date isn't known yet. The rental is billed every period until the "
        "goods come back; set the Rental End once the customer gives notice.",
    )
    # Actuals, stamped by the pickup/return actions — the basis for late fees.
    picked_up_at = Datetime(description="Picked Up At", clone=False)
    returned_at = Datetime(description="Returned At", clone=False)

    duration_hours = Float(
        description="Duration (hours)",
        calculate="compute_duration",
        track=True,
        store=True,
        hint="Length of the rental window, used to price the lines.",
    )
    duration_display = Char(
        description="Duration",
        calculate="compute_duration",
        store=False,
    )
    is_overdue = Boolean(
        description="Overdue",
        calculate="compute_overdue",
        track=True,
        store=True,
        clone=False,
        hint="Goods are still out past the rental end date.",
    )
    # Empty unless overdue — lets the list render a red "Overdue" badge only on the
    # rows that are overdue, instead of a raw true/false in every row.
    overdue_label = Char(
        max_length=20,
        description="Overdue",
        calculate="compute_overdue",
        store=False,
        clone=False,
    )

    # === Contact & Addresses ===
    contact = ManyToOne(
        "Contact",
        related_name="rental_orders",
        required=True,
        description="Customer",
        on_delete="RESTRICT",
        # Who the document is raised for: a company, or a person — including one who
        # works at a company. Addresses need no exclusion here: a place is never flagged
        # as a customer (Contact._mirror_commercial_flags_from_company skips them), which
        # is the one rule every customer picker in the product narrows on.
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
    )
    contact_address = Text(
        description="Customer Address",
        related_field="contact__formatted_address",
        store=False,
    )
    invoice_address = ManyToOne(
        "Contact", related_name="rental_orders_invoice", description="Invoice Address", on_delete="SET NULL"
    )
    delivery_address = ManyToOne(
        "Contact", related_name="rental_orders_delivery", description="Delivery Address", on_delete="SET NULL"
    )

    # === Financial terms ===
    currency = ManyToOne(
        "Currency",
        related_name="rental_orders",
        required=True,
        description="Currency",
        on_delete="RESTRICT",
        default=lambda self: self._default_currency(),
    )
    payment_terms = ManyToOne(
        "PaymentTerm",
        related_name="rental_orders",
        description="Payment Terms",
        on_delete="SET NULL",
        calculate="compute_payment_terms",
        store=True,
        readonly=False,
    )
    tax_rule = ManyToOne(
        "TaxRule",
        related_name="rental_orders",
        description="Tax Rule",
        on_delete="SET NULL",
        calculate="compute_tax_rule",
        store=True,
        readonly=False,
    )

    # === Team / source ===
    user = ManyToOne(
        "User",
        related_name="rental_orders",
        description="Rental Agent",
        on_delete="SET NULL",
        required=True,
        default=lambda self: get_current_user(self),
        filter="Q(groups__identifier='core_internal')",
    )
    origin = Char(max_length=255, description="Source")
    company = ManyToOne(
        "Company",
        related_name="rental_orders",
        required=True,
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )

    # === Lines ===
    lines = OneToMany("RentalOrderLine", related_name="order", description="Rental Lines", clone=True)
    # Some of what was booked has not been handed over yet — the Pick Up button stays.
    pickup_pending = Boolean(
        description="Pickup Pending",
        calculate="compute_pickup_pending",
        store=True,
        clone=False,
    )

    # === Deposit ===
    deposits = OneToMany("RentalDeposit", related_name="rental_order", description="Deposits")
    deposit_total = Monetary(
        description="Security Deposit",
        calculate="compute_deposit_total",
        store=True,
        currency_field="currency",
        hint="Refundable deposit held while the goods are out.",
    )
    deposit_status = Selection(
        choices=["Not Collected", "Held", "Refunded"],
        # The column's width from when the choices included a longer one; narrowing it
        # gains nothing and would be a breaking retype.
        max_length=18,
        default="Not Collected",
        description="Deposit Status",
        clone=False,
    )
    deposit_notice = Text(
        description="Deposit Notice",
        calculate="compute_deposit_notice",
        store=False,
        clone=False,
    )

    # === Late fees (accrued by the daily cron while overdue) ===
    late_fee_amount = Monetary(
        description="Late Fees",
        default=0.0,
        currency_field="currency",
        clone=False,
        hint="Overdue charges accrued since the rental end date.",
    )
    late_fee_invoiced = Monetary(
        description="Late Fees Invoiced",
        default=0.0,
        currency_field="currency",
        clone=False,
    )
    # What units that came back late (or were written off) owe for the days they were overdue.
    # Once a unit is back it no longer counts as "out", so without this the accrual — which
    # counts the units still out — forgot it: a late return between two daily runs was never
    # charged at all, and a partial return lowered the fee already accrued for the units
    # returned. Banked at each return; the accrual adds the units still out on top.
    late_fee_returned = Monetary(
        description="Late Fees on Returned Units",
        default=0.0,
        currency_field="currency",
        clone=False,
    )

    # === Totals (computed) ===
    rental_subtotal = Monetary(
        description="Rental Charges", calculate="compute_totals", store=True, currency_field="currency"
    )
    damage_total = Monetary(
        description="Damage Charges", calculate="compute_totals", store=True, currency_field="currency"
    )
    total_tax = Monetary(description="Tax", calculate="compute_totals", store=True, currency_field="currency")
    total = Monetary(description="Total", calculate="compute_totals", store=True, currency_field="currency")

    # === Invoicing status ===
    # "Invoiced to Date": a rental billed by the period whose periods so far are all invoiced
    # while the goods are still out — not To Invoice, and not finished either.
    invoice_status = Selection(
        choices=["Nothing to Invoice", "To Invoice", "Invoiced to Date", "Fully Invoiced"],
        description="Invoice Status",
        calculate="compute_invoice_status",
        track=True,
        store=True,
        clone=False,
    )
    invoices_count = Integer(description="Invoices", calculate="compute_invoices_count", store=False)

    # === Content ===
    terms_conditions = Text(description="Terms & Conditions", hint="Displayed on the printed rental agreement.")

    # =========================================================================
    # CREATE
    # =========================================================================

    async def update(cls, records, **vals):
        """Carry the order's lines onto a new rental window.

        The form's `on_window_change` effect already reprices what the user is looking at, but
        the form is one of several ways the window moves: the API and importers write it
        directly, and a bridge can extend or shorten a booking. A price that only follows on
        one of those paths is worse than one that never follows.

        It runs AFTER the write, so the window it prices against is the one being saved rather
        than the one being replaced, and only when the window genuinely MOVES — the form
        re-submits both dates on every save, and re-fetching rates then would overwrite a rate
        someone agreed by hand.
        """
        window_fields = [f for f in PRICING_FIELDS if f in vals]
        before = (
            {r.id: r._pricing_terms() for r in records} if window_fields else {}
        )
        holds_before = (
            {r.id: (r.rental_start, r.rental_end) for r in records}
            if ("rental_start" in vals or "rental_end" in vals) else {}
        )

        # The tax rule follows the customer as an editable compute, so it moves inside
        # this update without being one of its vals: compare, never test `in vals`.
        rule_before = {r.id: r.tax_rule_id for r in records}

        result = await super().update(records, **vals)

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
            if record.id in holds_before and (record.rental_start, record.rental_end) != holds_before[record.id]:
                await record._move_holds()
            if not window_fields:
                continue
            if record._pricing_terms() == before.get(record.id):
                continue
            for line, unit_price in await record.repriced_lines():
                await line.update(unit_price=unit_price)
        return result

    async def create(cls, records):
        Sequence = get_model("Sequence")
        Company = get_model("Company")
        for record in records:
            # Numbered by the engine from `_numbering`.
            # currency is required; resolve it from the order's company (or the
            # user's) for every programmatic path (demo/import/API), since the
            # form default lambda doesn't run on a bulk create.
            if not record.get("currency"):
                record["currency"] = await cls._resolve_currency_id(record.get("company"))

            # Auto-default the invoice & delivery addresses from the customer so EVERY
            # rental carries both — not only ones built through the interactive form's
            # contact ui-effect, but also those created from demo/import, the portal, or
            # the API. Independent of the "Separate Invoice & Delivery Addresses" setting,
            # which only controls whether the fields are shown — never whether stored.
            contact_val = record.get("contact")
            if contact_val and (not record.get("invoice_address") or not record.get("delivery_address")):
                contact = await cls._as_contact_record(contact_val)
                if contact:
                    invoice_addr, delivery_addr = await cls._resolve_customer_addresses(contact)
                    if not record.get("invoice_address"):
                        record["invoice_address"] = invoice_addr.id
                    if not record.get("delivery_address"):
                        record["delivery_address"] = delivery_addr.id
        return await super().create(records)

    async def _default_currency(self):
        cid = await self._resolve_currency_id(None)
        if cid:
            return await get_model("Currency").filter(id=cid).first()
        return None

    async def _resolve_currency_id(cls, company_ref):
        """Resolve a currency id for a new rental from (in order): the order's own
        company, the current user's company, any company with a currency, then any
        currency at all. Currency is required, so this must never return None on a
        DB that has at least one currency."""
        Company = get_model("Company")
        Currency = get_model("Currency")

        async def _cur_of(company):
            if not company:
                return None
            await company.fetch_related("currency")
            return company.currency.id if company.currency else None

        # 1) the order's own company (ref may be an id or a record)
        if company_ref and not isinstance(company_ref, str):
            company_id = company_ref if isinstance(company_ref, int) else company_ref.id
            company = await Company.filter(id=company_id).first()
            cid = await _cur_of(company)
            if cid:
                return cid
        # 2) the current user's / active company
        cid = await _cur_of(await get_user_company(cls))
        if cid:
            return cid
        # 3) any company that has a currency
        for company in await Company.filter().all():
            cid = await _cur_of(company)
            if cid:
                return cid
        # 4) any currency
        cur = await Currency.filter().order_by("id ASC").first()
        return cur.id if cur else None

    # =========================================================================
    # COMPUTED
    # =========================================================================

    @Model.calculate("rental_start", "rental_end", "is_open_ended")
    async def compute_duration(self):
        for record in self:
            hours = 0.0
            if record.rental_start and record.rental_end and record.rental_end > record.rental_start:
                hours = (record.rental_end - record.rental_start).total_seconds() / 3600.0
            record.duration_hours = hours
            if not hours and record.is_open_ended:
                record.duration_display = t("Open-ended")
            else:
                record.duration_display = record._format_duration(hours)

    @Model.calculate("lines", "lines__quantity", "lines__qty_picked_up", "state")
    async def compute_pickup_pending(self):
        for record in self:
            record.pickup_pending = record.state in ("Confirmed", "Picked Up") and any(
                line.quantity - line.qty_picked_up > 1e-9
                for line in record.lines or []
                if line.display_type == "Product" and line.product_variant_id
            )

    def _format_duration(self, hours):
        if not hours:
            return ""
        days = hours / 24.0
        if days >= 1:
            whole = int(days)
            rem_h = round(hours - whole * 24)
            if rem_h:
                return f"{whole}d {rem_h}h"
            return f"{whole} day" if whole == 1 else f"{whole} days"
        h = round(hours)
        return f"{h} hour" if h == 1 else f"{h} hours"

    @Model.calculate("state", "rental_end", "returned_at")
    async def compute_overdue(self):
        now = utc_now()
        for record in self:
            overdue = bool(record.state == "Picked Up" and record.rental_end and record.rental_end < now)
            record.is_overdue = overdue
            record.overdue_label = "Overdue" if overdue else ""

    @Model.calculate("deposit_total", "deposit_status", "state", "currency")
    async def compute_deposit_notice(self):
        """Message shown as an Alert when a deposit is due but not yet collected;
        empty otherwise so the Alert self-hides. Only once the rental is confirmed
        (a deposit isn't collectible on a draft quotation)."""
        for record in self:
            if (
                record.state in ("Confirmed", "Picked Up")
                and (record.deposit_total) > 0
                and record.deposit_status == "Not Collected"
            ):
                # The notice is read in the app by the user looking at the order, so the
                # amount groups the way their language does — same language `t()` resolves.
                record.deposit_notice = t(
                    "A refundable security deposit of {amount} has not been collected yet. "
                    "Use “Collect Deposit” to charge it.",
                    amount=format_monetary(
                        record.deposit_total, record.currency, locale=await ambient_number_locale()
                    ),
                )
            else:
                record.deposit_notice = ""

    @Model.calculate(
        "lines",
        "lines__subtotal",
        "lines__price_total",
        "lines__damage_charge",
        "late_fee_amount",
    )
    async def compute_totals(self):
        for record in self:
            await record._recompute_order_totals()

    async def _recompute_order_totals(self):
        """Rental revenue = line rental charges + damage charges + accrued late
        fees, plus tax. Split out so add-ons can re-declare the dependency set.
        Deposit is deliberately excluded — it is a refundable liability, not
        revenue (see compute_deposit_total)."""
        await self.fetch_related("lines", "currency")
        Tax = get_model("Tax")

        rental_subtotal = 0.0
        damage_total = 0.0
        total_tax = 0.0

        for line in self.lines or []:
            if line.display_type != "Product":
                continue
            line_sub = line.subtotal
            rental_subtotal += line_sub
            # Rental tax already folded into the line's price_total.
            total_tax += line.price_total - line_sub

            damage = line.damage_charge
            if damage:
                # Invoiced as a unit price under the line's taxes, so it is a PRICED
                # amount: the figures its invoice line will carry (Tax.compute_line).
                await line.fetch_related("taxes")
                dmg = await Tax.compute_line(line.taxes, 1, damage, currency=self.currency)
                damage_total += dmg["subtotal"]
                total_tax += dmg["tax"]

        rounding = self.currency.rounding if self.currency else 0.01
        late = self.late_fee_amount  # penalty — not taxed

        self.rental_subtotal = round_float(rental_subtotal, rounding=rounding)
        self.damage_total = round_float(damage_total, rounding=rounding)
        self.total_tax = round_float(total_tax, rounding=rounding)
        self.total = round_float(rental_subtotal + damage_total + late + total_tax, rounding=rounding)

    @Model.calculate("lines", "lines__quantity", "lines__deposit_unit", "currency")
    async def compute_deposit_total(self):
        for record in self:
            total = 0.0
            for line in record.lines or []:
                if line.display_type != "Product":
                    continue
                total += line.quantity * line.deposit_unit
            rounding = record.currency.rounding if record.currency else 0.01
            record.deposit_total = round_float(total, rounding=rounding)

    @Model.calculate("lines", "lines__qty_invoiced", "lines__quantity", "state", "damage_total",
                     "late_fee_amount", "late_fee_invoiced", "is_periodic", "billing_due",
                     "billing_settled", "lines__invoice_lines",
                     "lines__invoice_lines__financial_document__state")
    async def compute_invoice_status(self):
        for record in self:
            if record.state not in ["Confirmed", "Picked Up", "Returned", "Done"]:
                record.invoice_status = "Nothing to Invoice"
                continue
            if record.is_periodic:
                # Billed by the period: the billing run says what is due (see
                # `_refresh_billing`), damages included.
                if record.billing_due:
                    record.invoice_status = "To Invoice"
                elif record.billing_settled:
                    record.invoice_status = "Fully Invoiced"
                elif await record._has_period_invoices():
                    record.invoice_status = "Invoiced to Date"
                else:
                    record.invoice_status = "Nothing to Invoice"
                continue
            to_invoice = 0.0
            invoiced = 0.0
            for line in record.lines or []:
                if line.display_type != "Product":
                    continue
                to_invoice += max(0.0, line.quantity - line.qty_invoiced)
                invoiced += line.qty_invoiced
            # Uninvoiced damages or late fees also count as "to invoice".
            damages_billable = record.damage_total > 0 and record._damage_uninvoiced()
            late_billable = record.late_fee_amount - record.late_fee_invoiced > 0.001

            if to_invoice > 0 or damages_billable or late_billable:
                record.invoice_status = "To Invoice"
            elif invoiced > 0:
                record.invoice_status = "Fully Invoiced"
            else:
                record.invoice_status = "Nothing to Invoice"

    async def _has_period_invoices(self):
        """Whether any period has been invoiced — a draft counts, as the billing run counts it
        (a period on a draft invoice is not billed again)."""
        await self.fetch_related("lines", "lines__invoice_lines", "lines__invoice_lines__financial_document")
        return any(
            inv_line.financial_document and inv_line.financial_document.state != "Cancelled"
            for line in self.lines or []
            for inv_line in line.invoice_lines or []
        )

    def _damage_uninvoiced(self):
        # A damage charge is billable until its line has been invoiced for it.
        for line in self.lines or []:
            if (line.damage_charge) > 0 and not line.damage_invoiced:
                return True
        return False

    @Model.calculate()
    async def compute_invoices_count(self):
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        for record in self:
            await record.fetch_related("lines")
            line_ids = [l.id for l in record.lines or []]
            invoice_ids = set()
            if line_ids:
                # Only the parent ids are wanted — read the column, don't build the rows.
                invoice_ids = {
                    doc_id
                    for doc_id in await FinancialDocumentLine.filter(rental_lines__id__in=line_ids)
                    .values_list("financial_document", flat=True)
                    .all()
                    if doc_id
                }
            invoice_ids |= await record._deposit_document_ids()
            record.invoices_count = len(invoice_ids)

    async def _deposit_document_ids(self):
        await self.fetch_related("deposits", "deposits__invoice", "deposits__refund")
        ids = set()
        for dp in self.deposits or []:
            if dp.invoice:
                ids.add(dp.invoice.id)
            if dp.refund:
                ids.add(dp.refund.id)
        return ids

    # =========================================================================
    # UI EFFECTS
    # =========================================================================

    # The customer's terms. Editable computes (readonly=False): derived when an order is
    # made without them, kept when somebody sets them, derived again when the customer
    # (or, for the tax rule, the company) changes — on the form and every other path.

    @Model.calculate("contact", "company")
    async def compute_payment_terms(self):
        """The contact's terms, else the company default (PaymentTerm.for_contact)."""
        PaymentTerm = get_model("PaymentTerm")
        for record in self:
            record.payment_terms = await PaymentTerm.for_contact(
                record.contact, "Sale", record.company_id
            )

    @Model.calculate("contact", "company")
    async def compute_tax_rule(self):
        TaxRule = get_model("TaxRule")
        for record in self:
            record.tax_rule = (
                await TaxRule.get_tax_rule(record.contact, record.company) if record.contact else None
            )

    @Model.ui_effect("tax_rule")
    async def on_tax_rule_change(self):
        """Show every line under the new rule before it is saved (update() does the same
        for every other path — see TaxRule.line_taxes)."""
        await self.fetch_related("lines", "tax_rule")
        TaxRule = get_model("TaxRule")
        for line in self.lines or []:
            if not line.product_variant_id:
                continue
            line.taxes = await TaxRule.line_taxes(line.product_variant_id, "Sale", self.tax_rule)
        # The line amounts and the totals follow the new taxes on their own.

    @Model.ui_effect("contact")
    async def on_contact_change(self):
        if not self.contact:
            # Addresses go with the customer. (Payment terms and tax rule follow it as
            # editable computes.)
            self.invoice_address = None
            self.delivery_address = None
            return
        await self.fetch_related("contact")
        await self._set_default_addresses()

    async def repriced_lines(self, charge_hours=None) -> list:
        """`[(line, unit_price)]` for every line the rental window reprices.

        The whole order rents for ONE window, so the duration price of each line moves with
        it. Figures are returned rather than written because the two callers apply them
        differently: the form effect assigns them to a record that is never saved, and the
        write path hands each to `update()` — which it can only do if the value has not
        already been put on the record, or the write moves nothing and cascades nothing.

        Skipped: sections and notes, lines with no product, and any line whose terms
        `is_price_settled` says are already fixed.
        """
        await self.fetch_related("lines", "currency")
        if charge_hours is None:
            charge_hours = self.charge_hours

        changed = []
        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue
            if line.is_price_settled():
                continue
            price = await line.rental_price_for(charge_hours)
            if price is None or money_is_zero(price - line.unit_price, self.currency):
                continue
            changed.append((line, price))
        return changed

    @Model.ui_effect("rental_start", "rental_end", "billing_cycle", "billing_interval_days",
                     "charging_calendar", "work_schedule")
    async def on_window_change(self):
        """Reprice every line when what it is priced for changes — the rental window, or for
        a rental billed by the period the length of one period and the days it charges. The
        whole order rents on one set of terms, so the price of each line moves with them."""
        hours = await self._pricing_hours()
        if not hours:
            return
        repriced = await self.repriced_lines(hours)
        for line, unit_price in repriced:
            line.unit_price = unit_price
        # The line subtotals and the order total follow the new rates on their own.

    @Model.ui_effect("is_open_ended")
    async def on_open_ended_change(self):
        """An open-ended rental has no return date yet: the end the form proposed goes. (Its
        billing cycle follows on its own — see `compute_billing_cycle`.)"""
        if self.is_open_ended:
            self.rental_end = None

    # =========================================================================
    # HELPERS
    # =========================================================================

    def _pricing_terms(self):
        """The values of `PRICING_FIELDS` on this record, to tell whether a write moved one."""
        return (self.rental_start, self.rental_end, self.billing_cycle, self.billing_interval_days,
                self.charging_calendar, self.work_schedule_id)

    @classmethod
    async def _as_contact_record(cls, value):
        """Normalize a create-vals `contact` value (an int id or an already-resolved
        Contact record — the seed loader passes a record, the UI/API an id) to a Contact
        record, or None if it can't be resolved."""
        if isinstance(value, int):
            return await get_model("Contact").filter(id=value).first()
        if isinstance(value, str):
            return None  # an unresolved identifier — nothing to look up
        return value  # already a Contact record

    @classmethod
    async def _resolve_customer_addresses(cls, contact):
        """The default `(invoice_address, delivery_address)` for a customer — resolved by
        Contact itself (own address book first, the related company's second, the contact
        as the last resort), so every document type defaults the same way."""
        return await contact.resolve_purpose_addresses()

    async def _set_default_addresses(self):
        if not self.contact:
            return
        await self.fetch_related("contact")
        invoice_addr, delivery_addr = await self._resolve_customer_addresses(self.contact)
        self.invoice_address = invoice_addr
        self.delivery_address = delivery_addr

    async def _check_availability(self):
        """Refuse to confirm an over-booked order unless overbooking is allowed."""
        allow = await self._config_bool("rental_allow_overbooking")
        if allow:
            return
        RentalReservation = get_model("RentalReservation")
        # The variant is dereferenced below, so it has to be resolved here — an
        # unfetched relation is truthy but raises on attribute access, which made
        # every confirm fail rather than only the over-booked ones.
        await self.fetch_related("lines", "lines__product_variant", "company")
        # Two bookings of the last unit for overlapping dates read it free at the same moment
        # and both confirmed. Availability is counted from the holds on a product, so the
        # product is what is locked — in id order, so two orders never wait on each other —
        # and held until this order's own holds are written and committed. Only bookings of
        # the same product wait.
        variant_ids = sorted({line.product_variant.id for line in self.lines or []
                              if line.display_type == "Product" and line.product_variant})
        if variant_ids:
            with elevate():
                await get_model("ProductVariant").filter(id__in=variant_ids).order_by(
                    "id ASC").select_for_update().all()
        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue
            available = await RentalReservation.available_quantity(
                line.product_variant,
                self.rental_start,
                self.rental_end if not self._holds_open() else None,
                company=self.company,
                exclude_order=self,
            )
            if (line.quantity) > available + 1e-9:
                await line.product_variant.get_display_name()
                raise UserError(
                    t(
                        "Only {available:g} of {product} are available for this window "
                        "(you asked for {requested:g}). Adjust the dates or quantity, or "
                        "enable overbooking in Rental settings.",
                        available=available,
                        product=line.product_variant.display_name or line.description,
                        requested=line.quantity,
                    )
                )

    async def _create_reservations(self):
        """Place a dated hold for every product line's window."""
        RentalReservation = get_model("RentalReservation")
        await self.fetch_related("lines", "lines__product_variant", "company")
        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue
            await RentalReservation.create(
                product_variant=line.product_variant.id,
                quantity=line.quantity,
                date_from=self.rental_start,
                date_to=None if self._holds_open() else self.rental_end,
                state="Reserved",
                rental_order=self.id,
                rental_line=line.id,
                company=self.company.id if self.company else None,
            )

    def _holds_open(self) -> bool:
        """Whether this order's holds run with no end: an open-ended rental whose return date
        is not known yet."""
        return bool(self.is_open_ended and not self.rental_end)

    async def _move_holds(self):
        """Carry the order's live holds onto its rental window after the window moved — a
        confirmed booking re-dated, or an open-ended rental given its return date. A window
        that now reaches further than before must still find the units free."""
        RentalReservation = get_model("RentalReservation")
        holds = await RentalReservation.filter(
            rental_order=self.id, state__in=list(RentalReservation.OCCUPYING_STATES)
        ).all()
        if not holds:
            return
        await self._check_availability()
        date_to = None if self._holds_open() else self.rental_end
        for hold in holds:
            # A Picked Up hold keeps its start: the goods went out when they went out.
            vals = {"date_to": date_to}
            if hold.state == "Reserved":
                vals["date_from"] = self.rental_start
            await hold.update(**vals)

    async def _default_rental_end(self):
        """A new rental runs for the Default Rental Days of Rental settings. The setting used to
        be read by nothing — every new order ran one day whatever it said."""
        days = await self._config_number("rental_default_days", 1)
        days = int(days) if days and days > 0 else 1
        today = await company_today(self.company_id)
        return await company_day_start(today + timedelta(days=days), self.company_id)

    async def _config_bool(self, name):
        Configuration = get_model("Configuration")
        val = await Configuration.get_config(name, self.company_id if self.company_id else None)
        return bool(val)

    async def _on_order_confirmed(self):
        """Seam run after confirmation (base reserves stock). Bridges override to
        add their own fulfilment side-effects."""
        return

    async def _on_picked_up(self, picked_now):
        """Seam run after a pickup. ``picked_now`` is {line id: units handed over this time}
        — a line can go out in stages. The rental_inventory bridge moves the stock out here."""
        return

    async def _on_returned(self, returned_now):
        """Seam run after goods come back. `returned_now` is {line_id: qty just
        returned this time} so a bridge moves exactly the delta (not the cumulative
        qty_returned) — important for partial returns. The rental_inventory bridge
        records the inbound stock move here. Units recorded as lost are NOT in it —
        they go to `_on_lost`."""
        return

    async def _on_lost(self, lost_now):
        """Seam run when units are recorded as lost on return. `lost_now` is
        {line_id: qty lost this time}.

        A rented unit stays the company's asset while it is out (an operating lease), so a
        unit that never comes back is a disposal: it leaves the fleet here, and each bridge
        takes it off the books it keeps — rental_inventory scraps it out of stock at its
        cost, rental_asset disposes of its fixed asset. Whatever the customer is charged for
        it is income on the rental invoice (the damage charge), never netted against the loss.
        """
        if not lost_now:
            return
        await self.fetch_related("lines", "lines__product_variant")
        # The fleet is reduced by a trusted consequence of recording the loss — the rental
        # agent has no write access to products.
        with elevate():
            for line in self.lines or []:
                qty = lost_now.get(line.id)
                if not qty or not line.product_variant:
                    continue
                variant = line.product_variant
                await variant.update(rental_quantity=max(0.0, variant.rental_quantity - qty))

    # =========================================================================
    # REPORTING
    # =========================================================================

    async def report_portal_qr(self):
        """The portal URL printed as a QR on the agreement, for `report.portal_url`.

        Returned by ReportAction.data_method; merged on top of the serialized record.

        It is the SAME magic link the covering email's "View Online" button carries —
        deliberately, because a customer who kept the paper and a customer who kept the mail
        must not end up holding two independently-revocable ways in.

        Every state is portal-published (Rental Quotes covers Quote/Sent, Rentals covers the
        rest), so there is no state gate here. None whenever there is no portal page to
        reach — a contact we cannot name, no configured base URL. The template guards on it.
        """
        return {"portal_url": await get_model("PortalAccess").document_url("RentalOrder", self.id)}

    # =========================================================================
    # ACTIONS — lifecycle
    # =========================================================================

    async def action_send(self):
        if self.state not in ["Quote", "Sent", "Confirmed"]:
            raise UserError("Cannot send in the current state.")
        if self.state == "Quote":
            await self.update(state="Sent")
        EmailTemplate = get_model("EmailTemplate")
        template = await EmailTemplate.filter(identifier="rental_order_send_template").first()
        await self.fetch_related("contact")
        # A customer that is a company usually keeps no email of its own — the address
        # belongs to the person underneath it — so resolve who can actually be reached.
        contacts = await self.contact.send_message_contacts() if self.contact else []
        return {
            "type": "send_message",
            "model": "RentalOrder",
            "record_id": self.id,
            "template_id": template.id if template else None,
            "contacts": contacts,
        }

    async def action_confirm(self):
        if self.state not in ("Quote", "Sent"):
            raise UserError("Only draft rentals can be confirmed.")
        await self.fetch_related("lines")
        if not self.lines:
            raise UserError("Cannot confirm a rental without lines.")
        if self.rental_end and self.rental_start and self.rental_end <= self.rental_start:
            raise UserError("Set a rental end after the rental start before confirming.")
        if not self.rental_end and not self.is_open_ended:
            raise UserError(t(
                "Set the rental end before confirming, or mark the rental as open-ended if the "
                "return date isn't known."))
        if self.is_open_ended and not self.is_periodic:
            raise UserError(t(
                "An open-ended rental is billed by the period. Choose a billing cycle — weekly, "
                "monthly or every few days."))
        await self._check_availability()
        await self.update(state="Confirmed")
        await self._create_reservations()
        await self._on_order_confirmed()

    async def action_pickup(self):
        """Hand everything still to collect to the customer: record the pickup, flip the
        holds to Picked Up, and let the bridges move the stock out."""
        await self._check_pickup_allowed()
        return await self._pick_up(None)

    async def action_partial_pickup(self):
        """Open the pickup wizard, to hand over part of what was booked — the rest goes out
        later, from the same order."""
        await self._check_pickup_allowed()
        return {
            "type": "wizard",
            "model": "RentalPickupWizard",
            "title": t("Pick Up Items"),
            "ctx": {"active_id": self.id, "default_order": self.id},
        }

    async def _check_pickup_allowed(self):
        if self.state not in ("Confirmed", "Picked Up"):
            raise UserError("Only confirmed rentals can be picked up.")
        if not await self._remaining_to_pick_up():
            raise UserError(t("Everything on this rental has been picked up."))
        if (self.deposit_total) > 0 and self.deposit_status == "Not Collected":
            if await self._config_bool("rental_require_deposit"):
                raise UserError(
                    "Collect the security deposit before handing over the goods "
                    "(required by Rental settings)."
                )

    async def _remaining_to_pick_up(self):
        """{line id: units booked but not handed over yet}."""
        await self.fetch_related("lines")
        return {
            line.id: line.quantity - line.qty_picked_up
            for line in self.lines or []
            if line.display_type == "Product" and line.product_variant_id
            and line.quantity - line.qty_picked_up > 1e-9
        }

    async def _pick_up(self, quantities):
        """Hand over ``quantities`` ({line id: units}), or everything still to collect when
        None."""
        remaining = await self._remaining_to_pick_up()
        if quantities is None:
            quantities = remaining
        for line_id, qty in quantities.items():
            if qty < 0 or qty > remaining.get(line_id, 0.0) + 1e-9:
                raise UserError(t("A line can't go out more units than are left to collect on it."))
        quantities = {line_id: qty for line_id, qty in quantities.items() if qty > 1e-9}
        if not quantities:
            raise UserError(t("Enter a quantity to pick up on at least one line."))
        handover = await self._prepare_pickup(quantities)
        if handover:
            return handover
        await self._complete_pickup(quantities)

    async def _prepare_pickup(self, quantities):
        """Seam run once pickup is allowed, before anything changes. Returns an action when
        the handover has to be finished somewhere else first — the rental_inventory bridge
        opens a stock transfer here for goods tracked by serial or lot number, so the
        warehouse names the units going out, and validating it completes their pickup.
        ``None`` (the base) completes the pickup at once. ``quantities`` is {line id: units}
        this pickup hands over."""
        return None

    async def _complete_pickup(self, quantities, at=None):
        """``quantities`` ({line id: units}) are with the customer: record them on the line's
        ledger, stamp the first pickup, flip the holds to Picked Up, and let the bridges move
        what they track."""
        RentalReservation = get_model("RentalReservation")
        RentalMovement = get_model("RentalMovement")
        at = at or utc_now()
        picked = {line_id: qty for line_id, qty in (quantities or {}).items() if qty > 1e-9}
        for line_id, qty in picked.items():
            await RentalMovement.create(
                rental_line=line_id, kind="Pickup", quantity=qty, moved_at=at,
            )
        if self.state == "Confirmed":
            await self.update(state="Picked Up", picked_up_at=at)
        holds = await RentalReservation.filter(rental_order=self.id, state="Reserved").all()
        if holds:
            await RentalReservation.update(holds, state="Picked Up")
        await self._on_picked_up(picked)
        await self._refresh_billing()

    async def action_return(self):
        """Open the return wizard to record returned quantities and any damage."""
        if self.state != "Picked Up":
            raise UserError("Only picked-up rentals can be returned.")
        return {
            "type": "wizard",
            "model": "RentalReturnWizard",
            "title": "Return Items",
            "ctx": {"active_id": self.id, "default_order": self.id},
        }

    async def action_set_return_date(self):
        """Record when an open-ended rental is due back — the customer has given notice — or
        clear it again if the hire runs on."""
        if not self.is_open_ended or self.state not in ("Confirmed", "Picked Up"):
            raise UserError(t("Only an open-ended rental that is running takes a return date."))
        return {
            "type": "wizard",
            "model": "RentalReturnDateWizard",
            "title": t("Set Return Date"),
            "ctx": {"active_id": self.id, "default_order": self.id},
        }

    async def _set_return_date(self, rental_end):
        """Write the return date an open-ended rental's customer gave (or None) and carry the
        holds onto it. The window is frozen once the goods are out; moving its end is this
        action's to do, so it writes on the system's authority."""
        if rental_end and self.rental_start and rental_end <= self.rental_start:
            raise UserError(t("The return date has to be after the rental start."))
        with elevate():
            await self.update(rental_end=rental_end)
        await self._refresh_billing()

    async def _complete_return(self, returned_now=None, lost_now=None, release_remaining=False, at=None):
        """Record what came back — ``returned_now`` {line id: units}, or every unit still out
        when None — and what will not (``lost_now``), on each line's ledger. The units stop
        holding stock from that moment, and once nothing is out and nothing is left to
        collect (or ``release_remaining`` gives up what was never collected), the order is
        Returned. Hands the bridges exactly this return's quantities, so a series of partial
        returns never restocks twice."""
        RentalReservation = get_model("RentalReservation")
        RentalMovement = get_model("RentalMovement")
        at = at or utc_now()
        lost_now = {line_id: qty for line_id, qty in (lost_now or {}).items() if qty > 1e-9}
        await self.fetch_related("lines")
        lines = {line.id: line for line in self.lines or [] if line.display_type == "Product"}
        if returned_now is None:
            returned_now = {
                line_id: line.qty_out - lost_now.get(line_id, 0.0)
                for line_id, line in lines.items()
                if line.qty_out - lost_now.get(line_id, 0.0) > 1e-9
            }
        returned_now = {line_id: qty for line_id, qty in returned_now.items() if qty > 1e-9}
        came_back = dict(returned_now)
        for line_id, qty in lost_now.items():
            came_back[line_id] = came_back.get(line_id, 0.0) + qty
        for line_id, qty in came_back.items():
            line = lines.get(line_id)
            if not line or qty > line.qty_out + 1e-9:
                raise UserError(t("A line can't take back more units than the customer has."))
        for line_id, qty in returned_now.items():
            await RentalMovement.create(
                rental_line=line_id, kind="Return", quantity=qty, moved_at=at,
                condition=lines[line_id].return_condition or "Good",
            )
        for line_id, qty in lost_now.items():
            await RentalMovement.create(
                rental_line=line_id, kind="Loss", quantity=qty, moved_at=at, condition="Lost",
            )
        if came_back:
            await self._settle_late_fee_on_return(came_back, as_of=at)
            await RentalReservation.release_returned(self, came_back, at)
        await self.fetch_related("lines")
        fully_back = all(
            line.qty_out <= 1e-9 and (release_remaining or line.qty_picked_up >= line.quantity - 1e-9)
            for line in (self.lines or [])
            if line.display_type == "Product" and line.product_variant_id
        )
        if fully_back:
            # What is still held is only what was never collected (released here) — every unit
            # that went out was freed as it came back. Each hold ends now.
            for hold in await RentalReservation.filter(
                rental_order=self.id, state__in=["Reserved", "Picked Up"]
            ).all():
                await hold.update(state="Returned", date_to=max(at, hold.date_from))
            await self.update(state="Returned", returned_at=at)
        if returned_now:
            await self._on_returned(returned_now)
        if lost_now:
            await self._on_lost(lost_now)
        await self._refresh_billing()

    async def _swap_units(self, line, quantity, condition="Good", damage_charge=0.0, note=None,
                          at=None):
        """Exchange ``quantity`` units of ``line`` the customer has for others of the same
        item: the faulty ones come back and replacements go out at the same moment, both on
        the line's ledger and marked as a swap. The customer holds as many units as before, so
        the hold and the billing carry on untouched; a damage charge for the unit that came
        back is added to the line. Bridges move what they track (``_on_swapped``) — the
        serial that came back, the one that went out, a maintenance request."""
        RentalMovement = get_model("RentalMovement")
        if self.state != "Picked Up":
            raise UserError(t("Only units the customer has can be swapped."))
        if quantity <= 0 or quantity > line.qty_out + 1e-9:
            raise UserError(t("A swap exchanges units the customer has — at most {qty:g} on this line.",
                              qty=line.qty_out))
        at = at or utc_now()
        await RentalMovement.create(
            rental_line=line.id, kind="Return", quantity=quantity, moved_at=at, swap=True,
            condition=condition, note=note,
        )
        await RentalMovement.create(
            rental_line=line.id, kind="Pickup", quantity=quantity, moved_at=at, swap=True, note=note,
        )
        if damage_charge:
            await line.update(
                damage_charge=line.damage_charge + damage_charge,
                return_condition=worst_condition(line.return_condition, condition),
            )
        await self._on_swapped(line, quantity, condition)
        await self._refresh_billing()

    async def _on_swapped(self, line, quantity, condition):
        """Seam run after a swap was recorded on ``line``. The units involved — which serial
        came back, which went out, whether the faulty one goes to maintenance — are the
        bridges' to name, in the context (``rental_swap``)."""
        return

    async def action_create_invoice(self):
        if self.state not in ("Confirmed", "Picked Up", "Returned"):
            raise UserError("Only confirmed rentals can be invoiced.")
        if self.invoice_status == "Fully Invoiced":
            raise UserError("This rental is already fully invoiced.")
        return {
            "type": "wizard",
            "model": "RentalInvoiceWizard",
            "title": "Create Invoice",
            "ctx": {"active_id": self.id, "default_order": self.id},
        }

    async def action_collect_deposit(self):
        """Charge the security deposit to a deposit-liability invoice (held, not
        earned). Idempotent — refuses if a deposit is already collected."""
        if self.state not in ("Confirmed", "Picked Up"):
            raise UserError("Collect the deposit once the rental is confirmed.")
        if not (self.deposit_total) > 0:
            raise UserError("This rental has no security deposit.")
        if self.deposit_status != "Not Collected":
            raise UserError("A deposit has already been collected for this rental.")
        RentalDeposit = get_model("RentalDeposit")
        with elevate():
            invoice = await self._build_deposit_invoice(self.deposit_total)
            await RentalDeposit.create(
                rental_order=self.id, invoice=invoice.id, amount=self.deposit_total, state="Held"
            )
        await self.update(deposit_status="Held")
        return await open_created("FinancialDocument", invoice.id,
                                  t("Deposit invoice created for {order}.", order=self.name))

    async def action_refund_deposit(self):
        """Give the security deposit back once the goods are back (or the rental was cancelled):
        a credit note for every deposit still held, posted to the same liability account it was
        collected on, so the liability clears and the customer is owed the money.

        The whole deposit is refunded. Damage, loss and late fees are billed on the rental's own
        invoice as income, so the credit note and that invoice meet on the customer's account —
        reconciling one against the other is what pays the charges out of the deposit, and what is
        left is paid back. Withholding the charges from the refund instead would collect them twice.

        A deposit whose invoice was never posted held no money. A DRAFT is refused, never voided
        here: the customer may well have paid it at the counter with nobody having posted it yet,
        and deleting it would lose the only record of that. One whose invoice was deleted or
        cancelled is dropped, which returns the rental to Not Collected.

        The deposit and its invoice are the books', which a rental agent cannot read — so they
        are read and written on the system's authority, as Collect Deposit writes them; the
        authorization is pressing the button on this rental. (Read under the agent's own rights,
        the invoice relation came back unloaded and the button failed for every rental role.)"""
        if self.state not in ("Returned", "Done", "Cancelled"):
            raise UserError(t("Refund the deposit once the goods are back, or the rental is cancelled."))
        RentalDeposit = get_model("RentalDeposit")
        with elevate():
            held = await RentalDeposit.filter(rental_order=self.id, state="Held").prefetch_related("invoice").all()
            if not held:
                raise UserError(t("This rental has no deposit held to refund."))
            drafts = [dep.invoice.number or dep.invoice.reference or "" for dep in held
                      if dep.invoice and dep.invoice.state == "Draft"]
            if drafts:
                raise UserError(t(
                    "The deposit invoice {invoice} is still a draft, so no deposit has been "
                    "charged yet. Post it (and record the payment) before refunding the deposit, "
                    "or delete it if the deposit was never taken.",
                    invoice=summarize_list([d for d in drafts if d])))
            posted = [dep for dep in held if dep.invoice and dep.invoice.state == "Posted"]
            posted_ids = {dep.id for dep in posted}
            void = [dep for dep in held if dep.id not in posted_ids]
            if void:
                await RentalDeposit.delete(void)
            if not posted:
                await self.update(deposit_status="Not Collected")
                return {"type": "notify", "color": "orange", "message": t(
                    "The deposit invoice was deleted or cancelled, so no deposit was held. "
                    "Nothing was refunded.")}
            amount = sum(dep.amount for dep in posted)
            credit = await self._build_deposit_refund(amount, [dep.invoice for dep in posted])
            for dep in posted:
                await dep.update(refund=credit.id, refunded_amount=dep.amount, state="Refunded")
            await self.update(deposit_status="Refunded")
        return await open_created("FinancialDocument", credit.id,
                                  t("Deposit refund created for {order}.", order=self.name))

    async def action_mark_done(self):
        if self.state not in ("Returned", "Confirmed", "Picked Up"):
            raise UserError("Rental cannot be completed from its current state.")
        if self.invoice_status != "Fully Invoiced":
            raise UserError("Invoice the rental before completing it.")
        if self.state == "Picked Up":
            raise UserError("Record the return before completing the rental.")
        await self.update(state="Done")

    async def action_cancel(self):
        if self.state in ("Done", "Returned"):
            raise UserError("A returned or completed rental cannot be cancelled.")
        await self._check_cancellable()
        RentalReservation = get_model("RentalReservation")
        await RentalReservation.release_for_order(self.id)
        await self.update(state="Cancelled")

    async def _check_cancellable(self):
        await self.fetch_related("lines")
        if any(line.qty_invoiced > 0 for line in (self.lines or [])):
            raise UserError(
                "This rental has invoiced lines and can't be cancelled. Issue a credit note instead."
            )
        if self.state == "Picked Up":
            raise UserError("Goods are still out. Record the return before cancelling.")

    async def action_reset_draft(self):
        if self.state != "Cancelled":
            raise UserError("Only cancelled rentals can be reset to draft.")
        # A deposit already given back belongs to the rental that was cancelled; the reopened one
        # collects its own. One still held stays held — it carries over to the reopened rental.
        if self.deposit_status == "Refunded":
            await self.update(state="Quote", deposit_status="Not Collected")
            return
        await self.update(state="Quote")

    async def action_view_invoices(self):
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        await self.fetch_related("lines")
        line_ids = [l.id for l in self.lines or []]
        invoice_ids = set()
        if line_ids:
            inv_lines = (
                await FinancialDocumentLine.filter(rental_lines__id__in=line_ids)
                .prefetch_related("financial_document")
                .all()
            )
            invoice_ids = {il.financial_document.id for il in inv_lines if il.financial_document}
        invoice_ids |= await self._deposit_document_ids()
        invoice_ids = list(invoice_ids)
        if not invoice_ids:
            raise UserError("No invoices found for this rental.")
        if len(invoice_ids) == 1:
            return await get_action(model="FinancialDocument", record_id=invoice_ids[0])
        return await get_action(
            identifier="financial_document_customer_invoice_action",
            global_filter=f"Q(id__in={invoice_ids})",
            # These ids ARE the answer — see SaleOrder.action_view_invoices.
            replace_filter=True,
        )

    # =========================================================================
    # CRON — late-fee accrual
    # =========================================================================

    async def cron_accrue_late_fees(cls):
        """Daily: recompute accrued late fees on every overdue, out-on-rent order.

        Recomputes the absolute accrued amount from scratch each run (rather than
        incrementing), so a missed or double run can never drift the figure. Never
        lowers what has already been invoiced."""
        now = utc_now()
        # A rental billed by the period pays for every day it is out, overdue or not — a late
        # fee on top would charge those days twice.
        overdue = await cls.filter(
            Q(state="Picked Up") & Q(rental_end__lt=now) & Q(is_periodic=False)
        ).all()
        for order in overdue:
            try:
                async with savepoint():
                    accrued = await order._accrued_late_fee(now)
                    floor = order.late_fee_invoiced
                    await order.update(late_fee_amount=max(accrued, floor), is_overdue=True)
            except Exception:
                logger.exception("Late-fee accrual failed for rental %s", order.name)

    async def _accrued_late_fee(self, as_of=None):
        """Total late fee owed for the whole order as of `as_of` (default now): what returned
        units already banked, plus every unit still out for each day it is overdue."""
        as_of = as_of or utc_now()
        await self.fetch_related("lines", "currency")
        out = {line.id: line.qty_out for line in self.lines or []}
        total = self.late_fee_returned + await self._late_fee_for(out, as_of)
        rounding = self.currency.rounding if self.currency else 0.01
        return round_float(total, rounding=rounding)

    async def _late_fee_for(self, quantities, as_of):
        """The late fee `quantities` ({line id: units}) owe for being out until `as_of`. None on
        a rental billed by the period: its periods charge the overdue days already."""
        if self.is_periodic or not (self.rental_end and self.rental_end < as_of):
            return 0.0
        import math

        overdue_days = math.ceil((as_of - self.rental_end).total_seconds() / 86400.0)
        if overdue_days <= 0:
            return 0.0
        percent = await self._config_number("rental_late_fee_percent", 100.0)
        await self.fetch_related("lines")
        total = 0.0
        for line in self.lines or []:
            qty = quantities.get(line.id) or 0.0
            if line.display_type != "Product" or not line.product_variant or qty <= 0:
                continue
            await line.fetch_related("product_variant", "product_variant__product")
            product = line.product_variant.product
            if not product:
                continue
            daily = product.rental_late_fee
            if daily <= 0:
                daily = (await product.rental_daily_rate()) * (percent / 100.0)
            total += qty * daily * overdue_days
        return total

    async def _settle_late_fee_on_return(self, came_back, as_of=None):
        """Units just returned or written off stop accruing: bank what they owe up to now, and
        bring the order's late fee up to date. Never lowers what has already been invoiced."""
        as_of = as_of or utc_now()
        banked = await self._late_fee_for(came_back, as_of)
        if banked:
            await self.update(late_fee_returned=self.late_fee_returned + banked)
        accrued = await self._accrued_late_fee(as_of)
        if accrued or self.late_fee_amount:
            await self.update(late_fee_amount=max(accrued, self.late_fee_invoiced))

    async def _config_number(self, name, default):
        Configuration = get_model("Configuration")
        val = await Configuration.get_config(name, self.company_id if self.company_id else None)
        try:
            return float(val) if val is not None else default
        except (TypeError, ValueError):
            return default

    # =========================================================================
    # INVOICE / DEPOSIT BUILDERS (shared by wizard + deposit action)
    # =========================================================================

    async def _sale_journal(self):
        Journal = get_model("Journal")
        journal = await Journal.resolve_default(self.company_id, "Sale")
        if not journal:
            raise UserError("No sales journal configured for this company.")
        return journal

    async def _build_deposit_invoice(self, amount):
        """A Customer Invoice for the deposit, posted to the deposit LIABILITY
        account so it never shows as earned revenue."""
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        await self.fetch_related("contact", "company", "currency", "invoice_address", "user", "tax_rule")
        journal = await self._sale_journal()
        invoice_date = await company_today(self.company_id)
        account = await self._deposit_account()
        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.contact,
            invoice_address=self.invoice_address,
            company=self.company,
            currency=self.currency,
            journal=journal,
            date=invoice_date,
            payment_terms=self.payment_terms,
            tax_rule=self.tax_rule,
            reference=f"{self.name} — Security Deposit",
            user=self.user,
        )
        await FinancialDocumentLine.create(
            financial_document=invoice,
            description=f"Security deposit — {self.name}",
            quantity=1,
            unit_price=amount,
            account=account,
        )
        return invoice

    async def _build_deposit_refund(self, amount, invoices):
        """The credit note giving a held deposit back: the reverse of `_build_deposit_invoice`,
        on the account the deposit was collected on (not today's setting, which may have changed
        since), naming the deposit invoice it reverses."""
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        collected_on = await FinancialDocumentLine.filter(
            Q(financial_document__in=[inv.id for inv in invoices]) & Q(account__isnull=False)
        ).prefetch_related("account").first()
        account = collected_on.account if collected_on else await self._deposit_account()
        await self.fetch_related("contact", "company", "currency", "invoice_address", "user", "tax_rule")
        credit = await FinancialDocument.create(
            type="Credit Note",
            contact=self.contact,
            invoice_address=self.invoice_address,
            company=self.company,
            currency=self.currency,
            journal=await self._sale_journal(),
            date=await company_today(self.company_id),
            payment_terms=self.payment_terms,
            tax_rule=self.tax_rule,
            reference=f"{self.name} — Security Deposit Refund",
            # The deposit invoice(s) it gives back, and why — what a credit note must state
            # where the country requires it (InvoiceRegime).
            source_document=FinancialDocument.cited_invoices([inv.number for inv in invoices]) or None,
            credit_reason=t("Security deposit returned ({reference})", reference=self.name),
            user=self.user,
        )
        await FinancialDocumentLine.create(
            financial_document=credit,
            description=f"Security deposit refund — {self.name}",
            quantity=1,
            unit_price=amount,
            account=account,
        )
        return credit

    async def _deposit_account(self):
        """The current-liability account that holds customer security deposits. Uses the
        configured Security Deposit Account if set, else falls back to the
        `customer_down_payments` role — both hold customer money as a current liability, so
        deposits post correctly out of the box. A company that wants deposits kept separate
        from down payments pins a dedicated account in Rental settings (the override)."""
        Account = get_model("Account")
        Configuration = get_model("Configuration")
        account_id = await Configuration.get_config("rental_deposit_account", self.company.id)
        if account_id:
            account = await Account.filter(id=account_id).first()
            if account:
                return account
        return await Account.resolve_role(
            "customer_down_payments", company_id=self.company.id
        )
