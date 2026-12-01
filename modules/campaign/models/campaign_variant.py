# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class CampaignVariant(Model):
    """An A/B test arm of a campaign — an alternative subject and/or body sent to a slice of
    the test sample. The winner (by open or click rate over the sample) is sent to the held-
    back remainder of the audience. A variant with no ``body_arch`` reuses the campaign body
    (subject-only test); with one, it's a full content test.
    """

    _verbose_name = "Campaign Variant"
    _order_by = ["campaign ASC", "sequence ASC"]

    campaign = ManyToOne(
        "Campaign", related_name="ab_variants", required=True, on_delete="CASCADE", description="Campaign",
    )
    name = Char(max_length=255, required=True, description="Name")
    subject = Char(max_length=500, description="Subject")
    body_arch = JSON(description="Body (blocks)")
    percentage = Float(default=50.0, description="Share of Test %", hint="Portion of the test sample this arm gets")
    sequence = Integer(default=10, description="Sequence")
    is_winner = Boolean(default=False, description="Winner")

    # Rolled up from the CampaignRecipient rows tagged with this variant — three counts in
    # one grouped query, then the rates as arithmetic over them.
    sent_count = Integer(
        aggregate=Count("recipients", filter=Q(state__nin=["Outgoing", "Failed", "Suppressed", "Cancelled"])),
        store=True, description="Sent",
    )
    opened_count = Integer(
        aggregate=Count("recipients", filter=Q(opened=True)), store=True, description="Opened"
    )
    clicked_count = Integer(
        aggregate=Count("recipients", filter=Q(clicked=True)), store=True, description="Clicked"
    )
    open_rate = Float(calculate="_compute_variant_rates", store=True, description="Open Rate")
    click_rate = Float(calculate="_compute_variant_rates", store=True, description="Click Rate")

    recipients = OneToMany("CampaignRecipient", "variant", description="Recipients", readonly=True)

    @Model.calculate("sent_count", "opened_count", "clicked_count")
    async def _compute_variant_rates(self):
        for record in self:
            sent = record.sent_count
            record.open_rate = round(100.0 * record.opened_count / sent, 2) if sent else 0.0
            record.click_rate = round(100.0 * record.clicked_count / sent, 2) if sent else 0.0

    def _score(self, metric: str) -> float:
        return self.click_rate if metric == "Click Rate" else self.open_rate
