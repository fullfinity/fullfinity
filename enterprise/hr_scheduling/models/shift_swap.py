# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.utils import ADMIN_GROUP_IDENTIFIER, get_current_user_group_identifiers


class ShiftSwap(Model):
    """An employee handing one of their published shifts to a colleague.

    The assigned employee **offers** a shift for swap (:meth:`WorkShift._offer_swap`); a
    colleague who can actually work it **claims** it; the planner **approves** — which
    reassigns the shift to the claimer and declines any other claims. A claim is only
    placed by someone with no clash over the shift's window (leave, declared
    unavailability, or another shift), so an approved swap never introduces a conflict.
    """

    _verbose_name = "Shift Swap"
    # A decided swap is history: approving one reassigned the shift, declining it closed it.
    _controlled_edits = [{
        "id": "swap_decided",
        "condition": "Q(state__in=['Approved', 'Declined'])",
        "exclusions": ["state"],
        "message": "This swap has already been decided. Reassign the shift itself to change "
                   "who works it.",
    }]
    _name_field = "name"
    _order_by = ["created_date DESC"]
    _track = True
    _collaborate = True
    _follow_fields = ["offered_by.work_contact", "claimed_by.work_contact"]

    name = Char(max_length=255, description="Swap", calculate="compute_name", store=True)
    shift = ManyToOne(
        "WorkShift",
        related_name="swaps",
        on_delete="CASCADE",
        required=True,
        description="Shift",
    )
    offered_by = ManyToOne(
        "Employee",
        related_name="shift_swaps_offered",
        on_delete="CASCADE",
        required=True,
        description="Offered By",
    )
    claimed_by = ManyToOne(
        "Employee",
        related_name="shift_swaps_claimed",
        on_delete="SET NULL",
        description="Claimed By",
        hint="The colleague taking over the shift, once someone claims the offer.",
    )
    state = Selection(
        choices=["Offered", "Claimed", "Approved", "Declined"],
        default="Offered",
        description="Status",
    )
    note = Text(description="Note", hint="Optional message — why you need cover for this shift.")
    # Inherit the company from the shift (required) so the record-rule scope holds and the
    # value resolves at form-open, not only on save.
    company = ManyToOne(
        "Company",
        related_name="shift_swaps",
        on_delete="CASCADE",
        description="Company",
        related_field="shift__company",
    )

    @Model.calculate("offered_by", "claimed_by", "shift")
    async def compute_name(self):
        for record in self:
            frm = record.offered_by.name if record.offered_by else "?"
            to = record.claimed_by.name if record.claimed_by else "open"
            shift = record.shift.name if record.shift else "?"
            record.name = f"{frm} → {to} · {shift}"

    async def _current_employee(cls):
        env = env_ctx.get()
        if not (env and env.user_id):
            return None
        return await get_model("Employee").filter(user=env.user_id).first()

    @Model.method
    async def action_claim(cls, records):
        """Claim an offered swap, as the current user's employee — you're volunteering to
        take the shift. The planner still has to approve before it's reassigned."""
        for record in records:
            await cls._claim_one(record)

    async def _claim_one(cls, record):
        Configuration = get_model("Configuration")
        WorkShift = get_model("WorkShift")
        if await Configuration.get_config("scheduling_swaps", record.company_id) is False:
            raise UserError("Shift swaps are turned off in Scheduling Setup.")
        if record.state != "Offered":
            raise UserError("This swap isn't open to claim.")
        me = await cls._current_employee()
        if not me:
            raise UserError("Your login isn't linked to an employee record, so you can't claim a swap.")
        if me.id == record.offered_by_id:
            raise UserError("You offered this shift — you can't claim it back.")
        await record.fetch_related("shift")
        shift = record.shift
        if not shift or shift.employee_id != record.offered_by_id:
            raise UserError("This shift has already changed hands.")
        if await WorkShift._would_conflict(me.id, shift.start_datetime, shift.end_datetime):
            raise UserError(
                "You can't take this shift — it clashes with your time off, your declared "
                "unavailability, or another shift you're already on."
            )
        await record.update(claimed_by=me, state="Claimed")

    @Model.method
    async def action_approve(cls, records):
        """Approve a claimed swap: reassign the shift to the claimer and decline any other
        claims on the same shift. The planner-facing button."""
        for record in records:
            await cls._approve_one(record)

    async def _approve_one(cls, record):
        await record.fetch_related("shift", "claimed_by")
        shift, claimer = record.shift, record.claimed_by
        if record.state != "Claimed":
            raise UserError("Only a claimed swap can be approved.")
        if not (shift and claimer):
            raise UserError("This swap is missing its shift or the colleague taking it.")
        await shift.update(employee=claimer, department=claimer.department_id or shift.department_id)
        await record.update(state="Approved")
        # Decline any other open offers/claims on the same shift.
        siblings = await cls.filter(
            Q(shift=shift.id) & ~Q(id=record.id) & Q(state__in=["Offered", "Claimed"])
        ).all()
        if siblings:
            await cls.update(siblings, state="Declined")

    @Model.method
    async def action_decline(cls, records):
        """Withdraw or reject a swap. An already-approved swap can't be undone here —
        reassign the shift directly instead."""
        # Any colleague may SEE an offered swap (so they can claim it), and the record rule
        # lets them write it for the same reason — so who may close one is decided here: the
        # two people in it, or a planner. Otherwise anyone could withdraw a colleague's offer.
        held = get_current_user_group_identifiers()
        planner = bool(held & {"scheduling_manager_group", ADMIN_GROUP_IDENTIFIER})
        me = None if planner else await cls._current_employee()
        for record in records:
            if record.state == "Approved":
                raise UserError("An approved swap can't be declined — reassign the shift instead.")
            if not planner and not (me and me.id in (record.offered_by_id, record.claimed_by_id)):
                raise UserError("Only the colleagues in this swap or a planner can decline it.")
            await record.update(state="Declined")
