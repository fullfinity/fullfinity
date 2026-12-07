# SPDX-License-Identifier: Apache-2.0
"""Derived values must follow the write that moved them — in memory AND on disk.

A derived value is wrong whenever the engine fails to NOTICE a write it should have
followed, and nothing raises when that happens: the value simply keeps its previous answer
everywhere, so every later read agrees with it. That is why each test here checks the row
as well as the record. The Boolean-mirror defect was wrong in Postgres too, and a test that
only re-read through the ORM would have agreed with it.

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k computes
"""

from fullfinity.engine.base import AccessError, UserError, ValidationError, get_model
from fullfinity.engine.testing import TestCase


class _Base(TestCase):
    async def _hub(self, **vals):
        Hub = get_model("OrmHub")
        vals.setdefault("name", "Hub")
        return (await Hub.create(**vals))[0]

    async def _rollup(self, hub, **vals):
        Rollup = get_model("OrmRollup")
        vals.setdefault("name", "Rollup")
        vals["hub"] = hub.id
        return (await Rollup.create(**vals))[0]

    async def _column(self, model_name, record_id, column):
        """The value Postgres holds, with the ORM entirely out of the way.

        A stale derived value is stale in the row as well, so re-reading through the ORM
        can agree with the bug. Only the raw column can say otherwise.
        """
        await get_model(model_name).flush()
        model = get_model(model_name)
        row = await self.env.conn.fetchrow(
            f'SELECT "{column}" FROM "{model._table_name}" WHERE id = $1', record_id
        )
        return row[column] if row else None


class OrmMirrorTest(_Base):
    """`related_field` mirrors — a stored copy of a value that lives somewhere else."""

    async def test_a_char_mirror_is_filled_at_create(self):
        hub = await self._hub(name="Origin")
        rollup = await self._rollup(hub)
        self.assertEqual(rollup.hub_name, "Origin")
        self.assertEqual(await self._column("OrmRollup", rollup.id, "hub_name"), "Origin")

    async def test_a_char_mirror_follows_an_edit_to_the_target(self):
        hub = await self._hub(name="Origin")
        rollup = await self._rollup(hub)
        await hub.update(name="Renamed")
        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "hub_name"),
            "Renamed",
            "the mirror still holds the old name on disk — the write to the hub was not "
            "followed through the hop",
        )

    async def test_a_boolean_mirror_follows_an_edit_to_the_target(self):
        """The one that shipped.

        Refreshing a mirror was skipped whenever it already held a value, on the reasoning
        that a stale one reads as null. True of every type except a NOT NULL Boolean, whose
        "empty" IS `False` — so a Boolean mirror was never refreshed at all.
        """
        hub = await self._hub(name="Origin", active=True)
        rollup = await self._rollup(hub)
        self.assertTrue(rollup.hub_active)

        await hub.update(active=False)
        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "hub_active"),
            False,
            "a Boolean mirror did not follow its target — `False` is a real value, not an "
            "empty slot, so a fill-only-if-empty refresh can never move it",
        )

        # And back, so the test cannot pass by the mirror simply defaulting to False.
        await hub.update(active=True)
        self.assertEqual(await self._column("OrmRollup", rollup.id, "hub_active"), True)

    async def test_parent_change_refreshes_every_child_mirror(self):
        """EVERY child, not the last one.

        The refresh loop's body once sat one indent outside its `for`, so it ran once,
        after the loop, for whichever child came last — a confirmed order kept `order_state`
        at "Quote" on all its lines but one, and every rule keyed on the mirror (locks,
        `_controlled_edits`) answered for the wrong state. Every other test in this class
        has exactly ONE child, which is how it went unseen; this one has three.
        """
        hub = await self._hub(name="Origin")
        rollups = [await self._rollup(hub, name=f"R{i}") for i in range(3)]
        await hub.update(name="Renamed")
        for rollup in rollups:
            self.assertEqual(
                await self._column("OrmRollup", rollup.id, "hub_name"),
                "Renamed",
                f"{rollup.name} kept the old name on disk — only one child was refreshed",
            )

    async def test_a_two_hop_mirror_follows_the_middle_link(self):
        """Nothing writes to either END of the path — the link in the middle moves."""
        Company = get_model("Company")
        first = (await Company.create(name="First Co"))[0]
        second = (await Company.create(name="Second Co"))[0]

        hub = await self._hub(name="Origin", company=first.id)
        rollup = await self._rollup(hub)
        self.assertEqual(rollup.hub_company_name, "First Co")

        await hub.update(company=second.id)
        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "hub_company_name"),
            "Second Co",
            "moving the middle hop left the two-hop mirror pointing at the old company",
        )

    async def test_two_mirrors_over_overlapping_paths_both_refresh(self):
        """One mirror's path EXTENDS another's, which is ordinary — eleven shipped models
        do it (`product` = `product_variant__product` beside `tracking` =
        `product_variant__product__tracking`).

        The shorter one used to displace the longer one's refresh: a non-stored mirror was
        queued for a database write it can never receive, because it owns no column, and
        the real entry lost its place. The stored mirror then kept a stale value in the ROW,
        which is why this checks the column and not the record.
        """
        Company = get_model("Company")
        first = (await Company.create(name="Overlap A"))[0]
        second = (await Company.create(name="Overlap B"))[0]

        hub = await self._hub(name="Origin", company=first.id)
        rollup = await self._rollup(hub)

        await hub.update(company=second.id)
        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "hub_company_name"),
            "Overlap B",
            "the longer mirror was displaced by the one whose path it extends",
        )

    async def test_an_unstored_mirror_reads_through_every_time(self):
        """Read the same way however the record was obtained.

        A non-stored mirror owns no column, so create used to hand one back as an
        unresolved proxy while the same field after a load read as a plain value.
        """
        hub = await self._hub(name="Origin", reference="REF-1")
        rollup = await self._rollup(hub)
        self.assertEqual(rollup.hub_reference, "REF-1")
        await hub.update(reference="REF-2")
        fresh = await get_model("OrmRollup").filter(id=rollup.id).first()
        self.assertEqual(fresh.hub_reference, "REF-2")


