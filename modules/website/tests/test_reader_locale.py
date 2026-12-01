# SPDX-License-Identifier: Apache-2.0
"""Public pages write dates and numbers for the READER, and remember a language choice.

* The formatting locale is the reader's regional form of the page language (an Australian
  on an English-only site writes "10 Nov 2026"), from their browser — every region, not only
  the ones with a Language record.
* The time zone is the browser's own (`ff_tz` cookie), else the signed-in person's profile.
* A signed-in person's account language beats a browser cookie that may predate their
  signing in, and the header switcher saves to the account.

Run: ./fullfinity-server -c config.yaml test --module website -k test_reader_locale
"""

import types

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _Req:
    def __init__(self, path="/", headers=None, cookies=None, params=None, payload=None):
        self.query_params = dict(params or {})
        self.cookies = dict(cookies or {})
        self.headers = dict(headers or {})
        self.url = type("_Url", (), {"path": path, "query": "", "scheme": "https"})()
        self.state = types.SimpleNamespace()
        self._payload = payload or {}

    async def json(self):
        return self._payload


class _ReaderFixture(TestCase):
    def _controller(self):
        from fullfinity.modules.core.routes.web import WebController
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        class _ComposedWeb(WebControllerWebsite, WebController):
            pass

        return _ComposedWeb()

    async def setUp(self):
        Language = get_model("Language")
        # `active` doubles as the archive flag on Language, so an inactive one is only
        # visible with include_archived().
        self.en = await Language.filter(code="en").include_archived().first()
        self.fr = await Language.filter(code="fr").include_archived().first()
        if not self.en or not self.fr:
            self.skipTest("en/fr language records are not seeded")
        await Language.update([self.en, self.fr], active=True)
        self.website = await get_model("Website").filter(is_default=True).first()
        if not self.website:
            self.skipTest("no default website")
        await self.website.update(languages=[["clear"]])  # offer every active language

    async def _member(self, language=None, timezone="UTC"):
        """A signed-in customer: portal group only, so they are 'signed in' and nothing more."""
        User, Group = get_model("User"), get_model("Group")
        portal = await Group.filter(identifier="core_portal").first()
        email = f"reader_{language.code if language else 'none'}_{timezone.replace('/', '_')}@test.fullfinity"
        user = await User.filter(email=email).first()
        if not user:
            user = (
                await User.create(
                    name="Reader", email=email, state="Activated",
                    groups=[["link", portal.id]], timezone=timezone,
                    language=language.id if language else None,
                )
            )[0]
        return user

    async def _visitor(self):
        """An anonymous visitor: a user holding ONLY core_public.

        `act_as_role("core_public")` with no email mints a user from the default template,
        which includes core_internal — i.e. a signed-in member, whose profile time zone and
        language would answer every question these tests ask of an anonymous visitor.
        """
        User, Group = get_model("User"), get_model("Group")
        email = "reader_visitor@test.fullfinity"
        if not await User.filter(email=email).first():
            public = await Group.filter(identifier="core_public").first()
            await User.create(name="Visitor", email=email, state="Activated", groups=[["link", public.id]])
        return email

    async def _context(self, request, group="core_public", email=None):
        if group == "core_public" and email is None:
            email = await self._visitor()
        controller = self._controller()
        controller._current_request = request
        page = controller._create_dynamic_page(name="Forum", website=self.website)
        request_context = await controller._get_request_context(request, "forum")
        async with self.act_as_role(group, email=email):
            return await controller._build_render_context(page, [], request_context)


