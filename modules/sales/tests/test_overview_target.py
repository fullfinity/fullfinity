# SPDX-License-Identifier: Apache-2.0
"""The Sales Overview's Revenue Trend draws the company's Monthly Sales Target.

The same setting the Home dashboard reads. It is the COMPANY's target, so it is withdrawn
when the overview is filtered to one salesperson.

Run: ./fullfinity-server -c config.yaml test --module sales -k test_overview_target
"""

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


class OverviewTargetTest(TestCase):
    async def _metrics(self, user_id=None):
        env = env_ctx.get()
        return await get_model("SalesOverview")._compute(env, user_id=user_id, company_ids={env.company_id})

    async def test_the_setting_is_the_line(self):
        self.assertIsNone((await self._metrics())["monthly_target"])
        await get_model("CompanyConfig").set_value("sale_monthly_target", 40000.0)
        self.assertEqual((await self._metrics())["monthly_target"], 40000.0)

    async def test_one_salespersons_view_draws_no_company_target(self):
        await get_model("CompanyConfig").set_value("sale_monthly_target", 40000.0)
        salesperson = await get_model("User").filter().first()
        self.assertIsNone((await self._metrics(user_id=salesperson.id))["monthly_target"])

    async def test_a_target_field_that_is_not_a_number_is_refused(self):
        with self.assertRaises(UserError):
            await get_model("UiView").create(
                name="Bad target",
                identifier="test_bad_target_field",
                type="Form",
                model="SalesOverview",
                arch=[{"type": "field", "name": "revenue_trend",
                       "properties": {"widget": "AreaChart", "dataKey": "month", "targetField": "user"}}],
            )

    async def test_a_target_field_left_out_of_the_view_is_refused(self):
        # The chart reads the form's values, which hold only the fields laid out in the view.
        with self.assertRaises(UserError):
            await get_model("UiView").create(
                name="Target not in view",
                identifier="test_target_not_in_view",
                type="Form",
                model="SalesOverview",
                arch=[{"type": "field", "name": "revenue_trend",
                       "properties": {"widget": "AreaChart", "dataKey": "month",
                                      "targetField": "monthly_target"}}],
            )
