# SPDX-License-Identifier: Apache-2.0
"""Engine guards: an unfetched relation (LazyRelation) must never become a
footgun in ordinary app code.

A relation that isn't hydrated reads back as a LazyRelation proxy. Two places
used to punish developers for that — they had to defensively prefetch before
touching a relation, e.g. in a ui_effect:

    if product and product.uom:
        self.uom = product.uom          # <- product.uom may be a LazyRelation

1. Assigning that proxy to another M2O raised ORMError ("Expected an instance
   of ... or int").
2. If the proxy reached serialize() it was emitted verbatim — not
   JSON-serializable, and raised "Field 'x' on Y not fetched" on first access.

Both are now handled by the engine: assignment stores the FK id, and serialize
resolves the relation to {id, display_name, ...} (what a combo needs to render
its label). App code can assign and serialize relations without ceremony.
"""

import json

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.models import LazyRelation


class LazyRelationEngineTest(TestCase):
    async def _uom_with_unhydrated_category(self):
        UoM = get_model("UoM")
        UoMCategory = get_model("UoMCategory")
        category = await UoMCategory.create(name="Repro Category")
        uom = await UoM.create(name="Repro Unit", category=category.id)

        # Reload and force the unhydrated-but-known-FK state: the category FK is
        # in _data and marked fetched, so attribute access yields a LazyRelation.
        fresh = await UoM.filter(id=uom.id).first()
        fresh._data["category"] = category.id
        fresh._fetched_fields.add("category")
        return fresh, category

    async def test_serialize_resolves_unhydrated_m2o_with_label(self):
        """serialize() must resolve an unhydrated M2O to a labelled object,
        never emit a LazyRelation (which breaks JSON / blows up on access)."""
        uom, category = await self._uom_with_unhydrated_category()
        self.assertTrue(isinstance(uom.__getattribute__("category"), LazyRelation))

        result = await serialize_one(uom, ["id", "name", "category"])
        json.dumps(result)  # must not raise

        self.assertIsInstance(result.get("category"), dict)
        self.assertEqual(result["category"]["id"], category.id)
        self.assertEqual(result["category"].get("display_name"), category.display_name)

    async def test_serialize_list_with_unhydrated_m2o(self):
        """The real-world crash path: serializing a LIST where each row has an
        unhydrated M2O. Resolving it fetches into _data, which must not break the
        field-iteration ('dictionary changed size during iteration')."""
        UoM = get_model("UoM")
        UoMCategory = get_model("UoMCategory")
        category = await UoMCategory.create(name="List Category")
        rows = []
        for i in range(3):
            uom = await UoM.create(name=f"List Unit {i}", category=category.id)
            fresh = await UoM.filter(id=uom.id).first()
            fresh._data["category"] = category.id
            fresh._fetched_fields.add("category")
            rows.append(fresh)

        result = await serialize_one(rows, ["id", "name", "category"])
        json.dumps(result)  # must not raise
        self.assertEqual(len(result), 3)
        for row in result:
            self.assertIsInstance(row.get("category"), dict)
            self.assertEqual(row["category"]["id"], category.id)
            self.assertTrue(row["category"].get("display_name"))

    async def test_assign_lazy_relation_stores_fk(self):
        """Assigning one record's unfetched relation to another M2O must store
        the FK id, not raise ORMError on the proxy."""
        UoM = get_model("UoM")
        source, category = await self._uom_with_unhydrated_category()
        lazy = source.__getattribute__("category")
        self.assertTrue(isinstance(lazy, LazyRelation))

        target = await UoM.create(name="Target Unit")
        target.category = lazy  # must not raise

        # Stored as the FK id, and resolves to the right record.
        self.assertEqual(target._data.get("category"), category.id)
        resolved = await target.category
        self.assertEqual(resolved.id, category.id)

    async def test_full_serialize_does_not_fetch_unhydrated_m2o(self):
        """With no explicit field list (full serialize), an unhydrated M2O must
        degrade to its FK id WITHOUT triggering a per-row fetch (no N+1)."""
        uom, category = await self._uom_with_unhydrated_category()
        self.assertTrue(isinstance(uom.__getattribute__("category"), LazyRelation))

        result = await serialize_one(uom, [])  # empty fields => full serialize
        json.dumps(result)
        # Emitted as the bare FK id, and the relation was never fetched.
        self.assertEqual(result.get("category"), category.id)
        self.assertIsInstance(uom._data.get("category"), int)

    async def test_unrequested_unhydrated_m2o_not_fetched(self):
        """A relation the caller did not request is neither emitted nor fetched."""
        uom, category = await self._uom_with_unhydrated_category()
        result = await serialize_one(uom, ["id", "name"])
        self.assertNotIn("category", result)
        self.assertIsInstance(uom._data.get("category"), int)  # untouched

    async def test_create_with_lazy_relation_persists_fk(self):
        """Passing an unfetched M2O (LazyRelation) straight into create() must persist
        its FK id, not silently write NULL. This was the root cause of return lines
        landing with an empty product: `line.product_variant` (unfetched) was handed to
        create() and to_db_value dropped it to NULL."""
        uom, category = await self._uom_with_unhydrated_category()
        lazy = uom.__getattribute__("category")
        self.assertTrue(isinstance(lazy, LazyRelation))

        UoM = get_model("UoM")
        created = await UoM.create(name="Created From Lazy M2O", category=lazy)

        fresh = await UoM.filter(id=created.id).first()
        resolved = await fresh.category
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.id, category.id)

    async def test_assign_unfetched_collection_raises(self):
        """A collection can't be resolved synchronously, so assigning an
        unfetched O2M/M2M proxy must fail loudly (not silently store the proxy)."""
        from fullfinity.engine.context import env_ctx
        from fullfinity.engine.exceptions import ORMError

        Contact = get_model("Contact")
        ContactCategory = get_model("ContactCategory")
        env = env_ctx.get()

        cat = await ContactCategory.create(name="Repro Contact Cat")
        src = await Contact.create(name="Src", categories=[["link", cat.id]])
        env.invalidate_cached("Contact", src.id)
        fresh = await Contact.filter(id=src.id).first()
        fresh._data.pop("categories", None)
        fresh._fetched_fields.discard("categories")
        lazy = fresh.__getattribute__("categories")
        self.assertTrue(isinstance(lazy, LazyRelation))

        target = await Contact.create(name="Tgt")
        with self.assertRaises(ORMError):
            target.categories = lazy


async def serialize_one(instance, fields):
    from fullfinity.engine.utils import serialize

    return await serialize(instance, fields)
