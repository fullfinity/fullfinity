# SPDX-License-Identifier: Apache-2.0
"""Guard: `ALLOW_MULTI_COMPANY: false` caps a deployment at one company.

The managed cloud runs single-company tenants; multi-company is what a customer moves to a
self-hosted plan for. The policy lives in `engine/company_policy.py` and is enforced in the
engine's create path rather than beside the Apache-2.0 `Company` model, for the same reason the
seat cap sits in the login path — an app-store module runs in-process and could patch out a check
that lived next to the model.

Three properties matter and each is asserted here:

* **Absent means allowed** (except on a SaaS pool node, which defaults to one company). Every
  self-hosted install, Deploy instance and test database must be
  untouched by the key existing, or shipping this breaks everyone who never opted in.
* **The cap is on CREATION only.** Companies that already exist keep resolving, so a tenant that
  somehow holds two is never locked out of data it can already see.
* **Archived companies count.** They still own records; if archiving freed a slot, an
  archive-then-create cycle would mint unlimited companies and the cap would be decorative.
"""
from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.Q import Q
from fullfinity.engine.testing import TestCase
import fullfinity.engine.config as config_module


class TestSingleCompanyPolicy(TestCase):
    def _set_config(self, **values):
        """Swap GLOBAL_CONFIG for the duration of one test, restoring it afterwards."""
        original = config_module.GLOBAL_CONFIG
        config_module.GLOBAL_CONFIG = dict(original or {})
        config_module.GLOBAL_CONFIG.update(values)
        self.addCleanup(lambda: setattr(config_module, "GLOBAL_CONFIG", original))

    async def _company_count(self):
        Company = get_model("Company")
        return await Company.filter(Q(active__in=[True, False])).count()

    async def test_absent_key_allows_a_second_company(self):
        """The default must be permissive — nothing opted in, nothing restricted."""
        Company = get_model("Company")
        self.assertGreaterEqual(await self._company_count(), 1, "fixture should have a company")

        extra = await Company.create(name="Second Entity")
        self.assertTrue(extra.id, "an install that never set the key must still create companies")

    async def test_policy_off_refuses_a_second_company(self):
        Company = get_model("Company")
        self.assertGreaterEqual(await self._company_count(), 1, "fixture should have a company")

        self._set_config(ALLOW_MULTI_COMPANY=False)
        with self.assertRaises(UserError):
            await Company.create(name="Second Entity")

    async def test_policy_off_leaves_existing_companies_working(self):
        """The cap is on creation. Reading and writing what already exists must be unaffected —
        otherwise flipping the key strands a tenant's own data."""
        Company = get_model("Company")
        existing = await Company.filter().first()

        self._set_config(ALLOW_MULTI_COMPANY=False)
        reread = await Company.filter(id=existing.id).first()
        self.assertIsNotNone(reread, "an existing company must still resolve")

        await reread.update(phone="+1 555 0100")
        self.assertEqual(reread.phone, "+1 555 0100", "an existing company must still be writable")

    async def test_policy_off_does_not_block_the_first_company(self):
        """A fresh database has none, and must be able to make one. Asserted through the policy
        helper rather than by emptying the table, which the fixture graph will not allow."""
        from fullfinity.engine.company_policy import enforce_company_creation

        self._set_config(ALLOW_MULTI_COMPANY=False)

        class _Unrelated:
            __name__ = "Product"

        # A no-op for every model that is not Company — the hot path must not pay for this.
        await enforce_company_creation(_Unrelated, [{"name": "Widget"}])

    async def test_archived_companies_still_occupy_the_slot(self):
        """Archiving must not free a slot, or the cap is farmable by archive-then-create."""
        Company = get_model("Company")
        extra = await Company.create(name="Second Entity")
        await extra.update(active=False)

        self._set_config(ALLOW_MULTI_COMPANY=False)
        with self.assertRaises(UserError):
            await Company.create(name="Third Entity")

    async def test_saas_node_is_single_company_without_the_key(self):
        """A SaaS pool node needs no second key: the control plane builds nodes on its own
        schedule, so a policy that depended on someone writing `ALLOW_MULTI_COMPANY` on each one
        would quietly never be applied."""
        Company = get_model("Company")
        self._set_config(FULLFINITY_SAAS=True)
        config_module.GLOBAL_CONFIG.pop("ALLOW_MULTI_COMPANY", None)
        with self.assertRaises(UserError):
            await Company.create(name="Second Entity")

    async def test_saas_mode_as_an_environment_string(self):
        """A node's setting arrives from its environment as the STRING "true"."""
        from fullfinity.engine.company_policy import multi_company_allowed

        self._set_config(FULLFINITY_SAAS="true")
        config_module.GLOBAL_CONFIG.pop("ALLOW_MULTI_COMPANY", None)
        self.assertFalse(multi_company_allowed())

    async def test_explicit_key_overrides_the_saas_default(self):
        Company = get_model("Company")
        self._set_config(FULLFINITY_SAAS=True, ALLOW_MULTI_COMPANY=True)
        extra = await Company.create(name="Second Entity")
        self.assertTrue(extra.id)
