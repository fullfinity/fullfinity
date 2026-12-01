# SPDX-License-Identifier: Apache-2.0
"""The public consent links: what a GET may do, and what signs them.

Two failures, both silent:

* **A GET that unsubscribes (or confirms).** Mail security scanners and link previewers fetch
  every URL in a message, so a link that acts on GET unsubscribes people who never clicked —
  and confirms a double-opt-in for an address its owner never confirmed. GET now shows a page;
  only its POST (or a mail client's RFC 8058 one-click POST) acts.
* **A token signed with a published fallback.** With SECRET_KEY unset the signer used to fall
  back to a literal in this source, so anyone could mint a link for any contact.

Driven through the real handlers with only the web/theme wrapper stubbed — the route's own
work (reading the token, changing consent, choosing the page) is exercised for real.
"""

from types import SimpleNamespace

from fullfinity.engine import config as config_module
from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.exceptions import ConfigurationError
from fullfinity.engine.testing import TestCase
from fullfinity.modules.campaign.models._tokens import make_token, read_token
from fullfinity.modules.campaign.routes.consent import CampaignConsentController


class _ConsentRequest:
    def __init__(self, form=None):
        self._form = dict(form or {})
        self.cookies = {}
        self.query_params = {}
        self.headers = {}
        self.url = SimpleNamespace(path="/campaign/unsubscribe/x")

    async def form(self):
        return self._form


def _controller():
    """The real handlers; the themed shell around them returns the template's name."""
    controller = CampaignConsentController()

    async def _shell(request, path, name):
        return SimpleNamespace(name=name), {}, {}

    async def _render(request, template_name, page, request_context, render_context, **extra):
        return {"template": template_name, **extra}

    controller._consent_shell = _shell
    controller._consent_render = _render
    return controller


