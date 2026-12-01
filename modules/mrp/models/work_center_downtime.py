# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class WorkCenterDowntimeReason(Model):
    """Why a work centre stopped.

    A short, shared vocabulary rather than free text, because the whole value of
    recording downtime is being able to add it up: "waiting on material" across every
    machine for a month is an answer, and forty spellings of it is not.
    """

    _verbose_name = "Downtime Reason"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(max_length=64, required=True, description="Reason", translate=True)
    sequence = Integer(default=10, description="Sequence")
    active = Boolean(default=True, description="Active")
    is_planned = Boolean(
        default=False,
        description="Planned Stop",
        hint="A scheduled stop — maintenance, changeover, a shift the machine is not "
             "staffed for. Planned stops are downtime, but they are not breakdowns, so "
             "they are counted separately.",
    )


class WorkCenterDowntime(Model):
    """A stretch of time a work centre could not work.

    Two things read this. Availability — the first term of OEE — is the share of
    planned time the machine was actually able to run, and it can only be measured
    against something that records the rest. And the scheduler: a machine that is down
    cannot be planned into, which it could not know while downtime existed nowhere.
    """

    _verbose_name = "Work Centre Downtime"
    _name_field = "reason"
    _order_by = ["date_start DESC"]
    _track = True

    work_center = ManyToOne(
        "WorkCenter",
        related_name="downtimes",
        required=True,
        on_delete="CASCADE",
        description="Work Center",
    )
    reason = ManyToOne(
        "WorkCenterDowntimeReason",
        related_name="downtimes",
        required=True,
        on_delete="RESTRICT",
        description="Reason",
    )
    date_start = Datetime(
        required=True,
        default=lambda self: utc_now(),
        description="From",
    )
    # Empty means it is still down — which is what makes a work centre "blocked" right
    # now, rather than a second flag that could disagree with the record.
    date_end = Datetime(
        description="Until",
        hint="Leave empty while the work centre is still down.",
    )
    duration = Float(
        default=0.0,
        description="Duration (min)",
        calculate="compute_duration",
        store=True,
        readonly=True,
    )
    note = Text(description="Notes")

    company = ManyToOne(
        "Company",
        related_name="work_center_downtimes",
        description="Company",
        related_field="work_center__company",
        store=True,
        on_delete="CASCADE",
    )

    @Model.calculate("date_start", "date_end")
    async def compute_duration(self):
        for record in self:
            if record.date_start and record.date_end:
                record.duration = (
                    record.date_end - record.date_start
                ).total_seconds() / 60.0
            else:
                record.duration = 0.0

    @Model.validate("date_end")
    async def validate_period(self):
        if self.date_end and self.date_start and self.date_end < self.date_start:
            raise ValidationError(t("A stop cannot end before it started."))

    async def action_end(self):
        """Close an open stop — the machine is running again."""
        if self.date_end:
            raise UserError(t("This stop has already ended."))
        await self.update(date_end=utc_now())
        return {
            "type": "notify",
            "color": "green",
            "message": t("{work_center} is running again.", work_center=self.work_center.name),
        }
