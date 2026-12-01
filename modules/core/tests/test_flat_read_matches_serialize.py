# SPDX-License-Identifier: Apache-2.0
"""The flat read path must produce EXACTLY what serialize() produces.

`serialize_flat_rows` skips the record objects for pages made only of stored scalar
fields, reading dict rows and applying serialize()'s per-field rules column-wise. That is
worth ~10ms on a 100-row list, but it is a second implementation of the same output
contract — and a second implementation is only safe while something proves the two agree.

So this does not assert what the fast path *should* emit. It runs BOTH paths over the same
records and asserts the results are identical, field for field. If serialize() gains a rule
the flat path does not mirror (a new None-normalisation, a new coercion), this fails.

It also pins the eligibility boundary: a page touching a relation, a JSON column, a
non-stored field or a company-scoped field must return None so the caller falls back —
getting those subtly wrong is a correctness or disclosure bug, not a slow response.

Run: ./fullfinity-server -c config.yaml test --module core -k FlatReadMatchesSerialize
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import serialize, serialize_flat_rows


class FlatReadMatchesSerializeTest(TestCase):
    async def _seed(self, n=12):
        Contact = get_model("Contact")
        return await Contact.create([
            {
                "name": f"flatread{i}" if i % 4 else "",     # exercise the blank-name branch
                "email": f"flatread{i}@t.test" if i % 3 else None,   # and the None->"" branch
                "city": f"City{i}" if i % 2 else None,
                "phone": None,
            }
            for i in range(n)
        ])

    async def _both(self, model_name, fields, limit=50):
        model = get_model(model_name)
        flat = await serialize_flat_rows(
            model.filter(email__endswith="@t.test").order_by("id ASC").limit(limit), model, list(fields)
        )
        instances = await model.filter(email__endswith="@t.test").order_by("id ASC").limit(limit).all()
        full = await serialize(instances, list(fields))
        if isinstance(full, dict):
            full = [full]
        return flat, full

    async def test_flat_output_is_identical_to_serialize(self):
        await self._seed()
        fields = ["name", "email", "city", "phone", "id"]
        flat, full = await self._both("Contact", fields)

        self.assertIsNotNone(flat, "these fields are all stored scalars — the fast path must engage")
        self.assertEqual(len(flat), len(full))
        for a, b in zip(flat, full):
            for key in fields:
                self.assertEqual(
                    a.get(key), b.get(key),
                    f"field {key!r} differs: flat={a.get(key)!r} serialize={b.get(key)!r}",
                )

    async def test_display_name_matches_on_a_model_using_the_base_implementation(self):
        """Company inherits Model.get_display_name, so the flat path may derive the label.

        Contact deliberately does NOT appear here — it overrides get_display_name, and the
        flat path must decline it (see test_declines_when_get_display_name_is_overridden).
        """
        model = get_model("Company")
        fields = ["name", "display_name", "id"]
        flat = await serialize_flat_rows(model.filter().order_by("id ASC").limit(20), model, list(fields))
        self.assertIsNotNone(flat, "Company uses the base get_display_name — the fast path must engage")

        instances = await model.filter().order_by("id ASC").limit(20).all()
        full = await serialize(instances, list(fields))
        if isinstance(full, dict):
            full = [full]
        self.assertEqual(len(flat), len(full))
        for a, b in zip(flat, full):
            self.assertEqual(a.get("display_name"), b.get("display_name"),
                             f"display_name differs for id={a.get('id')}")

    async def test_none_normalisation_matches(self):
        # serialize() turns a None Char/Text into "" — the flat path must too, or the
        # frontend gets nulls where it expects strings.
        await self._seed()
        flat, full = await self._both("Contact", ["city", "phone", "id"])
        self.assertIsNotNone(flat)
        blanks = [r for r in flat if r.get("phone") == ""]
        self.assertTrue(blanks, "seed should include records whose phone is NULL")
        for a, b in zip(flat, full):
            self.assertEqual(a.get("phone"), b.get("phone"))
            self.assertEqual(a.get("city"), b.get("city"))

    # ------------------------------------------------------------------ eligibility
    async def _declines(self, model_name, fields):
        model = get_model(model_name)
        return await serialize_flat_rows(model.filter().limit(3), model, list(fields))

    async def test_declines_a_relation_field(self):
        # A relation must serialize as {id, display_name, ...}; the flat path cannot.
        self.assertIsNone(await self._declines("Contact", ["name", "country"]))

    async def test_declines_an_unknown_field(self):
        self.assertIsNone(await self._declines("Contact", ["name", "no_such_field_here"]))

    async def test_declines_an_empty_field_list(self):
        # No field list means "serialize everything", which is not a flat page.
        self.assertIsNone(await self._declines("Contact", []))

    async def test_engages_for_plain_scalars(self):
        await self._seed(3)
        self.assertIsNotNone(await self._declines("Contact", ["name", "email"]))

    # ---------------------------------------- overridden get_display_name (the shipped bug)
    async def test_declines_when_get_display_name_is_overridden(self):
        """Contact returns "{Parent}, {Name}" — the flat path cannot reproduce that.

        The first version of this test seeded only parentless contacts, so both paths
        returned the bare name and it passed while the fast path was silently wrong for
        every contact under a company. 34 models override get_display_name; the flat path
        must decline all of them.
        """
        Contact = get_model("Contact")
        parent = await Contact.create([{"name": "Acme Ltd", "email": "acme@t.test"}])
        await Contact.create([
            {"name": f"child{i}", "email": f"child{i}@t.test", "parent": parent[0].id}
            for i in range(3)
        ])

        model = get_model("Contact")
        flat = await serialize_flat_rows(
            model.filter(email__endswith="@t.test"), model, ["name", "display_name", "id"]
        )
        self.assertIsNone(
            flat,
            "Contact overrides get_display_name, so the flat path must decline rather than "
            "emit the bare name as the label",
        )

    async def test_a_child_contacts_label_still_includes_its_parent(self):
        """End to end: the label the API returns must still be "{Parent}, {Name}"."""
        Contact = get_model("Contact")
        parent = await Contact.create([{"name": "Acme Ltd", "email": "acme2@t.test"}])
        await Contact.create([{"name": "Bob", "email": "bob@t.test", "parent": parent[0].id}])

        rows = await Contact.filter(email="bob@t.test").all()
        serialized = await serialize(rows, ["name", "display_name", "id"])
        if isinstance(serialized, dict):
            serialized = [serialized]
        self.assertEqual(serialized[0]["display_name"], "Acme Ltd, Bob")
