# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import get_model, Q, elevate


async def post_install():
    """Grandfather the time that predates approval.

    Adding `approval_state` backfills every existing row with the field default, Draft — and
    Draft time is not billable. Without this, switching approval on would retroactively block
    invoicing for every hour ever logged, including time already agreed with a customer, and
    a manager would have to sign off on months of history before anyone could bill again.

    Nobody could have approved that time (there was no approval step), and it was billable
    the day before, so the honest reading is that it is already settled: mark what exists at
    install time as Approved, leaving `approved_by`/`approved_at` empty because no one
    actually signed it. Only time logged from here on goes through the workflow.

    Note: on an uninstall/reinstall this also grandfathers anything left in Draft from the
    previous install. That is a rare admin action, and the alternative — silently blocking
    billing — is the worse failure.
    """
    Timesheet = get_model("Timesheet")
    with elevate():
        existing = await Timesheet.filter(Q(approval_state__eq="Draft")).all()
        if existing:
            await Timesheet.update(list(existing), approval_state="Approved")
