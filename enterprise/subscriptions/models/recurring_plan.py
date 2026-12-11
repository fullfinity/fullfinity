# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from datetime import date

from dateutil.relativedelta import relativedelta

from fullfinity.engine.base import *

# Average calendar days used to normalize any cadence to a monthly figure (MRR).
# 365.2425 / 12 — the mean Gregorian month. Single source of truth so weekly,
# monthly, quarterly (3-month) and annual plans all normalize consistently.
DAYS_PER_MONTH = 30.4369

_UNIT_DAYS = {"Day": 1.0, "Week": 7.0, "Month": DAYS_PER_MONTH, "Year": 365.2425}


class FkRecurringPlanSwitch(Model):
    """Junction table for the plans a plan's subscribers may switch to (`switch_plans`)."""

    _verbose_name = "Plan Switch"

    plan = ManyToOne("RecurringPlan", related_name="switch_plan_links", on_delete="CASCADE")
    switch_plan = ManyToOne("RecurringPlan", related_name="switch_from_plan_links",
                            on_delete="CASCADE")


class RecurringPlan(Model):
    """A subscription plan — the sellable offering a customer subscribes to.

    Owns both the cadence (every N days/weeks/months/years, in advance/arrears,
    trial, fixed term, renewal) AND its **lines** — the products/quantities/
    prices that make up the plan (a per-seat charge, bundled add-ons, a one-time
    setup fee). A subscription is *instantiated* from a plan: it snapshots the
    plan's lines into its own, so the plan catalog is the switchable set of
    tiers and per-subscription tweaks (seat count, a bespoke add-on) don't touch
    the plan. Basic/Pro/Enterprise are three plans; changing plan re-snapshots.
    """

    _verbose_name = "Plan"
    _name_field = "name"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Plan Name", translate=True)
    # Stable routing handle (snake_case, never user-displayed) — safe to key
    # demo/data references and integrations on.
    code = Char(max_length=64, description="Code", hint="Internal identifier, e.g. pro_monthly")

    currency = ManyToOne(
        "Currency",
        related_name="recurring_plans",
        description="Currency",
        default=lambda self: self._default_currency(),
        on_delete="RESTRICT",
    )

    interval_count = Integer(
        default=1,
        required=True,
        description="Every",
        hint="Number of interval units between invoices (e.g. 1 Month, 3 Months)",
    )
    interval_unit = Selection(
        choices=["Day", "Week", "Month", "Year"],
        default="Month",
        required=True,
        description="Interval",
    )
    billing_timing = Selection(
        choices=["In Advance", "In Arrears"],
        default="In Advance",
        required=True,
        description="Billing Timing",
        hint="In Advance bills at the start of each period; In Arrears bills at the end",
    )
    trial_days = Integer(
        default=0,
        description="Trial Days",
        hint="Free trial length in days before the first invoice (0 = no trial)",
    )
    term_count = Integer(
        default=0,
        description="Committed Periods",
        hint="Number of billing periods in a fixed term (0 = open-ended, renews indefinitely)",
    )
    renewal_policy = Selection(
        choices=["Auto-Renew", "Manual Renewal", "Expire at Term End"],
        default="Auto-Renew",
        description="At Term End",
    )
    auto_post = Boolean(
        default=True,
        description="Auto-Post Invoices",
        hint="Automatically post generated invoices instead of leaving them in Draft",
    )
    auto_charge = Boolean(
        default=True,
        description="Auto-Charge",
        hint="Automatically charge the customer's saved payment method each period",
    )
    # Customers pausing their own subscription: a retention choice the business makes per plan
    # (a gym freezes memberships, a meal kit skips weeks; a hosted server never pauses, because
    # its storage costs while it is off). Separate from Customer Self-Service, which governs
    # cancelling, changing plan and updating the payment method.
    customer_pause = Boolean(
        default=False,
        description="Customers Can Pause",
        hint="Customers on this plan may pause it themselves from their online account. A pause "
             "starts when the period they paid for ends and resumes on its own.",
    )
    pause_max_periods = Integer(
        default=3,
        description="Longest Pause (Periods)",
        hint="How many billing periods a customer may pause for at a time",
    )
    # Which plans a subscriber may move to THEMSELVES (the portal's Change Plan): the monthly
    # and annual versions of one offer, or the next tier. Explicit, because "every plan the
    # company sells" offered a subscriber to one product the plans of every other. Staff
    # changing a plan in the back office are not held to it.
    switch_plans = ManyToMany(
        "RecurringPlan",
        through="FkRecurringPlanSwitch",
        through_fields=("plan", "switch_plan"),
        related_name="switch_from_plans",
        description="Customers Can Switch To",
        hint="Plans a customer on this plan may move to themselves from their online account, "
             "such as the annual version of a monthly plan. One that costs more starts now; one "
             "that costs less starts when the paid period ends. Leave empty and customers can't "
             "change plan themselves.",
        filter="Q(active=True)",
    )
    description = Text(description="Description")
    active = Boolean(default=True, description="Active")

    lines = OneToMany("PlanLine", related_name="plan", clone=True)

    recurring_total = Monetary(
        description="Per-Period Price",
        aggregate=Sum("lines__subtotal", filter=Q(charge_type="Recurring")),
        store=True,
        currency_field="currency",
        hint="Net recurring amount this plan bills each period",
    )
    subscriptions_count = Integer(
        aggregate=Count("subscriptions"),
        store=False,
        description="Subscriptions",
    )

    async def _default_currency(self):
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None



    @Model.validate("customer_pause", "pause_max_periods")
    async def _validate_pause_length(self):
        if self.customer_pause and self.pause_max_periods < 1:
            raise ValidationError(t("A plan customers can pause must allow a pause of at least one period."))

    def period_days(self) -> float:
        """Length of one billing period in days — the single cadence primitive
        used both to advance dates and to normalize MRR."""
        return max(1, self.interval_count) * _UNIT_DAYS[self.interval_unit]

    def mrr_factor(self) -> float:
        """Multiplier turning one period's recurring net into monthly recurring
        revenue: (avg days per month) / (period length in days)."""
        return DAYS_PER_MONTH / self.period_days()

    def next_period(self, from_date):
        """(start, end) of the billing period that begins on ``from_date``,
        using calendar-aware month/year math via relativedelta."""
        delta = self._relativedelta()
        return from_date, from_date + delta

    def _relativedelta(self):
        unit = self.interval_unit
        n = max(1, self.interval_count)
        if unit == "Day":
            return relativedelta(days=n)
        if unit == "Week":
            return relativedelta(weeks=n)
        if unit == "Month":
            return relativedelta(months=n)
        return relativedelta(years=n)
