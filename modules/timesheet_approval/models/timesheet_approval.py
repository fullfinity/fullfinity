# SPDX-License-Identifier: Apache-2.0
from datetime import datetime

from fullfinity.engine.base import *

_APPROVER_GROUP = "timesheet_manager_group"

# Writable even while the entry is frozen — the workflow has to be able to move the record
# on (approve, send back, reopen) without lifting the freeze on the hours themselves.
_WORKFLOW_FIELDS = [
    "approval_state",
    "submitted_at",
    "approved_by",
    "approved_at",
    "rejection_reason",
]


class TimesheetApproval(Model):
    """Manager sign-off on logged time.

    Time is entered freely, then **submitted** by whoever logged it and **approved** by a
    timesheet manager. Approval is what makes an hour commercially real: only approved time
    is billable (see the `timesheet_approval_invoicing` bridge), so nobody invoices a
    customer for hours no one signed off on.

    State lives on each entry rather than on a weekly "timesheet period" record. A period
    header would have to answer "is this new entry approved?" every time someone logged an
    hour into an already-approved week, and stay reconciled with its children forever. With
    per-entry state a late entry is simply Draft — correct by construction, nothing to
    reconcile — and the billing gate is one more condition on the query that already filters
    billable time.
    """

    __inherit__ = "Timesheet"

    # Freeze submitted and approved time: once someone has signed off on an hour, silently
    # editing it invalidates the sign-off (and, downstream, what the customer was billed).
    # Rejected entries stay editable on purpose — that is what sending one back is for.
    #
    # A rule of our own, alongside whatever else freezes this model — `timesheet_invoicing`
    # freezes invoiced time under the id "invoiced". Neither rewrites the other; both apply.
    # Split in two so the message can name the actual remedy, which differs.
    _controlled_edits = [
        {
            "id": "approved",
            "condition": "Q(approval_state__eq='Approved')",
            "exclusions": _WORKFLOW_FIELDS,
            "message": "This time has been approved. Ask your manager to reopen it before editing.",
        },
        {
            "id": "submitted",
            "condition": "Q(approval_state__eq='Submitted')",
            "exclusions": _WORKFLOW_FIELDS,
            "message": "This time is waiting for approval. Ask your manager to send it back before editing.",
        },
    ]

    approval_state = Selection(
        choices=["Draft", "Submitted", "Approved", "Rejected"],
        default="Draft",
        required=True,
        description="Approval",
        hint="Only approved time can be billed.",
    )
    submitted_at = Datetime(description="Submitted On")
    approved_by = ManyToOne(
        "User",
        related_name="approved_timesheets",
        on_delete="SET NULL",
        description="Approved By",
    )
    approved_at = Datetime(description="Approved On")
    rejection_reason = Char(
        max_length=255,
        description="Sent Back Because",
        hint="Shown to whoever logged the time so they can correct it and resubmit.",
    )

    async def _assert_approver(cls):
        """Only a timesheet manager approves or sends back.

        Enforced here, not only by the view's `groups:` gate — a view gate hides a button, it
        does not stop the method being called through the API.
        """
        if elevate_ctx.get():
            return
        env = env_ctx.get()
        await env.user.fetch_related("groups")
        if _APPROVER_GROUP not in {g.identifier for g in (env.user.groups or [])}:
            raise AccessError(t("Only a timesheet manager can approve or send back logged time."))

    async def _set_state(cls, records, **vals):
        """Write workflow fields elevated.

        Submitting/approving freezes the entry, and the freeze would otherwise block the very
        write that sets the state. The workflow fields are `_controlled_edits` exclusions, but
        elevating keeps this correct regardless of which other layers are installed.
        """
        with elevate():
            await get_model("Timesheet").update(list(records), **vals)

    @Model.method
    async def action_submit(cls, records):
        """Send logged time for approval. Draft/Rejected → Submitted."""
        for record in records:
            if record.approval_state not in ("Draft", "Rejected"):
                raise UserError(
                    t(
                        "This time is already {state} and cannot be submitted again.",
                        state=(record.approval_state or "").lower(),
                    )
                )
        await cls._set_state(
            records,
            approval_state="Submitted",
            submitted_at=utc_now(),
            rejection_reason=None,
        )

    @Model.method
    async def action_approve(cls, records):
        """Approve submitted time, making it billable."""
        await cls._assert_approver()
        for record in records:
            if record.approval_state != "Submitted":
                raise UserError(t("Only submitted time can be approved."))
        env = env_ctx.get()
        await cls._set_state(
            records,
            approval_state="Approved",
            # No user on a system/elevated flow (an import or a scripted approval) — record
            # the approval without an approver rather than failing on it.
            approved_by=env.user.id if env.user else None,
            approved_at=utc_now(),
        )

    @Model.method
    async def action_reject(cls, records):
        """Send submitted time back to be corrected. Unfreezes the entry."""
        await cls._assert_approver()
        for record in records:
            if record.approval_state != "Submitted":
                raise UserError(t("Only submitted time can be sent back."))
        await cls._set_state(
            records,
            approval_state="Rejected",
            approved_by=None,
            approved_at=None,
        )

    @Model.method
    async def action_reopen(cls, records):
        """Reopen approved time for correction — a manager undoing a sign-off."""
        await cls._assert_approver()
        for record in records:
            if record.approval_state != "Approved":
                raise UserError(t("Only approved time can be reopened."))
        await cls._reopen_guard(records)
        await cls._set_state(
            records,
            approval_state="Draft",
            submitted_at=None,
            approved_by=None,
            approved_at=None,
        )

    async def _reopen_guard(cls, records):
        """Extension point: refuse to reopen time that must not move.

        Nothing to guard here — this module knows only about approval. The billing bridge
        overrides it to refuse reopening time that has already been invoiced.
        """
        return

    async def action_submit_my_time(cls):
        """Submit every unsubmitted entry the current user has logged.

        The bulk path for time typed cell by cell (the weekly grid, a task's Timesheets tab),
        where submitting entries one at a time would be absurd. Scoped to the caller's own
        time, so it is always safe to run — which is why the toolbar offers it with nothing
        ticked (a plain class method: a recordset method would demand a selection). It used to be on no view at all, and returned nothing: a user could log time
        that nothing on screen could send for approval.
        """
        env = env_ctx.get()
        Timesheet = get_model("Timesheet")
        pending = await Timesheet.filter(
            Q(user__id__eq=env.user.id) & Q(approval_state__in=["Draft", "Rejected"])
        ).all()
        if not pending:
            return {
                "type": "notify",
                "color": "orange",
                "title": t("Nothing to submit"),
                "message": t("You have no unsubmitted time."),
            }
        await Timesheet.action_submit(list(pending))
        return {
            "type": "notify",
            "color": "green",
            "message": t_plural(
                "Submitted {count} time entry for approval.",
                "Submitted {count} time entries for approval.",
                count=len(pending),
            ),
        }

    @Model.method
    async def action_submit_selected(cls, records):
        """Submit the ticked entries that can be submitted, and say what was left out.

        A list selection mixes states (a week holds approved days beside new ones), so the
        toolbar takes what qualifies rather than refusing the whole selection over one row —
        the single-record `action_submit` keeps its refusal, where it is a real mistake.
        """
        ready = [r for r in records if r.approval_state in ("Draft", "Rejected")]
        if not ready:
            return {
                "type": "notify",
                "color": "orange",
                "title": t("Nothing to submit"),
                "message": t("The selected time has already been submitted or approved."),
            }
        await cls.action_submit(ready)
        return cls._bulk_result(
            t_plural(
                "Submitted {count} time entry for approval.",
                "Submitted {count} time entries for approval.",
                count=len(ready),
            ),
            len(records) - len(ready),
        )

    @Model.method
    async def action_approve_selected(cls, records):
        """Approve the ticked entries that are waiting for approval."""
        await cls._assert_approver()
        ready = [r for r in records if r.approval_state == "Submitted"]
        if not ready:
            return {
                "type": "notify",
                "color": "orange",
                "title": t("Nothing to approve"),
                "message": t("None of the selected time is waiting for approval."),
            }
        await cls.action_approve(ready)
        return cls._bulk_result(
            t_plural("Approved {count} time entry.", "Approved {count} time entries.", count=len(ready)),
            len(records) - len(ready),
        )

    def _bulk_result(cls, done_message, skipped):
        parts = [done_message]
        if skipped:
            parts.append(
                t_plural(
                    "{count} was skipped because it was not in the right status.",
                    "{count} were skipped because they were not in the right status.",
                    count=skipped,
                )
            )
        return {"type": "notify", "color": "green" if not skipped else "orange", "message": " ".join(parts)}
