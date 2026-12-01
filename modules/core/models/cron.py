# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
import inspect
from datetime import timedelta, datetime, timezone
from fullfinity.engine.fields import field_label, model_label


class CronJob(Model):
    _verbose_name = "Cron Job"
    # `status` is the scheduler's run flag (Scheduled/Running), written by the engine around
    # every run — not a business workflow. Nothing locks: a running job stays editable.
    _controlled_edits = []
    """Model to define a cron job with frequency and unit options."""

    name = Char(max_length=255, description="Name", required=True)

    model = ManyToOne(
        "ModelRegistry",
        related_name="cron_jobs",
        description="Model",
        on_delete="CASCADE",
        # A junction table is engine plumbing with no methods to call — it is never the
        # answer to "which model", so it does not belong in the picker.
        filter="Q(is_through_table=False)",
    )
    method = Char(max_length=255, description="Method to execute on the model")

    # Frequency: an integer field representing the number of time units
    frequency = Integer(default=1, description="Frequency")

    # Frequency unit: selection field to define the unit (Minutes, Hours, Days, etc.)
    frequency_unit = Selection(
        choices=["Minutes", "Hours", "Days", "Months", "Years"],
        default="Minutes",  # Default to minutes
        max_length=10,
        description="Frequency Unit",
    )
    status = Selection(
        choices=[
            "Scheduled",
            "Running",
        ],
        default="Scheduled",
        max_length=100,
        description="Status",
    )
    next_run = Datetime(description="Next scheduled run")
    last_run = Datetime(description="Last time the job was run")
    active = Boolean(default=True, description="Is the cron job active?")
    module = Char(max_length=255, description="Owning module")

    async def create(cls, records):
        """Override create to calculate next_run time."""
        # Calculate next_run for records that have last_run but no next_run
        for record in records:
            if "next_run" not in record and record.get("last_run"):
                # Create temp instance to use calculate_next_run
                temp = cls.__new__(cls)
                temp.last_run = record.get("last_run")
                temp.frequency = record.get("frequency", 1)
                temp.frequency_unit = record.get("frequency_unit", "Hours")
                record["next_run"] = temp.calculate_next_run()

        return await super().create(records)

    async def update(cls, records, **vals):
        """Override update to recalculate next_run when last_run changes."""
        # If last_run is being updated but next_run is not, calculate it
        if "last_run" in vals and "next_run" not in vals:
            for record in records:
                record.last_run = vals["last_run"]
                vals["next_run"] = record.calculate_next_run()
                break  # Same value for all records

        return await super().update(records, **vals)

    async def action_run_now(self):
        """Run this job now, without waiting for its next scheduled sweep.

        Reports what happened rather than succeeding silently: a job that did nothing because
        another run held it looks identical to one that finished, and the difference matters to
        whoever pressed the button.
        """
        await self.fetch_related("model")

        if not self.model or not self.method:
            raise UserError(
                t("{job} has no {model_label} and {method_label} to run.",
                  job=self.name,
                  model_label=field_label("CronJob", "model"),
                  method_label=field_label("CronJob", "method"))
            )

        if self.status == "Running":
            return {
                "type": "notify", "color": "orange",
                "title": t("Already running"),
                "message": t("{job} is already running. Wait for it to finish.", job=self.name),
            }

        target = get_model(self.model.name)
        if not hasattr(target, self.method):
            # Dynamic by nature: the method name is data on the record, so this is the one
            # place a lookup by string is unavoidable. Checked before running so a typo reads
            # as a message rather than an AttributeError traceback in a modal.
            raise UserError(
                t("{model} has no method named '{method}'.",
                  model=model_label(target), method=self.method)
            )

        # A job is invoked as `Model.method()` with no record, so it has to be a `cls`-first
        # method. An instance method resolves fine and then dies inside the runner on a missing
        # `self`, which surfaces as Python's own wording several frames deep. Named here
        # instead, because the fix is to point the job at a different method.
        candidate = getattr(target, self.method)
        if not inspect.ismethod(candidate):
            raise UserError(
                t("'{method}' on {model} runs against a single record, so a scheduled job "
                  "cannot call it. A job's method must take the model itself.",
                  method=self.method, model=model_label(target))
            )

        from fullfinity.engine.scheduler import execute_job_now

        started = datetime.now(timezone.utc)
        try:
            ran = await execute_job_now(self)
        except Exception as exc:
            # Surfaced as a user error, not a traceback modal: a cron method failing is a
            # thing about THAT job, and the person who pressed the button needs to know which
            # job and why. The scheduler logs the traceback for the unattended case.
            raise UserError(
                t("{job} failed: {error}", job=self.name, error=str(exc))
            ) from exc

        if not ran:
            return {
                "type": "notify", "color": "orange",
                "title": t("Already running"),
                "message": t("A scheduled run of {job} is in progress.", job=self.name),
            }

        # Stamped exactly as a scheduled run does, so the next due time moves and the job does
        # not immediately run again on the following sweep.
        await self.update(last_run=started)

        return {
            "type": "notify", "color": "green",
            "title": t("Done"),
            "message": t("{job} ran successfully.", job=self.name),
        }

    def calculate_next_run(self):
        """Calculate the next run time based on frequency and frequency_unit."""
        if self.last_run:
            now = self.last_run  # Use last_run as the base time for next_run calculation
        else:
            now = utc_now()

        # Adjust next run time based on the frequency and unit
        if self.frequency_unit == "Minutes":
            return now + timedelta(minutes=self.frequency)

        elif self.frequency_unit == "Hours":
            return now + timedelta(hours=self.frequency)
        elif self.frequency_unit == "Days":
            return now + timedelta(days=self.frequency)
        elif self.frequency_unit == "Months":
            # For months, we add an approximate timedelta of 30 days
            return now + timedelta(days=self.frequency * 30)
        elif self.frequency_unit == "Years":
            # For years, we add an approximate timedelta of 365 days
            return now + timedelta(days=self.frequency * 365)
        else:
            raise ValueError(f"Invalid frequency unit: {self.frequency_unit}")