class OrmAggregateTest(_Base):
    """`aggregate=` fields — a count or sum the database maintains over a relation."""

    async def _line(self, rollup, amount=0.0, approved=False, name="L"):
        Line = get_model("OrmRollupLine")
        return (await Line.create(rollup=rollup.id, name=name, amount=amount, approved=approved))[0]

    async def test_count_starts_at_zero_and_follows_adds_and_deletes(self):
        rollup = await self._rollup(await self._hub())
        self.assertEqual(rollup.line_count, 0)

        first = await self._line(rollup, amount=5.0)
        await self._line(rollup, amount=7.0)
        self.assertEqual(await self._column("OrmRollup", rollup.id, "line_count"), 2)

        await first.delete()
        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "line_count"),
            1,
            "deleting a child did not move the count — a delete is a write to the parent's "
            "aggregate exactly as a create is",
        )

    async def test_a_filtered_count_counts_only_matching_children(self):
        rollup = await self._rollup(await self._hub())
        await self._line(rollup, approved=True)
        line = await self._line(rollup, approved=False)
        self.assertEqual(await self._column("OrmRollup", rollup.id, "approved_count"), 1)

        # Flipping the FILTERED field, not the relation, must move it.
        await line.update(approved=True)
        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "approved_count"),
            2,
            "a filtered aggregate did not follow a write to the field its filter reads",
        )

    async def test_a_sum_follows_an_amount_change(self):
        rollup = await self._rollup(await self._hub())
        line = await self._line(rollup, amount=5.0)
        await self._line(rollup, amount=7.0)
        self.assertEqual(await self._column("OrmRollup", rollup.id, "line_total"), 12.0)

        await line.update(amount=1.0)
        self.assertEqual(await self._column("OrmRollup", rollup.id, "line_total"), 8.0)


