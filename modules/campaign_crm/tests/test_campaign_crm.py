# SPDX-License-Identifier: Apache-2.0
"""campaign_crm bridge tests — UTM vocabulary, tracked links, and lead attribution."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestUtm(TestCase):
    async def test_default_mediums_seeded(self):
        UtmMedium = get_model("UtmMedium")
        names = {m.name for m in await UtmMedium.filter().all()}
        self.assertTrue({"Email", "SMS", "WhatsApp"}.issubset(names))

    async def test_link_tracker_code_and_utm_url(self):
        LinkTracker = get_model("LinkTracker")
        CrmCampaign = get_model("CrmCampaign")
        CrmSource = get_model("CrmSource")
        UtmMedium = get_model("UtmMedium")

        cc = (await CrmCampaign.create(name="Spring 2026"))[0]
        cs = (await CrmSource.create(name="Newsletter"))[0]
        um = await UtmMedium.filter(name="Email").first()

        lt = (await LinkTracker.create(
            name="Shop link", url="https://shop.example.com/new?ref=x",
            campaign=cc.id, source=cs.id, medium=um.id,
        ))[0]
        self.assertTrue(lt.code and len(lt.code) >= 8)

        target = await lt.target_url()
        self.assertIn("utm_campaign=Spring+2026", target)
        self.assertIn("utm_source=Newsletter", target)
        self.assertIn("utm_medium=Email", target)
        self.assertIn("ref=x", target)  # existing query preserved


class TestLeadAttribution(TestCase):
    async def test_lead_targeted_campaign_stamps_attribution(self):
        CrmLead = get_model("CrmLead")
        CrmCampaign = get_model("CrmCampaign")
        CrmSource = get_model("CrmSource")
        UtmMedium = get_model("UtmMedium")
        Campaign = get_model("Campaign")
        ModelRegistry = get_model("ModelRegistry")

        cc = (await CrmCampaign.create(name="Q3 Push"))[0]
        cs = (await CrmSource.create(name="Email Blast"))[0]
        um = await UtmMedium.filter(name="Email").first()

        lead = (await CrmLead.create(name="Big Deal", email_from="buyer@acme.com"))[0]
        self.assertIsNone(lead.campaign_id)

        lead_model = await ModelRegistry.filter(model="CrmLead").first()
        camp = (await Campaign.create(
            name="Lead Nurture",
            channel="Email",
            from_email="news@acme.com",
            target_model=lead_model.id,
            audience_mode="Filtered Records",
            crm_campaign=cc.id,
            crm_source=cs.id,
            utm_medium_ref=um.id,
            body_arch=[{"template_identifier": "email_block_text", "settings_data": {"body": "Hi {{ record.name }}"}}],
        ))[0]

        # The lead resolves by its email_from.
        recipients = await camp._resolve_recipients()
        addrs = {a for (_r, _c, a) in recipients}
        self.assertIn("buyer@acme.com", addrs)

        await camp.action_send_now()

        lead = await CrmLead.filter(id=lead.id).first()
        self.assertEqual(lead.campaign_id, cc.id)
        self.assertEqual(lead.source_id, cs.id)
        self.assertEqual(lead.medium_id, um.id)
