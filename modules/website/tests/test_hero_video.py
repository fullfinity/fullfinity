# SPDX-License-Identifier: Apache-2.0
"""A hero plays a background video, whichever kind of link the merchant pasted.

Driven through the real preview path (`WebsitePageSection.render_preview`), which is what
compiles a section's source with the shared macro prelude — so this also pins that the
prelude reaches sections at all. Without it a template calling `background_video()` raises
"'background_video' is undefined" and the band renders as an error card.

Run with:
    ./fullfinity-server -c config.yaml test --module website -k HeroVideo
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class HeroVideoBase(TestCase):
    _seq = 0

    async def _hero(self, settings):
        """A hero section on a real page, carrying `settings`."""
        Website = get_model("Website")
        Company = get_model("Company")
        WebPage = get_model("WebPage")
        Section = get_model("WebsitePageSection")

        company = await Company.filter().first()
        if not company:
            return None

        HeroVideoBase._seq += 1
        n = HeroVideoBase._seq
        website = await Website.create(
            name=f"Hero Video Store {n}", code=f"hero-video-{n}", company=company
        )
        page = await WebPage.create(name=f"Hero {n}", slug=f"hero-video-{n}", website=website)
        return (
            await Section.create(
                page=page.id,
                template_identifier="hero_centered",
                name="Hero",
                order=1,
                settings_data=settings,
            )
        )[0]


class TestHeroVideo(HeroVideoBase):
    async def test_a_file_plays_as_a_video_element(self):
        hero = await self._hero({
            "heading": "Watch this",
            "background_image": "/website/static/images/hero-building.jpg",
            "video_url": "https://cdn.example.com/hero.mp4",
        })
        if not hero:
            self.skipTest("no company fixture")

        html = (await hero.render_preview()).get("html", "")

        self.assertIn("<video", html)
        self.assertIn("https://cdn.example.com/hero.mp4", html)
        # The image becomes the poster rather than being discarded.
        self.assertIn('poster="/website/static/images/hero-building.jpg"', html)
        # A background video that could not be muted would be blocked by the browser, and a
        # visitor who cannot pause it has no escape — so both are non-negotiable.
        self.assertIn("muted", html)
        self.assertIn("loop", html)
        # Reduced motion is honoured by the source itself: no match, no load, poster remains.
        self.assertIn("prefers-reduced-motion: no-preference", html)

    async def test_a_youtube_link_plays_as_a_muted_background(self):
        hero = await self._hero({
            "heading": "Watch this",
            "video_url": "https://youtu.be/dQw4w9WgXcQ",
        })
        if not hero:
            self.skipTest("no company fixture")

        html = (await hero.render_preview()).get("html", "")

        self.assertIn("<iframe", html)
        self.assertIn("youtube-nocookie.com/embed/dQw4w9WgXcQ", html)
        self.assertIn("autoplay=1", html)
        self.assertIn("mute=1", html)
        # The whole player is suppressed, not merely its control bar — hiding the bar alone
        # still left pause and next buttons appearing over the headline on hover.
        self.assertIn("controls=0", html)
        self.assertIn("disablekb=1", html)
        self.assertIn("fs=0", html)
        self.assertIn("iv_load_policy=3", html)
        # A background is decoration: it must not take focus or swallow clicks meant for the
        # call-to-action sitting on top of it.
        self.assertIn('aria-hidden="true"', html)
        self.assertIn("pointer-events:none", html)

    async def test_the_player_is_shielded_even_with_no_darkening(self):
        """A hero whose overlay is 0 still needs the layer over the iframe: without an
        element in front, the player's own chrome is what answers the pointer."""
        hero = await self._hero({
            "heading": "Watch this",
            "overlay_opacity": 0,
            "video_url": "https://youtu.be/dQw4w9WgXcQ",
        })
        if not hero:
            self.skipTest("no company fixture")

        html = (await hero.render_preview()).get("html", "")

        # One element covering the layer, carrying no darkening of its own.
        self.assertIn('<div style="position:absolute;inset:0;"></div>', html)

    async def test_no_video_renders_no_media_layer(self):
        """The setting is optional, and an empty one costs nothing — no element, no request."""
        hero = await self._hero({"heading": "Plain", "background_image": "/img/x.jpg"})
        if not hero:
            self.skipTest("no company fixture")

        html = (await hero.render_preview()).get("html", "")

        self.assertNotIn("<video", html)
        self.assertNotIn("<iframe", html)
        self.assertNotIn("ff-media-layer", html)

    async def test_the_copy_is_light_over_a_video_with_no_poster(self):
        """The colour choices used to key on the background IMAGE, so a video-only hero drew
        dark type on its own footage."""
        hero = await self._hero({
            "heading": "Watch this",
            "video_url": "https://youtu.be/dQw4w9WgXcQ",
        })
        if not hero:
            self.skipTest("no company fixture")

        html = (await hero.render_preview()).get("html", "")

        self.assertIn("text-white", html)
        self.assertNotIn("bg-light", html)
