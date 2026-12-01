# SPDX-License-Identifier: Apache-2.0
"""
Email Template Tests

Tests for:
- Template creation
- Jinja2 template rendering (subject and content)
- Language fallback logic
- Template with model association
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestEmailTemplateCreation(TestCase):
    """Test email template creation."""

    async def test_create_basic_template(self):
        """Test creating a basic email template."""
        EmailTemplate = get_model("EmailTemplate")

        template = await EmailTemplate.create(
            name="Test Template",
            subject="Hello {{ name }}",
            content="<p>Dear {{ name }},</p><p>This is a test.</p>",
        )
        self.assertIsNotNone(template.id)
        self.assertEqual(template.name, "Test Template")

    async def test_template_with_model(self):
        """Test creating a template associated with a model."""
        EmailTemplate = get_model("EmailTemplate")
        ModelRegistry = get_model("ModelRegistry")

        model_reg = await ModelRegistry.filter(model__eq="Contact").first()
        if not model_reg:
            self.skipTest("Contact model registry entry not found")

        template = await EmailTemplate.create(
            name="Contact Template",
            subject="Contact: {{ name }}",
            content="<p>Contact details for {{ name }}</p>",
            model=model_reg,
        )
        self.assertIsNotNone(template.model)


class TestEmailTemplateRendering(TestCase):
    """Test email template rendering with Jinja2."""

    async def test_render_template_with_contact(self):
        """Test rendering a template with a Contact record."""
        EmailTemplate = get_model("EmailTemplate")
        Contact = get_model("Contact")
        ModelRegistry = get_model("ModelRegistry")

        model_reg = await ModelRegistry.filter(model__eq="Contact").first()
        if not model_reg:
            self.skipTest("Contact model registry entry not found")

        contact = await Contact.create(
            name="Template Render Test Contact",
            email="render@test.com",
        )

        template = await EmailTemplate.create(
            name="Render Test Template",
            subject="Hello {{ name }}",
            content="<p>Email: {{ email }}</p>",
            model=model_reg,
        )

        result = await template.render_template(
            email_template=template,
            class_name="Contact",
            instance_id=contact.id,
        )
        self.assertIn("Template Render Test Contact", result["subject"])
        self.assertIn("render@test.com", result["content"])

    async def test_render_template_subject_and_content(self):
        """Test that render returns both subject and content."""
        EmailTemplate = get_model("EmailTemplate")
        Contact = get_model("Contact")
        ModelRegistry = get_model("ModelRegistry")

        model_reg = await ModelRegistry.filter(model__eq="Contact").first()
        if not model_reg:
            self.skipTest("Contact model registry entry not found")

        contact = await Contact.create(name="Keys Test Contact")

        template = await EmailTemplate.create(
            name="Keys Test Template",
            subject="Subject {{ name }}",
            content="<p>Content for {{ name }}</p>",
            model=model_reg,
        )

        result = await template.render_template(
            email_template=template,
            class_name="Contact",
            instance_id=contact.id,
        )
        self.assertIn("subject", result)
        self.assertIn("content", result)


class TestEmailTemplateLanguage(TestCase):
    """Test language settings and fallback."""

    async def test_get_language_settings(self):
        """Test language settings retrieval."""
        EmailTemplate = get_model("EmailTemplate")
        Contact = get_model("Contact")

        template = await EmailTemplate.create(
            name="Language Test Template",
            subject="Test",
            content="<p>Test</p>",
        )

        contact = await Contact.create(name="Language Test Contact")
        date_format, lang_id = await template._get_language_settings(contact)

        self.assertIsNotNone(date_format)
        # Default should be MM/DD/YYYY or similar
        self.assertIn("/", date_format)
