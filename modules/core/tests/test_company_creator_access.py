# SPDX-License-Identifier: Apache-2.0
"""Creating a company must not lock its creator out of it.

A company nobody is allowed into cannot be reached: the switcher offers a user's
`allowed_companies`, and every Company-bound picker (including `User.allowed_companies`
itself) stays hidden while the reader has only one company. So an admin who added a
second company found it nowhere in the UI and had no field with which to grant it —
the deadlock this grant, and the profile's `company_count`, exist to break.
"""

from fullfinity.engine.base import env_ctx, get_model
from fullfinity.engine.testing import TestCase


class CompanyCreatorAccessTest(TestCase):
    async def test_creator_is_allowed_into_the_company_they_created(self):
        admin = await self.ensure_admin_user()
        self.act_as(admin)

        company = await get_model("Company").create(name="Creator Grant Co")

        user = await get_model("User").filter(id=admin.id).first()
        await user.fetch_related("allowed_companies")
        allowed_ids = {c.id for c in (user.allowed_companies or [])}
        assert company.id in allowed_ids, (
            f"company {company.id} is missing from its creator's allowed companies "
            f"({sorted(allowed_ids)}) — nothing in the UI can reach it"
        )

    async def test_the_grant_adds_rather_than_replaces(self):
        """`link` — an existing company set must survive the new company being added."""
        admin = await self.ensure_admin_user()
        self.act_as(admin)

        Company = get_model("Company")
        user = await get_model("User").filter(id=admin.id).first()
        await user.fetch_related("allowed_companies")
        before = {c.id for c in (user.allowed_companies or [])}

        created = await Company.create(name="Creator Grant Co Two")

        user = await get_model("User").filter(id=admin.id).first()
        await user.fetch_related("allowed_companies")
        after = {c.id for c in (user.allowed_companies or [])}
        assert before | {created.id} <= after, (
            f"the grant replaced the creator's companies instead of extending them: "
            f"{sorted(before)} -> {sorted(after)}"
        )

    async def test_env_sees_the_new_company_without_a_relogin(self):
        """The access registry is refreshed by the write, so the running session picks it up."""
        admin = await self.ensure_admin_user()
        self.act_as(admin)

        company = await get_model("Company").create(name="Creator Grant Co Three")

        allowed_ids = {c["id"] for c in (env_ctx.get().allowed_companies or [])}
        assert company.id in allowed_ids, (
            "the cached access registry still predates the new company — the creator's "
            "open session would keep hiding it until a re-login"
        )
