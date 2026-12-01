# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Custom Model Builder Tests

Tests for:
- CustomModel creation and DDL table generation
- CustomField creation and column addition
- Technical name generation and validation
- Field name validation
- View generation (list, form, search)
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestCustomModelCreation(TestCase):
    """Test custom model creation."""

    async def test_create_custom_model(self):
        """Test creating a custom model creates the DB table."""
        CustomModel = get_model("CustomModel")

        model = await CustomModel.create(
            name="TestWidget",
            display_name="Test Widget",
        )
        self.assertIsNotNone(model.id)
        self.assertEqual(model.name, "TestWidget")
        self.assertTrue(model.technical_name.startswith("cm_"))

    async def test_technical_name_auto_generated(self):
        """Test that technical_name is auto-generated from name."""
        CustomModel = get_model("CustomModel")

        model = await CustomModel.create(
            name="TaskTracker",
            display_name="Task Tracker",
        )
        self.assertTrue(model.technical_name.startswith("cm_"))
        self.assertIn("tasktracker", model.technical_name)

    async def test_technical_name_format_validation(self):
        """Test that technical_name must match cm_ prefix pattern."""
        CustomModel = get_model("CustomModel")

        with self.assertRaises((UserError, Exception)):
            await CustomModel.create(
                name="BadName",
                display_name="Bad Name",
                technical_name="no_prefix",  # Missing cm_ prefix
            )

    async def test_model_name_unique(self):
        """Test that model name must be unique and not conflict with Python models."""
        CustomModel = get_model("CustomModel")

        # Creating a model with name "Contact" should fail (conflicts with existing model)
        with self.assertRaises((UserError, Exception)):
            await CustomModel.create(
                name="Contact",
                display_name="Contact Clone",
            )

    async def test_custom_model_with_options(self):
        """Test creating model with collaboration and archivable options."""
        CustomModel = get_model("CustomModel")

        model = await CustomModel.create(
            name="CollabWidget",
            display_name="Collab Widget",
            collaborate=True,
            archivable=True,
            global_search=True,
        )
        self.assertTrue(model.collaborate)
        self.assertTrue(model.archivable)
        self.assertTrue(model.global_search)


class TestCustomField(TestCase):
    """Test custom field creation."""

    async def test_create_char_field(self):
        """Test creating a Char field on a custom model."""
        CustomModel = get_model("CustomModel")
        CustomField = get_model("CustomField")

        model = await CustomModel.create(
            name="FieldTestModel",
            display_name="Field Test",
        )

        field = await CustomField.create(
            name="title",
            custom_model=model.id,
            label="Title",
            field_type="Char",
            max_length=255,
            required=True,
        )
        self.assertIsNotNone(field.id)
        self.assertEqual(field.field_type, "Char")

    async def test_create_integer_field(self):
        """Test creating an Integer field."""
        CustomModel = get_model("CustomModel")
        CustomField = get_model("CustomField")

        model = await CustomModel.create(
            name="IntFieldModel",
            display_name="Int Field Test",
        )

        field = await CustomField.create(
            name="quantity",
            custom_model=model.id,
            label="Quantity",
            field_type="Integer",
        )
        self.assertEqual(field.field_type, "Integer")

    async def test_create_selection_field(self):
        """Test creating a Selection field with options."""
        CustomModel = get_model("CustomModel")
        CustomField = get_model("CustomField")

        model = await CustomModel.create(
            name="SelectFieldModel",
            display_name="Select Field Test",
        )

        field = await CustomField.create(
            name="status",
            custom_model=model.id,
            label="Status",
            field_type="Selection",
            selection_options=["Open", "In Progress", "Done"],
        )
        self.assertEqual(field.field_type, "Selection")
        self.assertEqual(len(field.selection_options), 3)

    async def test_field_name_format_validation(self):
        """Test that field names must match lowercase pattern."""
        CustomModel = get_model("CustomModel")
        CustomField = get_model("CustomField")

        model = await CustomModel.create(
            name="NameValModel",
            display_name="Name Validation Test",
        )

        with self.assertRaises((UserError, Exception)):
            await CustomField.create(
                name="BadFieldName",  # Uppercase not allowed
                custom_model=model.id,
                label="Bad",
                field_type="Char",
            )

    async def test_field_exclusive_model(self):
        """Test that field must target exactly one of custom_model or target_model."""
        CustomField = get_model("CustomField")

        with self.assertRaises((UserError, Exception)):
            await CustomField.create(
                name="orphan_field",
                label="Orphan",
                field_type="Char",
                # Neither custom_model nor target_model set
            )

    async def test_create_relational_field(self):
        """Test creating a ManyToOne relational field."""
        CustomModel = get_model("CustomModel")
        CustomField = get_model("CustomField")

        model = await CustomModel.create(
            name="RelFieldModel",
            display_name="Relational Field Test",
        )

        field = await CustomField.create(
            name="contact",
            custom_model=model.id,
            label="Contact",
            field_type="ManyToOne",
            related_model="Contact",
            related_name="custom_rel_tests",
            on_delete="SET NULL",
        )
        self.assertEqual(field.field_type, "ManyToOne")
        self.assertEqual(field.related_model, "Contact")


