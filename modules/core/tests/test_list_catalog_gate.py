# SPDX-License-Identifier: Apache-2.0
"""A line grid's `catalog:` must resolve — every key, at save and at build.

The client reads each key without being able to tell a typo from an absence: a wrong
`product`/`quantity` hides the Catalog button, a wrong `price` blanks every card's price, a
wrong `view` blanks every card's body. Nothing raises in any of those, so the rule lives in
`list_catalog_validation.catalog_errors`, called by `UiView._validate_view` (live registry) and
by `check --only views` (source). This pins the rule and the build half; the save half is
pinned in sales' test_product_catalog (it needs a real line model).
"""

import os
import pathlib
import tempfile
import textwrap

from fullfinity.engine.list_catalog_validation import catalog_errors
from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_gate import check_list_catalogs

# A miniature registry: a line model with a product relation, a quantity, a price, and a
# Char that is none of those; a Kanban of the product model and a List of it.
_FIELDS = {
    ("Line", "product"): ("ManyToOne", "Product"),
    ("Line", "quantity"): ("Float", None),
    ("Line", "unit_price"): ("Monetary", None),
    ("Line", "description"): ("Char", None),
}
_VIEWS = {
    "cards": ("Kanban", "Product"),
    "rows": ("List", "Product"),
    "other_cards": ("Kanban", "Contact"),
    "finder": ("Search", "Product"),
    "other_finder": ("Search", "Contact"),
}
_RENDERED = {"product", "quantity", "unit_price", "description"}


def _errors(catalog, rendered=_RENDERED, card_line_fields=()):
    return catalog_errors(
        catalog,
        "Line",
        rendered,
        lambda model, name: _FIELDS.get((model, name), (None, None)),
        lambda identifier: _VIEWS.get(identifier),
        card_line_fields=card_line_fields,
    )


def _good(**overrides):
    return {"item": "product", "quantity": "quantity", "view": "cards", **overrides}


class CatalogRuleTest(TestCase):
    async def test_a_resolving_declaration_passes(self):
        self.assertEqual(_errors(_good()), [])

    async def test_item_and_view_are_required(self):
        for key in ("item", "view"):
            catalog = _good()
            del catalog[key]
            self.assertIn("missing", " ".join(_errors(catalog)), key)

    async def test_quantity_is_optional(self):
        # Assets on a maintenance request: on the document or not — no count.
        self.assertEqual(_errors({"item": "product", "view": "cards"}), [])

    async def test_price_is_no_longer_a_key(self):
        # What a card shows of the line is its view's business (`source: line`), so a
        # leftover `price:` is refused rather than silently ignored.
        self.assertIn("unknown", " ".join(_errors(_good(price="unit_price"))))

    async def test_an_unknown_key_is_named(self):
        self.assertIn("unknown", " ".join(_errors(_good(prices="unit_price"))))

    async def test_a_misspelled_field_is_named(self):
        self.assertIn("not a field", " ".join(_errors(_good(quantity="qty"))))

    async def test_the_item_must_be_a_relation(self):
        self.assertIn("ManyToOne", " ".join(_errors(_good(item="description"))))

    async def test_the_quantity_must_be_a_number(self):
        self.assertIn("Float", " ".join(_errors(_good(quantity="description"))))

    async def test_a_field_the_list_does_not_render_is_refused(self):
        # The grid only sends the fields it renders, so a line effect could never see it.
        errors = _errors(_good(), rendered={"product"})
        self.assertIn("does not render", " ".join(errors))

    async def test_the_view_must_be_a_kanban_of_the_product_model(self):
        self.assertIn("not a view", " ".join(_errors(_good(view="nope"))))
        self.assertIn("Kanban", " ".join(_errors(_good(view="rows"))))
        self.assertIn("Contact", " ".join(_errors(_good(view="other_cards"))))

    async def test_a_search_view_is_optional_and_must_search_the_item_model(self):
        # Absent: the item model's own default Search view is used.
        self.assertEqual(_errors(_good()), [])
        self.assertEqual(_errors(_good(search="finder")), [])
        self.assertIn("not a view", " ".join(_errors(_good(search="nope"))))
        self.assertIn("Search view", " ".join(_errors(_good(search="cards"))))
        self.assertIn("Contact", " ".join(_errors(_good(search="other_finder"))))

    async def test_the_old_product_key_is_refused(self):
        # Renamed to `item` — a leftover `product:` would otherwise just be ignored.
        catalog = _good()
        catalog["product"] = catalog.pop("item")
        self.assertIn("unknown", " ".join(_errors(catalog)))