class OrmComputeCascadeTest(_Base):
    """`calculate=` fields — the dependency graph, over each kind of dependency."""

    async def test_a_collection_compute_follows_a_line_write(self):
        rollup = await self._rollup(await self._hub())
        Line = get_model("OrmRollupLine")
        line = (await Line.create(rollup=rollup.id, amount=4.0))[0]
        self.assertEqual(await self._column("OrmRollup", rollup.id, "doubled_total"), 8.0)

        await line.update(amount=10.0)
        self.assertEqual(await self._column("OrmRollup", rollup.id, "doubled_total"), 20.0)

    async def test_a_to_one_compute_follows_a_relation_move(self):
        """The cascade-map defect.

        Change detection compared the COLUMN spelling (`hub_id`) against a dependency map
        keyed by FIELD name (`hub`), so writing any to-one registered as no trigger at all
        — for every model in the tree, not just this one.
        """
        first, second = await self._hub(name="First"), await self._hub(name="Second")
        rollup = await self._rollup(first)
        self.assertEqual(rollup.hub_marker, f"hub:{first.id}")

        await rollup.update(hub=second.id)
        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "hub_marker"),
            f"hub:{second.id}",
            "writing a ManyToOne fired no recompute — the dependency is declared on the "
            "field name and the change was reported under the column name",
        )

    async def test_a_hop_compute_follows_an_edit_to_the_target(self):
        hub = await self._hub(name="quiet")
        rollup = await self._rollup(hub)
        self.assertEqual(rollup.hub_shout, "QUIET")

        await hub.update(name="loud")
        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "hub_shout"),
            "LOUD",
            "editing the hub did not recompute a field that depends on `hub__name` — "
            "nothing wrote to the rollup's own row, which is exactly the case a "
            "same-record dependency check misses",
        )

    async def test_an_unstored_compute_has_no_column_and_recomputes_per_read(self):
        import inspect

        rollup = await self._rollup(await self._hub(), name="alpha")
        await rollup.update(name="beta")
        fresh = await get_model("OrmRollup").filter(id=rollup.id).first()

        # The SAME field must read the same way however the record was obtained. Today it
        # does not: straight out of create() this is an unresolved LazyRelation, and after
        # a load it is a plain string — so no caller can write `record.live_label` and have
        # it work in both places, and which one they get depends on how the record reached
        # them. A load hydrates non-stored computes; create leaves them lazy.
        self.assertFalse(
            inspect.isawaitable(rollup.live_label),
            "a non-stored compute read straight from create() is an unresolved proxy, "
            "while the same field after a load is a plain value",
        )
        self.assertFalse(inspect.isawaitable(fresh.live_label))
        self.assertEqual(fresh.live_label, "<beta>")

        model = get_model("OrmRollup")
        exists = await self.env.conn.fetchval(
            "SELECT COUNT(*) FROM information_schema.columns "
            "WHERE table_name = $1 AND column_name = $2",
            model._table_name,
            "live_label",
        )
        self.assertEqual(exists, 0, "a store=False field must not have a column")


