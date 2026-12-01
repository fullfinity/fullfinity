# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from datetime import datetime


class ApprovalEntry(Model):
    """Individual approve/reject action in an approval workflow."""

    _verbose_name = "Approval Entry"
    _order_by = ["action_date DESC"]

    request = ManyToOne(
        "ApprovalRequest",
        related_name="entries",
        on_delete="CASCADE",
        required=True,
        description="Approval Request",
    )
    level_sequence = Integer(
        required=True,
        description="Level",
        hint="The approval level sequence this entry was for",
    )
    level_name = Char(
        max_length=255,
        description="Level Name",
    )
    approver = ManyToOne(
        "User",
        related_name="approval_entries",
        on_delete="SET NULL",
        description="Approver",
        filter="Q(groups__identifier='core_internal')",
        searchable=True,
    )
    action = Selection(
        choices=["Approved", "Rejected"],
        required=True,
        max_length=20,
        description="Action",
    )
    comments = Text(description="Comments")
    action_date = Datetime(
        default=lambda self: utc_now(),
        description="Action Date",
    )

    async def get_display_name(self) -> str:
        await self.fetch_related("approver")
        for record in self:
            if record.approver:
                record.display_name = f"{record.action} by {record.approver.name}"
            else:
                record.display_name = f"{record.action}"
