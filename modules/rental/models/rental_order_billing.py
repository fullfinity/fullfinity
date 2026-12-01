# SPDX-License-Identifier: Apache-2.0
"""Billing a rental by the period — weekly, monthly or every few days — until the goods come
back.

A long or open-ended hire is not invoiced once up front: each billing period is charged on its
own, in arrears (once it has run) or in advance (as it starts). Every period is priced from
what actually happened in it — the units the customer held, for how long (the line's
movements), at the rate in force (its rate changes), counting the days the charging calendar
counts — and compared with what has been invoiced for that period so far. The difference is
what a billing run invoices, or credits.

That one comparison is the whole mechanism, so the awkward cases need nothing of their own:

* the last period, cut short by the return, is charged for the part that ran (pro-rated);
* a period billed in advance and then cut short, or a unit returned part-way through it, is
  credited for what was not used once the period is known;
* a rate change inside a period splits it at the change;
* a unit picked up or returned part-way through a period is charged for its share of it;
* a deleted draft or a cancelled invoice leaves its period to be billed again.

What a period has been invoiced is read back from the invoice lines themselves (their link to
the rental line names the period), so there is no second record of it to drift.
"""
from dateutil.relativedelta import relativedelta

from fullfinity.engine.base import *
from fullfinity.engine.jinja_filters import format_localized
from fullfinity.engine.utils import money_is_zero, round_float

import logging

logger = logging.getLogger(__name__)

BILLING_CYCLES = ["Whole Rental", "Weekly", "Monthly", "Every N Days"]

# Hours in one nominal period, for pricing a period from the product's rate tiers when every
# day is charged: a Month is the Month tier's thirty days, so a monthly rental is quoted the
# monthly rate whatever month it starts in.
_NOMINAL_HOURS = {"Weekly": 24 * 7, "Monthly": 24 * 30}

# A runaway guard: a weekly rental billed for a century is 5,200 periods.
_MAX_PERIODS = 6000