class OrmEditableComputeTest(_Base):
    """A stored compute declared `readonly=False`: derived when the caller is silent,
    the caller's value when they are not.

    `create()` receives what the caller asked for, and a value the API accepted must not be
    replaced by a derivation. Create has TWO compute paths — precomputed into the INSERT,
    and recomputed after it when the payload carries children — so each is pinned.
    """

    async def test_derived_when_not_supplied(self):
        hub = await self._hub(name="Origin")
        rollup = await self._rollup(hub)
        self.assertEqual(rollup.hub_default_note, "from:Origin")
        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "hub_default_note"), "from:Origin"
        )

    async def test_a_supplied_value_survives_create(self):
        hub = await self._hub(name="Origin")
        rollup = await self._rollup(hub, hub_default_note="Typed")
        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "hub_default_note"),
            "Typed",
            "create() replaced the caller's value with the derived one (precomputed path)",
        )
        self.assertEqual(rollup.hub_default_note, "Typed")

    async def test_a_supplied_value_survives_create_with_children(self):
        hub = await self._hub(name="Origin")
        rollup = await self._rollup(
            hub,
            hub_default_note="Typed",
            lines=[["create", {"name": "L1", "amount": 1.0}]],
        )
        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "hub_default_note"),
            "Typed",
            "create() replaced the caller's value with the derived one (post-insert path)",
        )
        self.assertEqual(rollup.hub_default_note, "Typed")

    async def test_a_bulk_create_keeps_each_rows_own_answer(self):
        hub = await self._hub(name="Origin")
        typed, derived = await get_model("OrmRollup").create(
            [
                {"name": "A", "hub": hub.id, "hub_default_note": "Typed"},
                {"name": "B", "hub": hub.id},
            ]
        )
        self.assertEqual(await self._column("OrmRollup", typed.id, "hub_default_note"), "Typed")
        self.assertEqual(
            await self._column("OrmRollup", derived.id, "hub_default_note"), "from:Origin"
        )

    async def test_a_direct_edit_is_kept(self):
        rollup = await self._rollup(await self._hub(name="Origin"))
        await rollup.update(hub_default_note="Edited")
        self.assertEqual(rollup.hub_default_note, "Edited")
        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "hub_default_note"), "Edited"
        )

    async def test_an_unrelated_write_keeps_the_edit(self):
        """The recompute after a write re-runs the model's stored computes as a batch. An
        edit is only invalidated by a move of what it is derived FROM — renaming the
        record says nothing about its hub."""
        rollup = await self._rollup(await self._hub(name="Origin"))
        await rollup.update(hub_default_note="Edited")
        await self._column("OrmRollup", rollup.id, "hub_default_note")
        await rollup.update(name="Renamed")
        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "hub_default_note"), "Edited"
        )

    async def test_a_child_write_keeps_the_edit(self):
        """A line write cascades into the parent's stored computes — the total must move,
        the edited note must not."""
        rollup = await self._rollup(await self._hub(name="Origin"))
        await rollup.update(hub_default_note="Edited")
        await self._column("OrmRollup", rollup.id, "hub_default_note")
        await get_model("OrmRollupLine").create(rollup=rollup.id, amount=2.0)
        self.assertEqual(await self._column("OrmRollup", rollup.id, "doubled_total"), 4.0)
        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "hub_default_note"), "Edited"
        )

    async def test_moving_the_dependency_derives_again(self):
        first, second = await self._hub(name="First"), await self._hub(name="Second")
        rollup = await self._rollup(first, hub_default_note="Typed")
        await rollup.update(hub=second.id)
        self.assertEqual(rollup.hub_default_note, "from:Second")
        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "hub_default_note"), "from:Second"
        )

    async def test_rewriting_the_dependency_unchanged_keeps_the_edit(self):
        """A form re-submits the customer on every save; the same customer is no move, so
        terms typed for them stay."""
        hub = await self._hub(name="Origin")
        rollup = await self._rollup(hub)
        await rollup.update(hub_default_note="Edited")
        await self._column("OrmRollup", rollup.id, "hub_default_note")
        await rollup.update(hub=hub.id)
        self.assertEqual(rollup.hub_default_note, "Edited")
        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "hub_default_note"), "Edited"
        )

    async def test_written_with_its_dependency_the_written_value_wins(self):
        """Picking a customer and typing terms in the same save: the terms are the answer."""
        first, second = await self._hub(name="First"), await self._hub(name="Second")
        rollup = await self._rollup(first)
        await rollup.update(hub=second.id, hub_default_note="Both")
        self.assertEqual(rollup.hub_default_note, "Both")
        self.assertEqual(
            await self._column("OrmRollup", rollup.id, "hub_default_note"), "Both"
        )


class OrmRequiredComputeOverCreatedChildrenTest(_Base):
    """A REQUIRED stored compute reading a collection created in the same call.

    It cannot wait for the post-insert recompute — its column is NOT NULL — and it cannot
    be the final answer before the children exist. Seen on a purchase line whose
    description reads the options created with it: the INSERT carried NULL and failed.
    """

    async def test_created_with_its_children_it_lands_on_the_real_value(self):
        rollup = await self._rollup(
            await self._hub(),
            lines=[["create", {"name": "L1", "amount": 1.0}], ["create", {"name": "L2", "amount": 2.0}]],
        )
        self.assertEqual(await self._column("OrmRollup", rollup.id, "line_summary"), "2 lines")

    async def test_created_alone_it_is_precomputed(self):
        rollup = await self._rollup(await self._hub())
        self.assertEqual(await self._column("OrmRollup", rollup.id, "line_summary"), "0 lines")


