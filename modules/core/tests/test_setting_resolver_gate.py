# SPDX-License-Identifier: Apache-2.0
"""The settings-resolver gate — a picker that promises to resolve must say to what.

A relational setting is an override, so blank is normal. A callable `default=` is what makes
that legible: the engine reads it as a resolver, `get_config` evaluates it, and the picker's
placeholder shows the record it lands on. A placeholder that SAYS it resolves on a field with
no resolver renders the sentence and nothing else — and every consumption site then
hand-writes its own fallback, which is the drift this gate exists to stop.
"""

import os

from fullfinity.engine.testing import TestCase
from fullfinity.engine.gate_scope import MODULE_ROOTS
from fullfinity.engine.setting_resolver_gate import check_setting_resolvers

REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)


class TestSettingResolverGate(TestCase):
    async def test_the_tree_is_clean(self):
        findings = check_setting_resolvers(REPO_ROOT)
        self.assertEqual(
            findings, [],
            "a settings picker promises a resolution its field cannot deliver:\n  "
            + "\n  ".join(findings),
        )

    async def test_it_scans_custom_too(self):
        """`custom/` is a real module root — 19 modules ship from it — and is the one that
        kept being left out of gates that then reported OK having read nothing. Assert the
        scope by the constant, so adding a root reaches this gate for free.
        """
        self.assertIn("custom", MODULE_ROOTS)
        self.assertIn("fullfinity/enterprise", MODULE_ROOTS)

    async def test_it_catches_the_promise(self):
        """The gate has to FAIL on the shape it exists for, or a green run means nothing.

        Builds the offending pair in a scratch module root: a relational setting with no
        `default=`, and a settings row whose placeholder promises it resolves.
        """
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            module = os.path.join(tmp, "fullfinity", "modules", "probe")
            os.makedirs(os.path.join(module, "models"))
            os.makedirs(os.path.join(module, "views"))
            with open(os.path.join(module, "models", "configuration_probe.py"), "w") as fh:
                fh.write(
                    "from fullfinity.engine.base import *\n\n\n"
                    "class ConfigurationProbe(Model):\n"
                    '    __inherit__ = "Configuration"\n\n'
                    "    probe_setting = ManyToOne(\n"
                    '        "Account", related_name="probe", on_delete="SET NULL",\n'
                    '        description="Probe", company_scoped=True,\n'
                    "    )\n"
                )
            with open(os.path.join(module, "views", "configuration_inherit.yaml"), "w") as fh:
                fh.write(
                    "- data_type: UiView\n"
                    "  model: Configuration\n"
                    "  arch:\n"
                    "  - type: field\n"
                    "    name: probe_setting\n"
                    "    properties:\n"
                    "      placeholder: Resolves automatically — the first account\n"
                )

            findings = check_setting_resolvers(tmp)
            self.assertTrue(findings, "the gate passed a setting that promises a resolution it has no resolver for")
            self.assertIn("probe_setting", findings[0])

            # ...and stays quiet once the setting declares one.
            with open(os.path.join(module, "models", "configuration_probe.py"), "a") as fh:
                pass
            path = os.path.join(module, "models", "configuration_probe.py")
            src = open(path).read().replace(
                '        description="Probe", company_scoped=True,\n',
                '        description="Probe", company_scoped=True,\n'
                "        default=lambda self: self._resolve_probe(),\n",
            )
            open(path, "w").write(src)
            self.assertEqual(
                check_setting_resolvers(tmp), [],
                "the gate still complains once the field declares a resolver",
            )

    async def test_it_leaves_an_honest_placeholder_alone(self):
        """A setting whose blank means "none", or whose fallback is context-dependent, has no
        record to show and correctly claims none. The gate must not push those into inventing
        a resolver."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            module = os.path.join(tmp, "fullfinity", "modules", "probe")
            os.makedirs(os.path.join(module, "models"))
            os.makedirs(os.path.join(module, "views"))
            with open(os.path.join(module, "models", "configuration_probe.py"), "w") as fh:
                fh.write(
                    "from fullfinity.engine.base import *\n\n\n"
                    "class ConfigurationProbe(Model):\n"
                    '    __inherit__ = "Configuration"\n\n'
                    "    probe_setting = ManyToOne(\n"
                    '        "Account", related_name="probe", on_delete="SET NULL",\n'
                    '        description="Probe", company_scoped=True,\n'
                    "    )\n"
                )
            with open(os.path.join(module, "views", "configuration_inherit.yaml"), "w") as fh:
                fh.write(
                    "- data_type: UiView\n"
                    "  model: Configuration\n"
                    "  arch:\n"
                    "  - type: field\n"
                    "    name: probe_setting\n"
                    "    properties:\n"
                    "      placeholder: Leave blank for no default account\n"
                )
            self.assertEqual(check_setting_resolvers(tmp), [])
