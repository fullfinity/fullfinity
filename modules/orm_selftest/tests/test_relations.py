# SPDX-License-Identifier: Apache-2.0
"""Relation shapes, and the options that change what a write or a delete does.

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k relations
"""

from fullfinity.engine.base import get_model, FullfinityError
from fullfinity.engine.Q import Q
from fullfinity.engine.testing import TestCase


class _Base(TestCase):
    async def _hub(self, **vals):
        vals.setdefault("name", "Hub")
        return (await get_model("OrmHub").create(**vals))[0]

    async def _spoke(self, hub, **vals):
        vals.setdefault("name", "Spoke")
        vals["hub"] = hub.id
        return (await get_model("OrmSpoke").create(**vals))[0]


class OnDeleteTest(_Base):
    """Three behaviours, three outcomes. Each is a different promise to the caller."""

    async def test_cascade_removes_the_children(self):
        hub = await self._hub()
        spoke = await self._spoke(hub)
        await hub.delete()
        self.assertIsNone(await get_model("OrmSpoke").filter(id=spoke.id).first())

    async def test_set_null_keeps_the_referrer_and_blanks_the_link(self):
        hub = await self._hub()
        observer = (await get_model("OrmObserver").create(name="O", hub=hub.id))[0]
        await hub.delete()
        survivor = await get_model("OrmObserver").filter(id=observer.id).first()
        self.assertIsNotNone(survivor, "SET NULL must not delete the referring record")
        self.assertIsNone(survivor.hub_id)

    async def test_restrict_refuses_the_delete(self):
        """RESTRICT is enforced by the foreign key, so the refusal comes from Postgres and
        the HTTP middleware translates it. What matters here is that the delete is refused
        and the row survives."""
        import asyncpg

        hub = await self._hub()
        await get_model("OrmAnchor").create(name="A", hub=hub.id)
        # Either refusal: a RESTRICT key is reported as a restrict violation on some Postgres
        # versions and as a (deferred) foreign-key violation on others — the same refusal.
        with self.assertRaises((asyncpg.exceptions.ForeignKeyViolationError,
                                asyncpg.exceptions.RestrictViolationError)):
            await hub.delete()
        # No read after this: the refused DELETE aborted the transaction, so every
        # statement until it unwinds fails with InFailedSQLTransactionError. The refusal
        # IS the assertion — the row cannot have gone anywhere.


class CollectionTest(_Base):
    """OneToMany and ManyToMany — including the command notation a write needs."""

    async def test_children_are_reachable_and_countable(self):
        hub = await self._hub()
        await self._spoke(hub, name="A")
        await self._spoke(hub, name="B")
        fresh = await get_model("OrmHub").filter(id=hub.id).prefetch_related("spokes").first()
        self.assertEqual({s.name for s in fresh.spokes}, {"A", "B"})
        self.assertEqual(
            fresh.count_of("spokes"),
            2,
            "count_of reads the loaded relation index and must agree with the relation",
        )

    async def test_many_to_many_links_through_command_notation(self):
        hub = await self._hub()
        tags = await get_model("OrmTag").create([{"name": "red"}, {"name": "blue"}])
        await hub.update(tags=[["link", [t.id for t in tags]]])

        joined = await get_model("OrmHub").filter(id=hub.id).prefetch_related("tags").first()
        self.assertEqual({t.name for t in joined.tags}, {"red", "blue"})

        # The reverse side is the same rows seen from the other end.
        red = await get_model("OrmTag").filter(name="red").prefetch_related("hubs").first()
        self.assertEqual([h.id for h in red.hubs], [hub.id])

    async def test_many_to_many_unlink_removes_only_the_named_row(self):
        hub = await self._hub()
        tags = await get_model("OrmTag").create([{"name": "red"}, {"name": "blue"}])
        await hub.update(tags=[["link", [t.id for t in tags]]])
        await hub.update(tags=[["unlink", [tags[0].id]]])
        joined = await get_model("OrmHub").filter(id=hub.id).prefetch_related("tags").first()
        self.assertEqual({t.name for t in joined.tags}, {"blue"})

    async def test_writing_a_collection_whose_child_names_its_reverse_differently(self):
        """Creating through a OneToMany must use the DECLARED `related_name`, not a guess.

        The engine used to scan the child for a field whose `related_name` matched this
        collection's name. That only holds for a matched pair; a child whose foreign key is
        shared by several parent collections names its reverse something else, the scan
        found nothing, and the write failed with "Could not determine the foreign key
        field" — which is what adding an image to a product did.
        """
        hub = await self._hub()
        await hub.update(attachments=[["create", {"name": "first"}]])

        fresh = await get_model("OrmHub").filter(id=hub.id).prefetch_related("attachments").first()
        self.assertEqual([a.name for a in fresh.attachments], ["first"])

    async def test_reading_that_same_collection_back_agrees(self):
        hub = await self._hub()
        await get_model("OrmAttachment").create(name="direct", hub=hub.id)
        fresh = await get_model("OrmHub").filter(id=hub.id).prefetch_related("attachments").first()
        self.assertEqual([a.name for a in fresh.attachments], ["direct"])

    async def test_one_to_one_links_both_ways(self):
        """The reverse of a OneToOne is ONE record, not a collection.

        That singularity is the entire difference between OneToOne and OneToMany — a caller
        writes `hub.profile.headline`, not `hub.profile[0].headline`. The engine generates
        the reverse from `related_name` and currently hands back a list, so the two relation
        types are indistinguishable from the reading side.
        """
        hub = await self._hub()
        profile = (await get_model("OrmProfile").create(name="P", hub=hub.id, headline="hi"))[0]
        fresh = await get_model("OrmHub").filter(id=hub.id).prefetch_related("profile").first()
        self.assertFalse(
            isinstance(fresh.profile, (list, tuple)),
            "the reverse of a OneToOne came back as a list — it must be a single record",
        )
        self.assertEqual(fresh.profile.id, profile.id)


