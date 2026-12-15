# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from datetime import datetime, timedelta, timezone

from dateutil.relativedelta import relativedelta

import math

from fullfinity.engine.base import *
from fullfinity.engine.utils import money_is_zero, round_float, round_money
from fullfinity.engine.template_compiler import currency_display_dict, format_monetary, format_number
from fullfinity.engine.locale_format import format_date, reader_locale_tag
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.context import env_ctx
from fullfinity.engine.logging import setup_logger

from .recurring_plan import DAYS_PER_MONTH, _UNIT_DAYS

# What `_proration_line` adds to a change beside the document line's own values: where it came
# from and what it bills or gives back. Never written to the line.
_PRORATION_KEYS = frozenset({"source", "gives_back", "bills", "replaces", "doc_line"})


def _job_key(subscription_id):
    """Every background job about one subscription — billing, charging, dunning, closing,
    removing a line — shares this key, so they never run at once for it and run in order."""
    return f"subscription:{subscription_id}"

logger = setup_logger()


# Days before a card-less trial ends that it is reminded to add a card, in order.
_CARD_REMINDER_DAYS = (7, 2)
# A trial WITH a card is charged automatically when it ends; the customer hears this many days
# before, once, with the amount and the card, while there is still time to cancel.
_CHARGE_REMINDER_DAYS = 3
# How long before a subscription churned for non-payment closes its customer is warned.
_CLOSE_NOTICE_DAYS = 7


def _reason(exc):
    """An exception as a short line for a note: its message, else its kind."""
    return (str(exc) or t("an unexpected error"))[:300]


