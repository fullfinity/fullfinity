# SPDX-License-Identifier: Apache-2.0
"""Changing a setting's shared value reaches every company that falls back to it.

A company-scoped setting is read through a per-request cache keyed by (setting, company). A
company with no value of its own reads the shared value — the one stored with no company — and
that answer is cached under the company's key. Writing the shared value used to drop only the
shared key, so a company that had already read it kept the old value for the rest of the
request: a settings save whose own follow-up work read the setting per company did that work
against the old value.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

KEY = "eval_probe_shared_setting"


class TestSharedSettingCache(TestCase):
    async def setUp(self):
        self.CompanyConfig = get_model("CompanyConfig")
        self.company = await get_model("Company").filter().first()

    async def test_writing_the_shared_value_reaches_a_company_that_read_it(self):
        await self.CompanyConfig.set_value(KEY, 1)
        self.assertEqual(await self.CompanyConfig.get_value(KEY, self.company.id), 1)
        await self.CompanyConfig.set_value(KEY, 2)
        self.assertEqual(await self.CompanyConfig.get_value(KEY, self.company.id), 2)

    async def test_clearing_the_shared_value_reaches_a_company_that_read_it(self):
        await self.CompanyConfig.set_value(KEY, 1)
        self.assertEqual(await self.CompanyConfig.get_value(KEY, self.company.id), 1)
        await self.CompanyConfig.delete_value(KEY)
        self.assertIsNone(await self.CompanyConfig.get_value(KEY, self.company.id))

    async def test_a_company_value_still_wins_over_a_new_shared_value(self):
        await self.CompanyConfig.set_value(KEY, 5, company_id=self.company.id)
        self.assertEqual(await self.CompanyConfig.get_value(KEY, self.company.id), 5)
        await self.CompanyConfig.set_value(KEY, 9)
        self.assertEqual(await self.CompanyConfig.get_value(KEY, self.company.id), 5)
        self.assertEqual(await self.CompanyConfig.get_value(KEY), 9)
