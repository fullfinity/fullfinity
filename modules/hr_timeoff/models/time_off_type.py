# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float


class TimeOffType(Model):
    """A kind of time off (Annual, Sick, Unpaid, …). Carries the policy knobs;
    the actual balance lives in the TimeOffLedger, never on this record."""

    _verbose_name = "Time Off Type"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Time Off Type", translate=True)
    active = Boolean(default=True, description="Active")
    color = Char(max_length=32, description="Color")
    unit = Selection(
        choices=["Day", "Hour"],
        default="Day",
        description="Unit",
        hint="Whether requests of this type are measured in working days or hours.",
    )
    requires_approval = Boolean(
        default=True,
        description="Requires Approval",
        hint="If off, a submitted request is approved immediately (self-service).",
    )
    requires_hr_approval = Boolean(
        default=False,
        description="Requires HR Approval",
        hint="Add a second approval step: after the manager approves, an HR officer "
        "must also sign off before the time off is granted. Only applies when Requires "
        "Approval is on.",
    )
    is_paid = Boolean(default=True, description="Paid")
    # Accumulating paid leave (annual leave carried forward, or paid out on leaving) is
    # salary earned and not yet paid, so its untaken balance is owed from the day it is
    # earned; leave that lapses when unused (most sick leave) owes nothing. A policy fact
    # about the leave type, declared here, never inferred from its name — payroll values
    # the flagged balances and the ledger carries them as a provision.
    accrue_liability = Boolean(
        default=False,
        description="Accrue Liability",
        hint="Untaken balance is pay the company owes (accumulating paid leave, such as "
        "annual leave). With payroll accounting it is carried as a provision in the ledger.",
    )
    allow_negative = Boolean(
        default=False,
        description="Allow Negative Balance",
        hint="If off, a request that would overdraw the balance is blocked.",
    )
    accrual_plan = ManyToOne(
        "AccrualPlan",
        related_name="time_off_types",
        on_delete="SET NULL",
        description="Accrual Plan",
        hint="If set, entitlement accrues continuously from the hire date per the "
        "plan. If empty, the balance is purely manual allocations.",
    )

    # Shipped-data lineage, deliberately not on the form. hr_timeoff ships a generic Annual,
    # Sick and Unpaid type on every install; a country pack (or the demo) that ships its own
    # policy for one of them names it here, and the generic one is archived while nothing
    # has been booked against it — so a UAE install has the UAE Annual leave, not that AND
    # a generic "Annual" beside it. Each pack keeps its OWN record (rather than rewriting the
    # generic one) because a group with entities in two countries needs both policies.
    replaces = ManyToOne(
        "TimeOffType",
        related_name="replaced_by",
        on_delete="SET NULL",
        description="Replaces",
        hint="The standard time off type this one stands in for.",
    )

    async def create(cls, records):
        result = await super().create(records)
        # Only a DATA FILE retires the type it replaces. Its install runs with no company
        # selection, so the "is it in use?" probe sees every company's bookings; a person
        # creating a type sees only the companies they have selected, and could archive a
        # type another company is using.
        declared = [r for r in result if r.replaces_id and r.ctx.get("from_data_file")]
        if declared:
            await cls._retire_replaced(declared)
        return result

    async def _retire_replaced(cls, types):
        """Archive the types `types` replace, where nothing references them yet.

        A replaced type that already carries bookings (allocations, requests) stays active: those balances are real, and only the company can decide to
        retire them. Archiving is reversible and nulls nothing (see the three-dot menu)."""
        replaced_ids = sorted({t.replaces_id for t in types if t.active and t.replaces_id})
        if not replaced_ids:
            return []
        with elevate():
            candidates = await cls.filter(id__in=replaced_ids, active=True).all()
            unused = []
            for candidate in candidates:
                if await get_model("TimeOffLedger").filter(time_off_type=candidate.id).include_archived().first():
                    continue
                if await get_model("TimeOffRequest").filter(time_off_type=candidate.id).include_archived().first():
                    continue
                unused.append(candidate)
            if unused:
                await cls.update(unused, active=False)
        return unused

    @Model.validate("requires_approval", "requires_hr_approval")
    async def _check_approval_chain(self):
        for record in self:
            if record.requires_hr_approval and not record.requires_approval:
                raise ValidationError(
                    "HR approval is a second step after manager approval — enable "
                    "'Requires Approval' first, or turn off 'Requires HR Approval'."
                )

    async def balance_for(self, employee, as_of=None):
        """Available balance as of `as_of`: see `balances_for`."""
        return (await get_model("TimeOffType").balances_for([(employee, self, as_of)]))[0]

    async def balances_for(cls, rows):
        """The available balance for each `(employee, time_off_type, as_of)` in `rows`, in
        order — the one definition of a balance, answered for a whole page at once."""
        return [detail["available"] for detail in await cls.balance_details(rows)]

    async def balance_details(cls, rows):
        """What makes up each `(employee, time_off_type, as_of)` balance in `rows`, in order:
        `{available, opening, accrued, allocated, taken}`, with
        available = opening + accrued + allocated − taken.

        The ledger is read in ONE query for the page. Its latest Opening Balance on or before
        `as_of` is the starting point (`TimeOffLedger.split_at_opening`); `opening` is that
        quantity (None when there is none), and allocated/taken are the positive and negative
        entries after it — so a migrated balance never shows up as time given or time taken.
        A type with an accrual plan adds what the plan has earned since that starting point
        (`AccrualPlan.balance_with`, which walks the entries when a cap makes WHEN matter);
        `accrued` is that share. A type without one is its entries alone."""
        TimeOffLedger = get_model("TimeOffLedger")
        if not rows:
            return []
        for _, ltype, _ in rows:
            await ltype.fetch_related("accrual_plan")
        entries = await TimeOffLedger.ledger_entries(
            [(employee.id, ltype.id) for employee, ltype, _ in rows]
        )
        details = []
        for employee, ltype, as_of in rows:
            own = entries.get((employee.id, ltype.id), [])
            as_of = as_of or await company_today(employee.company_id)
            opening, applied = TimeOffLedger.split_at_opening(own, as_of)
            start = opening[1] if opening else 0.0
            allocated = sum(qty for _, qty in applied if qty > 0)
            taken = -sum(qty for _, qty in applied if qty < 0)
            if ltype.accrual_plan:
                available = await ltype.accrual_plan.balance_with(employee, own, as_of)
            else:
                available = start + allocated - taken
            available = round_float(available, digits=2)
            details.append({
                "available": available,
                "opening": round_float(start, digits=2) if opening else None,
                "accrued": round_float(available - start - allocated + taken, digits=2)
                if ltype.accrual_plan else 0.0,
                "allocated": round_float(allocated, digits=2),
                "taken": round_float(taken, digits=2),
            })
        return details