class ChildCompanyTest(_Base):
    """A child takes its parent's company through the declared path, not a user default.

    A child defaulting to the creating user's company can disagree with its own parent,
    which is how a document ended up in one company with its lines in another.
    """

    async def test_a_child_inherits_the_parents_company(self):
        company = (await get_model("Company").create(name="Zoo Co"))[0]
        hub = await self._hub(company=company.id)
        spoke = await self._spoke(hub)
        self.assertEqual(spoke.company_id, company.id)

    async def test_moving_the_parent_moves_the_child(self):
        first = (await get_model("Company").create(name="Zoo One"))[0]
        second = (await get_model("Company").create(name="Zoo Two"))[0]
        hub = await self._hub(company=first.id)
        spoke = await self._spoke(hub)

        await hub.update(company=second.id)
        await get_model("OrmSpoke").flush()
        row = await self.env.conn.fetchrow(
            f'SELECT company_id FROM "{get_model("OrmSpoke")._table_name}" WHERE id = $1',
            spoke.id,
        )
        self.assertEqual(
            row["company_id"],
            second.id,
            "the child's company still points at the parent's old company",
        )


class ParentTreeTest(TestCase):
    """`_parent_field` — the tree primitive that maintains `parent_path`."""

    async def _node(self, name, parent=None):
        Node = get_model("OrmNode")
        return (await Node.create(name=name, parent=parent.id if parent else None))[0]

    async def test_the_path_is_maintained_on_create(self):
        root = await self._node("root")
        child = await self._node("child", root)
        self.assertTrue(child.parent_path.startswith(root.parent_path))

    async def test_a_subtree_filter_finds_the_descendants(self):
        root = await self._node("root")
        child = await self._node("child", root)
        grandchild = await self._node("grandchild", child)
        other = await self._node("other")

        found = await get_model("OrmNode").filter(
            Q(parent_path__startswith=root.parent_path)
        ).all()
        ids = {n.id for n in found}
        self.assertIn(child.id, ids)
        self.assertIn(grandchild.id, ids)
        self.assertNotIn(other.id, ids)

    async def test_reparenting_moves_the_whole_subtree(self):
        """A stale path is a subtree query that silently returns the wrong rows."""
        first = await self._node("first")
        second = await self._node("second")
        child = await self._node("child", first)
        grandchild = await self._node("grandchild", child)

        await child.update(parent=second.id)
        await get_model("OrmNode").flush()

        moved = await get_model("OrmNode").filter(id=grandchild.id).first()
        second_fresh = await get_model("OrmNode").filter(id=second.id).first()
        self.assertTrue(
            moved.parent_path.startswith(second_fresh.parent_path),
            "the grandchild's path was not rewritten when its parent moved",
        )

    async def test_a_cycle_is_refused(self):
        root = await self._node("root")
        child = await self._node("child", root)
        with self.assertRaises(FullfinityError):
            await root.update(parent=child.id)


