# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class CampaignRecipient(Model):
    """Per-recipient ledger for one campaign — the stats source and the dedup key.

    Each row is one intended send; it carries a snapshot of the destination (``email`` /
    ``number``) and links to the ``Message`` queue row that actually delivers and records
    the open/click/bounce. The rollup cron folds those `Message` signals back onto the
    mirrored booleans here, and the ``Campaign`` rates aggregate from these rows.

    ``_unique_together=[("campaign", "email")]`` guarantees the same address is never sent
    the same campaign twice.
    """

    _verbose_name = "Campaign Recipient"
    _name_field = "contact"
    _order_by = ["created_date DESC"]
    _unique_together = [("campaign", "email")]
    _composite_indexes = [["campaign", "state"]]
    # Nothing locks: the status is a delivery ledger the system writes (the rollup cron, the
    # unsubscribe link, a cancelled send) — every state moves on from the queue's signals,
    # and the rows are read-only on the campaign. The campaign's own freeze guards what was sent.
    _controlled_edits = []

    campaign = ManyToOne(
        "Campaign", related_name="recipients", required=True, on_delete="CASCADE", description="Campaign",
    )
    variant = ManyToOne(
        "CampaignVariant", related_name="recipients", on_delete="SET NULL", description="A/B Variant",
    )
    contact = ManyToOne("Contact", related_name="campaign_recipients", on_delete="SET NULL", description="Contact")
    res_id = Integer(nullable=True, description="Target Record ID")
    message = ManyToOne(
        "Message", related_name="campaign_recipients", on_delete="SET NULL", description="Message",
    )
    email = Char(max_length=255, description="Email")
    number = Char(max_length=64, description="Phone")
    state = Selection(
        choices=[
            "Outgoing",
            "Sent",
            "Delivered",
            "Opened",
            "Clicked",
            "Bounced",
            "Unsubscribed",
            "Failed",
            # Withheld at send time: the recipient opted out after the message was queued.
            "Suppressed",
            # Withheld because the campaign was cancelled before this row was sent.
            "Cancelled",
        ],
        default="Outgoing",
        description="Status",
    )
    opened = Boolean(default=False, description="Opened")
    clicked = Boolean(default=False, description="Clicked")
    bounced = Boolean(default=False, description="Bounced")
    unsubscribed = Boolean(default=False, description="Unsubscribed")

    async def sync_from_message(self):
        """Fold this recipient's linked queue-row signals (open/click/bounce/state) onto the
        mirrored fields. Returns True if anything changed (so the rollup can batch-recompute
        campaign rates only when needed)."""
        await self.fetch_related("message")
        msg = self.message
        if not msg:
            return False
        # A WhatsApp "Read" receipt is the phone-channel equivalent of an email open.
        opened = bool(msg.opened_at) or (msg.open_count) > 0 or msg.send_state == "Read"
        clicked = bool(msg.clicked_at) or (msg.click_count) > 0
        bounced = bool(msg.bounced)
        # Derive the ledger state from the strongest signal (later states win).
        state = self.state
        if self.unsubscribed:
            state = "Unsubscribed"
        elif bounced:
            state = "Bounced"
        elif clicked:
            state = "Clicked"
        elif opened:
            state = "Opened"
        elif msg.send_state == "Delivered":
            state = "Delivered"
        elif msg.send_state in ("Sent", "Received"):
            state = "Sent"
        elif msg.send_state == "Withheld":
            # Cancelling the campaign withholds its queue too; that is not an opt-out.
            state = "Cancelled" if self.state == "Cancelled" else "Suppressed"
        elif msg.send_state == "Failed":
            state = "Failed"
        vals = {}
        if opened != self.opened:
            vals["opened"] = opened
        if clicked != self.clicked:
            vals["clicked"] = clicked
        if bounced != self.bounced:
            vals["bounced"] = bounced
        if state != self.state:
            vals["state"] = state
        if vals:
            await self.update(**vals)
            if vals.get("bounced") and self.email:
                await get_model("SuppressionList").record_bounce(self.email)
            return True
        return False
