# SPDX-License-Identifier: Apache-2.0
"""campaign_website bridge tests — the public newsletter-signup endpoint that grows an
audience list with a proper double-opt-in path."""

import uuid
from unittest.mock import patch

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, env_ctx
from fullfinity.engine.middleware import set_param
from fullfinity.engine.ormcache import params_cache

from fullfinity.modules.campaign_website.routes.newsletter import NewsletterController


async def _set_double_opt_in(value: bool):
    """Set the global config + bust the params cache so get_config sees it immediately."""
    await set_param("campaign_double_opt_in", "true" if value else "false")
    env = env_ctx.get()
    params_cache.invalidate(env.db_name if env else None)


class _FakeClient:
    def __init__(self, host):
        self.host = host


class _FakeRequest:
    def __init__(self, body, ip=None):
        self._body = body
        # A fresh client per request unless a test pins one, so the per-IP cap never couples
        # unrelated tests together.
        self.client = _FakeClient(ip or f"10.0.{uuid.uuid4().int % 250}.{uuid.uuid4().int % 250}")

    async def json(self):
        return self._body


def _solved():
    """The proof-of-work is the browser's job; these tests are about what happens after it."""
    return patch("fullfinity.modules.campaign_website.routes.newsletter.verify_solution", lambda payload: True, create=True)


class TestNewsletterSignup(TestCase):
    async def setUp(self):
        await super().setUp()
        self._altcha = _solved()
        self._altcha.start()

    async def tearDown(self):
        self._altcha.stop()
        await super().tearDown()

    async def test_section_template_seeded(self):
        WebsiteSectionTemplate = get_model("WebsiteSectionTemplate")
        tmpl = await WebsiteSectionTemplate.filter(identifier="newsletter_signup").first()
        self.assertIsNotNone(tmpl)

    async def test_subscribe_pending_when_double_opt_in(self):
        AudienceList = get_model("AudienceList")
        ListSubscription = get_model("ListSubscription")
        Contact = get_model("Contact")

        await _set_double_opt_in(True)
        await AudienceList.create(name="Web Newsletter", is_public=True)

        ctrl = NewsletterController()
        res = await ctrl.subscribe(_FakeRequest({"section_id": None, "fields": {"email": "visitor@example.com", "name": "Visitor"}}))
        self.assertTrue(res["success"])

        contact = await Contact.filter(email="visitor@example.com").first()
        self.assertIsNotNone(contact)
        sub = await ListSubscription.filter(contact=contact.id).first()
        self.assertIsNotNone(sub)
        self.assertEqual(sub.opt_in_state, "Pending")

    async def test_subscribe_confirmed_without_double_opt_in(self):
        AudienceList = get_model("AudienceList")
        ListSubscription = get_model("ListSubscription")

        await _set_double_opt_in(False)
        await AudienceList.create(name="Instant List", is_public=True)

        ctrl = NewsletterController()
        res = await ctrl.subscribe(_FakeRequest({"section_id": None, "fields": {"email": "instant@example.com"}}))
        self.assertTrue(res["success"])
        contact = await get_model("Contact").filter(email="instant@example.com").first()
        sub = await ListSubscription.filter(contact=contact.id).first()
        self.assertIsNotNone(sub)
        self.assertEqual(sub.opt_in_state, "Confirmed")

    async def test_a_signup_does_not_reverse_an_opt_out_without_confirmation(self):
        """Double opt-in off, someone types the address of a person who left this list: they
        must not be back on it until they confirm themselves."""
        AudienceList = get_model("AudienceList")
        ListSubscription = get_model("ListSubscription")

        await _set_double_opt_in(False)
        lst = (await AudienceList.create(name="Left List", is_public=True))[0]
        contact = (await get_model("Contact").create(name="Leaver", email="leaver@example.com"))[0]
        sub = await lst.subscribe(contact)
        await sub.opt_out_of_list()

        # The route's own list resolution is not under test here; the signup is.
        await lst.public_signup("leaver@example.com")
        sub = await ListSubscription.filter(id=sub.id).first()
        self.assertTrue(sub.opt_out, "a public signup put an opted-out address back on the list")
        self.assertEqual(sub.opt_in_state, "Pending")

    async def test_subscribe_rejects_bad_email(self):
        ctrl = NewsletterController()
        res = await ctrl.subscribe(_FakeRequest({"section_id": None, "fields": {"email": "not-an-email"}}))
        self.assertFalse(res["success"])


class _MailSpy:
    """Captures what the confirmation would have sent."""

    def __init__(self):
        self.sent = []

    async def __call__(self, *args, **kwargs):
        self.sent.append(kwargs)


class TestNewsletterAbuseGate(TestCase):
    """The confirmation is mailed, under our branding, to whatever address a stranger types —
    so the route must not be a relay: proof-of-work required, mail volume capped, and every
    visitor-supplied value escaped before it reaches the email's HTML."""

    async def setUp(self):
        await super().setUp()
        await _set_double_opt_in(True)
        await get_model("AudienceList").create(name="Gate List", is_public=True)

    async def test_signup_without_proof_of_work_is_refused(self):
        res = await NewsletterController().subscribe(
            _FakeRequest({"section_id": None, "fields": {"email": "bot@example.com"}})
        )
        self.assertFalse(res["success"])
        self.assertIsNone(await get_model("Contact").filter(email="bot@example.com").first())

    async def test_visitor_name_is_escaped_in_the_confirmation_email(self):
        spy = _MailSpy()
        OutgoingMailServer = get_model("OutgoingMailServer")
        payload = '<a href="https://evil.example/login">Verify your bank account</a>'
        with _solved(), patch.object(OutgoingMailServer, "send_email", spy):
            res = await NewsletterController().subscribe(_FakeRequest(
                {"section_id": None, "fields": {"email": "phish-target@example.com", "name": payload}}
            ))
        self.assertTrue(res["success"])
        self.assertEqual(len(spy.sent), 1)
        body = spy.sent[0]["body"]
        self.assertNotIn('<a href="https://evil.example', body)
        self.assertIn("&lt;a href=", body)

    async def test_one_client_cannot_sign_up_without_limit(self):
        ip = "203.0.113.7"
        with _solved(), patch.object(get_model("OutgoingMailServer"), "send_email", _MailSpy()):
            results = [
                await NewsletterController().subscribe(_FakeRequest(
                    {"section_id": None, "fields": {"email": f"flood{i}@example.com"}}, ip=ip,
                ))
                for i in range(12)
            ]
        self.assertTrue(all(r["success"] for r in results[:10]))
        self.assertFalse(results[-1]["success"])

    async def test_one_inbox_is_not_mailed_without_limit(self):
        spy = _MailSpy()
        with _solved(), patch.object(get_model("OutgoingMailServer"), "send_email", spy):
            for _ in range(6):
                await NewsletterController().subscribe(_FakeRequest(
                    {"section_id": None, "fields": {"email": "victim-inbox@example.com"}}
                ))
        self.assertLessEqual(len(spy.sent), 3)