class TestUnsubscribeLink(TestCase):
    async def setUp(self):
        with elevate():
            self.contact = (await get_model("Contact").create(
                name="Scanner Victim", email="scanner.victim@example.com",
            ))[0]
            self.list = (await get_model("AudienceList").create(
                name="Consent Route List", is_public=True,
            ))[0]
            self.sub = await self.list.subscribe(self.contact.id)
        self.token = make_token("unsub", self.contact.id, self.list.id)

    async def _state(self):
        with elevate():
            sub = await get_model("ListSubscription").filter(id=self.sub.id).first()
            suppressed = await get_model("SuppressionList").filter(
                email="scanner.victim@example.com", active=True,
            ).first()
        return sub.opt_out, bool(suppressed)

    async def test_get_asks_and_changes_nothing(self):
        """What a link scanner does. It must leave the subscription exactly as it was."""
        page = await _controller().consent_unsubscribe(_ConsentRequest(), self.token)
        self.assertEqual(page["template"], "unsubscribe_confirm.jinja")
        self.assertEqual(page["action_url"], f"/campaign/unsubscribe/{self.token}")
        self.assertEqual(await self._state(), (False, False), "a GET unsubscribed the contact")

    async def test_the_confirm_pages_post_unsubscribes_and_shows_the_result(self):
        page = await _controller().consent_unsubscribe_post(_ConsentRequest(), self.token)
        self.assertEqual(page["template"], "unsubscribed.jinja")
        self.assertEqual(await self._state(), (True, True))

    async def test_a_mail_clients_one_click_post_unsubscribes_with_a_bare_ok(self):
        """RFC 8058: the body is `List-Unsubscribe=One-Click` and the answer is a plain 200."""
        response = await _controller().consent_unsubscribe_post(
            _ConsentRequest(form={"List-Unsubscribe": "One-Click"}), self.token,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(await self._state(), (True, True))

    async def test_a_forged_token_changes_nothing(self):
        forged = self.token.rsplit(".", 1)[0] + ".AAAA"
        page = await _controller().consent_unsubscribe_post(_ConsentRequest(), forged)
        self.assertEqual(page["template"], "invalid.jinja")
        self.assertEqual(await self._state(), (False, False))


class TestConfirmLink(TestCase):
    async def setUp(self):
        with elevate():
            self.contact = (await get_model("Contact").create(
                name="Pending Subscriber", email="pending.subscriber@example.com",
            ))[0]
            self.list = (await get_model("AudienceList").create(name="Double Opt-in List"))[0]
            self.sub = await self.list.subscribe(self.contact.id, double_opt_in=True)
        self.token = make_token("confirm", self.contact.id, self.list.id)

    async def _state(self):
        with elevate():
            return (await get_model("ListSubscription").filter(id=self.sub.id).first()).opt_in_state

    async def test_get_asks_and_confirms_nothing(self):
        """A scanner confirming the address is exactly what double opt-in exists to prevent."""
        page = await _controller().consent_confirm(_ConsentRequest(), self.token)
        self.assertEqual(page["template"], "confirm_prompt.jinja")
        self.assertEqual(await self._state(), "Pending")

    async def test_post_confirms(self):
        page = await _controller().consent_confirm_post(_ConsentRequest(), self.token)
        self.assertEqual(page["template"], "confirmed.jinja")
        self.assertEqual(await self._state(), "Confirmed")


class TestTokenSecret(TestCase):
    """The signer reads SECRET_KEY required — never a fallback anyone can read."""

    def _without_secret(self, value=None):
        saved = config_module.GLOBAL_CONFIG.get("SECRET_KEY", None)
        had = "SECRET_KEY" in config_module.GLOBAL_CONFIG
        if value is None:
            config_module.GLOBAL_CONFIG.pop("SECRET_KEY", None)
        else:
            config_module.GLOBAL_CONFIG["SECRET_KEY"] = value

        def restore():
            if had:
                config_module.GLOBAL_CONFIG["SECRET_KEY"] = saved
            else:
                config_module.GLOBAL_CONFIG.pop("SECRET_KEY", None)

        self.addCleanup(restore)

    async def test_an_unset_key_refuses_to_sign(self):
        self._without_secret()
        with self.assertRaises(ConfigurationError):
            make_token("unsub", 1, 0)

    async def test_a_placeholder_key_refuses_to_sign(self):
        self._without_secret("change-me-in-production")
        with self.assertRaises(ConfigurationError):
            make_token("unsub", 1, 0)

    async def test_with_no_key_a_link_signed_with_the_old_fallback_is_not_believed(self):
        """The attack: sign `unsub:<any contact>` with the literal that used to be the default.
        On an install that forgot its key that link was accepted; now nothing is verified."""
        import base64
        import hashlib
        import hmac

        self._without_secret()
        body = "unsub:1:0"
        sig = base64.urlsafe_b64encode(
            hmac.new(b"change-me-in-production", body.encode(), hashlib.sha256).digest()
        ).decode().rstrip("=")
        forged = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=") + "." + sig
        with self.assertRaises(ConfigurationError):
            read_token("unsub", forged)


class TestTokenIsBoundToItsDatabase(TestCase):
    """One server hosts several databases with ONE SECRET_KEY, and contact ids are sequential in
    each. A token signed over only `(purpose, contact, list)` was therefore valid on every
    database the server hosts: whoever received an unsubscribe link from one tenant's campaign
    — or ran a tenant of their own — could unsubscribe, subscribe or read the preferences of the
    contact with the same id in any other tenant, by sending the link to that tenant's host."""

    async def test_a_token_minted_by_another_database_is_not_believed(self):
        from fullfinity.engine.base import env_ctx

        env = env_ctx.get()
        own = env.db_name
        env.db_name = f"{own}_another_tenant"
        try:
            foreign = make_token("unsub", 7, 0)
        finally:
            env.db_name = own
        self.assertIsNone(read_token("unsub", foreign))
        # ...while this database's own token for the same contact still reads.
        self.assertEqual(read_token("unsub", make_token("unsub", 7, 0)), (7, 0))
