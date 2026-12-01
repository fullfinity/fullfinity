# SPDX-License-Identifier: Apache-2.0
"""Guard: a wizard footer declares ACTION buttons only — never its own Close/Cancel.

`WizardFooter` always prepends a Cancel button that dismisses the modal. So a footer that
also declares "Close" (or a second "Cancel") ships a wizard with two buttons that do the
same thing, side by side, and the user has to guess which one is real. Nothing catches
that: the extra button composes fine, renders fine, and looks deliberate.

It shipped twice in one file. The Send Payment Link wizard showed Cancel *and* Close; the
QR Payment wizard's Close was worse still — bound to an `action_close` its model never
defined, so pressing it raised instead of closing.

Source-scanned rather than registry-scanned so it covers every module on disk, not just
the ones installed in this run.
"""

import pathlib

import yaml

from fullfinity.engine.testing import TestCase

SCAN_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")

# The auto-generated buttons a footer must not restate. Multi-step navigation is exempt:
# declaring Back/Next explicitly is the documented way to take over navigation, and the
# footer detects that by `action` and stands its own pair down.
RESERVED_LABELS = {"close", "cancel", "dismiss"}


def _footers(node):
    """Every `type: footer` node anywhere in a view arch (base or inherited operations)."""
    if isinstance(node, dict):
        if node.get("type") == "footer":
            yield node
        for value in node.values():
            yield from _footers(value)
    elif isinstance(node, list):
        for value in node:
            yield from _footers(value)


class TestWizardFooterButtons(TestCase):
    async def test_no_wizard_declares_its_own_close_button(self):
        offenders = []

        for root in SCAN_ROOTS:
            root_path = pathlib.Path(root)
            if not root_path.is_dir():
                continue
            for path in sorted(root_path.rglob("*.yaml")):
                try:
                    records = yaml.safe_load(path.read_text())
                except Exception:
                    continue  # not a data file we can read — other gates cover parse errors
                if not isinstance(records, list):
                    continue
                for record in records:
                    if not isinstance(record, dict) or record.get("data_type") != "UiView":
                        continue
                    if record.get("type") != "Wizard":
                        continue
                    for footer in _footers(record.get("arch")):
                        for button in footer.get("buttons") or []:
                            if not isinstance(button, dict):
                                continue
                            if button.get("action") in ("back", "next"):
                                continue  # taking over multi-step navigation, not a dupe
                            label = str(button.get("label") or "").strip().lower()
                            if label in RESERVED_LABELS:
                                offenders.append(
                                    f"{path}:{record.get('identifier')} declares a "
                                    f"'{button.get('label')}' footer button"
                                )

        self.assertEqual(
            offenders,
            [],
            "Wizard footers must declare action buttons only — Cancel is auto-generated:\n  - "
            + "\n  - ".join(offenders),
        )