class TestCustomModelViewGeneration(TestCase):
    """Test auto-generated views for custom models."""

    async def test_generate_views(self):
        """Test that action_generate_views creates list, form, and search views."""
        CustomModel = get_model("CustomModel")
        CustomField = get_model("CustomField")

        model = await CustomModel.create(
            name="ViewGenModel",
            display_name="View Gen Test",
        )
        await CustomField.create(
            name="title",
            custom_model=model.id,
            label="Title",
            field_type="Char",
        )
        await CustomField.create(
            name="description",
            custom_model=model.id,
            label="Description",
            field_type="Text",
        )

        result = await model.action_generate_views()
        self.assertIsNotNone(result)

    async def test_generated_form_stacks_two_columns_without_restating_labels(self):
        """Fields fill a left then a right column (read top to bottom, not zigzagging across
        rows), and carry no `label`: a custom field's label is its description, and repeating
        it would hide the "(Deprecated)" the description gains when the field is retired."""
        CustomModel = get_model("CustomModel")
        CustomField = get_model("CustomField")

        model = await CustomModel.create(name="FormGenModel", display_name="Form Gen Test")
        for seq, label in enumerate(["Alpha", "Beta", "Gamma"]):
            await CustomField.create(
                name=label.lower(), custom_model=model.id, label=label, field_type="Char", sequence=seq
            )
        await model.fetch_related("custom_fields")

        arch = await model._generate_form_view_arch()
        rows = arch[0]["content"]
        self.assertEqual(len(rows), 1)
        columns = rows[0]["content"]
        self.assertEqual([c["span"] for c in columns], [6, 6])
        self.assertEqual(
            [[f["name"] for f in c["content"]] for c in columns],
            [["alpha", "beta"], ["gamma"]],
        )
        for column in columns:
            for node in column["content"]:
                self.assertNotIn("properties", node)


class _JsonRequest:
    """The one thing a Builder route reads off its request: the JSON body."""

    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class TestBuilderActionRoutes(TestCase):
    async def test_an_action_can_be_created_and_keeps_its_context(self):
        """The route wrote `context=`, which is not a WindowAction field, so creating an
        action from the Builder raised on every call — with or without a context."""
        from fullfinity.enterprise.builder.routes.builder_models import CustomModelController

        async with self.act_as_role("core_admin"):
            made = await CustomModelController().create_action(
                _JsonRequest({"name": "Probe Builder Action", "model_name": "Company",
                              "context": {"pagination": False}})
            )
            plain = await CustomModelController().create_action(
                _JsonRequest({"name": "Probe Builder Plain", "model_name": "Company"})
            )

        action = await get_model("WindowAction").filter(id=made["id"]).first()
        self.assertEqual(action.action_ctx, {"pagination": False})
        self.assertIsNotNone(await get_model("WindowAction").filter(id=plain["id"]).first())
