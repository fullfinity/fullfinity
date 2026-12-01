# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The extraction schema is generated from declared fields, for any model.

This is the property the whole extraction design rests on: there is no per-model
extraction code, so pointing it at a different document type is a list of field names,
not a new implementation. The tests use `Contact` — a `core` model with the shape that
matters (required and optional scalars, a Selection, a relation) — precisely because
`ai` does not depend on any document module.

Run with:
    ./fullfinity-server -c config.yaml test --module ai -k schema
"""

from fullfinity.engine.base import ORMError
from fullfinity.engine.testing import TestCase

from fullfinity.engine.assistant.schema import model_to_json_schema


class TestSchemaGeneration(TestCase):
    async def test_a_required_field_is_still_nullable_for_extraction(self):
        """`required=True` describes a valid record, not a legible page.

        `Contact.name` is required, but a document that doesn't show a name must be able
        to say so — forcing a non-null answer is an instruction to invent one.
        """
        schema = model_to_json_schema("Contact", ["name"])
        self.assertEqual(schema["properties"]["name"]["type"], ["string", "null"])

    async def test_optional_scalar_is_nullable(self):
        schema = model_to_json_schema("Contact", ["email"])
        self.assertEqual(schema["properties"]["email"]["type"], ["string", "null"])

    async def test_every_property_is_required_and_closed(self):
        """Strict structured outputs need both, or the schema isn't actually enforced."""
        schema = model_to_json_schema("Contact", ["name", "email", "city"])
        self.assertEqual(set(schema["required"]), {"name", "email", "city"})
        self.assertFalse(schema["additionalProperties"])

    async def test_declared_label_becomes_the_description(self):
        """The field's own label is the instruction the model reads — no second copy to drift."""
        schema = model_to_json_schema("Contact", ["tax_number"])
        self.assertIn("Tax ID", schema["properties"]["tax_number"]["description"])

    async def test_relation_is_extracted_as_text_not_an_id(self):
        """A model reading a PDF cannot know a record id; it can only report printed text."""
        schema = model_to_json_schema("Contact", ["country"])
        self.assertEqual(schema["properties"]["country"]["type"], ["string", "null"])

    async def test_boolean_maps_to_boolean(self):
        schema = model_to_json_schema("Contact", ["is_vendor"])
        self.assertEqual(schema["properties"]["is_vendor"]["type"], ["boolean", "null"])

    async def test_unknown_field_raises_rather_than_silently_dropping(self):
        """A typo would otherwise show up as the model never returning that key."""
        with self.assertRaises(ORMError):
            model_to_json_schema("Contact", ["nonexistent_field"])

    async def test_child_rows_nest_as_an_array_of_the_child_model(self):
        schema = model_to_json_schema("Contact", ["name"], children={"contacts": ["name", "email"]})
        rows = schema["properties"]["contacts"]
        self.assertEqual(rows["type"], "array")
        self.assertEqual(set(rows["items"]["required"]), {"name", "email"})
        self.assertFalse(rows["items"]["additionalProperties"])
