# SPDX-License-Identifier: Apache-2.0
"""What a marketer can do from the screens — each one silently did nothing before.

* **Schedule.** The form set a Schedule For time but offered no way to schedule: the campaign
  stayed a Draft and the time was never acted on.
* **Filtered Records.** The recipient filter was not on the form, so a Filtered Records
  campaign went to every record of its model.
* **Sender defaults.** The Campaigns settings' From Name / From Email / Reply-To were read by
  nothing; a new campaign started blank.
* **Bounce suppression.** Auto-suppress Hard Bounces and Bounce Threshold were read by
  nothing; an address that kept bouncing kept being mailed.
* **Unsubscribes.** Nothing marked a recipient unsubscribed, so every campaign reported 0.
"""

from types import SimpleNamespace

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import utc_now
from fullfinity.modules.campaign.models._tokens import make_token, read_token, token_campaign
from fullfinity.modules.campaign.routes.consent import CampaignConsentController


def _form_arch():
    import os
    import yaml
    path = os.path.join(os.path.dirname(__file__), "..", "views", "campaign_views.yaml")
    with open(path) as fh:
        records = yaml.safe_load(fh)
    return next(r for r in records if r.get("identifier") == "campaign_form_view")["arch"]


def _walk(nodes):
    for node in nodes or []:
        if isinstance(node, dict):
            yield node
            yield from _walk(node.get("content"))


class _Request:
    def __init__(self, form=None):
        self._form = dict(form or {})
        self.cookies, self.query_params, self.headers = {}, {}, {}
        self.url = SimpleNamespace(path="/campaign/unsubscribe/x")

    async def form(self):
        return self._form


def _controller():
    controller = CampaignConsentController()

    async def _shell(request, path, name):
        return SimpleNamespace(name=name), {}, {}

    async def _render(request, template_name, page, request_context, render_context, **extra):
        return {"template": template_name, **extra}

    controller._consent_shell = _shell
    controller._consent_render = _render
    return controller


class TestCampaignWalkthrough(TestCase):
    async def _campaign(self, marker, **vals):
        Contact = get_model("Contact")
        contacts = [(await Contact.create(name=f"{marker}{i}", email=f"{marker}{i}@walk.example"))[0]
                    for i in range(2)]
        lst = (await get_model("AudienceList").create(name=f"{marker} list"))[0]
        for c in contacts:
            await lst.subscribe(c)
        camp = (await get_model("Campaign").create(
            name=f"{marker} campaign", subject="Hello", from_email="news@acme.com",
            audience_lists=[["link", lst.id]],
            body_arch=[{"template_identifier": "email_block_text", "settings_data": {"body": "Hi"}}],
            **vals,
        ))[0]
        return camp, contacts

    def test_the_form_offers_schedule_and_the_recipient_filter(self):
        nodes = list(_walk(_form_arch()))
        methods = {n.get("properties", {}).get("method") for n in nodes if n.get("type") == "actionButton"}
        self.assertIn("action_schedule", methods)
        filters = [n for n in nodes if n.get("type") == "field" and n.get("name") == "recipient_filter"]
        self.assertEqual(len(filters), 1, "the recipient filter is not on the campaign form")
        self.assertEqual(filters[0]["properties"]["modelField"], "target_model")

    async def test_schedule_moves_a_draft_to_scheduled(self):
        camp, _ = await self._campaign("sched", scheduled_at=utc_now())
        await camp.action_schedule()
        camp = await get_model("Campaign").filter(id=camp.id).first()
        self.assertEqual(camp.state, "Scheduled")

    async def test_a_new_campaign_takes_the_sender_defaults_and_targets_contacts(self):
        Config = get_model("Configuration")
        config = await Config.new({
            "campaign_from_name": "Acme News", "campaign_from_email": "news@acme.example",
            "campaign_reply_to": "hello@acme.example",
        })
        await config.action_save()
        camp = (await get_model("Campaign").create(name="Defaults"))[0]
        self.assertEqual((camp.from_name, camp.from_email, camp.reply_to),
                         ("Acme News", "news@acme.example", "hello@acme.example"))
        await camp.fetch_related("target_model")
        self.assertEqual(camp.target_model.model, "Contact")
        # An explicit sender is kept.
        own = (await get_model("Campaign").create(name="Own", from_name="Someone Else"))[0]
        self.assertEqual(own.from_name, "Someone Else")

    async def test_repeated_bounces_suppress_the_address(self):
        Config = get_model("Configuration")
        config = await Config.new({"campaign_auto_suppress_bounce": True, "campaign_bounce_threshold": 2})
        await config.action_save()
        SuppressionList = get_model("SuppressionList")
        first, contacts = await self._campaign("bouncy")
        address = contacts[0].email
        lst = (await get_model("AudienceList").create(name="bouncy again"))[0]
        await lst.subscribe(contacts[0])
        second = (await get_model("Campaign").create(
            name="bouncy again", subject="Hello", from_email="news@acme.com",
            audience_lists=[["link", lst.id]],
            body_arch=[{"template_identifier": "email_block_text", "settings_data": {"body": "Hi"}}],
        ))[0]
        for number, camp in enumerate((first, second), start=1):
            await camp.action_send_now()
            rec = await get_model("CampaignRecipient").filter(campaign=camp.id, email=address).first()
            await rec.fetch_related("message")
            await rec.message.update(bounced=True)
            await rec.sync_from_message()
            suppressed = await SuppressionList.filter(email=address, active=True).exists()
            self.assertEqual(suppressed, number >= 2, f"after {number} bounce(s)")

    async def test_unsubscribing_counts_against_the_campaign(self):
        camp, contacts = await self._campaign("unsub")
        await camp.action_send_now()
        token = (await camp._unsubscribe_url(contacts[0].id)).rsplit("/", 1)[1]
        self.assertEqual(token_campaign("unsub", token), camp.id)
        self.assertEqual(read_token("unsub", token), (contacts[0].id, 0))
        # A link minted before campaigns were named in it still reads as it did.
        self.assertEqual(token_campaign("unsub", make_token("unsub", contacts[0].id)), 0)

        await _controller().consent_unsubscribe_post(_Request(), token)
        with elevate():
            rec = await get_model("CampaignRecipient").filter(campaign=camp.id, contact=contacts[0].id).first()
            other = await get_model("CampaignRecipient").filter(campaign=camp.id, contact=contacts[1].id).first()
            await camp._compute_stats_now()
            camp = await get_model("Campaign").filter(id=camp.id).first()
        self.assertTrue(rec.unsubscribed)
        self.assertEqual(rec.state, "Unsubscribed")
        self.assertFalse(other.unsubscribed)
        self.assertEqual(camp.unsubscribe_count, 1)
