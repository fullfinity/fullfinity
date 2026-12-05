# SPDX-License-Identifier: Apache-2.0
"""`check --only views` refuses `pageTabs` on any form but Configuration.

`pageTabs` switches a form to the Settings page's layout, which draws only the active tab
and no `propertiesPanel`. The payment transaction form used it, and its amount, contact and
invoice were never shown, with no error anywhere.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_gate import check_page_tabs_only_on_settings


def _page_tabs():
    return {"type": "pageTabs", "content": [{"type": "tab", "title": "Info", "content": []}]}


class TestPageTabsSettingsOnlyGate(TestCase):
    async def test_page_tabs_on_a_record_form_is_refused(self):
        arch = [{"type": "propertiesPanel", "content": []}, _page_tabs()]
        findings = check_page_tabs_only_on_settings(arch, "Form", "PaymentTransaction")
        self.assertEqual(len(findings), 1)
        self.assertIn("type: tabs", findings[0])

    async def test_page_tabs_added_through_inheritance_is_refused(self):
        arch = {"operations": [{"action": "add", "position": "after", "value": _page_tabs()}]}
        self.assertEqual(len(check_page_tabs_only_on_settings(arch, "Form", "Contact")), 1)

    async def test_the_settings_form_may_use_page_tabs(self):
        self.assertEqual(check_page_tabs_only_on_settings([_page_tabs()], "Form", "Configuration"), [])

    async def test_ordinary_tabs_are_fine(self):
        arch = [{"type": "tabs", "content": [{"type": "tab", "title": "Info", "content": []}]}]
        self.assertEqual(check_page_tabs_only_on_settings(arch, "Form", "PaymentTransaction"), [])
