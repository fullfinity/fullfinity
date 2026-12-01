# SPDX-License-Identifier: Apache-2.0
"""Archiving a record must not null out references TO it.

A ManyToOne/OneToOne FK and the explicit links of a ManyToMany are hard references to a
specific row that still exists — resolving one always finds the target even when it's
archived, and `fetch_related` (single) agrees with `prefetch_related` (bulk). Only a
OneToMany reverse collection hides archived children (list semantics).

Regression for the engine inconsistency where a single `fetch_related` on a M2O/M2M
returned None/empty for an archived target while the bulk prefetch returned it — so the
same record showed its relation in a list view but blank when opened, and code that
inferred "removed" from the None (e.g. preventive-plan generation, company-scoped setting
cleanup) misfired on a mere archive.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class ArchivedRelationResolutionTest(TestCase):
    async def test_m2o_fetch_related_resolves_archived_target(self):
        UoM = get_model("UoM")
        UoMCategory = get_model("UoMCategory")
        cat = await UoMCategory.create(name="Archivable Cat A")
        uom = await UoM.create(name="Unit A", category=cat.id)
        await cat.update(active=False)  # archive the referenced category

        fresh = await UoM.filter(id=uom.id).first()
        await fresh.fetch_related("category")
        self.assertIsNotNone(fresh.category, "archived M2O target must still resolve, not read None")
        self.assertEqual(fresh.category.id, cat.id)

    async def test_m2o_prefetch_agrees_with_single_fetch(self):
        UoM = get_model("UoM")
        UoMCategory = get_model("UoMCategory")
        cat = await UoMCategory.create(name="Archivable Cat B")
        uom = await UoM.create(name="Unit B", category=cat.id)
        await cat.update(active=False)

        fresh = await UoM.filter(id=uom.id).prefetch_related("category").first()
        self.assertIsNotNone(fresh.category)
        self.assertEqual(fresh.category.id, cat.id)

    async def test_m2m_fetch_resolves_archived_member(self):
        Contact = get_model("Contact")
        ContactCategory = get_model("ContactCategory")
        cat = await ContactCategory.create(name="Archivable Contact Cat")
        contact = await Contact.create(name="M2M Holder", categories=[["link", cat.id]])
        await cat.update(active=False)

        fresh = await Contact.filter(id=contact.id).first()
        await fresh.fetch_related("categories")
        ids = [c.id for c in (fresh.categories or [])]
        self.assertIn(cat.id, ids, "archived M2M member must still resolve")

    async def test_o2m_reverse_collection_excludes_archived(self):
        # The deliberate asymmetry: a reverse collection hides archived children (list semantics).
        UoM = get_model("UoM")
        UoMCategory = get_model("UoMCategory")
        cat = await UoMCategory.create(name="Parent Cat")
        keep = await UoM.create(name="Keep Unit", category=cat.id)
        gone = await UoM.create(name="Archived Unit", category=cat.id)
        await gone.update(active=False)

        fresh = await UoMCategory.filter(id=cat.id).first()
        await fresh.fetch_related("uoms")
        ids = [u.id for u in (fresh.uoms or [])]
        self.assertIn(keep.id, ids)
        self.assertNotIn(gone.id, ids, "an archived child must be hidden from the reverse collection")
