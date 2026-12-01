# SPDX-License-Identifier: Apache-2.0
"""The backfill behind ledger entry 33 — every account ends up answering "User Type".

The refusal itself is pinned in `test_api_keys.py::MandatoryUserTypeTest`; this covers the
pass that repairs the rows written before the requirement existed. A typeless account is
staged the only way one can still come about — by removing the membership row directly,
which is what those databases actually contain.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.context import get_model, env_ctx
from fullfinity.engine.models import elevate

from fullfinity.modules.core.migrations import assign_missing_user_type


class UserTypeBackfillTest(TestCase):
    async def _strip_type(self, user):
        """Remove every User Type membership row, leaving the account as a pre-requirement
        database holds it."""
        Group = get_model("Group")
        FkUserGroup = get_model("FkUserGroup")
        with elevate():
            required = await Group.filter(category_required=True).all()
            links = await FkUserGroup.filter(
                user__id=user.id, group__id__in=[g.id for g in required]
            ).all()
            for link in links:
                await link.delete()

    async def _types_of(self, user):
        with elevate():
            fresh = await get_model("User").filter(id=user.id).include_archived().first()
            await fresh.fetch_related("groups")
            return {g.identifier for g in (fresh.groups or [])}

    async def test_a_typeless_account_is_given_internal(self):
        User = get_model("User")
        with elevate():
            user = (await User.create(
                name="Legacy Typeless",
                email="legacy.typeless@example.test",
                state="Activated",
            ))[0]
        await self._strip_type(user)
        assert "core_internal" not in await self._types_of(user), "fixture must start typeless"

        with elevate():
            await assign_missing_user_type(env_ctx.get())

        assert "core_internal" in await self._types_of(user)

    async def test_an_existing_type_is_never_changed(self):
        """Nobody is moved between types — a portal customer stays a portal customer."""
        User = get_model("User")
        Group = get_model("Group")
        with elevate():
            portal = await Group.filter(identifier="core_portal").first()
            customer = (await User.create(
                name="Legacy Customer",
                email="legacy.customer@customer.test",
                state="Activated",
                groups=[["link", [portal.id]]],
            ))[0]
            await assign_missing_user_type(env_ctx.get())

        assert await self._types_of(customer) == {"core_portal"}

    async def test_running_it_twice_changes_nothing(self):
        """The ledger replays per database, and a hook that double-links would leave a user
        holding the same group twice."""
        User = get_model("User")
        FkUserGroup = get_model("FkUserGroup")
        with elevate():
            user = (await User.create(
                name="Twice Repaired",
                email="twice.repaired@example.test",
                state="Activated",
            ))[0]
        await self._strip_type(user)

        with elevate():
            await assign_missing_user_type(env_ctx.get())
            await assign_missing_user_type(env_ctx.get())
            links = await FkUserGroup.filter(user__id=user.id).all()

        internal_links = [l for l in links if l.group_id]
        assert len(await self._types_of(user) & {"core_internal"}) == 1
        assert len(internal_links) == len({l.group_id for l in internal_links}), (
            "a second run must not link the same group again"
        )
