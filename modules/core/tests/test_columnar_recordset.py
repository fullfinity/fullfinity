# SPDX-License-Identifier: Apache-2.0
"""A columnar recordset must be indistinguishable from `.all()` — values AND identity.

`ColumnarRecordset` stores one list per FIELD instead of one object per record, which is
worth 2.3x on materialisation. It is only usable as a replacement for `.all()` if a cursor
behaves like a record everywhere the engine already assumes one does, so this asserts both
halves:

  * every field of every row reads back exactly what the Model path yields — the field's
    own from_db_value is applied, so this is equality of values, not of storage;
  * a row has ONE canonical cursor. `rs[3] is rs[3]`, and iterating twice yields the same
    objects. This is not cosmetic: `save_related()` dedups children with
    `id(x) not in existing_object_ids`, O2M change detection compares
    `{id(item) for item in value}`, and modules carry 117 `is`-comparisons on records.
    Transient cursors would change all of those silently, which is why the set caches.

Run: ./fullfinity-server -c config.yaml test --module core -k ColumnarRecordset
"""

from fullfinity.engine.base import get_model, SingletonError
from fullfinity.engine.columnar import ColumnarRecordset, Cursor
from fullfinity.engine.models import Model
from fullfinity.engine.testing import TestCase


class ColumnarRecordsetTest(TestCase):
    async def _pair(self, n=25):
        """The same rows, loaded both ways."""
        Contact = get_model("Contact")
        await Contact.create([
            {"name": f"col{i}", "email": f"col{i}@columnar.test", "city": f"C{i}" if i % 2 else None}
            for i in range(n)
        ])
        env = self.env
        rows = await env.conn.fetch(
            f'SELECT * FROM "{Contact._table_name}" WHERE email LIKE $1 ORDER BY id',
            "%@columnar.test",
        )
        records = await Contact.filter(email__endswith="@columnar.test").order_by("id ASC").all()
        return ColumnarRecordset.from_rows(rows, Contact), records, Contact

    async def test_every_field_matches_the_model_path(self):
        rs, records, model = await self._pair()
        self.assertEqual(len(rs), len(records))

        checked = 0
        for cursor, record in zip(rs, records):
            for name in rs._columns:
                if name not in model._fields:
                    continue
                expected = getattr(record, name)
                # An unfetched relation reads as a proxy on both paths; comparing those
                # would be comparing proxies, not values.
                if type(expected).__name__ == "LazyRelation":
                    continue
                self.assertEqual(
                    getattr(cursor, name), expected,
                    f"field {name!r} differs on id={record.id}",
                )
                checked += 1
        self.assertGreater(checked, 0, "no fields were actually compared")

    async def test_a_row_has_one_canonical_cursor(self):
        rs, _records, _model = await self._pair(5)
        self.assertTrue(rs[3] is rs[3], "the same row must yield the same cursor object")
        self.assertTrue(list(rs)[2] is list(rs)[2], "iterating twice must yield the same objects")
        self.assertTrue(rs[0:3][1] is rs[1], "a slice must hand back the same cursors")
        self.assertEqual(id(list(rs)[4]), id(list(rs)[4]))

    async def test_equality_and_hashing_behave_like_a_record(self):
        rs, records, _model = await self._pair(5)
        self.assertEqual(rs[2], rs[2])
        self.assertNotEqual(rs[2], rs[3])
        # A cursor and a Model instance for the same row are the same record.
        self.assertEqual(rs[0], records[0])
        self.assertEqual(len({rs[1], rs[1], rs[2]}), 2)
        self.assertEqual({rs[1]: "x"}[rs[1]], "x")

    async def test_column_read_matches_per_record_reads(self):
        rs, _records, _model = await self._pair(10)
        self.assertEqual(rs.column("name"), [c.name for c in rs])

    async def test_indexing_and_emptiness(self):
        rs, _records, model = await self._pair(4)
        self.assertEqual(rs[-1].id, rs.ids[-1])
        raised = False
        try:
            rs[len(rs)]
        except IndexError:
            raised = True
        self.assertTrue(raised, "an out-of-range index must raise IndexError")

        empty = ColumnarRecordset.from_rows([], model)
        self.assertFalse(empty)
        self.assertEqual(len(empty), 0)
        self.assertEqual(list(empty), [])

    # ------------------------------------------------------------------ writes
    async def test_a_write_marks_only_that_row_and_column(self):
        rs, _records, _model = await self._pair(6)
        self.assertFalse(rs.is_dirty, "a freshly loaded set is clean")

        rs[2].city = "Written"
        self.assertTrue(rs.is_dirty)
        self.assertEqual(rs[2].city, "Written", "the write is visible immediately")
        self.assertEqual(rs._columns["city"].dirty_rows(), [2], "only row 2 is dirty")
        self.assertEqual(rs._columns["name"].dirty_rows(), [], "an untouched column stays clean")

    async def test_flush_persists_a_distinct_value_per_row_in_one_statement(self):
        rs, _records, model = await self._pair(8)
        for index, cursor in enumerate(rs):
            cursor.city = f"City-{index}"

        statements = await rs.flush(self.env.conn, model._table_name)
        self.assertEqual(statements, 1, "one dirty column must cost one statement")
        self.assertFalse(rs.is_dirty, "flush clears the dirty mask")

        # Read back from the TABLE, not the set — a write that only updated memory would
        # pass every in-process assertion above.
        stored = await self.env.conn.fetch(
            f'SELECT id, city FROM "{model._table_name}" WHERE id = ANY($1::bigint[]) ORDER BY id',
            rs.ids,
        )
        self.assertEqual([r["city"] for r in stored], [f"City-{i}" for i in range(len(rs))])

    async def test_flush_with_nothing_dirty_issues_nothing(self):
        rs, _records, model = await self._pair(3)
        self.assertEqual(await rs.flush(self.env.conn, model._table_name), 0)

    # ------------------------------------------------------------------ relations
    async def _parent_with_children(self, parents=4, kids=3):
        """Contacts under contacts — a real O2M on a shipped model."""
        Contact = get_model("Contact")
        made = await Contact.create([
            {"name": f"rel-parent{i}", "email": f"relp{i}@columnar.test"} for i in range(parents)
        ])
        for index, parent in enumerate(made):
            await Contact.create([
                {"name": f"kid-{index}-{k}", "email": f"relk{index}{k}@columnar.test",
                 "parent": parent.id}
                for k in range(kids)
            ])
        rows = await self.env.conn.fetch(
            f'SELECT * FROM "{Contact._table_name}" WHERE email LIKE $1 ORDER BY id',
            "relp%@columnar.test",
        )
        return ColumnarRecordset.from_rows(rows, Contact), Contact

    async def test_children_load_in_one_query_and_belong_to_their_own_parent(self):
        rs, Contact = await self._parent_with_children()
        await rs.load_children(self.env.conn, "contacts", Contact, Contact)

        for index, cursor in enumerate(rs):
            names = sorted(c.name for c in cursor.contacts)
            self.assertEqual(
                names, [f"kid-{index}-{k}" for k in range(3)],
                f"parent {index} must hold its OWN children, got {names}",
            )

    async def test_children_match_the_model_path(self):
        rs, Contact = await self._parent_with_children(3, 2)
        await rs.load_children(self.env.conn, "contacts", Contact, Contact)

        for cursor in rs:
            record = await Contact.filter(id=cursor.id).prefetch_related("contacts").first()
            self.assertEqual(
                sorted(c.name for c in cursor.contacts),
                sorted(c.name for c in (record.contacts or [])),
            )

    async def test_an_unloaded_relation_answers_lazily_like_a_record(self):
        """An unfetched relation hands back a LazyRelation that fetches on await.

        This deliberately reverses an earlier decision here. Answering loudly was meant to
        stop a loop turning into one query per record — the N+1 shape this whole
        representation exists to kill. But `await record.lines` is the documented contract
        and module code is written against it, so raising does not prevent an N+1: it makes
        correct code fail on a columnar page and nowhere else. That is precisely the kind of
        thing a developer would have to learn, which this design is trying not to require.

        The lazy read is no worse than today. Killing the N+1 is the job of loading the page
        up front, not of breaking the read.
        """
        rs, Contact = await self._parent_with_children(2, 1)
        lazy = rs[0].contacts
        self.assertFalse(isinstance(lazy, list), "an unloaded relation is not a loaded one")
        children = await lazy
        self.assertEqual(len(children), 1, "and awaiting it fetches, as on a Model")

    async def test_child_cursors_are_canonical_too(self):
        rs, Contact = await self._parent_with_children(2, 2)
        await rs.load_children(self.env.conn, "contacts", Contact, Contact)
        self.assertTrue(rs[0].contacts[0] is rs[0].contacts[0])

    # ------------------------------------------------------------------ write API
    async def test_write_sets_fields_and_persists_on_flush(self):
        rs, _records, model = await self._pair(5)
        rs[1].write(city="Written", phone="123")

        self.assertEqual(rs[1].city, "Written")
        self.assertEqual(rs[1].phone, "123")
        self.assertEqual(rs._columns["city"].dirty_rows(), [1])

        await rs.flush(self.env.conn, model._table_name)
        stored = await self.env.conn.fetchrow(
            f'SELECT city, phone FROM "{model._table_name}" WHERE id = $1', rs[1].id
        )
        self.assertEqual((stored["city"], stored["phone"]), ("Written", "123"))

    async def test_write_all_sets_every_row(self):
        rs, _records, model = await self._pair(6)
        rs.write_all(city="Everywhere")
        self.assertEqual(rs._columns["city"].dirty_rows(), list(range(len(rs))))

        await rs.flush(self.env.conn, model._table_name)
        stored = await self.env.conn.fetch(
            f'SELECT city FROM "{model._table_name}" WHERE id = ANY($1::bigint[])', rs.ids
        )
        self.assertEqual({r["city"] for r in stored}, {"Everywhere"})

    async def test_writing_an_unloaded_field_creates_its_column(self):
        """Reading a field you did not select is a bug; WRITING one is not.

        This used to refuse the write, on the reasoning that an unselected column has no
        values to write into. That is true of the column and false of the operation: a
        Model's _data is an open dict and engine code assigns fields the query never
        selected — computes above all. Refusing it made those assignments vanish.

        The row keeps its own value; the rest of the column stays empty rather than being
        invented, and only rows actually written are flushed.
        """
        Contact = get_model("Contact")
        rows = await self.env.conn.fetch(
            f'SELECT id, name FROM "{Contact._table_name}" LIMIT 2'
        )
        rs = ColumnarRecordset.from_rows(rows, Contact)
        rs[0].write(city="Bristol")
        self.assertEqual(rs[0].city, "Bristol")
        # Unset, not None: a column made on demand carries the FIELD's converter, so an
        # unwritten row reads exactly as a row whose stored value is NULL — `""` for a
        # Char. Asserting None here would be pinning the old behaviour, where a
        # synthesized column used an identity converter and so read differently from a
        # column the query built. What must hold is that the row did not take row 0's
        # value.
        self.assertNotEqual(rs[1].city, "Bristol", "an unwritten row must not inherit the value")
        self.assertFalse(rs[1].city, "an unwritten row reads as unset, like any NULL Char")

        rs.write_all(city="Leeds")
        self.assertEqual([c.city for c in rs], ["Leeds", "Leeds"])

    # ------------------------------------------------------------------ fetch_related
    async def test_fetch_related_loads_a_one_to_many_for_the_whole_set(self):
        rs, Contact = await self._parent_with_children(3, 2)
        await rs.fetch_related("contacts")
        for index, cursor in enumerate(rs):
            self.assertEqual(
                sorted(c.name for c in cursor.contacts),
                [f"kid-{index}-{k}" for k in range(2)],
            )

    async def test_fetch_related_from_a_cursor_loads_the_whole_set(self):
        """A compute writes `record.fetch_related(...)` inside a loop; on a page that must
        load once for everyone, not once per record."""
        rs, _Contact = await self._parent_with_children(3, 2)
        await rs[0].fetch_related("contacts")
        # loading via ONE cursor must have satisfied the others too
        self.assertEqual(len(rs[2].contacts), 2)

    async def test_fetch_related_resolves_a_many_to_one(self):
        rs, Contact = await self._parent_with_children(2, 2)
        kids = await self.env.conn.fetch(
            f'SELECT * FROM "{Contact._table_name}" WHERE email LIKE $1 ORDER BY id',
            "relk%@columnar.test",
        )
        child_set = ColumnarRecordset.from_rows(kids, Contact)
        await child_set.fetch_related("parent")

        for cursor in child_set:
            record = await Contact.filter(id=cursor.id).first()
            await record.fetch_related("parent")
            self.assertEqual(cursor.parent.id, record.parent.id)
            self.assertEqual(cursor.parent.name, record.parent.name)

    async def test_a_null_many_to_one_resolves_to_none(self):
        rs, _Contact = await self._parent_with_children(2, 1)
        await rs.fetch_related("parent")
        self.assertIsNone(rs[0].parent, "these parents have no parent of their own")

    async def test_fetch_related_is_idempotent(self):
        rs, _Contact = await self._parent_with_children(2, 1)
        await rs.fetch_related("contacts")
        first = rs[0].contacts[0]
        await rs.fetch_related("contacts")
        self.assertTrue(rs[0].contacts[0] is first, "a loaded relation must not reload")

    # ------------------------------------------------------------------ delete + ctx
    async def test_marked_rows_are_deleted_in_one_statement_at_flush(self):
        rs, _records, model = await self._pair(6)
        doomed = [rs[1].id, rs[4].id]
        rs[1].mark_deleted()
        rs[4].mark_deleted()
        self.assertTrue(rs.is_dirty)

        statements = await rs.flush(self.env.conn, model._table_name)
        self.assertEqual(statements, 1, "two deletions must cost one statement")

        left = await self.env.conn.fetch(
            f'SELECT id FROM "{model._table_name}" WHERE id = ANY($1::bigint[])', rs.ids
        )
        self.assertEqual(sorted(r["id"] for r in left),
                         sorted(i for i in rs.ids if i not in doomed))

    async def test_a_row_written_then_deleted_stays_deleted(self):
        """Deletions run after updates, so an update cannot resurrect a deleted row."""
        rs, _records, model = await self._pair(4)
        target = rs[2].id
        rs[2].write(city="doomed")
        rs[2].mark_deleted()
        await rs.flush(self.env.conn, model._table_name)

        still_there = await self.env.conn.fetchval(
            f'SELECT count(*) FROM "{model._table_name}" WHERE id = $1', target
        )
        self.assertEqual(still_there, 0)

    async def test_delete_all_and_context(self):
        rs, _records, model = await self._pair(3)
        # Context is shared by the page: every row reads the page's.
        rs._ctx = {"note": "page"}
        self.assertEqual(rs[2].ctx["note"], "page", "context is the page's, not the row's")
        rs._ctx = {}

        # with_ctx scopes it to ONE call on the page and restores it afterwards — it used
        # to merge the keys into the page for good, so every later write saw them.
        scoped = rs.with_ctx(note="once")
        self.assertEqual(dict(rs.ctx), {}, "with_ctx alone sets nothing")
        scoped.delete_all()
        self.assertEqual(dict(rs.ctx), {})
        self.assertEqual(dict(rs[0].ctx), {})
        await rs.flush(self.env.conn, model._table_name)
        remaining = await self.env.conn.fetchval(
            f'SELECT count(*) FROM "{model._table_name}" WHERE id = ANY($1::bigint[])', rs.ids
        )
        self.assertEqual(remaining, 0)

    async def test_rows_without_an_id_are_not_all_the_same_record(self):
        """Mirrors Model's unsaved-record rule.

        Model compares an id-less record by object identity, because comparing by id makes
        every unsaved row of a model equal to every other — which silently drops writes
        (replacing a form's children with a fresh set of the same length reads as "no
        change"). A projection with no id column must not be the one place that rule stops
        holding.
        """
        Contact = get_model("Contact")
        await Contact.create([
            {"name": f"noid{i}", "email": f"noid{i}@columnar.test"} for i in range(3)
        ])
        rows = await self.env.conn.fetch(
            f'SELECT name FROM "{Contact._table_name}" WHERE email LIKE $1 ORDER BY name',
            "noid%@columnar.test",
        )
        rs = ColumnarRecordset.from_rows(rows, Contact)
        self.assertEqual(len(rs), 3)
        self.assertNotEqual(rs[0], rs[1], "id-less rows must not collapse into one record")
        self.assertEqual(len({rs[0], rs[1], rs[2]}), 3, "nor collapse in a set")
        self.assertEqual(rs[0], rs[0], "but a row is still itself")

    # ---------------------------------------------- non-stored computed fields
    async def test_non_stored_computes_run_for_the_page(self):
        """A non-stored computed field has no column, so without this a cursor cannot
        answer for it at all. Contact declares 14, display_name among them."""
        rs, records, model = await self._pair(6)
        await rs.hydrate_computed()

        for cursor, record in zip(rs, records):
            self.assertEqual(cursor.display_name, record.display_name,
                             f"display_name differs on id={record.id}")

    async def test_a_derived_column_is_never_written_back(self):
        """It has no database column behind it; flushing one would be an error."""
        rs, _records, model = await self._pair(4)
        await rs.hydrate_computed("display_name")
        self.assertFalse(rs.is_dirty, "hydrating a compute must not leave the set dirty")
        self.assertEqual(await rs.flush(self.env.conn, model._table_name), 0)

    async def test_a_cursor_is_accepted_as_a_relation_value(self):
        """A compute filtering by a record it is iterating passes a cursor into Q."""
        rs, Contact = await self._parent_with_children(2, 2)
        kids = await Contact.filter(parent=rs[0]).all()
        self.assertEqual(len(kids), 2, "a cursor must work as a ManyToOne filter value")

    async def test_many_to_many_loads_for_the_page(self):
        """User.groups is a real M2M through a junction table."""
        User = get_model("User")
        rows = await self.env.conn.fetch(f'SELECT * FROM "{User._table_name}" ORDER BY id LIMIT 5')
        rs = ColumnarRecordset.from_rows(rows, User)
        await rs.fetch_related("groups")

        for cursor in rs:
            record = await User.filter(id=cursor.id).include_archived().prefetch_related("groups").first()
            self.assertEqual(
                sorted(g.id for g in cursor.groups),
                sorted(g.id for g in (record.groups or [])),
                f"groups differ for user {cursor.id}",
            )

    async def test_a_cursor_passes_isinstance_as_its_model(self):
        """The write path decides "is this a record?" with isinstance, ~30 times.

        A cursor that fails those checks does not raise — it falls through to the "plain
        value" branch and the relation is stored as NULL. So isinstance is part of the
        record contract, not an implementation detail.
        """
        rs, _records, model = await self._pair(2)
        cursor = rs[0]
        self.assertTrue(isinstance(cursor, Model), "a cursor must read as a Model")
        self.assertTrue(isinstance(cursor, model), "and as its own concrete model")

        other = get_model("Company")
        self.assertFalse(isinstance(cursor, other), "but never as a different model")
        self.assertFalse(isinstance(object(), Model), "and a plain object is still not one")

    async def test_a_cursor_is_stored_as_a_relation_value(self):
        """The end the isinstance contract exists for: the FK must land, not go NULL."""
        rs, _records, model = await self._pair(1)
        parent = rs[0]
        child = await model.create(name="isinstance child", parent=parent)
        stored = await self.env.conn.fetchval(
            f'SELECT parent_id FROM "{model._table_name}" WHERE id = $1', child.id
        )
        self.assertEqual(stored, parent.id, "the cursor's id must reach the column")

    async def test_a_cursor_runs_the_models_own_methods(self):
        """Constraints, computes and action_* are all reached with getattr(record, name).

        A cursor that holds a row but cannot run its model's methods is not a record —
        _validate_constraints alone would be unreachable.
        """
        rs, records, model = await self._pair(2)
        cursor = rs[0]

        # An async model method, bound to this row and reading this row's fields.
        self.assertEqual(await cursor.get_display_name(), await records[0].get_display_name())

        # A plain class attribute is shared, not bound.
        self.assertEqual(cursor._table_name, model._table_name)

    async def test_an_unselected_column_says_so(self):
        """AttributeError reads as "no such field" and sends people hunting a typo."""
        User = get_model("User")
        rows = await self.env.conn.fetch(f'SELECT id, name FROM "{User._table_name}" LIMIT 1')
        rs = ColumnarRecordset.from_rows(rows, User)
        with self.assertRaises(AttributeError) as caught:
            rs[0].email
        self.assertIn("was not selected", str(caught.exception))

    async def test_an_unknown_attribute_still_raises(self):
        """The fallback must not turn every typo into something truthy."""
        rs, _records, _model = await self._pair(1)
        with self.assertRaises(AttributeError):
            rs[0].no_such_thing_at_all

    async def test_the_pre_write_value_survives_a_write(self):
        """Dirty tracking asks "changed from what", not just "changed"."""
        rs, _records, _model = await self._pair(2)
        before = rs[0].name
        rs[0].name = "something else"
        self.assertEqual(rs[0].name, "something else")
        self.assertEqual(rs[0]._original_data["name"], before, "the loaded value must survive")
        self.assertEqual(rs[1]._original_data["name"], rs[1].name, "untouched rows are their own baseline")

    async def test_a_flush_makes_the_written_values_the_baseline(self):
        """Once stored, the new value is what the NEXT change is measured against."""
        rs, _records, model = await self._pair(1)
        rs[0].name = "stored name"
        await rs.flush(self.env.conn, model._table_name)
        self.assertEqual(rs[0]._original_data["name"], "stored name")
        self.assertFalse(rs.is_dirty)

    async def test_a_compute_may_assign_a_field_the_query_did_not_select(self):
        """A Model's _data is an open dict, so computes assign fields nobody selected.

        Without a column made on demand the assignment has nowhere to land, and the engine
        reports the compute as "did not assign" rather than raising — which is how
        Module.get_display_name came back unassigned on 191 of 197 rows.
        """
        User = get_model("User")
        rows = await self.env.conn.fetch(f'SELECT id, name FROM "{User._table_name}" LIMIT 2')
        rs = ColumnarRecordset.from_rows(rows, User)
        rs[0].display_name = "assigned by a compute"
        self.assertEqual(rs[0].display_name, "assigned by a compute")
        self.assertEqual(rs[0]._data.get("display_name"), "assigned by a compute")
        # Empty, not None — see test_writing_an_unloaded_field_creates_its_column: the
        # on-demand column applies the field's converter, so an unassigned row reads the
        # same as one whose value is NULL.
        self.assertNotEqual(
            rs[1].display_name, "assigned by a compute", "other rows stay empty, not sentinel"
        )
        self.assertFalse(rs[1].display_name, "an unassigned row reads as unset")

    async def test_a_non_stored_field_is_never_flushed(self):
        """display_name has no column behind it; making one must not make it writable."""
        User = get_model("User")
        rows = await self.env.conn.fetch(f'SELECT id, name FROM "{User._table_name}" LIMIT 1')
        rs = ColumnarRecordset.from_rows(rows, User)
        rs[0].display_name = "derived only"
        self.assertEqual(await rs.flush(self.env.conn, User._table_name), 0)

    async def test_a_non_field_attribute_is_kept_for_that_row(self):
        """A Model has an open __dict__ and takes whatever the engine hangs on it.

        This used to raise, on the reasoning that a name the model does not declare is a
        typo. But the engine really does attach non-fields to records — _restricted on a
        cross-company relation, per-record scratch during a compute — so refusing them made
        a cursor a record that some engine code simply could not use, for no gain.
        """
        rs, _records, _model = await self._pair(2)
        rs[0]._restricted = True
        self.assertTrue(rs[0]._restricted)
        self.assertFalse(hasattr(rs[1], "_restricted"), "and only for that row")

    async def test_rows_with_different_keys_still_build_one_set(self):
        """A query returns uniform columns; records built in memory do not.

        Taking the shape from row zero either drops a field the other rows carry or raises
        on the first row missing it — both silent ways to lose data.
        """
        Contact = get_model("Contact")
        rows = [
            {"id": 1, "name": "first"},
            {"id": 2, "name": "second", "city": "Bristol"},
        ]
        rs = ColumnarRecordset.from_rows(rows, Contact)
        # "" rather than None: that is Char.from_db_value(None), the same conversion a
        # Model applies to a NULL. The absent key reads as empty, not as a hole.
        self.assertEqual([c.city for c in rs], ["", "Bristol"])
        self.assertEqual([c.name for c in rs], ["first", "second"])

    async def test_the_fk_id_read_works_without_a_fetch(self):
        """record.contact_id returns the FK id directly — a documented read on any model."""
        User = get_model("User")
        record = await User.filter().include_archived().first()
        rows = await self.env.conn.fetch(
            f'SELECT * FROM "{User._table_name}" WHERE id = $1', record.id
        )
        rs = ColumnarRecordset.from_rows(rows, User)
        self.assertEqual(rs[0].contact_id, record.contact_id)

    async def test_a_relation_can_be_assigned_on_one_row(self):
        """save_related writes the loaded value back with setattr after saving the join.

        A relation accessor that only reads makes that an AttributeError, and the write is
        lost — the page's shared join index cannot express one row pointing elsewhere, so
        an assigned value is held for that row and read back first.
        """
        rs, Contact = await self._parent_with_children(2, 2)
        await rs.load_children(self.env.conn, "contacts", Contact, Contact)
        original = list(rs[1].contacts)
        rs[0].contacts = []
        self.assertEqual(rs[0].contacts, [], "the assigned value must win for this row")
        self.assertEqual(
            [c.id for c in rs[1].contacts], [c.id for c in original],
            "and must not touch any other row",
        )

    async def test_the_row_takes_a_batch_of_values_at_once(self):
        """_data.update(...) is how the engine applies a batch of values to a record."""
        rs, _records, _model = await self._pair(1)
        rs[0]._data.update({"name": "batched"}, city="Bath")
        self.assertEqual(rs[0].name, "batched")
        self.assertEqual(rs[0].city, "Bath")

    async def test_the_fk_id_read_resolves_a_record_valued_column(self):
        """A column can hold a resolved RECORD, not a bare id — a Model's _data does.

        Returning it verbatim sends a record into a query as a bind parameter, which fails
        at the wire rather than anywhere a reader would look.
        """
        Contact = get_model("Contact")
        parent = await Contact.create(name="fk-parent", email="fkp@columnar.test")
        child = await Contact.create(name="fk-child", email="fkc@columnar.test", parent=parent[0].id)
        rs = ColumnarRecordset.from_rows([{"id": child[0].id, "parent": parent[0]}], Contact)
        self.assertEqual(rs[0].parent_id, parent[0].id)

    async def test_sorting_moves_every_row_together(self):
        """A cursor is a position, so a reorder that leaves anything behind re-attaches
        values to the wrong row — silently."""
        rs, _records, _model = await self._pair(3)
        rs[0].name = "written to the first row"
        before = [(c.id, c.name) for c in rs]
        rs.sort(key=lambda c: c.id, reverse=True)
        self.assertEqual([(c.id, c.name) for c in rs], list(reversed(before)))
        self.assertEqual(rs._ids, sorted(rs._ids, reverse=True))

    async def test_a_single_row_set_answers_as_that_row(self):
        """`create()` returns a set and callers read fields straight off it. With ONE row
        there is nothing to disambiguate, so this stays exactly as it always was."""
        rs, records, _model = await self._pair(1)
        self.assertEqual(rs.id, records[0].id)
        self.assertEqual(rs.name, records[0].name)
        self.assertEqual(rs._data["id"], records[0].id)

    async def test_a_multi_row_set_refuses_to_answer_as_one(self):
        """Row 0's value is a confident answer to a question nobody asked, and the other
        rows are silently absent — the shape behind a bulk delete that removed one row of
        four. Asking a set of many which record it means is now an error."""
        rs, records, _model = await self._pair(2)
        for attribute in ("id", "name"):
            with self.assertRaises(SingletonError):
                getattr(rs, attribute)
        # The ways to say what you meant all still work.
        self.assertEqual(rs[0].id, records[0].id)
        self.assertEqual([c.id for c in rs], [r.id for r in records])
        self.assertEqual(rs.ids, [r.id for r in records])
        # Engine internals are not a per-record answer, so they keep delegating.
        self.assertEqual(rs._data["id"], records[0].id)

    async def test_reading_a_field_off_an_empty_set_says_so(self):
        """"'name' has no row to read it from" beats an AttributeError about _ids."""
        Contact = get_model("Contact")
        rs = ColumnarRecordset.from_rows([], Contact)
        with self.assertRaises(AttributeError) as caught:
            rs.name
        self.assertIn("no row to read it from", str(caught.exception))

    async def test_a_nested_relation_path_loads_every_hop_for_the_page(self):
        """`order__warehouse` must load each level once for the whole page.

        A per-parent second hop is the N+1 this representation exists to remove, and the
        engine passes nested paths through its own compute-dependency prefetch.
        """
        rs, Contact = await self._parent_with_children(2, 2)
        await rs.fetch_related("contacts__parent")
        children = rs[0].contacts
        self.assertTrue(children, "the first hop must have loaded")
        self.assertEqual(children[0].parent.id, rs[0].id, "and the second hop resolves")

    async def test_two_pages_writing_one_field_resolve_by_flush_order(self):
        """The hazard the identity map exists to prevent.

        A Model comes back from the env identity map, so two reads of one row are the SAME
        object and a pending change is visible to both. Two columnar pages each hold their
        own copy of the values, so the second page's flush writes what it read at load time
        — silently reverting a change the first page has not flushed yet. No error, no
        conflict, last writer wins.
        """
        rs, _records, model = await self._pair(1)
        record_id = rs[0].id

        rs[0].name = "pending, not yet flushed"

        rows = await self.env.conn.fetch(
            f'SELECT * FROM "{model._table_name}" WHERE id = $1', record_id
        )
        second = ColumnarRecordset.from_rows(rows, model)
        second[0].name = "written by the other page"
        await second.flush(self.env.conn, model._table_name)
        await rs.flush(self.env.conn, model._table_name)

        stored = await self.env.conn.fetchval(
            f'SELECT name FROM "{model._table_name}" WHERE id = $1', record_id
        )
        self.assertEqual(
            stored, "pending, not yet flushed",
            "the later flush of the two must win, as it does for a Model",
        )

    async def test_a_second_page_does_not_see_an_unflushed_change(self):
        """The REAL difference the identity map makes — visibility, not data loss.

        A Model comes back from the identity map, so re-reading a row mid-transaction hands
        back the same object and shows a change that has not been flushed. Two columnar
        pages are independent views of the same row until one of them writes, so the second
        reads what the database still holds.

        This is not the last-writer-wins hazard it is easy to assume: a page flushes only
        the columns it marked, so two pages touching different fields both land, and two
        touching the same field resolve by flush order exactly as two Model writes do. What
        is genuinely absent is read-your-own-writes across a re-query.
        """
        rs, records, model = await self._pair(1)
        record_id = rs[0].id
        rs[0].name = "changed, not flushed"

        rows = await self.env.conn.fetch(
            f'SELECT * FROM "{model._table_name}" WHERE id = $1', record_id
        )
        second = ColumnarRecordset.from_rows(rows, model)
        self.assertNotEqual(
            second[0].name, "changed, not flushed",
            "a fresh page reads the database, not another page's pending change",
        )

        # The Model path, for contrast: the same row re-read is the same object. Only
        # meaningful while .all() still returns Models — once it returns pages this
        # comparison is between two cursors and says nothing about the identity map.
        again = await model.filter(id=record_id).first()
        # isinstance() deliberately says a cursor IS its model, so it cannot answer this —
        # ask what the class actually is.
        if not isinstance(again, Cursor):
            self.assertTrue(again is records[0], "the identity map hands back the same instance")

    async def test_a_json_value_changed_in_place_is_still_written(self):
        """`record.settings["x"] = 1` never assigns, so nothing marks the column dirty.

        This is the silent shape: no error, no conflict, the write simply never happens. A
        Model catches it by deep-copying JSON on load and diffing at flush; a column does
        the same, for JSON only — every other type is immutable in practice and diffing them
        all would pay for a comparison per row per flush to catch nothing.
        """
        User = get_model("User")
        record = await User.filter().include_archived().first()
        rows = await self.env.conn.fetch(
            f'SELECT * FROM "{User._table_name}" WHERE id = $1', record.id
        )
        rs = ColumnarRecordset.from_rows(rows, User)

        json_field = next(
            (n for n, f in User._fields.items()
             if type(f).__name__ == "JSON" and f.store and n in rs._columns),
            None,
        )
        if json_field is None:
            self.skipTest("no stored JSON field on User to mutate")

        current = rs[0]._data.get(json_field)
        if not isinstance(current, dict):
            rs[0].write(**{json_field: {}})
            await rs.flush(self.env.conn, User._table_name)
            current = rs[0]._data.get(json_field)

        current["columnar_probe"] = 1          # in place: no assignment anywhere
        self.assertTrue(rs.is_dirty, "an in-place change must register as dirty")
        self.assertEqual(await rs.flush(self.env.conn, User._table_name), 1)

        stored = await self.env.conn.fetchval(
            f'SELECT "{json_field}" FROM "{User._table_name}" WHERE id = $1', record.id
        )
        if isinstance(stored, str):
            import json as _json
            stored = _json.loads(stored)
        self.assertEqual(stored.get("columnar_probe"), 1, "the mutation must reach the row")

    async def test_assigning_an_unsaved_record_to_a_relation_reads_back(self):
        """Two unsaved records are not the same record: the second assignment must win.

        The value has to survive as a RECORD, not as the id extracted from it — an unsaved
        record has no id, so storing the key stores None and the read back is empty.
        """
        Contact = get_model("Contact")
        holder = await Contact.create(name="Holder", email="holder@columnar.test")
        rows = await self.env.conn.fetch(
            f'SELECT * FROM "{Contact._table_name}" WHERE id = $1', holder[0].id
        )
        rs = ColumnarRecordset.from_rows(rows, Contact)

        first = await Contact.new({"name": "Unsaved First"})
        second = await Contact.new({"name": "Unsaved Second"})
        rs[0].parent = first
        rs[0].parent = second

        self.assertEqual(rs[0].parent.name, "Unsaved Second", "the later assignment wins")
        self.assertEqual(
            rs[0]._data.get("parent").name, "Unsaved Second",
            "and _data must show the record, which is where callers read it",
        )

    async def test_reassigning_parent_through_a_real_first_read(self):
        """The engine-level shape of the unsaved-reassignment test, step-asserted.

        The from_rows variant of this passes while the engine test fails, so the difference
        is in how a page built by .first() names or handles the parent column — each step
        asserts separately so the failure identifies its own layer.
        """
        Contact = get_model("Contact")
        made = await Contact.create(name="Probe Holder", email="probe-holder@columnar.test")
        first = await Contact.new({"name": "Unsaved First"})
        second = await Contact.new({"name": "Unsaved Second"})

        holder = await Contact.filter(id=made[0].id).first()
        if not isinstance(holder, Cursor):
            self.skipTest("Model path — this probes the columnar read")

        cols = sorted(holder._set._columns)
        holder.parent = first
        holder.parent = second

        stored_col = holder._set._columns.get("parent")
        stored_rel = holder._set._relation_values.get("parent")
        readback = holder._data.get("parent")
        self.assertIsNotNone(
            readback,
            f"columns={cols[:8]}... has_parent_col={stored_col is not None} "
            f"col_value={stored_col.values[holder._i] if stored_col else 'N/A'!r} "
            f"rel_values={stored_rel!r}",
        )
        self.assertEqual(readback.name, "Unsaved Second")


