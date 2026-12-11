# SPDX-License-Identifier: Apache-2.0
"""A sign-in page and an invitation say WHICH sign-in they are: the company and its address.

One person can hold several sign-ins that all draw the same page — their employer's install, a
client's, a hosted workspace beside the hosting provider's own account page. An unnamed card
cannot tell them which one they are on, and an invitation that does not say where to sign in
leaves them to guess (fullfinity/fullfinity-core#366).

Pinned:

* the sign-in card is handed the company and the install's address (from `get_base_url`, the
  same answer the invitation uses), escaped so a company name cannot break out of the markup;
* with nothing to say, a module's line under the form is absent, and the hook carries one when
  an extension answers it;
* the invitation email names the company and links the address they will sign in at.

Run: ./fullfinity-server -c config.yaml test --module core -k sign_in_names_its_site
"""
import html
import json
import re

from fullfinity.engine.base import get_model
from fullfinity.engine.middleware import set_param
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.routes.web import WebController


def _identity(source, **params):
    return source.format(**params) if params else source


class TestSignInNamesItsSite(TestCase):
    async def setUp(self):
        await super().setUp()
        await set_param("base_url", "https://books.example.com")

    async def _login_props(self, controller, **context):
        entry = await get_model("WebPageLayout").filter(identifier="login_page").first()
        await entry.fetch_related("block")
        rendered = await controller._render_block(
            entry, {"path": "login", "t": _identity, **context})
        raw = re.search(r"data-props='([^']*)'", rendered).group(1)
        return json.loads(html.unescape(raw))

    async def test_the_card_names_the_company_and_the_address(self):
        props = await self._login_props(WebController(), site_name="Acme <Trading> & Co's")
        self.assertEqual(props["siteName"], "Acme <Trading> & Co's")
        self.assertEqual(props["siteAddress"], "books.example.com")
        self.assertIsNone(props["notice"], "a line under the form that nobody asked for")

    async def test_a_site_drawing_the_page_names_its_own_company(self):
        props = await self._login_props(WebController(), site_name="Main Website",
                                        company_name="Acme Trading")
        self.assertEqual(props["siteName"], "Acme Trading")

    async def test_an_extension_adds_a_line_under_the_form(self):
        class _Extended(WebController):
            async def _login_notice(self):
                return {"text": "Looking for something else?", "linkLabel": "Find it",
                        "linkUrl": "/find"}

        props = await self._login_props(_Extended(), site_name="Acme")
        self.assertEqual(props["notice"], {"text": "Looking for something else?",
                                           "linkLabel": "Find it", "linkUrl": "/find"})

    async def test_the_invitation_names_the_address_to_sign_in_at(self):
        contact = (await get_model("Contact").create(
            name="Rui Costa", email="rui.costa.signin@example.com", entity_type="Person"))[0]
        user = (await get_model("User").create(
            name="Rui Costa", email=contact.email, contact=contact.id))[0]
        await user.fetch_related("default_company")

        await user.send_invite()

        invite = (await get_model("Message").filter(
            tracking_identifier=f"user_{user.id}_invite").all())[0]
        company = html.escape(user.default_company.name)
        self.assertIn(f'You sign in to {company} at <a href="https://books.example.com/login">'
                      'books.example.com</a>.', invite.content)
