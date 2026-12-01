# SPDX-License-Identifier: Apache-2.0
"""Every public method on `Model`.

A public method nobody tests is a promise nobody checks. The coverage ratchet maps each of
these names to the test below that drives it and fails when a new one appears unmapped, so
the surface cannot grow silently.

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k model_api
"""

from fullfinity.engine.base import get_model, FullfinityError
from fullfinity.engine.testing import TestCase
from fullfinity.engine.exceptions import ORMError
from fullfinity.engine.models import RecordList
from fullfinity.engine.Q import Q


class _Base(TestCase):
    async def _hub(self, **vals):
        vals.setdefault("name", "Hub")
        return (await get_model("OrmHub").create(**vals))[0]

    async def _spoke(self, hub, **vals):
        vals.setdefault("name", "Spoke")
        vals["hub"] = hub.id
        return (await get_model("OrmSpoke").create(**vals))[0]


class RecordsetApiTest(_Base):
    async def test_mapped_walks_a_path_from_one_record(self):
        """Per-RECORD, not per-set: reading it off a multi-record set raises SingletonError,
        which is the engine refusing to guess which record was meant."""
        hub = await self._hub(name="Origin")
        spoke = await self._spoke(hub)
        self.assertEqual((await spoke.mapped("hub")).id, hub.id)

    async def test_mapped_follows_a_relation_into_a_field(self):
        hub = await self._hub(name="Origin")
        spoke = await self._spoke(hub)
        self.assertEqual(await spoke.mapped("hub__name"), "Origin")

    async def test_mapped_with_a_dotted_path_says_how_to_write_it(self):
        spoke = await self._spoke(await self._hub())
        with self.assertRaises(ORMError) as raised:
            await spoke.mapped("hub.name")
        self.assertIn("hub__name", str(raised.exception))

    async def test_with_ctx_scopes_an_operation(self):
        """`with_ctx` returns a scoped view, not a record — the context rides along with
        whatever is done through it."""
        hub = await self._hub(name="Before")
        await hub.with_ctx(probe=True).update(name="After")
        fresh = await get_model("OrmHub").filter(id=hub.id).first()
        self.assertEqual(fresh.name, "After")

    async def test_get_display_name_uses_the_name_field(self):
        hub = await self._hub(name="Readable")
        self.assertEqual(await hub.get_display_name(), "Readable")

    async def test_a_decorated_method_is_callable_on_a_recordset(self):
        """`@Model.method` is what makes a method addressable by NAME from outside Python —
        an action button's `properties.method`."""
        Flags = get_model("OrmFlags")
        record = (await Flags.create(name="Bump", number_default=1))[0]
        bumped = await Flags.action_bump([record])
        self.assertEqual(bumped, 1)
        fresh = await Flags.filter(id=record.id).first()
        self.assertEqual(fresh.number_default, 2)


class TerminalQueryTest(_Base):
    """`first()`, `get()` and `last()` answer from a copy: the queryset they were called on
    still means what it meant. They used to set its limit (and `last()` reversed its order)
    in place, so a base query reused after asking for its first row returned one row."""

    async def _three(self):
        hub = await self._hub(name="Terminal")
        for name in ("A", "B", "C"):
            await self._spoke(hub, name=name)
        return get_model("OrmSpoke").filter(hub=hub.id).order_by("name ASC")

    async def test_first_leaves_the_queryset_whole(self):
        base = await self._three()
        self.assertEqual((await base.first()).name, "A")
        self.assertEqual(len(await base.all()), 3)

    async def test_last_leaves_the_order_and_limit_alone(self):
        base = await self._three()
        self.assertEqual((await base.last()).name, "C")
        self.assertEqual([s.name for s in await base.all()], ["A", "B", "C"])

    async def test_get_leaves_the_queryset_whole(self):
        base = await self._three()
        one = base.filter(name="B")
        self.assertEqual((await one.get()).name, "B")
        self.assertEqual(len(await base.all()), 3)
        self.assertEqual(len(await one.all()), 1)