class Subscription(Model):
    """A customer's recurring commercial agreement.

    Owns the full lifecycle (draft → trial → active → paused → churned/closed),
    generates its own invoices, auto-charges a saved payment method, runs
    dunning on failure, prorates mid-cycle changes, and records MRR movements
    for reporting. It does not reuse the invoicing module's recurring-entry
    tool — cancellation, plan changes, trials and dunning are first-class here.
    """

    _verbose_name = "Subscription"
    # Unique within the COMPANY, matching how it is numbered: each company
    # counts its own, so two may hold the same reference.
    _unique_together = [("company", "code")]
    # Numbered from the documents that exist, not a stored counter — see
    # `_numbering`. Scope and period are stated rather than assumed.
    _numbering = {
        "code": {
            "when": "create",
            "sequence": "subscription_seq",
            "date": None,
        },
    }
    _name_field = "code"
    _track = True
    _collaborate = True
    _order_by = ["id DESC"]

    # Once a subscription has ended, its lines/pricing/config are historical —
    # locking them keeps MRR and the movement log honest. Draft/Trial/Active/
    # Paused stay editable (editing while Active is the upgrade flow → Apply
    # Changes prorates). Computed fields are auto-excluded; the exclusions below
    # are the fields the churn/close transitions and post-churn reclassification
    # still write. Crons and the portal run elevated, which bypasses this.
    _controlled_edits = [{
        "rows": False,
        "condition": "Q(state__in=['Cancelled', 'Closed'])",
        "exclusions": ["state", "churn_date", "next_invoice_date", "close_reason"],
    }]

    # Unique: this is the document's identity. Nothing refused a second row carrying
    # the same number, so a concurrency bug in the generator went unnoticed until two
    # orders turned up as SO-2026-00022. The number is assigned in create(), so the
    # "Draft" placeholder is never what lands in the column.
    code = Char(max_length=64, description="Reference", index=True)
    name = Char(max_length=255, description="Description")

    contact = ManyToOne(
        "Contact",
        related_name="subscriptions",
        required=True,
        description="Customer",
        on_delete="RESTRICT",
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
        searchable=True,
    )
    company = ManyToOne(
        "Company",
        related_name="subscriptions",
        required=True,
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
    )
    currency = ManyToOne(
        "Currency",
        related_name="subscriptions",
        description="Currency",
        default=lambda self: self._default_currency(),
        on_delete="RESTRICT",
    )
    user = ManyToOne(
        "User",
        related_name="subscriptions",
        description="Salesperson",
        on_delete="SET NULL",
        filter="Q(groups__identifier='core_internal')",
    )
    recurring_plan = ManyToOne(
        "RecurringPlan",
        related_name="subscriptions",
        required=True,
        description="Plan",
        on_delete="RESTRICT",
    )

    # Cadence is the plan's, copied onto the subscription (an editable compute, so on every
    # way one is raised) so a single subscription can be tuned without editing the shared
    # plan. Choosing another plan brings its cadence.
    # Required, so it is worked out before the row is written: lines created in the same
    # call read the period to state their MRR.
    interval_count = Integer(
        description="Every",
        required=True,
        calculate="compute_from_plan",
        store=True,
        readonly=False,
    )
    interval_unit = Selection(
        choices=["Day", "Week", "Month", "Year"],
        description="Interval",
        required=True,
        calculate="compute_from_plan",
        store=True,
        readonly=False,
    )

    # A plan change chosen to happen when the current period ends (`action_change_plan` with
    # timing "At Period End"): applied by the billing of the next period (`_apply_scheduled_plan`).
    scheduled_plan = ManyToOne(
        "RecurringPlan",
        related_name="scheduled_subscriptions",
        description="Changes To",
        on_delete="SET NULL",
        clone=False,
        hint="The plan this subscription moves to when the current period ends.",
    )
    scheduled_quantity = Float(
        nullable=True,
        clone=False,
        description="Quantity After Change",
        hint="The quantity of its per-unit lines on the scheduled plan; blank keeps the current one.",
    )
    scheduled_plan_date = Date(
        description="Changes On",
        calculate="compute_scheduled_plan_date",
        store=False,
    )

    journal = ManyToOne(
        "Journal",
        related_name="subscriptions",
        description="Billing Journal",
        on_delete="RESTRICT",
        filter="Q(type='Sale')",
    )
    # The customer's terms (else the company default) and tax rule — derived wherever a
    # subscription is made, kept when someone chooses otherwise, and carried onto every
    # invoice it raises. Lines charge their taxes through the rule (TaxRule.line_taxes):
    # without one, a zero-rated or reverse-charge customer was billed ordinary VAT each
    # period.
    payment_terms = ManyToOne(
        "PaymentTerm",
        related_name="subscriptions",
        description="Payment Terms",
        on_delete="SET NULL",
        calculate="compute_payment_terms",
        store=True,
        readonly=False,
    )
    tax_rule = ManyToOne(
        "TaxRule",
        related_name="subscriptions",
        description="Tax Rule",
        on_delete="SET NULL",
        calculate="compute_tax_rule",
        store=True,
        readonly=False,
    )
    payment_token = ManyToOne(
        "PaymentToken",
        related_name="subscriptions",
        description="Payment Method",
        hint="Saved card or bank account charged automatically each period",
        on_delete="SET NULL",
        # A saved card belongs to exactly one customer (PaymentToken.contact is required)
        # and this one is charged automatically every period — never offer another's.
        filter="Q(contact=contact)",
    )

    # A first period paid for by a card HOLD rather than a charge: the customer authorised the
    # amount at signup, and it is taken only once what they bought has started (a server is up,
    # an account is live). Until then the first invoice waits in draft — no revenue, no tax, no
    # receivable for something not yet delivered — and nothing renews. See start_first_period /
    # withdraw_first_period.
    payment_hold = ManyToOne(
        "PaymentTransaction",
        related_name="held_for_subscriptions",
        description="Payment Hold",
        hint="The amount held on the customer's card at signup. It pays the first invoice when "
        "the service starts, and is released if it never does.",
        on_delete="SET NULL",
        readonly=True,
        clone=False,
    )
    pending_start_invoice = ManyToOne(
        "FinancialDocument",
        related_name="pending_start_subscriptions",
        description="Invoice Awaiting Start",
        hint="The first period's invoice, kept in draft until the service starts: posted and "
        "paid then, or removed if the service never starts.",
        on_delete="SET NULL",
        readonly=True,
        clone=False,
    )

    # === Lifecycle vs. billing health — two orthogonal states ===
    state = Selection(
        choices=["Draft", "Trial", "Active", "Paused", "Cancelled", "Closed"],
        default="Draft",
        description="Status",
    )
    # Everything below marked `clone=False` is what RUNNING the subscription produced —
    # its billing standing, the period it is in, what was invoiced and sent, its dunning.
    # A duplicate is a new draft agreement: it keeps the terms and lines, and takes all of
    # this afresh when it is confirmed (`action_confirm` derives the periods from the start
    # date, which is also left for confirmation to set).
    billing_status = Selection(
        choices=["Current", "Past Due", "Suspended"],
        default="Current",
        clone=False,
        description="Billing Status",
        hint="Current = paid up; Past Due = a charge failed and is being retried; Suspended = retries exhausted",
    )

    # === Dates ===
    start_date = Date(description="Start Date", clone=False)
    # Blank — not 0 — means "the plan's": 0 is a real answer (no trial), so the override has to be
    # able to say it as well as be absent.
    trial_days = Integer(
        nullable=True,
        description="Trial Days",
        hint="A trial length agreed for this subscription, such as one granted by an invitation. "
             "Leave blank to use the plan's.",
    )
    trial_end_date = Date(description="Trial End", clone=False)
    # How many "add a card before your trial ends" reminders a card-less trial has been sent, so the
    # daily run sends each one once. See cron_remind_cardless_trials.
    card_reminders_sent = Integer(default=0, description="Card Reminders Sent", readonly=True, clone=False)
    # Whether a trial with a card has been told, before it ends, when its card will be charged and
    # how much. Separate from `card_reminders_sent`: a card added after a card-less reminder must
    # still be warned before the charge. See cron_remind_trials_before_charge.
    charge_reminder_sent = Boolean(default=False, description="Charge Reminder Sent", readonly=True, clone=False)
    # Set by Pause while a billed period is still running: the renewal at its end pauses the
    # subscription instead of billing the next one (see action_pause).
    pause_at_period_end = Boolean(default=False, description="Pausing at Period End", clone=False)
    # When a paused subscription starts again on its own (a customer's pause is always for a
    # chosen number of periods; staff may set one or leave it open). Cleared on resume.
    resume_date = Date(description="Resumes On", clone=False,
                       hint="The day a paused subscription starts billing again on its own")
    # Whether the customer may pause it themselves: its plan allows it and it is running.
    customer_may_pause = Boolean(calculate="calc_customer_may_pause", store=False,
                                 description="Customer May Pause")
    current_period_start = Date(description="Current Period Start", clone=False)
    current_period_end = Date(description="Current Period End", clone=False)
    next_invoice_date = Date(description="Next Invoice", index=True, clone=False)
    last_invoice_date = Date(description="Last Invoice", clone=False)
    end_date = Date(description="End Date", hint="Fixed-term end; blank for open-ended")
    churn_date = Date(description="Cancelled On", clone=False)
    # Whether a subscription churned for non-payment has been told when it will close, so the daily
    # run tells it once. See cron_close_churned.
    close_notice_sent = Boolean(default=False, description="Closing Notice Sent", readonly=True, clone=False)

    # === Config overrides (the plan's, unless set here) ===
    auto_post = Boolean(
        description="Auto-Post Invoices",
        calculate="compute_from_plan",
        store=True,
        readonly=False,
    )
    auto_charge = Boolean(
        description="Auto-Charge",
        calculate="compute_from_plan",
        store=True,
        readonly=False,
    )
    close_reason = ManyToOne(
        "SubscriptionCloseReason",
        related_name="subscriptions",
        description="Close Reason",
        on_delete="SET NULL",
        clone=False,
    )

    # === Dunning ===
    dunning_attempts = Integer(default=0, description="Dunning Attempts", clone=False)
    last_dunning_date = Datetime(description="Last Dunning Attempt", clone=False)

    # Recurring net currently paid-for through current_period_end. Comparing the
    # live recurring net against this figure is how mid-cycle upgrades/downgrades
    # are detected and prorated.
    billed_recurring_net = Monetary(
        default=0.0,
        description="Billed Base",
        currency_field="currency",
        clone=False,
    )

    lines = OneToMany("SubscriptionLine", related_name="subscription", clone=True)
    invoices = OneToMany("FinancialDocument", related_name="subscription")

    # === Computed ===
    recurring_total = Monetary(
        description="Recurring Total",
        calculate="compute_totals",
        store=True,
        currency_field="currency",
        hint="Net recurring amount billed each period",
    )
    next_invoice_amount = Monetary(
        description="Next Invoice Amount",
        calculate="compute_totals",
        store=True,
        currency_field="currency",
    )
    mrr = Monetary(
        description="MRR",
        calculate="compute_mrr",
        store=True,
        currency_field="currency",
        hint="Monthly Recurring Revenue (normalized across cadences)",
    )
    arr = Monetary(
        description="ARR",
        calculate="compute_mrr",
        store=True,
        currency_field="currency",
        hint="Annual Recurring Revenue = MRR × 12",
    )
    invoices_count = Integer(
        aggregate=Count("invoices"),
        store=False,
        description="Invoices",
    )
    # Whether the customer may change plan themselves: their plan lists plans to switch to
    # (`RecurringPlan.switch_plans`) and one of them can be offered (`customer_plan_choices`).
    # What the portal's Change Plan button is drawn for.
    customer_may_change_plan = Boolean(
        calculate="compute_customer_may_change_plan",
        store=False,
        description="Customer May Change Plan",
    )
    # What the subscription costs each period, said the way a customer reads a price:
    # "$100.00 every month". `recurring_total` is that figure whatever the state — unlike MRR,
    # which is revenue (0 during a trial or a pause, and normalised to a month).
    billing_period_label = Char(
        calculate="compute_price_per_period",
        store=False,
        description="Billing Period",
    )
    price_per_period = Monetary(
        calculate="compute_price_per_period",
        store=False,
        currency_field="currency",
        suffix_field="billing_period_label",
        description="Price",
        hint="What the subscription costs each billing period, whatever its state",
    )

    # ------------------------------------------------------------------ defaults
    async def _default_currency(self):
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    # ------------------------------------------------------------------ cadence
    def _period_days(self) -> float:
        return max(1, self.interval_count) * _UNIT_DAYS[self.interval_unit]

    def _relativedelta(self):
        n = max(1, self.interval_count)
        unit = self.interval_unit
        if unit == "Day":
            return relativedelta(days=n)
        if unit == "Week":
            return relativedelta(weeks=n)
        if unit == "Month":
            return relativedelta(months=n)
        return relativedelta(years=n)

    # ------------------------------------------------------------------ create
    async def create(cls, records):
        Sequence = get_model("Sequence")
        Company = get_model("Company")

        def _id_of(value):
            # A normalized FK val may already be a model instance or a raw id.
            return value.id if isinstance(value, Model) else value

        # Records that pick a plan but bring no lines of their own get the plan's
        # lines snapshotted in after creation (instantiate-from-plan).
        snapshot_idx = []
        for i, vals in enumerate(records):
            # Numbered by the engine from `_numbering`.
            # Resolve default currency from the company when not supplied.
            if not vals.get("currency"):
                company_id = _id_of(vals.get("company"))
                if company_id:
                    company = await Company.filter(id=company_id).prefetch_related("currency").first()
                    if company and company.currency:
                        vals["currency"] = company.currency.id
            # (Cadence and billing settings follow the plan through compute_from_plan.)
            if _id_of(vals.get("recurring_plan")) and not vals.get("lines"):
                snapshot_idx.append(i)

        result = await super().create(records)

        for i in snapshot_idx:
            inst = result[i]
            await inst.fetch_related("recurring_plan")
            if inst.recurring_plan:
                await inst._snapshot_lines_from_plan(inst.recurring_plan)
        return result

    @Model.calculate("recurring_plan")
    async def compute_from_plan(self):
        """The plan's cadence and billing settings. With no plan yet, a monthly subscription
        that posts and charges on its own."""
        await self.fetch_related("recurring_plan")
        for record in self:
            plan = record.recurring_plan
            record.interval_count = plan.interval_count if plan else 1
            record.interval_unit = plan.interval_unit if plan else "Month"
            record.auto_post = plan.auto_post if plan else True
            record.auto_charge = plan.auto_charge if plan else True

    @Model.calculate("scheduled_plan", "state", "trial_end_date", "current_period_end",
                     "next_invoice_date")
    async def compute_scheduled_plan_date(self):
        """When the scheduled plan takes over: the end of the trial, else of the current period."""
        for record in self:
            if not record.scheduled_plan_id:
                record.scheduled_plan_date = None
            elif record.state == "Trial":
                record.scheduled_plan_date = record.trial_end_date
            else:
                record.scheduled_plan_date = record.current_period_end or record.next_invoice_date

    @Model.ui_effect("recurring_plan")
    async def onchange_plan(self):
        await self.fetch_related("recurring_plan")
        if not self.recurring_plan:
            return
        plan = self.recurring_plan
        # (Its cadence and billing settings follow through compute_from_plan.)
        # While still a draft, picking a plan snapshots its lines into the
        # subscription so you see (and can tweak) what you're subscribing to.
        # Past draft, the plan field is read-only and changes go through the
        # Change Plan action (which prorates) — so we never silently wipe lines.
        if self.state == "Draft":
            self.lines = await self._build_plan_line_commands(plan)

    async def _build_plan_line_commands(self, plan):
        """O2M commands to (re)seed this subscription's lines from a plan's
        lines — delete the current ones, create a copy of each plan line."""
        await plan.fetch_related("lines")
        await self.fetch_related("lines")
        # Replace only the lines that were seeded FROM a plan (source_plan set). Independent add-on
        # lines and per-server lines (blank source_plan) are preserved, so switching the tier of a
        # consolidated subscription never wipes — nor tears down — its other servers/add-ons.
        cmds = [["delete", line.id] for line in (self.lines or []) if line.id and line.source_plan_id]
        # The plan's taxes are the ones its author chose; this customer is charged them
        # through their own rule (TaxRule.applied_taxes), as a line added by hand would be.
        await self.fetch_related("tax_rule")
        for pl in sorted(plan.lines or [], key=lambda l: (l.sequence, l.id)):
            cmds.append(["create", await self._plan_line_vals(pl, plan)])
        return cmds

    async def _plan_line_vals(self, pl, plan):
        """The values of a subscription line copied from plan line `pl`. The plan's taxes are the
        ones its author chose; this customer is charged them through their own rule
        (TaxRule.applied_taxes), as a line added by hand would be. (Fetch `tax_rule` first.)"""
        await pl.fetch_related("product", "product__product", "account", "uom", "taxes")
        vals = {
            "product": pl.product.id if pl.product else None,
            "description": pl.description,
            "charge_type": pl.charge_type,
            "quantity": pl.quantity,
            "uom": pl.uom.id if pl.uom else None,
            "unit_price": pl.unit_price,
            "discount": pl.discount,
            "account": pl.account.id if pl.account else None,
            "per_unit": pl.per_unit,
            "source_plan": plan.id,
            "sequence": pl.sequence,
        }
        applied = await get_model("TaxRule").applied_taxes(
            pl.taxes, self.tax_rule,
            product=pl.product.product if pl.product else None,
        )
        vals["taxes"] = [["set", [tx.id for tx in applied]]]
        return vals

    async def _snapshot_lines_from_plan(self, plan):
        """Persist a fresh snapshot of the plan's lines onto this subscription."""
        cmds = await self._build_plan_line_commands(plan)
        if cmds:
            await self.update(lines=cmds)

    # ------------------------------------------------------------------ computed
    @Model.calculate("contact", "company")
    async def compute_payment_terms(self):
        """The customer's terms, else the company default (PaymentTerm.for_contact)."""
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

    async def update(cls, records, **vals):
        """Every line follows the subscription's tax rule when it moves. The rule follows
        the customer as an editable compute, so it moves inside this update without being
        one of its vals: compare before and after."""
        rule_before = {r.id: r.tax_rule_id for r in records}
        result = await super().update(records, **vals)
        TaxRule = get_model("TaxRule")
        for record in records:
            if record.tax_rule_id == rule_before.get(record.id):
                continue
            await record.fetch_related("lines", "tax_rule")
            await TaxRule.rederive_line_taxes(
                record.lines or [], "Sale", record.tax_rule,
                variant_of=lambda line: line.product_id,
            )
        return result

    @Model.ui_effect("tax_rule")
    async def on_tax_rule_change(self):
        """Show every line under the new rule before it is saved."""
        await self.fetch_related("lines", "tax_rule")
        TaxRule = get_model("TaxRule")
        for line in self.lines or []:
            if not line.product_id:
                continue
            line.taxes = await TaxRule.line_taxes(line.product_id, "Sale", self.tax_rule)
        # The line amounts and the totals follow the new taxes on their own.

    @Model.calculate("lines", "lines__subtotal", "lines__charge_type", "lines__is_billed", "state")
    async def compute_totals(self):
        for record in self:
            recurring = 0.0
            upcoming = 0.0
            for line in record.lines or []:
                if line.charge_type == "Recurring":
                    recurring += line.subtotal
                    upcoming += line.subtotal
                elif not line.is_billed:
                    upcoming += line.subtotal
            record.recurring_total = recurring
            # An ended subscription bills nothing more. It used to keep the period's amount here,
            # and the portal showed a customer who had just cancelled a "Next Invoice" to come.
            record.next_invoice_amount = 0.0 if record.state in ("Cancelled", "Closed") else upcoming

    @Model.calculate("recurring_plan", "state", "currency")
    async def compute_customer_may_change_plan(self):
        # Elevated: a yes or no about the reader's own subscription, worked out from the plan
        # catalogue they hold no rights on beyond the plans on sale.
        with elevate():
            await self.fetch_related("recurring_plan", "recurring_plan__switch_plans")
        for record in self:
            plan = record.recurring_plan
            record.customer_may_change_plan = bool(
                plan and record._plans_offered_from(plan.switch_plans or []))

    @Model.calculate("recurring_total", "interval_count", "interval_unit")
    async def compute_price_per_period(self):
        for record in self:
            record.price_per_period = record.recurring_total
            record.billing_period_label = record._interval_label(record)

    @Model.calculate("lines", "lines__mrr", "state")
    async def compute_mrr(self):
        for record in self:
            # Committed MRR: only an active subscription counts. Trial and Paused
            # contribute 0 until/again they bill.
            if record.state != "Active":
                record.mrr = 0.0
                record.arr = 0.0
                continue
            total = sum(line.mrr for line in (record.lines or []))
            record.mrr = total
            record.arr = total * 12.0


    # ------------------------------------------------------------------ helpers
    async def _resolve_journal(self):
        if self.journal:
            return self.journal
        # Resolve without forcing setup, and NEVER cross-company: the subscription_journal
        # override → this company's own Sale journal → the shipped company-less one. The
        # old hand-rolled chain ended in `filter(type="Sale").first()` (ANY company), which
        # could book a subscription invoice to a different legal entity's journal.
        return await get_model("Journal").resolve_default(
            self.company.id, "Sale", config_key="subscription_journal"
        )

    async def _log_mrr(self, event_type, mrr_before, mrr_after):
        MrrLog = get_model("SubscriptionMrrLog")
        await MrrLog.create(
            date=await company_today(self.company_id),
            subscription=self.id,
            # FK-id accessors resolve directly on a persisted record — no
            # fetch_related needed — so the movement (esp. the Churn reason set
            # by the cancel wizard) is captured reliably.
            contact=self.contact_id,
            company=self.company_id,
            currency=self.currency_id,
            event_type=event_type,
            mrr_delta=(mrr_after - mrr_before),
            mrr_after=mrr_after,
            close_reason=self.close_reason_id,
        )

    async def _current_recurring_net(self) -> float:
        await self.fetch_related("lines")
        return sum(
            line.subtotal
            for line in (self.lines or [])
            if line.charge_type == "Recurring"
        )

    def _mrr_from_net(self, net: float) -> float:
        return net / self._period_days() * DAYS_PER_MONTH

    async def _resolve_line_account(self, line):
        """Income account for a subscription line's invoice line. Uses the line's
        own account, else the product category's income account, else the company's
        `default_income` role — since bulk-created lines (bridge/demo) skip the form
        onchange that would otherwise set it."""
        if line.account:
            return line.account
        await line.fetch_related("product", "product__product")
        # The one answer to "which account does this product book to"
        # (Account.product_line_accounts) — the category's, else the company's default.
        template = line.product.product if line.product else None
        return (
            await get_model("Account").product_line_accounts([(template, "Sale", self.company_id)])
        )[0]

    async def _resolve_invoice_line_tax_ids(self, sub_line, invoice):
        """Tax ids to apply to the invoice line billed from ``sub_line``.

        Base behaviour: inherit the subscription line's own taxes. This is the
        overridable seam a bridge uses to apply a customer-specific tax treatment
        (e.g. EU reverse-charge, which zero-rates the line) so platform invoices
        carry correct tax without the base module knowing anything about VAT."""
        await sub_line.fetch_related("taxes")
        return [tx.id for tx in (sub_line.taxes or [])]

    # ------------------------------------------------------------------ lifecycle
    async def action_confirm(self):
        """Draft → Trial (if the plan grants a trial) or Active. In Advance,
        non-trial subscriptions bill their first period immediately."""
        for record in self:
            await record.fetch_related("lines", "recurring_plan", "contact", "company", "currency")
            if record.state != "Draft":
                raise UserError(t("Only draft subscriptions can be confirmed."))
            if not record.lines:
                raise UserError(t("Add at least one line before confirming."))
            plan = record.recurring_plan
            trial_days = record.effective_trial_days()
            # A cardless free trial may start without a payment method — the card is collected
            # during the trial and enforced at conversion (an absent/failed collection then duns and
            # the subscription lapses). An immediately-billing subscription still requires a method
            # up front, so the customer isn't quietly signed up to service that can't be charged.
            starting_trial = trial_days > 0
            if record.auto_charge and not record.payment_token and not starting_trial:
                raise UserError(t("Auto-charge is on but no payment method is attached."))

            record.start_date = record.start_date or await company_today(record.company_id)
            record.journal = await record._resolve_journal()

            if starting_trial:
                record.trial_end_date = record.start_date + relativedelta(days=trial_days)
                record.current_period_start = record.start_date
                record.current_period_end = record.trial_end_date
                record.next_invoice_date = record.trial_end_date
                record.state = "Trial"
                await record.save()
            else:
                record.current_period_start = record.start_date
                _, record.current_period_end = plan.next_period(record.start_date)
                record.state = "Active"
                if plan.billing_timing == "In Advance":
                    record.next_invoice_date = record.start_date
                else:
                    record.next_invoice_date = record.current_period_end
                await record._set_end_date_from_term()
                # The first period's baseline. In Advance, billing it records it again; In
                # Arrears nothing is billed until the period ends, and a change before then is
                # prorated against this.
                await record._rebaseline_billing(record._lines_in_force())
                await record.save()
                net = await record._current_recurring_net()
                await record._log_mrr("New", 0.0, record._mrr_from_net(net))
                if plan.billing_timing == "In Advance":
                    if await record._holds_first_payment():
                        await record._bill_first_period_on_hold()
                    else:
                        await record.generate_invoice()

    # ------------------------------------------------------------------ first period on a hold
    async def first_period_amount(self) -> float:
        """What confirming this subscription charges at once, tax included — the amount a hold
        taken at signup reserves. 0 when nothing is charged on confirmation (a trial, or a plan
        billed in arrears).

        Each line is priced the way its invoice line will be (`Tax.compute_line`, the one answer
        for a line's total). An account-level treatment applied only on the invoice — reverse
        charge zero-rates it — makes the invoice smaller, and the capture then takes only the
        invoice's total; the rest of the hold is released."""
        await self.fetch_related("lines", "lines__taxes", "recurring_plan", "currency")
        if self.effective_trial_days() > 0 or not self.recurring_plan \
                or self.recurring_plan.billing_timing != "In Advance":
            return 0.0
        Tax = get_model("Tax")
        total = 0.0
        for line in self.lines or []:
            if line.cancel_at_period_end:
                continue
            if line.charge_type == "One-Time" and line.is_billed:
                continue
            amounts = await Tax.compute_line(line.taxes, line.quantity, line.unit_price,
                                             line.discount, currency=self.currency)
            total += amounts["total"]
        return round_money(total, self.currency)

    async def _holds_first_payment(self) -> bool:
        """Whether this subscription's first period is paid by an authorised hold."""
        await self.fetch_related("payment_hold")
        return bool(self.payment_hold and self.payment_hold.state == "Authorized")

    async def _bill_first_period_on_hold(self):
        """Confirmation's billing when a hold pays the first period: the period's invoice is
        made, in DRAFT, and tied to the hold. Nothing is posted and nothing is charged until
        `start_first_period`."""
        inv = await self._bill_period(deliver_later=True)
        if inv is None:
            return None
        with elevate():
            # The hold is Authorized, which freezes its terms; tying it to the invoice it will
            # pay is the system's bookkeeping, not an edit of what the customer agreed to.
            await self.payment_hold.update(financial_document=inv.id)
        self.pending_start_invoice = inv.id
        await self.save()
        return inv

    async def start_trial_now(self):
        """What this trial is for has just started: the trial runs from today, its full length,
        and the first charge moves with it. For a service set up after it is bought (a hosted
        workspace), a trial counted from the purchase was used up by a slow or failed setup.

        Only a subscription still in its trial moves; idempotent on the same day. Returns
        whether it moved."""
        with elevate():
            if self.state != "Trial":
                return False
            days = self.effective_trial_days()
            if days <= 0:
                return False
            today = await company_today(self.company_id)
            if self.current_period_start == today:
                return False
            ends = today + relativedelta(days=days)
            await self.update(current_period_start=today, trial_end_date=ends,
                              current_period_end=ends, next_invoice_date=ends)
            return True

    async def start_first_period(self):
        """What this subscription pays for has started: its first invoice, in draft since signup,
        is posted (dated today) and paid — from the hold while it is still held, else by charging
        the saved card like any renewal (dunning if that fails). Returns the invoice, or None
        when nothing was waiting.

        Idempotent: once posted there is nothing pending, so a second report of the start does
        nothing, and the capture is keyed so the gateway never takes it twice.

        A capture whose answer never arrived RAISES, leaving everything as it was — the money may
        have moved, so neither a second charge nor a release may follow. Run it again later."""
        with elevate():
            await self.fetch_related("pending_start_invoice", "payment_hold", "currency")
            inv = self.pending_start_invoice
            if inv is None:
                return None
            FinancialDocument = get_model("FinancialDocument")
            if inv.state == "Draft":
                await inv.update(date=await company_today(self.company_id))
                await inv.post()
            inv = await FinancialDocument.filter(id=inv.id).prefetch_related("currency").first()

            hold = self.payment_hold
            if hold and hold.state == "Authorized" and inv.total_due > 0:
                await hold.capture(min(float(inv.total_due), float(hold.amount)))
                if hold.state == "Authorized":
                    # The provider refused the capture outright. Free the customer's card before
                    # charging it, or they would carry the hold and the charge at once.
                    await hold.void()
            elif hold and hold.state == "Authorized":
                await hold.void()   # an invoice that came to nothing takes nothing

            self.pending_start_invoice = None
            await self.save()
            inv = await FinancialDocument.filter(id=inv.id).prefetch_related("currency").first()
            if inv.total_due > 0 and not money_is_zero(inv.total_due, self.currency):
                # The hold lapsed or was released, the provider refused it, or the invoice came
                # to more than was held: what is left is collected like any period.
                await self._collect(inv)
            else:
                self.billing_status = "Current"
                self.dunning_attempts = 0
                await self.save()
            return inv

    async def withdraw_first_period(self):
        """What this subscription was bought for never started: the customer pays nothing for it.
        Everything it was billed is given back and it is closed, so it never renews. Returns what
        was given back — `{"released": [...], "cancelled": [...], "refunds": [...],
        "credited": [...]}` (transactions, refunds, invoices) — or None when there was nothing
        billed to withdraw. The caller decides that the service never started; this is how it is
        undone, whatever the first period had reached:

        * **still waiting** (held at signup, its invoice in draft): the hold is released and the
          draft invoice deleted — no invoice and no credit note are left behind;
        * **posted** (billed before holds existed, or charged on a stored card): every payment
          taken for it is refunded through its provider, any hold released and any payment
          still pending cancelled, and what is still owed is credited with a credit note — the
          invoicing module's own reversal — applied to the invoice. Posted documents are never
          deleted. Each move is noted on the subscription.

        Idempotent: a refunded payment, a released hold and a credited invoice are not touched
        again, so a run interrupted part-way is finished by the next. A refund the provider
        refuses RAISES (the caller's savepoint rolls the rest back, and the provider's refund
        key makes the retry pay out once). A release the provider did not confirm is retried by
        the hold sweep before the hold could lapse (PaymentTransaction.cron_release_expiring_holds)."""
        with elevate():
            FinancialDocument = get_model("FinancialDocument")
            await self.fetch_related("pending_start_invoice", "payment_hold")
            draft = self.pending_start_invoice
            posted = await FinancialDocument.filter(
                subscription=self.id, type="Customer Invoice", state="Posted",
            ).order_by("id ASC").all()
            if draft is None and not posted:
                return None
            outcome = {"released": [], "cancelled": [], "refunds": [], "credited": []}
            # Closed first — churned ones too: crediting an unpaid invoice settles it, and a
            # subscription churned for non-payment would read that as "paid up" and come back.
            if self.state != "Closed":
                await self.action_close()

            hold = self.payment_hold
            if hold and hold.state == "Authorized":
                await self._release_hold(hold, outcome)
            if draft is not None:
                self.pending_start_invoice = None
                await self.save()
                if draft.state == "Draft":
                    await FinancialDocument.delete([draft])

            for inv in posted:
                await self._give_back_invoice(inv, outcome)

            if outcome["refunds"] or outcome["credited"]:
                await self._post_note(t(
                    "The service never started, so everything it was billed has been given back "
                    "and the subscription closed."))
            elif draft is not None:
                await self._post_note(t(
                    "The service never started, so nothing was charged: the first invoice was "
                    "removed and the subscription closed."))
            return outcome

    async def _release_hold(self, txn, outcome):
        await txn.void()
        if txn.state == "Authorized":
            await self._post_note(t(
                "The payment held on the card ({reference}) could not be released yet ({error}). "
                "It is retried before the hold expires.",
                reference=txn.reference, error=txn.error_message or ""))
        else:
            outcome["released"].append(txn)
            await self._post_note(t("Released the payment held on the card ({reference}).",
                                    reference=txn.reference))

    async def _give_back_invoice(self, inv, outcome):
        """Undo one posted invoice of a service that never started: refund what was paid for it
        online, release what is held, cancel what is still pending, credit what is still owed.
        Part of `withdraw_first_period`."""
        FinancialDocument = get_model("FinancialDocument")
        locale = await ambient_number_locale()
        for txn in await get_model("PaymentTransaction").filter(
                financial_document=inv.id).prefetch_related("currency").order_by("id ASC").all():
            if txn.state == "Authorized" and txn.manual_capture:
                await self._release_hold(txn, outcome)
            elif txn.state in ("Draft", "Pending"):
                await txn.action_cancel()
                outcome["cancelled"].append(txn)
                await self._post_note(t(
                    "Cancelled the payment still pending for {invoice} ({reference}).",
                    invoice=inv.number, reference=txn.reference))
            elif txn.state in ("Captured", "Partially Refunded"):
                remaining = await txn.refundable_amount()
                if money_is_zero(remaining, txn.currency):
                    continue
                await txn.action_refund()
                refund = await get_model("PaymentRefund").filter(
                    transaction=txn.id).order_by("id DESC").first()
                outcome["refunds"].append(refund)
                await self._post_note(t(
                    "Refunded {amount} paid for {invoice} ({reference}).",
                    amount=format_monetary(remaining, txn.currency, locale=locale),
                    invoice=inv.number, reference=txn.reference))
            elif txn.state == "Settling":
                # A bank debit still on its way cannot be refunded before it lands.
                await self._post_note(t(
                    "A payment for {invoice} ({reference}) is still settling, so it could not be "
                    "refunded yet. Refund it once it has settled.",
                    invoice=inv.number, reference=txn.reference))

        # Whatever the customer was sent to pay it with stops working.
        links = await get_model("PaymentLink").filter(financial_document=inv.id, state="Active").all()
        if links:
            await get_model("PaymentLink").update(links, state="Cancelled")

        inv = await FinancialDocument.filter(id=inv.id).prefetch_related("currency").first()
        if money_is_zero(inv.total_due, inv.currency) or inv.total_due <= 0:
            return
        if not money_is_zero(inv.total_due - inv.total_amount, inv.currency):
            # Part of it was paid some other way (a bank transfer, say): that money is not ours
            # to send back automatically, and only the unpaid rest could be credited.
            await self._post_note(t(
                "{invoice} was partly paid outside online payments, so it was not credited. "
                "Credit it and return that payment by hand.", invoice=inv.number))
            return
        # The invoicing module's own reversal: a credit note copying the invoice, which
        # posting sets against it, so the receivable closes and the revenue and tax are taken
        # back.
        await inv.action_create_reversal()
        note = await FinancialDocument.filter(
            company=inv.company_id, type="Credit Note", source_document=inv.number,
            state="Draft").order_by("id DESC").first()
        await note.update(credit_reason=t("The service was never delivered"))
        await note.post()
        note = await FinancialDocument.filter(id=note.id).first()
        outcome["credited"].append(inv)
        await self._post_note(t("Credited {invoice} in full with {credit_note}.",
                                invoice=inv.number, credit_note=note.number))

    async def _set_end_date_from_term(self):
        plan = self.recurring_plan
        if plan and plan.term_count and plan.term_count > 0:
            self.end_date = self.start_date + (self._relativedelta() * plan.term_count)

    @Model.calculate("recurring_plan", "recurring_plan__customer_pause", "state", "pause_at_period_end")
    async def calc_customer_may_pause(self):
        # Read on the system's authority: a customer reading their subscription may not read
        # the plan catalogue, and the answer reveals nothing of it.
        with elevate():
            await self.fetch_related("recurring_plan")
        for record in self:
            record.customer_may_pause = bool(
                record.state == "Active" and not record.pause_at_period_end
                and record.recurring_plan and record.recurring_plan.customer_pause)

    async def action_pause(self, periods=None):
        """Pause billing — from the end of the period the customer has, never in the middle of it.

        While a period is running (its next invoice is still ahead), the pause is scheduled:
        the subscription keeps everything it provides until that period ends, and its renewal
        then pauses it instead of billing (an In Arrears period is billed first — it was used).
        Pausing at once used to forfeit the rest of a paid period without a word. With nothing
        running — the period is over, or still unpaid — it pauses now.

        `periods` pauses for that many billing periods, after which it resumes on its own
        (`resume_date`); without it the pause lasts until someone resumes it.

        Returns what it did, as a notification."""
        notices = []
        for record in self:
            if record.state != "Active":
                raise UserError(t("Only active subscriptions can be paused."))
            today = await company_today(record.company_id)
            scheduled = (not record.ctx.get("pause_now") and record.next_invoice_date
                         and record.next_invoice_date > today)
            if periods:
                await record.fetch_related("recurring_plan")
                starts = record.next_invoice_date if scheduled else today
                record.resume_date = starts + record.recurring_plan._relativedelta() * int(periods)
            if scheduled:
                record.pause_at_period_end = True
                await record.save()
                await record._post_note(t(
                    "Pauses on {date}, when the period already billed ends.",
                    date=format_date(record.next_invoice_date, reader_locale_tag())))
                notices.append(record.next_invoice_date)
                continue
            mrr_before = record.mrr
            record.state = "Paused"
            record.pause_at_period_end = False
            await record.save()
            await record._log_mrr("Contraction", mrr_before, 0.0)
        if notices:
            return {"type": "notify", "color": "blue", "message": t(
                "Billing pauses at the end of the current period, on {date}. Until then nothing "
                "changes.", date=format_date(notices[0], reader_locale_tag()))}
        return None

    async def _enter_scheduled_pause(self):
        """The renewal of a subscription set to pause at period end: an In Arrears period is
        billed (it was used), then the subscription pauses — through `action_pause`, so whatever
        a module does on pausing (a server suspended) happens now. Returns the invoice billed,
        if any."""
        await self.fetch_related("recurring_plan")
        inv = None
        if self.recurring_plan and self.recurring_plan.billing_timing == "In Arrears":
            inv = await self._bill_period()
        await self.with_ctx(pause_now=True).action_pause()
        return inv

    async def action_resume(self):
        for record in self:
            if record.state == "Active" and record.pause_at_period_end:
                # A pause not reached yet is simply withdrawn.
                record.pause_at_period_end = False
                record.resume_date = None
                await record.save()
                await record._post_note(t("The pause at period end was withdrawn."))
                continue
            if record.state != "Paused":
                raise UserError(t("Only paused subscriptions can be resumed."))
            # Shift the next invoice date forward so the paused span isn't billed.
            today = await company_today(record.company_id)
            if record.next_invoice_date and record.next_invoice_date < today:
                record.next_invoice_date = today
            record.state = "Active"
            record.resume_date = None
            await record.save()
            net = await record._current_recurring_net()
            await record._log_mrr("Reactivation", 0.0, record._mrr_from_net(net))

    async def action_open_change_plan_wizard(self):
        """Open the change-plan wizard (staff) to switch tier + quantity."""
        return {
            "type": "wizard",
            "model": "SubscriptionChangePlanWizard",
            "title": t("Change Plan"),
            "ctx": {"active_id": self.id, "default_subscription": self.id},
        }

    async def action_open_cancel_wizard(self):
        """Open the cancel wizard so the user picks a churn reason at cancel time
        (which then flows into the MRR-movement Churn event)."""
        return {
            "type": "wizard",
            "model": "SubscriptionCancelWizard",
            "title": t("Cancel Subscription"),
            "ctx": {"active_id": self.id, "default_subscription": self.id},
        }

    async def action_churn(self):
        """Cancel the subscription. If the plan bills in arrears, a final
        partial-period invoice is emitted for the consumed time."""
        for record in self:
            if record.state in ("Cancelled", "Closed"):
                raise UserError(t("This subscription is already ended."))
            await record.fetch_related("recurring_plan")
            mrr_before = record.mrr
            if (
                record.recurring_plan
                and record.recurring_plan.billing_timing == "In Arrears"
                and record.state == "Active"
            ):
                # Not best-effort: an In Arrears plan bills AFTER the period, so this invoice is
                # the only charge for the last one. It used to be caught and logged, and the
                # subscription churned anyway — the final period was never billed and nothing but
                # a log line said so. If it cannot be invoiced, the churn does not happen.
                await record.generate_invoice(final=True)
            record.state = "Cancelled"
            record.churn_date = await company_today(record.company_id)
            record.next_invoice_date = None
            await record.save()
            await record._log_mrr("Churn", mrr_before, 0.0)

    async def action_close(self):
        """Final termination. Reachable from Active (immediate close) OR from Cancelled (the normal
        path: churn keeps the resource during the paid-through window, then close finalizes it at
        period end — the `cron_close_churned` transition). Only a re-close is refused."""
        for record in self:
            if record.state == "Closed":
                raise UserError(t("This subscription is already ended."))
            if await record._churned_unpaid():
                await record._credit_unserved_unpaid()
            mrr_before = record.mrr
            record.state = "Closed"
            record.next_invoice_date = None
            await record.save()
            if mrr_before:
                await record._log_mrr("Churn", mrr_before, 0.0)

    async def cron_process_line_cancellations(cls):
        """Remove recurring lines flagged `cancel_at_period_end` once their captured paid-through date
        has elapsed (per-item soft-cancel → teardown of one server, while the rest continue). Keys on
        the line's OWN `cancel_effective_date` (stamped when the flag was set), NOT the subscription's
        current_period_end — which advances past `today` when the surviving lines renew, so gating on
        it would exclude the line from billing yet never remove it (it would run free forever).
        Deleting the line fires the owning module's line bridge, which deprovisions the linked
        resource. The line was already excluded from the renewal invoice (see generate_invoice).

        Queues one job per line (`remove_cancelled_line_job`), keyed on its subscription: a
        teardown is a provider call that cannot be taken back, so each is its own transaction and
        never overlaps its subscription's billing. Returns how many it queued."""
        SubscriptionLine = get_model("SubscriptionLine")
        lines = await SubscriptionLine.filter(
            Q(cancel_at_period_end=True)
            & Q(cancel_effective_date__lte=D("today"))   # each line's company's today
            & Q(subscription__state__in=["Active", "Paused"])
        ).all()
        for line in lines:
            await enqueue(cls.remove_cancelled_line_job, line.id, key=_job_key(line.subscription_id), attempts=1)
        return len(lines)

    async def remove_cancelled_line_job(cls, line_id):
        """Remove one line cancelled at the end of its period — a background job."""
        SubscriptionLine = get_model("SubscriptionLine")
        line = await SubscriptionLine.filter(id=line_id).first()
        if line is None or not line.cancel_at_period_end:
            return   # already removed, or the cancellation was taken back
        sub_id = line.subscription_id
        try:
            async with savepoint():
                await line.delete()
        except Exception as exc:
            logger.exception("Removing cancelled line %s failed", line_id)
            await cls._note_failure(sub_id, t(
                "A line cancelled at the end of its period could not be removed, so what it "
                "provides is still running: {error}", error=_reason(exc)))

    async def cron_resume_paused(cls):
        """Resume every paused subscription whose resume date has come — one job each, keyed on
        it, since resuming bills a period and restarts what the subscription provides. Returns
        how many it queued."""
        subs = await cls.filter(
            Q(state="Paused") & Q(resume_date__isnull=False) & Q(resume_date__lte=D("today"))
        ).all()
        for sub in subs:
            await enqueue(sub.resume_paused_job, key=_job_key(sub.id), attempts=3)
        return len(subs)

    async def resume_paused_job(self):
        """Resume this subscription on its resume date — a background job."""
        cls = type(self)
        try:
            async with savepoint():
                sub = await cls.filter(id=self.id).first()
                if sub is None or sub.state != "Paused" or not sub.resume_date or \
                        sub.resume_date > await company_today(sub.company_id):
                    return
                await sub.action_resume()
        except Exception as exc:
            logger.exception("Automatic resume of subscription %s failed", self.id)
            await cls._note_failure(self.id, t(
                "This subscription was due to resume today but could not: {error}", error=_reason(exc)))

    async def cron_close_churned(cls):
        """Close churned subscriptions whose time is up (→ the deploy/saas bridges deprovision on
        `action_close`), and warn the unpaid ones a week before.

        Two clocks, because a churn means two different things:
        - **A cancellation** keeps what was paid for until `current_period_end` — the soft-delete
          model: the resource stays, reactivatable, until the period the customer paid for ends.
        - **Non-payment** (churned by the dunning retry, close reason `non_payment`) closes
          `subscription_close_unpaid_days` after the churn. Its "period" is the one the failed
          renewal opened and nobody paid for, so waiting for its end held an annual subscription —
          and the server or workspace behind it — for a year, and a monthly one for whatever was
          left of the month. Paying everything owed before then reactivates it (`_paid_up`).

        Queues one job per churned subscription (`close_churned_job`): closing tears down what the
        subscription provides, which cannot be taken back. Returns how many it queued.
        """
        subs = await cls.filter(Q(state="Cancelled")).all()
        for sub in subs:
            await enqueue(sub.close_churned_job, key=_job_key(sub.id), attempts=1)
        return len(subs)

    async def close_churned_job(self):
        """Close this churned subscription if its time is up, or warn it a week before — a job."""
        Configuration = get_model("Configuration")
        cls = type(self)
        try:
            async with savepoint():
                sub = await cls.filter(id=self.id).first()
                if sub is None or sub.state != "Cancelled":
                    return   # paid up, or closed, while the job waited
                today = await company_today(sub.company_id)
                if await sub._churned_unpaid():
                    # Declared default 30; a deliberate 0 closes at once (an `or 30` here
                    # used to turn it back into 30).
                    days = int(await Configuration.get_config(
                        "subscription_close_unpaid_days", sub.company_id))
                    closes_on = (sub.churn_date or today) + timedelta(days=days)
                    if today < closes_on:
                        if not sub.close_notice_sent and today >= closes_on - timedelta(
                                days=_CLOSE_NOTICE_DAYS):
                            await sub._send_unpaid_closing_notice(closes_on)
                            await sub.update(close_notice_sent=True)
                        return
                elif sub.current_period_end and sub.current_period_end >= today:
                    return
                await sub.action_close()
        except Exception as exc:
            logger.exception("Auto-close of churned subscription %s failed", self.id)
            await cls._note_failure(self.id, t(
                "Closing this churned subscription failed, so its service is still provided: "
                "{error}", error=_reason(exc)))

    async def _credit_unserved_unpaid(self):
        """Closing a subscription churned for non-payment: each unpaid invoice is credited for
        the part of its period after the churn — service that was never given. The served days
        stay owed. The credit note takes back that part's revenue and tax (and its deferral,
        which follows the note's supply period), and is set against the invoice.

        Closing used to change only the state: the unpaid invoice stayed open in full for ever,
        and its revenue went on being recognised for a service that had stopped."""
        FinancialDocument = get_model("FinancialDocument")
        churned = self.churn_date or await company_today(self.company_id)
        with elevate():
            for inv in await self._unpaid_invoices():
                start, end = inv.supply_date, inv.supply_end_date
                if not (start and end and end > start) or churned >= end:
                    continue
                total_amount = float(inv.total_amount)
                if total_amount <= 0:
                    continue
                unserved_from = max(churned, start)
                share = (end - unserved_from).days / (end - start).days
                # Never more than is still owed: what was paid of it stays paid.
                share = min(share, float(inv.total_due) / total_amount)
                if share <= 0:
                    continue
                await inv.action_create_reversal()
                note = await FinancialDocument.filter(
                    company=inv.company_id, type="Credit Note", source_document=inv.number,
                    state="Draft").order_by("id DESC").prefetch_related("lines", "currency").first()
                for line in note.lines or []:
                    await line.update(unit_price=round_money(float(line.unit_price) * share, note.currency))
                await note.update(
                    supply_date=unserved_from, supply_end_date=end,
                    credit_reason=t("Service ended for non-payment on {date}",
                                    date=format_date(churned, reader_locale_tag())))
                await note.post()
                note = await FinancialDocument.filter(id=note.id).first()
                await self._post_note(t(
                    "Credited the unused part of {invoice} (from {date}) with {credit_note}; the "
                    "days served are still owed.",
                    invoice=inv.number, date=format_date(unserved_from, reader_locale_tag()),
                    credit_note=note.number))

    async def _churned_unpaid(self):
        """Cancelled because payment retries ran out, rather than cancelled by the customer."""
        if self.state != "Cancelled" or not self.close_reason_id:
            return False
        await self.fetch_related("close_reason")
        return self.close_reason.code == "non_payment"

    async def _paid_up(self):
        """Everything owed is paid: billing is Current again, and a subscription churned for
        non-payment — not yet closed — is reactivated, so whatever it pays for comes back (a
        hosting bridge resumes its server on this very write).

        The one answer for every way the money arrives: the invoice's payment reconciling, a
        scheduled retry succeeding, a new card charged from the portal."""
        vals = {"billing_status": "Current", "dunning_attempts": 0}
        if await self._churned_unpaid():
            # The next bill is due when the period just paid for ends — the same date billing set
            # before the churn cleared it.
            vals.update(state="Active", churn_date=None, close_reason=None,
                        close_notice_sent=False, next_invoice_date=self.current_period_end)
            await self.update(**vals)
            net = await self._current_recurring_net()
            await self._log_mrr("Reactivation", 0.0, self._mrr_from_net(net))
            await self._post_note(t("Paid in full after it was churned for non-payment, so it is "
                                    "active again."))
            return
        await self.update(**vals)

    async def _send_unpaid_closing_notice(self, closes_on):
        """The "this closes on …, pay to keep it" email to a subscription churned for non-payment."""
        await self.fetch_related("contact", "company", "currency", "recurring_plan")
        recipient = await self.contact.resolve_mail_recipient() if self.contact else None
        if not recipient or not recipient.email:
            await self._post_note(t(
                "This subscription closes on {date} for non-payment, and the customer has no email "
                "address, so they have not been told.", date=readable_date(closes_on)))
            return
        template = await get_model("EmailTemplate").filter(
            identifier="subscription_unpaid_closing_template").first()
        if not template:
            raise ConfigurationError(
                "The unpaid subscription closing template is missing. Update the Subscriptions app.")
        base_url = await get_app_config("base_url", self.company.id if self.company else None) or ""
        rendered = await template.render_template(
            template,
            "Subscription",
            self.id,
            extra_context={
                "manage_url": f"{base_url.rstrip('/')}/portal/subscriptions/{self.id}",
                "contact_name": recipient.name or "",
                "close_date": str(closes_on),
                # The plan is what the customer bought and recognises; the internal code is kept
                # in the context for a template someone edited to name it.
                "plan_name": self.recurring_plan.name if self.recurring_plan else (self.code or ""),
                "subscription_code": self.code or "",
            },
        )
        await get_model("Message").queue_email(
            author=None,
            contact_emails=[recipient.email],
            subject=rendered["subject"],
            body=rendered["content"],
            layout="Branded",
            company=self.company,
            model="Subscription",
            document=self.id,
            contacts=[recipient],
        )

    async def action_generate_now(self):
        for record in self:
            if record.state not in ("Active",):
                raise UserError(t("Only active subscriptions can be invoiced."))
            await record.generate_invoice()

    async def action_apply_changes(self):
        """The Apply Changes button: settle mid-period line edits (see `apply_changes`)."""
        for record in self:
            await record.apply_changes()

    async def apply_changes(self):
        """Settle this subscription's mid-period line edits, line by line, and return what it did.

        What each line was billed for this period is kept on `billed_lines`. Every line that
        differs from it now becomes ONE document line that sells that line's product, taxed and
        booked the way the period invoice taxes and books it: the units added or removed, or the
        price difference, for the part of the period it changes. Increases go on one invoice and
        decreases on one credit note. The credit is set against the invoice, and the card is
        charged only for what is still owed (`_settle_proration`).

        In Advance, the change covers the days left in the period. In Arrears the period is
        billed at its end at the lines as they are then, so the change corrects the days already
        used instead, the other way round: an upgrade is credited for those days and a downgrade
        charged for them.

        Returns ``{"invoice", "credit_note", "charge"}``. ``charge`` is how the invoice was
        collected: "Charged", "Declined", "In Flight", "Paid by Credit", "Not Charged" (auto-charge
        is off, or the documents wait in draft), or None when nothing was owed. A caller that has
        given something on the strength of the change (a bigger disk, more seats) reads it."""
        if self.state != "Active":
            raise UserError(t("Changes can only be prorated on an active subscription."))
        await self.fetch_related("recurring_plan", "company", "currency", "lines")
        mode = await get_model("Configuration").get_config("subscription_proration", self.company_id)
        billed = await get_model("SubscriptionBilledLine").filter(
            subscription=self.id).prefetch_related("taxes", "billed_by").all()
        pairs, in_force = await self._match_billed_lines(billed, self.lines or [])
        old_net = sum(row.subtotal for row in billed)
        # The movement is measured from what was billed, not from `mrr`: the edited lines have
        # already recomputed that to the new value.
        mrr_before = self._mrr_from_net(old_net)

        outcome = {"invoice": None, "credit_note": None, "charge": None}
        span = await self._proration_span(mode)
        replaced, charged = set(), {}
        if span:
            charges, credits = [], []
            for old, new in pairs:
                for change in await self._proration_lines(old, new, span):
                    if change["replaces"] and new is not None:
                        replaced.add(new.id)
                    (charges if change.pop("increase") else credits).append(change)
            outcome = await self._settle_proration(charges, credits, span)
            for change in charges:
                if change["bills"] is not None and change.get("doc_line"):
                    charged.setdefault(change["bills"].id, []).append(change["doc_line"])
        # What billed each line this period: what billed it before (unless it replaced a line
        # taxed or booked otherwise), and the proration invoice line charged for it now.
        billed_by = {}
        for old, new in pairs:
            if new is None:
                continue
            carried = ([] if old is None or new.id in replaced
                       else [doc_line.id for doc_line in (old.billed_by or [])])
            billed_by[new.id] = carried + charged.get(new.id, [])
        await self._rebaseline_billing(in_force, billed_by=billed_by)
        await self.save()
        new_net = sum(line.subtotal for line in in_force)
        mrr_after = self._mrr_from_net(new_net)
        if not money_is_zero(mrr_after - mrr_before, self.currency):
            event = "Expansion" if mrr_after > mrr_before else "Contraction"
            await self._log_mrr(event, mrr_before, mrr_after)
        return outcome

    async def _proration_span(self, mode):
        """The part of the current period a change is billed for, or None when it is not billed:
        ``{"start", "end", "days", "of", "sign"}``. `sign` is -1 In Arrears, where the change
        corrects the days already used rather than paying for the days to come."""
        if mode == "No Adjustment" or not (self.current_period_start and self.current_period_end):
            return None
        start, end = self.current_period_start, self.current_period_end
        total = max(1, (end - start).days)
        today = max(start, min(end, await company_today(self.company_id)))
        arrears = self.recurring_plan.billing_timing == "In Arrears"
        if mode == "Full Period":
            # In Arrears the period's own invoice already bills the whole period as it now is.
            return None if arrears else {"start": start, "end": end, "days": total, "of": total,
                                         "sign": 1}
        if arrears:
            span = {"start": start, "end": today, "days": (today - start).days, "of": total, "sign": -1}
        else:
            span = {"start": today, "end": end, "days": (end - today).days, "of": total, "sign": 1}
        return span if span["days"] > 0 else None

    async def _match_billed_lines(self, billed, lines, ids=None):
        """Pair what was billed for this period with the lines now: ``(old, new)``, where `old` is
        a `SubscriptionBilledLine` or None (added since) and `new` a `SubscriptionLine` or None
        (removed since). Also returns the lines now in force — what the period is paid for once
        the change is settled.

        A line is matched to its own billed row first. A row whose line is gone is then matched
        to a new line selling the same product (a line replaced rather than edited), and a row
        seeded from the plan to a line seeded from the new plan in the same position (a plan
        switch), so a change of tier is billed as the difference between the two, not as a full
        credit and a full charge. A line ending at period end that was not billed this period is
        not in force and changes nothing.

        `ids` maps an unsaved stand-in (a preview's line as it would be) to the id of the line
        it stands for (`_lines_after_switch`)."""
        ids = ids or {}

        def key(line):
            return ids.get(id(line), line.id)

        by_line = {row.line_id: row for row in billed if row.line_id}
        in_force, added, matched = [], [], set()
        for line in sorted(lines, key=lambda l: (l.sequence, key(l) or 0)):
            if line.charge_type != "Recurring":
                continue
            row = by_line.get(key(line))
            if row is None and line.cancel_at_period_end:
                continue
            in_force.append(line)
            if row is None:
                added.append(line)
            else:
                matched.add(row.id)
        pairs = [(by_line[key(line)], line) for line in in_force if key(line) in by_line]
        removed = [row for row in sorted(billed, key=lambda r: (r.sequence, r.id)) if row.id not in matched]

        still_added = []
        for line in added:
            row = next((r for r in removed if line.product_id and r.product_id == line.product_id), None)
            if row is not None:
                removed.remove(row)
                pairs.append((row, line))
            else:
                still_added.append(line)
        old_plan = [row for row in removed if row.from_plan]
        new_plan = [line for line in still_added if line.source_plan_id]
        for row, line in zip(old_plan, new_plan):
            removed.remove(row)
            still_added.remove(line)
            pairs.append((row, line))
        pairs += [(row, None) for row in removed] + [(None, line) for line in still_added]
        return pairs, in_force

    async def _proration_lines(self, old, new, span):
        """The document lines one change bills: dicts of invoice-line values plus `source` (what
        its taxes and account come from) and `increase` (whether it is charged or credited).

        Units added or removed at an unchanged price are billed as those units. Any other change
        on one line (its price, its discount, its product) is billed as the difference on that
        line, provided the old and the new are taxed and booked alike — otherwise the old is
        credited and the new charged in full, so each is taxed as it was sold. A change of taxes
        alone bills nothing: the period was supplied, and taxed, when it was invoiced."""
        if old is not None and new is not None:
            account = await self._resolve_line_account(new)
            await new.fetch_related("taxes", "uom")
            alike = (
                {tx.id for tx in (old.taxes or [])} == {tx.id for tx in (new.taxes or [])}
                and old.account_id == (account.id if account else None)
            )
            same = (old.product_id == new.product_id
                    and math.isclose(old.unit_price, new.unit_price, abs_tol=1e-9)
                    and math.isclose(old.discount, new.discount, abs_tol=1e-9))
            if same and math.isclose(old.quantity, new.quantity, abs_tol=1e-9):
                return []
            if not alike:
                # The old is credited and the new charged in full: what billed the old does not
                # bill the new, which is taxed or booked otherwise.
                changes = (await self._proration_lines(old, None, span)
                           + await self._proration_lines(None, new, span))
                for change in changes:
                    change["replaces"] = True
                return changes
            if same:
                quantity = new.quantity - old.quantity
                return [await self._proration_line(new, abs(quantity), new.unit_price, new.discount,
                                                   quantity > 0, span, old=old)]
            delta = self._billed_amount(new) - self._billed_amount(old)
            if abs(delta) < 1e-9:
                return []
            quantity = new.quantity or 1.0
            return [await self._proration_line(new, quantity, abs(delta) / quantity, 0.0,
                                               delta > 0, span, old=old)]
        line = new if new is not None else old
        return [await self._proration_line(line, line.quantity, line.unit_price, line.discount,
                                           new is not None, span, old=old)]

    @staticmethod
    def _billed_amount(line):
        """What a line bills for a whole period, before tax: as `Tax.compute_line` prices it."""
        return line.quantity * line.unit_price * (1 - line.discount / 100.0)

    async def _proration_line(self, source, quantity, unit_price, discount, increase, span, old=None,
                              change=None):
        """One proration document line for `source` (a line, or the billed row of a removed one).
        `change` says what changed, where the caller knows better than the line can tell."""
        await source.fetch_related("uom")
        locale_tag = reader_locale_tag()
        days = t_plural("{days} of {count} day", "{days} of {count} days",
                        count=span["of"], days=span["days"])
        period = t("{start} – {end}", start=format_date(span["start"], locale_tag),
                   end=format_date(span["end"], locale_tag))
        unit = source.uom.name if source.uom else ""
        number = await ambient_number_locale()

        def qty(value):
            return f"{format_number(value, locale=number)} {unit}".strip()

        if change is not None:
            what = change
        elif old is None:
            what = t("added {quantity}", quantity=qty(quantity))
        elif source is old:
            what = t("removed {quantity}", quantity=qty(quantity))
        elif source.product_id != old.product_id:
            what = t("replaces {previous}", previous=old.description)
        elif math.isclose(old.unit_price, source.unit_price, abs_tol=1e-9) \
                and math.isclose(old.discount, source.discount, abs_tol=1e-9):
            what = t("{previous} → {current}", previous=qty(old.quantity), current=qty(source.quantity))
        else:
            what = t("new price")
        # In Arrears a change corrects the days already used, the other way round. A negative
        # amount billed (a balance carried from before lines were recorded one by one) is
        # given back as a charge, and taken back as a credit.
        if span["sign"] < 0:
            increase = not increase
        if unit_price < 0:
            increase, unit_price = not increase, -unit_price
        return {
            "source": source,
            "increase": increase,
            # Provenance, never written to the document line (`_PRORATION_KEYS`): the billed row
            # a credit gives back from, and the line a charge bills.
            "gives_back": old if not increase else None,
            "bills": source if increase and source is not old else None,
            "replaces": False,
            "product": source.product_id,
            "description": t("{line}: {change}, {period} ({days})",
                             line=source.description, change=what, period=period, days=days),
            "quantity": quantity,
            "uom": source.uom_id,
            # The unit price for the part of the period changed. Six places, so the rounding
            # lands once, on the line's amount, as on any invoice line.
            "unit_price": round_float(unit_price * span["days"] / span["of"], digits=6),
            "discount": discount,
        }

    async def _settle_proration(self, charges, credits, span):
        """Raise the proration invoice and credit note, set the credit against the invoice, and
        collect the rest. See `apply_changes` for what it returns."""
        outcome = {"invoice": None, "credit_note": None, "charge": None}
        with elevate():
            if credits:
                outcome["credit_note"] = await self._mint_proration_document(credits, True, span)
            if charges:
                outcome["invoice"] = await self._mint_proration_document(charges, False, span)
        inv = outcome["invoice"]
        if inv is None:
            return outcome
        if inv.state != "Posted":
            outcome["charge"] = "Not Charged"
            return outcome
        outcome["charge"] = await self._collect(inv)
        return outcome

    async def _mint_proration_document(self, changes, credit, span):
        """One proration invoice (or credit note) holding `changes`, each line taxed and booked as
        the line it bills is on a period invoice (`_resolve_invoice_line_tax_ids`,
        `_resolve_line_account`), posted per the subscription's setting."""
        FinancialDocument = get_model("FinancialDocument")
        await self.fetch_related("contact", "company", "currency", "payment_terms", "journal")
        journal = self.journal or await self._resolve_journal()
        if not journal:
            raise UserError(t("No billing journal is configured for subscriptions."))
        today = await company_today(self.company_id)
        # A proration credit corrects the invoices that billed what it gives back — stated with
        # why, as a credit note must where the country requires it (InvoiceRegime). Each credited
        # line names the invoice line it reverses (`_credit_pieces`), so the credit is reversed
        # against the sale that charged it, at Stripe too.
        credit_details = {}
        if credit:
            changes = await self._credit_pieces(changes)
            cited = []
            for change in changes:
                number = change.pop("cites", None)
                if number and number not in cited:
                    cited.append(number)
            if not cited or any(not change.get("reversed_line") for change in changes):
                # A line billed before the baseline recorded its invoices: the newest invoice
                # of the subscription is the best answer there is.
                billed = await FinancialDocument.filter(
                    subscription=self.id, type="Customer Invoice", state="Posted",
                ).order_by("date DESC", "id DESC").first()
                if billed and billed.number not in cited:
                    cited.append(billed.number)
            credit_details = {
                "source_document": ", ".join(cited) or None,
                "credit_reason": t("Proration of subscription {code}", code=self.code),
            }
        doc = await FinancialDocument.create(
            type="Credit Note" if credit else "Customer Invoice",
            contact=self.contact_id,
            company=self.company_id,
            journal=journal.id,
            currency=self.currency_id,
            payment_terms=self.payment_terms_id,
            # Taxed under the subscription's rule, as its period invoices are.
            tax_rule=self.tax_rule_id,
            user=self.user_id,
            date=today,
            # The part of the period the change covers is its supply period.
            supply_date=span["start"],
            supply_end_date=span["end"] if span["end"] > span["start"] else None,
            reference=t("{code} proration", code=self.code),
            subscription=self.id,
            subscription_proration=True,
            **credit_details,
        )
        cmds = []
        for change in changes:
            account = await self._resolve_line_account(change["source"])
            vals = {k: v for k, v in change.items() if k not in _PRORATION_KEYS}
            vals["account"] = account.id if account else None
            cmds.append(["create", vals])
        await doc.update(lines=cmds)
        await doc.fetch_related("lines")
        for doc_line, change in zip(sorted(doc.lines, key=lambda l: l.id), changes):
            tax_ids = await self._resolve_invoice_line_tax_ids(change["source"], doc)
            await doc_line.update(taxes=[["set", tax_ids]])
            # The line a charge bills is now billed by this one too (`apply_changes`).
            change["doc_line"] = doc_line.id
        if self.auto_post:
            await doc.post()
        return await FinancialDocument.filter(id=doc.id).prefetch_related("currency").first()

    async def _credit_pieces(self, credits):
        """`credits` as the lines a credit note writes: each given back from the invoice lines
        that billed it this period (its billed row's `billed_by`), newest first, never more
        than an invoice line has left to give back. A credit one invoice line covers stays one
        line, reversing it; one that spans several is split, one line each (its amount as one
        unit, exact to the cent — a reversal Stripe refuses for a cent over is a credit lost);
        what no invoice line covers (billed before the baseline recorded its invoices) stays
        a line of its own, reversing nothing. Each line carries `reversed_line` and, popped by
        the caller, `cites`: the number of the invoice it corrects."""
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        FinancialDocument = get_model("FinancialDocument")
        given = {}   # invoice line id -> what lines of THIS note give back from it
        pieces = []
        for change in credits:
            row = change["gives_back"]
            amount = round_money(change["quantity"] * change["unit_price"]
                                 * (1 - change["discount"] / 100.0), self.currency)
            originals = []
            if row is not None and amount > 0:
                await row.fetch_related("billed_by")
                ids = [doc_line.id for doc_line in (row.billed_by or [])]
                if ids:
                    found = list(await FinancialDocumentLine.filter(id__in=ids).all())
                    docs = {doc.id: doc for doc in await FinancialDocument.filter(
                        id__in=list({l.financial_document_id for l in found}),
                        type="Customer Invoice", state="Posted").all()}
                    # Newest first: the invoice that billed it last gives back first.
                    originals = sorted(
                        ((l, docs[l.financial_document_id]) for l in found if l.financial_document_id in docs),
                        key=lambda pair: (pair[1].date, pair[1].id, pair[0].id), reverse=True)
            credited = {}
            if originals:
                for done in await FinancialDocumentLine.filter(
                    Q(reversed_line__in=[o.id for o, _doc in originals])
                    & ~Q(financial_document__state="Cancelled")
                ).all():
                    credited[done.reversed_line_id] = credited.get(done.reversed_line_id, 0.0) + done.subtotal
            remaining, split = amount, []
            for original, doc in originals:
                if money_is_zero(remaining, self.currency) or remaining <= 0:
                    break
                left = round_money(original.subtotal - credited.get(original.id, 0.0)
                                   - given.get(original.id, 0.0), self.currency)
                if left <= 0 or money_is_zero(left, self.currency):
                    continue
                take = min(left, remaining)
                split.append((original, doc, take))
                given[original.id] = round_money(given.get(original.id, 0.0) + take, self.currency)
                remaining = round_money(remaining - take, self.currency)
            if not split:
                pieces.append({**change, "reversed_line": None, "cites": None})
                continue
            if len(split) == 1 and (remaining <= 0 or money_is_zero(remaining, self.currency)):
                original, doc, _take = split[0]
                pieces.append({**change, "reversed_line": original.id, "cites": doc.number})
                continue
            for original, doc, take in split:
                pieces.append({**change, "quantity": 1.0, "unit_price": take, "discount": 0.0,
                               "reversed_line": original.id, "cites": doc.number})
            if remaining > 0 and not money_is_zero(remaining, self.currency):
                pieces.append({**change, "quantity": 1.0, "unit_price": remaining, "discount": 0.0,
                               "reversed_line": None, "cites": None})
        return pieces

    async def _rebaseline_billing(self, lines, billed_by=None):
        """Record `lines` as what this period is billed for: the baseline the next change is
        prorated against, line by line, and `billed_recurring_net`. The one writer of both —
        called when a period is billed, when a change is settled, and when a subscription not
        yet billing (a trial, a paused one) changes.

        `billed_by` maps a line's id to the invoice lines that billed it this period. A line it
        does not name keeps what its row recorded before: the period it is billed for has not
        changed, only what else happened in it."""
        Billed = get_model("SubscriptionBilledLine")
        lines = list(lines)
        billed_by = billed_by or {}
        with elevate():
            previous = {}
            for row in await Billed.filter(subscription=self.id).prefetch_related("billed_by").all():
                if row.line_id:
                    previous[row.line_id] = [doc_line.id for doc_line in (row.billed_by or [])]
            await Billed.filter(subscription=self.id).delete()
            if lines:
                rows = []
                for line in lines:
                    await line.fetch_related("taxes")
                    account = await self._resolve_line_account(line)
                    rows.append({
                        "subscription": self.id,
                        "line": line.id,
                        "sequence": line.sequence,
                        "from_plan": bool(line.source_plan_id),
                        "product": line.product_id,
                        "description": line.description,
                        "quantity": line.quantity,
                        "uom": line.uom_id,
                        "unit_price": line.unit_price,
                        "discount": line.discount,
                        "account": account.id if account else None,
                        "taxes": [["set", [tx.id for tx in (line.taxes or [])]]],
                        "subtotal": line.subtotal,
                        "billed_by": [["set", list(billed_by.get(line.id, previous.get(line.id, [])))]],
                    })
                await Billed.create(rows)
        self.billed_recurring_net = sum(line.subtotal for line in lines)

    def _lines_in_force(self):
        """The recurring lines a period is billed for: every recurring line not ending at period
        end. (Fetch `lines` first.)"""
        return [line for line in (self.lines or [])
                if line.charge_type == "Recurring" and not line.cancel_at_period_end]

    def per_unit_lines(self):
        """The lines this subscription is sold by the unit through (users, licences...), in order: the
        recurring lines in force marked `per_unit`. What a quantity change sets, and whose
        quantity is the subscription's quantity. (Fetch `lines` first.)"""
        return sorted((line for line in self._lines_in_force() if line.per_unit),
                      key=lambda l: (l.sequence, l.id))

    def unit_quantity(self):
        """The subscription's quantity — that of its first line priced per unit — or None when it
        is not sold by the unit. (Fetch `lines` first.)"""
        lines = self.per_unit_lines()
        return lines[0].quantity if lines else None

    # ------------------------------------------------------------------ changing one line
    async def change_line(self, line, product=None, quantity=None, delivered=False):
        """Change what one recurring line sells — its product (tier) and/or its quantity —
        from now on, and settle the difference for the rest of the period line by line
        (`apply_changes`). The one way a line changes: `change_lines` with one line, and a
        quantity change (`action_change_quantity`) is it with the product kept.

        Two seams for the app that sells the line, both on this model, so each module's
        override must check the line is its own and pass the rest to `super()`:

        * `_line_change_products(line)` — which products the line may change to;
        * `_deliver_line_change(line, product, quantity)` — return True to deliver the change
          first (a server resized, a workspace moved) and bill it once it has happened: the
          app then calls `change_line(..., delivered=True)`. Nothing is changed or billed
          meanwhile, so a change that never arrives costs nothing.

        Returns `apply_changes`'s outcome with `"pending"`: True when the app took the change
        on to deliver, else False (and on a Trial or Paused subscription, where the new line
        simply governs the next invoice, the billing keys are None)."""
        return await self.change_lines([(line, product, quantity)], delivered=delivered)

    async def change_lines(self, changes, delivered=False):
        """`change_line` for several lines at once — ``[(line, product, quantity), ...]`` —
        settled together, on one invoice or credit note. A line whose app delivers the change
        first is left to it (and billed when it arrives); the outcome's `pending` says so."""
        todo = []
        for line, product, quantity in await self._validated_line_changes(changes):
            if product != line.product_id or quantity != line.quantity:
                todo.append((line, product, quantity))
        idle = {"invoice": None, "credit_note": None, "charge": None}
        pending, changed = False, False
        for line, product, quantity in todo:
            if not delivered and await self._deliver_line_change(line, product, quantity):
                pending = True
                continue
            vals = {}
            if product != line.product_id:
                # The line becomes the new product: its unit, taxes, account and text are derived
                # again from it (the line's editable computes), and its price too unless the app
                # selling it prices it (`_line_change_price`).
                vals["product"] = product
                price = await self._line_change_price(line, product)
                if price is not None:
                    vals["unit_price"] = price
            if quantity != line.quantity:
                vals["quantity"] = quantity
            # Marked as this action's own write: an app that refuses a hand edit of what its line
            # sells (a server's size) lets the change it took part in through.
            await line.with_ctx(line_change=True).update(**vals)
            changed = True
        if not changed:
            return {**idle, "pending": pending}
        if self.state == "Active":
            return {**await self.apply_changes(), "pending": pending}
        await self.fetch_related("lines")
        await self._rebaseline_billing(self._lines_in_force())
        await self.save()
        return {**idle, "pending": pending}

    async def preview_line_change(self, line, product=None, quantity=None):
        """What `change_line` would bill now, without changing anything: the prorated amount
        due now (tax included; a credit when `is_credit`), and the subscription's recurring
        amount each period after. Worked out by the same steps the change takes — the lines as
        they would be (every line priced per unit, when its quantity moves), derived from their
        products as they would be on saving, prorated by `_proration_lines` — so the preview is
        the invoice."""
        changes = await self._validated_line_changes([(line, product, quantity)])
        await self.fetch_related("currency", "recurring_plan", "lines")
        afters = {l.id: await self._line_after_change(l, p, q) for l, p, q in changes}
        recurring = sum(afters[l.id].subtotal if l.id in afters else l.subtotal
                        for l in self._lines_in_force())
        result = {
            "amount_now": 0.0,
            "is_credit": False,
            "prorated": False,
            "new_recurring_amount": round_money(recurring, self.currency),
            "currency": currency_display_dict(self.currency),
            "interval": self._interval_label(self),
            "next_billing_date": self.current_period_end.isoformat() if self.current_period_end else None,
            "days_remaining": None,
        }
        self._with_date_labels(result)
        if self.state != "Active":
            return result
        mode = await get_model("Configuration").get_config("subscription_proration", self.company_id)
        span = await self._proration_span(mode)
        if not span:
            return result
        rows = {row.line_id: row for row in await get_model("SubscriptionBilledLine").filter(
            subscription=self.id, line__id__in=list(afters)).prefetch_related("taxes").all()}
        proration = []
        for line_id, after in afters.items():
            proration += await self._proration_lines(rows.get(line_id), after, span)
        total = round_money(await self._changes_total(proration), self.currency)
        result.update({"amount_now": abs(total), "is_credit": total < 0, "prorated": True,
                       "days_remaining": span["days"] if span["sign"] > 0 else None})
        return result

    async def _validated_line_changes(self, changes):
        """`changes` validated, with what a change of quantity on a line priced per unit implies:
        that quantity is the subscription's quantity, so every line priced per unit takes it —
        changing it on one changes it on all, settled together. (Their products stay.)"""
        out = []
        for line, product, quantity in changes:
            out.append(await self._validate_line_change(line, product, quantity))
        moved = next((q for line, _p, q in out if line.per_unit and q != line.quantity), None)
        if moved is not None:
            await self.fetch_related("lines")
            named = {line.id for line, _p, _q in out}
            for line, i in [(l, i) for i, (l, _p, _q) in enumerate(out) if l.per_unit]:
                out[i] = (line, out[i][1], moved)
            out += [(line, line.product_id, moved) for line in self.per_unit_lines()
                    if line.id not in named]
        return out

    async def _validate_line_change(self, line, product, quantity):
        """The line (a recurring line of this subscription), the product id and the quantity
        a change asks for — the line's own where not given. Refuses what cannot change."""
        if self.state not in ("Trial", "Active", "Paused"):
            raise UserError(t("This subscription can no longer be changed."))
        line_id = line.id if isinstance(line, Model) else line
        line = await get_model("SubscriptionLine").filter(
            id=line_id, subscription=self.id).first()
        if not line or line.charge_type != "Recurring":
            raise MissingError(t("That line is not a recurring line on this subscription."))
        if quantity is None:
            quantity = line.quantity
        if not math.isfinite(quantity) or quantity <= 0:
            raise UserError(t("Quantity must be greater than zero."))
        product = (product.id if isinstance(product, Model) else product) or line.product_id
        if product != line.product_id:
            allowed = await self._line_change_products(line)
            if not await get_model("ProductVariant").filter(Q(id=product) & allowed).exists():
                raise UserError(t("This line can't be changed to that product."))
        return line, product, quantity

    async def _line_change_products(self, line):
        """Which products `line` may change to, as a filter on ProductVariant. Any product
        that can be sold; an app narrows it to its own family (a server's sizes) — see
        `change_line`."""
        return Q(sale_allowed=True)

    async def _line_change_price(self, line, product):
        """The unit price `line` takes on changing to `product`, or None for the product's own
        price (as a new line of it would get: its price for this billing period, else its list
        price). An app whose price depends on more than the product answers it. See
        `change_line`. A product priced per period, but not for this subscription's period,
        cannot be sold on it: its list price would be a guess."""
        Price = get_model("SubscriptionPrice")
        if await Price.prices_of(product) and await Price.price_for(
                product, self.interval_count, self.interval_unit, self.currency,
                company_id=self.company_id) is None:
            variant = await get_model("ProductVariant").filter(id=product).first()
            raise UserError(t("{product} has no price for this subscription's billing period "
                              "({period}).", product=variant.display_name if variant else "",
                              period=self._interval_label(self)))
        return None

    async def _line_period_price(self, line, plan):
        """What `line` — one this subscription keeps when it moves to `plan`, which bills on a
        period of another length — costs per period of `plan`, or None when it has no answer:
        its product's price for that period, unless the line's price was set for it (by hand,
        or by the plan it came from). An app that prices its lines by more than their product
        answers for its own lines and passes the rest to `super()`."""
        if line.price_set or not line.product_id:
            return None
        await self.fetch_related("currency")
        return await get_model("SubscriptionPrice").price_for(
            line.product_id, plan.interval_count, plan.interval_unit, self.currency,
            company_id=self.company_id)

    def _changes_length(self, plan):
        """Whether `plan`'s billing period is another length than this subscription's."""
        return (max(1, self.interval_count), self.interval_unit) != \
            (max(1, plan.interval_count), plan.interval_unit)

    async def _deliver_line_change(self, line, product, quantity):
        """True when the app selling `line` delivers the change first and bills it with
        `change_line(..., delivered=True)` once it has happened. See `change_line`."""
        return False

    async def undone_if_declined(self, change):
        """Run `change` — an async callable that changes this subscription and returns the
        billing outcome (`change_line`'s or `apply_changes`'s) — and undo ALL of it when the
        card is declined for what it bills now. Returns the outcome; a declined one has
        `"charge": "Declined"` and nothing of it remains (no changed line, no invoice, no
        dunning step, no customer email).

        For a change the customer is making right now, on screen: they are told the card was
        declined and nothing changed, rather than being given what they did not pay for and
        chased for it afterwards. The attempt is not recorded here (the provider keeps it). A
        charge "In Flight" is never undone — the money may have moved, and the invoice it is
        linked to must stand; staff are told to check it (`_collect`)."""
        class _Declined(Exception):
            def __init__(self, outcome):
                self.outcome = outcome

        try:
            async with savepoint():
                outcome = await change()
                if (outcome or {}).get("charge") == "Declined":
                    raise _Declined(outcome)
        except _Declined as declined:
            return {**declined.outcome, "invoice": None, "credit_note": None}
        return outcome

    async def line_change_price(self, line, product, quantity=None):
        """What `line` would cost each period (net) as `product` at `quantity` (its own when
        not given), priced exactly as Change Line would price it."""
        line, product, quantity = await self._validate_line_change(line, product, quantity)
        after = await self._line_after_change(line, product, quantity)
        return after.subtotal

    async def line_change_choices(self, line):
        """What the CUSTOMER may change `line` to themselves (the portal's Change), or None when
        the line is not theirs to change:

            {"products": [{"product": <ProductVariant>, "unavailable": <reason or None>}, ...],
             "quantity": <bool>, "note": <text or None>}

        `products` starts with the line's own product; the others are what it may change to,
        an unavailable one with the reason, shown and not offered. `quantity` says whether the
        customer may change how many. `note` is said before a product change is confirmed, and
        `pending` once it has been taken on — an app that delivers the change first
        (`_deliver_line_change`) says what that means for them.

        The base offers a recurring line that sells a product and is not ending: its quantity,
        and the products its product lists as ones customers may switch to
        (`Product.subscription_switch_to`, `_customer_switch_ids`) that the line may change to
        at all (`_line_change_products`). A line selling no product is a charge the seller wrote by hand,
        and has no Change. The one answer for both the page (which lines show Change) and the
        routes (what a change may ask for). An app answers for its own lines: check the line
        is yours and pass the rest to `super()`, as for the other line-change hooks."""
        if self.state not in ("Trial", "Active", "Paused"):
            return None
        if line.charge_type != "Recurring" or line.cancel_at_period_end or not line.product_id:
            return None
        Variant = get_model("ProductVariant")
        current = await Variant.filter(id=line.product_id).first()
        if not current:
            return None
        offered = await self._customer_switch_ids(line)
        tiers = await Variant.filter(
            Q(id__in=sorted(offered)) & await self._line_change_products(line)
        ).order_by("id ASC").all() if offered else []
        # How many: a line priced per unit carries the subscription's quantity (and moving it
        # moves every such line), and a line added on its own has its own. A fixed fee from the
        # plan is not the customer's to multiply.
        quantity = line.per_unit or not line.source_plan_id
        if not tiers and not quantity:
            return None
        note = None
        if line.per_unit:
            await self.fetch_related("lines")
            if len(self.per_unit_lines()) > 1:
                note = t("The quantity is the subscription's: changing it here changes it on "
                         "every line sold by the unit.")
        return {
            "products": [{"product": v, "unavailable": None} for v in [current, *tiers]],
            "quantity": quantity,
            "note": note,
            "pending": None,
        }

    async def _customer_switch_ids(self, line):
        """The products (variants) a customer may swap `line` for themselves: what its product
        lists under Customers Can Switch To, less what the line already sells. Empty offers no
        swap. The one answer for every app's line Change (a server's sizes included)."""
        if not line.product_id:
            return set()
        variant = await get_model("ProductVariant").filter(id=line.product_id).prefetch_related(
            "product", "product__subscription_switch_to").first()
        if not variant or not variant.product:
            return set()
        return {v.id for v in variant.product.subscription_switch_to or []} - {variant.id}

    # ------------------------------------------------------------------ customer self-service
    # What the customer changes themselves (the portal) is held to what the seller offers —
    # plans a plan lists, products a product lists — and takes effect when nobody loses what
    # they paid for: a change that costs more starts now and the difference is charged for the
    # rest of the period; one that costs less starts when the period they paid for ends. A
    # subscription that is not billing (a trial, a pause) has nothing paid to protect, so its
    # change is made now. Staff changing a subscription in the back office choose for themselves.

    def _plans_offered_from(self, plans):
        """Of `plans` (the current plan's `switch_plans`), those this subscription's customer may
        switch to: active, priced in its currency (or in none), not the one it is on."""
        if self.state not in ("Trial", "Active", "Paused"):
            return []
        return [p for p in plans if p.active and p.id != self.recurring_plan_id
                and (not p.currency_id or p.currency_id == self.currency_id)]

    async def customer_plan_choices(self):
        """The plans the customer may switch this subscription to themselves (Change Plan), by
        name — the plans its plan lists under Customers Can Switch To (`_plans_offered_from`)."""
        await self.fetch_related("recurring_plan", "recurring_plan__switch_plans")
        plan = self.recurring_plan
        ids = [p.id for p in self._plans_offered_from(plan.switch_plans or [])] if plan else []
        if not ids:
            return []
        return await get_model("RecurringPlan").filter(id__in=ids).prefetch_related(
            "currency", "lines").order_by("name ASC").all()

    async def _customer_plan(self, new_plan_id):
        plan_id = new_plan_id.id if isinstance(new_plan_id, Model) else new_plan_id
        plan = next((p for p in await self.customer_plan_choices() if p.id == plan_id), None)
        if plan is None:
            raise UserError(t("This subscription can't be switched to that plan."))
        return plan

    async def _recurring_in_force_total(self):
        await self.fetch_related("lines")
        return sum(line.subtotal for line in self._lines_in_force())

    async def _customer_change_timing(self, recurring_after, period_days_after=None):
        """When a change the customer makes takes effect: "Now" when the subscription costs at
        least as much afterwards (by the day, so a move to a longer period compares fairly),
        else "At Period End". Not billing (a trial, a pause): "Now"."""
        if self.state != "Active":
            return "Now"
        days_now = self._period_days()
        after = recurring_after * days_now / (period_days_after or days_now)
        before = await self._recurring_in_force_total()
        return "Now" if round_money(after, self.currency) >= round_money(before, self.currency) \
            else "At Period End"

    async def _customer_plan_change(self, new_plan_id, quantity):
        """(plan, quantity, timing) for a plan change the customer asks for."""
        plan = await self._customer_plan(new_plan_id)
        plan, quantity = await self._validate_plan_change(plan.id, quantity, "Now")
        await self.fetch_related("currency", "recurring_plan", "lines")
        after, _ids = await self._lines_after_switch(plan, quantity)
        recurring = sum(l.subtotal for l in after if l.charge_type == "Recurring")
        return plan, quantity, await self._customer_change_timing(recurring, plan.period_days())

    async def customer_preview_plan_change(self, new_plan_id, quantity=None):
        """`preview_change` for a plan change the customer asks for, at the timing it would
        take (`timing` in the result)."""
        plan, quantity, timing = await self._customer_plan_change(new_plan_id, quantity)
        return {**await self.preview_change(plan.id, quantity=quantity, timing=timing),
                "timing": timing}

    async def customer_change_plan(self, new_plan_id, quantity=None):
        """Change plan as the customer asked (Change Plan): only to a plan offered, now when it
        costs more and at the end of the period when it costs less. `action_change_plan`'s
        outcome, with `timing`."""
        plan, quantity, timing = await self._customer_plan_change(new_plan_id, quantity)
        return {**await self.action_change_plan(plan.id, quantity=quantity, timing=timing),
                "timing": timing}

    async def _customer_line_change(self, line, product, quantity):
        """(changes, timing) for a line change the customer asks for — every line it moves (a
        quantity priced per unit moves them all), held to what the line's Change offers."""
        line_id = line.id if isinstance(line, Model) else line
        line = await get_model("SubscriptionLine").filter(id=line_id, subscription=self.id).first()
        if not line:
            raise MissingError(t("That line is not a recurring line on this subscription."))
        choices = await self.line_change_choices(line)
        if not choices:
            raise UserError(t("This line can't be changed."))
        current = line.product_id
        product = (product.id if isinstance(product, Model) else product) or current
        offered = {c["product"].id: c for c in choices["products"]}
        if product not in offered or (product != current and offered[product]["unavailable"]):
            raise UserError(t("Choose one of the options shown."))
        if not choices["quantity"]:
            quantity = line.quantity
        changes = await self._validated_line_changes([(line, product, quantity)])
        moved = [(l, p, q) for l, p, q in changes if p != l.product_id or q != l.quantity]
        if not moved:
            return changes, moved, None
        await self.fetch_related("currency", "recurring_plan", "lines")
        afters = {l.id: await self._line_after_change(l, p, q) for l, p, q in moved}
        recurring = sum(afters[l.id].subtotal if l.id in afters else l.subtotal
                        for l in self._lines_in_force())
        return changes, moved, await self._customer_change_timing(recurring)

    async def customer_preview_line_change(self, line, product=None, quantity=None):
        """`preview_line_change` for a line change the customer asks for, at the timing it
        would take (`timing`); one for the end of the period bills nothing now."""
        changes, _moved, timing = await self._customer_line_change(line, product, quantity)
        line, product, quantity = changes[0]
        result = await self.preview_line_change(line, product=product, quantity=quantity)
        result["timing"] = timing or "Now"
        if timing == "At Period End":
            result.update({"amount_now": 0.0, "is_credit": False, "prorated": False,
                           "days_remaining": None})
        result["takes_effect"] = (self.current_period_end.isoformat()
                                  if timing == "At Period End" and self.current_period_end else None)
        return self._with_date_labels(result)

    async def customer_change_line(self, line, product=None, quantity=None):
        """Change one line as the customer asked (the line's Change): what it offers, now when it
        costs more, at the end of the period when it costs less (kept on the lines it moves,
        `scheduled_product`/`scheduled_quantity`, made by `_apply_scheduled_line_changes`).
        Asking for what the line already sells drops a change waiting for the period end.
        `change_line`'s outcome, with `timing` and `scheduled` ("kept" when nothing moved)."""
        changes, moved, timing = await self._customer_line_change(line, product, quantity)
        idle = {"invoice": None, "credit_note": None, "charge": None, "pending": False}
        for l, _p, _q in changes:
            # A change now, or none at all, replaces one waiting for the period to end.
            if l.scheduled_product_id or l.scheduled_quantity is not None:
                await l.update(scheduled_product=None, scheduled_quantity=None)
        if not moved:
            return {**idle, "timing": None, "scheduled": False, "kept": True}
        if timing == "At Period End":
            for l, p, q in moved:
                await l.update(scheduled_product=p if p != l.product_id else None,
                               scheduled_quantity=q if q != l.quantity else None)
            return {**idle, "timing": timing, "scheduled": True, "kept": False}
        outcome = await self.change_lines(moved)
        return {**outcome, "timing": timing, "scheduled": False, "kept": False}

    async def _apply_scheduled_line_changes(self):
        """Make the line changes a customer scheduled for the end of the period, as it ends and
        before the next is billed — nothing prorated, the new lines start with the period. A
        line whose app delivers the change first (a server resized) is handed to it, and billed
        when it arrives (`_deliver_line_change`). Returns whether a line changed."""
        await self.fetch_related("lines")
        due = [l for l in self.lines or []
               if l.scheduled_product_id or l.scheduled_quantity is not None]
        changed = False
        for line in due:
            product = line.scheduled_product_id or line.product_id
            quantity = line.scheduled_quantity if line.scheduled_quantity is not None else line.quantity
            await line.update(scheduled_product=None, scheduled_quantity=None)
            if await self._deliver_line_change(line, product, quantity):
                continue
            vals = {}
            try:
                if product != line.product_id:
                    vals["product"] = product
                    price = await self._line_change_price(line, product)
                    if price is not None:
                        vals["unit_price"] = price
            except UserError as refused:
                # Checked when it was scheduled; a price removed since leaves the line as it is,
                # and staff are told rather than the renewal failing.
                await self._post_note(t("A change scheduled for {line} was not made: {reason}",
                                        line=line.description or "", reason=str(refused)))
                continue
            if quantity != line.quantity:
                vals["quantity"] = quantity
            if vals:
                await line.with_ctx(line_change=True).update(**vals)
                changed = True
        return changed

    async def _line_after_change(self, line, product, quantity):
        """`line` as it would be after the change, unsaved: a new product derives its price,
        unit, taxes, account and text exactly as saving it would (the line's computes), unless
        the app prices it (`_line_change_price`); the same product keeps the line's own."""
        after = await get_model("SubscriptionLine").new({
            "subscription": self.id,
            "sequence": line.sequence,
            "charge_type": "Recurring",
            "product": product,
            "quantity": quantity,
            "discount": line.discount,
            "source_plan": line.source_plan_id,
        })
        if product == line.product_id:
            await line.fetch_related("taxes", "uom", "account")
            after.description = line.description
            after.unit_price = line.unit_price
            after.uom = line.uom
            after.account = line.account
            after.taxes = list(line.taxes or [])
        else:
            price = await self._line_change_price(line, product)
            if price is not None:
                after.unit_price = price
        await after.compute_subtotal()
        return after

    async def preview_add_line(self, unit_price, quantity=1):
        """Preview the cost of adding a recurring add-on line mid-cycle — for a Stripe-grade
        confirmation before the customer commits. Returns the amount due NOW (prorated for the
        remaining days of the current period) and the recurring amount each period after. No side
        effects. Generic: any add-on (staging env, extra seats, storage) uses this."""
        await self.fetch_related("currency")
        amount = (unit_price or 0.0) * (quantity or 1)
        result = {
            "recurring_amount": amount,
            "amount_now": amount,
            "prorated": False,
            "currency_symbol": self.currency.symbol if self.currency else None,
            # The full display shape, so the preview island formats an amount the
            # same way the server-rendered plan price beside it was formatted.
            "currency": currency_display_dict(self.currency),
            "interval": f"{self.interval_count} {self.interval_unit}".strip()
            if self.interval_count else self.interval_unit,
            "next_billing_date": self.current_period_end.isoformat() if self.current_period_end else None,
            "days_remaining": None,
        }
        if amount and self.state == "Active" and self.current_period_start and self.current_period_end:
            today = await company_today(self.company_id)
            total = (self.current_period_end - self.current_period_start).days or 1
            remaining = max(0, (self.current_period_end - today).days)
            result["amount_now"] = round_money(amount * remaining / total, self.currency)
            result["prorated"] = True
            result["days_remaining"] = remaining
            result["period_days"] = total
        return result

    async def add_recurring_line(self, description, unit_price, quantity=1, product=None):
        """Add a recurring add-on line and, on an Active subscription, immediately raise the prorated
        charge for the current period (via action_apply_changes — auto-charges if a card is on file).
        Returns the created line. The generic commit paired with preview_add_line.

        `product` (a ProductVariant id) is what the line sells: it brings the line's taxes, income
        account and unit, and anything that reads the product off an invoice line (partner
        commission) sees it. The given description and price are kept over the product's."""
        SubscriptionLine = get_model("SubscriptionLine")
        vals = {"subscription": self.id, "description": description, "charge_type": "Recurring",
                "quantity": quantity, "unit_price": unit_price, "currency": self.currency_id}
        if product:
            vals["product"] = product
        line = (await SubscriptionLine.create([vals]))[0]
        if self.state == "Active":
            await self.apply_changes()
        return line

    # ------------------------------------------------------------------ changing plan
    PLAN_CHANGE_TIMINGS = ("Now", "At Period End")

    async def action_change_plan(self, new_plan_id, quantity=None, timing="Now"):
        """Move this subscription to another plan: its lines, its billing period, its tier.

        `quantity` (optional) is the new quantity of the plan's lines priced per unit
        (`per_unit`); without it they keep the customer's current one. `timing`:

        * **Now** — on the same billing period, the lines change and the difference for the
          rest of the period is billed line by line (`apply_changes`). On another billing
          period (or timing), the current period ends today: what is unused is credited (In
          Advance) or what was used is billed (In Arrears), line by line, and a period on the
          new plan starts today, billed as that plan bills (`_switch_period_now`).
        * **At Period End** — nothing changes or is billed now; the change is kept on the
          subscription (`scheduled_plan`) and made when the current period (or the trial) ends,
          before the next period is billed (`_apply_scheduled_plan`).

        How the lines change is `_switch_plan`. Returns `{"invoice", "credit_note", "charge",
        "scheduled"}` (the first three as `apply_changes`)."""
        new_plan, quantity = await self._validate_plan_change(new_plan_id, quantity, timing)
        idle = {"invoice": None, "credit_note": None, "charge": None}
        if timing == "At Period End":
            # Refused now, not when the period ends, if the switch cannot be made (a line with no
            # price for the new plan's period): nobody is there to see a refusal at renewal.
            await self._plan_switch(new_plan, quantity)
            await self.update(scheduled_plan=new_plan.id, scheduled_quantity=quantity)
            return {**idle, "scheduled": True}
        # A change made now replaces one that was waiting for the period to end.
        await self.update(scheduled_plan=None, scheduled_quantity=None)
        if self.state == "Active" and self._changes_period(new_plan):
            return {**await self._switch_period_now(new_plan, quantity), "scheduled": False}
        await self._switch_plan(new_plan, quantity)
        if self.state == "Active":
            return {**await self.apply_changes(), "scheduled": False}
        # A trial or a paused subscription is not billing: the new lines govern its next invoice.
        await self.fetch_related("lines")
        await self._rebaseline_billing(self._lines_in_force())
        await self.save()
        return {**idle, "scheduled": False}

    async def action_cancel_scheduled_plan(self):
        """Keep the current plan: drop a change scheduled for the end of the period."""
        for record in self:
            await record.update(scheduled_plan=None, scheduled_quantity=None)

    async def _validate_plan_change(self, new_plan_id, quantity, timing):
        """The plan and quantity a plan change asks for, or a refusal."""
        if self.state not in ("Trial", "Active", "Paused"):
            raise UserError(t("This subscription can no longer change plan."))
        if timing not in self.PLAN_CHANGE_TIMINGS:
            raise UserError(t("Choose when the plan changes: now, or at the end of the period."))
        plan_id = new_plan_id.id if isinstance(new_plan_id, Model) else new_plan_id
        await self.fetch_related("recurring_plan")
        new_plan = await get_model("RecurringPlan").filter(id=plan_id).prefetch_related(
            "lines", "currency").first()
        if not new_plan:
            raise MissingError(t("Plan not found."))
        if new_plan.currency_id and self.currency_id and new_plan.currency_id != self.currency_id:
            # Its prices are in another currency than this subscription is billed in.
            raise UserError(t("The {plan} plan is priced in {currency}, and this subscription is "
                              "billed in another currency.", plan=new_plan.name,
                              currency=new_plan.currency.name))
        if quantity is not None:
            if not math.isfinite(quantity) or quantity <= 0:
                raise UserError(t("Quantity must be greater than zero."))
            if not any(pl.per_unit and pl.charge_type == "Recurring" for pl in new_plan.lines or []):
                raise UserError(t("The {plan} plan has no line priced per unit, so it takes no "
                                  "quantity.", plan=new_plan.name))
        return new_plan, quantity

    def _changes_period(self, plan):
        """Whether moving to `plan` changes how long a period is or when it is billed — which
        cannot be prorated inside the current period, so the period ends instead."""
        other_length = (max(1, self.interval_count), self.interval_unit) != \
            (max(1, plan.interval_count), plan.interval_unit)
        return other_length or self.recurring_plan.billing_timing != plan.billing_timing

    async def _plan_switch(self, plan, quantity=None):
        """What putting this subscription on `plan` does to its lines, without doing it:
        ``{"keep": [(line, vals)], "create": [vals], "delete": [line]}``.

        * A recurring line from the current plan that sells a product the new plan also sells
          stays, rewritten from the new plan's line — its identity and billing history kept,
          and the discount negotiated on it too. Other lines from the current plan are removed,
          and the new plan's other lines added (adding one is what provisions what it sells).
          The bill is the difference either way (`_match_billed_lines`).
        * Lines priced per unit take `quantity`, else the customer's current per-unit quantity;
          fixed lines take the plan's.
        * A one-time line the customer has already been billed for is kept and not charged
          again; one not yet billed is replaced by the new plan's.
        * Lines added by hand (no source plan) stay. When `plan` bills on a period of another
          length they are repriced for it (`_line_period_price`) — ``"reprice": [(line, price)]``
          — and a line with no price for that period refuses the change, naming it: a price
          kept from another period would bill a month's price for a year."""
        await plan.fetch_related("lines")
        await self.fetch_related("lines", "tax_rule")
        by_order = lambda l: (l.sequence, l.id)
        lines = sorted(self.lines or [], key=by_order)
        if quantity is None:
            quantity = self.unit_quantity()
        from_plan = [l for l in lines if l.source_plan_id]
        unused = [l for l in from_plan if l.charge_type == "Recurring"]
        billed_once = [l for l in lines if l.charge_type == "One-Time" and l.is_billed]
        switch = {"keep": [], "create": [], "delete": [], "reprice": []}
        if self._changes_length(plan):
            unpriced = []
            for line in lines:
                if line.source_plan_id or line.charge_type != "Recurring" or line.cancel_at_period_end:
                    continue
                price = await self._line_period_price(line, plan)
                if price is None:
                    unpriced.append(line.description or "")
                else:
                    switch["reprice"].append((line, price))
            if unpriced:
                raise UserError(t_plural(
                    "{lines} has no price for {period}. Set its price for that billing period "
                    "first.",
                    "{lines} have no price for {period}. Set their prices for that billing "
                    "period first.",
                    count=len(unpriced), lines=summarize_list(unpriced),
                    period=self._interval_label(plan)))
        for pl in sorted(plan.lines or [], key=by_order):
            vals = await self._plan_line_vals(pl, plan)
            if pl.charge_type == "One-Time":
                if not any(self._sells_the_same(l, pl) for l in billed_once):
                    switch["create"].append(vals)
                continue
            if pl.per_unit and quantity is not None:
                vals["quantity"] = quantity
            line = next((l for l in unused if pl.product_id and l.product_id == pl.product_id), None)
            if line is None:
                switch["create"].append(vals)
                continue
            unused.remove(line)
            vals["discount"] = line.discount
            switch["keep"].append((line, vals))
        switch["delete"] = unused + [l for l in from_plan
                                     if l.charge_type == "One-Time" and not l.is_billed]
        return switch

    @staticmethod
    def _sells_the_same(line, plan_line):
        """Whether `line` sells what `plan_line` does: its product, or its text when neither has one."""
        if plan_line.product_id or line.product_id:
            return line.product_id == plan_line.product_id
        return (line.description or "") == (plan_line.description or "")

    async def _switch_plan(self, plan, quantity=None):
        """Put this subscription on `plan` (lines as `_plan_switch` says, then the plan itself)
        without billing anything. How this customer is billed — posting and charging on their
        own — is theirs, not the tier's: it stands. (The cadence follows the plan.)"""
        switch = await self._plan_switch(plan, quantity)
        cmds = [["delete", line.id] for line in switch["delete"]]
        cmds += [["edit", line.id, vals] for line, vals in switch["keep"]]
        cmds += [["create", vals] for vals in switch["create"]]
        if cmds:
            await self.with_ctx(line_change=True).update(lines=cmds)
        for line, price in switch["reprice"]:
            # The period's price, written for the line: whether its price is set stays as it was.
            await line.with_ctx(period_priced=True).update(unit_price=price)
        await self.update(recurring_plan=plan.id, auto_post=self.auto_post,
                          auto_charge=self.auto_charge)
        await self.fetch_related("recurring_plan", "lines")

    async def _lines_after_switch(self, plan, quantity=None):
        """The lines in force once on `plan` — recurring, and one-time not yet billed — the new
        ones unsaved (`_plan_switch`), and a map from
        each kept line's stand-in to its id — for a preview to take the change's own steps."""
        switch = await self._plan_switch(plan, quantity)
        Line = get_model("SubscriptionLine")
        Tax, UoM, Account = get_model("Tax"), get_model("UoM"), get_model("Account")
        gone = ({line.id for line in switch["delete"]} | {line.id for line, _ in switch["keep"]}
                | {line.id for line, _ in switch["reprice"]})
        repriced = []
        for line, price in switch["reprice"]:
            await line.fetch_related("taxes")
            repriced.append((line, {
                "product": line.product_id, "description": line.description,
                "charge_type": line.charge_type, "quantity": line.quantity, "uom": line.uom_id,
                "unit_price": price, "discount": line.discount, "account": line.account_id,
                "per_unit": line.per_unit, "source_plan": None, "sequence": line.sequence,
                "taxes": [["set", [tx.id for tx in (line.taxes or [])]]],
            }))
        # In force now and staying, plus the one-time lines a next invoice would bill.
        unbilled = [l for l in (self.lines or []) if l.charge_type == "One-Time" and not l.is_billed]
        after = [l for l in self._lines_in_force() + unbilled if l.id not in gone]
        ids = {}
        for line, vals in switch["keep"] + repriced + [(None, vals) for vals in switch["create"]]:
            fields = {k: v for k, v in vals.items() if k != "taxes"}
            stand_in = await Line.new({"subscription": self.id, **fields})
            # As written, not as the product would derive them: the plan's line says.
            stand_in.description = vals["description"]
            stand_in.quantity = vals["quantity"]
            stand_in.unit_price = vals["unit_price"]
            stand_in.discount = vals["discount"]
            stand_in.per_unit = vals["per_unit"]
            stand_in.uom = await UoM.filter(id=vals["uom"]).first() if vals["uom"] else None
            stand_in.account = (await Account.filter(id=vals["account"]).first()
                                if vals["account"] else None)
            tax_ids = vals["taxes"][0][1] if vals.get("taxes") else []
            stand_in.taxes = await Tax.filter(id__in=tax_ids).all() if tax_ids else []
            await stand_in.compute_subtotal()
            if line is not None:
                stand_in.cancel_at_period_end = line.cancel_at_period_end
                ids[id(stand_in)] = line.id
            if stand_in.charge_type == "Recurring" and not stand_in.cancel_at_period_end:
                after.append(stand_in)
            elif stand_in.charge_type == "One-Time":
                after.append(stand_in)
        return after, ids

    async def _period_split(self):
        """The part of the current period ended early by a change of billing period: the days
        left (In Advance, credited) or the days used (In Arrears, billed). Same shape as
        `_proration_span`, always counted forward. None when it is nothing."""
        start, end = self.current_period_start, self.current_period_end
        if not (start and end):
            return None
        total = max(1, (end - start).days)
        today = max(start, min(end, await company_today(self.company_id)))
        if self.recurring_plan.billing_timing == "In Arrears":
            span = {"start": start, "end": today, "days": (today - start).days, "of": total, "sign": 1}
        else:
            span = {"start": today, "end": end, "days": (end - today).days, "of": total, "sign": 1}
        return span if span["days"] > 0 else None

    async def _period_split_lines(self, plan, billed, span):
        """The document lines that end the current period early, one per line billed for it:
        the unused days credited (In Advance), or the used days billed (In Arrears)."""
        arrears = self.recurring_plan.billing_timing == "In Arrears"
        change = (t("used before the change to {plan}", plan=plan.name) if arrears
                  else t("unused after the change to {plan}", plan=plan.name))
        return [await self._proration_line(row, row.quantity, row.unit_price, row.discount,
                                           arrears, span, old=row, change=change)
                for row in sorted(billed, key=lambda r: (r.sequence, r.id))]

    async def _switch_period_now(self, plan, quantity=None):
        """Move an Active subscription to `plan`, whose period is another length (or billed at
        another time), from today: the current period ends today and is settled line by line
        (`_period_split_lines`), and the first period on the new plan starts today — billed now
        In Advance, at its end In Arrears. The credit is set against the new period's invoice."""
        await self.fetch_related("recurring_plan", "company", "currency", "lines")
        billed = await get_model("SubscriptionBilledLine").filter(
            subscription=self.id).prefetch_related("taxes").all()
        mrr_before = self._mrr_from_net(sum(row.subtotal for row in billed))
        outcome = {"invoice": None, "credit_note": None, "charge": None}
        span = await self._period_split()
        if span and billed:
            ending = await self._period_split_lines(plan, billed, span)
            for change in ending:
                change.pop("increase")
            arrears = self.recurring_plan.billing_timing == "In Arrears"
            outcome = await self._settle_proration(ending if arrears else [],
                                                   [] if arrears else ending, span)
        await self._switch_plan(plan, quantity)
        today = await company_today(self.company_id)
        if plan.billing_timing == "In Advance":
            self.next_invoice_date = today
            await self.save()
            inv = await self._bill_period(as_of=today)
            if inv is not None:
                outcome["invoice"] = inv
                outcome["charge"] = (await self._collect(inv) if inv.state == "Posted"
                                     else "Not Charged")
        else:
            self.current_period_start, self.current_period_end = plan.next_period(today)
            self.next_invoice_date = self.current_period_end
            await self.fetch_related("lines")
            await self._rebaseline_billing(self._lines_in_force())
            await self.save()
        await self.fetch_related("lines")
        mrr_after = self._mrr_from_net(sum(l.subtotal for l in self._lines_in_force()))
        if not money_is_zero(mrr_after - mrr_before, self.currency):
            event = "Expansion" if mrr_after > mrr_before else "Contraction"
            await self._log_mrr(event, mrr_before, mrr_after)
        return outcome

    async def _apply_scheduled_plan(self):
        """Make the plan change scheduled for the end of the period, as that period ends and
        before the next is billed: the lines change (`_switch_plan`) with nothing prorated, as
        the new plan starts with the period. Returns whether the plan changed. An app that has
        to deliver the change first (a server moved) overrides it."""
        if not self.scheduled_plan_id:
            return False
        await self.fetch_related("scheduled_plan")
        plan, quantity = self.scheduled_plan, self.scheduled_quantity
        self.scheduled_plan, self.scheduled_quantity = None, None
        await self.save()
        await self._switch_plan(plan, quantity)
        return True

    async def preview_change(self, new_plan_id, quantity=None, timing="Now"):
        """What `action_change_plan` would bill, without changing anything — worked out by the
        same steps, so the preview is the invoice: ``amount_now`` (tax included; a credit when
        `is_credit`), ``new_recurring_amount`` each period after (before tax), ``interval``,
        ``next_billing_date`` and ``takes_effect`` (when the new plan starts) — ISO dates, with
        ``next_billing_label``/``takes_effect_label`` in the reader's words."""
        return self._with_date_labels(await self._preview_change(new_plan_id, quantity, timing))

    @staticmethod
    def _with_date_labels(result):
        locale_tag = reader_locale_tag()
        for key in ("next_billing_date", "takes_effect"):
            iso = result.get(key)
            result[f"{key.removesuffix('_date')}_label"] = (
                format_date(datetime.fromisoformat(iso).date(), locale_tag) if iso else None)
        return result

    async def _preview_change(self, new_plan_id, quantity, timing):
        new_plan, quantity = await self._validate_plan_change(new_plan_id, quantity, timing)
        await self.fetch_related("currency", "recurring_plan", "lines")
        after, ids = await self._lines_after_switch(new_plan, quantity)
        recurring = [l for l in after if l.charge_type == "Recurring"]
        today = await company_today(self.company_id)
        result = {
            "amount_now": 0.0,
            "is_credit": False,
            "prorated": False,
            "new_recurring_amount": round_money(sum(l.subtotal for l in recurring), self.currency),
            "currency_symbol": self.currency.symbol if self.currency else None,
            "currency": currency_display_dict(self.currency),
            "interval": self._interval_label(new_plan),
            "next_billing_date": self.current_period_end.isoformat() if self.current_period_end else None,
            "takes_effect": today.isoformat(),
            "days_remaining": None,
        }
        if timing == "At Period End":
            starts = (self.trial_end_date if self.state == "Trial"
                      else self.current_period_end or self.next_invoice_date)
            result["takes_effect"] = starts.isoformat() if starts else None
            result["next_billing_date"] = result["takes_effect"]
            return result
        if self.state != "Active":
            return result
        billed = await get_model("SubscriptionBilledLine").filter(
            subscription=self.id).prefetch_related("taxes").all()
        if self._changes_period(new_plan):
            total = 0.0
            span = await self._period_split()
            if span and billed:
                arrears = self.recurring_plan.billing_timing == "In Arrears"
                total += await self._changes_total(await self._period_split_lines(new_plan, billed, span))
                result["days_remaining"] = None if arrears else span["days"]
            _start, end = new_plan.next_period(today)
            if new_plan.billing_timing == "In Advance":
                total += await self._lines_total(after)
                result["next_billing_date"] = end.isoformat()
            else:
                result["next_billing_date"] = end.isoformat()
            total = round_money(total, self.currency)
            result.update({"amount_now": abs(total), "is_credit": total < 0, "prorated": True})
            return result
        mode = await get_model("Configuration").get_config("subscription_proration", self.company_id)
        span = await self._proration_span(mode)
        if not span:
            return result
        pairs, _in_force = await self._match_billed_lines(billed, recurring, ids=ids)
        changes = []
        for old, new in pairs:
            changes += await self._proration_lines(old, new, span)
        total = round_money(await self._changes_total(changes), self.currency)
        result.update({"amount_now": abs(total), "is_credit": total < 0, "prorated": True,
                       "days_remaining": span["days"] if span["sign"] > 0 else None})
        return result

    @staticmethod
    def _interval_label(plan):
        """How often `plan` bills, in words ("every month", "every 3 months")."""
        count = max(1, plan.interval_count)
        unit = plan.interval_unit or "Month"
        if unit == "Day":
            return t_plural("every day", "every {count} days", count=count)
        if unit == "Week":
            return t_plural("every week", "every {count} weeks", count=count)
        if unit == "Year":
            return t_plural("every year", "every {count} years", count=count)
        return t_plural("every month", "every {count} months", count=count)

    async def _changes_total(self, changes):
        """What proration document lines `changes` come to, tax included, as their documents
        tax them: charges positive, credits negative."""
        Tax = get_model("Tax")
        total = 0.0
        for change in changes:
            tax_ids = await self._resolve_invoice_line_tax_ids(change["source"], None)
            taxes = await Tax.filter(id__in=tax_ids).all() if tax_ids else []
            amounts = await Tax.compute_line(taxes, change["quantity"], change["unit_price"],
                                             change["discount"], currency=self.currency)
            total += amounts["total"] if change["increase"] else -amounts["total"]
        return total

    async def _lines_total(self, lines):
        """What a period invoice of `lines` comes to, tax included (its one-time lines too)."""
        Tax = get_model("Tax")
        total = 0.0
        for line in lines:
            tax_ids = await self._resolve_invoice_line_tax_ids(line, None)
            taxes = await Tax.filter(id__in=tax_ids).all() if tax_ids else []
            amounts = await Tax.compute_line(taxes, line.quantity, line.unit_price, line.discount,
                                             currency=self.currency)
            total += amounts["total"]
        return total

    async def action_change_quantity(self, quantity, line=None):
        """Set the quantity a subscription is sold by — its users, licences, units — prorating the
        change. Every recurring line priced per unit (`per_unit`) takes it, together, and fixed
        fees stay as they are; `line` changes that one line instead. The vertical-neutral
        primitive: the UI labels it (the platform portal and Deploy say "Users"/"seats").

        It is `change_lines` with the products kept: prorated on an Active subscription, and
        governing the next invoice on a Trial or Paused one. Returns its outcome."""
        if quantity is None:
            raise UserError(t("Quantity must be greater than zero."))
        if line is not None:
            return await self.change_line(line, quantity=quantity)
        await self.fetch_related("lines")
        per_unit = self.per_unit_lines()
        if not per_unit:
            raise UserError(t("This subscription has no line priced per unit to change the "
                              "quantity of. Mark the line that is sold by the unit as Per Unit."))
        return await self.change_lines([(l, None, quantity) for l in per_unit])

    # ------------------------------------------------------------------ billing
    async def generate_invoice(self, as_of=None, final=False):
        """Create (and, per config, post + charge) the invoice for the current
        period, then advance the schedule. Returns the FinancialDocument.

        Operates on a single subscription — like ``PaymentToken.charge`` and
        ``FinancialDocument.post``, callers invoke it per record.

        Two phases, in this order on purpose: the period is billed and the schedule advanced and
        SAVED first, and only then is the card charged. A failure anywhere before the charge moves
        no money; a failure after it can no longer make the next run invoice — and charge — the
        same period again, which it could when the schedule advanced last."""
        inv = await self._bill_period(as_of=as_of, final=final)
        if inv is not None:
            await self._collect(inv)
        return inv

    async def _bill_period(self, as_of=None, final=False, deliver_later=False):
        """Bill the current period: the invoice is minted on the system's authority. It is
        the consequence of a billing run or a "Generate Now" a subscriptions manager may
        press, and invoices, journals and accounts are the books' — a subscriptions manager
        holds no rights on them (unelevated, Generate Now failed reading the journal)."""
        with elevate():
            return await self._bill_period_now(as_of=as_of, final=final,
                                               deliver_later=deliver_later)

    async def _bill_period_now(self, as_of=None, final=False, deliver_later=False):
        """Phase one of `generate_invoice`: the invoice for the period (posted per config), the
        one-time lines marked billed, and the schedule advanced — saved. Moves no money, so a
        scheduled run can roll it back whole under a savepoint.

        `deliver_later` leaves the invoice in draft whatever the plan says: a first period paid
        by a hold is posted when the service starts (`start_first_period`)."""
        if self.pending_start_invoice_id and not deliver_later:
            # The next period cannot be due before the first one has even begun.
            raise UserError(t("The first period has not started yet, so the next one cannot be "
                              "billed."))
        as_of = as_of or await company_today(self.company_id)
        await self.fetch_related(
            "lines", "contact", "company", "currency", "recurring_plan", "journal", "payment_token"
        )
        FinancialDocument = get_model("FinancialDocument")
        plan = self.recurring_plan
        if not final and plan.billing_timing == "In Advance":
            # The period about to be billed is the first with the lines the customer scheduled.
            await self._apply_scheduled_line_changes()
        if not final and plan.billing_timing == "In Advance" and await self._apply_scheduled_plan():
            # The period about to be billed is the first on the scheduled plan.
            plan = self.recurring_plan
            if plan.billing_timing == "In Arrears":
                # ...which bills at its end: it starts now and nothing is billed yet.
                start = self.next_invoice_date or self.current_period_start or as_of
                self.current_period_start, self.current_period_end = plan.next_period(start)
                self.next_invoice_date = self.current_period_end
                await self._rebaseline_billing(self._lines_in_force())
                await self.save()
                return None

        # Resolve the period this invoice covers. Invariant: current_period is the
        # period just invoiced (what the customer has paid for); next_invoice_date
        # is when the following invoice falls due. In Advance bills the period
        # beginning at next_invoice_date; In Arrears bills the current (consumed)
        # period whose end has arrived.
        if plan.billing_timing == "In Advance":
            cps = self.next_invoice_date or self.current_period_start or as_of
            cpe = plan.next_period(cps)[1]
        else:
            cps = self.current_period_start or as_of
            cpe = self.current_period_end or plan.next_period(cps)[1]
        self.current_period_start, self.current_period_end = cps, cpe

        billable = [
            line
            for line in (self.lines or [])
            # A line scheduled for cancellation at period end is not billed for the upcoming period;
            # cron_process_line_cancellations removes it (and the owning module tears down its
            # resource) once the paid-through period has elapsed.
            if not line.cancel_at_period_end
            and (line.charge_type == "Recurring" or (line.charge_type == "One-Time" and not line.is_billed))
        ]
        if not billable:
            # Nothing to bill this cycle; still advance the schedule.
            if not final:
                await self._roll_period()
            await self.save()
            return None

        journal = self.journal or await self._resolve_journal()
        if not journal:
            raise UserError(t("No billing journal is configured for subscriptions."))

        inv = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.contact.id,
            company=self.company.id,
            journal=journal.id,
            currency=self.currency.id if self.currency else None,
            payment_terms=self.payment_terms.id if self.payment_terms else None,
            # The subscription's rule: its lines' taxes were derived under it, and the
            # invoice must agree with what they charge.
            tax_rule=self.tax_rule_id,
            user=self.user.id if self.user else None,
            date=as_of,
            reference=self.code,
            subscription=self.id,
            # The period this invoice bills IS its supply period.
            supply_date=self.current_period_start,
            supply_end_date=self.current_period_end,
        )
        cmds = []
        for line in billable:
            account = await self._resolve_line_account(line)
            cmds.append(
                [
                    "create",
                    {
                        "product": line.product.id if line.product else None,
                        "description": line.description,
                        "quantity": line.quantity,
                        "uom": line.uom_id,
                        "unit_price": line.unit_price,
                        "discount": line.discount,
                        "account": account.id if account else None,
                    },
                ]
            )
        await inv.update(lines=cmds)

        # Resolve each invoice line's taxes. By default a line inherits its
        # subscription line's taxes; a bridge overrides `_resolve_invoice_line_tax_ids`
        # to apply a customer-specific treatment (e.g. EU reverse-charge zero-rating).
        await inv.fetch_related("lines")
        inv_lines = sorted(inv.lines, key=lambda l: l.id)
        for inv_line, sub_line in zip(inv_lines, billable):
            tax_ids = await self._resolve_invoice_line_tax_ids(sub_line, inv)
            await inv_line.update(taxes=[["set", tax_ids]])

        if self.auto_post and not deliver_later:
            await inv.post()

        # Refetch to read computed totals after posting.
        inv = await FinancialDocument.filter(id=inv.id).prefetch_related("currency").first()

        for line in billable:
            if line.charge_type == "One-Time":
                await line.update(is_billed=True)

        self.last_invoice_date = as_of
        # What this period is billed for: the baseline a change during it is prorated against.
        # In Advance this invoice bills the period about to run, so its lines are what a credit
        # in that period gives back. In Arrears it billed the period just ended: nothing of the
        # next one is billed yet.
        billed_by = {sub_line.id: ([inv_line.id] if plan.billing_timing == "In Advance" else [])
                     for inv_line, sub_line in zip(inv_lines, billable)
                     if sub_line.charge_type == "Recurring"}
        await self._rebaseline_billing([line for line in billable if line.charge_type == "Recurring"],
                                       billed_by=billed_by)
        if not final:
            await self._roll_period()
        await self.save()
        return inv

    async def _collect(self, inv):
        """Phase two of `generate_invoice`: charge the saved payment method for `inv`.

        Auto-charge on ⇒ a charge MUST be attempted. A missing or inactive payment method (e.g. a
        cardless trial reaching conversion) is a collection FAILURE, not a skip — it duns exactly
        like a decline, so the customer is prompted to add a card and the subscription lapses
        (Past Due → suspend → churn) if they never do. (auto_charge=False is invoice/manual pay: no
        charge here — cron_invoice_overdue catches non-payment.)

        A charge that RAISED is not a decline. If the attempt reached the provider (a transaction
        exists for the invoice that did not fail), the money may have moved: dunning would charge
        it again, so staff are told to check the provider instead.

        Credit the subscription holds (a posted credit note not yet used — a downgrade's
        proration) pays the invoice first, whatever the auto-charge setting, and only the rest
        is charged.

        Returns how the invoice was collected: "Paid by Credit", "Not Charged" (auto-charge is
        off), "Charged", "Declined" (dunning has started) or "In Flight"."""
        inv, paid_by_credit = await self._pay_from_credit(inv)
        if paid_by_credit:
            return "Paid by Credit"
        if not self.auto_charge:
            return "Not Charged"
        # Charging the card — and dunning when it fails (the customer's payment link, the failed
        # transaction) — is the CONSEQUENCE of confirming or renewing, not a window into Online
        # Payments: the renewal cron runs it elevated, and a subscriptions manager pressing Confirm
        # holds no payment rights. Unelevated, Confirm raised on the payment transaction and a
        # failed payment's email to the customer was refused. Nothing read here is shown to them.
        with elevate():
            await self.fetch_related("payment_token", "currency", "company")
            token = self.payment_token
            if not (token and token.state == "Active"):
                await self._run_dunning(inv)
                return "Declined"
            try:
                txn = await token.charge(inv.total_due, financial_document=inv, currency=self.currency)
            except ConfigurationError as exc:
                # Our payment setup was refused (the provider's credentials): the customer's
                # card was not tried, so they are not dunned. Staff fix it; the overdue sweep
                # and dunning pick the invoice up if it stays unpaid.
                await self._post_note(t(
                    "The automatic payment for {invoice} was not attempted: {error}",
                    invoice=inv.number or inv.reference or inv.id, error=_reason(exc)))
                return "Not Charged"
            except Exception as exc:
                logger.exception("Auto-charge failed for subscription %s", self.code)
                if await self._charge_in_flight(inv):
                    await self._post_note(t(
                        "The automatic payment for {invoice} reached the payment provider but could not "
                        "be recorded ({error}). Check the payment at the provider before charging again.",
                        invoice=inv.number or inv.reference or inv.id, error=_reason(exc)))
                    return "In Flight"
                await self._run_dunning(inv)
                return "Declined"
            if txn and txn.state in ("Captured", "Settling"):
                # Paying the new invoice is good standing only when nothing older is still owed:
                # a subscription in dunning stays there, and its retry collects the rest.
                in_dunning = self.billing_status in ("Past Due", "Suspended")
                if not (in_dunning and any(
                        other.id != inv.id for other in await self._unpaid_invoices())):
                    self.billing_status = "Current"
                    self.dunning_attempts = 0
                    await self.save()
                return "Charged"
            if txn and txn.state == "Pending":
                await self._post_note(t(
                    "The payment provider did not answer the automatic payment for {invoice}. "
                    "It is being checked with the provider; a retry sends the same payment again "
                    "and cannot charge twice.", invoice=inv.number or inv.reference or inv.id))
                return "In Flight"
            await self._run_dunning(inv)
            return "Declined"

    async def _pay_from_credit(self, inv):
        """Use this subscription's open credit on `inv` before any card is charged — the one
        answer for every path that charges an invoice (`_collect`, `_collect_unpaid`). Returns
        the invoice as it then stands, and whether the credit settled it, leaving nothing to
        charge. Safe to call again: credit already set against `inv` is no longer open, and an
        invoice already settled takes no more."""
        owed = inv.total_due
        inv = await self._apply_open_credits(inv)
        settled = inv.total_due != owed and (
            inv.total_due <= 0 or money_is_zero(inv.total_due, inv.currency))
        return inv, settled

    async def _apply_open_credits(self, inv):
        """Set this subscription's unused credit notes against `inv`, oldest first, as far as it
        is owed. Returns the invoice as it then stands. The credit is the customer's money: it
        is used before their card is charged, not left on a document nobody reads."""
        FinancialDocument = get_model("FinancialDocument")
        # On the system's authority, as the charge after it is: a subscriptions manager pressing
        # Confirm holds no rights on invoices.
        with elevate():
            inv = await FinancialDocument.filter(id=inv.id).prefetch_related("currency").first()
            if inv.type != "Customer Invoice" or inv.state != "Posted":
                return inv
            notes = await FinancialDocument.filter(
                Q(subscription__id=self.id) & Q(type="Credit Note") & Q(state="Posted")
                & Q(currency__id=inv.currency_id) & ~Q(payment_status="Paid")
            ).prefetch_related("currency").order_by("date ASC", "id ASC").all()
            for note in notes:
                if inv.total_due <= 0 or money_is_zero(inv.total_due, inv.currency):
                    break
                if note.total_due <= 0 or money_is_zero(note.total_due, note.currency):
                    continue
                wizard = await get_model("ApplyCreditWizard").new({
                    "target_document": inv.id,
                    "credit_document": note.id,
                    "amount": min(float(inv.total_due), float(note.total_due)),
                    "currency": inv.currency_id,
                })
                await wizard.action_confirm()
                inv = await FinancialDocument.filter(id=inv.id).prefetch_related("currency").first()
        return inv

    async def _charge_in_flight(self, inv):
        """Whether a charge for `inv` may already have taken money, so charging again risks
        charging twice: a transaction for it the provider has answered for — authorized, settling
        or captured — or one still Pending that was either answered (it carries the provider's
        reference) or is an off-session charge the provider never answered (a timeout). That one
        is being looked up by the reconciliation sweep, which settles it as paid or failed; until
        then neither a retry nor the subscription's credit touches the invoice."""
        if not inv:
            return False
        return await get_model("PaymentTransaction").filter(
            Q(financial_document=inv.id)
            & (Q(state__in=["Authorized", "Settling", "Captured", "Partially Refunded"])
               | (Q(state="Pending") & Q(gateway_reference__isnotnull=True) & ~Q(gateway_reference=""))
               | (Q(state="Pending") & Q(is_off_session=True)))
        ).exists()

    async def _post_note(self, text):
        """A note on the subscription's thread — where staff look for what happened to it."""
        env = env_ctx.get()
        await get_model("Message").create(
            content=text,
            model="Subscription",
            document=self.id,
            message_type="Note",
            author=env.user.contact if env.user else None,
        )

    async def _note_failure(cls, sub_id, text):
        """Record a scheduled job's failure on the subscription it failed for. Its own savepoint:
        the note must land even though the work it describes was rolled back."""
        try:
            async with savepoint():
                sub = await cls.filter(id=sub_id).first()
                if sub:
                    await sub._post_note(text)
        except Exception:
            logger.exception("Could not record a failure on subscription %s", sub_id)

    async def billing_job(self, activate_trial=False):
        """One subscription's scheduled billing — a background job, queued by
        `cron_generate_invoices` (or `cron_process_trials` with `activate_trial`).

        Bills the period and stops: the charge is a job of its own (`collect_job`), queued here
        for the invoice this transaction commits. A charge that died before committing then runs
        again against the same, committed invoice, and the provider's idempotency key — built from
        that invoice — keeps it from charging twice. Charged in the same transaction as the
        billing, a rollback re-made the invoice under a new id, and the retry was a new charge.

        Safe to run twice: a subscription no longer due is left alone. Every failure is written
        on the subscription."""
        cls = type(self)
        try:
            async with savepoint():
                sub = await cls.filter(id=self.id).first()
                if sub is None or not await sub._billing_due(activate_trial):
                    return None
                if activate_trial:
                    billing_now = await sub._activate_trial()
                    if not billing_now:
                        return None
                if sub.pause_at_period_end:
                    inv = await sub._enter_scheduled_pause()
                else:
                    inv = await sub._bill_period()
        except Exception as exc:
            logger.exception("Recurring invoice failed for subscription %s", self.id)
            await cls._note_failure(self.id, t(
                "Automatic invoicing failed and nothing was billed: {error}", error=_reason(exc)))
            return None
        if inv is not None:
            await enqueue(sub.collect_job, inv.id, key=_job_key(self.id), attempts=3)
        return inv

    async def _billing_due(self, activate_trial):
        """Whether the scheduled billing a job was queued for is still due."""
        if activate_trial:
            # A trial of a service that never started is not converted: nothing was delivered
            # to try (a bridge that sets the service up starts the trial when it does).
            return self.state == "Trial" and bool(self.trial_end_date) and \
                self.trial_end_date <= await company_today(self.company_id) \
                and await self._service_started()
        return (self.state == "Active" and self.billing_status != "Suspended"
                and not self.pending_start_invoice_id and bool(self.next_invoice_date)
                and self.next_invoice_date <= await company_today(self.company_id)
                # A service that never started renews nothing (one a bridge could not set up).
                and await self._service_started())

    async def collect_job(self, inv_id):
        """Charge for the invoice `billing_job` billed — a background job. Retried if the worker
        died mid-charge: the invoice is committed, so the charge keeps its idempotency key."""
        cls = type(self)
        inv = await get_model("FinancialDocument").filter(id=inv_id).prefetch_related("currency").first()
        if inv is None or inv.payment_status == "Paid" or await self._charge_in_flight(inv):
            return   # paid meanwhile, or a charge for it already reached the provider
        try:
            async with savepoint():
                sub = await cls.filter(id=self.id).first()
                await sub._collect(inv)
        except Exception as exc:
            logger.exception("Collecting the invoice failed for subscription %s", self.id)
            await cls._note_failure(self.id, t(
                "{invoice} was billed, but collecting the payment failed: {error}. Check the "
                "payment at the provider before charging again.",
                invoice=inv.number or inv.reference or inv.id, error=_reason(exc)))

    async def _roll_period(self):
        """After a period is billed: In Arrears, the period that just ended was the last on the
        old plan when a change is scheduled for its end, so the plan changes before the next
        period is set up (on the new plan's length). Then `_advance_schedule`."""
        if self.recurring_plan.billing_timing == "In Arrears" and \
                await self._apply_scheduled_line_changes():
            # The period just billed was the last on the lines as they were.
            await self._rebaseline_billing(self._lines_in_force())
        if self.recurring_plan.billing_timing == "In Arrears" and await self._apply_scheduled_plan():
            if self.recurring_plan.billing_timing == "In Advance":
                # The new plan is paid up front: its first period, starting now, is due now.
                self.next_invoice_date = self.current_period_end
                await self._rebaseline_billing(self._lines_in_force())
                return
            await self._rebaseline_billing(self._lines_in_force())
        self._advance_schedule()

    def _advance_schedule(self):
        """Set next_invoice_date after billing current_period. In Advance leaves
        current_period as the just-paid window (next bill due at its end); In
        Arrears rolls current_period to the next (being-consumed) window."""
        plan = self.recurring_plan
        if not plan:
            return
        if plan.billing_timing == "In Advance":
            self.next_invoice_date = self.current_period_end
        else:
            nps, npe = plan.next_period(self.current_period_end)
            self.current_period_start, self.current_period_end = nps, npe
            self.next_invoice_date = npe
        # Fixed-term expiry: once the next invoice would fall beyond the term end.
        if self.end_date and self.next_invoice_date and self.next_invoice_date > self.end_date:
            self._handle_term_end()

    def _handle_term_end(self):
        plan = self.recurring_plan
        policy = plan.renewal_policy if plan else "Auto-Renew"
        if policy == "Auto-Renew":
            # Extend the term by another full term.
            if plan.term_count:
                self.end_date = self.end_date + (self._relativedelta() * plan.term_count)
        elif policy == "Expire at Term End":
            self.state = "Closed"
            self.next_invoice_date = None
        # Manual Renewal: leave active, stop auto-billing past term.
        elif policy == "Manual Renewal":
            self.next_invoice_date = None

    async def _run_dunning(self, invoice):
        Configuration = get_model("Configuration")
        # Declared default 3; 0 is a real answer (suspend on the first failure).
        max_attempts = await Configuration.get_config(
            "subscription_dunning_max_attempts", self.company.id
        )
        self.dunning_attempts = (self.dunning_attempts) + 1
        self.last_dunning_date = datetime.now(timezone.utc)
        if self.dunning_attempts >= int(max_attempts):
            self.billing_status = "Suspended"
        else:
            self.billing_status = "Past Due"
        # Record the failure on the subscription's collaborate thread so staff
        # see the dunning history. A customer email would be sent by a messaging
        # integration; the note is the always-present audit trail.
        try:
            Message = get_model("Message")
            env = env_ctx.get()
            await Message.create(
                content=t(
                    "Automatic payment failed (attempt {n}). Billing status: {status}.",
                    n=self.dunning_attempts,
                    status=self.billing_status,
                ),
                model="Subscription",
                document=self.id,
                message_type="Note",
                author=env.user.contact if env.user else None,
            )
        except Exception:
            logger.exception("Dunning note failed for subscription %s", self.code)
        # Persist the attempt now so it accrues across retry-cron runs even when
        # the caller doesn't save afterwards. billing_status is dirty here, so save() forwards it to
        # update() — the seam a hosting/SaaS bridge reacts to for suspend-on-non-payment.
        await self.save()
        # Tell the CUSTOMER. Dunning used to record the failure only on the subscription's own
        # thread, which the customer never sees: an expired card, a decline or a bank asking for
        # approval all ran to suspension after the last retry without the one person who could fix
        # it being told. Its own savepoint and never raising: a failed email must not undo the
        # dunning step it reports, but it must not pass silently either.
        try:
            async with savepoint():
                await self._notify_payment_failed(invoice)
        except Exception as exc:
            logger.exception("Payment-failed email for subscription %s failed", self.code)
            await self._post_note(t(
                "The customer could not be emailed about the failed payment: {error}",
                error=_reason(exc)))

    async def _notify_payment_failed(self, invoice):
        """Email the customer that a payment failed: why, how much, a link to pay, what happens next.

        The link is the existing payment link for the invoice (reused while it is still valid), so
        the customer pays on a page where their bank can ask them to approve the charge or they can
        use another card — the two things an off-session retry can never do.
        """
        if not invoice:
            return
        await self.fetch_related("contact", "company", "currency")
        recipient = await self.contact.resolve_mail_recipient() if self.contact else None
        if not recipient or not recipient.email:
            await self._post_note(t(
                "A payment failed and the customer has no email address, so they have not been told."))
            return

        PaymentLink = get_model("PaymentLink")
        link = await PaymentLink.filter(
            financial_document=invoice.id, state="Active").order_by("id DESC").first()
        if link:
            valid, _reason_text = await link.is_valid()
            if not valid:
                link = None
        if not link:
            link = (await PaymentLink.create_for_document(invoice, expires_days=14))[0]

        failed = await get_model("PaymentTransaction").filter(
            financial_document=invoice.id, state="Failed").order_by("id DESC").first()

        template = await get_model("EmailTemplate").filter(
            identifier="subscription_payment_failed_template").first()
        if not template:
            raise ConfigurationError(
                "The payment-failed email template is missing. Update the Subscriptions app.")
        base_url = await get_app_config("base_url", self.company.id if self.company else None) or ""
        rendered = await template.render_template(
            template,
            "FinancialDocument",
            invoice.id,
            extra_context={
                "payment_url": link.get_payment_url(base_url),
                "document_number": invoice.number or "",
                "contact_name": recipient.name or "",
                "amount": invoice.total_due,
                "currency": currency_display_dict(self.currency) if self.currency else None,
                "reason": failed.error_message if failed else "",
                "suspended": self.billing_status == "Suspended",
            },
        )
        await get_model("Message").queue_email(
            author=None,
            contact_emails=[recipient.email],
            subject=rendered["subject"],
            body=rendered["content"],
            layout="Branded",
            company=self.company,
            model="FinancialDocument",
            document=invoice.id,
            contacts=[recipient],
        )

    def effective_trial_days(self):
        """The trial this subscription starts with: its own `trial_days` when set, else the plan's.

        The one answer to "how long is the trial?" — confirmation reads it, and so does anything
        that offers a trial (an invitation sets the subscription's own value)."""
        if self.trial_days is not None:
            return max(0, self.trial_days)
        plan = self.recurring_plan
        return max(0, plan.trial_days) if plan else 0

    async def _service_started(self) -> bool:
        """Whether what this subscription pays for has been delivered — the one answer every
        path that charges or chases it asks first: the renewal run, the payment retries, the
        overdue sweep and a customer's new card.

        A subscription that sells something set up after it is bought — a server, a workspace —
        answers through the bridge that sets it up: until it has started, nothing renews, no
        charge is retried and no unpaid invoice is chased, and a service that never starts is
        given back whole (`withdraw_first_period`). Everything else has started once it is
        confirmed. Bridges answer for their own subscriptions and pass the rest on (`super()`).
        """
        return True

    async def is_paid_through(self):
        """Whether the customer still has time they have paid for — or a trial — left to use.

        The one answer to "should cancelling cut them off now?", asked by every bridge that runs
        something for a subscription (SaaS workspaces, Deploy instances). Cancelling ends the
        relationship, not the period: someone who cancels on day five of a thirty-day trial, or
        mid-way through a paid month, keeps what they have until it ends, and `cron_close_churned`
        tears it down then. Only non-payment suspends early, through billing_status.
        """
        return bool(self.current_period_end
                    and self.current_period_end >= await company_today(self.company_id))

    # ------------------------------------------------------------------ crons
    async def cron_generate_invoices(cls):
        """Bill every active, non-suspended subscription due today or earlier: one job per
        subscription (`billing_job`), keyed on it. Returns how many it queued."""
        subs = await cls.filter(
            Q(state="Active")
            & Q(next_invoice_date__lte=D("today"))   # each subscription's company's today
            & ~Q(billing_status="Suspended")
            # A first period still waiting to start renews nothing (see start_first_period).
            & Q(pending_start_invoice__isnull=True)
        ).all()
        for sub in subs:
            await enqueue(sub.billing_job, key=_job_key(sub.id), attempts=3)
        return len(subs)

    async def cron_dunning_retry(cls):
        """Retry past-due charges; churn after retries are exhausted. One job per subscription
        (`dunning_job`), keyed on it: a retry charges a card. Returns how many it queued."""
        subs = await cls.filter(
            Q(state="Active") & Q(billing_status__in=["Past Due", "Suspended"])
        ).all()
        for sub in subs:
            await enqueue(sub.dunning_job, key=_job_key(sub.id), attempts=3)
        return len(subs)

    async def dunning_job(self):
        """One subscription's scheduled payment retry — a background job: it collects every
        unpaid invoice, oldest first (`_collect_unpaid`). Safe to run twice: the retry interval,
        the in-flight check and each charge's idempotency key stop a second charge, and an
        invoice already paid is no longer among the unpaid ones."""
        cls = type(self)
        sub_id = self.id
        Configuration = get_model("Configuration")
        now = datetime.now(timezone.utc)
        try:
            async with savepoint():
                sub = await cls.filter(id=sub_id).first()
                if sub is None or sub.state != "Active" or sub.billing_status not in ("Past Due", "Suspended"):
                    return
                if not await sub._service_started():
                    return   # nothing is chased for a service that never started
                await sub.fetch_related("company", "payment_token", "currency")
                # Both declare their defaults; a deliberate 0 is kept (retry on the next
                # run; suspend on the first failure).
                retry_days = await Configuration.get_config(
                    "subscription_dunning_retry_days", sub.company.id
                )
                max_attempts = int(
                    await Configuration.get_config(
                        "subscription_dunning_max_attempts", sub.company.id
                    )
                )
                if sub.last_dunning_date:
                    # A Datetime reads back from the database as naive UTC (only a value
                    # still in memory from this process carries its zone). Subtracting it
                    # from an aware `now` raised, and every retry after the first attempt
                    # failed — a declined renewal was never charged again or churned.
                    last = sub.last_dunning_date
                    if last.tzinfo is None:
                        last = last.replace(tzinfo=timezone.utc)
                    elapsed = (now - last).days
                    if elapsed < int(retry_days):
                        return
                # Every unpaid invoice, oldest first. With none — the customer paid, typically
                # through the link in the payment-failed email — it is paid up. That used to
                # fall through to dunning with no invoice, counting another failed attempt, and
                # churned a subscription whose customer had just paid.
                outcome, stopped_at = await sub._collect_unpaid()
                if outcome == "In Flight":
                    return
                if outcome == "Paid":
                    await sub._paid_up()
                else:
                    await sub._run_dunning(stopped_at)
                    if sub.dunning_attempts >= max_attempts:
                        reason = await get_model("SubscriptionCloseReason").filter(
                            code="non_payment"
                        ).first()
                        if reason:
                            sub.close_reason = reason
                        await sub.action_churn()
        except Exception as exc:
            logger.exception("Dunning retry failed for subscription %s", sub_id)
            await cls._note_failure(sub_id, t(
                "The scheduled payment retry failed and changed nothing: {error}", error=_reason(exc)))

    async def _unpaid_invoices(self):
        """Every posted invoice of this subscription still not paid, oldest first — what is
        owed, and the order it is collected in. Empty when the subscription is paid up."""
        return await get_model("FinancialDocument").filter(
            Q(subscription__id=self.id) & Q(type="Customer Invoice") & Q(state="Posted")
            & ~Q(payment_status="Paid")
        ).prefetch_related("currency").order_by("date ASC", "id ASC").all()

    async def _collect_unpaid(self):
        """Settle everything this subscription owes — every unpaid invoice, oldest first. The one
        collection for a retry, scheduled or asked for by a customer with a new card. Returns
        `(outcome, invoice)`: "Paid" (nothing is owed any more), "Declined" with the invoice the
        card was declined for, or "In Flight" with an invoice whose earlier attempt may already
        have taken the money (it is left alone; staff check the provider).

        Credit first, on every invoice, before any card is charged: the customer's credit pays
        their oldest debts whether or not the card works. Then each remainder is charged, oldest
        first, ONE CHARGE PER INVOICE rather than one combined charge: a charge
        (`PaymentToken.charge`) is a transaction for one document — it reconciles against that
        invoice, and its idempotency key is built from it, so a charge rolled back after the
        provider took the money replays instead of charging twice. A combined charge would belong
        to no invoice, have to be split across them by hand, and lose that key.

        A decline stops the run: the same card would decline the next invoice too, and the
        customer gets one email, not one per invoice. What was paid before it stays paid, and
        dunning carries on for the rest."""
        in_flight = None
        owed = []
        for inv in await self._unpaid_invoices():
            if await self._charge_in_flight(inv):
                # Not even credit: the attempt may already have paid it, and credit would pay
                # it twice.
                in_flight = in_flight or inv
                continue
            inv, paid_by_credit = await self._pay_from_credit(inv)
            if not paid_by_credit and inv.total_due > 0 and not money_is_zero(inv.total_due, inv.currency):
                owed.append(inv)
        for inv in owed:
            outcome = await self._charge_overdue(inv)
            if outcome == "In Flight":
                in_flight = in_flight or inv
            elif outcome == "Declined":
                return "Declined", inv
        if in_flight:
            return "In Flight", in_flight
        return "Paid", None

    async def _charge_overdue(self, open_inv):
        """Collect one overdue invoice, `open_inv`: "Paid by Credit", "Charged", "Declined", or
        "In Flight" when an attempt may already have taken the money (charging again risks
        charging twice; staff are told). A step of `_collect_unpaid`, which runs it for every
        unpaid invoice of the subscription.

        Credit the subscription holds is used first, as when the invoice was first collected —
        a credit raised while the invoice was unpaid (a downgrade during dunning) pays it down,
        and only the rest is charged. Not before an attempt in flight: that may already have
        paid it, and the credit would pay it twice."""
        await self.fetch_related("payment_token", "currency")
        token = self.payment_token
        if await self._charge_in_flight(open_inv):
            return "In Flight"
        open_inv, paid_by_credit = await self._pay_from_credit(open_inv)
        if paid_by_credit:
            return "Paid by Credit"
        if not (token and token.state == "Active"):
            return "Declined"
        try:
            txn = await token.charge(
                open_inv.total_due, financial_document=open_inv, currency=self.currency)
        except ConfigurationError as exc:
            # Our setup, not the customer's card: left alone, like a payment in flight, and
            # staff are told.
            await self._post_note(t(
                "The payment retry for {invoice} was not attempted: {error}",
                invoice=open_inv.number or open_inv.id, error=_reason(exc)))
            return "In Flight"
        except Exception as exc:
            logger.exception("Charge of the overdue invoice failed for subscription %s", self.code)
            if await self._charge_in_flight(open_inv):
                # Reached the provider: not a decline, and not to be retried.
                await self._post_note(t(
                    "The payment retry for {invoice} reached the payment provider but "
                    "could not be recorded ({error}). Check the payment at the provider "
                    "before charging again.",
                    invoice=open_inv.number or open_inv.id, error=_reason(exc)))
                return "In Flight"
            return "Declined"
        if txn and txn.state in ("Captured", "Settling"):
            return "Charged"
        # No answer from the provider: not a decline, and the next retry sends it again.
        return "In Flight" if txn and txn.state == "Pending" else "Declined"

    async def charge_overdue_now(self):
        """A customer saved a new card while their subscription is unpaid: charge what is owed at
        once instead of at the next scheduled retry, days later — every unpaid invoice, oldest first
        (`_collect_unpaid`). Returns True when it is paid up: each one charged, or settled by the
        subscription's credit, with nothing left owed.

        A decline here is not counted as a retry — the customer is present and was just told the
        card was accepted for saving. They are emailed why, as for a failed retry, and the page
        shows the payment still overdue."""
        unpaid = self.billing_status in ("Past Due", "Suspended")
        if not unpaid or self.state not in ("Active", "Cancelled"):
            return False
        if self.state == "Cancelled" and not await self._churned_unpaid():
            return False
        if not await self._service_started():
            return False
        outcome, stopped_at = await self._collect_unpaid()
        if outcome == "In Flight":
            return False
        if outcome == "Declined":
            # Told why, with the link to pay another way — the same email a failed retry sends.
            try:
                async with savepoint():
                    await self._notify_payment_failed(stopped_at)
            except Exception as exc:
                logger.exception("Payment-failed email for subscription %s failed", self.code)
                await self._post_note(t(
                    "The customer could not be emailed about the failed payment: {error}",
                    error=_reason(exc)))
            return False
        await self._paid_up()
        return True

    async def cron_invoice_overdue(cls):
        """Non-payment safety net: move an Active, currently-Current subscription into dunning when it
        has a posted invoice past its due date that isn't paid. Auto-charge subscriptions are driven
        straight from the charge result at invoice time; this covers `auto_charge=False` (invoice/PO
        customers, once past their agreed payment terms — `due_date` already reflects them) and any
        invoice that silently went unpaid. Once Past Due, `cron_dunning_retry` takes over (retries a
        card if one is on file, else escalates to churn) — so non-payment always leads somewhere
        instead of granting free service."""
        FinancialDocument = get_model("FinancialDocument")
        subs = await cls.filter(Q(state="Active") & Q(billing_status="Current")).all()
        for sub_id in [sub.id for sub in subs]:
            try:
                async with savepoint():
                    sub = await cls.filter(id=sub_id).first()
                    if not await sub._service_started():
                        continue   # an unpaid invoice for a service that never started is not chased
                    today = await company_today(sub.company_id)  # overdue on its company's day
                    overdue = await FinancialDocument.filter(
                        Q(subscription__id=sub.id)
                        & Q(type="Customer Invoice")
                        & Q(state="Posted")
                        & ~Q(payment_status="Paid")
                        & Q(due_date__lt=today)
                    ).order_by("date ASC").first()
                    if overdue:
                        await sub.fetch_related("company")
                        await sub._run_dunning(overdue)
            except Exception as exc:
                logger.exception("Overdue sweep failed for subscription %s", sub_id)
                await cls._note_failure(sub_id, t(
                    "Checking this subscription for overdue invoices failed: {error}", error=_reason(exc)))

    async def cron_process_trials(cls):
        """Activate expired trials, billing them: one job per trial (`billing_job`). Returns how
        many it queued."""
        # Trial expiry, on each trial's company's day.
        trials = await cls.filter(Q(state="Trial") & Q(trial_end_date__lte=D("today"))).all()
        for sub in trials:
            await enqueue(sub.billing_job, True, key=_job_key(sub.id), attempts=3)
        return len(trials)

    async def cron_remind_cardless_trials(cls):
        """Remind a trial with no card on file to add one before it ends.

        A card-less trial converts by charging a card it does not have, so without this the first
        the customer heard was the payment-failed email after conversion. Each reminder is sent once
        (`card_reminders_sent` counts them), only while there is still no card, and its own savepoint
        keeps one customer's failure from stopping the rest.
        """
        trials = await cls.filter(
            Q(state="Trial") & Q(auto_charge=True) & Q(payment_token__isnull=True)
            & Q(trial_end_date__gte=D("today"))
        ).all()
        sent = 0
        for sub_id in [sub.id for sub in trials]:
            try:
                async with savepoint():
                    sub = await cls.filter(id=sub_id).first()
                    today = await company_today(sub.company_id)
                    due = sum(1 for days in _CARD_REMINDER_DAYS
                              if sub.trial_end_date - timedelta(days=days) <= today)
                    if due <= sub.card_reminders_sent:
                        continue
                    await sub._send_add_card_reminder()
                    await sub.update(card_reminders_sent=due)
                    sent += 1
            except Exception as exc:
                logger.exception("Card reminder for subscription %s failed", sub_id)
                await cls._note_failure(sub_id, t(
                    "The reminder to add a card before the trial ends could not be sent: {error}",
                    error=_reason(exc)))
        return sent

    async def cron_remind_trials_before_charge(cls):
        """Tell a trial with a card on file, a few days before it ends, that the card will be
        charged — when, how much, and which card — while there is still time to cancel.

        A card trial converts silently otherwise: the first word the customer heard was the
        charge itself. Sent once (`charge_reminder_sent`), in its own savepoint, so one customer's
        failure never stops the rest.
        """
        trials = await cls.filter(
            Q(state="Trial") & Q(auto_charge=True) & Q(payment_token__isnull=False)
            & Q(charge_reminder_sent=False)
            & Q(trial_end_date__gte=D("today"))
            & Q(trial_end_date__lte=D("today", days=_CHARGE_REMINDER_DAYS))
        ).all()
        sent = 0
        for sub_id in [sub.id for sub in trials]:
            try:
                async with savepoint():
                    sub = await cls.filter(id=sub_id).first()
                    await sub._send_trial_charge_reminder()
                    await sub.update(charge_reminder_sent=True)
                    sent += 1
            except Exception as exc:
                logger.exception("Trial charge reminder for subscription %s failed", sub_id)
                await cls._note_failure(sub_id, t(
                    "The reminder that the trial's card will be charged could not be sent: {error}",
                    error=_reason(exc)))
        return sent

    async def _send_trial_charge_reminder(self):
        """The "your trial ends on …, we will charge … to your card" email."""
        await self.fetch_related("contact", "company", "recurring_plan", "currency", "payment_token")
        recipient = await self.contact.resolve_mail_recipient() if self.contact else None
        if not recipient or not recipient.email:
            await self._post_note(t(
                "This trial ends soon and the customer has no email address, so they have not been "
                "told when their card will be charged."))
            return
        template = await get_model("EmailTemplate").filter(
            identifier="subscription_trial_charge_template").first()
        if not template:
            raise ConfigurationError(
                "The trial charge reminder template is missing. Update the Subscriptions app.")
        base_url = await get_app_config("base_url", self.company.id if self.company else None) or ""
        rendered = await template.render_template(
            template,
            "Subscription",
            self.id,
            extra_context={
                "manage_url": f"{base_url.rstrip('/')}/portal/subscriptions/{self.id}",
                "contact_name": recipient.name or "",
                "trial_end": str(self.trial_end_date),
                "plan_name": self.recurring_plan.name if self.recurring_plan else "",
                "amount": await self._current_recurring_net(),
                "currency": currency_display_dict(self.currency) if self.currency else None,
                "card": self.payment_token.display_name if self.payment_token else "",
            },
        )
        await get_model("Message").queue_email(
            author=None,
            contact_emails=[recipient.email],
            subject=rendered["subject"],
            body=rendered["content"],
            layout="Branded",
            company=self.company,
            model="Subscription",
            document=self.id,
            contacts=[recipient],
        )

    async def _send_add_card_reminder(self):
        """The "add a payment method before the trial ends" email, linking to the portal's card page."""
        await self.fetch_related("contact", "company", "recurring_plan")
        recipient = await self.contact.resolve_mail_recipient() if self.contact else None
        if not recipient or not recipient.email:
            await self._post_note(t(
                "This trial has no card and the customer has no email address, so they have not been "
                "reminded to add one."))
            return
        template = await get_model("EmailTemplate").filter(
            identifier="subscription_trial_add_card_template").first()
        if not template:
            raise ConfigurationError(
                "The add-a-card reminder template is missing. Update the Subscriptions app.")
        base_url = await get_app_config("base_url", self.company.id if self.company else None) or ""
        rendered = await template.render_template(
            template,
            "Subscription",
            self.id,
            extra_context={
                "card_url": f"{base_url.rstrip('/')}/portal/subscriptions/{self.id}/update-card",
                "contact_name": recipient.name or "",
                "trial_end": str(self.trial_end_date),
                "plan_name": self.recurring_plan.name if self.recurring_plan else "",
            },
        )
        await get_model("Message").queue_email(
            author=None,
            contact_emails=[recipient.email],
            subject=rendered["subject"],
            body=rendered["content"],
            layout="Branded",
            company=self.company,
            model="Subscription",
            document=self.id,
            contacts=[recipient],
        )

    async def _activate_trial(self):
        """End an expired trial: the subscription becomes Active on today's period. Returns
        whether it bills now (In Advance) — In Arrears bills at the period's end instead."""
        today = await company_today(self.company_id)
        await self.fetch_related("recurring_plan")
        # A change scheduled for the end of the trial is made before the first period starts.
        await self._apply_scheduled_plan()
        plan = self.recurring_plan
        self.current_period_start = today
        _, self.current_period_end = plan.next_period(today)
        self.state = "Active"
        if plan.billing_timing == "In Advance":
            self.next_invoice_date = today
        else:
            self.next_invoice_date = self.current_period_end
        await self._set_end_date_from_term()
        await self.fetch_related("lines")
        await self._rebaseline_billing(self._lines_in_force())   # as on confirming
        await self.save()
        net = await self._current_recurring_net()
        await self._log_mrr("New", 0.0, self._mrr_from_net(net))
        return plan.billing_timing == "In Advance"

    # ------------------------------------------------------------------ navigation
    async def action_view_invoices(self):
        from fullfinity.engine.action_builder import get_action

        return await get_action(
            identifier="subscription_invoices_action",
            global_filter=f"Q(subscription__id={self.id})",
        )

    # ------------------------------------------------------------------ portal
    async def action_portal_cancel(self):
        """Portal: open the page where the customer confirms the cancellation — and, when their
        plan lets them, is offered a pause instead."""
        await self._assert_portal_self_service()
        return {"type": "url", "url": f"/portal/subscriptions/{self.id}/cancel"}

    async def portal_cancel(self):
        """Portal: customer cancels their own subscription. The portal route has
        already verified the record belongs to the caller's contact, so the
        state change runs elevated (the portal user has read-only ACL)."""
        await self._assert_portal_self_service()
        with elevate():
            # Inside the lift: a customer cannot read the close-reason catalogue, and looked up
            # before elevating it refused every portal cancellation with a server error.
            reason = await get_model("SubscriptionCloseReason").filter(
                code="customer_cancellation").first()
            if reason:
                self.close_reason = reason
                await self.save()
            await self.action_churn()
        return {"type": "notify", "color": "green", "message": t("Your subscription has been cancelled.")}

    async def action_portal_pause(self):
        """Portal: open the page where the customer chooses how long to pause for."""
        await self._assert_customer_may_pause()
        return {"type": "url", "url": f"/portal/subscriptions/{self.id}/pause"}

    async def portal_pause(self, periods):
        """Portal: the customer pauses for `periods` billing periods — no more than their plan
        allows. It starts when the period they paid for ends and resumes on its own."""
        await self._assert_customer_may_pause()
        allowed = self.recurring_plan.pause_max_periods
        try:
            periods = int(periods)
        except (TypeError, ValueError):
            periods = 0
        if periods < 1 or periods > allowed:
            raise UserError(t_plural("Choose a pause of {count} billing period.",
                                     "Choose a pause of 1 to {count} billing periods.", count=allowed))
        with elevate():
            await self.action_pause(periods=periods)

    async def _assert_customer_may_pause(self):
        """A customer pauses only a running subscription whose plan lets customers pause."""
        await self._assert_portal_self_service()
        with elevate():
            await self.fetch_related("recurring_plan")
        if not (self.state == "Active" and not self.pause_at_period_end
                and self.recurring_plan and self.recurring_plan.customer_pause):
            raise AccessError(t("This subscription cannot be paused."))

    async def action_portal_resume(self):
        """Portal: start a paused subscription again now, or keep one running that was set to
        pause at the end of its period."""
        await self._assert_portal_self_service()
        if not (self.state == "Paused" or self.pause_at_period_end):
            raise UserError(t("This subscription is not paused."))
        with elevate():
            await self.action_resume()
        return {"type": "notify", "color": "green", "reload": True,
                "message": t("Your subscription is running again.")}

    async def action_portal_update_payment_method(self):
        await self._assert_portal_self_service()
        return {"type": "url", "url": f"/portal/subscriptions/{self.id}/update-card"}

    async def action_portal_change_plan(self):
        await self._assert_portal_self_service()
        return {"type": "url", "url": f"/portal/subscriptions/{self.id}/change-plan"}

    async def action_portal_keep_current_plan(self):
        """Portal: the customer drops the plan change they scheduled for the end of the period."""
        await self._assert_portal_self_service()
        with elevate():
            await self.action_cancel_scheduled_plan()
        return {"type": "notify", "color": "green", "reload": True,
                "message": t("Your plan stays as it is.")}

    async def _assert_portal_self_service(self):
        # Default ON (the config field defaults True): block only when an admin
        # has explicitly turned self-service OFF. Unset (None) reads as enabled.
        await self.fetch_related("company")
        Configuration = get_model("Configuration")
        enabled = await Configuration.get_config(
            "subscription_portal_self_service", self.company.id if self.company else None
        )
        if enabled is False:
            raise AccessError(t("Self-service management is not enabled for your subscription."))

