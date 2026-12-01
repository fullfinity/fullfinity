# SPDX-License-Identifier: Apache-2.0
"""CompanyConfig must read and write the company it is ASKED about.

Every method here takes an explicit `company_id`, and callers routinely pass a company the
reader has not selected in the switcher — a cron over every company, a module install hook,
a record resolving config for its own company. `elevate()` does not lift the multi-company
read filter, so before these were scoped:

  - `get_value` read nothing for that company and fell through to the global row or the
    caller's `default` — a wrong answer, silently
  - `set_value` found no existing row and INSERTED A SECOND one for the same (key, company)
  - `delete_value` matched nothing and left the row behind

`set_value` is the one that corrupts data, so it is pinned hardest here.
"""

from fullfinity.engine.base import env_ctx, get_model
from fullfinity.engine.testing import TestCase


class CompanyConfigScopeTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        Company = get_model("Company")
        cls.home = await Company.create(name="Config Scope Home")
        cls.other = await Company.create(name="Config Scope Other")

    async def test_value_round_trips_for_an_unselected_company(self):
        Config = get_model("CompanyConfig")
        env = env_ctx.get()
        original = env.active_company_ids
        try:
            env.active_company_ids = [self.other.id]
            await Config.set_value("scope_probe_key", "other-value", self.other.id)

            # Read it back from a session that has only the HOME company selected.
            env.active_company_ids = [self.home.id]
            env._company_config_cache = {}
            value = await Config.get_value("scope_probe_key", self.other.id)
        finally:
            env.active_company_ids = original
            env._company_config_cache = {}

        assert value == "other-value", (
            f"get_value returned {value!r} for an unselected company — the company row was "
            f"filtered away and it fell through to the global row/default"
        )

    async def test_set_value_updates_rather_than_duplicating(self):
        """THE data-corruption case: a second write from an unselected session."""
        Config = get_model("CompanyConfig")
        env = env_ctx.get()
        original = env.active_company_ids
        try:
            env.active_company_ids = [self.other.id]
            await Config.set_value("scope_dup_key", "first", self.other.id)

            env.active_company_ids = [self.home.id]
            env._company_config_cache = {}
            await Config.set_value("scope_dup_key", "second", self.other.id)

            env.active_company_ids = [self.other.id]
            env._company_config_cache = {}
            rows = await Config.filter(
                key="scope_dup_key", company__id__eq=self.other.id
            ).all()
            value = await Config.get_value("scope_dup_key", self.other.id)
        finally:
            env.active_company_ids = original
            env._company_config_cache = {}

        assert len(rows) == 1, (
            f"writing a config value from an unselected session duplicated the row: "
            f"{len(rows)} rows exist for (scope_dup_key, other company)"
        )
        assert value == "second", f"expected the updated value, got {value!r}"

    async def test_delete_removes_an_unselected_companys_row(self):
        Config = get_model("CompanyConfig")
        env = env_ctx.get()
        original = env.active_company_ids
        try:
            env.active_company_ids = [self.other.id]
            await Config.set_value("scope_del_key", "doomed", self.other.id)

            env.active_company_ids = [self.home.id]
            env._company_config_cache = {}
            await Config.delete_value("scope_del_key", self.other.id)

            env.active_company_ids = [self.other.id]
            env._company_config_cache = {}
            remaining = await Config.filter(
                key="scope_del_key", company__id__eq=self.other.id
            ).count()
        finally:
            env.active_company_ids = original
            env._company_config_cache = {}

        assert remaining == 0, "delete_value left an unselected company's row behind"


class PortalDisableGuardTest(TestCase):
    """Disabling the portal for one company must not uninstall it for the others.

    `use_portal` is per-company but the portal MODULE is database-wide, so the disable path
    polls every other company before uninstalling. Uninstalling drops the module's tables,
    so a wrong answer here destroys another company's portal data — and a wrong answer is
    exactly what the unscoped `CompanyConfig.get_value` produced: every other company read
    as disabled, so the first company to switch the portal off took it away from everyone.
    """

    @classmethod
    async def setUpClass(cls):
        Company = get_model("Company")
        cls.co_one = await Company.create(name="Portal Guard One")
        cls.co_two = await Company.create(name="Portal Guard Two")

    async def test_other_company_still_using_portal_is_detected(self):
        Config = get_model("Configuration")
        CompanyConfig = get_model("CompanyConfig")
        env = env_ctx.get()
        original = env.active_company_ids
        try:
            # Company two wants the portal; company one is about to switch it off.
            env.active_company_ids = [self.co_two.id]
            await CompanyConfig.set_value("use_portal", True, self.co_two.id)

            env.active_company_ids = [self.co_one.id]
            env._company_config_cache = {}
            config = await Config.new({})
            still_used = await config._other_company_uses_portal(self.co_one.id)
        finally:
            env.active_company_ids = original
            env._company_config_cache = {}

        assert still_used is True, (
            "another company still has the portal enabled, but the disable path did not "
            "see it — it would have uninstalled the module and dropped that company's data"
        )

    async def test_no_other_company_using_portal_is_detected(self):
        """The other direction: nothing should block a genuine last-company uninstall."""
        Config = get_model("Configuration")
        CompanyConfig = get_model("CompanyConfig")
        env = env_ctx.get()
        original = env.active_company_ids
        try:
            env.active_company_ids = [self.co_two.id]
            await CompanyConfig.set_value("use_portal", False, self.co_two.id)

            env.active_company_ids = [self.co_one.id]
            env._company_config_cache = {}
            config = await Config.new({})
            still_used = await config._other_company_uses_portal(self.co_one.id)
        finally:
            env.active_company_ids = original
            env._company_config_cache = {}

        assert still_used is False, (
            "no other company has the portal enabled, so the uninstall must not be blocked"
        )
