# SPDX-License-Identifier: Apache-2.0
"""Guard: a data view's arch is chrome plus EXACTLY ONE container node.

List/Kanban/Calendar/Gantt/Pivot/Map/OrgChart/FieldDeck/TimeGrid/TimelineHeatmap all hang
everything off one node — the fields/columns they draw and the config they read (``cols``,
``color_field``, ``stats``, ``data_method``, ``nonworking_method``, the drag fields, the
QuickCreate). Buttons are that node's SIBLINGS, because the action bar is collected from the
arch's top-level nodes (see test_action_buttons_at_arch_root).

Because the container has always been written first, ~40 read sites in the client took it as
``arch[0]``. That guess is wrong the moment a module contributes a root-level button with
``position: first``, which is the only form that contribution takes anywhere in the tree:

  * the Meetings calendar, with the Google or Outlook Sync button, read the BUTTON as its
    container and took the whole page down on ``.content.find``;
  * the Apps kanban (``module_kanban_view``) has four buttons ahead of its container, so
    every container config key silently reads back empty.

So the client now resolves the container as "the one top-level node that isn't chrome"
(``app/src/utils/viewArchRoot.js``). That resolution is only correct because this rule
guarantees there IS exactly one: two would make the choice arbitrary, zero would make it
null, and both fail silently on screen rather than raising anywhere.

Form/Wizard/PortalDetail/Search/Dashboard are exempt — their arch genuinely is a flat list of
many top-level nodes dispatched by type. Chart is exempt too: it carries no container at all
(every chart view ships an empty arch and takes its configuration from the action).

One rule, three enforcement points, all calling
``view_inheritance_validation.check_single_arch_container``: ``check --only views`` runs it on
each view's own arch AND on the composed inheritance forest, ``UiView`` raises on a view saved
at runtime (the path a third-party module or a Builder edit takes, neither of which runs the
build gate), and this test pins the rule so removing it fails CI. The last case runs the real
gate over the real tree, so it covers modules, enterprise and custom whether installed or not.
"""

import os

import fullfinity
from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_inheritance_validation import check_single_arch_container

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))

CONTAINER = {"content": [{"type": "field", "name": "name"}]}
SYNC_BUTTON = {"type": "actionButton", "anchor": "sync_google_calendar",
               "properties": {"method": "sync_google_calendar"}}


class TestSingleArchContainer(TestCase):
    def test_chrome_before_the_container_passes(self):
        """The shape that crashed the Meetings calendar is LEGAL — it is the client that
        had to stop counting. A contributed button may land anywhere at the root."""
        self.assertEqual(check_single_arch_container([SYNC_BUTTON, CONTAINER], "Calendar"), [])
        self.assertEqual(check_single_arch_container([CONTAINER, SYNC_BUTTON], "Calendar"), [])
        # The Apps kanban: one actionButton and three inlineButtons ahead of the container.
        inline = {"type": "inlineButton", "anchor": "module_install"}
        self.assertEqual(
            check_single_arch_container([SYNC_BUTTON, inline, inline, inline, CONTAINER], "Kanban"),
            [],
        )

    def test_two_containers_are_rejected(self):
        """Ambiguous: the renderer would draw whichever sorted first."""
        violations = check_single_arch_container([CONTAINER, dict(CONTAINER)], "List")
        self.assertEqual(len(violations), 1, violations)
        self.assertIn("2 container nodes", violations[0])
        self.assertIn("index 0", violations[0])
        self.assertIn("index 1", violations[0])

    def test_no_container_is_rejected(self):
        """Chrome only — the renderer has nothing to draw. This is the shape the events
        check-in list had, with its columns nested INSIDE the button node."""
        violations = check_single_arch_container([SYNC_BUTTON], "List")
        self.assertEqual(len(violations), 1, violations)
        self.assertIn("NO container node", violations[0])

    def test_flat_list_view_types_are_exempt(self):
        """A Form/Wizard/Dashboard arch is many top-level nodes by design."""
        many = [CONTAINER, dict(CONTAINER), dict(CONTAINER)]
        for view_type in ("Form", "Wizard", "PortalDetail", "Search", "Dashboard"):
            self.assertEqual(check_single_arch_container(many, view_type), [], view_type)
        # Chart carries no container at all.
        self.assertEqual(check_single_arch_container([], "Chart"), [])

    async def test_every_shipped_data_view_has_exactly_one_container(self):
        """The real gate over the real tree — modules, enterprise and custom, composed."""
        from fullfinity.engine.view_gate import check_all_views, gate_field_registry

        offenders = [v for v in check_all_views(REPO_ROOT, field_registry=await gate_field_registry()) if "container node" in v]
        self.assertEqual(
            offenders,
            [],
            "views whose container the client cannot resolve:\n" + "\n".join(offenders),
        )
