# SPDX-License-Identifier: Apache-2.0
"""A customer chooses their own account language on My Account — or leaves it automatic.

Run: ./fullfinity-server -c config.yaml test --module portal -k test_portal_account_language
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


class _Form(dict):
    pass


class _Req:
    def __init__(self, form):
        self._form = _Form(form)
        self.query_params = {}
        self.headers = {}
        self.cookies = {}

    async def form(self):
        return self._form


class TestPortalAccountLanguage(TestCase):
    async def setUp(self):
        Language = get_model("Language")
        self.fr = await Language.filter(code="fr").include_archived().first()
        if not self.fr:
            self.skipTest("fr language record is not seeded")
        await self.fr.update(active=True)
        self.inactive = await Language.filter(active=False, code__neq="fr").include_archived().first()

    async def _controller(self):
        from fullfinity.engine import controller as controller_mod
        from fullfinity.engine.controller import compose_controllers_for_db

        installed = {m.identifier for m in await get_model("Module").filter(state="Installed").all()}
        probe = f"{env_ctx.get().db_name}__portal_language_probe"
        try:
            composed = compose_controllers_for_db(probe, installed).get("web")
        finally:
            controller_mod._db_controller_registries.pop(probe, None)
            controller_mod._db_route_registries.pop(probe, None)
        self.assertIsNotNone(composed)
        return composed()

    async def _save(self, user, form):
        controller = await self._controller()
        self.act_as(user)
        return await controller.portal_account_save(_Req(form))

    async def _user(self):
        user = await self.ensure_admin_user()
        await user.fetch_related("contact")
        return user

    async def test_choosing_and_clearing_the_account_language(self):
        user = await self._user()
        await self._save(user, {"name": user.contact.name, "language_id": str(self.fr.id)})
        self.assertEqual((await get_model("User").filter(id=user.id).first()).language_id, self.fr.id)

        await self._save(user, {"name": user.contact.name, "language_id": ""})
        self.assertIsNone(
            (await get_model("User").filter(id=user.id).first()).language_id,
            "blank means automatic: follow the browser",
        )

    async def test_an_inactive_language_is_refused(self):
        if not self.inactive:
            self.skipTest("every language is active")
        user = await self._user()
        await self._save(user, {"name": user.contact.name, "language_id": str(self.fr.id)})
        await self._save(user, {"name": user.contact.name, "language_id": str(self.inactive.id)})
        self.assertEqual((await get_model("User").filter(id=user.id).first()).language_id, self.fr.id)

    async def test_options_list_active_languages_by_their_own_name(self):
        controller = await self._controller()
        options = await controller._account_language_options()
        labels = [o["label"] for o in options]
        self.assertTrue(any(label.startswith("Français") for label in labels), labels)
