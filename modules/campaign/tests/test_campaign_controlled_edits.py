# SPDX-License-Identifier: Apache-2.0
"""The freeze on a sent campaign (`Campaign._controlled_edits`).

Run as a REAL campaign role — the harness's ambient elevate() bypasses the freeze — so the
check fires as it does on the form. Both halves: a genuine edit of what was sent is refused,
and every step the workflow still takes on a sent campaign (picking an A/B winner, sending
the remainder, cancelling an in-flight send) still goes through.
"""

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase


class TestSentCampaignControlledEdits(TestCase):
    async def _campaign(self, n=4, ab=False):
        Contact = get_model("Contact")
        AudienceList = get_model("AudienceList")
        lst = (await AudienceList.create(name="Lock List", is_public=True))[0]
        for i in range(n):
            contact = (await Contact.create(name=f"Lock {i}", email=f"lock{i}@locks.io"))[0]
            await lst.subscribe(contact)
        vals = dict(
            name="Lock Campaign",
            subject="Hello {{ contact.name }}",
            from_email="news@acme.com",
            audience_mode="Audience Lists",
            audience_lists=[["link", lst.id]],
            body_arch=[{"template_identifier": "email_block_text", "settings_data": {"body": "Hi"}}],
        )
        if ab:
            vals.update(ab_testing=True, ab_sample_percentage=50.0, ab_winner_selection="Manual")
        camp = (await get_model("Campaign").create(**vals))[0]
        variants = []
        if ab:
            CampaignVariant = get_model("CampaignVariant")
            for seq, name in ((1, "A"), (2, "B")):
                variants.append((await CampaignVariant.create(
                    campaign=camp.id, name=name, subject=f"Subject {name}", percentage=50, sequence=seq,
                ))[0])
        return camp, variants

    async def _reload(self, camp):
        return await get_model("Campaign").filter(id=camp.id).first()

    async def test_sent_campaign_content_is_refused(self):
        Campaign = get_model("Campaign")
        camp, _ = await self._campaign()
        async with self.act_as_role("campaign_manager_group"):
            await camp.action_send_now()
            camp = await self._reload(camp)
            self.assertEqual(camp.state, "Sending")
            with self.assertRaises(UserError):
                await Campaign.update([camp], subject="A different subject")
            with self.assertRaises(UserError):
                await camp.save_body(body_arch=[], subject="Rewritten")
            with self.assertRaises(UserError):
                await camp.delete()

    async def test_draft_campaign_stays_editable(self):
        camp, _ = await self._campaign()
        async with self.act_as_role("campaign_user_group"):
            await get_model("Campaign").update([camp], subject="Still drafting")
        self.assertEqual((await self._reload(camp)).subject, "Still drafting")

    async def test_ab_winner_and_remainder_send_on_a_testing_campaign(self):
        camp, (variant_a, variant_b) = await self._campaign(n=6, ab=True)
        async with self.act_as_role("campaign_user_group"):
            await camp.action_send_now()
            camp = await self._reload(camp)
            self.assertEqual(camp.state, "Testing")
            # A manual winner is picked on the frozen (Testing) campaign...
            await get_model("Campaign").update([camp], ab_winner_variant=variant_b.id)
            camp = await self._reload(camp)
            # ...and the remainder goes out with it.
            await camp.action_send_winner()
        camp = await self._reload(camp)
        self.assertEqual(camp.state, "Sending")
        self.assertEqual(camp.ab_winner_variant_id, variant_b.id)

    async def test_cancelling_an_in_flight_send_still_works(self):
        camp, _ = await self._campaign()
        async with self.act_as_role("campaign_user_group"):
            await camp.action_send_now()
            camp = await self._reload(camp)
            await camp.action_cancel()
        camp = await self._reload(camp)
        self.assertEqual(camp.state, "Failed")