class RentalOrderBilling(Model):
    __inherit__ = "RentalOrder"

    # The order's handover ledger and rate changes, across its lines — its history.
    movements = OneToMany("RentalMovement", related_name="order", description="Handovers")
    rate_revisions = OneToMany("RentalRateRevision", related_name="order", description="Rate Changes")

    # An editable compute: an open-ended rental has no window to price up front, so it is
    # billed monthly unless another cycle is chosen — on every path a rental is raised by.
    billing_cycle = Selection(
        choices=BILLING_CYCLES,
        calculate="compute_billing_cycle",
        store=True,
        readonly=False,
        description="Billing",
        hint="Whole Rental: one price for the window, invoiced once. Weekly, Monthly or Every N "
        "Days: each period is invoiced on its own, from pickup until the goods come back.",
    )
    billing_interval_days = Integer(
        default=7,
        description="Billing Period (Days)",
        hint="How many days each billing period runs, when billing every N days.",
    )
    billing_timing = Selection(
        choices=["In Arrears", "In Advance"],
        default="In Arrears",
        description="Invoice",
        hint="In Arrears: each period is invoiced once it has run. In Advance: as it starts — "
        "and a period cut short by the return is credited for the part not used.",
    )
    charging_calendar = Selection(
        choices=["All Days", "Working Days"],
        default="All Days",
        description="Charge For",
        hint="All Days: every day the goods are out is charged. Working Days: only the days of "
        "the working schedule, holidays excluded — a weekend on site costs nothing.",
    )
    work_schedule = ManyToOne(
        "WorkSchedule",
        related_name="rental_orders",
        description="Working Schedule",
        on_delete="SET NULL",
        calculate="compute_work_schedule",
        store=True,
        readonly=False,
        hint="The working days charged. Comes from Rental settings.",
    )
    is_periodic = Boolean(
        description="Billed by Period",
        calculate="compute_is_periodic",
        store=True,
    )
    # What the line prices are computed for, in hours: the rental window for a whole-rental
    # price, one billing period for a rental billed by the period — counting only the days the
    # charging calendar charges (a working day is 24 hours of price).
    charge_hours = Float(
        description="Charged Hours",
        calculate="compute_charge_hours",
        store=True,
    )
    # Written by the billing run (`_refresh_billing`) — when the next bill falls due, whether
    # one is due now, and whether everything is billed for good (the goods are back and every
    # period is settled).
    next_billing_date = Datetime(description="Next Invoice", clone=False, index=True)
    billing_due = Boolean(default=False, description="Billing Due", clone=False)
    billing_settled = Boolean(default=False, description="Billing Settled", clone=False)
    billed_through = Datetime(
        description="Invoiced Through",
        calculate="compute_billed_through",
        store=False,
        clone=False,
        hint="The end of the last period invoiced.",
    )

    # =========================================================================
    # COMPUTED
    # =========================================================================

    @Model.calculate("is_open_ended")
    async def compute_billing_cycle(self):
        for record in self:
            cycle = record.billing_cycle or "Whole Rental"
            if record.is_open_ended and cycle == "Whole Rental":
                cycle = "Monthly"
            record.billing_cycle = cycle

    @Model.calculate("billing_cycle")
    async def compute_is_periodic(self):
        for record in self:
            record.is_periodic = bool(record.billing_cycle) and record.billing_cycle != "Whole Rental"

    @Model.calculate("charging_calendar", "company")
    async def compute_work_schedule(self):
        """The company's working schedule (Rental settings) when only working days are
        charged — kept on the order, so a later change of setting never re-prices a rental
        already running."""
        for record in self:
            if record.charging_calendar != "Working Days":
                record.work_schedule = None
                continue
            record.work_schedule = record.work_schedule or await record._configured_schedule()

    @Model.calculate("rental_start", "rental_end", "billing_cycle", "billing_interval_days",
                     "charging_calendar", "work_schedule")
    async def compute_charge_hours(self):
        for record in self:
            record.charge_hours = await record._pricing_hours()

    @Model.calculate()
    async def compute_billed_through(self):
        Link = get_model("FkRentalLineInvoiceLine")
        ids = [record.id for record in self if record.id]
        ends = {}
        if ids:
            with elevate():
                for link in await Link.filter(
                    Q(rental_line__order__in=ids) & Q(period_end__isnull=False)
                    & Q(invoice_line__financial_document__state__neq="Cancelled")
                ).prefetch_related("rental_line").all():
                    order_id = link.rental_line.order_id
                    if order_id not in ends or link.period_end > ends[order_id]:
                        ends[order_id] = link.period_end
        for record in self:
            record.billed_through = ends.get(record.id)

    @Model.validate("billing_cycle", "billing_interval_days")
    def validate_billing_interval(self):
        if self.billing_cycle == "Every N Days" and self.billing_interval_days < 1:
            raise ValidationError(t("A billing period runs at least one day."))

    # =========================================================================
    # PERIODS AND CHARGEABLE TIME
    # =========================================================================

    async def _configured_schedule(self):
        """The working schedule Rental settings name for this order's company."""
        value = await get_model("Configuration").get_config("rental_work_schedule", self.company_id or None)
        if isinstance(value, int):
            return await get_model("WorkSchedule").filter(id=value).first()
        return value or None

    async def _charging_schedule(self):
        if self.charging_calendar != "Working Days":
            return None
        if self.work_schedule_id:
            await self.fetch_related("work_schedule")
            return self.work_schedule
        return await self._configured_schedule()

    async def _charge_units(self):
        """``units(start, end)`` — the chargeable time between two instants: hours when every
        day is charged, working days when only those are (see ``WorkingCalendar``)."""
        schedule = await self._charging_schedule()
        if schedule:
            calendar = await schedule.working_calendar(company=self.company_id or None)
            return calendar.days_between

        def hours(start, end):
            return max(0.0, (end - start).total_seconds() / 3600.0) if start and end else 0.0

        return hours

    def _period_step(self, k):
        if self.billing_cycle == "Weekly":
            return relativedelta(weeks=k)
        if self.billing_cycle == "Monthly":
            return relativedelta(months=k)
        return relativedelta(days=max(1, self.billing_interval_days) * k)

    def _period_bounds(self, anchor, k):
        """[start, end) of billing period ``k`` (0 being the first) counted from ``anchor``.
        Each bound is reckoned from the anchor itself, so months never drift: a rental picked
        up on the 31st bills to the 28th of February and on to the 31st of March."""
        return anchor + self._period_step(k), anchor + self._period_step(k + 1)

    async def _pricing_hours(self):
        """The hours a line's price is computed for (see ``charge_hours``)."""
        units = await self._charge_units()
        working_days = self.charging_calendar == "Working Days"
        if not self.billing_cycle or self.billing_cycle == "Whole Rental":
            if not (self.rental_start and self.rental_end and self.rental_end > self.rental_start):
                return 0.0
            span = units(self.rental_start, self.rental_end)
            return span * 24.0 if working_days else span
        if not working_days:
            return float(_NOMINAL_HOURS.get(self.billing_cycle) or max(1, self.billing_interval_days) * 24)
        start = self.rental_start or utc_now()
        p_start, p_end = self._period_bounds(start, 0)
        return units(p_start, p_end) * 24.0

    # =========================================================================
    # THE PLAN — what each period should be charged, against what it has been
    # =========================================================================

    async def _billing_plan(self, as_of=None):
        """What a billing run at ``as_of`` (default now) would invoice or credit.

        Returns ``{"rows": [...], "next": datetime|None, "settled": bool}``. Each row is
        ``{"line", "period_start", "period_end", "rate", "quantity"}`` — ``quantity`` in
        unit-periods (two units for half a period is 1.0), negative for a credit. ``next`` is
        when the next bill falls due; ``settled`` is true once the goods are back and every
        period is charged exactly what it used.
        """
        as_of = as_of or utc_now()
        plan = {"rows": [], "next": None, "settled": False}
        if not self.is_periodic or self.state not in ("Picked Up", "Returned", "Done") or not self.picked_up_at:
            return plan
        RentalMovement = get_model("RentalMovement")
        RentalRateRevision = get_model("RentalRateRevision")
        Link = get_model("FkRentalLineInvoiceLine")

        await self.fetch_related("lines", "currency")
        lines = [line for line in self.lines or [] if line.display_type == "Product" and line.product_variant_id]
        by_id = {line.id: line for line in lines}
        moves, revisions = {}, {}
        for move in await RentalMovement.filter(order=self.id).all():
            moves.setdefault(move.rental_line_id, []).append(move)
        for revision in await RentalRateRevision.filter(order=self.id).all():
            revisions.setdefault(revision.rental_line_id, []).append(revision)

        # What each period has been invoiced so far — the invoice lines that still stand.
        billed, period_ends = {}, {}
        if by_id:
            with elevate():
                links = await Link.filter(
                    Q(rental_line__in=list(by_id)) & Q(period_start__isnull=False)
                ).prefetch_related("invoice_line", "invoice_line__financial_document").all()
            for link in links:
                inv_line = link.invoice_line
                doc = inv_line.financial_document if inv_line else None
                if not doc or doc.state == "Cancelled":
                    continue
                sign = -1.0 if doc.type == "Credit Note" else 1.0
                key = (link.rental_line_id, link.period_start, round_float(inv_line.unit_price, digits=6))
                billed[key] = billed.get(key, 0.0) + sign * inv_line.quantity
                period_ends[key] = link.period_end

        units = await self._charge_units()
        returned = self.returned_at if self.state in ("Returned", "Done") else None
        arrears = self.billing_timing != "In Advance"
        targets = {}
        all_known = True
        for k in range(_MAX_PERIODS):
            p_start, p_end = self._period_bounds(self.picked_up_at, k)
            if returned is not None and p_start >= returned:
                break
            due = returned is not None or (p_end <= as_of if arrears else p_start <= as_of)
            if not due:
                plan["next"] = p_end if arrears else p_start
                all_known = False
                break
            known = returned is not None or p_end <= as_of
            if not known:
                # Billed in advance and still running: charged for the units out now, for the
                # whole period; trued up once it has run.
                all_known = False
                plan["next"] = p_end
            hi = min(p_end, returned) if returned is not None else p_end
            full = units(p_start, p_end)
            for line in lines:
                usage = self._line_usage(
                    line, moves.get(line.id, []), revisions.get(line.id, []), p_start, hi, units, full
                )
                for rate, qty in usage.items():
                    key = (line.id, p_start, round_float(rate, digits=6))
                    targets[key] = targets.get(key, 0.0) + qty
                    period_ends[key] = hi

        for key in sorted(set(targets) | set(billed), key=lambda key: (key[1], key[0], key[2])):
            line_id, period_start, rate = key
            delta = round_float(targets.get(key, 0.0) - billed.get(key, 0.0), digits=6)
            line = by_id.get(line_id)
            if not line or abs(delta) < 1e-6:
                continue
            if money_is_zero(delta * rate * (1.0 - line.discount / 100.0), self.currency):
                continue
            plan["rows"].append({
                "line": line,
                "period_start": period_start,
                "period_end": period_ends.get(key),
                "rate": rate,
                "quantity": delta,
            })
        plan["settled"] = all_known and returned is not None and not plan["rows"]
        return plan

    def _line_usage(self, line, moves, revisions, start, end, units, full):
        """{rate: unit-periods} ``line`` used in ``[start, end)``, a stretch of a period whose
        full chargeable time is ``full``: the stretch is cut wherever units went out or came
        back and wherever the rate changed, and each piece counts its units for its share of
        the period's chargeable time."""
        if full <= 0 or end <= start:
            return {}
        RentalMovement = get_model("RentalMovement")
        RentalRateRevision = get_model("RentalRateRevision")
        cuts = {start, end}
        cuts |= {move.moved_at for move in moves if start < move.moved_at < end}
        cuts |= {rev.effective_from for rev in revisions if start < rev.effective_from < end}
        cuts = sorted(cuts)
        usage = {}
        for a, b in zip(cuts, cuts[1:]):
            held = RentalMovement.balance(moves, at=a)
            if held <= 1e-9:
                continue
            share = units(a, b) / full
            if share <= 0:
                continue
            rate = RentalRateRevision.rate_at(revisions, line.unit_price, a)
            usage[rate] = usage.get(rate, 0.0) + held * share
        return usage

    async def _refresh_billing(self, as_of=None):
        """Record where a rental billed by the period stands: when its next bill falls due,
        whether one is due now (a period run, the return, a damage charge) and whether it is
        billed for good. Run after anything that changes what the periods are owed."""
        if not self.is_periodic:
            return
        plan = await self._billing_plan(as_of)
        await self.fetch_related("lines")
        damage = any(
            line.damage_charge > 0 and not line.damage_invoiced
            for line in self.lines or [] if line.display_type == "Product"
        )
        await self.update(
            next_billing_date=plan["next"],
            billing_due=bool(plan["rows"]) or damage,
            billing_settled=plan["settled"] and not damage,
        )

    # =========================================================================
    # BILLING RUN
    # =========================================================================

    async def _bill_periods(self, invoice_date=None, include_damage=True, post=False, as_of=None):
        """Invoice what the periods are owed now: one invoice for the charges (and any damage
        not yet billed), one credit note for what was over-charged. Returns ``(invoice,
        credit_note)``, either None when there is nothing of its kind."""
        plan = await self._billing_plan(as_of)
        charges = [row for row in plan["rows"] if row["quantity"] > 0]
        credits = [row for row in plan["rows"] if row["quantity"] < 0]
        await self.fetch_related("lines")
        damaged = [
            line for line in self.lines or []
            if include_damage and line.display_type == "Product"
            and line.damage_charge > 0 and not line.damage_invoiced
        ]
        invoice = credit = None
        # The invoice is a trusted consequence of the rental's billing terms; a rental agent
        # need not be an invoicing user.
        with elevate():
            if charges or damaged:
                invoice = await self._period_document("Customer Invoice", charges, invoice_date)
                for row in charges:
                    await self._period_invoice_line(invoice, row, row["quantity"])
                for line in damaged:
                    await self._damage_invoice_line(invoice, line)
            if credits:
                credit = await self._period_document("Credit Note", credits, invoice_date)
                for row in credits:
                    await self._period_invoice_line(credit, row, -row["quantity"])
            if post:
                for doc in (invoice, credit):
                    if doc:
                        await doc.post()
        await self._refresh_billing(as_of)
        return invoice, credit

    async def _period_document(self, doc_type, rows, invoice_date):
        FinancialDocument = get_model("FinancialDocument")
        await self.fetch_related("contact", "company", "currency", "invoice_address", "delivery_address",
                                 "user", "tax_rule", "payment_terms")
        starts = [row["period_start"] for row in rows]
        ends = [row["period_end"] for row in rows if row["period_end"]]
        supply_start = min(starts).date() if starts else None
        supply_end = (max(ends) - relativedelta(microseconds=1)).date() if ends else None
        vals = dict(
            type=doc_type,
            contact=self.contact,
            invoice_address=self.invoice_address,
            delivery_address=self.delivery_address,
            company=self.company,
            currency=self.currency,
            journal=await self._sale_journal(),
            date=invoice_date or await company_today(self.company_id),
            supply_date=supply_start,
            supply_end_date=supply_end if supply_end and supply_start and supply_end > supply_start else None,
            payment_terms=self.payment_terms,
            tax_rule=self.tax_rule,
            reference=self.name,
            user=self.user,
        )
        if doc_type == "Credit Note":
            # The invoices it corrects, and why — what a credit note must state where the
            # country requires it.
            vals["source_document"] = FinancialDocument.cited_invoices(
                await self._invoices_for_periods(rows)) or None
            vals["credit_reason"] = t("Rental period charged for more than was used ({reference})",
                                      reference=self.name)
        return (await FinancialDocument.create(**vals))[0]

    async def _invoices_for_periods(self, rows):
        Link = get_model("FkRentalLineInvoiceLine")
        numbers = []
        for row in rows:
            for link in await Link.filter(
                rental_line=row["line"].id, period_start=row["period_start"]
            ).prefetch_related("invoice_line", "invoice_line__financial_document").all():
                doc = link.invoice_line.financial_document if link.invoice_line else None
                if doc and doc.type == "Customer Invoice" and doc.number and doc.number not in numbers:
                    numbers.append(doc.number)
        return numbers

    async def _period_invoice_line(self, document, row, quantity):
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        Link = get_model("FkRentalLineInvoiceLine")
        line = row["line"]
        await line.fetch_related("taxes", "product_variant")
        end = row["period_end"] - relativedelta(microseconds=1)
        inv_line = (await FinancialDocumentLine.create(
            financial_document=document,
            product=line.product_variant,
            description=t(
                "{item} — {start} to {end}",
                item=line.description,
                start=format_localized(row["period_start"].date(), "%d %b %Y"),
                end=format_localized(end.date(), "%d %b %Y"),
            ),
            quantity=round_float(quantity, digits=6),
            uom=line.uom_id,
            unit_price=row["rate"],
            discount=line.discount,
            account=await self._rental_income_account(line),
            taxes=[["link", tax.id] for tax in (line.taxes or [])],
        ))[0]
        await line.update(invoice_lines=[["link", inv_line.id]])
        await Link.filter(rental_line=line.id, invoice_line=inv_line.id).update(
            period_start=row["period_start"], period_end=row["period_end"]
        )
        return inv_line

    async def _damage_invoice_line(self, document, line, sequence=None):
        """Bill ``line``'s damage charge on ``document``, taxed as the rental is."""
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        await line.fetch_related("taxes")
        extra = {"sequence": sequence} if sequence is not None else {}
        dmg_line = (await FinancialDocumentLine.create(
            **extra,
            financial_document=document,
            description=t("Damage/loss charge — {name}", name=line.description),
            quantity=1,
            unit_price=line.damage_charge,
            account=await self._rental_income_account(line),
            taxes=[["link", tax.id] for tax in (line.taxes or [])],
        ))[0]
        await line.update(invoice_lines=[["link", dmg_line.id]], damage_invoiced=True)
        return dmg_line

    async def _rental_income_account(self, line):
        """Where a line's rental income is booked: its product category's income account,
        else the company's default income account."""
        if line.product_variant_id:
            await line.fetch_related(
                "product_variant", "product_variant__product", "product_variant__product__category"
            )
            product = line.product_variant.product
            if product and product.category and product.category.income_account:
                return product.category.income_account
        return await get_model("Account").resolve_role("default_income", company_id=self.company_id)

    async def cron_bill_rentals(cls):
        """Daily: invoice every rental billed by the period whose bill has fallen due — a
        period run (or started, in advance), the goods back, a damage charge recorded. Each
        rental is billed on its own, so one that fails (a missing account, a closed period)
        is logged and the rest are still billed."""
        Configuration = get_model("Configuration")
        now = utc_now()
        due = await cls.filter(
            Q(is_periodic=True) & Q(state__in=["Picked Up", "Returned"]) & Q(billing_settled=False)
            & (Q(billing_due=True) | Q(next_billing_date__lte=now))
        ).all()
        for order in due:
            try:
                async with savepoint():
                    with as_company(order.company_id):
                        post = bool(await Configuration.get_config(
                            "rental_post_period_invoices", order.company_id))
                        await order._bill_periods(post=post, as_of=now)
            except Exception:
                logger.exception("Billing rental %s failed", order.name)
