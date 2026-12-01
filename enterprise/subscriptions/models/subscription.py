# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from datetime import datetime, timedelta, timezone

from dateutil.relativedelta import relativedelta

import math

from fullfinity.engine.base import *
from fullfinity.engine.utils import money_is_zero, round_money
from fullfinity.engine.template_compiler import currency_display_dict
from fullfinity.engine.context import env_ctx
from fullfinity.engine.logging import setup_logger

from .recurring_plan import DAYS_PER_MONTH, _UNIT_DAYS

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
        "condition": "Q(state__in=['Churned', 'Closed'])",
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

    # === Lifecycle vs. billing health — two orthogonal states ===
    state = Selection(
        choices=["Draft", "Trial", "Active", "Paused", "Churned", "Closed"],
        default="Draft",
        description="Status",
    )
    billing_status = Selection(
        choices=["Current", "Past Due", "Suspended"],
        default="Current",
        description="Billing Status",
        hint="Current = paid up; Past Due = a charge failed and is being retried; Suspended = retries exhausted",
    )

    # === Dates ===
    start_date = Date(description="Start Date")
    # Blank — not 0 — means "the plan's": 0 is a real answer (no trial), so the override has to be
    # able to say it as well as be absent.
    trial_days = Integer(
        nullable=True,
        description="Trial Days",
        hint="A trial length agreed for this subscription, such as one granted by an invitation. "
             "Leave blank to use the plan's.",
    )
    trial_end_date = Date(description="Trial End")
    # How many "add a card before your trial ends" reminders a card-less trial has been sent, so the
    # daily run sends each one once. See cron_remind_cardless_trials.
    card_reminders_sent = Integer(default=0, description="Card Reminders Sent", readonly=True)
    # Whether a trial with a card has been told, before it ends, when its card will be charged and
    # how much. Separate from `card_reminders_sent`: a card added after a card-less reminder must
    # still be warned before the charge. See cron_remind_trials_before_charge.
    charge_reminder_sent = Boolean(default=False, description="Charge Reminder Sent", readonly=True)
    current_period_start = Date(description="Current Period Start")
    current_period_end = Date(description="Current Period End")
    next_invoice_date = Date(description="Next Invoice", index=True)
    last_invoice_date = Date(description="Last Invoice")
    end_date = Date(description="End Date", hint="Fixed-term end; blank for open-ended")
    churn_date = Date(description="Churn Date")
    # Whether a subscription churned for non-payment has been told when it will close, so the daily
    # run tells it once. See cron_close_churned.
    close_notice_sent = Boolean(default=False, description="Closing Notice Sent", readonly=True)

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
    )

    # === Dunning ===
    dunning_attempts = Integer(default=0, description="Dunning Attempts")
    last_dunning_date = Datetime(description="Last Dunning Attempt")

    # Recurring net currently paid-for through current_period_end. Comparing the
    # live recurring net against this figure is how mid-cycle upgrades/downgrades
    # are detected and prorated.
    billed_recurring_net = Monetary(
        default=0.0,
        description="Billed Base",
        currency_field="currency",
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
        TaxRule = get_model("TaxRule")
        for pl in sorted(plan.lines or [], key=lambda l: (l.sequence, l.id)):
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
                "source_plan": plan.id,
            }
            applied = await TaxRule.applied_taxes(
                pl.taxes, self.tax_rule,
                product=pl.product.product if pl.product else None,
            )
            vals["taxes"] = [["set", [tx.id for tx in applied]]]
            cmds.append(["create", vals])
        return cmds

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
            record.next_invoice_amount = 0.0 if record.state in ("Churned", "Closed") else upcoming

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
                await record.save()
                net = await record._current_recurring_net()
                await record._log_mrr("New", 0.0, record._mrr_from_net(net))
                if plan.billing_timing == "In Advance":
                    await record.generate_invoice()

    async def _set_end_date_from_term(self):
        plan = self.recurring_plan
        if plan and plan.term_count and plan.term_count > 0:
            self.end_date = self.start_date + (self._relativedelta() * plan.term_count)

    async def action_pause(self):
        for record in self:
            if record.state != "Active":
                raise UserError(t("Only active subscriptions can be paused."))
            mrr_before = record.mrr
            record.state = "Paused"
            await record.save()
            await record._log_mrr("Contraction", mrr_before, 0.0)

    async def action_resume(self):
        for record in self:
            if record.state != "Paused":
                raise UserError(t("Only paused subscriptions can be resumed."))
            # Shift the next invoice date forward so the paused span isn't billed.
            today = await company_today(record.company_id)
            if record.next_invoice_date and record.next_invoice_date < today:
                record.next_invoice_date = today
            record.state = "Active"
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
            if record.state in ("Churned", "Closed"):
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
            record.state = "Churned"
            record.churn_date = await company_today(record.company_id)
            record.next_invoice_date = None
            await record.save()
            await record._log_mrr("Churn", mrr_before, 0.0)

    async def action_close(self):
        """Final termination. Reachable from Active (immediate close) OR from Churned (the normal
        path: churn keeps the resource during the paid-through window, then close finalizes it at
        period end — the `cron_close_churned` transition). Only a re-close is refused."""
        for record in self:
            if record.state == "Closed":
                raise UserError(t("This subscription is already ended."))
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
        resource. The line was already excluded from the renewal invoice (see generate_invoice)."""
        SubscriptionLine = get_model("SubscriptionLine")
        lines = await SubscriptionLine.filter(
            Q(cancel_at_period_end=True)
            & Q(cancel_effective_date__lte=D("today"))   # each line's company's today
            & Q(subscription__state__in=["Active", "Paused"])
        ).all()
        removed = 0
        for line_id, sub_id in [(line.id, line.subscription_id) for line in lines]:
            try:
                async with savepoint():
                    line = await SubscriptionLine.filter(id=line_id).first()
                    await line.delete()
                removed += 1
            except Exception as exc:
                logger.exception("Removing cancelled line %s failed", line_id)
                await cls._note_failure(sub_id, t(
                    "A line cancelled at the end of its period could not be removed, so what it "
                    "provides is still running: {error}", error=_reason(exc)))
        return removed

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
        """
        subs = await cls.filter(Q(state="Churned")).all()
        Configuration = get_model("Configuration")
        closed = 0
        for sub_id in [sub.id for sub in subs]:
            try:
                async with savepoint():
                    sub = await cls.filter(id=sub_id).first()
                    today = await company_today(sub.company_id)
                    if await sub._churned_unpaid():
                        days = int(await Configuration.get_config(
                            "subscription_close_unpaid_days", sub.company_id) or 30)
                        closes_on = (sub.churn_date or today) + timedelta(days=days)
                        if today < closes_on:
                            if not sub.close_notice_sent and today >= closes_on - timedelta(
                                    days=_CLOSE_NOTICE_DAYS):
                                await sub._send_unpaid_closing_notice(closes_on)
                                await sub.update(close_notice_sent=True)
                            continue
                    elif sub.current_period_end and sub.current_period_end >= today:
                        continue
                    await sub.action_close()
                closed += 1
            except Exception as exc:
                logger.exception("Auto-close of churned subscription %s failed", sub_id)
                await cls._note_failure(sub_id, t(
                    "Closing this churned subscription failed, so its service is still provided: "
                    "{error}", error=_reason(exc)))
        return closed

    async def _churned_unpaid(self):
        """Churned because payment retries ran out, rather than cancelled by the customer."""
        if self.state != "Churned" or not self.close_reason_id:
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
        await self.fetch_related("contact", "company", "currency")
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
        """Apply mid-cycle line edits with proration. Compares the live
        recurring net against the amount already billed for this period and
        raises a proration invoice (upgrade) or credit note (downgrade) for the
        unused fraction, then rebaselines MRR."""
        for record in self:
            if record.state != "Active":
                raise UserError(t("Changes can only be prorated on an active subscription."))
            await record.fetch_related("recurring_plan", "company", "currency")
            Configuration = get_model("Configuration")
            mode = await Configuration.get_config("subscription_proration", record.company.id) or "Prorate"

            new_net = await record._current_recurring_net()
            old_net = record.billed_recurring_net
            # Derive the movement from the previously-billed baseline, NOT
            # record.mrr — by now the edited lines have already recomputed mrr to
            # the new value, so reading it here would show no movement.
            mrr_before = record._mrr_from_net(old_net) if record.state == "Active" else 0.0

            if mode == "Prorate" and record.current_period_start and record.current_period_end:
                today = await company_today(record.company_id)
                total_days = (record.current_period_end - record.current_period_start).days or 1
                remaining = max(0, (record.current_period_end - today).days)
                frac = remaining / total_days
                delta = (new_net - old_net) * frac
                if not money_is_zero(delta, record.currency):
                    if delta > 0:
                        await record._generate_adjustment_invoice(delta, credit=False)
                    else:
                        await record._generate_adjustment_invoice(-delta, credit=True)

            record.billed_recurring_net = new_net
            await record.save()
            # Recompute MRR from the new lines.
            await record.fetch_related("lines")
            mrr_after = record._mrr_from_net(new_net) if record.state == "Active" else 0.0
            if not money_is_zero(mrr_after - mrr_before, record.currency):
                event = "Expansion" if mrr_after > mrr_before else "Contraction"
                await record._log_mrr(event, mrr_before, mrr_after)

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
            await self.action_apply_changes()
        return line

    async def preview_change(self, new_plan_id, quantity=None):
        """Stripe-grade preview of a plan/quantity change BEFORE the customer commits: the prorated
        amount due now (a charge on an upgrade, a credit on a downgrade) for the remaining period,
        and the new recurring amount each period after. No side effects — mirrors the proration
        action_change_plan → action_apply_changes performs, without mutating anything."""
        RecurringPlan = get_model("RecurringPlan")
        new_plan = await RecurringPlan.filter(id=new_plan_id).prefetch_related("lines").first()
        if not new_plan:
            raise MissingError(t("Plan not found."))
        await self.fetch_related("currency")

        # New recurring net at the requested quantity: the plan's recurring total, with the primary
        # recurring line's subtotal scaled to the new quantity (subtotal already folds in discount).
        recurring_lines = sorted(
            [l for l in (new_plan.lines or []) if l.charge_type == "Recurring"],
            key=lambda l: (l.sequence, l.id))
        new_net = new_plan.recurring_total
        if quantity is not None and (not math.isfinite(quantity) or quantity <= 0):
            raise UserError(t("Quantity must be greater than zero."))
        if quantity and recurring_lines:
            primary = recurring_lines[0]
            base_q = primary.quantity or 1
            new_net = new_net - primary.subtotal + primary.subtotal * (quantity / base_q)

        old_net = self.billed_recurring_net if self.billed_recurring_net is not None \
            else await self._current_recurring_net()
        delta = new_net - old_net

        result = {
            "new_recurring_amount": round_money(new_net, self.currency),
            "amount_now": 0.0,
            "is_credit": False,
            "prorated": False,
            "currency_symbol": self.currency.symbol if self.currency else None,
            # The full display shape, so the preview island formats an amount the
            # same way the server-rendered plan price beside it was formatted.
            "currency": currency_display_dict(self.currency),
            "interval": f"{new_plan.interval_count} {new_plan.interval_unit}".strip()
            if new_plan.interval_count else new_plan.interval_unit,
            "next_billing_date": self.current_period_end.isoformat() if self.current_period_end else None,
            "days_remaining": None,
        }
        if self.state == "Active" and self.current_period_start and self.current_period_end:
            today = await company_today(self.company_id)
            total = (self.current_period_end - self.current_period_start).days or 1
            remaining = max(0, (self.current_period_end - today).days)
            prorated = round_money(delta * remaining / total, self.currency)
            result["amount_now"] = abs(prorated)
            result["is_credit"] = prorated < 0
            result["prorated"] = True
            result["days_remaining"] = remaining
        return result

    async def action_change_plan(self, new_plan_id, quantity=None):
        """Switch the subscription to a different plan (tier): re-snapshot that
        plan's lines, adopt its cadence, and — if Active — prorate the price
        difference for the remaining period. `quantity` (optional) overrides the
        seat count on the primary recurring line."""
        if self.state not in ("Trial", "Active", "Paused"):
            raise UserError(t("This subscription can no longer change plan."))
        RecurringPlan = get_model("RecurringPlan")
        new_plan = await RecurringPlan.filter(id=new_plan_id).first()
        if not new_plan:
            raise MissingError(t("Plan not found."))

        # Adopt the new plan's lines + cadence.
        await self._snapshot_lines_from_plan(new_plan)
        if quantity is not None:
            if not math.isfinite(quantity) or quantity <= 0:
                raise UserError(t("Quantity must be greater than zero."))
            await self.fetch_related("lines")
            for line in sorted(self.lines or [], key=lambda l: (l.sequence, l.id)):
                if line.charge_type == "Recurring":
                    await line.update(quantity=quantity)
                    break
        # The cadence follows the new plan (compute_from_plan). How this customer is billed
        # — posting and charging on their own — is theirs, not the tier's: it stands.
        await self.update(
            recurring_plan=new_plan.id,
            auto_post=self.auto_post,
            auto_charge=self.auto_charge,
        )

        # Prorate the swap only if it's live and mid-period; otherwise the new
        # plan simply governs the next (or first, for a trial) invoice.
        if self.state == "Active":
            await self.action_apply_changes()
        else:
            self.billed_recurring_net = await self._current_recurring_net()
            await self.save()

    async def action_change_quantity(self, quantity, line=None):
        """Set the quantity on a recurring line, prorating the change.

        The vertical-neutral "change quantity" primitive: adjust how many units of
        a recurring line are billed without hand-editing the line grid. It stays
        deliberately generic — the UI labels it (the platform portal and Deploy
        call it "Users"/"seats"); the subscription itself has no seat concept.

        ``line`` selects which recurring line to resize; it defaults to the
        primary (lowest-sequence) recurring line, which is the single-line case
        every quantity-priced plan has. On an Active subscription the mid-cycle
        difference is prorated (an upgrade invoice or a credit note); on a Trial
        or Paused one the new quantity simply governs the next invoice.
        """
        if quantity is None or not math.isfinite(quantity) or quantity <= 0:
            raise UserError(t("Quantity must be greater than zero."))
        if self.state not in ("Trial", "Active", "Paused"):
            raise UserError(t("This subscription's quantity can no longer be changed."))

        await self.fetch_related("lines")
        recurring = sorted(
            [l for l in (self.lines or []) if l.charge_type == "Recurring"],
            key=lambda l: (l.sequence, l.id),
        )
        if not recurring:
            raise UserError(t("This subscription has no recurring line to resize."))

        if line is not None:
            line_id = line.id if isinstance(line, Model) else line
            target = next((l for l in recurring if l.id == line_id), None)
            if not target:
                raise MissingError(t("That line is not a recurring line on this subscription."))
        else:
            target = recurring[0]

        if target.quantity == quantity:
            return  # no-op — nothing to prorate

        await target.update(quantity=quantity)

        # Same settlement as a plan change: prorate when live, else rebaseline so
        # the next invoice bills the new quantity.
        if self.state == "Active":
            await self.action_apply_changes()
        else:
            self.billed_recurring_net = await self._current_recurring_net()
            await self.save()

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

    async def _bill_period(self, as_of=None, final=False):
        """Bill the current period: the invoice is minted on the system's authority. It is
        the consequence of a billing run or a "Generate Now" a subscriptions manager may
        press, and invoices, journals and accounts are the books' — a subscriptions manager
        holds no rights on them (unelevated, Generate Now failed reading the journal)."""
        with elevate():
            return await self._bill_period_now(as_of=as_of, final=final)

    async def _bill_period_now(self, as_of=None, final=False):
        """Phase one of `generate_invoice`: the invoice for the period (posted per config), the
        one-time lines marked billed, and the schedule advanced — saved. Moves no money, so a
        scheduled run can roll it back whole under a savepoint."""
        as_of = as_of or await company_today(self.company_id)
        await self.fetch_related(
            "lines", "contact", "company", "currency", "recurring_plan", "journal", "payment_token"
        )
        FinancialDocument = get_model("FinancialDocument")
        plan = self.recurring_plan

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
                self._advance_schedule()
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

        if self.auto_post:
            await inv.post()

        # Refetch to read computed totals after posting.
        inv = await FinancialDocument.filter(id=inv.id).prefetch_related("currency").first()

        for line in billable:
            if line.charge_type == "One-Time":
                await line.update(is_billed=True)

        self.last_invoice_date = as_of
        self.billed_recurring_net = await self._current_recurring_net()
        if not final:
            self._advance_schedule()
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
        it again, so staff are told to check the provider instead."""
        if not self.auto_charge:
            return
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
                return
            try:
                txn = await token.charge(inv.total_due, financial_document=inv, currency=self.currency)
            except Exception as exc:
                logger.exception("Auto-charge failed for subscription %s", self.code)
                if await self._charge_in_flight(inv):
                    await self._post_note(t(
                        "The automatic payment for {invoice} reached the payment provider but could not "
                        "be recorded ({error}). Check the payment at the provider before charging again.",
                        invoice=inv.number or inv.reference or inv.id, error=_reason(exc)))
                    return
                await self._run_dunning(inv)
                return
            if txn and txn.state in ("Captured", "Settling"):
                self.billing_status = "Current"
                self.dunning_attempts = 0
                await self.save()
            else:
                await self._run_dunning(inv)

    async def _charge_in_flight(self, inv):
        """Whether a charge for `inv` may already have taken money, so charging again risks
        charging twice: a transaction for it the provider has answered for — authorized, settling
        or captured, or still Pending but carrying the provider's reference. A Pending one with no
        reference never got an answer from the provider (the attempt raised before it), and is a
        failed attempt like a decline."""
        if not inv:
            return False
        return await get_model("PaymentTransaction").filter(
            Q(financial_document=inv.id)
            & (Q(state__in=["Authorized", "Settling", "Captured"])
               | (Q(state="Pending") & Q(gateway_reference__isnotnull=True) & ~Q(gateway_reference="")))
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

    async def _run_billing(cls, sub_id, activate_trial=False):
        """One subscription's scheduled billing, for the crons. The billing phase runs under a
        savepoint — it either lands whole or leaves nothing, and a failure cannot poison the
        transaction for the subscriptions after it. The charge runs under its OWN savepoint,
        after the billing landed: rolling the charge back must never take the advanced
        schedule with it. Every failure is written on the subscription."""
        inv = None
        try:
            async with savepoint():
                sub = await cls.filter(id=sub_id).first()
                if activate_trial:
                    billing_now = await sub._activate_trial()
                    if not billing_now:
                        return None
                inv = await sub._bill_period()
        except Exception as exc:
            logger.exception("Recurring invoice failed for subscription %s", sub_id)
            await cls._note_failure(sub_id, t(
                "Automatic invoicing failed and nothing was billed: {error}", error=_reason(exc)))
            return None
        if inv is None:
            return None
        try:
            async with savepoint():
                sub = await cls.filter(id=sub_id).first()
                inv = await get_model("FinancialDocument").filter(id=inv.id).prefetch_related("currency").first()
                await sub._collect(inv)
        except Exception as exc:
            logger.exception("Collecting the invoice failed for subscription %s", sub_id)
            await cls._note_failure(sub_id, t(
                "{invoice} was billed, but collecting the payment failed: {error}. Check the "
                "payment at the provider before charging again.",
                invoice=inv.number or inv.reference or inv.id, error=_reason(exc)))
        return inv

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

    async def _generate_adjustment_invoice(self, amount, credit=False):
        """Emit a one-off proration invoice (or credit note) for ``amount`` — on the
        system's authority, for the reason `_bill_period` gives."""
        with elevate():
            return await self._mint_adjustment_invoice(amount, credit)

    async def _mint_adjustment_invoice(self, amount, credit):
        FinancialDocument = get_model("FinancialDocument")
        await self.fetch_related("lines")
        # Use the first recurring line's account as the proration account.
        account = None
        for line in self.lines or []:
            if line.charge_type == "Recurring":
                account = await self._resolve_line_account(line)
                if account:
                    break
        journal = self.journal or await self._resolve_journal()
        doc_type = "Credit Note" if credit else "Customer Invoice"
        today = await company_today(self.company_id)
        # A proration credit corrects the invoice that billed the period it gives back — stated
        # with why, as a credit note must where the country requires it (InvoiceRegime).
        credit_details = {}
        if credit:
            billed = await FinancialDocument.filter(
                subscription=self.id, type="Customer Invoice", state="Posted",
            ).order_by("date DESC", "id DESC").first()
            credit_details = {
                "source_document": billed.number if billed else None,
                "credit_reason": t("Proration of subscription {code}", code=self.code),
            }
        inv = await FinancialDocument.create(
            type=doc_type,
            contact=self.contact.id,
            company=self.company.id,
            journal=journal.id,
            currency=self.currency.id if self.currency else None,
            payment_terms=self.payment_terms.id if self.payment_terms else None,
            date=today,
            # A proration covers what is left of the current period: that is its supply period.
            supply_date=today,
            supply_end_date=(
                self.current_period_end
                if self.current_period_end and self.current_period_end > today
                else None
            ),
            reference=t("{code} proration", code=self.code),
            subscription=self.id,
            **credit_details,
        )
        await inv.update(
            lines=[
                [
                    "create",
                    {
                        "description": t("Proration adjustment"),
                        "quantity": 1.0,
                        "unit_price": amount,
                        "account": account.id if account else None,
                    },
                ]
            ]
        )
        if self.auto_post:
            await inv.post()
            inv = await FinancialDocument.filter(id=inv.id).first()
            # Charge upgrades immediately; credits are applied to the account.
            if not credit and self.auto_charge and self.payment_token:
                await self.fetch_related("payment_token")
                if self.payment_token and self.payment_token.state == "Active":
                    try:
                        await self.payment_token.charge(
                            inv.total_due, financial_document=inv, currency=self.currency
                        )
                    except Exception:
                        logger.exception("Proration charge failed for %s", self.code)
        return inv

    async def _run_dunning(self, invoice):
        Configuration = get_model("Configuration")
        max_attempts = await Configuration.get_config(
            "subscription_dunning_max_attempts", self.company.id
        ) or 3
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
        """Bill every active, non-suspended subscription due today or earlier."""
        subs = await cls.filter(
            Q(state="Active")
            & Q(next_invoice_date__lte=D("today"))   # each subscription's company's today
            & ~Q(billing_status="Suspended")
        ).all()
        for sub_id in [sub.id for sub in subs]:
            await cls._run_billing(sub_id)

    async def cron_dunning_retry(cls):
        """Retry past-due charges; churn after retries are exhausted."""
        Configuration = get_model("Configuration")
        now = datetime.now(timezone.utc)
        subs = await cls.filter(
            Q(state="Active") & Q(billing_status__in=["Past Due", "Suspended"])
        ).all()
        for sub_id in [sub.id for sub in subs]:
            try:
                async with savepoint():
                    sub = await cls.filter(id=sub_id).first()
                    await sub.fetch_related("company", "payment_token", "currency")
                    retry_days = await Configuration.get_config(
                        "subscription_dunning_retry_days", sub.company.id
                    ) or 3
                    max_attempts = int(
                        await Configuration.get_config(
                            "subscription_dunning_max_attempts", sub.company.id
                        )
                        or 3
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
                            continue
                    # Find the open unpaid invoice for this subscription.
                    open_inv = await sub._open_invoice()
                    if not open_inv:
                        # Nothing is owed — the customer paid, typically through the link in the
                        # payment-failed email. This used to fall through to dunning with no
                        # invoice, counting another failed attempt, and churned a subscription
                        # whose customer had just paid.
                        await sub._paid_up()
                        continue
                    outcome = await sub._charge_overdue(open_inv)
                    if outcome == "In Flight":
                        continue
                    if outcome == "Charged":
                        await sub._paid_up()
                    else:
                        await sub._run_dunning(open_inv)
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

    async def _open_invoice(self):
        """The newest posted invoice of this subscription still not paid, or None."""
        return await get_model("FinancialDocument").filter(
            Q(subscription__id=self.id) & Q(state="Posted") & ~Q(payment_status="Paid")
        ).order_by("date DESC").first()

    async def _charge_overdue(self, open_inv):
        """Charge the saved card for `open_inv`: "Charged", "Declined", or "In Flight" when an
        attempt may already have taken the money (charging again risks charging twice; staff are
        told). The one charge for a retry, scheduled or asked for by a customer with a new card."""
        await self.fetch_related("payment_token", "currency")
        token = self.payment_token
        if await self._charge_in_flight(open_inv):
            return "In Flight"
        if not (token and token.state == "Active"):
            return "Declined"
        try:
            txn = await token.charge(
                open_inv.total_due, financial_document=open_inv, currency=self.currency)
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
        return "Charged" if txn and txn.state in ("Captured", "Settling") else "Declined"

    async def charge_overdue_now(self):
        """A customer saved a new card while their subscription is unpaid: charge what is owed at
        once instead of at the next scheduled retry, days later. Returns True when it is paid up.

        A decline here is not counted as a retry — the customer is present and was just told the
        card was accepted for saving. They are emailed why, as for a failed retry, and the page
        shows the payment still overdue."""
        unpaid = self.billing_status in ("Past Due", "Suspended")
        if not unpaid or self.state not in ("Active", "Churned"):
            return False
        if self.state == "Churned" and not await self._churned_unpaid():
            return False
        open_inv = await self._open_invoice()
        if not open_inv:
            await self._paid_up()
            return True
        if await self._charge_overdue(open_inv) != "Charged":
            # Told why, with the link to pay another way — the same email a failed retry sends.
            try:
                async with savepoint():
                    await self._notify_payment_failed(open_inv)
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
                    today = await company_today(sub.company_id)  # overdue on its company's day
                    overdue = await FinancialDocument.filter(
                        Q(subscription__id=sub.id)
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
        """Activate expired trials (billing them) and renew/close terms."""
        # Trial expiry, on each trial's company's day.
        trials = await cls.filter(Q(state="Trial") & Q(trial_end_date__lte=D("today"))).all()
        for sub_id in [sub.id for sub in trials]:
            await cls._run_billing(sub_id, activate_trial=True)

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
        """The "add a card to keep your workspace" email, linking to the portal's card page."""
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
        plan = self.recurring_plan
        self.current_period_start = today
        _, self.current_period_end = plan.next_period(today)
        self.state = "Active"
        if plan.billing_timing == "In Advance":
            self.next_invoice_date = today
        else:
            self.next_invoice_date = self.current_period_end
        await self._set_end_date_from_term()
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
        await self._assert_portal_self_service()
        with elevate():
            await self.action_pause()
        return {"type": "notify", "color": "green", "message": t("Your subscription has been paused.")}

    async def action_portal_resume(self):
        await self._assert_portal_self_service()
        with elevate():
            await self.action_resume()
        return {"type": "notify", "color": "green", "message": t("Your subscription has been resumed.")}

    async def action_portal_update_payment_method(self):
        await self._assert_portal_self_service()
        return {"type": "url", "url": f"/portal/subscriptions/{self.id}/update-card"}

    async def action_portal_change_plan(self):
        await self._assert_portal_self_service()
        return {"type": "url", "url": f"/portal/subscriptions/{self.id}/change-plan"}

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