class TestReaderLocale(_ReaderFixture):
    async def test_an_australian_reads_australian_dates_on_an_english_page(self):
        ctx = await self._context(
            _Req(headers={"accept-language": "en-AU,en;q=0.9"}, cookies={"ff_tz": "Australia/Sydney"})
        )
        self.assertEqual(ctx["_language"], "en")
        self.assertEqual(ctx["_format_locale"], "en_AU")
        self.assertEqual(str(ctx["_timezone"]), "Australia/Sydney")

    async def test_indian_grouping_without_a_language_record(self):
        ctx = await self._context(_Req(headers={"accept-language": "en-IN"}))
        self.assertEqual(ctx["_format_locale"], "en_IN")
        self.assertEqual(ctx["_locale"]["grouping"], "3;2")

    async def test_a_bad_time_zone_cookie_is_ignored(self):
        ctx = await self._context(_Req(cookies={"ff_tz": "<script>"}))
        self.assertIsNone(ctx["_timezone"])

    async def test_signed_in_profile_language_beats_a_stale_cookie(self):
        member = await self._member(language=self.fr, timezone="Europe/Paris")
        ctx = await self._context(
            _Req(cookies={"website_language": "en"}), group="core_portal", email=member.email
        )
        self.assertEqual(ctx["_language"], "fr")
        self.assertEqual(str(ctx["_timezone"]), "Europe/Paris", "the profile covers a first visit")

    async def test_explicit_lang_link_still_wins(self):
        member = await self._member(language=self.fr)
        ctx = await self._context(
            _Req(params={"lang": "en"}), group="core_portal", email=member.email
        )
        self.assertEqual(ctx["_language"], "en")
        member = await get_model("User").filter(id=member.id).first()
        self.assertEqual(member.language_id, self.fr.id, "following a link does not change the account")


class TestLanguageSwitcher(_ReaderFixture):
    async def _switch(self, code, group="core_public", email=None):
        if group == "core_public" and email is None:
            email = await self._visitor()
        controller = self._controller()
        async with self.act_as_role(group, email=email):
            return await controller.set_website_language(_Req(payload={"code": code}))

    async def test_switcher_saves_to_a_signed_in_account(self):
        member = await self._member(language=self.en)
        response = await self._switch("fr", group="core_portal", email=member.email)
        self.assertEqual(response.status_code, 200)
        self.assertIn("website_language=fr", response.headers.get("set-cookie", ""))
        member = await get_model("User").filter(id=member.id).first()
        self.assertEqual(member.language_id, self.fr.id)

    async def test_switcher_for_a_visitor_only_sets_the_cookie(self):
        guest = await get_model("User").filter(identifier="core_guest_user").include_archived().first()
        before = guest.language_id if guest else None
        response = await self._switch("fr")
        self.assertEqual(response.status_code, 200)
        if guest:
            guest = await get_model("User").filter(id=guest.id).include_archived().first()
            self.assertEqual(guest.language_id, before, "the shared guest user is never written")

    async def test_switcher_refuses_a_language_the_site_does_not_offer(self):
        await self.website.update(languages=[["link", [self.en.id]]])
        response = await self._switch("fr")
        self.assertEqual(response.status_code, 400)


class TestSignedInTimeZone(_ReaderFixture):
    """A signed-in reader reads their STORED zone, which follows their device while
    "Set Time Zone Automatically" is on and stays put once they have chosen one — so a
    page, the app and the emails we send them agree (`User.reader_timezone`)."""

    async def test_an_automatic_member_follows_and_stores_the_device_zone(self):
        member = await self._member()  # no zone named at creation -> automatic, on UTC
        self.assertTrue(member.timezone_auto)
        ctx = await self._context(
            _Req(cookies={"ff_tz": "Australia/Sydney"}), group="core_portal", email=member.email
        )
        self.assertEqual(str(ctx["_timezone"]), "Australia/Sydney")
        stored = await get_model("User").filter(id=member.id).first()
        self.assertEqual(stored.timezone, "Australia/Sydney", "adopted, so emails agree with the page")

    async def test_a_chosen_zone_beats_the_device(self):
        member = await self._member(timezone="Europe/Paris")  # named at creation -> chosen
        self.assertFalse(member.timezone_auto)
        ctx = await self._context(
            _Req(cookies={"ff_tz": "Australia/Sydney"}), group="core_portal", email=member.email
        )
        self.assertEqual(str(ctx["_timezone"]), "Europe/Paris")

    async def test_a_multi_word_stored_zone_resolves(self):
        """Stored choices spell the zone with spaces ("America/New York"); handing that to
        the tz library as-is resolved nothing, and the reader silently got UTC."""
        member = await self._member(timezone="America/New York")
        ctx = await self._context(_Req(), group="core_portal", email=member.email)
        self.assertEqual(str(ctx["_timezone"]), "America/New_York")
