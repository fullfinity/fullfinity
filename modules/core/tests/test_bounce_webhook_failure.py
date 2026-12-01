# SPDX-License-Identifier: Apache-2.0
"""A bounce the server failed to record is not acknowledged.

The bounce webhook answered 200 whatever happened, so when writing the bounce failed the
provider never retried: the address was never flagged and mail kept going to it.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_bounce_webhook_failure
"""

from unittest.mock import patch

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _BounceRequest:
    def __init__(self, body, token=None):
        self._body = body
        # The database's own token unless a test says otherwise — the endpoint refuses others.
        self.query_params = {"token": get_model("Message").bounce_webhook_token() if token is None
                             else token}

    async def json(self):
        return self._body


class TestBounceWebhookFailure(TestCase):
    async def test_a_bounce_that_could_not_be_written_answers_5xx(self):
        from fullfinity.modules.core.routes.email_tracking import EmailTrackingController

        Message = get_model("Message")

        def unavailable(*args, **kwargs):
            raise RuntimeError("database briefly unavailable")

        with patch.object(Message, "filter", unavailable):
            response = await EmailTrackingController().handle_bounce_webhook(
                _BounceRequest({"tracking_id": "abc123", "reason": "mailbox full"}))
        self.assertEqual(response.status_code, 500)

    async def test_a_recorded_bounce_is_acknowledged(self):
        from fullfinity.modules.core.routes.email_tracking import EmailTrackingController

        response = await EmailTrackingController().handle_bounce_webhook(
            _BounceRequest({"tracking_id": "no-such-message", "reason": "mailbox full"}))
        self.assertEqual(response.status_code, 200)


class TestBounceWebhookNeedsItsToken(TestCase):
    """Anyone who knew a message's id could mark it bounced — and stop mail to that address."""

    async def _post(self, token):
        from fullfinity.modules.core.routes.email_tracking import EmailTrackingController

        Message = get_model("Message")
        msg = (await Message.queue_email(
            author=await self.ensure_admin_user(), contact_emails=["bounce@test.com"],
            subject="Bounce", body="<p>x</p>", tracking_identifier="bounce-token-1", layout="Branded"))
        response = await EmailTrackingController().handle_bounce_webhook(
            _BounceRequest({"tracking_id": "bounce-token-1", "reason": "mailbox full"}, token=token))
        return response, await Message.filter(id=msg.id).first()

    async def test_without_the_token_it_is_refused_and_nothing_is_marked(self):
        response, msg = await self._post(token="")
        self.assertEqual(response.status_code, 401)
        self.assertFalse(msg.bounced)

    async def test_a_wrong_token_is_refused(self):
        response, msg = await self._post(token="0" * 40)
        self.assertEqual(response.status_code, 401)
        self.assertFalse(msg.bounced)

    async def test_with_the_token_the_bounce_is_recorded(self):
        response, msg = await self._post(token=None)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(msg.bounced)

    async def test_the_mail_server_form_shows_the_address_with_its_token(self):
        from fullfinity.engine import config

        had, previous = "BASE_URL" in config.GLOBAL_CONFIG, config.GLOBAL_CONFIG.get("BASE_URL")
        config.GLOBAL_CONFIG["BASE_URL"] = "https://app.test.fullfinity"
        self.addCleanup(lambda: config.GLOBAL_CONFIG.__setitem__("BASE_URL", previous) if had
                        else config.GLOBAL_CONFIG.pop("BASE_URL", None))
        server = await get_model("OutgoingMailServer").create(name="Provider", server="smtp.example")
        server = await get_model("OutgoingMailServer").filter(id=server.id).first()
        token = get_model("Message").bounce_webhook_token()
        self.assertEqual(server.bounce_webhook_url,
                         f"https://app.test.fullfinity/api/email/webhook/bounce?token={token}")
