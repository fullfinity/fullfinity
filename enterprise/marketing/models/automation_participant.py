# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class AutomationParticipant(Model):
    """A record enrolled in an automation — one row per (automation, target record). Dedup is
    enforced so the same record can't be enrolled twice."""

    _verbose_name = "Automation Participant"
    _name_field = "contact"
    _order_by = ["enrolled_at DESC"]
    _unique_together = [("automation", "res_id")]
    # Nothing locks: the status is the scheduler's own progress marker, written by the
    # automation cron as the participant walks the flow — never a user's decision.
    _controlled_edits = []

    automation = ManyToOne("Automation", related_name="participants", required=True, on_delete="CASCADE", description="Automation")
    res_id = Integer(nullable=True, required=True, description="Record ID")
    contact = ManyToOne("Contact", related_name="automation_participations", on_delete="SET NULL", description="Contact")
    state = Selection(choices=["Running", "Completed", "Unlinked"], default="Running", description="Status")
    enrolled_at = Datetime(default=lambda self: utc_now(), description="Enrolled At")

    runs = OneToMany("AutomationRun", "participant", description="Runs")


class AutomationRun(Model):
    """A single (participant × step) execution — the scheduler's work list. A run is
    ``Scheduled`` until its ``schedule_date`` arrives; the cron then evaluates its trigger,
    executes the step, and marks it ``Processed`` (or ``Rejected`` if the condition failed,
    short-circuiting that subtree). ``campaign_recipient`` links the send this step produced so
    child steps can branch on its engagement."""

    _verbose_name = "Automation Run"
    _name_field = "step"
    _order_by = ["schedule_date ASC"]
    _composite_indexes = [["state", "schedule_date"]]
    # Nothing locks: a run is the scheduler's work item — the cron writes every state
    # (processed, rejected, cancelled, error) as it executes the step.
    _controlled_edits = []

    participant = ManyToOne("AutomationParticipant", related_name="runs", required=True, on_delete="CASCADE", description="Participant")
    step = ManyToOne("AutomationStep", related_name="runs", required=True, on_delete="CASCADE", description="Step")
    state = Selection(
        choices=["Scheduled", "Processed", "Canceled", "Rejected", "Error"],
        default="Scheduled",
        description="Status",
    )
    schedule_date = Datetime(description="Due At")
    process_date = Datetime(description="Processed At")
    error_message = Text(description="Error")
    campaign_recipient = ManyToOne(
        "CampaignRecipient", related_name="automation_runs", on_delete="SET NULL", description="Send",
    )

    async def process_job(self):
        """Process this run if it is still due — a background job (queued by Automation.cron_process)."""
        if self.state != "Scheduled" or (self.schedule_date and self.schedule_date > utc_now()):
            return
        await self.fetch_related("participant", "step")
        await self.participant.fetch_related("automation")
        automation = self.participant.automation
        if automation and automation.state == "Running":
            await automation.process_run(self)