class GetSeveralTest(_Base):
    async def test_get_matching_several_is_an_internal_error(self):
        """A query written to identify one record that matches several is a code bug, so it
        raises an internal error naming the query — not a user toast."""
        from fullfinity.engine.exceptions import InternalError

        base = await TerminalQueryTest._three(self)
        with self.assertRaises(InternalError) as caught:
            await base.get()
        self.assertIn("OrmSpoke", str(caught.exception))

    async def test_get_matching_nothing_is_missing(self):
        """It raised AttributeError (a read of an attribute no QuerySet has) instead."""
        from fullfinity.engine.exceptions import MissingError

        with self.assertRaises(MissingError):
            await get_model("OrmSpoke").filter(name="No Such Spoke Anywhere").get()
        with self.assertRaises(MissingError):
            await get_model("OrmSpoke").filter(id=-1).get()


class SaveApiTest(_Base):
    async def test_save_persists_an_in_memory_change(self):
        hub = await self._hub(name="Before")
        hub.name = "After"
        await hub.save()
        await get_model("OrmHub").flush()
        row = await self.env.conn.fetchrow(
            f'SELECT name FROM "{get_model("OrmHub")._table_name}" WHERE id = $1', hub.id
        )
        self.assertEqual(row["name"], "After")

    async def test_save_related_writes_a_collection_through_commands(self):
        hub = await self._hub()
        tags = await get_model("OrmTag").create([{"name": "red"}])
        await hub.save_related(
            "tags", get_model("OrmHub")._fields["tags"], [["link", [tags[0].id]]]
        )
        fresh = await get_model("OrmHub").filter(id=hub.id).prefetch_related("tags").first()
        self.assertEqual([t.name for t in fresh.tags], ["red"])

    async def test_get_dirty_fields_names_what_changed_and_nothing_else(self):
        hub = await self._hub(name="Before", reference="REF")
        hub.name = "After"
        dirty = hub.get_dirty_fields()
        self.assertIn("name", dirty)
        self.assertNotIn(
            "reference", dirty, "an untouched field must not read as a pending change"
        )

    async def test_get_dirty_related_fields_names_a_writable_mirror(self):
        """Despite the name it does not report relations — it reports non-stored
        `related_field` mirrors that opted IN to write-back with `readonly=False`."""
        hub = await self._hub(name="Origin", reference="REF")
        rollup = (await get_model("OrmRollup").create(name="R", hub=hub.id))[0]
        rollup.hub_reference_rw = "CHANGED"
        self.assertEqual(rollup.hub_reference_rw, "CHANGED", "the assignment did not land")
        self.assertIn("hub_reference_rw", rollup.get_dirty_related_fields())

    async def test_a_read_only_mirror_is_never_reported_as_writable(self):
        """The DEFAULT for a `related_field`. A derived value is an output, so assigning
        one must not be mistaken for an edit to write back — otherwise a display copy would
        overwrite the record it was copied from."""
        hub = await self._hub(name="Origin", reference="REF")
        rollup = (await get_model("OrmRollup").create(name="R", hub=hub.id))[0]
        rollup.hub_reference = "CHANGED"
        self.assertNotIn("hub_reference", rollup.get_dirty_related_fields())

    async def test_an_untouched_mirror_is_not_reported_as_dirty(self):
        hub = await self._hub(name="Origin", reference="REF")
        rollup = (await get_model("OrmRollup").create(name="R", hub=hub.id))[0]
        self.assertNotIn("hub_reference_rw", rollup.get_dirty_related_fields())


class ValidationApiTest(_Base):
    async def test_validate_fields_reports_errors_without_raising(self):
        record = await get_model("OrmFlags").new({"name": "Row"})
        record.name = None
        errors = record.validate_fields(["name"])
        self.assertIn("name", errors)

    async def test_validate_fields_is_clean_for_a_valid_record(self):
        record = await get_model("OrmFlags").new({"name": "Row"})
        self.assertEqual(record.validate_fields(["name"]), {})

    async def test_full_clean_raises_on_an_invalid_record(self):
        record = await get_model("OrmFlags").new({"name": "Row"})
        record.name = None
        with self.assertRaises(FullfinityError):
            await record.full_clean()

    async def test_full_clean_passes_a_valid_record(self):
        record = await get_model("OrmFlags").new({"name": "Row"})
        await record.full_clean()

    async def test_clean_runs_model_level_validation(self):
        """`clean()` is the model-wide hook `full_clean` calls after the field checks."""
        record = await get_model("OrmFlags").new({"name": "Row"})
        await record.clean()

    async def test_a_declared_constraint_refuses_a_bad_value(self):
        """`@Model.validate` — a model-level rule no field flag can express."""
        with self.assertRaises(FullfinityError):
            await get_model("OrmFlags").create(name="Negative", number_default=-1)

    async def test_the_same_constraint_accepts_a_good_value(self):
        record = (await get_model("OrmFlags").create(name="Positive", number_default=1))[0]
        self.assertEqual(record.number_default, 1)


