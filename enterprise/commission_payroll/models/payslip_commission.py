# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.currency_convert import amount_in
from fullfinity.engine.utils import round_money


class PayslipCommission(Model):
    """Brings a salesperson's commissions into their pay and settles them.

    On compute, the employee's **Confirmed** commissions whose earning date falls
    in the pay period are gathered (matched to the employee via their linked
    user), linked to the slip, and exposed to the salary formulas as the
    ``commission`` input — so a structure component can add and *tax* it like any
    other input. If no component consumes that input into a line, a "Commission"
    gross allowance line is added so the amount is never silently dropped.

    On lock, the linked commissions are marked **Paid** with the payslip as their
    payment reference — closing the earn → confirm → pay loop with no re-keying.

    Only regular monthly slips participate; settlements (termination, encashment,
    leave advance) never pull commissions.
    """

    __inherit__ = "Payslip"

    # ------------------------------------------------------------------ pull ---

    async def _period_commissions(cls, slip):
        """Confirmed commissions for this slip's employee, earned within the pay
        period. Returns [] for settlement slips or an employee with no user."""
        if slip.settlement_type != "Regular":
            return []
        await slip.fetch_related("employee")
        if not slip.employee:
            return []
        await slip.employee.fetch_related("user")
        user = slip.employee.user
        if not user:
            return []

        Commission = get_model("Commission")
        # Commission read access is scoped (invoicing_admin / own rows); the payroll
        # actor isn't an accounting user, so resolve under elevate.
        with elevate():
            flt = Q(user__id__eq=user.id) & Q(state="Confirmed")
            flt &= Q(invoice_date__gte=slip.date_from) & Q(invoice_date__lte=slip.date_to)
            if slip.company_id:
                flt &= Q(company__id__eq=slip.company_id)
            return await Commission.filter(flt).all()

    async def _sync_commission_input(cls, slip, commissions):
        """Upsert a ``commission`` PayslipInput = the period's total net, so a
        salary component can read (and tax) it. Returns the total.

        A commission is held in its company's currency; a payslip is in its contract's,
        which may be another (an employee paid in euros by a dollar company). Each is put
        in the payslip's currency at the end of the pay period before they are added — a
        plain sum paid dollars as euros."""
        await slip.fetch_related("currency")
        total = 0.0
        for commission in commissions:
            await commission.fetch_related("currency")
            total += await amount_in(
                commission.net_amount, commission.currency, slip.currency,
                commission.company_id, slip.date_to,
            )
        total = round_money(total, slip.currency)
        PayslipInput = get_model("PayslipInput")
        existing = await PayslipInput.filter(payslip=slip.id, code="commission").first()
        if total:
            if existing:
                await existing.update(amount=total)
            else:
                await PayslipInput.create(
                    payslip=slip.id, code="commission", name="Commission", amount=total
                )
        elif existing:
            await existing.delete()
        return total

    async def _link_commissions(cls, slip, commissions):
        """Attach this period's commissions to the slip, detaching any previously
        linked (still-Confirmed) ones that are no longer in scope. Re-run safe."""
        Commission = get_model("Commission")
        with elevate():
            keep = {c.id for c in commissions}
            # Scoped to the slip's company, as `_period_commissions` above already does.
            # Payroll runs from a button and from a scheduled compute; `elevate()` lifts
            # ACLs but not the company filter, and lifts nothing when there is no user. An
            # unscoped read here detaches or re-links another company's commissions.
            flt = Q(payslip__id__eq=slip.id) & Q(state="Confirmed")
            if slip.company_id:
                flt &= Q(company__id__eq=slip.company_id)
            previously = await Commission.filter(flt).all()
            stale = [c for c in previously if c.id not in keep]
            if stale:
                await Commission.update(stale, payslip=None)
            if commissions:
                await Commission.update(list(commissions), payslip=slip.id)

    async def _compute_one(cls, slip):
        commissions = await cls._period_commissions(slip)
        total = await cls._sync_commission_input(slip, commissions)
        await cls._link_commissions(slip, commissions)

        await super()._compute_one(slip)

        # If no structure component consumed the `commission` input into a line,
        # pay it as a gross allowance so it is never silently dropped.
        if total:
            PayslipLine = get_model("PayslipLine")
            has_line = await PayslipLine.filter(payslip=slip.id, code="commission").exists()
            if not has_line:
                await PayslipLine.create(
                    payslip=slip.id, code="commission", name="Commission",
                    component_type="Allowance", amount=total,
                )
                fresh = await get_model("Payslip").filter(id=slip.id).prefetch_related("currency").first()
                await cls.update(
                    [fresh],
                    gross=round_money(fresh.gross + total, fresh.currency),
                    net=round_money(fresh.net + total, fresh.currency),
                )

    # ---------------------------------------------------------------- settle ---

    async def update(cls, records, **vals):
        """Settle linked commissions the moment a payslip transitions to Locked —
        catches both the per-slip lock and the run-level bulk lock, which set the
        state directly via update()."""
        result = await super().update(records, **vals)
        if vals.get("state") == "Locked":
            await cls._settle_commissions(records)
        return result

    async def _settle_commissions(cls, slips):
        Commission = get_model("Commission")
        with elevate():
            for slip in slips:
                # Same scoping as _link_commissions: this marks rows Paid, so an unscoped
                # read settles another company's commissions against this slip.
                flt = Q(payslip__id__eq=slip.id) & Q(state="Confirmed")
                if slip.company_id:
                    flt &= Q(company__id__eq=slip.company_id)
                linked = await Commission.filter(flt).all()
                if not linked:
                    continue
                await Commission.update(
                    linked,
                    state="Paid",
                    payment_date=slip.date_to,
                    payment_reference=f"Payslip #{slip.id}",
                )