class OrmFreezeCoversEditableComputesTest(_Base):
    """A freeze stops a USER's change to an editable compute, and nothing else."""

    async def _locked(self):
        hub = await self._hub(name="Origin")
        note = (await get_model("OrmLockedNote").create(name="n", hub=hub.id))[0]
        await note.update(state="Locked")
        return note

    async def test_an_editable_compute_is_frozen(self):
        note = await self._locked()
        async with self.act_as_role("core_admin"):
            with self.assertRaises(UserError) as caught:
                await note.update(note="changed after locking")
        self.assertFalse(isinstance(caught.exception, AccessError), "refused by the freeze, not access")

    async def test_a_constraint_sees_the_value_a_create_derives(self):
        hub = await self._hub(name="Origin")
        note = (await get_model("OrmLockedNote").create(name="n", hub=hub.id))[0]
        self.assertEqual(note.note, "from:Origin")

    async def test_an_update_is_judged_with_what_it_derives(self):
        """Moving the hub re-derives the note, and the constraint tying the two sees the new
        note — not the old one beside the new hub."""
        note = (await get_model("OrmLockedNote").create(name="n", hub=(await self._hub(name="Origin")).id))[0]
        await note.update(hub=(await self._hub(name="Elsewhere")).id)
        self.assertEqual(await self._column("OrmLockedNote", note.id, "note"), "from:Elsewhere")

    async def test_a_value_the_caller_gives_is_still_judged_as_given(self):
        note = (await get_model("OrmLockedNote").create(name="n", hub=(await self._hub(name="Origin")).id))[0]
        with self.assertRaises(ValidationError):
            await note.update(hub=(await self._hub(name="Elsewhere")).id, note="from:Origin")

    async def test_a_derived_value_meets_the_constraints_on_it(self):
        """Re-derived to something a constraint refuses, the write is refused — it used to
        pass unchecked, since no constraint ran for a field the caller did not write."""
        note = (await get_model("OrmLockedNote").create(name="n", hub=(await self._hub(name="Origin")).id))[0]
        with self.assertRaises(ValidationError) as caught:
            await note.update(hub=(await self._hub(name="forbidden")).id)
        # Refused for the DERIVED note — not by the hub check judging the stale one.
        self.assertIn("not allowed", str(caught.exception))
        self.assertEqual(await self._column("OrmLockedNote", note.id, "note"), "from:Origin")

    async def test_a_plain_compute_is_still_the_engines(self):
        """Writing an allowed field recalculates the record — the freeze must not stop it."""
        note = await self._locked()
        self.assertEqual(note.shout, "N")
        self.assertEqual(await self._column("OrmLockedNote", note.id, "note"), "from:Origin")


