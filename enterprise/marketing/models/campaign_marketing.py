# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class CampaignMarketing(Model):
    """Marks a Campaign that backs an automation step so it's hidden from the standalone
    blast list — an automation campaign is delivered per-participant by the flow engine, not
    sent as a one-off. Gated: this value is omitted from serialize() without a license."""

    __inherit__ = "Campaign"

    is_automation = Boolean(default=False, description="Automation Campaign")

    async def _assert_can_send(self):
        """An automation campaign goes to one participant at a time, as its step is reached.
        Sent from the campaign form it would go to the campaign's own audience instead — a
        second, unrelated blast — so that is refused."""
        if self.is_automation:
            raise UserError(
                "This campaign is sent by its automation, one participant at a time. "
                "Design it here; the automation sends it."
            )
        return await super()._assert_can_send()

    async def action_schedule(self, when=None):
        if self.is_automation:
            raise UserError(
                "This campaign is sent by its automation, one participant at a time. "
                "Design it here; the automation sends it."
            )
        return await super().action_schedule(when)