class HydrationApiTest(_Base):
    async def test_fetch_related_loads_a_named_relation(self):
        hub = await self._hub(name="Origin")
        spoke = await self._spoke(hub)
        fresh = await get_model("OrmSpoke").filter(id=spoke.id).first()
        await fresh.fetch_related("hub")
        self.assertEqual(fresh.hub.name, "Origin")

    async def test_fetch_all_related_loads_every_relation(self):
        hub = await self._hub(name="Origin")
        spoke = await self._spoke(hub)
        fresh = await get_model("OrmSpoke").filter(id=spoke.id).first()
        await fresh.fetch_all_related()
        self.assertEqual(fresh.hub.name, "Origin")

    async def test_hydrate_calculated_fields_resolves_derived_values(self):
        hub = await self._hub(name="quiet")
        rollup = (await get_model("OrmRollup").create(name="R", hub=hub.id))[0]
        await rollup.hydrate_calculated_fields()
        self.assertEqual(rollup.hub_shout, "QUIET")

    async def test_initialize_defaults_fills_an_unset_field(self):
        record = await get_model("OrmFlags").new({"name": "Row"}, False, _skip_defaults=True)
        await record.initialize_defaults()
        self.assertEqual(record.number_default, 42)


class CompanyScopedApiTest(_Base):
    """A `company_scoped` field stores a per-company MAP in one column, so the same record
    answers differently depending on the company in force."""

    async def test_a_scoped_value_is_saved_and_read_back_for_the_company(self):
        Scalar = get_model("OrmFlags")
        record = (await Scalar.create(name="Scoped"))[0]
        record.per_company_note = "for this company"
        await record.save_company_scoped_fields()

        fresh = await Scalar.filter(id=record.id).first()
        await fresh.load_company_scoped_fields()
        self.assertEqual(fresh.per_company_note, "for this company")

    async def test_the_column_holds_a_map_not_a_bare_value(self):
        """The storage shape IS the feature — a plain value could not differ per company."""
        Scalar = get_model("OrmFlags")
        record = (await Scalar.create(name="Scoped2"))[0]
        record.per_company_note = "mapped"
        await record.save_company_scoped_fields()
        await Scalar.flush()

        raw = await self.env.conn.fetchval(
            f'SELECT per_company_note FROM "{Scalar._table_name}" WHERE id = $1', record.id
        )
        self.assertNotEqual(
            raw, "mapped", "a company_scoped column must hold a per-company map"
        )


class SerializationShapeTest(_Base):
    """What a serialized record contains — and what it must NOT.

    The client stores the payload as the record, marks what changed, and offers the result
    back on save, where a key the model does not declare is refused. So anything the server
    volunteers here becomes a field the client has to carry and eventually defend.
    """

    async def test_a_serialized_record_carries_no_internal_partition_keys(self):
        """`_partition_total` belongs to a grouped list query. Emitting it on every record
        blocked saving a sale order: "Field `_partition_total` is dirty but does not exist
        in model registry" — the server sent a key the server then rejected."""
        from fullfinity.engine.utils import serialize

        hub = await self._hub(name="Serialized")
        payload = await serialize(hub, ["name"])
        internal = [key for key in payload if key.startswith("_partition")]
        self.assertEqual(
            internal, [], f"serialize volunteered internal keys the client cannot save: {internal}"
        )

    async def test_serialization_still_carries_the_fields_that_were_asked_for(self):
        from fullfinity.engine.utils import serialize

        hub = await self._hub(name="Serialized")
        payload = await serialize(hub, ["name"])
        self.assertEqual(payload["name"], "Serialized")


