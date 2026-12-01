# SPDX-License-Identifier: Apache-2.0
"""`visible_setting` config resolution — the values behind view/menu gating.

A `visible_setting: Q(<key>=...)` gate is resolved by `fetch_config_values`, which must
read each key from the store it was written to:
- a **company_scoped** setting (e.g. `use_portal`) lives in CompanyConfig, per
  company, and must resolve for the ACTING company;
- a **global** setting lives in Params.

Before the fix, `fetch_config_values` read only Params, so a company_scoped gate always
resolved to None and the gated element was hidden no matter the setting.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k visible_setting
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.models import as_company
from fullfinity.engine.action_builder import fetch_config_values


class VisibleSettingConfigTest(TestCase):
    async def test_visgate_company_scoped_resolves(self):
        Company = get_model("Company")
        CompanyConfig = get_model("CompanyConfig")
        company = (await Company.create(name="VS Co"))[0]

        # Unset → falsy (the gate hides).
        with as_company(company.id):
            before = await fetch_config_values({"use_portal"})
        self.assertFalse(before.get("use_portal"))

        await CompanyConfig.set_value("use_portal", True, company.id)

        # Set for this company → the gate now sees True and can show the element.
        with as_company(company.id):
            after = await fetch_config_values({"use_portal"})
        self.assertEqual(after.get("use_portal"), True)

    async def test_visgate_company_isolation(self):
        Company = get_model("Company")
        CompanyConfig = get_model("CompanyConfig")
        a = (await Company.create(name="VS Co A"))[0]
        b = (await Company.create(name="VS Co B"))[0]
        await CompanyConfig.set_value("use_portal", True, a.id)

        with as_company(a.id):
            self.assertEqual((await fetch_config_values({"use_portal"}))["use_portal"], True)
        with as_company(b.id):
            self.assertFalse((await fetch_config_values({"use_portal"})).get("use_portal"))

    async def test_visgate_params_fallback(self):
        # A key that is not a Configuration field resolves against global Params (None here).
        values = await fetch_config_values({"a_key_that_is_not_a_setting_xyz"})
        self.assertIsNone(values.get("a_key_that_is_not_a_setting_xyz"))
