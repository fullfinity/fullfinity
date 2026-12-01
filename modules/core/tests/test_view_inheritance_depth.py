# SPDX-License-Identifier: Apache-2.0
"""A view may extend another module's CONTRIBUTION, not only the root view.

Composition used to collect `view.child_views` — one level — so a view whose
`inherited_view` pointed at another inheriting view was never applied. Nothing announced
it: the YAML loaded, `check --only views` composed the whole tree and validated every
target, and the element simply never reached the screen. Four shipped views were inert
this way (accounting's follow-up field on the contact form, and the French, Mexican and
Saudi e-invoice document forms).

Run: ./fullfinity-server -c config.yaml test --module core -k view_inheritance_depth
"""

from fullfinity.engine.action_builder import resolve_inheritance
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class ViewInheritanceDepthTest(TestCase):
    async def setUp(self):
        self.UiView = get_model("UiView")

    async def _view(self, identifier, arch, inherited=None):
        return (
            await self.UiView.create(
                name=identifier,
                identifier=identifier,
                model="Contact",
                type="Form",
                inherited_view=inherited.id if inherited else None,
                arch=arch,
            )
        )[0]

    async def _base(self):
        return await self._view(
            "depth_base_form",
            [
                {"type": "row", "anchor": "base_row", "content": [
                    {"type": "text", "anchor": "base_text", "properties": {"text": "base"}},
                ]},
            ],
        )

    @staticmethod
    def _anchors(arch):
        found = set()

        def walk(node):
            if isinstance(node, dict):
                if node.get("anchor"):
                    found.add(node["anchor"])
                walk(node.get("content"))
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(arch)
        return found

    async def test_a_direct_child_is_applied(self):
        """The case that always worked — here so a failure below is unambiguous."""
        base = await self._base()
        await self._view(
            "depth_child_form",
            {"operations": [{
                "action": "add",
                "target": {"anchor": "base_row"},
                "position": "inside",
                "value": {"type": "text", "anchor": "child_text", "properties": {"text": "child"}},
            }]},
            inherited=base,
        )

        composed = await resolve_inheritance(base, use_cache=False)

        self.assertIn("child_text", self._anchors(composed.arch))

    async def test_a_grandchild_is_applied_too(self):
        """A view extending another module's contribution rather than the root."""
        base = await self._base()
        child = await self._view(
            "depth_child_form",
            {"operations": [{
                "action": "add",
                "target": {"anchor": "base_row"},
                "position": "inside",
                "value": {"type": "text", "anchor": "child_text", "properties": {"text": "child"}},
            }]},
            inherited=base,
        )
        await self._view(
            "depth_grandchild_form",
            {"operations": [{
                "action": "add",
                "target": {"anchor": "base_row"},
                "position": "inside",
                "value": {"type": "text", "anchor": "grandchild_text", "properties": {"text": "gc"}},
            }]},
            inherited=child,
        )

        composed = await resolve_inheritance(base, use_cache=False)

        self.assertIn(
            "grandchild_text",
            self._anchors(composed.arch),
            "a view inheriting an inheriting view was dropped — it renders nothing, silently",
        )

    async def test_a_grandchild_may_patch_what_its_parent_contributed(self):
        """The reason to inherit a contribution instead of the root: building on it."""
        base = await self._base()
        child = await self._view(
            "depth_child_form",
            {"operations": [{
                "action": "add",
                "target": {"anchor": "base_row"},
                "position": "inside",
                "value": {"type": "row", "anchor": "child_section", "content": []},
            }]},
            inherited=base,
        )
        await self._view(
            "depth_grandchild_form",
            {"operations": [{
                "action": "add",
                "target": {"anchor": "child_section"},
                "position": "inside",
                "value": {"type": "text", "anchor": "inside_child_section", "properties": {"text": "gc"}},
            }]},
            inherited=child,
        )

        composed = await resolve_inheritance(base, use_cache=False)

        self.assertIn("inside_child_section", self._anchors(composed.arch))
