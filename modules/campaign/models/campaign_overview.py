# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.periods import compared, period as reporting_period


class CampaignOverview(Model):
    """Campaign Analytics — a transient overview model rendered by a standard Dashboard-style
    Form view (Card KPIs + a BarChart funnel + a CompactList by-campaign), the same pattern as
    InventoryOverview. Values are computed in `_default_get` (transient models don't persist and
    computed fields don't fire on form load).

    The cards are activity: the campaigns sent in the chosen period and how their messages
    did, each compared with the campaigns sent in the period before. The funnel and the
    by-campaign list break down the same campaigns: those sent in the period."""

    _verbose_name = "Campaign Analytics"
    _transient = True
    _compared_figures = ("campaigns_sent", "emails_delivered", "total_sent", "open_rate", "click_rate")
    _default_period = "Last 90 Days"

    # KPI cards (for the period)
    campaigns_sent = Integer(description="Campaigns Sent", store=False, hint="Campaigns sent in the period.")
    emails_delivered = Integer(description="Emails Delivered", store=False,
                               hint="Messages delivered by the campaigns sent in the period.")
    total_sent = Integer(description="Total Sent", store=False)
    open_rate = Float(description="Open Rate", store=False)
    click_rate = Float(description="Click Rate", store=False)

    # Chart + list data
    funnel = JSON(description="Overall Funnel", store=False)
    by_campaign = JSON(description="By Campaign", store=False)

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        defaults.update(await cls._compute(defaults.get("period") or cls._default_period))
        return defaults

    @Model.ui_effect("period")
    async def on_period_change(self):
        for key, value in (await self._compute(self.period or self._default_period)).items():
            setattr(self, key, value)

    async def _compute(cls, period):
        """The cards, and the funnel and per-campaign list for the same campaigns: those
        sent in the period. The funnel adds up all of them, as the cards do; the list shows the
        latest 50."""
        Campaign = get_model("Campaign")
        window = await reporting_period(period)
        sent_in = Campaign.filter(cls._sent_in(window))
        data = await Campaign.dashboard_data(window.start, window.end)
        return {
            **await cls._figures_for(period),
            "funnel": [
                {"stage": "Sent", "Count": await sent_in.sum("sent_count")},
                {"stage": "Delivered", "Count": await sent_in.sum("delivered_count")},
                {"stage": "Opened", "Count": await sent_in.sum("opened_count")},
                {"stage": "Clicked", "Count": await sent_in.sum("clicked_count")},
            ],
            "by_campaign": [
                {
                    "id": c["id"],
                    "name": c["name"],
                    "sent": c["sent"],
                    "opened": c["opened"],
                    "open_rate": c["open_rate"],
                    "click_rate": c["click_rate"],
                }
                for c in data["campaigns"]
            ],
        }

    async def _figures_for(cls, period):
        """The cards for `period` and the period before: what the campaigns sent in each
        window delivered, read from each campaign's own rolled-up counts."""
        Campaign = get_model("Campaign")

        async def figures(window):
            sent_in = cls._sent_in(window)
            sent = await Campaign.filter(sent_in).sum("sent_count")
            delivered = await Campaign.filter(sent_in).sum("delivered_count")
            opened = await Campaign.filter(sent_in).sum("opened_count")
            clicked = await Campaign.filter(sent_in).sum("clicked_count")
            # Rates are out of the messages delivered (out of those sent when nothing reports
            # delivery), as on each campaign.
            base = delivered or sent
            return {
                "campaigns_sent": await Campaign.filter(sent_in).count(),
                "emails_delivered": delivered,
                "total_sent": sent,
                "open_rate": round(100.0 * opened / base, 1) if base else 0.0,
                "click_rate": round(100.0 * clicked / base, 1) if base else 0.0,
            }

        return await compared(period, figures)

    def _sent_in(cls, window):
        """Campaigns sent within `window` — the cards and the click-through read this one
        condition."""
        return Q(state__in=["Sending", "Sent"]) & Q(sent_at__gte=window.start) & Q(sent_at__lt=window.end)

    async def action_open_campaign(self, item_id=None, **kwargs):
        """Open the campaign behind a row of the overview lists."""
        if not item_id:
            raise UserError("No campaign specified.")
        return await get_action(identifier="campaign_action", model="Campaign", record_id=item_id)

    async def action_view_campaigns(self):
        """The campaigns the period's figures were counted from."""
        window = await reporting_period(self.period or self._default_period)
        return await get_action(identifier="campaign_action", global_filter=(
            f"Q(state__in=['Sending', 'Sent']) & Q(sent_at__gte={window.start.isoformat()!r})"
            f" & Q(sent_at__lt={window.end.isoformat()!r})"))