class ResponseEncodableTest(_Base):
    """A serialized record must survive the RESPONSE ENCODER, not merely be produced.

    `serialize()` returning something is not the same as the framework being able to send
    it. A columnar cursor is not a dict and has `__slots__`, so FastAPI's encoder fails on
    it twice over — `dict(obj)` iterates field NAMES and `vars(obj)` finds no `__dict__` —
    and the request dies with "dictionary update sequence element #0 has length 1". A Model
    instance had a `__dict__`, so this shape used to slip through.

    The assertion is the real operation, not a proxy for it: adding a packaging line to a
    product raised exactly this.
    """

    async def test_a_serialized_record_is_json_encodable(self):
        from fastapi.encoders import jsonable_encoder
        from fullfinity.engine.utils import serialize

        hub = await self._hub(name="Encodable")
        rollup = (await get_model("OrmRollup").create(name="R", hub=hub.id))[0]
        payload = await serialize(rollup, ["name", "hub", "hub_name", ])
        jsonable_encoder(payload)

    async def test_an_unsaved_record_is_json_encodable(self):
        """The path a form's add-a-line takes: `new()`, then serialize, then respond."""
        from fastapi.encoders import jsonable_encoder
        from fullfinity.engine.utils import serialize

        hub = await self._hub(name="Encodable")
        record = await get_model("OrmRollup").new(
            {"id": -1, "name": "R", "hub": hub.id}
        )
        payload = await serialize(record, ["name", "hub", "hub_name", ])
        jsonable_encoder(payload)

    async def test_a_collection_in_the_payload_is_json_encodable(self):
        """Adding a line sends the whole grid back, so a cursor nested in a list is the
        shape that actually reaches the encoder."""
        from fastapi.encoders import jsonable_encoder
        from fullfinity.engine.utils import serialize

        hub = await self._hub(name="Encodable")
        rollup = (await get_model("OrmRollup").create(name="R", hub=hub.id))[0]
        await get_model("OrmRollupLine").create(rollup=rollup.id, name="L", amount=1.0)

        fresh = await get_model("OrmRollup").filter(id=rollup.id).prefetch_related("lines").first()
        payload = await serialize(fresh, ["name", "lines", "lines__name", "lines__amount"])
        jsonable_encoder(payload)

    async def test_an_unsaved_grid_round_trips_through_the_encoder(self):
        """`new()` with a line grid, serialized and encoded — the add-a-line request."""
        from fastapi.encoders import jsonable_encoder
        from fullfinity.engine.utils import serialize

        hub = await self._hub(name="Encodable")
        record = await get_model("OrmRollup").new(
            {"id": -1, "name": "R", "hub": hub.id, "lines": [{"name": "new line"}]}
        )
        payload = await serialize(record, ["name", "lines", "lines__name"])
        jsonable_encoder(payload)

    async def test_a_ui_effect_result_is_json_encodable(self):
        """The exact endpoint shape: new() -> trigger -> serialize -> respond."""
        from fastapi.encoders import jsonable_encoder
        from fullfinity.engine.utils import serialize

        hub = await self._hub(name="acme")
        wizard = await get_model("OrmWizard").new(
            {"name": "W", "quantity": 2.0, "lines": [{"name": "A"}]}, False
        )
        wizard.hub = hub
        wizard, changed = await wizard.trigger_ui_effects("hub")
        payload = await serialize(wizard, list(changed) + ["lines", "hub"])
        jsonable_encoder(payload)

    async def test_a_raw_record_survives_the_response_encoder(self):
        """The floor beneath serialize(): a record handed straight back must still encode.

        A Model did, via its `__dict__`. A cursor has `__slots__`, so this failed twice and
        the request died naming neither the record nor the field.
        """
        from fastapi.encoders import jsonable_encoder

        hub = await self._hub(name="Raw")
        self.assertEqual(jsonable_encoder(hub)["name"], "Raw")

    async def test_a_record_nested_in_a_response_survives_too(self):
        """The real shape from the traceback: three dicts deep."""
        from fastapi.encoders import jsonable_encoder

        hub = await self._hub(name="Nested")
        encoded = jsonable_encoder({"result": {"rows": {"first": hub}}})
        self.assertEqual(encoded["result"]["rows"]["first"]["name"], "Nested")

    async def test_a_record_that_reaches_itself_encodes_once(self):
        """A parent whose line points back at it — the shape of every one-to-many once both
        ends are loaded. Encoding walked parent → lines → line → parent → … until Python's
        recursion limit, and the request died with a RecursionError instead of a response.
        A record met again on its own path is written as its id."""
        from fastapi.encoders import jsonable_encoder

        hub = await self._hub(name="Cycle")
        rollup = await get_model("OrmRollup").new(
            {"id": -1, "name": "R", "hub": hub.id, "lines": [{"name": "L"}]}
        )
        line = rollup.lines[0]
        line.rollup = rollup
        encoded = jsonable_encoder(rollup)
        self.assertEqual(encoded["name"], "R")
        self.assertEqual(encoded["lines"][0]["name"], "L")
        self.assertEqual(encoded["lines"][0]["rollup"], -1)

    async def test_a_record_reached_twice_side_by_side_is_encoded_both_times(self):
        """Only a record on its OWN path is cut short — the same hub under two siblings is
        not a cycle, and both carry it in full."""
        from fastapi.encoders import jsonable_encoder

        hub = await self._hub(name="Shared")
        encoded = jsonable_encoder({"a": hub, "b": hub})
        self.assertEqual(encoded["a"]["name"], "Shared")
        self.assertEqual(encoded["b"]["name"], "Shared")

    async def test_encoding_a_record_resolves_its_awkward_values(self):
        """The fallback hands back a dict which the encoder then walks, so a datetime
        inside it is encoded properly rather than left as an object."""
        from fastapi.encoders import jsonable_encoder

        hub = await self._hub(name="Dated")
        encoded = jsonable_encoder(hub)
        self.assertIsInstance(encoded["created_date"], str)


