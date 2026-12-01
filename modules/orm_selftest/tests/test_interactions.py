# SPDX-License-Identifier: Apache-2.0
"""Features in PAIRS — where the remaining defects live.

Every feature in this module is tested alone elsewhere, and alone they all work. That is
not the same claim as "they work together": each pair below has a seam that only exists
when both are present, and a seam is invisible to a test that exercises one side of it.

The pairs are chosen for a shared mechanism rather than at random — two things that both
write derived values, or both react to a delete, or both rewrite a row the other is reading
through. A pair with nothing in common cannot break in a way its halves would not.

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k interactions
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.Q import Q
from fullfinity.engine.testing import TestCase


class _Base(TestCase):
    async def _hub(self, **vals):
        vals.setdefault("name", "Hub")
        return (await get_model("OrmHub").create(**vals))[0]

    async def _rollup(self, hub, **vals):
        vals.setdefault("name", "Rollup")
        vals["hub"] = hub.id
        return (await get_model("OrmRollup").create(**vals))[0]

    async def _line(self, rollup, amount=0.0, approved=False):
        return (await get_model("OrmRollupLine").create(
            rollup=rollup.id, amount=amount, approved=approved
        ))[0]

    async def _column(self, model_name, record_id, column):
        model = get_model(model_name)
        await model.flush()
        row = await self.env.conn.fetchrow(
            f'SELECT "{column}" FROM "{model._table_name}" WHERE id = $1', record_id
        )
        return row[column] if row else None


class ComputeAndMirrorTest(_Base):
    """A compute and a mirror reading THROUGH the same hop.

    Both derive from `hub`, by different machinery: one runs a method, the other copies a
    value. A single write to the hub has to move both, and a refresh that knows about one
    kind and not the other leaves the record internally inconsistent — two fields on one
    row disagreeing about the same fact.
    """

    async def test_one_write_moves_both_the_compute_and_the_mirror(self):
        hub = await self._hub(name="origin")
        rollup = await self._rollup(hub)

        await hub.update(name="renamed")
        self.assertEqual(await self._column("OrmRollup", rollup.id, "hub_name"), "renamed")
        self.assertEqual(await self._column("OrmRollup", rollup.id, "hub_shout"), "RENAMED")

    async def test_repointing_the_hop_moves_both(self):
        first = await self._hub(name="first")
        second = await self._hub(name="second")
        rollup = await self._rollup(first)

        await rollup.update(hub=second.id)
        self.assertEqual(await self._column("OrmRollup", rollup.id, "hub_name"), "second")
        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "hub_marker"), f"hub:{second.id}"
        )


class AggregateAndComputeTest(_Base):
    """An aggregate and a compute over the SAME collection.

    One is maintained by the database, the other by a Python method, and a single child
    write has to move both. They can disagree — and a disagreement between two views of one
    relation is exactly the failure nobody notices, because each looks plausible alone.
    """

    async def test_a_child_write_moves_both_views_of_the_relation(self):
        rollup = await self._rollup(await self._hub())
        line = await self._line(rollup, amount=4.0)

        self.assertEqual(await self._column("OrmRollup", rollup.id, "line_count"), 1)
        self.assertEqual(await self._column("OrmRollup", rollup.id, "doubled_total"), 8.0)

        await line.update(amount=10.0)
        self.assertEqual(await self._column("OrmRollup", rollup.id, "line_count"), 1)
        self.assertEqual(await self._column("OrmRollup", rollup.id, "doubled_total"), 20.0)

    async def test_deleting_a_child_moves_both(self):
        rollup = await self._rollup(await self._hub())
        keep = await self._line(rollup, amount=1.0)
        drop = await self._line(rollup, amount=9.0)
        await drop.delete()

        self.assertEqual(await self._column("OrmRollup", rollup.id, "line_count"), 1)
        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "doubled_total"),
            2.0,
            "the compute still counts the deleted line while the aggregate does not — two "
            "views of one relation disagreeing",
        )
        self.assertEqual(keep.id, keep.id)


class CascadeDeleteAndAggregateTest(_Base):
    """A cascade delete that removes children an aggregate is counting."""

    async def test_deleting_the_parent_takes_the_children_and_leaves_no_orphan_counts(self):
        hub = await self._hub()
        rollup = await self._rollup(hub)
        await self._line(rollup, amount=5.0)

        await hub.delete()   # CASCADE reaches the rollup, which cascades to its lines
        self.assertIsNone(await get_model("OrmRollup").filter(id=rollup.id).first())
        self.assertEqual(
            await get_model("OrmRollupLine").filter(rollup=rollup.id).count(),
            0,
            "a two-level cascade left orphaned children behind",
        )


class CloneAndDerivedTest(_Base):
    """Duplicate, with derived values on both the copy and its children.

    The copy is a NEW record: its aggregates must count ITS children and its mirrors must
    resolve through ITS hop. Carrying the original's derived values across is the failure —
    the numbers look right because they were right, for a different record.
    """

    async def test_a_clone_recomputes_its_own_aggregate(self):
        hub = await self._hub(name="origin")
        rollup = await self._rollup(hub)
        await self._line(rollup, amount=3.0)
        await self._line(rollup, amount=4.0)

        copy = await rollup.clone()
        copy = copy[0] if not hasattr(copy, "id") else copy
        self.assertEqual(
            await self._column("OrmRollup", copy.id, "line_count"),
            2,
            "the copy's aggregate does not count the copy's own lines",
        )

    async def test_a_clone_fills_its_own_mirror(self):
        hub = await self._hub(name="origin")
        rollup = await self._rollup(hub)
        copy = await rollup.clone()
        copy = copy[0] if not hasattr(copy, "id") else copy
        self.assertEqual(await self._column("OrmRollup", copy.id, "hub_name"), "origin")

    async def test_cloning_does_not_disturb_the_original(self):
        hub = await self._hub()
        rollup = await self._rollup(hub)
        await self._line(rollup, amount=2.0)
        await rollup.clone()
        self.assertEqual(await self._column("OrmRollup", rollup.id, "line_count"), 1)


class ArchiveAndDerivedTest(_Base):
    """An archived record on the far side of a relation.

    Archiving filters a record out of ordinary reads. A mirror or compute reading THROUGH
    one must still resolve — the record exists, it is merely hidden from browsing — or a
    derived value silently empties the moment someone archives an unrelated row.
    """

    async def test_a_mirror_still_resolves_through_an_archived_target(self):
        hub = await self._hub(name="origin", active=True)
        rollup = await self._rollup(hub)
        await hub.update(active=False)
        await hub.update(name="renamed while archived")

        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "hub_name"),
            "renamed while archived",
            "archiving the target broke the hop — a derived value must not depend on "
            "whether the record it reads is visible in a list",
        )

    async def test_archiving_is_reversible_and_the_record_returns(self):
        Archivable = get_model("OrmArchivable")
        record = (await Archivable.create(name="A"))[0]
        await record.update(active=False)
        await record.update(active=True)
        found = {r.id for r in await Archivable.filter(name="A").all()}
        self.assertIn(record.id, found)


class CompanyAndCascadeTest(_Base):
    """A company edge and a cascade moving at once.

    The child takes its company from the parent through a declared path, so moving the
    parent's company is a write that reaches the child WITHOUT touching the child's row —
    the same shape as a mirror, on the axis that decides which entity's books a record
    lands in.
    """

    async def test_moving_the_parents_company_moves_child_and_mirror_together(self):
        first = (await get_model("Company").create(name="Zoo A"))[0]
        second = (await get_model("Company").create(name="Zoo B"))[0]
        hub = await self._hub(name="origin", company=first.id)
        spoke = (await get_model("OrmSpoke").create(name="S", hub=hub.id))[0]
        rollup = await self._rollup(hub)

        await hub.update(company=second.id)
        self.assertEqual(
            await self._column("OrmSpoke", spoke.id, "company_id"),
            second.id,
            "the child's company did not follow its parent",
        )
        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "hub_company_name"),
            "Zoo B",
            "the two-hop mirror and the child's company disagree about the same move",
        )


class TreeAndFilterTest(_Base):
    """The tree primitive with an ordinary filter on top."""

    async def test_a_subtree_filter_composes_with_another_condition(self):
        Node = get_model("OrmNode")
        root = (await Node.create(name="root"))[0]
        keep = (await Node.create(name="keep", parent=root.id))[0]
        skip = (await Node.create(name="skip", parent=root.id))[0]

        found = await Node.filter(
            Q(parent_path__startswith=root.parent_path) & Q(name="keep")
        ).all()
        ids = {n.id for n in found}
        self.assertIn(keep.id, ids)
        self.assertNotIn(skip.id, ids)


class UniqueAndCloneTest(_Base):
    """`unique` and Duplicate, which are in direct tension.

    A clone copies field values; a unique column refuses a duplicate. The engine resolves it
    by never copying a unique value verbatim — otherwise Duplicate would be unusable on any
    model with a code.
    """

    async def test_cloning_does_not_copy_a_unique_value_verbatim(self):
        Flags = get_model("OrmFlags")
        original = (await Flags.create(name="Original", code="UNIQ-CLONE"))[0]
        copy = await original.clone()
        copy = copy[0] if not hasattr(copy, "id") else copy
        self.assertNotEqual(
            copy.code,
            "UNIQ-CLONE",
            "the clone copied a unique value verbatim — the insert can only have "
            "succeeded by luck, and a second clone would collide",
        )


class TransientAndComputeTest(_Base):
    """A wizard's UI effect and its line grid, in one payload.

    Both live entirely in memory and neither can fall back on a row. This is the shape a
    real wizard has, and the one where a value silently resolves to nothing.
    """

    async def test_an_effect_and_a_line_grid_coexist_in_one_payload(self):
        hub = await self._hub(name="acme")
        wizard = await get_model("OrmWizard").new(
            {"name": "W", "quantity": 3.0, "lines": [{"name": "A"}, {"name": "B"}]}, False
        )
        wizard.hub = hub

        wizard, changed = await wizard.trigger_ui_effects("hub")
        self.assertEqual(wizard.hub_label, "ACME")
        self.assertEqual(len(wizard.lines), 2, "the effect discarded the line grid")
        self.assertEqual(await wizard.lines[0].wizard_name, "W")
        self.assertIn("hub_label", changed)
