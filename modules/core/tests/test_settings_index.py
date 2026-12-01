# SPDX-License-Identifier: Apache-2.0
"""The Setup screen's links, flattened for the command palette.

Config models are `settingsLink`s on the Configuration form, not menus — so unless they
are indexed separately, searching the command palette for "Warehouses" or "Languages"
finds nothing even though the Setup screen lists them.

The index must gate exactly as the rendered form does: a link behind a feature toggle
that is off is not findable.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k settings_index
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.settings_index import build_settings_index
from fullfinity.engine.testing import TestCase


async def _set_param(name, value):
    Params = get_model("Params")
    existing = await Params.filter(name=name).first()
    if existing:
        await existing.update(value=str(value))
    else:
        await Params.create(name=name, value=str(value))


class SettingsIndexTest(TestCase):
    async def test_settings_index_lists_setup_links(self):
        entries = await build_settings_index()
        by_action = {entry["action"]: entry for entry in entries}

        # A link from the base General tab's Setup panel.
        self.assertIn("language_action", by_action)
        languages = by_action["language_action"]
        self.assertEqual(languages["label"], "Languages")
        self.assertEqual(languages["panel"], "Setup")
        self.assertTrue(languages["tab"])
        # Every entry carries the Configuration action that opens its tab, so the client
        # can attribute the link to the owning app and open it under that app's menu.
        self.assertTrue(languages["settings_action"])

    async def test_settings_index_honors_feature_toggle(self):
        """A link gated on a setting is indexed only while that setting is on."""
        UiView = get_model("UiView")
        base = await UiView.filter(identifier="configuration_form_view").first()
        await UiView.create(
            name="settings_index_probe_view",
            identifier="settings_index_probe_view",
            model="Configuration",
            module="core",
            type="Form",
            inherited_view=base.id,
            arch={
                "operations": [
                    {
                        "action": "add",
                        "target": {"anchor": "general_setup"},
                        "position": "inside",
                        "value": {
                            "type": "settingsLink",
                            "properties": {
                                "label": "Gated Probe",
                                "description": "Only reachable while signup is allowed",
                                "action": "language_action",
                                "visible": "Q(allow_signup=True)",
                            },
                        },
                    }
                ]
            },
        )

        def labels(entries):
            return {entry["label"] for entry in entries}

        await _set_param("allow_signup", False)
        off = labels(await build_settings_index())

        await _set_param("allow_signup", True)
        on = labels(await build_settings_index())

        self.assertNotIn("Gated Probe", off)
        self.assertIn("Gated Probe", on)
