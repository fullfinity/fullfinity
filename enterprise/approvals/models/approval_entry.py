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
    )
    action = Selection(
        choices=["Approved", "Rejected"],
        required=True,
        max_length=20,
        description="Action",
    )
    comments = Text(description="Comments")
    action_date = Datetime(
        default=lambda self: datetime.now(),
        description="Action Date",
    )

    async def get_display_name(self) -> str:
        if self.approver:
            await self.fetch_related("approver")
            self.display_name = f"{self.action} by {self.approver.name}"
        else:
            self.display_name = f"{self.action}"
