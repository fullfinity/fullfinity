# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
import inspect
from datetime import timedelta
from fullfinity.engine.fields import field_label, model_label


class CronJob(Model):
    _verbose_name = "Scheduled Job"
    # `status` is the scheduler's run flag (Scheduled/Queued/Running), written by the engine
    # around every run — not a business workflow. Nothing locks: a running job stays editable.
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
            "Queued",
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
        """Queue a run of this job now, without waiting for it to fall due.

        Returns at once; the run's progress is shown to whoever pressed the button. Refused while
        a run is already queued or running — two runs of one job never overlap.
        """
        await self.fetch_related("model")

        if not self.model or not self.method:
            raise UserError(
                t("{job} has no {model_label} and {method_label} to run.",
                  job=self.name,
                  model_label=field_label("CronJob", "model"),
                  method_label=field_label("CronJob", "method"))
            )

        if self.status in ("Queued", "Running"):
            return {
                "type": "notify", "color": "orange",
                "title": t("Already running"),
                "message": t("{job} is already queued or running. Wait for it to finish.", job=self.name),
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

        # Queued, not run here: the run is the scheduled job's own (as the system, in its own
        # transaction, recorded in Runs), exactly as when it falls due — only sooner. The toast
        # follows it to its end.
        from fullfinity.engine.scheduler import queue_cron_run

        job = await queue_cron_run(self)
        if job is None:
            return {
                "type": "notify", "color": "orange",
                "title": t("Already running"),
                "message": t("{job} is already queued or running. Wait for it to finish.", job=self.name),
            }
        return job.progress_result()

    async def queue_run(self):
        """Queue a run of this job now — from code, for work a button asks for that the job does
        (no checks, no message: Run Now is the button). Returns the queued run, or None when a run
        is already queued or running, which will do the work anyway."""
        from fullfinity.engine.scheduler import queue_cron_run

        return await queue_cron_run(self) if self.active else None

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