class ColumnarRelationShapesTest(TestCase):
    """Relation shapes the page loader got wrong, each found as a 500 in the real app.

    They are one defect class — a relation whose key does not live where the loader
    assumed — and every one of them resolved cleanly on the Model path, so nothing but a
    read through the columnar path catches them. `tests/columnar_sweep.py` walks all of
    them across every installed model against a database with data; these pin the
    individual shapes so a regression names itself.
    """

    async def _page(self, model, **filters):
        page = await model.filter(**filters).all()
        if not isinstance(page, ColumnarRecordset):
            self.skipTest("Model path — this probes the columnar read")
        return page

    async def test_one_to_many_child_fk_is_named_by_the_collection(self):
        """A OneToMany's OWN `related_name` names the child field pointing back.

        Scanning the child for a ManyToOne whose `related_name` equals the collection's
        name only works when the two were declared as a matched pair. A child FK shared by
        more than one parent collection carries a different `related_name`, and the scan
        found nothing: "no foreign key on ProductEcommerceImage back to 'additional_images'".
        """
        from fullfinity.engine.fields import OneToMany

        checked = 0
        for model_name in sorted(self.env.model_cache):
            try:
                model = get_model(model_name)
            except Exception:
                # A CustomModel built at runtime by another test (the Builder suite makes
                # one) can outlive the savepoint that removed its row and linger in the
                # cache unresolvable. This audit is about DECLARED OneToMany/related_name
                # pairs, so a stale dynamic entry is not its business — and letting it
                # raise made this pass alone and fail in a full run.
                continue
            if getattr(model, "_transient", False):
                continue
            for name, field in (model._fields or {}).items():
                if not isinstance(field, OneToMany) or not field.related_name:
                    continue
                child = get_model(field.related_model)
                # The declared name must BE a field on the child. Anything else means the
                # loader is guessing.
                self.assertIn(
                    field.related_name, child._fields or {},
                    f"{model_name}.{name} declares related_name={field.related_name!r}, "
                    f"which {field.related_model} does not have",
                )
                checked += 1
        self.assertTrue(checked, "no OneToMany with a related_name was installed")

    async def test_a_relation_read_never_hands_back_a_proxy_after_awaiting(self):
        """`await record.relation` must return a VALUE.

        Awaiting is the caller's request for the thing itself. Returning another proxy
        deferred the failure to whoever touched it next — `serialize()` awaits a requested
        relation exactly once and emits the result, so a proxy reached the JSON encoder
        ("cannot serialize LazyPageRelation").
        """
        from fullfinity.engine.models import LazyRelation

        Contact = get_model("Contact")
        await Contact.create(name="Proxy Parent", email="proxy-parent@columnar.test")
        page = await self._page(Contact, email="proxy-parent@columnar.test")

        value = getattr(page[0], "parent")
        if isinstance(value, LazyRelation):
            resolved = await value
            self.assertFalse(
                isinstance(resolved, LazyRelation),
                "awaiting a page relation returned another proxy",
            )

    async def test_an_unloaded_many_to_one_still_answers_id(self):
        """`record.relation.id` is the foreign key, and the page is holding it.

        A Model answers this by coming back from the identity map with the relation already
        resolved; a page has no equivalent, so the same app code raised "not fetched"
        against a page and worked against a record.
        """
        Contact = get_model("Contact")
        parent = await Contact.create(name="Id Parent", email="id-parent@columnar.test")
        await Contact.create(
            name="Id Child", email="id-child@columnar.test", parent=parent[0].id
        )
        page = await self._page(Contact, email="id-child@columnar.test")

        self.assertEqual(page[0].parent.id, parent[0].id)

    async def test_super_resolves_inside_a_model_method(self):
        """Zero-argument `super()` must work with a cursor as `self`.

        Its check is C-level and does not consult the metaclass isinstance hook: it tests
        `Py_TYPE(self)`, then falls back to reading `self.__class__`. Every
        `await super().method(...)` in an __inherit__ chain raised "super(type, obj): obj
        must be an instance or subtype of type" — on a Transfer, the whole procurement path.
        """
        Contact = get_model("Contact")
        await Contact.create(name="Super Probe", email="super-probe@columnar.test")
        page = await self._page(Contact, email="super-probe@columnar.test")
        cursor = page[0]

        self.assertTrue(cursor.__class__ is type(cursor)._model)
        # Exactly the check zero-arg `super()` performs: the class the method is defined
        # in, against the object. This raised TypeError before the cursor reported the
        # model as its __class__.
        self.assertIsNotNone(super(Contact, cursor))
        self.assertTrue(isinstance(cursor, Contact))

    async def test_a_recordset_delegates_the_models_private_methods(self):
        """`self._helper(...)` inside a compute, where `self` is the whole recordset.

        The Model path answers it by delegating to the first record. Refusing every
        underscore name turned that into `AttributeError: _stock_supply_dates` mid-compute.
        """
        Contact = get_model("Contact")
        await Contact.create(name="Private Probe", email="private-probe@columnar.test")
        page = await self._page(Contact, email="private-probe@columnar.test")

        # `_complete_from_db` is a real Model method; the set must reach it.
        self.assertTrue(callable(page._complete_from_db))
        with self.assertRaises(AttributeError):
            page._not_a_method_on_any_model

    async def test_recordlist_of_cursors_prefetches_nested_paths(self):
        """`RecordList(rows).fetch_related("a__b__c")` must load all three hops.

        Routing a list of cursors through the Model-path prefetcher loaded only the first;
        the second had nothing to walk from, so the third read back as an unloaded proxy —
        in a compute that had just prefetched exactly that path.
        """
        from fullfinity.engine.models import LazyRelation, RecordList

        Contact = get_model("Contact")
        grand = await Contact.create(name="G", email="g@columnar.test")
        parent = await Contact.create(name="P", email="p@columnar.test", parent=grand[0].id)
        await Contact.create(name="C", email="c@columnar.test", parent=parent[0].id)

        page = await self._page(Contact, email="c@columnar.test")
        await RecordList(list(page)).fetch_related("parent", "parent__parent")

        self.assertFalse(isinstance(page[0].parent, LazyRelation))
        self.assertFalse(isinstance(page[0].parent.parent, LazyRelation))
        self.assertEqual(page[0].parent.parent.id, grand[0].id)

    async def test_a_cached_model_never_becomes_a_column_value(self):
        """A page built from the env cache must hold DATA, not another representation.

        A Model's `_data` holds resolved relations as Models. Copied into a column, the page
        hands one straight back on a relation read, and traversal continues on the Model
        path from there — where the page's batched fetch_related cannot reach it.
        """
        from fullfinity.engine.columnar import _page_row_from_cache
        from fullfinity.engine.models import Model as _Model

        Contact = get_model("Contact")
        parent = await Contact.create(name="Cache Parent", email="cache-p@columnar.test")
        child = await Contact.create(
            name="Cache Child", email="cache-c@columnar.test", parent=parent[0].id
        )
        loaded = await Contact.filter(id=child[0].id).prefetch_related("parent").first()
        if isinstance(loaded, Cursor):
            loaded = (await Contact.filter(id=child[0].id).all())[0]

        row = _page_row_from_cache(Contact, dict(loaded._data))
        for key, value in row.items():
            self.assertFalse(
                isinstance(value, _Model), f"{key!r} carried a Model into a column"
            )
        self.assertEqual(row.get("parent"), parent[0].id, "the FK keeps its id")