class SaveNewRecordTest(_Base):
    """`save()` on a record from `new()` inserts it through `create()` — the same record
    `create()` makes from the same values. It used to run an INSERT of its own that
    skipped create() overrides, numbering and the same-company check."""

    async def test_saving_a_new_record_runs_create(self):
        """Numbering happens in create(); the old INSERT left the column empty."""
        if not await get_model("Sequence").filter(identifier="orm_selftest_sequence").first():
            await get_model("Sequence").create(
                identifier="orm_selftest_sequence", name="ORM Selftest Sequence", prefix="ZOO-", size=5
            )
        record = await get_model("OrmNumbered").new({"name": "saved new"})
        await record.save()
        self.assertTrue(record.id)
        fresh = await get_model("OrmNumbered").filter(id=record.id).first()
        self.assertEqual(fresh.name, "saved new")
        self.assertTrue((fresh.reference or "").startswith("ZOO-"), fresh.reference)
        self.assertEqual(record.reference, fresh.reference, "the saved record holds what was stored")

    async def test_saving_a_new_record_keeps_its_children(self):
        hub = await get_model("OrmHub").new({"name": "With Spokes"})
        await hub.save()
        spoke = await get_model("OrmSpoke").new({"name": "Child", "hub": hub.id})
        await spoke.save()
        fresh = await get_model("OrmSpoke").filter(id=spoke.id).first()
        self.assertEqual(fresh.hub_id, hub.id)

    async def test_a_link_to_an_unsaved_record_is_refused_not_dropped(self):
        """Saving would otherwise store the spoke without its hub, and say nothing."""
        hub = await get_model("OrmHub").new({"name": "Never Saved"})
        spoke = await get_model("OrmSpoke").new({"name": "Orphan", "hub": hub})
        with self.assertRaises(ORMError):
            await spoke.save()


class PrivateHelperOnSetTest(_Base):
    """A model's own private method called on a set gets the WHOLE set. It used to run on
    the first record and silently leave the rest out."""

    async def _pair(self):
        a = await self._hub(name="Helper A")
        b = await self._hub(name="Helper B")
        return await get_model("OrmHub").filter(id__in=[a.id, b.id]).order_by("name ASC").all()

    async def test_a_set_helper_sees_every_record(self):
        hubs = await self._pair()
        self.assertEqual(hubs._names_on_set(), ["Helper A", "Helper B"])

    async def test_a_single_record_helper_refuses_a_set(self):
        from fullfinity.engine.exceptions import SingletonError

        hubs = await self._pair()
        with self.assertRaises(SingletonError):
            hubs._name_of_one()

    async def test_a_set_of_one_is_unchanged(self):
        hub = await self._hub(name="Helper Solo")
        self.assertEqual(hub._name_of_one(), "Helper Solo")


