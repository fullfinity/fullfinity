# SPDX-License-Identifier: Apache-2.0
"""A child row's own relations must reach an email body.

An email renders over the SERIALIZED record. The email context prefetched the record's
own relations, and `serialize()` — with no field list — deliberately drops a relation at
depth >= 1 rather than pay an N+1 for a path nobody asked for. Between the two, a child
row arrived carrying only its scalars: a sale order line reached the body with no `uom`,
so `{{ line.quantity }}` printed a bare float with no unit and no precision to round to,
while the same line on the PDF printed "2.50 kg".

Fixing it takes BOTH halves, and neither works alone — prefetch the child path so the row
is already in memory, AND name it so the path-aware serializer emits it. Naming paths on
its own is what triggers the very N+1 the drop exists to prevent.

Written against Contact (a contact's child contacts, each with a country) rather than the
sale order that surfaced it: the behaviour under test belongs to core's email context, so
it should not need an app installed to run.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k email_context
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.core.models.email_template import build_render_context


class EmailContextNestedRelationsTest(TestCase):
    """`build_render_context` for a record whose child rows carry their own relations."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Contact = get_model("Contact")
        Country = get_model("Country")

        cls.country = await Country.filter().first()
        if not cls.country:
            cls.country = await Country.create(name="Testland", code="TL")

        cls.parent = await Contact.create(name="Email Context Parent", email="ecp@test.fullfinity")
        cls.child = await Contact.create(
            name="Email Context Child",
            parent=cls.parent.id,
            country=cls.country.id,
        )
        # A second child with NO country: the unset case has to stay distinguishable from
        # the dropped one (see the last test).
        cls.child_no_country = await Contact.create(
            name="Email Context Child No Country",
            parent=cls.parent.id,
        )

    async def _context(self):
        _env, render_ctx, _instance = await build_render_context("Contact", self.parent.id)
        return render_ctx

    def _child_named(self, ctx, name):
        return next((c for c in (ctx.get("contacts") or []) if c.get("name") == name), None)

    async def test_child_relation_reaches_the_body_as_a_full_object(self):
        """The child's own relation arrives serialized, not as an id and not missing."""
        ctx = await self._context()

        children = ctx.get("contacts")
        self.assertTrue(children, "the record's child rows did not reach the email context at all")

        child = self._child_named(ctx, "Email Context Child")
        self.assertIsNotNone(child, "the child row is missing from the email context")
        self.assertIn(
            "country",
            child,
            "a child row's relation was dropped from the email context — a template can "
            "print the child's scalars and nothing else.",
        )
        country = child["country"]
        self.assertIsInstance(
            country,
            dict,
            f"the child's relation arrived as {type(country).__name__} ({country!r}), not a "
            "serialized object, so a template cannot read any attribute off it.",
        )
        self.assertEqual(country.get("id"), self.country.id)
        # A real attribute off the far side — proof the whole row travelled, not just a label.
        self.assertEqual(country.get("name"), self.country.name)

    async def test_top_level_fields_are_not_filtered_away(self):
        """Naming child paths must not narrow the record itself.

        Passing a `fields` list is what lets the child paths through, and that same list is
        applied as a filter at depth 0. If it failed to name everything the record carries,
        every existing email template would quietly lose fields it used to print.
        """
        ctx = await self._context()

        for field in ("id", "name", "email", "display_name"):
            self.assertIn(field, ctx, f"top-level field '{field}' was filtered out of the email context")
        self.assertEqual(ctx["name"], "Email Context Parent")
        self.assertEqual(ctx["email"], "ecp@test.fullfinity")

        # The collection itself still arrives, with both members.
        names = {c.get("name") for c in (ctx.get("contacts") or [])}
        self.assertIn("Email Context Child", names)
        self.assertIn("Email Context Child No Country", names)

    async def test_unset_child_relation_is_none_not_missing(self):
        """A child with the relation unset must still carry the KEY.

        Templates read `line.uom and line.uom.rounding`, which is safe against None but
        RAISES on a missing key — and a raise inside a body aborts the whole send. So the
        difference between "None" and "absent" is the difference between a quantity with no
        unit and no email at all.
        """
        ctx = await self._context()

        child = self._child_named(ctx, "Email Context Child No Country")
        self.assertIsNotNone(child, "the second child row is missing from the email context")
        self.assertIn(
            "country",
            child,
            "a child with the relation unset omitted the key entirely; the template "
            "expression then raises in Jinja instead of reading as empty.",
        )
        self.assertIsNone(child["country"])
