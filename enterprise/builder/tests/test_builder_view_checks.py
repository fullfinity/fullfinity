# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A view authored in the Builder meets the rules `check --only views` holds YAML to, and the
editor's preview is the SERVER's composition.

Before: the views gate read YAML only, so a Builder view never met it (a `widget:` restating
the default, two Forms tied for a model's default all saved cleanly); and the editor composed
its preview with its own JavaScript copy of the composer, which drifted from the server's.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError

from fullfinity.enterprise.builder.routes.builder_views import compose_view_preview, create_view, save_view_overlay


async def _form(identifier, arch, model="Contact", **extra):
    created = await get_model("UiView").create(
        name=identifier, identifier=identifier, model=model, type="Form", arch=arch, **extra
    )
    return created[0]


class TestSavedViewsMeetTheGate(TestCase):
    async def test_a_widget_restating_the_default_is_refused(self):
        with self.assertRaises(UserError):
            async with self.act_as_role("core_admin"):
                await create_view({
                    "name": "Bvc Redundant", "model": "Contact", "type": "Form",
                    "arch": [{"type": "row", "content": [{"type": "column", "span": 6, "content": [
                        {"type": "field", "name": "name", "properties": {"widget": "TextInput"}},
                    ]}]}],
                })

    async def test_a_clean_view_saves(self):
        async with self.act_as_role("core_admin"):
            result = await create_view({
                "name": "Bvc Clean", "model": "Contact", "type": "Form",
                "arch": [{"type": "row", "content": [{"type": "column", "span": 6, "content": [
                    {"type": "field", "name": "name"},
                ]}]}],
            })
        self.assertTrue(result["id"])

    async def test_a_second_default_form_is_refused(self):
        # The create route ranks a second Form after the model's own, so it cannot tie; the
        # check is the backstop for any other path that saves one.
        UiView = get_model("UiView")
        lowest = await UiView.filter(model="Contact", type="Form", inherited_view=None).order_by("priority ASC").first()
        tied = await _form("bvc_tied", [{"type": "field", "name": "name"}], priority=lowest.priority)
        with self.assertRaises(UserError) as raised:
            await tied.check_as_the_view_gate_would()
        self.assertIn("default form", str(raised.exception))

    async def test_a_view_the_builder_app_ships_is_not_a_customization(self):
        # `builder` is also the Builder app's module id; only `<base>_builder_overlay` is the
        # user's customization (the shipped automation-flow extension must never be treated
        # as one — overwritten on save, or deleted by an empty one).
        from fullfinity.engine.action_builder import is_builder_overlay

        shipped = await get_model("UiView").filter(identifier="automation_rule_form_view_builder_flow").first()
        self.assertIsNotNone(shipped, "the Builder's shipped automation-flow extension is gone — pick another")
        self.assertFalse(is_builder_overlay(shipped))


class TestPreviewIsTheServersComposition(TestCase):
    async def _base(self):
        return await _form("bvc_base", [
            {"type": "column", "anchor": "bvc_left", "content": [
                {"type": "field", "name": "name"}, {"type": "field", "name": "email"},
            ]},
            {"type": "column", "anchor": "bvc_right", "content": [{"type": "field", "name": "phone"}]},
        ], priority=60)

    async def test_operations_are_composed_and_failures_named(self):
        base = await self._base()
        async with self.act_as_role("core_admin"):
            result = await compose_view_preview({
                "base_view_id": base.id,
                "operations": [
                    {"action": "move", "target": {"anchor": "bvc_left", "field": "email"},
                     "destination": {"anchor": "bvc_right"}, "position": "inside"},
                    {"action": "remove", "target": {"field": "no_such_field"}},
                ],
            })
        right = next(n for n in result["arch"] if n.get("anchor") == "bvc_right")
        self.assertEqual([n["name"] for n in right["content"]], ["phone", "email"])
        self.assertEqual([f["index"] for f in result["failures"]], [1])

    async def test_a_saved_move_renders_the_same(self):
        from fullfinity.engine.action_builder import resolve_inheritance

        base = await self._base()
        ops = [{"action": "move", "target": {"anchor": "bvc_left", "field": "email"},
                "destination": {"anchor": "bvc_right"}, "position": "inside"}]
        async with self.act_as_role("core_admin"):
            preview = await compose_view_preview({"base_view_id": base.id, "operations": ops})
            await save_view_overlay({"base_view_id": base.id, "operations": ops, "base_version": None})
        saved = await resolve_inheritance(base, use_cache=False)
        self.assertEqual(saved.arch, preview["arch"])
