# SPDX-License-Identifier: Apache-2.0
"""The page builder's Translate button works on every record type it edits.

The toolbar sends `action_translate_content` to `BlogPost` on a post and to `WebPage` on a
page. The post had no such method (every press failed), and the page's version called a
section-only helper on the page itself, so it raised as soon as the page had a section.
Both now run one implementation on the section model.

Run with:
    ./fullfinity-server -c config.yaml test --module blog -k TranslateContent
"""
from unittest import mock

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


async def _fake_ai(strings, code, name):
    return {source: f"[{code}] {source}" for source in strings}


class TestTranslateContent(TestCase):
    async def setUp(self):
        self.website = await get_model("Website").filter().first()
        if not self.website:
            self.skipTest("no website fixture")
        Language = get_model("Language")
        if not await Language.filter(code="zz").first():
            await Language.create(name="Testish", code="zz", active=True)
        Template = get_model("WebsiteSectionTemplate")
        self.template = await Template.filter(identifier="translate_content_test_section").first()
        if not self.template:
            self.template = (await Template.create(
                name="Translate Content Test Section",
                identifier="translate_content_test_section",
                template="<div>{{ settings.heading }}</div>",
                schema=[
                    {"type": "text", "id": "heading", "label": "Heading"},
                    {"type": "url", "id": "link", "label": "Link"},
                ],
                default_settings={"heading": "Hello"},
                category="Content",
            ))[0]

    async def _section(self, owner_field, owner_id):
        section = await get_model("WebsitePageSection").create_from_template(
            template_identifier=self.template.identifier,
            owner_field=owner_field,
            owner_id=owner_id,
        )
        await section.update(settings_data={"heading": "Fresh roasts weekly", "link": "/shop"})
        return section

    async def _translate(self, record):
        with mock.patch("fullfinity.engine.translation.translate_strings_with_ai", _fake_ai):
            return await record.action_translate_content()

    async def test_a_blog_post_translates_its_sections_and_its_own_text(self):
        post = (await get_model("BlogPost").create([{
            "title": "Our Beans", "slug": "translate-content-post", "website": self.website,
            "meta_title": "Beans",
        }]))[0]
        section = await self._section("blog_post", post.id)

        result = await self._translate(post)

        self.assertEqual(result["color"], "green")
        section = await get_model("WebsitePageSection").filter(id=section.id).first()
        # Every active language is translated; another one active in the suite (Arabic) is
        # not this test's business, so only the test language is checked.
        self.assertEqual(
            ((section.translations or {}).get("settings_data.heading") or {}).get("zz"),
            "[zz] Fresh roasts weekly",
        )
        self.assertNotIn("settings_data.link", section.translations or {})
        post = await get_model("BlogPost").filter(id=post.id).first()
        self.assertEqual(((post.translations or {}).get("title") or {}).get("zz"), "[zz] Our Beans")

    async def test_a_page_with_a_section_translates(self):
        page = (await get_model("WebPage").create(
            name="Translate Content Page", slug="translate-content-page",
            website=self.website.id,
        ))[0]
        section = await self._section("page", page.id)

        result = await self._translate(page)

        self.assertEqual(result["color"], "green")
        section = await get_model("WebsitePageSection").filter(id=section.id).first()
        # Every active language is translated; another one active in the suite (Arabic) is
        # not this test's business, so only the test language is checked.
        self.assertEqual(
            ((section.translations or {}).get("settings_data.heading") or {}).get("zz"),
            "[zz] Fresh roasts weekly",
        )

    async def test_a_second_press_leaves_existing_translations_alone(self):
        post = (await get_model("BlogPost").create([{
            "title": "Again", "slug": "translate-content-again", "website": self.website,
        }]))[0]
        await self._section("blog_post", post.id)
        await self._translate(post)

        result = await self._translate(post)

        self.assertEqual(result["color"], "blue")

    async def test_the_whole_site_is_translated_onto_its_pages_and_posts(self):
        """Translate All Pages gives what pressing Translate on every page and post gives:
        each section's copy stored on the section. It used to put the sections' text in the
        shared catalogue, where one page's wording became every page's."""
        page = (await get_model("WebPage").create(
            name="All Pages Page", slug="translate-all-page", website=self.website.id,
        ))[0]
        page_section = await self._section("page", page.id)
        post = (await get_model("BlogPost").create([{
            "title": "All Pages Post", "slug": "translate-all-post", "website": self.website,
        }]))[0]
        post_section = await self._section("blog_post", post.id)

        with mock.patch("fullfinity.engine.translation.translate_strings_with_ai", _fake_ai):
            result = await self.website.action_translate_all_pages()

        self.assertEqual(result["color"], "green")
        Section = get_model("WebsitePageSection")
        for section in (page_section, post_section):
            section = await Section.filter(id=section.id).first()
            self.assertEqual(
                ((section.translations or {}).get("settings_data.heading") or {}).get("zz"),
                "[zz] Fresh roasts weekly",
            )
        post = await get_model("BlogPost").filter(id=post.id).first()
        self.assertEqual(((post.translations or {}).get("title") or {}).get("zz"), "[zz] All Pages Post")
        self.assertIsNone(
            await get_model("Translation").filter(source="Fresh roasts weekly").first(),
            "a section's copy does not go into the shared catalogue",
        )
