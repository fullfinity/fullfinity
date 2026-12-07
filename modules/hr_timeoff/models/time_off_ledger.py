# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q
from datetime import date


OPENING_BALANCE = "Opening Balance"


def _to_date(value):
    return date.fromisoformat(value) if isinstance(value, str) else value


class TimeOffLedger(Model):
    """The single source of truth for time off balances. Every grant, adjustment and
    approved request is one signed entry; there is no denormalized balance field that can
    drift. The balance itself is `TimeOffType.balances_for`: these entries plus whatever the
    type's accrual plan has earned (accrual is computed, never posted).

    Sign convention: allocations are positive (they add entitlement); an approved request
    is negative (it consumes it).

    One source is not a movement: an **Opening Balance** STATES the balance on its date —
    what the employee had when the company started on Fullfinity, or a re-baseline. It is a
    checkpoint (`split_at_opening`), never a quantity to add, so summing a pair's
    quantities is not its balance once one exists."""

    _verbose_name = "Time Off Ledger Entry"
    _order_by = ["date DESC", "id DESC"]

    employee = ManyToOne(
        "Employee",
        related_name="time_off_ledger",
        required=True,
        on_delete="CASCADE",
        description="Employee",
        searchable=True,
    )
    time_off_type = ManyToOne(
        "TimeOffType",
        related_name="ledger_entries",
        required=True,
        on_delete="RESTRICT",
        description="Time Off Type",
    )
    date = Date(default=lambda self: company_today(), description="Date")
    quantity = Float(
        default=0.0,
        precision=2,
        description="Quantity",
        hint="Positive grants entitlement; negative takes it away. For an opening balance, "
        "the balance itself on this date.",
        # Days or hours, per the time off type — the number is meaningless without it.
        suffix_field="time_off_type__unit",
    )
    source = Selection(
        # No "Accrual": accrual is continuous and never posted (AccrualPlan.balance_with), so
        # a hand-made accrual entry would count the same entitlement twice.
        choices=["Allocation", "Request", "Adjustment", "Opening Balance"],
        default="Allocation",
        description="Source",
        hint="Allocation and Adjustment add their quantity to the balance; Request is "
        "approved time off. Opening Balance is different: its quantity IS the balance on "
        "its date, and everything before that date is replaced by it.",
    )
    time_off_request = ManyToOne(
        "TimeOffRequest",
        related_name="ledger_entries",
        on_delete="SET NULL",
        description="Source Request",
    )
    company = ManyToOne(
        "Company",
        related_name="time_off_ledger",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        # Follows the employee: an HR record belongs to the employee's company, not to
        # whoever happened to create it.
        calculate="compute_company",
        store=True,
        readonly=False,
        description="Company",
        required=True,
    )

    @Model.calculate("employee")
    async def compute_company(self):
        """The employee's company — see `Employee.assign_document_company`."""
        await get_model("Employee").assign_document_company(self)

    async def get_display_name(self):
        for record in self:
            await record.fetch_related("employee", "time_off_type")
            emp = record.employee.name if record.employee else ""
            ltype = record.time_off_type.name if record.time_off_type else ""
            label = " - ".join(part for part in (emp, ltype) if part)
            record.display_name = label or str(record.id)

    @Model.validate("source", "date", "employee", "time_off_type")
    async def _check_one_opening_per_day(self):
        """Two opening balances for one employee and type on one day would leave the balance
        depending on which was saved last — refused, so a re-baseline is always a later date."""
        TimeOffLedger = get_model("TimeOffLedger")
        for record in self:
            if record.source != OPENING_BALANCE:
                continue
            with elevate():   # a clash is a clash whoever can see the other entry
                clash = await TimeOffLedger.filter(
                    Q(employee=record.employee_id), Q(time_off_type=record.time_off_type_id),
                    Q(date=record.date), Q(source=OPENING_BALANCE), ~Q(id=record.id),
                ).first()
            if clash:
                raise ValidationError(t(
                    "This employee already has an opening balance of this time off type on "
                    "this date. Change that entry instead, or date this one differently."
                ))

    def split_at_opening(cls, entries, as_of):
        """`(opening, applied)` for one (employee, time off type)'s ledger `entries`, as of
        `as_of` — THE checkpoint rule, and the only place it is written.

        `opening` is `(date, quantity)` of the latest Opening Balance dated on or before
        `as_of` (None when there is none). It is the balance at the END of that day, so
        `applied` holds the other entries dated AFTER it — including those after `as_of`
        (leave already approved for later counts, as it always has). Everything on or before
        the opening's date is superseded by it, and an opening dated after `as_of` does not
        exist yet. With no opening, `applied` is every non-opening entry, so a pair that has
        never had one balances exactly as it did before openings existed.

        Each applied item is `(date, quantity)`."""
        as_of = _to_date(as_of)
        openings = [
            e for e in entries
            if e.source == OPENING_BALANCE and _to_date(e.date) and _to_date(e.date) <= as_of
        ]
        # An undated movement counts as of `as_of`, with or without an opening.
        movements = [(_to_date(e.date) or as_of, e.quantity)
                     for e in entries if e.source != OPENING_BALANCE]
        if not openings:
            return None, movements
        latest = max(openings, key=lambda e: (_to_date(e.date), e.id or 0))
        start = _to_date(latest.date)
        return (start, latest.quantity), [(when, qty) for when, qty in movements if when > start]

    async def ledger_entries(cls, pairs):
        """`{(employee_id, time_off_type_id): [entries]}` for every pair asked for, in one
        query. A balance depends on WHEN each entry happened (an opening balance supersedes
        what came before it; a capped accrual pauses), so `TimeOffType.balance_details` reads
        the entries rather than a sum."""
        pairs = {pair for pair in pairs if pair[0] and pair[1]}
        if not pairs:
            return {}
        rows = await cls.filter(
            Q(employee__in=sorted({e for e, _ in pairs}))
            & Q(time_off_type__in=sorted({t for _, t in pairs}))
        ).all()
        grouped = {}
        for row in rows:
            key = (row.employee_id, row.time_off_type_id)
            if key in pairs:
                grouped.setdefault(key, []).append(row)
        return grouped
