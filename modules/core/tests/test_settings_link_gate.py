# SPDX-License-Identifier: Apache-2.0
"""A settings-form link must lead somewhere (`check --only menus`, rule M6).

Reference data — stages, types, plans, teams — is reached only through the `settingsLink`s on
an app's Setup panel. A link naming an action that no longer exists still renders; it fails
only when clicked, which is how a renamed action left a broken "Leave Types" link behind.

Run: ./fullfinity-server -c config.yaml test --module core -k test_settings_link_gate
"""

import os
import tempfile

import yaml

from fullfinity.engine.menu_gate import check_menus
from fullfinity.engine.testing import TestCase


def _module(root, views, models=""):
    path = os.path.join(root, "fullfinity", "modules", "linkgate_mod")
    os.makedirs(os.path.join(path, "views"))
    os.makedirs(os.path.join(path, "models"))
    with open(os.path.join(path, "manifest.yaml"), "w") as fh:
        yaml.safe_dump({"name": "Link Gate", "identifier": "linkgate_mod"}, fh)
    with open(os.path.join(path, "views", "views.yaml"), "w") as fh:
        yaml.safe_dump(views, fh)
    with open(os.path.join(path, "models", "things.py"), "w") as fh:
        fh.write(models)


def _settings_tab(action):
    return {
        "data_type": "UiView",
        "identifier": "configuration_form_view_linkgate",
        "model": "Configuration",
        "type": "Form",
        "inherited_view": "configuration_form_view",
        "arch": {"operations": [{"action": "add", "value": {
            "type": "tab", "name": "linkgate", "content": [{
                "type": "settingsPanel", "title": "Setup", "anchor": "linkgate_setup",
                "content": [{"type": "settingsLink", "properties": {"label": "Things", "action": action}}],
            }],
        }}]},
    }


class TestSettingsLinkGate(TestCase):
    def _findings(self, views, models=""):
        with tempfile.TemporaryDirectory() as root:
            _module(root, views, models)
            violations, warnings = check_menus(root, only_module="linkgate_mod")
        return [f for f in violations + warnings if "M6" in f]

    async def test_a_link_to_an_undeclared_action_is_a_finding(self):
        findings = self._findings([_settings_tab("thing_action_renamed")])
        self.assertEqual(len(findings), 1, findings)
        self.assertIn("thing_action_renamed", findings[0])

    async def test_a_link_to_a_model_nobody_may_read_is_a_finding(self):
        action = {"data_type": "WindowAction", "identifier": "thing_action", "model": "LinkGateThing"}
        models = "class LinkGateThing(Model):\n    _verbose_name = 'Thing'\n"
        findings = self._findings([action, _settings_tab("thing_action")], models)
        self.assertEqual(len(findings), 1, findings)
        self.assertIn("LinkGateThing", findings[0])

    async def test_a_link_to_a_readable_model_or_a_wizard_passes(self):
        readable = [
            {"data_type": "WindowAction", "identifier": "thing_action", "model": "LinkGateThing"},
            {"data_type": "ModelAccess", "model": "LinkGateThing", "group": "core_internal", "read_perm": True},
            _settings_tab("thing_action"),
        ]
        self.assertEqual(self._findings(readable, "class LinkGateThing(Model):\n    pass\n"), [])
        wizard = [
            {"data_type": "WindowAction", "identifier": "thing_action", "model": "LinkGateWizard"},
            _settings_tab("thing_action"),
        ]
        models = "class LinkGateWizard(Model):\n    _transient = True\n"
        self.assertEqual(self._findings(wizard, models), [])
