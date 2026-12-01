# SPDX-License-Identifier: Apache-2.0
"""The builder preview shows a page with an unsaved new section in place.

Adding a section and changing its settings reloads the preview with the section still in
the draft (`_newSections`). The saved sections came back as a recordset, and appending the
draft section to it raised — "Read 'append' on a WebPageLayout set holding N records" — so
the preview showed a server error instead of the page, unless a deletion happened to be
pending in the same draft.
"""

from fullfinity.engine.testing import TestCase

from fullfinity.modules.website.tests.test_unbuilt_homepage_is_not_an_error import _Controller


class TestPreviewDraftSections(TestCase, _Controller):

    async def _entries(self, page, draft):
        controller = self._controller()
        controller._draft_settings = draft
        return await controller._get_layout_entries(page)

    async def test_a_new_section_is_shown_among_several_saved_ones(self):
        page = await self._page("Draft Preview", "draft-preview")
        first = await self._section(page)
        second = await self._section(page)
        await second.update(order=3)
        entries = await self._entries(page, {"_newSections": [
            {"id": -1, "name": "New", "template_identifier": "x", "settings_data": {}, "order": 2},
        ]})
        self.assertEqual([e.id for e in entries], [first.id, -1, second.id])

    async def test_a_new_section_is_shown_on_a_page_with_one_or_none(self):
        page = await self._page("Draft Preview One", "draft-preview-one")
        draft = {"_newSections": [
            {"id": -1, "name": "New", "template_identifier": "x", "settings_data": {}, "order": 5},
        ]}
        self.assertEqual([e.id for e in await self._entries(page, draft)], [-1])
        saved = await self._section(page)
        self.assertEqual([e.id for e in await self._entries(page, draft)], [saved.id, -1])

    async def test_a_section_pending_deletion_is_left_out(self):
        page = await self._page("Draft Preview Del", "draft-preview-del")
        kept = await self._section(page)
        gone = await self._section(page)
        entries = await self._entries(page, {"_deletedSections": [gone.id]})
        self.assertEqual([e.id for e in entries], [kept.id])
