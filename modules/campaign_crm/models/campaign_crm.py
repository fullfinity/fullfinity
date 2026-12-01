# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class CampaignCrm(Model):
    """Ties a Campaign into CRM attribution: a campaign is tagged with the shared UTM
    vocabulary (CrmCampaign / CrmSource / UtmMedium), can target a CRM lead segment, and
    stamps that attribution onto each lead it reaches — so opens/clicks roll up to the lead
    (and, via sale_crm, to revenue)."""

    __inherit__ = "Campaign"

    crm_campaign = ManyToOne(
        "CrmCampaign", related_name="marketing_campaigns", on_delete="SET NULL", description="UTM Campaign",
    )
    crm_source = ManyToOne(
        "CrmSource", related_name="marketing_campaigns", on_delete="SET NULL", description="UTM Source",
    )
    utm_medium_ref = ManyToOne(
        "UtmMedium", related_name="marketing_campaigns", on_delete="SET NULL", description="UTM Medium",
    )

    async def _resolve_recipient(self, record):
        """CRM leads store their address in ``email_from`` (and may carry a linked contact),
        so resolve those for a lead-targeted email campaign; other models fall through."""
        if self.channel == "Email" and await self._target_model_name() == "CrmLead":
            contact = None
            if "contact" in record._fields and record.contact_id:
                await record.fetch_related("contact")
                contact = record.contact
            email = ""
            if record.email_from:
                email = record.email_from.strip()
            elif contact and contact.email:
                email = contact.email.strip()
            return contact, (email.lower() or None)
        return await super()._resolve_recipient(record)

    async def _on_enqueued(self, record, contact, address):
        """Stamp the campaign's UTM attribution onto a targeted CRM lead (without clobbering
        an attribution the lead already carries), so the touch is attributed."""
        await super()._on_enqueued(record, contact, address)
        if await self._target_model_name() != "CrmLead" or not record:
            return
        vals = {}
        if self.crm_campaign_id and not record.campaign_id:
            vals["campaign"] = self.crm_campaign_id
        if self.crm_source_id and not record.source_id:
            vals["source"] = self.crm_source_id
        if self.utm_medium_ref_id and not record.medium_id:
            vals["medium"] = self.utm_medium_ref_id
        if vals:
            # Cross-model write into CrmLead. The campaign is sent by a marketing user who
            # has no write access to leads, and action_send_now now runs as that user
            # (ACL-enforced) — so this attribution stamp explicitly elevates. Narrow and
            # deliberate: it writes only the three UTM refs, only when unset.
            with elevate():
                await record.update(**vals)


class CrmLeadCampaign(Model):
    """Adds the missing UTM *medium* to the lead (source + campaign already exist), completing
    the attribution triple a marketing touch carries."""

    __inherit__ = "CrmLead"

    medium = ManyToOne("UtmMedium", related_name="leads", on_delete="SET NULL", description="Medium")
