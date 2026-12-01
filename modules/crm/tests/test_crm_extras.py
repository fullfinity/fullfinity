# SPDX-License-Identifier: Apache-2.0
"""
Tests for CRM auxiliary models: CrmCampaign, CrmSource, CrmTag, LostReason.

Tests CRUD operations and basic relationships for these simple configuration models.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module crm -k "test_crm_extras"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestCrmCampaign(TestCase):
    """Test CrmCampaign CRUD and usage."""

    async def test_create_campaign(self):
        """Test basic campaign creation."""
        CrmCampaign = get_model("CrmCampaign")
        campaign = await CrmCampaign.create(name="Summer Sale 2026")
        self.assertIsNotNone(campaign.id)
        self.assertEqual(campaign.name, "Summer Sale 2026")

    async def test_campaign_update(self):
        """Test updating a campaign name."""
        CrmCampaign = get_model("CrmCampaign")
        campaign = await CrmCampaign.create(name="Old Campaign")
        await campaign.update(name="Updated Campaign")
        campaign = await CrmCampaign.filter(id=campaign.id).first()
        self.assertEqual(campaign.name, "Updated Campaign")

    async def test_campaign_linked_to_lead(self):
        """Test linking a campaign to a CRM lead."""
        CrmCampaign = get_model("CrmCampaign")
        CrmLead = get_model("CrmLead")

        campaign = await CrmCampaign.create(name="Email Blast Q1")
        lead = await CrmLead.create(
            name="Campaign Lead",
            type="Lead",
            campaign=campaign.id,
        )
        await lead.fetch_related("campaign")
        self.assertEqual(lead.campaign.id, campaign.id)


class TestCrmSource(TestCase):
    """Test CrmSource CRUD and usage."""

    async def test_create_source(self):
        """Test basic source creation."""
        CrmSource = get_model("CrmSource")
        source = await CrmSource.create(name="Website Form")
        self.assertIsNotNone(source.id)
        self.assertEqual(source.name, "Website Form")

    async def test_source_linked_to_lead(self):
        """Test linking a source to a CRM lead."""
        CrmSource = get_model("CrmSource")
        CrmLead = get_model("CrmLead")

        source = await CrmSource.create(name="Trade Show")
        lead = await CrmLead.create(
            name="Source Lead",
            type="Lead",
            source=source.id,
        )
        await lead.fetch_related("source")
        self.assertEqual(lead.source.id, source.id)


class TestCrmTag(TestCase):
    """Test CrmTag CRUD and M2M with leads."""

    async def test_create_tag(self):
        """Test basic tag creation."""
        CrmTag = get_model("CrmTag")
        tag = await CrmTag.create(name="VIP")
        self.assertIsNotNone(tag.id)
        self.assertEqual(tag.name, "VIP")

    async def test_tag_default_color(self):
        """A tag with no colour picked stores none (it draws as the first palette swatch)."""
        CrmTag = get_model("CrmTag")
        tag = await CrmTag.create(name="Priority")
        self.assertFalse(tag.color)

    async def test_tag_custom_color(self):
        """A tag colour is the swatch's hex — what the palette picker writes."""
        CrmTag = get_model("CrmTag")
        tag = await CrmTag.create(name="Urgent", color="#FDE388")
        self.assertEqual(tag.color, "#FDE388")

    async def test_tag_m2m_with_lead(self):
        """Test M2M relationship between tags and leads."""
        CrmTag = get_model("CrmTag")
        CrmLead = get_model("CrmLead")

        tag1 = await CrmTag.create(name="Important")
        tag2 = await CrmTag.create(name="Follow-up")

        lead = await CrmLead.create(
            name="Tagged Lead",
            type="Opportunity",
            tags=[["link", tag1.id], ["link", tag2.id]],
        )
        await lead.fetch_related("tags")
        tag_ids = [t.id for t in (lead.tags or [])]
        self.assertIn(tag1.id, tag_ids)
        self.assertIn(tag2.id, tag_ids)


class TestLostReason(TestCase):
    """Test LostReason CRUD and usage."""

    async def test_create_lost_reason(self):
        """Test basic lost reason creation."""
        LostReason = get_model("LostReason")
        reason = await LostReason.create(name="Too expensive")
        self.assertIsNotNone(reason.id)
        self.assertEqual(reason.name, "Too expensive")

    async def test_lost_reason_on_lead(self):
        """Test linking a lost reason to a lead marked as lost."""
        LostReason = get_model("LostReason")
        CrmLead = get_model("CrmLead")

        reason = await LostReason.create(name="Competitor chosen")

        lead = await CrmLead.create(
            name="Lost Lead",
            type="Opportunity",
        )

        # Mark as lost with reason via context
        await lead.action_mark_lost(context={"lost_reason_id": reason.id})
        # Lead becomes inactive after mark_lost, use include_archived
        lead = await CrmLead.filter(id=lead.id).include_archived().first()
        if lead:
            self.assertEqual(lead.probability, 0)