class SetHelpersTest(_Base):
    """The set helpers answer for the WHOLE set, on a page and on a RecordList alike."""

    async def _two_hubs(self):
        Spoke = get_model("OrmSpoke")
        north = await self._hub(name="North", reference="N")
        south = await self._hub(name="South")
        await self._spoke(north, name="b", quantity=2)
        await self._spoke(north, name="a", quantity=5)
        await self._spoke(south, name="c", quantity=1)
        page = await Spoke.filter(hub__in=[north.id, south.id]).order_by("id ASC").all()
        return north, south, page

    async def test_mapped_walks_a_path_across_the_whole_set(self):
        north, south, page = await self._two_hubs()
        # A relation: each record once, first-seen order.
        hubs = await page.mapped("hub")
        self.assertEqual(hubs.ids, [north.id, south.id])
        # A scalar after a relation: one value per record REACHED — two hubs, two values.
        self.assertEqual(await page.mapped("hub__reference"), ["N", ""])
        # A scalar on the set itself: one per record, in order.
        self.assertEqual(await page.mapped("quantity"), [2.0, 5.0, 1.0])
        # Across a to-many, from the other side.
        self.assertEqual(sorted(await hubs.mapped("spokes__name")), ["a", "b", "c"])
        # A RecordList answers the same as the page it came from.
        self.assertEqual(await RecordList(list(page)).mapped("hub__name"), ["North", "South"])
        self.assertEqual(await page.mapped(lambda spoke: spoke.quantity * 2), [4.0, 10.0, 2.0])
        with self.assertRaises(ORMError):
            await page.mapped("quantity__name")  # a scalar cannot be walked into

    async def test_filtered_by_q_path_and_callable(self):
        north, _, page = await self._two_hubs()
        self.assertEqual([s.name for s in await page.filtered(Q(hub__name="North"))], ["b", "a"])
        self.assertEqual([s.name for s in await page.filtered(Q(quantity__gt=1) & ~Q(name="a"))], ["b"])
        self.assertEqual([s.name for s in await page.filtered("hub__reference")], ["b", "a"])

        async def big(spoke):
            return spoke.quantity >= 2

        self.assertEqual([s.name for s in await page.filtered(big)], ["b", "a"])
        hubs = await page.mapped("hub")
        with self.assertRaises(ORMError):
            await hubs.filtered(Q(spokes__name="a"))  # many values per hub: refused, not guessed

    async def test_sorted_puts_missing_values_last_both_ways(self):
        _, _, page = await self._two_hubs()
        self.assertEqual([s.name for s in await page.sorted("name")], ["a", "b", "c"])
        self.assertEqual([s.name for s in await page.sorted("quantity", reverse=True)], ["a", "b", "c"])
        # A record with no value goes last ascending AND descending.
        def unknown_for_b(spoke):
            return None if spoke.name == "b" else spoke.quantity

        self.assertEqual([s.name for s in await page.sorted(unknown_for_b)], ["c", "a", "b"])
        self.assertEqual([s.name for s in await page.sorted(unknown_for_b, reverse=True)], ["a", "c", "b"])
        self.assertEqual([s.name for s in await page.sorted("hub__name", reverse=True)], ["c", "b", "a"])
        with self.assertRaises(ORMError):
            await page.sorted("hub")  # records have no order of their own

    async def test_grouped_by_a_relation_keys_on_the_record(self):
        north, south, page = await self._two_hubs()
        groups = await page.grouped("hub")
        self.assertEqual([hub.id for hub in groups], [north.id, south.id])
        self.assertEqual([s.name for s in groups[north]], ["b", "a"])
        by_size = await page.grouped(lambda spoke: spoke.quantity > 1)
        self.assertEqual({key: len(value) for key, value in by_size.items()}, {True: 2, False: 1})

    async def test_union_intersection_difference(self):
        _, _, page = await self._two_hubs()
        first_two = RecordList(list(page)[:2])
        last_two = RecordList(list(page)[1:])
        self.assertEqual((first_two | last_two).ids, page.ids)
        self.assertEqual((first_two & last_two).ids, [page[1].id])
        self.assertEqual((page - first_two).ids, [page[2].id])
        self.assertEqual(([page[2]] - first_two).ids, [page[2].id])
        self.assertEqual(([page[0]] | last_two).ids, page.ids)
        hub = await self._hub()
        with self.assertRaises(ORMError):
            page | [hub]  # one model per set
