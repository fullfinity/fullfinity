# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The folder tree, its auto-applied tags, and the document lifecycle.

Folders are one self-referential hierarchy (root folders act as workspaces), so
the things worth pinning are the ones that go wrong silently: a `complete_name`
that stops tracking a rename, an `is_restricted` mirror that drifts out of step
with `access_groups` (record rules read the mirror, so drift = a private folder
rendering as public), and the folder default tags that are supposed to land on
every document filed into it.

Run with:
    ./fullfinity-server -c config.yaml test --module documents -k test_document_folders
"""

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.tree import child_of
from fullfinity.engine.testing import TestCase


class FolderTestBase(TestCase):
    async def setUp(self):
        self.Document = get_model("Document")
        self.DocumentFolder = get_model("DocumentFolder")
        self.DocumentTag = get_model("DocumentTag")
        self.DocumentTagCategory = get_model("DocumentTagCategory")

    async def _folder(self, name, parent=None, **vals):
        return (await self.DocumentFolder.create(
            name=name, parent=parent.id if parent else None, **vals
        ))[0]

    async def _reload(self, folder):
        return await self.DocumentFolder.filter(id=folder.id).first()


class TestFolderTree(FolderTestBase):
    async def test_complete_name_is_the_parent_qualified_path(self):
        """Same-named folders under different parents must stay distinguishable —
        `complete_name` is the model's `_name_field`, so this is what every
        picker, breadcrumb and reference shows."""
        legal = await self._folder("Legal")
        contracts = await self._folder("Contracts", parent=legal)
        signed = await self._folder("Signed", parent=contracts)

        self.assertEqual((await self._reload(legal)).complete_name, "Legal")
        self.assertEqual((await self._reload(contracts)).complete_name, "Legal / Contracts")
        self.assertEqual(
            (await self._reload(signed)).complete_name, "Legal / Contracts / Signed"
        )

    async def test_renaming_a_parent_repaths_its_descendants(self):
        """The cascade has to reach grandchildren, not just direct children."""
        legal = await self._folder("Legal")
        contracts = await self._folder("Contracts", parent=legal)
        signed = await self._folder("Signed", parent=contracts)

        await legal.update(name="Legal & Compliance")

        self.assertEqual(
            (await self._reload(contracts)).complete_name, "Legal & Compliance / Contracts"
        )
        self.assertEqual(
            (await self._reload(signed)).complete_name,
            "Legal & Compliance / Contracts / Signed",
        )

    async def test_reparenting_repaths_the_moved_subtree(self):
        legal = await self._folder("Legal")
        finance = await self._folder("Finance")
        contracts = await self._folder("Contracts", parent=legal)
        signed = await self._folder("Signed", parent=contracts)

        await contracts.update(parent=finance.id)

        self.assertEqual((await self._reload(contracts)).complete_name, "Finance / Contracts")
        self.assertEqual(
            (await self._reload(signed)).complete_name, "Finance / Contracts / Signed"
        )

    async def test_a_folder_cannot_be_its_own_parent(self):
        legal = await self._folder("Legal")
        with self.assertRaises(UserError):
            await legal.update(parent=legal.id)

    async def test_a_folder_cannot_be_reparented_under_its_own_descendant(self):
        """The cycle that would orphan a whole subtree from the tree view."""
        legal = await self._folder("Legal")
        contracts = await self._folder("Contracts", parent=legal)
        with self.assertRaises(UserError):
            await legal.update(parent=contracts.id)

    async def test_subtree_query_matches_descendants(self):
        """`parent_path` is the primitive the tree sidebar filters on."""
        legal = await self._folder("Legal")
        contracts = await self._folder("Contracts", parent=legal)
        signed = await self._folder("Signed", parent=contracts)
        unrelated = await self._folder("Marketing")

        matched = await self.DocumentFolder.filter(
            await child_of(self.DocumentFolder, await self._reload(legal))
        ).all()
        ids = {f.id for f in matched}
        self.assertIn(legal.id, ids)
        self.assertIn(contracts.id, ids)
        self.assertIn(signed.id, ids)
        self.assertNotIn(unrelated.id, ids)


class TestFolderAccessMirror(FolderTestBase):
    async def test_unrestricted_by_default(self):
        """Empty access_groups means every Documents user can reach it."""
        folder = await self._folder("Open Folder")
        self.assertFalse((await self._reload(folder)).is_restricted)

    async def test_mirror_follows_access_groups_both_ways(self):
        """Record rules gate on the stored boolean, so it must never lag the M2M —
        a stale `False` silently exposes a restricted folder."""
        Group = get_model("Group")
        group = await Group.filter(identifier="documents_manager").first()
        if not group:
            self.skipTest("documents_manager group not seeded")

        folder = await self._folder("Board Minutes")
        await folder.update(access_groups=[["link", [group.id]]])
        self.assertTrue((await self._reload(folder)).is_restricted)

        await folder.update(access_groups=[["unlink", [group.id]]])
        self.assertFalse(
            (await self._reload(folder)).is_restricted,
            "clearing the last group must un-restrict the folder",
        )


class TestFolderDefaultTags(FolderTestBase):
    async def test_default_tags_land_on_documents_filed_into_the_folder(self):
        confidential = (await self.DocumentTag.create(name="Confidential"))[0]
        legal_tag = (await self.DocumentTag.create(name="Legal"))[0]
        folder = await self._folder(
            "Contracts",
            default_tags=[["link", [confidential.id, legal_tag.id]]],
        )

        doc = (await self.Document.create(name="NDA", folder=folder.id))[0]
        doc = await self.Document.filter(id=doc.id).prefetch_related("tags").first()
        self.assertEqual(
            {t.id for t in doc.tags or []}, {confidential.id, legal_tag.id}
        )

    async def test_a_document_with_no_folder_gets_no_tags(self):
        doc = (await self.Document.create(name="Loose File"))[0]
        doc = await self.Document.filter(id=doc.id).prefetch_related("tags").first()
        self.assertFalse(doc.tags)

    async def test_folder_without_default_tags_is_a_no_op(self):
        folder = await self._folder("Plain")
        doc = (await self.Document.create(name="Plain Doc", folder=folder.id))[0]
        doc = await self.Document.filter(id=doc.id).prefetch_related("tags").first()
        self.assertFalse(doc.tags)


class TestFolderDocumentCount(FolderTestBase):
    async def test_counts_only_live_documents(self):
        """Archiving is the delete path for documents; an archived file must drop
        out of the folder's count rather than inflating it forever."""
        folder = await self._folder("Invoices")
        keep = (await self.Document.create(name="Invoice A", folder=folder.id))[0]
        (await self.Document.create(name="Invoice B", folder=folder.id))[0]

        self.assertEqual((await self._reload(folder)).document_count, 2)

        await keep.update(active=False)
        self.assertEqual((await self._reload(folder)).document_count, 1)

    async def test_documents_in_a_child_folder_are_not_counted_by_the_parent(self):
        parent = await self._folder("Legal")
        child = await self._folder("Contracts", parent=parent)
        await self.Document.create(name="NDA", folder=child.id)

        self.assertEqual((await self._reload(parent)).document_count, 0)
        self.assertEqual((await self._reload(child)).document_count, 1)


