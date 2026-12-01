# SPDX-License-Identifier: Apache-2.0
"""A customer chooses their own time zone on My Account — or leaves it automatic.

The zone is always STORED on the user (emails and PDFs have no browser to ask). Automatic
means the stored zone follows the device they sign in from; naming a zone stops that.

Run: ./fullfinity-server -c config.yaml test --module portal -k test_portal_account_timezone
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


class _Req:
    def __init__(self, form=None, cookies=None):
        self._form = dict(form or {})
        self.query_params = {}
        self.headers = {}
        self.cookies = dict(cookies or {})

    async def form(self):
        return self._form


class TestPortalAccountTimezone(TestCase):
    async def _controller(self):
        from fullfinity.engine import controller as controller_mod
        from fullfinity.engine.controller import compose_controllers_for_db

        installed = {m.identifier for m in await get_model("Module").filter(state="Installed").all()}
        probe = f"{env_ctx.get().db_name}__portal_timezone_probe"
        try:
            composed = compose_controllers_for_db(probe, installed).get("web")
        finally:
            controller_mod._db_controller_registries.pop(probe, None)
            controller_mod._db_route_registries.pop(probe, None)
        self.assertIsNotNone(composed)
        return composed()

    async def _user(self, **vals):
        user = await self.ensure_admin_user()
        await user.update(**vals)
        await user.fetch_related("contact")
        return user

    async def _reload(self, user):
        return await get_model("User").filter(id=user.id).first()

    async def _save(self, user, timezone):
        controller = await self._controller()
        self.act_as(user)
        await controller.portal_account_save(_Req({"name": user.contact.name, "timezone": timezone}))

    async def test_choosing_a_zone_stops_the_device_overriding_it(self):
        user = await self._user(timezone="UTC", timezone_auto=True)
        await self._save(user, "Asia/Tokyo")
        user = await self._reload(user)
        self.assertEqual(user.timezone, "Asia/Tokyo")
        self.assertFalse(user.timezone_auto)

    async def test_blank_switches_back_to_automatic(self):
        user = await self._user(timezone="Asia/Tokyo", timezone_auto=False)
        await self._save(user, "")
        self.assertTrue((await self._reload(user)).timezone_auto)

    async def test_a_zone_outside_the_list_is_refused(self):
        user = await self._user(timezone="Asia/Tokyo", timezone_auto=False)
        await self._save(user, "Not/A_Zone")
        user = await self._reload(user)
        self.assertEqual(user.timezone, "Asia/Tokyo")
        self.assertFalse(user.timezone_auto)

    async def test_the_page_names_the_zone_automatic_resolved_to(self):
        """Rendered after adopting the device zone, so the page states where the person is
        NOW, not the zone from their previous visit."""
        user = await self._user(timezone="UTC", timezone_auto=True)
        controller = await self._controller()
        self.act_as(user)

        captured = {}

        async def _capture(request, block, context):
            captured.update(context)
            return ""

        controller._render_portal_page = _capture
        await controller.portal_account(_Req(cookies={"ff_tz": "Europe/Berlin"}))

        self.assertEqual(captured["current_timezone"], "Europe/Berlin")
        self.assertTrue(captured["timezone_auto"])
