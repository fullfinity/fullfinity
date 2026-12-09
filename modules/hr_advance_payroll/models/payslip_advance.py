# SPDX-License-Identifier: Apache-2.0
from datetime import date

from fullfinity.engine.base import *
from fullfinity.engine.currency_convert import amount_in
from fullfinity.engine.utils import round_money


def _as_date(value):
    return date.fromisoformat(value) if isinstance(value, str) else value


# Payslips whose recovery lines count: a computed one is about to take its share, a locked
# one has taken it (and recorded it on the advance). Draft and cancelled ones take nothing.
_COUNTED = ["Computed", "Locked"]


class PayslipLineAdvance(Model):
    """The deduction line that recovers an employee advance names it."""

    __inherit__ = "PayslipLine"

    employee_advance = ManyToOne(
        "EmployeeAdvance",
        related_name="payslip_lines",
        on_delete="RESTRICT",
        description="Advance",
    )


class PayslipAdvance(Model):
    """Recovers employee advances from pay.

    Computing a payslip takes each open advance's instalment due this month — plus anything
    an earlier payslip could not take — from what is left after the salary structure, never
    more than the net and never more than the company's cap per payslip. Locking records
    the deduction on the advance (once: re-locking changes nothing); cancelling removes it.
    A final settlement takes everything still owed that the net can bear.
    """

    __inherit__ = "Payslip"

    async def _extra_recoveries(cls, slip, ctx, available):
        others = await super()._extra_recoveries(slip, ctx, available)
        taken = sum(vals.get("amount", 0.0) for vals in others)
        return others + await cls._advance_recoveries(slip, ctx, round_money(available - taken, slip.currency))

    async def _advance_recoveries(cls, slip, ctx, available):
        if slip.settlement_type not in ("Regular", "Termination"):
            return []
        Advance = get_model("EmployeeAdvance")
        PayslipLine = get_model("PayslipLine")
        period_to = _as_date(slip.date_to)
        # Recovering is part of computing the payslip; the payroll user computing it need not
        # hold HR's read on every advance, so the advances are read on the system's authority.
        with elevate(), as_company(slip.company_id):
            advances = await Advance.filter(
                Q(employee__id=slip.employee_id) & Q(state="Open")
                & Q(recovery_method="Payroll Deduction") & Q(recovery_start__lte=period_to)
            ).prefetch_related("currency").order_by("date ASC", "id ASC").all()
            if not advances:
                return []
            lines = await PayslipLine.filter(
                Q(employee_advance__id__in=[a.id for a in advances])
                & Q(payslip__state__in=_COUNTED) & ~Q(payslip__id=slip.id)
            ).prefetch_related("payslip").all()
        await slip.fetch_related("currency")
        currency = slip.currency
        final = slip.settlement_type == "Termination"

        async def here(amount, from_currency):
            return await amount_in(amount, from_currency, currency, slip.company_id, period_to)

        wanted = []
        for advance in advances:
            mine = [line for line in lines if line.employee_advance_id == advance.id]
            # Taken by other payslips: locked ones are already movements (in the balance),
            # computed ones are about to be.
            by_payroll = sum([await here(l.amount, l.payslip.currency_id) for l in mine])
            pending = sum([
                await here(l.amount, l.payslip.currency_id) for l in mine if l.payslip.state == "Computed"
            ])
            owed = await here(await advance.balance(), advance.currency) - pending
            if final:
                amount = owed
            else:
                due = await here(advance.scheduled_through(await advance.principal(), period_to), advance.currency)
                amount = min(due - by_payroll, owed)
            amount = round_money(amount, currency)
            if amount > 0:
                wanted.append((advance, amount))
        if not wanted:
            return []

        # Ceilings: never beyond the net; on a monthly payslip, never beyond the cap either.
        room = max(0.0, available)
        if not final:
            cap = await cls._advance_recovery_cap(slip)
            if cap is not None:
                room = min(room, round_money(cap / 100.0 * (ctx.get("wage") or 0.0), currency))
        result = []
        for advance, amount in wanted:   # oldest advance first
            amount = round_money(min(amount, room), currency)
            if amount <= 0:
                break
            room = round_money(room - amount, currency)
            result.append({
                "code": "advance_recovery",
                # Stored line labels are content read back, written in the source language
                # like the component names beside them.
                "name": f"{advance.kind} recovery — {advance.reference}",
                "amount": amount,
                "employee_advance": advance.id,
                "settles_account_role": "employee_advances",
            })
        return result

    async def _advance_recovery_cap(cls, slip):
        """The most of the wage, in percent, one payslip may recover — the company's own
        ceiling, else the legal one its salary structure carries, else none (None)."""
        cap = await get_model("Configuration").get_config("hr_advance_recovery_cap", slip.company_id)
        if cap is not None:
            return cap
        await slip.fetch_related("salary_structure", "contract", "contract__salary_structure")
        structure = slip.salary_structure or (slip.contract.salary_structure if slip.contract else None)
        return structure.loan_recovery_cap if structure else None

    # ---- locking records the deduction; cancelling removes it ---------------

    async def _reconcile_on_lock(cls, slip):
        await super()._reconcile_on_lock(slip)
        await cls._sync_advance_movements(slip, locked=True)

    async def _reverse_on_cancel(cls, slip):
        await super()._reverse_on_cancel(slip)
        await cls._sync_advance_movements(slip, locked=False)

    async def _sync_advance_movements(cls, slip, locked):
        """Bring the Payroll Deduction movements this payslip recorded to what its lines
        recover — all of them while it is locked, none once it is cancelled. Idempotent:
        locking twice records nothing twice."""
        Movement = get_model("AdvanceMovement")
        Advance = get_model("EmployeeAdvance")
        with elevate(), as_company(slip.company_id):
            lines = await get_model("PayslipLine").filter(
                Q(payslip__id=slip.id) & Q(employee_advance__isnull=False)
            ).all() if locked else []
            existing = await Movement.filter(Q(payslip__id=slip.id) & Q(kind="Payroll Deduction")).all()
            advance_ids = {l.employee_advance_id for l in lines} | {m.advance_id for m in existing}
            advances = {
                a.id: a for a in await Advance.filter(id__in=list(advance_ids)).prefetch_related("currency").all()
            } if advance_ids else {}
        await slip.fetch_related("currency")
        period_to = _as_date(slip.date_to)
        for advance_id, advance in advances.items():
            target = 0.0
            for line in lines:
                if line.employee_advance_id == advance_id:
                    target += await amount_in(line.amount, slip.currency, advance.currency, slip.company_id, period_to)
            target = round_money(target, advance.currency)
            mine = [m for m in existing if m.advance_id == advance_id]
            if len(mine) == 1 and round_money(-mine[0].amount, advance.currency) == target:
                continue
            if mine:
                with elevate():
                    await Movement.delete(mine)
            if target > 0:
                await advance.add_movement("Payroll Deduction", target, period_to, payslip=slip.id)
            else:
                await advance.sync_state()
