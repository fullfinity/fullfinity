# SPDX-License-Identifier: Apache-2.0
"""A video section configured before the link field keeps playing its video.

The editor used to ask for the provider and the video's ID; it now takes the link a merchant
actually has, and reads both from it. Sections already out there hold the old keys, so the
migration composes them into that link — get this wrong and the video silently vanishes from
a page that was working, which is the failure nobody reports until a customer does.

Fixture for change id 7 (`compose_video_links_from_type_and_id`).

Run with:
    ./fullfinity-server -c config.yaml test --module website -k VideoLinkMigration
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.website.migrations import compose_video_links_from_type_and_id


class TestVideoLinkMigration(TestCase):
    _seq = 0

    async def _section(self, settings, identifier="video_embed"):
        Website = get_model("Website")
        Company = get_model("Company")
        WebPage = get_model("WebPage")
        Section = get_model("WebPageLayout")

        company = await Company.filter().first()
        if not company:
            return None

        TestVideoLinkMigration._seq += 1
        n = TestVideoLinkMigration._seq
        website = await Website.create(
            name=f"Video Migration {n}", code=f"video-migration-{n}", company=company
        )
        page = await WebPage.create(name=f"V{n}", slug=f"video-migration-{n}", website=website)
        # A row stored before sections took their sample text: created with no template, then
        # pointed at it without writing its settings, so it holds exactly `settings`.
        created = await Section.create(
            page=page.id, name="Video", order=1, settings_data=settings,
        )
        await Section.update(created, template_identifier=identifier)
        return created[0]

    async def _run_and_reload(self, section):
        from fullfinity.engine.context import env_ctx

        await compose_video_links_from_type_and_id(env_ctx.get())
        return await get_model("WebPageLayout").filter(id=section.id).first()

    async def test_a_youtube_section_becomes_a_youtube_link(self):
        section = await self._section({
            "heading": "Our story", "video_type": "youtube", "video_id": "qp0HIF3SfI4",
            "video_url": "",
        })
        if not section:
            self.skipTest("no company fixture")

        after = (await self._run_and_reload(section)).settings_data

        self.assertEqual(after["video_url"], "https://www.youtube.com/watch?v=qp0HIF3SfI4")
        # The keys no schema offers and no template reads do not linger.
        self.assertNotIn("video_type", after)
        self.assertNotIn("video_id", after)
        # Everything else the merchant configured is untouched.
        self.assertEqual(after["heading"], "Our story")

    async def test_a_vimeo_section_becomes_a_vimeo_link(self):
        section = await self._section({"video_type": "vimeo", "video_id": "76979871"})
        if not section:
            self.skipTest("no company fixture")

        after = (await self._run_and_reload(section)).settings_data
        self.assertEqual(after["video_url"], "https://vimeo.com/76979871")

    async def test_a_custom_section_keeps_the_url_it_already_had(self):
        """`custom` already stored a URL in this very field — it must not be overwritten."""
        section = await self._section({
            "video_type": "custom", "video_id": "", "video_url": "https://cdn.example.com/a.mp4",
        })
        if not section:
            self.skipTest("no company fixture")

        after = (await self._run_and_reload(section)).settings_data
        self.assertEqual(after["video_url"], "https://cdn.example.com/a.mp4")

    async def test_a_half_configured_section_does_not_gain_a_link_to_nothing(self):
        """A provider chosen but no id yet composes to empty, not to a broken URL."""
        section = await self._section({"video_type": "youtube", "video_id": ""})
        if not section:
            self.skipTest("no company fixture")

        after = (await self._run_and_reload(section)).settings_data
        self.assertEqual(after["video_url"], "")

    async def test_the_modal_section_is_migrated_too(self):
        section = await self._section(
            {"video_type": "youtube", "video_id": "qp0HIF3SfI4"}, identifier="video_modal"
        )
        if not section:
            self.skipTest("no company fixture")

        after = (await self._run_and_reload(section)).settings_data
        self.assertEqual(after["video_url"], "https://www.youtube.com/watch?v=qp0HIF3SfI4")

    async def test_running_it_twice_changes_nothing_further(self):
        """The ledger runs a hook once per database, but a hook that cannot survive a second
        pass is one restore away from corrupting the data it just fixed."""
        section = await self._section({"video_type": "youtube", "video_id": "qp0HIF3SfI4"})
        if not section:
            self.skipTest("no company fixture")

        once = (await self._run_and_reload(section)).settings_data
        twice = (await self._run_and_reload(section)).settings_data
        self.assertEqual(once, twice)

    async def test_a_section_that_never_had_the_old_keys_is_left_alone(self):
        section = await self._section({"video_url": "https://youtu.be/dQw4w9WgXcQ"})
        if not section:
            self.skipTest("no company fixture")

        after = (await self._run_and_reload(section)).settings_data
        self.assertEqual(after, {"video_url": "https://youtu.be/dQw4w9WgXcQ"})
