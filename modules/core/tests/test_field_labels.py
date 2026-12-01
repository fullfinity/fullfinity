# SPDX-License-Identifier: Apache-2.0
"""User-facing messages name a field's LABEL, never its technical name.

A toast reading "'commitment_date' is locked" tells the user nothing they can find on the
form — the label ("Commitment Date") is what the field is called on screen. Every engine
message that has to name a field resolves it through `field_label` / `Field.label`, so this
pins the two halves that go wrong silently:

  1. the resolver itself (declared `description=` first, humanized identifier as fallback),
  2. the call sites that a refactor could quietly revert to a raw name — field validation and
     the model-registry label the frontend falls back to. (The `_controlled_edits` freeze
     message — the report that prompted this — is pinned in `sales/tests/test_sales.py`,
     where a model that declares a freeze rule is installed.)

Run with:
    ./fullfinity-server -c config.yaml test --module core -k field_label
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.fields import (
    Char,
    Date,
    Selection,
    ValidationError,
    field_label,
    humanize_name,
    model_label,
)
from fullfinity.engine.testing import TestCase


class TestFieldLabelResolution(TestCase):
    async def test_field_label_humanizes_identifiers(self):
        """The fallback path never leaks snake_case or a FK suffix."""
        self.assertEqual(humanize_name("commitment_date"), "Commitment Date")
        self.assertEqual(humanize_name("contact_id"), "Contact")  # FK column suffix is plumbing
        self.assertEqual(humanize_name("default_uom"), "Default UoM")  # acronym casing
        self.assertEqual(humanize_name("FinancialDocument"), "Financial Document")
        self.assertEqual(humanize_name(""), "")

    async def test_field_label_prefers_declared_description(self):
        Contact = get_model("Contact")
        described = next(name for name, field in Contact._fields.items() if field.description)
        # `description=` is the authored label — it wins over any derivation.
        self.assertEqual(field_label(Contact, described), Contact._fields[described].description)
        # An unknown field still resolves to readable text, never the raw identifier.
        self.assertEqual(field_label(Contact, "not_a_real_field"), "Not A Real Field")

    async def test_model_label_uses_verbose_name(self):
        Contact = get_model("Contact")
        self.assertEqual(model_label(Contact), Contact._verbose_name)


class TestValidationErrorLabels(TestCase):
    async def test_required_error_names_the_label(self):
        field = Date(required=True, description="Delivery Date")
        with self.assertRaises(ValidationError) as raised:
            field.validate(None, "commitment_date")
        message = str(raised.exception)
        self.assertIn("Delivery Date", message)
        self.assertNotIn("commitment_date", message)
        # The technical name stays on the exception for logs / programmatic handling.
        self.assertEqual(raised.exception.field_name, "commitment_date")

    async def test_length_error_names_the_humanized_fallback(self):
        field = Char(max_length=5)  # no description → humanized identifier
        with self.assertRaises(ValidationError) as raised:
            field.validate("far too long", "internal_ref")
        message = str(raised.exception)
        self.assertIn("Internal Reference", message)
        self.assertNotIn("internal_ref", message)

    async def test_selection_error_lists_the_options(self):
        field = Selection(choices=["Draft", "Posted"], description="Status")
        with self.assertRaises(ValidationError) as raised:
            field.validate("Nope", "state")
        message = str(raised.exception)
        self.assertIn("Status", message)
        self.assertIn("Draft", message)
        self.assertNotIn("Expected", message)  # no developer-speak type talk


class TestRegistryLabelFallback(TestCase):
    async def test_registry_always_ships_a_readable_label(self):
        """The frontend's last-resort label comes from the registry, so it must be readable
        for EVERY field — a blank description there is what puts a raw name on screen."""
        from fullfinity.engine.env import Env

        registry = Env._model_registry.get(self.env.db_name) or {}
        offenders = []
        for model_name, info in registry.items():
            for field_name, field_info in (info.get("fields") or {}).items():
                description = field_info.get("description") or ""
                if not description or "_" in description:
                    offenders.append(f"{model_name}.{field_name} -> {description!r}")
        self.assertEqual(
            offenders[:20], [], f"{len(offenders)} registry labels are unreadable: {offenders[:20]}"
        )
