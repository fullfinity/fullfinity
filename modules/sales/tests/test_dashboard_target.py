# SPDX-License-Identifier: Apache-2.0
"""The Monthly Revenue chart draws the company's own target, from Sales settings.

A target is the business's own number, so a shipped dashboard cannot carry one. Its widget
names the SETTING (`targetSetting`), and composing the dashboard turns that into the
`target` the chart draws — for the acting company, on every compose.

Run: ./fullfinity-server -c config.yaml test --module sales -k test_dashboard_target
"""

from fullfinity.engine.action_builder import apply_view_gating
from fullfinity.engine.base import ConfigurationError, get_model
from fullfinity.engine.testing import TestCase


def _dashboard(setting="sale_monthly_target"):
    return [
        {
            "type": "widget",
            "widget": "Chart",
            "properties": {"title": "Monthly Revenue", "chartType": "bar", "targetSetting": setting},
        }
    ]


class DashboardTargetTest(TestCase):
    async def _compose(self, arch):
        await apply_view_gating(arch, "DashboardPreference")
        return arch[0]["properties"]

    async def test_the_setting_becomes_the_target_line(self):
        await get_model("CompanyConfig").set_value("sale_monthly_target", 50000.0)
        props = await self._compose(_dashboard())
        self.assertEqual(props["target"], 50000.0)
        # The setting's name never reaches the browser.
        self.assertNotIn("targetSetting", props)

    async def test_a_blank_setting_draws_no_line(self):
        props = await self._compose(_dashboard())
        self.assertNotIn("target", props)
        self.assertNotIn("targetSetting", props)

    async def test_a_name_that_is_not_a_setting_raises(self):
        with self.assertRaises(ConfigurationError):
            await self._compose(_dashboard("sale_monthly_targett"))

    async def test_the_shipped_dashboard_names_the_setting(self):
        view = await get_model("UiView").filter(identifier="home_dashboard_sales").first()
        widgets = []

        def walk(node):
            if isinstance(node, dict):
                if node.get("widget") == "Chart":
                    widgets.append(node.get("properties") or {})
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(view.arch)
        targets = [props for props in widgets if props.get("targetSetting") == "sale_monthly_target"]
        self.assertEqual([props["title"] for props in targets], ["Monthly Revenue"])


class DashboardTargetSaveCheckTest(TestCase):
    """A mistyped targetSetting is refused when the view is SAVED — on install, on upgrade
    and in `check --only views` — not first discovered when someone opens the dashboard."""

    async def _save(self, setting):
        return await get_model("UiView").create(
            name="Target check",
            identifier=f"test_target_check_{setting}",
            type="Dashboard",
            model="DashboardPreference",
            arch=_dashboard(setting),
        )

    async def test_a_real_setting_saves(self):
        await self._save("sale_monthly_target")

    async def test_a_name_that_is_not_a_setting_is_refused(self):
        from fullfinity.engine.base import UserError

        with self.assertRaises(UserError):
            await self._save("sale_monthly_targett")