class CardLineFieldsTest(TestCase):
    """What a card shows of the LINE (`properties.source: line`) — checked against the line."""

    async def test_a_line_field_the_line_has_and_the_list_renders_passes(self):
        self.assertEqual(_errors(_good(), card_line_fields={"unit_price"}), [])

    async def test_a_line_field_the_line_does_not_have_is_named(self):
        errors = " ".join(_errors(_good(), card_line_fields={"unit_prce"}))
        self.assertIn("unit_prce", errors)
        self.assertIn("not a field of Line", errors)

    async def test_a_line_field_the_list_does_not_render_is_refused(self):
        # The card reads it from the grid's derivation, which only carries the list's columns.
        errors = _errors(_good(), rendered={"product", "quantity"}, card_line_fields={"unit_price"})
        self.assertIn("does not render", " ".join(errors))

    async def test_line_fields_are_found_anywhere_in_a_card_including_inheritance(self):
        from fullfinity.engine.list_catalog_validation import card_line_refs

        base = [{"type": "row", "content": [
            {"type": "field", "name": "name"},
            {"type": "field", "name": "unit_price", "properties": {"source": "line"}},
        ]}]
        inheriting = {"operations": [{"action": "add", "value": {
            "type": "field", "name": "discount", "properties": {"source": "line", "widget": "Text"},
        }}]}
        self.assertEqual(card_line_refs(base), {"unit_price"})
        self.assertEqual(card_line_refs(inheriting), {"discount"})


class CardSourceSaveTest(TestCase):
    """`source` at view save: only `line`, only on a Kanban, only a plain field name."""

    async def _kanban(self, identifier, field_node, view_type="Kanban"):
        from fullfinity.engine.base import get_model

        return await get_model("UiView").create(
            name=identifier, identifier=identifier, type=view_type, model="Contact",
            arch=[{"type": "row", "content": [{"type": "field", "name": "name"}, field_node]}]
            if view_type == "Kanban" else [{"type": "row", "content": [{"type": "column", "span": 6, "content": [field_node]}]}],
        )

    async def test_a_source_other_than_line_is_refused(self):
        from fullfinity.engine.exceptions import UserError

        with self.assertRaises(UserError) as caught:
            await self._kanban("probe_card_bad_source", {"type": "field", "name": "x", "properties": {"source": "order"}})
        self.assertIn("only source is 'line'", str(caught.exception))

    async def test_a_line_field_must_be_a_plain_name(self):
        from fullfinity.engine.exceptions import UserError

        with self.assertRaises(UserError) as caught:
            await self._kanban("probe_card_path", {"type": "field", "name": "order__name", "properties": {"source": "line"}})
        self.assertIn("not a path", str(caught.exception))

    async def test_a_card_not_yet_used_by_any_catalog_saves(self):
        # Install order: the product card is saved before the apps whose catalogs use it.
        view = await self._kanban("probe_card_unused", {"type": "field", "name": "anything", "properties": {"source": "line"}})
        self.assertIsNotNone(view)


class CatalogNamingTest(TestCase):
    """`label` / `icon` — what the catalog is called where it is offered and drawn."""

    async def test_a_label_and_a_real_icon_pass(self):
        self.assertEqual(_errors(_good(label="Pick Tasks", icon="ListChecks")), [])

    async def test_a_blank_label_is_refused(self):
        self.assertIn("label", " ".join(_errors(_good(label="  "))))

    async def test_an_icon_the_client_cannot_draw_is_refused(self):
        # It would render the fallback glyph, with nothing reporting it.
        self.assertIn("not an icon", " ".join(_errors(_good(icon="NotAnIconAtAll"))))

    async def test_the_label_is_extracted_for_translation_and_the_handles_are_not(self):
        from fullfinity.engine.translation import extract_strings_from_yaml

        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as handle:
            handle.write(textwrap.dedent(
                """\
                - data_type: UiView
                  identifier: probe_lines
                  type: List
                  model: Line
                  arch:
                  - catalog:
                      item: product
                      quantity: quantity
                      price: unit_price
                      view: probe_cards
                      label: Pick Tasks
                      icon: ListChecks
                    content: []
                """
            ))
        try:
            texts = {text for text, _where in extract_strings_from_yaml(handle.name, [])}
        finally:
            os.unlink(handle.name)
        self.assertIn("Pick Tasks", texts)
        for handle_value in ("ListChecks", "unit_price", "probe_cards"):
            self.assertNotIn(handle_value, texts)

    async def test_the_label_is_translated_where_the_view_is_served(self):
        from fullfinity.engine.translation import translate_arch

        arch = [{"catalog": {"item": "product", "label": "Pick Tasks", "icon": "ListChecks"}, "content": []}]
        served = translate_arch(arch, {"Pick Tasks": "Elegir tareas"})
        self.assertEqual(served[0]["catalog"]["label"], "Elegir tareas")
        self.assertEqual(served[0]["catalog"]["icon"], "ListChecks")


class CatalogTreeTest(TestCase):
    async def test_the_tree_is_clean(self):
        # .../fullfinity/modules/core/tests/<file> -> the repo root, five levels up.
        repo_root = str(pathlib.Path(__file__).resolve().parents[4])
        violations = check_list_catalogs(repo_root)
        self.assertEqual(violations, [], "A list catalog does not resolve:\n" + "\n".join(violations))
