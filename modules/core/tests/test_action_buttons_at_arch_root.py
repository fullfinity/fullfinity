# SPDX-License-Identifier: Apache-2.0
"""Guard: every ``actionButton`` must sit at the arch ROOT of its view.

A view's action bar is built by filtering the arch's TOP-LEVEL nodes for
``type: actionButton``. Nothing descends. So a button placed deeper is never rendered
anywhere: the form body explicitly skips ``actionButton`` (it expects the header to own
it), and List/Kanban/Calendar/PortalDetail never look inside their content for one.

Nothing else catches this. The YAML is valid, the inheritance target resolves cleanly,
composition succeeds, and the button simply is not on screen — so the failure surfaces only
when a human notices something missing. It shipped that way sixteen times across eight
modules, most consequentially as the Connect buttons that start the Gmail and Microsoft 365
OAuth flows, leaving those with no entry point at all, and as the whole Submit/Approve/Reject
bar on timesheet approval.

The usual cause is an inheritance op targeting a *field* (``after: {field: oauth_email}``),
which lands the button inside whatever column that field happens to sit in. Contribute one at
the root instead — target a root-level anchor, or ``{root: true}`` when the base view has
none (see docs/src/content/docs/views/inheritance.md).

FieldDeck is exempt: it renders its own nodes recursively, so a button nested inside a step
or worksheet is genuinely rendered there.

One rule, three enforcement points, all calling
``view_inheritance_validation.check_action_buttons_at_root``: ``check --only views`` composes
the whole inheritance forest at build time, ``UiView`` raises on a view saved at runtime (the
path a third-party module that never runs the build gate takes), and this test pins the rule
so removing it fails CI. Runs the real gate over the real tree, so it covers modules,
enterprise and custom whether installed or not.
"""

import os

import fullfinity
from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_inheritance_validation import check_action_buttons_at_root

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


class TestActionButtonsAtArchRoot(TestCase):
    def test_nested_action_button_is_rejected(self):
        """A button inside a column is reported — the shape that shipped dead 16 times."""
        arch = [
            {"type": "actionButton", "anchor": "at_root", "properties": {"method": "ok"}},
            {
                "type": "row",
                "content": [
                    {
                        "type": "column",
                        "span": 6,
                        "content": [
                            {"type": "field", "name": "oauth_email"},
                            {
                                "type": "actionButton",
                                "anchor": "connect_gmail",
                                "properties": {"method": "connect_gmail"},
                            },
                        ],
                    }
                ],
            },
        ]
        violations = check_action_buttons_at_root(arch, "Form")
        self.assertEqual(len(violations), 1, violations)
        self.assertIn("connect_gmail", violations[0])
        # The root-level sibling is not flagged.
        self.assertNotIn("at_root", violations[0])

    def test_root_level_buttons_pass(self):
        arch = [
            {"type": "actionButton", "anchor": "a", "properties": {"method": "a"}},
            {"type": "actionButton", "anchor": "b", "properties": {"method": "b"}},
            {"type": "row", "content": [{"type": "field", "name": "x"}]},
        ]
        self.assertEqual(check_action_buttons_at_root(arch, "Form"), [])

    def test_fielddeck_may_nest_buttons(self):
        """FieldDeck renders nodes recursively, so nesting is correct there."""
        arch = [{"type": "step", "content": [{"type": "actionButton", "anchor": "complete"}]}]
        self.assertEqual(check_action_buttons_at_root(arch, "FieldDeck"), [])
        # ...and the same arch under any other view type is a violation.
        self.assertTrue(check_action_buttons_at_root(arch, "Form"))

    async def test_every_shipped_view_places_its_buttons_at_the_root(self):
        """The real gate over the real tree — modules, enterprise and custom, composed."""
        from fullfinity.engine.view_gate import check_all_views, gate_field_registry

        offenders = [v for v in check_all_views(REPO_ROOT, field_registry=await gate_field_registry()) if "not at the arch root" in v]
        self.assertEqual(
            offenders,
            [],
            "action buttons that render nowhere:\n" + "\n".join(offenders),
        )
