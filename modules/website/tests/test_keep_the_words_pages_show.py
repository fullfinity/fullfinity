# SPDX-License-Identifier: Apache-2.0
"""After the upgrade every existing page still says what it said.

Render used to fill an unsaved setting from the template's sample text; it no longer does. So
the upgrade stores, on each section, header, footer and mega menu, the sample text it was
showing — read from the template rows as they were before the release re-imports them. Get
this wrong and every hero that never saved its heading goes blank on upgrade.

Fixture for change id 14 (`keep_the_words_pages_show`).

Run: ./fullfinity-server -c config.yaml test --module website -k KeepTheWords
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase
from fullfinity.modules.website.migrations import keep_the_words_pages_show

_SCHEMA = [
    {"type": "text", "id": "eyebrow"},
    {"type": "text", "id": "heading"},
    {"type": "text", "id": "kicker", "default": "Shipped on the schema"},
    {"type": "text", "id": "secret", "content": True},
    {"type": "switch", "id": "show_buttons", "default": True},
]


class TestKeepTheWordsPagesShow(TestCase):
    async def setUp(self):
        await super().setUp()
        # The section is created BEFORE its template exists, so it is stored with only what it
        # was given — a section saved under the old rule, which never took its sample text.
        self.site = await get_model("Website").filter(active=True).order_by("id ASC").first()
        page = (await get_model("WebPage").create(
            name="Keep Words", slug="test-keep-words", website=self.site.id
        ))[0]
        self.section = (await get_model("WebPageLayout").create(
            page=page.id, template_identifier="test_keep_words_hero", name="Hero", order=1,
            settings_data={"background_image": "/hero.jpg", "eyebrow": "Our own line"},
        ))[0]
        Template = get_model("WebsiteSectionTemplate")
        self.template = (await Template.create(
            identifier="test_keep_words_hero",
            name="Keep Words Hero",
            category="Hero",
            template="<h1>{{ settings.heading }}</h1>",
            schema=_SCHEMA,
            default_settings={
                "eyebrow": "Introducing our platform",
                "heading": "Build Something Amazing",
                "secret": "Was rendered blank",
                "overlay_opacity": 0.45,
            },
        ))[0]

    async def _run(self):
        await keep_the_words_pages_show(env_ctx.get())
        return await get_model("WebPageLayout").filter(id=self.section.id).first()

    async def test_the_sample_text_a_section_showed_is_stored_on_it(self):
        stored = (await self._run()).settings_data
        self.assertEqual("Build Something Amazing", stored.get("heading"))
        self.assertEqual("Shipped on the schema", stored.get("kicker"),
                         "a text default declared on the schema was shown too")
        self.assertEqual(0.45, stored.get("overlay_opacity"),
                         "a value from the sample set was shown, option or not")

    async def test_what_the_section_already_held_is_kept(self):
        stored = (await self._run()).settings_data
        self.assertEqual("Our own line", stored.get("eyebrow"))
        self.assertEqual("/hero.jpg", stored.get("background_image"))

    async def test_what_was_not_shown_is_not_stored(self):
        stored = (await self._run()).settings_data
        self.assertNotIn("secret", stored, "a content-flagged setting rendered blank before")
        self.assertNotIn("show_buttons", stored,
                         "an option default keeps applying from the shared section")

    async def test_running_twice_changes_nothing(self):
        first = (await self._run()).settings_data
        second = (await self._run()).settings_data
        self.assertEqual(first, second)

    async def test_the_sites_header_keeps_its_sample_text(self):
        Website = get_model("Website")
        await Website.update([self.site], header_template=self.template.id)
        # Taking a header on stores its sample now; clear it to stand for a site whose header
        # was chosen before that, under the old rule.
        await Website.update([self.site], header_settings={})
        await keep_the_words_pages_show(env_ctx.get())
        site = await Website.filter(id=self.site.id).first()
        self.assertEqual("Build Something Amazing", site.header_settings.get("heading"))
