# SPDX-License-Identifier: Apache-2.0
"""
Endpoint access-control tests for campaign — drive a real send through /api/execute as a
campaign USER (ACL enforced), proving the run-as-user cutover doesn't BREAK the legitimate flow.

The send path writes Campaign / CampaignRecipient / Message / ListSubscription — all within a
campaign user's own access — so it must still work end-to-end when the endpoint runs as that user
instead of elevated. (The one genuine cross-model write, the CRM UTM stamp, lives in campaign_crm
and is covered by that module; here the target is a plain contact-list audience.)
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.api.api import execute_method


class _Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class TestCampaignSendEndpointACL(TestCase):
    async def test_send_now_works_for_campaign_user_role(self):
        Contact = get_model("Contact")
        AudienceList = get_model("AudienceList")
        Campaign = get_model("Campaign")
        CampaignRecipient = get_model("CampaignRecipient")

        # Setup runs elevated (staging fixtures).
        a = (await Contact.create(name="Ann", email="ann@endacl.io"))[0]
        b = (await Contact.create(name="Ben", email="ben@endacl.io"))[0]
        lst = (await AudienceList.create(name="EndAcl List", is_public=True))[0]
        await lst.subscribe(a)
        await lst.subscribe(b)
        camp = (await Campaign.create(
            name="EndAcl Send",
            subject="Hi {{ contact.name }}",
            from_email="news@acme.com",
            audience_mode="Audience Lists",
            audience_lists=[["link", lst.id]],
            body_arch=[{"template_identifier": "email_block_text", "settings_data": {"body": "Hi {{ contact.name }}"}}],
        ))[0]

        # A campaign user sends it through the REAL endpoint, ACL on — the legit flow still works.
        async with self.act_as_role("campaign_user_group"):
            await execute_method(
                "Campaign", "action_send_now", request=_Req({"ids": [camp.id], "request_body": {}})
            )
            # The send itself is the queued job, run as that same user with ACL on.
            await self.run_jobs()

        recs = await CampaignRecipient.filter(campaign=camp.id).all()
        self.assertEqual(len(recs), 2, "run-as-user must not break a legitimate campaign send")
