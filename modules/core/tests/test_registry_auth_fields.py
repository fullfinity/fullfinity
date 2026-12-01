# SPDX-License-Identifier: Apache-2.0
"""Guard: the access registry carries the two fields authentication decides on, and a write
to either lands on the very next request.

WHY. `_authenticate_user` loaded the User record on every authenticated request purely to
read `active` and `service_account`. That cost 662us, of which only 119us was the database —
543us was the ORM materialising one record object. Both values are now snapshotted in the
access registry (0.2us to read), so the check no longer builds a record.

That is only safe if the snapshot cannot go stale, and the staleness that matters is
security-relevant: an archived login, or an account flipped to `service_account`, must be
refused on the NEXT request rather than whenever some unrelated permission change happens to
bump the version. The mechanism already exists — `_REGISTRY_FIELDS` in `core/models/user.py`
forces `refresh_permissions` when a registry-backed column is written — so these tests pin
that both fields are IN that set and that the refresh genuinely reaches the registry.

Without this test the failure is silent: the registry keeps serving the old value, the login
keeps working, and nothing raises.
"""
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.models.user import _REGISTRY_FIELDS


class TestRegistryCarriesAuthFields(TestCase):
    async def _entry(self, user_id):
        """The entry as SERVED — read from the live cache, not rebuilt.

        Rebuilding via `build_access_registry` would re-read the database every time and pass
        whether or not invalidation works, which tests the SQL and nothing else. The auth path
        reads this cache, so the test has to read the same thing.
        """
        from fullfinity.engine.env import Env

        env = env_ctx.get()
        # The CLASS-level dict, which is what the next request binds to. `env.user_registry`
        # is an instance reference captured when this Env was built, and an invalidation
        # REPLACES the class-level dict rather than mutating it — so the old handle keeps
        # serving the pre-write snapshot for the life of that Env. A request rebinds
        # (env.py:967), which is why production sees the change and this test must read the
        # same place a fresh request would.
        return Env._user_registry.get(env.db_name, {}).get(user_id)

    async def test_auth_fields_are_declared_registry_backed(self):
        """Both must be in _REGISTRY_FIELDS or writing them never invalidates the snapshot."""
        self.assertIn("active", _REGISTRY_FIELDS)
        self.assertIn(
            "service_account",
            _REGISTRY_FIELDS,
            "service_account is served from the registry to the auth path; if a write to it "
            "does not force refresh_permissions, a user flipped to a service account keeps "
            "their session until the worker restarts",
        )

    async def test_registry_snapshots_both_fields(self):
        User = get_model("User")
        user = await User.filter(email="default").include_archived().first()
        if user is None:
            self.skipTest("no 'default' user in this fixture")
        entry = await self._entry(user.id)
        self.assertIsNotNone(entry, "the user must appear in the access registry")
        self.assertIn("active", entry)
        self.assertIn("service_account", entry)

    async def test_flipping_service_account_is_visible_to_the_next_read(self):
        """The security-relevant case: the flag must not be cached past the write."""
        User = get_model("User")
        user = await User.filter(email="default").include_archived().first()
        if user is None:
            self.skipTest("no 'default' user in this fixture")

        before = (await self._entry(user.id))["service_account"]
        self.assertFalse(before, "fixture user should not start as a service account")

        await user.update(service_account=True)
        await User.flush()
        self.assertTrue(
            (await self._entry(user.id))["service_account"],
            "the registry still reports the old value after the write — a service account "
            "would keep a live session",
        )

        await user.update(service_account=False)
        await User.flush()
        self.assertFalse((await self._entry(user.id))["service_account"])

    async def test_archiving_is_visible_to_the_next_read(self):
        User = get_model("User")
        user = await User.filter(email="default").include_archived().first()
        if user is None:
            self.skipTest("no 'default' user in this fixture")
        was_active = (await self._entry(user.id))["active"]

        await user.update(active=not was_active)
        await User.flush()
        self.assertEqual((await self._entry(user.id))["active"], not was_active)

        await user.update(active=was_active)
        await User.flush()
        self.assertEqual((await self._entry(user.id))["active"], was_active)