class OrmEditableCollectionComputeTest(_Base):
    """`OrmEditableComputeTest` over a ManyToMany: the same rules, read from the JOIN
    table.

    A collection has no column, so the scalar path's UPDATE cannot carry it, and a caller's
    value arrives as commands rather than a value — two places the scalar machinery had
    nothing to say. Each rule is pinned against the rows Postgres holds.
    """

    async def _tags(self, *names):
        return [(await get_model("OrmTag").create(name=name))[0] for name in names]

    async def _tag_ids(self, rollup_id):
        """The tags the JOIN TABLE holds for this rollup, with the ORM out of the way."""
        await get_model("OrmRollup").flush()
        table = get_model("FkOrmRollupDefaultTag")._table_name
        columns = [
            row["column_name"] for row in await self.env.conn.fetch(
                "SELECT column_name FROM information_schema.columns WHERE table_name = $1",
                table,
            )
        ]
        rollup_col = next(c for c in columns if "rollup" in c and c.endswith("_id"))
        tag_col = next(c for c in columns if "tag" in c and c.endswith("_id"))
        rows = await self.env.conn.fetch(
            f'SELECT "{tag_col}" FROM "{table}" WHERE "{rollup_col}" = $1', rollup_id
        )
        return {row[tag_col] for row in rows}

    async def _tagged_hub(self, *names):
        tags = await self._tags(*names)
        hub = await self._hub(name="Tagged", tags=[["set", [t.id for t in tags]]])
        return hub, tags

    async def test_derived_when_not_supplied(self):
        hub, (a, b) = await self._tagged_hub("a", "b")
        rollup = await self._rollup(hub)
        self.assertEqual(await self._tag_ids(rollup.id), {a.id, b.id})

    async def test_a_supplied_value_survives_create(self):
        hub, _ = await self._tagged_hub("a", "b")
        (c,) = await self._tags("c")
        rollup = await self._rollup(hub, hub_default_tags=[["set", [c.id]]])
        self.assertEqual(await self._tag_ids(rollup.id), {c.id})

    async def test_a_supplied_empty_value_is_an_answer(self):
        """Not required, so empty is a choice ("this line is untaxed"), not a gap."""
        hub, _ = await self._tagged_hub("a")
        rollup = await self._rollup(hub, hub_default_tags=[["set", []]])
        self.assertEqual(await self._tag_ids(rollup.id), set())

    async def test_a_supplied_value_survives_create_with_children(self):
        hub, _ = await self._tagged_hub("a")
        (c,) = await self._tags("c")
        rollup = await self._rollup(
            hub,
            hub_default_tags=[["link", [c.id]]],
            lines=[["create", {"name": "L1", "amount": 1.0}]],
        )
        self.assertEqual(await self._tag_ids(rollup.id), {c.id})

    async def test_a_bulk_create_keeps_each_rows_own_answer(self):
        hub, (a,) = await self._tagged_hub("a")
        (c,) = await self._tags("c")
        typed, derived = await get_model("OrmRollup").create([
            {"name": "A", "hub": hub.id, "hub_default_tags": [["set", [c.id]]]},
            {"name": "B", "hub": hub.id},
        ])
        self.assertEqual(await self._tag_ids(typed.id), {c.id})
        self.assertEqual(await self._tag_ids(derived.id), {a.id})

    async def test_a_direct_edit_is_kept(self):
        hub, _ = await self._tagged_hub("a")
        (c,) = await self._tags("c")
        rollup = await self._rollup(hub)
        await rollup.update(hub_default_tags=[["set", [c.id]]])
        self.assertEqual(await self._tag_ids(rollup.id), {c.id})

    async def test_an_unrelated_write_keeps_the_edit(self):
        hub, _ = await self._tagged_hub("a")
        (c,) = await self._tags("c")
        rollup = await self._rollup(hub)
        await rollup.update(hub_default_tags=[["set", [c.id]]])
        await rollup.update(name="Renamed")
        self.assertEqual(await self._tag_ids(rollup.id), {c.id})

    async def test_a_child_write_keeps_the_edit(self):
        hub, _ = await self._tagged_hub("a")
        (c,) = await self._tags("c")
        rollup = await self._rollup(hub)
        await rollup.update(hub_default_tags=[["set", [c.id]]])
        await get_model("OrmRollupLine").create(rollup=rollup.id, amount=2.0)
        self.assertEqual(await self._column("OrmRollup", rollup.id, "doubled_total"), 4.0)
        self.assertEqual(await self._tag_ids(rollup.id), {c.id})

    async def test_moving_the_dependency_derives_again(self):
        first, _ = await self._tagged_hub("a")
        second, (b,) = await self._tagged_hub("b")
        (c,) = await self._tags("c")
        rollup = await self._rollup(first, hub_default_tags=[["set", [c.id]]])
        await rollup.update(hub=second.id)
        self.assertEqual(await self._tag_ids(rollup.id), {b.id})

    async def test_rewriting_the_dependency_unchanged_keeps_the_edit(self):
        hub, _ = await self._tagged_hub("a")
        (c,) = await self._tags("c")
        rollup = await self._rollup(hub)
        await rollup.update(hub_default_tags=[["set", [c.id]]])
        await rollup.update(hub=hub.id)
        self.assertEqual(await self._tag_ids(rollup.id), {c.id})

    async def test_written_with_its_dependency_the_written_value_wins(self):
        first, _ = await self._tagged_hub("a")
        second, _ = await self._tagged_hub("b")
        (c,) = await self._tags("c")
        rollup = await self._rollup(first)
        await rollup.update(hub=second.id, hub_default_tags=[["set", [c.id]]])
        self.assertEqual(await self._tag_ids(rollup.id), {c.id})

    async def test_the_record_in_hand_agrees_with_the_join_table(self):
        hub, (a, b) = await self._tagged_hub("a", "b")
        rollup = await self._rollup(hub)
        await rollup.fetch_related("hub_default_tags")
        self.assertEqual({t.id for t in rollup.hub_default_tags}, {a.id, b.id})

    async def test_a_stored_value_reading_it_sees_it_as_it_ends_up(self):
        """A line's total reads its taxes. Precomputed into the INSERT it would read the
        collection before there was one, and count nothing."""
        hub, _ = await self._tagged_hub("a", "b")
        (c,) = await self._tags("c")
        derived = await self._rollup(hub)
        typed = await self._rollup(hub, hub_default_tags=[["set", [c.id]]])
        self.assertEqual(await self._column("OrmRollup", derived.id, "hub_default_tag_count"), 2)
        self.assertEqual(await self._column("OrmRollup", typed.id, "hub_default_tag_count"), 1)

        other, _ = await self._tagged_hub("x", "y", "z")
        await derived.update(hub=other.id)
        self.assertEqual(await self._column("OrmRollup", derived.id, "hub_default_tag_count"), 3)
        await derived.update(hub_default_tags=[["set", [c.id]]])
        self.assertEqual(await self._column("OrmRollup", derived.id, "hub_default_tag_count"), 1)

    async def test_a_value_reading_a_calculated_record_sees_the_new_one(self):
        """The single-record twin. Found as a purchase line whose product was cleared on the
        form: the unit was derived empty, then the price compute reloaded it and the old
        unit came back."""
        hub, _ = await self._tagged_hub("alpha")
        rollup = await self._rollup(hub)
        self.assertEqual(await self._column("OrmRollup", rollup.id, "primary_tag_name"), "alpha")
        other, _ = await self._tagged_hub("beta")     # tags written since: a reload is due
        await rollup.update(hub=other.id)
        self.assertEqual(await self._column("OrmRollup", rollup.id, "primary_tag_name"), "beta")

    async def test_a_calculated_record_written_directly_is_the_new_one(self):
        """`update(primary_tag=…)` on a record whose tag was derived in this same session.
        The derived record held on the page must not outrank the value just written —
        found as an invoice line whose unit, changed to Dozens, read back as Units and was
        priced per unit."""
        hub, (alpha,) = await self._tagged_hub("alpha")
        (other,) = await self._tags("omega")
        rollup = await self._rollup(hub)
        self.assertEqual(rollup.primary_tag_id, alpha.id)
        rollup = await get_model("OrmRollup").filter(id=rollup.id).first()   # as read back
        await rollup.update(primary_tag=other.id)
        self.assertEqual(rollup.primary_tag_id, other.id)
        await rollup.fetch_related("primary_tag")
        self.assertEqual(rollup.primary_tag.name, "omega")
        self.assertEqual(await self._column("OrmRollup", rollup.id, "primary_tag_name"), "omega")

    async def test_a_duplicate_keeps_the_records_own_answers(self):
        """A copy keeps what the original was GIVEN — a typed note, a chosen set of tags —
        rather than re-deriving them; a credit note clones its invoice, and re-deriving
        reset every negotiated price on it."""
        hub, (a,) = await self._tagged_hub("a")
        (c,) = await self._tags("c")
        rollup = await self._rollup(
            hub, hub_default_note="Typed", hub_default_tags=[["set", [c.id]]]
        )
        copy = await rollup.clone()
        self.assertEqual(await self._column("OrmRollup", copy.id, "hub_default_note"), "Typed")
        self.assertEqual(await self._tag_ids(copy.id), {c.id}, "not the derived set, nor both")

    async def test_a_duplicate_of_a_derived_record_is_derived_alike(self):
        hub, (a, b) = await self._tagged_hub("a", "b")
        copy = await (await self._rollup(hub)).clone()
        self.assertEqual(await self._column("OrmRollup", copy.id, "hub_default_note"), "from:Tagged")
        self.assertEqual(await self._tag_ids(copy.id), {a.id, b.id})

    async def test_a_new_form_shows_the_derived_collection(self):
        """The form draws a new record from `Model.new` — the tags must be there before
        anything is saved, as a line's taxes are the moment its product is picked."""
        hub, (a, b) = await self._tagged_hub("a", "b")
        draft = await get_model("OrmRollup").new({"name": "Draft", "hub": hub.id}, True)
        self.assertEqual({t.id for t in draft.hub_default_tags}, {a.id, b.id})

    async def test_changing_the_dependency_on_the_form_rederives_it(self):
        first, _ = await self._tagged_hub("a")
        second, (b,) = await self._tagged_hub("b")
        rollup = await self._rollup(first)
        on_form = await get_model("OrmRollup").new(
            {"id": rollup.id, "name": rollup.name, "hub": second.id}, False
        )
        on_form, changed = await on_form.trigger_ui_effects("hub")
        self.assertEqual({t.id for t in on_form.hub_default_tags}, {b.id})
        self.assertIn("hub_default_tags", changed, "the new tags never reached the form")

    async def test_the_write_api_accepts_it(self):
        """Every other computed collection is dropped from an API write."""
        from fullfinity.engine.api.api import _strip_uneditable_fields

        vals = {"hub_default_tags": [["set", [1]]]}
        _strip_uneditable_fields(get_model("OrmRollup"), vals, operation="create")
        self.assertIn("hub_default_tags", vals)

    async def test_a_one_to_many_cannot_be_one(self):
        """Owned rows are not a choice, so there is nothing to override — refused at the
        declaration rather than leaving every user edit silently discarded."""
        from fullfinity.engine.base import ORMError
        from fullfinity.engine.fields import OneToMany

        with self.assertRaises(ORMError):
            OneToMany("OrmRollupLine", related_name="rollup", calculate="x", store=True, readonly=False)
        OneToMany("OrmRollupLine", related_name="rollup", calculate="x", store=True)


