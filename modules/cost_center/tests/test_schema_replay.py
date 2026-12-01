# SPDX-License-Identifier: Apache-2.0
"""Fixtures for the Dimensions module's data migrations (schema_changes.yaml)."""
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase

from fullfinity.modules.cost_center.migrations import drop_the_analytic_screens, drop_the_dimension_config_menus


class TestOldAnalyticScreensDropped(TestCase):
    async def test_the_old_menus_go_and_the_renamed_ones_stay(self):
        Menu = get_model("UiMenu")
        # What an un-migrated database still holds: the menu under its old identifier.
        await Menu.create(name="Cost Centers", identifier="cost_centers_menu")
        await Menu.create(name="Analytic Report", identifier="analytic_report_menu")

        await drop_the_analytic_screens(env_ctx.get())
        await drop_the_analytic_screens(env_ctx.get())   # a replay finds nothing left to do

        self.assertFalse(await Menu.filter(identifier__in=["cost_centers_menu", "analytic_report_menu"]).exists())
        self.assertTrue(await Menu.filter(identifier="dimension_report_menu").exists())


class TestDimensionConfigMenusDropped(TestCase):
    async def test_the_config_menus_go_and_the_report_stays(self):
        Menu = get_model("UiMenu")
        # What an un-migrated database still holds: the two configuration menus.
        await Menu.create(name="Dimensions", identifier="dimensions_menu")
        await Menu.create(name="Dimension Values", identifier="dimension_values_menu")

        await drop_the_dimension_config_menus(env_ctx.get())
        await drop_the_dimension_config_menus(env_ctx.get())   # a replay finds nothing left to do

        self.assertFalse(await Menu.filter(identifier__in=["dimensions_menu", "dimension_values_menu"]).exists())
        report = await Menu.filter(identifier="dimension_report_menu").prefetch_related("parent").first()
        self.assertEqual(report.parent.identifier, "invoicing_reports_menu")
