# SPDX-License-Identifier: Apache-2.0
"""`as_company(X)` sets what you CREATE under, not only what you can see.

The split between the two is what this verb exists to close. `company_scope`, its
predecessor, narrowed visibility while new records still took the user's default company —
so a job that said "act as this subsidiary" read the subsidiary's data and wrote records
belonging to whoever was logged in.

The identity half is easy to break without noticing, because reads keep working: this was
committed once with `get_user_company` still going straight to `user.default_company`,
ignoring the acting company entirely. Reads were scoped, writes were not, and nothing
failed.
"""

from fullfinity.engine.base import as_company, env_ctx, get_model, get_user_company
from fullfinity.engine.testing import TestCase


class ActingCompanyTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        Company = get_model("Company")
        cls.other = await Company.create(name="Acting Other Co")

    async def test_new_records_belong_to_the_acting_company(self):
        env = env_ctx.get()
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        await admin.fetch_related("default_company")
        user_default = admin.default_company.id if admin.default_company else None
        assert user_default != self.other.id, "fixture: the acting company must differ"

        with as_company(self.other.id):
            resolved = await get_user_company(env)

        assert resolved is not None and resolved.id == self.other.id, (
            f"a record created inside as_company({self.other.id}) must belong to that "
            f"company, not the user's default ({user_default}) — reads being scoped is "
            f"only half of it"
        )

    async def test_acting_company_is_restored(self):
        env = env_ctx.get()
        admin = await self.ensure_admin_user()
        self.act_as(admin)

        before = env.company_id
        with as_company(self.other.id):
            inside = env.company_id
        after = env.company_id

        assert inside == self.other.id, "inside the block the acting company is X"
        assert after == before, "and the previous acting company is restored on exit"

    async def test_widening_the_selection_does_not_change_what_you_write(self):
        """Visibility and identity are separable in one direction only.

        Widening the selection inside the block lets you SEE more — "act as B while
        consulting group data" is a real thing to want — but what you create still belongs
        to the company you said you were acting as.
        """
        env = env_ctx.get()
        Company = get_model("Company")
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        extra = await Company.create(name="Acting Extra Co")

        original = env.active_company_ids
        try:
            with as_company(self.other.id):
                env.active_company_ids = [self.other.id, extra.id]
                acting = env.company_id
        finally:
            env.active_company_ids = original

        assert acting == self.other.id, (
            "widening the visible set must not change the company being acted for"
        )
