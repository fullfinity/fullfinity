# SPDX-License-Identifier: Apache-2.0
"""A chrome variant's declared defaults must reach the render, and the contact header must
put exactly one way to call on the screen.

Both of these were found by looking at a page rather than by a failing test, which is why
they are pinned here.

The first is the older and quieter bug: header and footer variants were rendered with
`default_settings` and the site's saved settings only, and never with the defaults declared
in the template's own `schema`. Every shipped header declares `sticky: default: true`, so a
site that had never opened the header settings form got a header that scrolled away while
its settings form showed the box ticked — and the only possible bug report was "the toggle
does nothing".

The second is a design rule the contact header has to keep: a phone number in the strip AND
a call button under it is two answers to one question. The number moves between the two
depending on width; it never appears twice.

Run: ./fullfinity-server -c config.yaml test --module website -k chrome_settings
"""

import re

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestChromeSettingsResolveSchemaDefaults(TestCase):
    async def _headers(self):
        Template = get_model("WebsiteSectionTemplate")
        return await Template.filter(category="Header").order_by("identifier ASC").all()

    async def test_every_shipped_header_declares_and_receives_its_defaults(self):
        from fullfinity.modules.website.routes.web_website import resolve_chrome_settings

        missing = []
        for header in await self._headers():
            declared = {
                entry["id"]: entry["default"]
                for entry in (header.schema or [])
                if isinstance(entry, dict) and "id" in entry and "default" in entry
            }
            if not declared:
                continue
            resolved = resolve_chrome_settings(header, {}, None)
            for key, value in declared.items():
                if resolved.get(key) != value:
                    missing.append(f"{header.identifier}.{key}")

        self.assertFalse(
            missing,
            f"{len(missing)} chrome setting(s) declare a default that never reaches the "
            f"render: {missing}. A site that has not opened the settings form gets the "
            "template's declared behaviour — or the form is lying about what is on.",
        )

    async def test_a_saved_setting_beats_the_default_and_a_draft_beats_both(self):
        from fullfinity.modules.website.routes.web_website import resolve_chrome_settings

        header = next(h for h in await self._headers() if h.identifier == "header_classic")
        self.assertTrue(resolve_chrome_settings(header, {}, None).get("sticky"))
        self.assertFalse(resolve_chrome_settings(header, {"sticky": False}, None).get("sticky"))
        self.assertTrue(
            resolve_chrome_settings(header, {"sticky": False}, {"sticky": True}).get("sticky"),
            "the live preview no longer overrides what the site saved, so the builder shows "
            "the old value while you are editing it",
        )


def _markup(html: str) -> str:
    """The rendered elements, without the variant's own <style> block.

    A chrome variant ships its CSS alongside its markup, so every class name it styles
    appears in the document whether or not the element was rendered — asserting a class is
    absent against the whole string can never fail.
    """
    return re.sub(r"(?is)<style\b.*?</style>", "", html)


class TestContactHeaderOffersOneWayToCall(TestCase):
    async def _render(self, settings: dict, **context) -> str:
        from fullfinity.modules.website._template_macros import compile_template
        from fullfinity.modules.website.routes.web_website import resolve_chrome_settings

        Template = get_model("WebsiteSectionTemplate")
        header = await Template.filter(identifier="header_contact").first()
        self.assertTrue(header, "the contact header is not installed")
        base = {
            "nav_items": [],
            "is_authenticated": False,
            "user_display_name": "",
            "user_menu_items": [],
            "website_name": "Ace Plumbing",
            "website_logo": "",
            "company_logo": "",
            "company_phone": "",
            "navbar_actions": [],
        }
        base.update(context)
        compiled = compile_template(header.template)
        return compiled.render(
            settings=resolve_chrome_settings(header, settings, None),
            section_id="global-header",
            **base,
        )

    async def test_the_phone_falls_back_to_the_company_number(self):
        html = await self._render({}, company_phone="(555) 014-2200")
        self.assertIn("tel:5550142200", html, "the header ignores the company's own number, so "
                      "a site nobody has configured shows no way to call")
        html = await self._render({"phone": "(555) 900-1234"}, company_phone="(555) 014-2200")
        self.assertIn("tel:5559001234", html, "the phone setting no longer overrides the company number")

    async def test_no_phone_anywhere_draws_no_call_control(self):
        html = _markup(await self._render({}, company_phone=""))
        self.assertNotIn("tel:", html, "an empty phone still renders a call control, which "
                         "dials nothing")

    async def test_the_number_is_offered_once_per_width(self):
        """Exactly one call control renders, and it is a tel: link at every width.

        The strip is where a visitor looks for the hours and the number, so when it shows it
        carries the number on a phone as readily as on a laptop. The button in the menu row
        exists only for the site that turned the strip off — as a second control beside the
        strip it was a large icon repeating a number already on screen, one tap away from the
        menu it sat next to.
        """
        with_strip = _markup(await self._render({}, company_phone="(555) 014-2200"))
        strip_phone = re.search(r'class="site-header__strip-phone[^"]*"', with_strip)
        self.assertTrue(strip_phone, "the strip lost its number, so a site with the strip on "
                        "shows no way to call")
        self.assertNotIn("d-none", strip_phone.group(0),
                         "the strip's number is hidden at some width — it is the only call "
                         "control there is when the strip shows")
        self.assertNotIn("site-header__call", with_strip,
                         "a call button renders beside the strip's number: two answers to one "
                         "question, which is exactly what was removed")

        without_strip = _markup(
            await self._render({"show_utility": False}, company_phone="(555) 014-2200")
        )
        self.assertNotIn("site-header__strip-phone", without_strip)
        button = re.search(r'class="btn btn-outline-secondary site-header__call[^"]*"', without_strip)
        self.assertTrue(button, "with the strip off there is no call control at all")
        self.assertNotIn("d-lg-none", button.group(0),
                         "with no strip, the call button is the only control there is — "
                         "hiding it on wide layouts leaves no way to call at all")

    async def test_the_booking_button_is_always_outside_the_collapse(self):
        html = _markup(await self._render({}))
        collapse_at = html.index('id="chromeNavContact"')
        cta_at = html.index("site-header__cta")
        self.assertGreater(
            cta_at, collapse_at,
            "the booking button moved inside the collapsing menu — on a phone that is one "
            "tap away from invisible, and it is the element this header exists for",
        )
