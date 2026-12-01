# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
import urllib.parse
import uuid


class UtmMedium(Model):
    """The missing UTM primitive — the *medium* of a touch (Email, SMS, Social, Banner…).

    CRM ships bare `CrmSource`/`CrmCampaign` stubs but no medium; this reconciles the three
    into one shared attribution vocabulary that a Campaign tags its sends with and a lead
    carries through to revenue. Kept as human-readable names (never snake_case tokens)."""

    _verbose_name = "UTM Medium"
    _order_by = ["name ASC"]

    name = Char(max_length=100, required=True, description="Medium", translate=True)
    active = Boolean(default=True, description="Active")


class LinkTracker(Model):
    """A short, UTM-tagged redirect. A campaign link points at `/r/<code>`; the redirect
    stamps UTM params onto the destination and counts the click — the backbone of tying an
    email/SMS click to a CRM campaign (and, via sale_crm, to revenue)."""

    _verbose_name = "Tracked Link"
    _order_by = ["created_date DESC"]

    name = Char(max_length=255, description="Name")
    url = Char(url=True, max_length=2048, required=True, description="Destination URL")
    code = Char(max_length=32, index=True, unique=True, description="Short Code")
    campaign = ManyToOne("CrmCampaign", related_name="link_trackers", on_delete="SET NULL", description="UTM Campaign")
    source = ManyToOne("CrmSource", related_name="link_trackers", on_delete="SET NULL", description="UTM Source")
    medium = ManyToOne("UtmMedium", related_name="link_trackers", on_delete="SET NULL", description="UTM Medium")
    click_count = Integer(default=0, description="Clicks")

    async def create(cls, records):
        for vals in records:
            if not vals.get("code"):
                vals["code"] = uuid.uuid4().hex[:10]
        return await super().create(records)

    async def _utm_params(self) -> dict:
        await self.fetch_related("campaign", "source", "medium")
        params = {}
        if self.campaign:
            params["utm_campaign"] = self.campaign.name
        if self.source:
            params["utm_source"] = self.source.name
        if self.medium:
            params["utm_medium"] = self.medium.name
        return params

    async def target_url(self) -> str:
        """The destination with UTM query params merged in."""
        params = await self._utm_params()
        if not params:
            return self.url
        parts = urllib.parse.urlparse(self.url)
        query = dict(urllib.parse.parse_qsl(parts.query))
        query.update(params)
        return urllib.parse.urlunparse(parts._replace(query=urllib.parse.urlencode(query)))

    async def public_url(self) -> str:
        return f"{await get_base_url()}/r/{self.code}"
