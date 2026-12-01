# SPDX-License-Identifier: Apache-2.0
"""Guard: a Form must not carry an editable Active toggle.

``active`` is the archive flag. Declaring it on a model is what turns on soft-delete, and
the way a user retires a record is the record's three-dot menu — Archive / Unarchive — which
every list and form already offers. A ``Switch`` bound to ``active`` in the form body is a
second, unlabelled door onto that same state: it sits among the record's real data as though
it were a field of the business object, it bypasses the confirm the menu action carries, and
it leaves two mechanisms to keep in agreement forever.

Showing where a record *stands* is fine and encouraged — as a status ribbon
(``type: statusbar`` with ``name: active``), which is chrome, reads at a glance beside the
workflow state, and cannot be typed into.

``is_active`` is the same field wearing a different name, and it is banned here for the same
reason: a model that spells the archive flag ``is_active`` gets no archiving from the ORM
(auto-detection keys on ``active``), so the toggle becomes the *only* way to deactivate and
the three-dot menu never appears. Rename the field to ``active`` and the archive action
arrives for free. A genuine capability switch is a different thing and stays welcome — name
it for the capability it controls (``enabled``, ``sync_enabled``), not for "active", and it
is out of this test's way.

See the "Backend Views & Forms" rules in CLAUDE.md and
docs/src/content/docs/views/form-views.md.

Scans statically (no DB) so it covers every module whether or not it is installed.
"""

import glob
import os

import yaml

import fullfinity
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))
SOURCE_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")

# View types whose arch is a form body the user types into. A List's ``active`` column (and
# its archive filter) is the documented way to see and sort archived rows — not this.
FORM_VIEW_TYPES = frozenset({"Form", "Wizard"})

# The archive flag, and the alias that dodges the ORM's auto-detection of it.
ARCHIVE_FIELD_NAMES = frozenset({"active", "is_active"})


def _offending_nodes(arch):
    """Field nodes in ``arch`` bound to the archive flag, outside a status ribbon.

    A ``statusbar`` is display chrome, so its subtree is skipped wholesale — including the
    ribbon node itself, which carries ``name: active`` directly rather than a child field.
    """
    offenders = []

    def walk(node):
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        if node.get("type") == "statusbar":
            return
        if node.get("type") == "field" and node.get("name") in ARCHIVE_FIELD_NAMES:
            offenders.append(node)
        for key in ("content", "operations", "value"):
            if key in node:
                walk(node[key])

    walk(arch)
    return offenders


def _all_views():
    """[(relative path, view record)] for every UiView shipped under the source roots."""
    views = []
    for root in SOURCE_ROOTS:
        for path in glob.glob(os.path.join(REPO_ROOT, root, "**", "*.yaml"), recursive=True):
            try:
                records = yaml.safe_load(open(path, encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(records, list):
                continue
            for record in records:
                if isinstance(record, dict) and record.get("data_type") == "UiView":
                    views.append((os.path.relpath(path, REPO_ROOT), record))
    return views


def _resolved_type(record, by_identifier):
    """A view's own ``type``, or the type of the base it ultimately patches.

    An inheriting view declares none of its own — its contribution is a Form's or a List's
    depending on where it lands, and only the base says which.
    """
    seen = set()
    while record is not None and not record.get("type"):
        parent = record.get("inherited_view")
        if not parent or parent in seen:
            return None
        seen.add(parent)
        record = by_identifier.get(parent)
    return record.get("type") if record else None


class FormNoArchiveToggleTest(TestCase):
    async def test_no_form_carries_an_editable_active_toggle(self):
        views = _all_views()
        by_identifier = {r.get("identifier"): r for _, r in views if r.get("identifier")}
        offenders = []
        for path, record in views:
            if _resolved_type(record, by_identifier) not in FORM_VIEW_TYPES:
                continue
            for node in _offending_nodes(record.get("arch")):
                offenders.append(
                    f"{path}: {record.get('identifier')} "
                    f"({record.get('model')}.{node.get('name')}, widget="
                    f"{(node.get('properties') or {}).get('widget')})"
                )
        self.assertEqual(
            offenders,
            [],
            "These Form views put the archive flag in the form body. Archiving is the "
            "record's three-dot menu; show the state as a `type: statusbar` ribbon instead, "
            "and rename any `is_active` field to `active` so that menu exists:\n  "
            + "\n  ".join(offenders),
        )

    async def test_detector_flags_a_toggle_and_spares_the_ribbon(self):
        """Positive control: the sweep above is only worth its runtime if it still bites."""
        toggle = [
            {"type": "row", "content": [
                {"type": "column", "span": 6, "content": [
                    {"type": "field", "name": "active", "properties": {"widget": "Switch"}},
                ]},
            ]},
        ]
        self.assertEqual(len(_offending_nodes(toggle)), 1)

        # The alias is the same field under another name.
        toggle[0]["content"][0]["content"][0]["name"] = "is_active"
        self.assertEqual(len(_offending_nodes(toggle)), 1)

        # A capability switch named for its capability is not this rule's business.
        toggle[0]["content"][0]["content"][0]["name"] = "enabled"
        self.assertEqual(_offending_nodes(toggle), [])

        # The status ribbon is chrome and stays allowed.
        ribbon = [
            {"type": "statusbar", "name": "active"},
        ]
        self.assertEqual(_offending_nodes(ribbon), [])

    async def test_inheriting_view_is_judged_by_the_base_it_patches(self):
        by_identifier = {
            "base_form": {"identifier": "base_form", "type": "Form"},
            "base_list": {"identifier": "base_list", "type": "List"},
        }
        into_form = {"identifier": "x", "inherited_view": "base_form"}
        into_list = {"identifier": "y", "inherited_view": "base_list"}
        self.assertEqual(_resolved_type(into_form, by_identifier), "Form")
        self.assertEqual(_resolved_type(into_list, by_identifier), "List")
