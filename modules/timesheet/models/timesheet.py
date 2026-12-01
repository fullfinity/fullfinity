# SPDX-License-Identifier: Apache-2.0
from datetime import date

from fullfinity.engine.base import *


class Timesheet(Model):
    """A single unit of time logged by a user on a given day — the shared time-logging
    ledger for the whole product.

    The base record carries only what every timesheet has in common: who logged it, the
    day, how many hours, and a free-text note. Apps that own *work* extend this via
    `__inherit__` to add the object the time was spent on, and extend `_work_labels` so the
    shared lists can name that object in one column (`work`) without this module knowing
    about any of them.

    Who extends it, and why the layering looks the way it does:

        timesheet ................. this model. Deliberately project-agnostic: no task, no
                                    ticket. Its own app, because "my week" spans whatever
                                    work a person did, not one app's records.
         ├── projects ............. adds `task`. Free of billing — tracking time against a
         │                          task is near-universal (estimates, capacity, progress),
         │                          so it must not require invoicing.
         ├── timesheet_invoicing .. [implicit] adds `is_billable` / `invoice_line`, and
         │    │                     `billable_filter()` — the ONE seam every billing path
         │    │                     filters through.
         │    ├── project_invoicing .. [implicit] bills project time
         │    └── helpdesk_sale ...... [implicit] adds `ticket`, bills support time against
         │                             a prepaid contract. `ticket` lives HERE, not in
         │                             `helpdesk`, because per-ticket time logging is a
         │                             billing practice (MSP retainers) — a support desk
         │                             that doesn't bill doesn't log time per incident.
         ├── timesheet_advanced ... [implicit, enterprise] the weekly grid
         └── timesheet_approval ... manager sign-off; the only one a user installs (toggle)
              └── timesheet_approval_invoicing .. [implicit] gates `billable_filter()` on
                                    approval. Separate from `timesheet_approval` so a
                                    Projects-without-invoicing install can switch approval
                                    on without pulling in the accounting stack.

    Everything marked [implicit] installs itself once both its parents are present — the
    only deliberate choices are the apps themselves and the approval toggle.
    """

    _verbose_name = "Timesheet"
    _name_field = "description"
    _order_by = ["date DESC", "id DESC"]
    _track = True
    _collaborate = True
    _follow_fields = ["user"]

    user = ManyToOne(
        "User",
        related_name="timesheets",
        description="User",
        default=lambda self: get_current_user(self),
        on_delete="SET NULL",
        filter="Q(groups__identifier='core_internal')",
    )
    # Payroll-relevant time with its own company (the logging user's). Created through
    # several internal paths (task/ticket time logging) that bypass the Python default,
    # and there is no always-set company-bearing parent to derive from — so keep it
    # optional with a default rather than a required flag the engine paths would violate.
    company = ManyToOne(
        "Company",
        related_name="timesheets",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
    )
    date = Date(
        required=True,
        default=lambda self: date.today(),
        description="Date",
    )
    hours = Float(default=0.0, required=True, description="Hours")
    description = Char(max_length=255, description="Description")

    # Apps that own the work extend this model to add the object the time was logged
    # against — `projects` adds `task`/`project`, `helpdesk_sale` (not `helpdesk`) adds
    # `ticket` — and surface it as a column on the shared list via view inheritance (see
    # their *_inherit.yaml views). Full layering map in the class docstring above.

    # What the time was spent on — a task, a ticket — named in one column. The approval queue
    # is shared by every app that logs time, so it cannot name an app's own field; without
    # this a manager approving an hour could see who logged it and the note, but not what it
    # was for. Each app that adds a work object extends `_work_labels`.
    work = Char(calculate="compute_work", store=False, description="Work")

    @Model.calculate()
    async def compute_work(self):
        records = list(self)
        if not records:
            return
        labels = await get_model("Timesheet")._work_labels(records)
        for record in records:
            record.work = labels.get(record.id, "")

    async def _work_labels(cls, records):
        """`{timesheet id: label}` for the whole page of `records`. The base knows no work
        object; apps that add one extend this and call super()."""
        return {}

    @Model.validate("hours")
    def validate_hours(self):
        if self.hours is not None and self.hours < 0:
            raise ValidationError("Logged hours cannot be negative.")
