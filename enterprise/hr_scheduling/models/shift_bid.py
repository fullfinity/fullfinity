# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ShiftBid(Model):
    """An employee's bid to work an open (unassigned) shift.

    Employees see published open shifts and bid on the ones they want; the planner
    reviews the bids on a shift and **accepts** one — which assigns the shift to that
    bidder and declines the rest. A bid is only *placed* by someone who can actually
    work the shift (:meth:`WorkShift._place_bid` guards leave, unavailability and
    double-booking), so an accepted bid never introduces a clash.
    """

    _verbose_name = "Shift Bid"
    # A decided bid is history: accepting one assigned the shift, declining it closed it.
    _controlled_edits = [{
        "id": "bid_decided",
        "condition": "Q(state__in=['Accepted', 'Declined'])",
        "exclusions": ["state"],
        "message": "This bid has already been decided. Reassign the shift itself to change "
                   "who works it.",
    }]
    _name_field = "name"
    _order_by = ["created_date DESC"]
    _track = True
    _collaborate = True
    _follow_fields = ["employee.work_contact"]

    name = Char(max_length=255, description="Bid", calculate="compute_name", store=True)
    shift = ManyToOne(
        "WorkShift",
        related_name="bids",
        on_delete="CASCADE",
        required=True,
        description="Shift",
    )
    employee = ManyToOne(
        "Employee",
        related_name="shift_bids",
        on_delete="CASCADE",
        required=True,
        description="Employee",
    )
    state = Selection(
        choices=["Applied", "Accepted", "Declined"],
        default="Applied",
        description="Status",
    )
    note = Text(description="Note", hint="Optional message to the planner — why you'd be a good fit.")
    # Inherit the company from the shift (required) so the record-rule scope holds and the
    # value resolves at form-open, not only on save.
    company = ManyToOne(
        "Company",
        related_name="shift_bids",
        on_delete="CASCADE",
        description="Company",
        related_field="shift__company",
    )

    @Model.calculate("employee", "shift")
    async def compute_name(self):
        for record in self:
            emp = record.employee.name if record.employee else "?"
            shift = record.shift.name if record.shift else "?"
            record.name = f"{emp} → {shift}"

    @Model.method
    async def action_accept(cls, records):
        """Accept this bid: assign its shift to the bidder and decline the other bids."""
        for record in records:
            await cls._accept_one(record)

    async def _accept_one(cls, record):
        await record.fetch_related("shift", "employee")
        shift, employee = record.shift, record.employee
        if not (shift and employee):
            raise UserError("This bid is missing its shift or employee.")
        if shift.employee_id:
            raise UserError("This shift is already assigned to someone.")
        # Assign — WorkShift.update recomputes the conflict flag for both sides.
        await shift.update(employee=employee, department=employee.department_id or shift.department_id)
        await record.update(state="Accepted")
        # Decline the remaining open bids on the same shift.
        siblings = await cls.filter(
            Q(shift=shift.id) & ~Q(id=record.id) & Q(state="Applied")
        ).all()
        if siblings:
            await cls.update(siblings, state="Declined")

    @Model.method
    async def action_decline(cls, records):
        for record in records:
            if record.state == "Accepted":
                raise UserError("An accepted bid can't be declined — reassign the shift instead.")
            await record.update(state="Declined")