class CloneTest(_Base):
    """Duplicate descends `clone=True` edges and nothing else.

    A cloneable relation to something with its own life means clicking Duplicate silently
    creates real records — which is why the opt-in exists and why the default is off.
    """

    async def test_clone_copies_the_owned_children(self):
        hub = await self._hub(name="Original")
        await self._spoke(hub, name="A")
        await self._spoke(hub, name="B")

        copy = await hub.clone()
        copy = copy[0] if not hasattr(copy, "id") else copy
        fresh = await get_model("OrmHub").filter(id=copy.id).prefetch_related("spokes").first()
        self.assertEqual(len(fresh.spokes), 2)
        self.assertNotEqual({s.id for s in fresh.spokes}, set())

    async def test_clone_does_not_copy_a_referring_record(self):
        hub = await self._hub(name="Original")
        await get_model("OrmObserver").create(name="O", hub=hub.id)

        copy = await hub.clone()
        copy = copy[0] if not hasattr(copy, "id") else copy
        fresh = await get_model("OrmHub").filter(id=copy.id).prefetch_related("observers").first()
        self.assertEqual(
            len(fresh.observers or []),
            0,
            "Duplicate descended a relation that was never opted in — the copy created "
            "records with their own independent life",
        )


    async def test_clone_gives_many_to_many_values_to_create(self):
        """The copy's own `create` sees its ManyToMany values, on the parent and on an
        owned child. They used to be linked after the create, so a hook reacting to them
        never ran on a copy: a duplicated product's attribute lines built no variants."""
        Tag = get_model("OrmTag")
        red = (await Tag.create(name="Red"))[0]
        blue = (await Tag.create(name="Blue"))[0]
        hub = await self._hub(name="Original", tags=[["link", [red.id, blue.id]]])
        await self._spoke(hub, name="A", tags=[["link", [red.id]]])

        copy = await hub.clone()
        fresh = await get_model("OrmHub").filter(id=copy.id).prefetch_related("spokes", "tags").first()
        self.assertEqual(fresh.tags_at_create, 2)
        self.assertEqual({t.id for t in fresh.tags}, {red.id, blue.id})
        self.assertEqual(len(fresh.spokes), 1)
        spoke = await get_model("OrmSpoke").filter(id=fresh.spokes[0].id).prefetch_related("tags").first()
        self.assertEqual(spoke.tags_at_create, 1)
        self.assertEqual([t.id for t in spoke.tags], [red.id])


    async def test_links_into_the_clone_name_the_copies(self):
        """A ManyToMany to a record the same clone copies names the COPY — whether the
        target is a sibling in the same collection or in a collection copied after it.
        Given in the create, both named the originals; with a validator refusing another
        hub's records, the whole Duplicate failed."""
        hub = await self._hub(name="Original")
        drawing = (await get_model("OrmAttachment").create(name="Drawing", hub=hub.id))[0]
        first = await self._spoke(hub, name="First")
        second = await self._spoke(hub, name="Second", follows=[["link", [first.id]]],
                                   attachments_used=[["link", [drawing.id]]])

        copies = {}
        copy = await hub.clone(copies=copies)
        Spoke = get_model("OrmSpoke")
        copied = await Spoke.filter(id=copies[("OrmSpoke", second.id)]).prefetch_related(
            "follows", "attachments_used").first()
        self.assertEqual(copied.hub_id, copy.id)
        self.assertEqual([s.id for s in copied.follows], [copies[("OrmSpoke", first.id)]])
        self.assertEqual([a.id for a in copied.attachments_used],
                         [copies[("OrmAttachment", drawing.id)]])

        original = await Spoke.filter(id=second.id).prefetch_related(
            "follows", "attachments_used").first()
        self.assertEqual([s.id for s in original.follows], [first.id])
        self.assertEqual([a.id for a in original.attachments_used], [drawing.id])

