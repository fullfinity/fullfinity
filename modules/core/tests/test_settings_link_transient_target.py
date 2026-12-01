# SPDX-License-Identifier: Apache-2.0
"""A settingsLink that opens a TRANSIENT model is never hidden by the access filter.

Setup links derive their visibility from the target model's read grant, so a link only
shows when the click would succeed. A transient target (a wizard, a pairing screen) has no
grant BY DESIGN — the backend never access-checks a model that is never persisted, and
`test_transient_model_access` fails the build if one is added. Judging such a link by a
grant that must not exist dropped it for every non-elevated user, silently: the YAML was
right, the action resolved, the feature toggle was on, and the Setup panel simply did not
list it (Attendances → "Pair Terminal Device"). The menu path already exempts transient
targets (`menu_action_models`); this pins the settingsLink path to the same answer.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k settings_link_transient
"""

from fullfinity.engine.action_builder import filter_settings_links_by_access
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.routes.main import readable_models_for


def _link(action):
    return {"type": "settingsLink", "properties": {"label": action, "action": action}}


def _arch(*actions):
    return [{"type": "settingsPanel", "properties": {"title": "Setup"}, "content": [_link(a) for a in actions]}]


def _actions(arch):
    return [node["properties"]["action"] for node in arch[0]["content"]]


class SettingsLinkTransientTargetTest(TestCase):
    async def test_transient_target_survives_and_unreadable_persistent_target_is_dropped(self):
        ModelRegistry = get_model("ModelRegistry")
        WindowAction = get_model("WindowAction")

        # A transient target the role holds no grant on — the Settings form itself.
        configuration = await ModelRegistry.filter(model="Configuration").get()
        self.assertTrue(configuration.is_transient)

        # A persistent model the role cannot read, chosen against the live registry so the
        # test keeps testing the mechanism as grants move around.
        async with self.act_as_role("core_user"):
            readable = readable_models_for(self.env.user_registry.get(self.env.user_id) or {})
        candidates = await ModelRegistry.filter(is_transient=False, is_through_table=False).all()
        hidden = next((m for m in candidates if m.model not in readable), None)
        self.assertIsNotNone(hidden, "no persistent model outside core_user's reach to test with")

        await WindowAction.create(
            [
                {
                    "name": "Transient probe",
                    "identifier": "settings_link_probe_transient",
                    "model": configuration.id,
                    "modes": "Form",
                    "module": "core",
                },
                {
                    "name": "Unreadable probe",
                    "identifier": "settings_link_probe_unreadable",
                    "model": hidden.id,
                    "modes": "List",
                    "module": "core",
                },
            ]
        )

        arch = _arch("settings_link_probe_transient", "settings_link_probe_unreadable")
        async with self.act_as_role("core_user"):
            await filter_settings_links_by_access(arch)

        self.assertEqual(_actions(arch), ["settings_link_probe_transient"])
