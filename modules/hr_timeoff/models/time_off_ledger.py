# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q


class TimeOffLedger(Model):
    """The single source of truth for time off balances. Every grant, accrual,
    adjustment, and approved request is one signed entry; the balance for an
    (employee, time_off_type) is **always** the sum of its entries — there is no
    denormalized balance field that can drift.

    Sign convention: allocations/accruals are positive (they add entitlement);
    an approved request is negative (it consumes it)."""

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
        hint="Positive = entitlement granted; negative = time taken.",
        # Days or hours, per the time off type — the number is meaningless without it.
        suffix_field="time_off_type__unit",
    )
    source = Selection(
        # No "Accrual": accrual is continuous and never posted (AccrualPlan.balance_with), so
        # a hand-made accrual entry would count the same entitlement twice.
        choices=["Allocation", "Request", "Adjustment"],
        default="Allocation",
        description="Source",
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

    async def ledger_sum(cls, employee, time_off_type):
        """Sum of posted ledger entries for an (employee, time_off_type): manual
        allocations + adjustments − approved time taken. Accrued entitlement is NOT
        here — it is computed virtually by AccrualPlan; use TimeOffType.balance_for for
        the full available balance."""
        emp_id = employee if isinstance(employee, int) else employee.id
        type_id = time_off_type if isinstance(time_off_type, int) else time_off_type.id
        return (await cls.ledger_sums([(emp_id, type_id)])).get((emp_id, type_id), 0.0)

    async def ledger_sums(cls, pairs):
        """`{(employee_id, time_off_type_id): sum}` for every pair asked for, in one grouped
        query (a pair with no entries is simply absent — its sum is 0)."""
        pairs = {pair for pair in pairs if pair[0] and pair[1]}
        if not pairs:
            return {}
        rows = await (
            cls.filter(
                Q(employee__in=sorted({e for e, _ in pairs}))
                & Q(time_off_type__in=sorted({t for _, t in pairs}))
            )
            .order_by()
            .annotate(total=Sum("quantity"))
            .group_by("employee__id", "time_off_type__id")
            .all()
        )
        sums = {}
        for row in rows:
            key = (row["employee__id"], row["time_off_type__id"])
            if key in pairs:
                sums[key] = round(float(row["total"] or 0.0), 2)
        return sums

    async def ledger_entries(cls, pairs):
        """`{(employee_id, time_off_type_id): [entries]}` for every pair asked for, in one
        query — for a balance that depends on WHEN each entry happened (a capped accrual)."""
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