class TestTagFacets(FolderTestBase):
    async def test_tags_group_under_a_category(self):
        """Facets are what turn a flat tag cloud into grouped filters."""
        facet = (await self.DocumentTagCategory.create(name="Confidentiality"))[0]
        public = (await self.DocumentTag.create(name="Public", category=facet.id))[0]
        internal = (await self.DocumentTag.create(name="Internal", category=facet.id))[0]

        facet = await self.DocumentTagCategory.filter(id=facet.id).prefetch_related("tags").first()
        self.assertEqual({t.id for t in facet.tags}, {public.id, internal.id})

    async def test_deleting_a_facet_keeps_its_tags(self):
        """SET NULL — losing the grouping must not delete the classification off
        every document that carries it."""
        facet = (await self.DocumentTagCategory.create(name="Department"))[0]
        tag = (await self.DocumentTag.create(name="HR", category=facet.id))[0]

        await facet.delete()

        tag = await self.DocumentTag.filter(id=tag.id).first()
        self.assertIsNotNone(tag, "the tag must outlive its facet")
        self.assertIsNone(tag.category_id)


class TestDocumentLifecycle(FolderTestBase):
    async def test_review_transitions(self):
        doc = (await self.Document.create(name="Policy"))[0]
        self.assertEqual(doc.status, "Draft")

        await doc.action_submit_review()
        self.assertEqual((await self.Document.filter(id=doc.id).first()).status, "In Review")

        await doc.action_validate()
        self.assertEqual((await self.Document.filter(id=doc.id).first()).status, "Validated")

        await doc.action_reset_draft()
        self.assertEqual((await self.Document.filter(id=doc.id).first()).status, "Draft")

    async def test_view_versions_action_is_scoped_to_this_document(self):
        """The button must not open every version in the database."""
        doc = (await self.Document.create(name="Has History"))[0]
        action = await doc.action_view_versions()
        self.assertIn(str(doc.id), str(action.get("global_filter") or action))

    async def test_linked_record_backlink_is_recorded(self):
        """The hub seam: a document filed from a business record references it in
        place rather than copying the bytes."""
        doc = (await self.Document.create(
            name="Filed From Invoice", res_model="FinancialDocument", res_id=42,
        ))[0]
        doc = await self.Document.filter(id=doc.id).first()
        self.assertEqual(doc.res_model, "FinancialDocument")
        self.assertEqual(doc.res_id, 42)