class OrmWriteCoherenceTest(_Base):
    """The record IN HAND must say what the row says — without a reload.

    Almost every test asserts by re-reading, and the re-read is precisely the operation
    that repairs staleness, so a suite written that way is structurally blind to this. The
    assertions below deliberately read the record they already hold.
    """

    async def test_a_derived_field_is_current_on_the_record_that_caused_it(self):
        rollup = await self._rollup(await self._hub())
        Line = get_model("OrmRollupLine")
        await Line.create(rollup=rollup.id, amount=3.0)
        await get_model("OrmRollup").flush()
        self.assertEqual(
            rollup.doubled_total,
            6.0,
            "the parent record in hand still reports its pre-write total; only a reload "
            "would show the truth",
        )

    async def test_a_cleared_field_reads_as_cleared_on_the_record_in_hand(self):
        rollup = await self._rollup(await self._hub(), name="alpha")
        await rollup.update(name="beta")
        self.assertEqual(rollup.name, "beta")
        await rollup.update(hub=None)
        self.assertIsNone(
            rollup.hub_id,
            "clearing a relation left the old value on the record — a downgrade guard that "
            "compares the two sees no change and skips the work that should follow",
        )


class OrmSqlPredicateTest(_Base):
    """A non-stored Boolean with `sql_predicate` filters in SQL — and must agree with its
    own compute. Two answers to one question drift with nothing raising, so the test asks
    both and compares."""

    async def test_the_predicate_selects_exactly_the_rows_the_compute_marks_true(self):
        Rollup = get_model("OrmRollup")
        Line = get_model("OrmRollupLine")
        hub = await self._hub()
        approved = await self._rollup(hub, name="approved")
        pending = await self._rollup(hub, name="pending")
        empty = await self._rollup(hub, name="empty")
        await Line.create(rollup=approved.id, amount=1.0, approved=True)
        await Line.create(rollup=pending.id, amount=1.0, approved=False)
        ids = [approved.id, pending.id, empty.id]

        marked = {r.id for r in await Rollup.filter(id__in=ids).all() if r.has_approved_line}
        selected = {r.id for r in await Rollup.filter(id__in=ids, has_approved_line=True).all()}
        rejected = {r.id for r in await Rollup.filter(id__in=ids, has_approved_line=False).all()}

        self.assertEqual(marked, {approved.id})
        self.assertEqual(selected, marked, "the predicate and the compute disagree")
        self.assertEqual(rejected, set(ids) - marked, "`=False` is not the predicate negated")

    async def test_anything_but_a_bool_equality_is_refused(self):
        from fullfinity.engine.Q import QParseError

        with self.assertRaises(QParseError):
            await get_model("OrmRollup").filter(has_approved_line__in=[True]).all()