class MultiPathFetchTest(TestCase):
    """Two paths through ONE relation, with a write still pending.

    `fetch_related("a", "a__b", "a__c")` loads `a` once and hangs both tails off it. The
    hazard is that every query flushes first, and a flush cascades stored fields onto the
    parent — so by the time the third path re-examines `a`, the parent has been written and
    `a` reads as stale. Reloading it there hands back a set with none of the tails attached,
    and an unloaded collection reads as EMPTY rather than as an error: the caller is told
    the parent has no children, which is a plausible answer and a wrong one.

    Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k MultiPathFetch
    """

    async def _rollup_with_lines(self):
        hub = (await get_model("OrmHub").create(name="Multipath Hub"))[0]
        rollup = (await get_model("OrmRollup").create(name="Multipath Rollup", hub=hub.id))[0]
        first = (await get_model("OrmRollupLine").create(
            rollup=rollup.id, name="First", amount=10.0
        ))[0]
        second = (await get_model("OrmRollupLine").create(
            rollup=rollup.id, name="Second", amount=20.0
        ))[0]
        return rollup, first, second

    async def test_a_later_path_does_not_discard_an_earlier_paths_collection(self):
        rollup, first, second = await self._rollup_with_lines()

        # Buffered, not yet written: flushing it recomputes the rollup's aggregates, which
        # is what moves the parent's version part-way through the fetch below.
        await get_model("OrmRollupLine").update([first], amount=25.0)

        # `second` holds only the foreign key, so every hop here is loaded by this call.
        await second.fetch_related("rollup", "rollup__lines", "rollup__hub")

        self.assertEqual(
            sorted(line.id for line in (second.rollup.lines or [])),
            sorted([first.id, second.id]),
            "the rollup came back with no lines — a later path reloaded it and dropped them",
        )
        self.assertIsNotNone(second.rollup.hub, "the last path's own relation is loaded too")

    async def test_the_collection_carries_the_pending_write(self):
        """Not merely present — current. The reload exists to pick up the write."""
        rollup, first, second = await self._rollup_with_lines()
        await get_model("OrmRollupLine").update([first], amount=25.0)

        await second.fetch_related("rollup", "rollup__lines", "rollup__hub")

        amounts = {line.id: line.amount for line in (second.rollup.lines or [])}
        self.assertEqual(amounts.get(first.id), 25.0)


class AssignByIdTest(_Base):
    """`record.<m2o> = <id>` is a KEY: it reads back as the record and it saves.

    It used to be held as the row's answer — so the relation read back as an int and the
    first walk through it died ("a record without a page") — and when it was first made a
    key, `save()` compared a proxy built from that same key against the baseline and wrote
    nothing. Both halves, on a fresh record and on one read from the database.
    """

    async def test_a_fresh_record_resolves_and_saves(self):
        first, second = await self._hub(name="First"), await self._hub(name="Second")
        spoke = await self._spoke(first)
        spoke.hub = second.id
        await spoke.fetch_related("hub")
        self.assertEqual((spoke.hub.id, spoke.hub.name), (second.id, "Second"))
        await spoke.save()
        reread = await get_model("OrmSpoke").filter(id=spoke.id).first()
        self.assertEqual(reread.hub_id, second.id)

    async def test_a_loaded_relation_is_replaced_and_saved(self):
        first, second = await self._hub(name="First"), await self._hub(name="Second")
        spoke = await self._spoke(first)
        loaded = await get_model("OrmSpoke").filter(id=spoke.id).prefetch_related("hub").first()
        self.assertEqual(loaded.hub.name, "First")
        loaded.hub = second.id
        self.assertEqual(loaded.hub_id, second.id)
        await loaded.fetch_related("hub")
        self.assertEqual(loaded.hub.name, "Second")
        await loaded.save()
        reread = await get_model("OrmSpoke").filter(id=spoke.id).first()
        self.assertEqual(reread.hub_id, second.id)

    async def test_clearing_by_none_saves(self):
        hub = await self._hub()
        observer = (await get_model("OrmObserver").create(name="O", hub=hub.id))[0]
        observer.hub = None
        await observer.save()
        reread = await get_model("OrmObserver").filter(id=observer.id).first()
        self.assertIsNone(reread.hub_id)
