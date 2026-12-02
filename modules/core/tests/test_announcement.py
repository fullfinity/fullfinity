# SPDX-License-Identifier: Apache-2.0
"""Announcements from Fullfinity: the daily download, which ones a server keeps, and who sees one.

Run: ./fullfinity-server -c config.yaml test --module core -k test_announcement
"""
from datetime import timedelta
from unittest import mock

import httpx

from fullfinity.engine.base import get_model, utc_now
from fullfinity.engine.context import language_ctx
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.models import announcement as announcement_module
from fullfinity.modules.core.models.announcement import DEPLOY, SAAS, SELF_HOSTED, server_audience


def _entry(uid, audiences=(SAAS, DEPLOY, SELF_HOSTED), **extra):
    return {"id": uid, "message": f"Announcement {uid}", "button_label": "Read More",
            "button_url": "https://fullfinity.test/news", "audiences": list(audiences), **extra}


def _iso(moment):
    return moment.isoformat() + "Z"


class AnnouncementTest(TestCase):
    async def setUp(self):
        await super().setUp()
        self.Announcement = get_model("Announcement")
        await self.Announcement.filter().delete()
        self.user = (await get_model("User").create(name="Reader", email="reader@announce.test"))[0]
        self.other = (await get_model("User").create(name="Other", email="other@announce.test"))[0]

    async def _uids(self):
        return sorted(r.uid for r in await self.Announcement.filter().all())

    async def test_keeps_only_the_announcements_for_this_kind_of_server(self):
        await self.Announcement.replace_with([
            _entry("1"), _entry("2", audiences=[SAAS]), _entry("3", audiences=[SELF_HOSTED, DEPLOY]),
        ], SELF_HOSTED)
        self.assertEqual(await self._uids(), ["1", "3"])

    async def test_ignores_entries_it_cannot_show(self):
        await self.Announcement.replace_with([
            {"id": "1", "audiences": [SELF_HOSTED]},            # no message
            {"message": "No id", "audiences": [SELF_HOSTED]},    # no id
            {"id": "3", "message": "No audiences"},
            "not an entry",
            _entry("5"),
        ], SELF_HOSTED)
        self.assertEqual(await self._uids(), ["5"])

    async def test_replaces_the_copy_and_keeps_who_dismissed(self):
        await self.Announcement.replace_with([_entry("1"), _entry("2")], SELF_HOSTED)
        first = await self.Announcement.filter(uid="1").get()
        await self.Announcement.dismiss_for(first.id, self.user.id)

        await self.Announcement.replace_with([_entry("1", message="Edited on the hub")], SELF_HOSTED)

        self.assertEqual(await self._uids(), ["1"])
        edited = await self.Announcement.filter(uid="1").prefetch_related("dismissed_by").get()
        self.assertEqual(edited.id, first.id)
        self.assertEqual(edited.message, "Edited on the hub")
        self.assertEqual([u.id for u in edited.dismissed_by], [self.user.id])

    async def test_shown_to_picks_the_newest_running_one_the_person_has_not_closed(self):
        now = utc_now()
        await self.Announcement.replace_with([
            _entry("old", starts_at=_iso(now - timedelta(days=5))),
            _entry("new", starts_at=_iso(now - timedelta(days=1))),
            _entry("future", starts_at=_iso(now + timedelta(days=1))),
            _entry("ended", starts_at=_iso(now - timedelta(days=9)), ends_at=_iso(now - timedelta(days=2))),
        ], SELF_HOSTED)

        shown = await self.Announcement.shown_to(self.user.id)
        self.assertEqual(shown["message"], "Announcement new")
        self.assertEqual(shown["button_label"], "Read More")
        self.assertEqual(shown["button_url"], "https://fullfinity.test/news")

        await self.Announcement.dismiss_for(shown["id"], self.user.id)
        self.assertEqual((await self.Announcement.shown_to(self.user.id))["message"], "Announcement old")
        # Closing it was for that person only.
        self.assertEqual((await self.Announcement.shown_to(self.other.id))["message"], "Announcement new")

        old = await self.Announcement.filter(uid="old").get()
        await self.Announcement.dismiss_for(old.id, self.user.id)
        self.assertIsNone(await self.Announcement.shown_to(self.user.id))

    async def test_shown_in_the_readers_language(self):
        await self.Announcement.replace_with([_entry("1", translations={
            "message": {"de": "Fullfinity 1.5 ist da!"},
            "button_label": {"de": "Versionshinweise"},
        })], SELF_HOSTED)
        token = language_ctx.set("de")
        try:
            shown = await self.Announcement.shown_to(self.user.id)
        finally:
            language_ctx.reset(token)
        self.assertEqual(shown["message"], "Fullfinity 1.5 ist da!")
        self.assertEqual(shown["button_label"], "Versionshinweise")
        # The source stays in its own column.
        self.assertEqual((await self.Announcement.shown_to(self.user.id))["message"], "Announcement 1")

    async def test_server_audience(self):
        with mock.patch.object(announcement_module, "saas_mode", return_value=True):
            self.assertEqual(server_audience(), SAAS)
        with mock.patch.object(announcement_module, "saas_mode", return_value=False), \
                mock.patch.object(announcement_module, "get_config", return_value="dedicated"):
            self.assertEqual(server_audience(), DEPLOY)
        with mock.patch.object(announcement_module, "saas_mode", return_value=False), \
                mock.patch.object(announcement_module, "get_config", return_value=""):
            self.assertEqual(server_audience(), SELF_HOSTED)

    async def _sync(self, handler, live=True):
        real_client = httpx.AsyncClient
        requests = []

        def recording(request):
            requests.append(request)
            return handler(request)

        def client(**kwargs):
            return real_client(transport=httpx.MockTransport(recording), **kwargs)

        with mock.patch.object(announcement_module, "is_live", mock.AsyncMock(return_value=live)), \
                mock.patch.object(announcement_module, "server_audience", return_value=SELF_HOSTED), \
                mock.patch.object(announcement_module.httpx, "AsyncClient", side_effect=client):
            await self.Announcement.cron_sync()
        return requests

    async def test_sync_downloads_the_file_and_sends_nothing(self):
        requests = await self._sync(lambda r: httpx.Response(200, json={"announcements": [_entry("1")]}))
        self.assertEqual(await self._uids(), ["1"])
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].method, "GET")
        self.assertTrue(str(requests[0].url).endswith("/announcements.json"))
        self.assertEqual(requests[0].url.query, b"")
        self.assertEqual(requests[0].content, b"")

    async def test_sync_keeps_what_it_has_when_the_download_fails(self):
        await self.Announcement.replace_with([_entry("1")], SELF_HOSTED)

        def unreachable(request):
            raise httpx.ConnectError("offline", request=request)

        await self._sync(unreachable)
        await self._sync(lambda r: httpx.Response(503))
        await self._sync(lambda r: httpx.Response(200, text="<html>not the file</html>"))
        self.assertEqual(await self._uids(), ["1"])

    async def test_a_copy_does_not_download(self):
        requests = await self._sync(lambda r: httpx.Response(200, json={"announcements": [_entry("1")]}),
                                    live=False)
        self.assertEqual(requests, [])
        self.assertEqual(await self._uids(), [])
