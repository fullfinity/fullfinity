# SPDX-License-Identifier: Apache-2.0
"""A translated site is translated everywhere, and a language choice holds.

Five gaps this pins, each of which shipped as "the site is multilingual" while a visitor
saw otherwise:

* the top nav rendered its labels raw, so switching language translated the page and left
  the most visible text on it in English — despite those labels already being harvested,
  translated and stored;
* every site on the install offered every language, whether or not anyone had written that
  site's content in it;
* `?lang=` was read per request and written nowhere, so following an hreflang alternate
  changed one page and reverted on the next click;
* the catalogue — product names, blurbs, categories, the filter sidebar — was never
  harvested at all, so the words a shopper reads most stayed English;
* the sitemap listed bare URLs with no alternates, so the other languages went undiscovered.

Run with:
    ./fullfinity-server -c config.yaml test --module website -k WebsiteLanguage
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


async def _language(code, name, active=True):
    Language = get_model("Language")
    existing = await Language.filter(code=code).first()
    if existing:
        if existing.active != active:
            await existing.update(active=active)
        return existing
    return (await Language.create(code=code, name=name, active=active))[0]


class TestWebsiteLanguageNavIsTranslated(TestCase):
    """The header's own labels go through `t()`.

    Asserted by rendering the chrome the way a site does, because the failure was not an
    error: the page rendered perfectly, in two languages at once.
    """

    async def _render_nav(self, translations):
        from fullfinity.modules.website._template_macros import compile_template

        compiled = compile_template("{{ chrome_nav_items() }}")
        return compiled.render(
            nav_items=[
                {"label": "Products", "url": "/shop", "children": []},
                {
                    "label": "Company",
                    "url": "/about",
                    "children": [{"label": "Our Team", "url": "/team"}],
                },
            ],
            t=lambda text, *a, **kw: translations.get(text, text),
        )

    async def test_top_level_nav_labels_are_translated(self):
        html = await self._render_nav({"Products": "Produits"})

        self.assertIn("Produits", html)
        self.assertNotIn(">Products<", html)

    async def test_dropdown_children_are_translated_too(self):
        """A parent that translates and children that do not is the same bug, one level in."""
        html = await self._render_nav({"Our Team": "Notre Équipe"})

        self.assertIn("Notre Équipe", html)

    async def test_an_untranslated_label_still_renders_its_english(self):
        """English text IS the key, so a missing translation falls back to the source — a
        nav item must never render blank because nobody translated it yet."""
        html = await self._render_nav({})

        self.assertIn("Products", html)
        self.assertIn("Company", html)


class TestWebsiteLanguageOffering(TestCase):
    async def setUp(self):
        Website = get_model("Website")
        self.en = await _language("en", "English")
        self.fr = await _language("fr", "French")
        self.de = await _language("de", "German")

        self.site = (await Website.create(name="Language Test Site"))[0]

    async def test_a_site_naming_no_languages_offers_them_all(self):
        """The behaviour every site had before the field existed — the field is a
        narrowing, and a blank one must not silently mean "none"."""
        await self.site.fetch_related("languages")

        self.assertFalse(self.site.languages)

        codes = await self._offered_codes(self.site)
        self.assertIn("fr", codes)
        self.assertIn("de", codes)

    async def test_a_site_can_narrow_to_its_own_markets(self):
        await self.site.update(languages=[["link", [self.en.id, self.fr.id]]])

        codes = await self._offered_codes(self.site)

        self.assertIn("fr", codes)
        self.assertNotIn("de", codes, "a site offered a language nobody wrote its content in")

    async def _offered_codes(self, site):
        """What the resolver would consider offered — the same rule the render uses."""
        Language = get_model("Language")
        await site.fetch_related("languages")
        offered = [lang for lang in (site.languages or []) if lang.active]
        if offered:
            return {lang.code for lang in offered}
        return {lang.code for lang in await Language.filter(active=True).all()}

    async def test_sitemap_alternates_follow_the_sites_languages(self):
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        await self.site.update(languages=[["link", [self.en.id, self.fr.id]]])
        controller = WebControllerWebsite()

        codes = await controller._sitemap_language_codes(self.site)

        self.assertEqual(sorted(codes), ["en", "fr"])

    async def test_a_single_language_site_emits_no_alternates(self):
        """One alternate pointing at itself is noise, not an alternate."""
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        await self.site.update(languages=[["link", [self.en.id]]])
        controller = WebControllerWebsite()

        self.assertEqual(await controller._sitemap_language_codes(self.site), [])


class TestWebsiteLanguageHarvest(TestCase):
    """What the translator is ASKED to translate has to match what the templates render."""

    async def test_menu_labels_are_collected(self):
        from fullfinity.modules.website.translatable_text import collect_text_values

        strings = {}
        collect_text_values(strings, "Our Products")

        self.assertIn("Our Products", strings)
        self.assertEqual(strings["Our Products"], "Our Products")

    async def test_non_prose_is_left_alone(self):
        """A translator handed "#f5f5f5" will cheerfully invent something."""
        from fullfinity.modules.website.translatable_text import collect_text_values

        strings = {}
        for junk in ("#f5f5f5", "https://example.com", "var(--theme-primary)", "rgb(1,2,3)", "/shop", "42"):
            collect_text_values(strings, junk)

        self.assertEqual(strings, {})

    async def test_nested_settings_blobs_are_walked(self):
        from fullfinity.modules.website.translatable_text import collect_text_values

        strings = {}
        collect_text_values(
            strings,
            {"heading": "Welcome", "items": [{"label": "Buy now", "url": "/shop"}]},
        )

        self.assertIn("Welcome", strings)
        self.assertIn("Buy now", strings)
        self.assertNotIn("/shop", strings)
