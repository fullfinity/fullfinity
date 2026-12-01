# SPDX-License-Identifier: Apache-2.0
"""A view node's `type` is a CLOSED vocabulary, and its props belong to that type.

Both halves fail the same way at runtime, which is why they are gated rather than
documented: every renderer dispatches on `type` and IGNORES what it does not recognise,
and drops a prop the node does not read. No error at YAML load, none at composition,
nothing in the console — the element (or the setting) is simply absent from the screen,
and the only signal is a human noticing something missing.

The shipped casualties this exists for: a review form whose Publish/Reject buttons were
wrapped in `type: actions` (no buttons at all), `type: staticText` explanatory notes,
`type: separator` rules, and a recurring-entry form whose Type indicator was authored as
`type: text` bound to a model field — a `text` node draws `properties.text`, which it did
not have, so it drew nothing.

`NODE_PROPS` is the registry AND the vocabulary: adding a node type means adding it here
in the same change as the renderer that draws it, which is the point — the two can no
longer drift in silence.
"""

from fullfinity.engine.exceptions import UserError
from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_prop_schema import (
    ALLOWED_PROPS,
    NODE_COMMON_PROPS,
    NODE_PROPS,
    NODE_TYPES,
    canonical_node_type,
    normalize_arch,
    validate_node_types,
    validate_properties,
)


class TestNodeTypeVocabulary(TestCase):
    async def test_every_shipped_node_type_is_known(self):
        # The vocabulary as it stands. A new entry is a deliberate act: it must come with
        # the renderer that draws it, or it is a type nothing will ever render.
        for node_type in ("row", "column", "field", "statusbar", "actionButton", "tab",
                          "settingsRow", "settingsPanel", "propertiesPanel", "text",
                          "divider", "browsepanel", "filter", "widget", "card"):
            self.assertIn(node_type, NODE_TYPES, f"{node_type} dropped out of the vocabulary")

    async def test_an_invented_type_is_rejected(self):
        for bad in ("actions", "staticText", "separator", "actionButtons", "statusbars"):
            with self.assertRaises(UserError):  # names the offending type
                validate_node_types([{"type": bad, "content": []}], identifier="v")

    async def test_the_message_names_the_nearest_real_type(self):
        with self.assertRaises(UserError) as caught:
            validate_node_types([{"type": "actions"}], identifier="v")
        self.assertIn("actionButton", str(caught.exception))

    async def test_matching_is_case_insensitive_because_renderers_lowercase(self):
        # `field.type.toLowerCase()` is what the form renderer dispatches on, so a
        # capitalized spelling renders correctly and must not be rejected here.
        validate_node_types([{"type": "ActionButton", "properties": {"method": "m"}}], identifier="v")
        self.assertEqual(canonical_node_type("ACTIONBUTTON"), "actionButton")
        self.assertIsNone(canonical_node_type("actions"))

    async def test_a_bad_type_nested_in_an_inheritance_operation_is_caught(self):
        # An inheriting view's payload nodes are ordinary nodes — and are exactly where a
        # contributed button goes, so they must be walked too.
        arch = {"operations": [{"action": "add", "target": {"anchor": "x"},
                                "value": {"type": "actionButtons", "properties": {}}}]}
        with self.assertRaises(UserError):
            validate_node_types(arch, identifier="v")

    async def test_a_sub_grammar_is_not_read_as_view_nodes(self):
        # A pageBuilderPanel's `properties.schema` is the page BUILDER's field dialect
        # (`{type: checkbox, id, label}`), not view nodes. Walking every dict with a
        # `type` would report those as unknown node types.
        validate_node_types(
            [{"type": "pageBuilderPanel",
              "properties": {"tab": "website", "title": "Blog",
                             "schema": [{"type": "checkbox", "id": "x", "label": "X"}]}}],
            identifier="v",
        )


class TestPropsBelongToTheirNode(TestCase):
    async def test_a_prop_valid_elsewhere_is_rejected_on_a_node_that_ignores_it(self):
        # Each of these is a real prop — just not of this node. The renderer drops them
        # without a word, which is the whole reason for the per-type lists.
        for node_type, props in (("text", {"nolabel": True}),
                                 ("text", {"readonly": True}),
                                 ("row", {"method": "go"}),
                                 ("settingsRow", {"widget": "Switch"}),
                                 ("statusbar", {"method": "go"})):
            with self.assertRaises(UserError):  # each is a real prop, just not of this node
                validate_properties(props, element_type=node_type, file_path="v")

    async def test_a_sub_grammar_node_keeps_the_full_surface(self):
        # A field's props depend on its widget and a dashboard widget's on its chart type,
        # so those two are deliberately unconstrained here (per-widget schemas are the
        # next step, not this gate's job).
        self.assertIsNone(NODE_PROPS["field"])
        self.assertIsNone(NODE_PROPS["widget"])
        validate_properties({"widget": "Badge", "colors": {"Draft": "gray"}},
                            element_type="field", file_path="v")

    async def test_every_per_type_prop_is_a_real_prop(self):
        # A per-type list naming a prop the global schema has never heard of would allow
        # something no renderer reads — the failure this gate exists to prevent, inverted.
        for node_type, props in NODE_PROPS.items():
            for name in (props or ()):
                self.assertIn(name, ALLOWED_PROPS,
                              f"{node_type}.{name} is not in ALLOWED_PROPS")
        for name in NODE_COMMON_PROPS:
            self.assertIn(name, ALLOWED_PROPS, f"common prop {name} is not in ALLOWED_PROPS")


class TestOneSpellingForNolabel(TestCase):
    async def test_camelcase_is_canonicalized_at_save(self):
        # The app's field renderer destructures `nolabel`; the portal template used to read
        # `noLabel`. One authored prop, hidden label on exactly one of the two surfaces.
        arch = [{"type": "field", "name": "x", "properties": {"noLabel": True}}]
        normalize_arch(arch)
        self.assertEqual(arch[0]["properties"], {"nolabel": True})

    async def test_the_alias_is_no_longer_a_declared_prop(self):
        self.assertNotIn("noLabel", ALLOWED_PROPS)
        self.assertIn("nolabel", ALLOWED_PROPS)
