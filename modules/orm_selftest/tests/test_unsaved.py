# SPDX-License-Identifier: Apache-2.0
"""Records that have never been written — wizards, UI effects, defaults, line grids.

`Model.new()` is the single door to all of it, and none of it can be checked by comparing
a record against its row, because there is no row. Every assertion here names the value it
expects instead.

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k unsaved
"""

import asyncpg

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import serialize


class _Base(TestCase):
    async def _hub(self, **vals):
        Hub = get_model("OrmHub")
        vals.setdefault("name", "Hub")
        return (await Hub.create(**vals))[0]


class UnsavedRelationTest(_Base):
    """A to-one whose value is a record that has never been written."""

    async def test_an_unsaved_parent_is_reachable_from_its_child(self):
        """The defect: a to-one goes into the FK COLUMN, which holds a foreign key, and a
        record never written has none. The value was stored where no read looks — reads
        resolve a relation through `<name>_id` — so a line added before its parent was
        saved came out with its links empty."""
        Wizard, Line = get_model("OrmWizard"), get_model("OrmWizardLine")
        parent = await Wizard.new({"name": "Unsaved Parent"})
        self.assertFalse(parent.id and parent.id > 0, "the parent must be unsaved")

        line = await Line.new({"wizard": parent, "name": "Line"})
        self.assertIsNotNone(
            line.wizard,
            "the line cannot see the unsaved parent it was given — the value is present "
            "and unreachable, so the line's defaults and effects run against nothing",
        )
        self.assertIs(line.wizard, parent, "the line must hold the very object it was given")
        self.assertEqual(line.wizard.name, "Unsaved Parent")

    async def test_a_child_in_the_parents_payload_can_see_the_parent(self):
        """The editable line grid: children posted inside the parent's own payload."""
        Wizard = get_model("OrmWizard")
        wizard = await Wizard.new({"name": "Grid", "lines": [{"name": "A"}, {"name": "B"}]})
        self.assertEqual(len(wizard.lines), 2)
        for line in wizard.lines:
            self.assertIs(line.wizard, wizard, "each child must point at the parent it was posted inside")
        # And the child's own related_field resolves through that back-reference.
        self.assertEqual(await wizard.lines[0].wizard_name, "Grid")

    async def test_a_saved_relation_given_by_id_round_trips(self):
        hub = await self._hub(name="Real")
        wizard = await get_model("OrmWizard").new({"name": "W", "hub": hub.id})
        self.assertEqual(wizard.hub_id, hub.id)
        await wizard.fetch_related("hub")
        self.assertEqual(wizard.hub.name, "Real")


class UnpostedVersusClearedTest(_Base):
    """Two opposite facts that the engine's own seeding makes look identical.

    Every stored field is given an empty slot so a wizard can read its own untouched
    fields. That makes "the payload never mentioned this" indistinguishable from "the
    payload set this to null" — and a UI effect posts the row being edited, not the whole
    record, so both cases arrive constantly.
    """

    async def _form(self):
        hub = await self._hub(name="Attached")
        Form = get_model("OrmForm")
        return (await Form.create(name="F", hub=hub.id, quantity=2.0))[0], hub

    async def test_a_relation_the_payload_omitted_resolves_from_the_row(self):
        form, hub = await self._form()
        rebuilt = await get_model("OrmForm").new({"id": form.id, "quantity": 5.0}, False)
        self.assertEqual(
            rebuilt.hub_id,
            hub.id,
            "a relation the payload never mentioned came back empty — 'not posted' is "
            "being treated as 'posted as null', which silently unlinks it on save",
        )

    async def test_a_relation_the_payload_cleared_stays_cleared(self):
        form, _hub = await self._form()
        rebuilt = await get_model("OrmForm").new({"id": form.id, "hub": None}, False)
        self.assertIsNone(
            rebuilt.hub_id,
            "a deliberate clear was undone by a re-read of the row — the value the user "
            "removed comes back",
        )

    async def test_the_two_cases_survive_a_save(self):
        """The distinction only matters because it reaches the database."""
        form, hub = await self._form()

        omitted = await get_model("OrmForm").new({"id": form.id, "quantity": 9.0}, False)
        await omitted.update(quantity=9.0)
        await get_model("OrmForm").flush()
        row = await self.env.conn.fetchrow(
            f'SELECT hub_id, quantity FROM "{get_model("OrmForm")._table_name}" WHERE id = $1',
            form.id,
        )
        self.assertEqual(row["hub_id"], hub.id, "saving a partial payload unlinked a relation it never mentioned")
        self.assertEqual(row["quantity"], 9.0)


class TransientIsolationTest(_Base):
    """A transient has no table. Nothing it does may go looking for one."""

    async def test_no_table_exists_for_a_transient(self):
        model = get_model("OrmWizard")
        count = await self.env.conn.fetchval(
            "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = $1",
            model._table_name,
        )
        self.assertEqual(count, 0, "a transient model must not have a table")

    async def test_fetch_related_on_a_transient_queries_nothing(self):
        """It shipped as `relation "adjustquantitywizard" does not exist`."""
        wizard = await get_model("OrmWizard").new(
            {"name": "W", "lines": [{"name": "A"}]}
        )
        try:
            await wizard.fetch_related("lines")
        except asyncpg.exceptions.UndefinedTableError as exc:
            self.fail(f"fetch_related on a transient queried a table it does not have: {exc}")
        self.assertEqual(len(wizard.lines), 1)

    async def test_a_transient_can_still_reach_a_persisted_relation(self):
        hub = await self._hub(name="Real")
        wizard = await get_model("OrmWizard").new({"name": "W", "hub": hub.id})
        await wizard.fetch_related("hub")
        self.assertEqual(wizard.hub.name, "Real")


class UiEffectTest(_Base):
    """The client applies exactly the reported change set — no more, no less.

    Under-reporting hides a value the effect produced; over-reporting overwrites what the
    client already holds, which is how a relation the user had just cleared came back.
    """

    async def test_the_reported_set_is_exactly_what_moved(self):
        hub = await self._hub(name="acme")
        wizard = await get_model("OrmWizard").new({"name": "W", "quantity": 3.0}, False)
        wizard.hub = hub

        wizard, changed = await wizard.trigger_ui_effects("hub")
        self.assertEqual(wizard.hub_label, "ACME")
        self.assertEqual(wizard.total, 30.0)
        self.assertEqual(
            set(changed),
            {"hub_label", "total"},
            "the reported change set does not match what the effect actually moved",
        )

    async def test_an_effect_can_ask_the_client_to_open_something(self):
        """`request_ui_action` — the escape hatch for a change that poses a QUESTION.

        An effect answers with values, which cannot express "which combination did you
        mean?". The request rides back on the same round trip so the client dispatches it
        through the action handler it already has.
        """
        from fullfinity.engine.context import ui_action_ctx

        token = ui_action_ctx.set(None)
        try:
            wizard = await get_model("OrmWizard").new({"name": "ask"}, False)
            await wizard.trigger_ui_effects("name")
            self.assertEqual(
                (ui_action_ctx.get() or {}).get("type"),
                "notify",
                "the effect asked the client to open something and nothing was carried back",
            )
        finally:
            ui_action_ctx.reset(token)

    async def test_asking_outside_an_effect_is_ignored_rather_than_raising(self):
        """A create/update path has no client waiting on it. Dropping the request there is
        better than raising in a code path someone reached by importing a spreadsheet."""
        from fullfinity.engine.context import ui_action_ctx

        token = ui_action_ctx.set(None)
        try:
            wizard = await get_model("OrmWizard").new({"name": "W"}, False)
            wizard.request_ui_action({"type": "notify", "message": "nobody is listening"})
            self.assertIsNone(ui_action_ctx.get())
        finally:
            ui_action_ctx.reset(token)

    async def test_the_trigger_field_is_never_echoed_back(self):
        """The client already holds the value it just sent. Echoing it back overwrites the
        client's own state — and a relation the user CLEARED comes back as a null the
        client reads as 'nothing to save', so the old value survives."""
        wizard = await get_model("OrmWizard").new({"name": "W", "quantity": 2.0}, False)
        _wizard, changed = await wizard.trigger_ui_effects("quantity")
        self.assertNotIn("quantity", changed)
        self.assertIn("total", changed)

    async def test_an_effect_may_not_write_to_the_database(self):
        """A UI effect runs on every keystroke against an unsaved record. Persisting from
        one would write a record the user never asked to save."""
        from fullfinity.engine.base import FullfinityError

        wizard = await get_model("OrmWizard").new({"name": "W"}, False)
        with self.assertRaises(FullfinityError):
            await _write_from_effect(wizard)


async def _write_from_effect(wizard):
    from fullfinity.engine.context import ui_effect_ctx

    token = ui_effect_ctx.set(True)
    try:
        await get_model("OrmHub").create(name="written from an effect")
    finally:
        ui_effect_ctx.reset(token)


class UnsavedSerializationTest(_Base):
    """The last thing the ui-effect endpoint does to an unsaved record."""

    async def test_an_unsaved_record_serializes(self):
        hub = await self._hub(name="acme")
        wizard = await get_model("OrmWizard").new(
            {"name": "W", "hub": hub.id, "quantity": 2.0, "lines": [{"name": "A"}]}
        )
        payload = await serialize(wizard, ["name", "hub", "quantity", "total", "lines"])
        self.assertEqual(payload["name"], "W")
        self.assertEqual(len(payload["lines"]), 1)


class DefaultsOnUnsavedTest(_Base):
    """Defaults resolve before anything is saved, and an explicit value beats a default."""

    async def test_a_default_applies_when_the_field_is_omitted(self):
        flags = await get_model("OrmFlags").new({"name": "Row"})
        self.assertEqual(flags.constant_default, "constant")
        self.assertEqual(flags.number_default, 42)
        self.assertTrue(flags.flag_default)
        self.assertEqual(flags.choice_default, "Beta")
        self.assertEqual(flags.callable_default, "derived-Row")

    async def test_an_explicit_value_is_not_overwritten_by_a_default(self):
        flags = await get_model("OrmFlags").new(
            {"name": "Row", "constant_default": "mine", "number_default": 1}
        )
        self.assertEqual(flags.constant_default, "mine")
        self.assertEqual(flags.number_default, 1)

    async def test_an_explicit_none_is_not_overwritten_by_a_default(self):
        """A user clearing a field is not the same as never setting it."""
        flags = await get_model("OrmFlags").new({"name": "Row", "constant_default": None})
        # A Char reads its empty state as "" rather than None — the tree-wide convention,
        # pinned in test_scalars. What matters here is that the DEFAULT did not reassert
        # itself over the user's deliberate clear.
        self.assertEqual(flags.constant_default, "")


class ClientRowKeyTest(_Base):
    """Row keys as the BROWSER sends them, which is not how `new()` mints them.

    This axis was missing entirely, and it cost a production error. Every other unsaved
    test here goes through `new()`, which stamps a NEGATIVE INTEGER temp id — so they all
    exercised the harmless shape. The client used to mint `VirtualID_6556516019`, a STRING,
    and a string reaching a query parameter typed `bigint[]` makes the driver reject the
    whole statement: picking a product on an unsaved sale order line died inside a tax
    lookup with "'str' object cannot be interpreted as an integer".

    The client now mints negative integers too, but that is not why these pass. A row that
    was never written has no rows in a join table and nothing pointing at it under a foreign
    key, whatever its key LOOKS like — so the loaders skip the query rather than trusting
    the id's type. Third-party API callers can post anything, and the engine is the boundary.
    """

    async def _tags(self):
        return await get_model("OrmTag").create([{"name": "red"}, {"name": "blue"}])

    async def test_a_string_row_key_does_not_reach_a_many_to_many_query(self):
        record = await get_model("OrmHub").new(
            {"id": "VirtualID_6556516019", "name": "Unsaved"}
        )
        await record.fetch_related("tags")
        self.assertEqual(len(record.tags or []), 0, "an unwritten row has no members")

    async def test_a_string_row_key_does_not_reach_a_one_to_many_query(self):
        record = await get_model("OrmHub").new(
            {"id": "VirtualID_6556516019", "name": "Unsaved"}
        )
        await record.fetch_related("spokes")
        self.assertEqual(len(record.spokes or []), 0)

    async def test_a_negative_row_key_is_treated_the_same(self):
        """The client's new convention, and the engine's own."""
        record = await get_model("OrmHub").new({"id": -7, "name": "Unsaved"})
        await record.fetch_related("tags")
        await record.fetch_related("spokes")
        self.assertEqual(len(record.tags or []), 0)

    async def test_an_assigned_relation_survives_the_skipped_load(self):
        """Skipping the query must not discard what the payload carried — the assignment is
        the only copy of that value in existence for a row with no id."""
        tags = await self._tags()
        record = await get_model("OrmHub").new(
            {"id": "VirtualID_42", "name": "Unsaved", "tags": [t.id for t in tags]}
        )
        await record.fetch_related("tags")
        self.assertEqual(
            {t.id for t in record.tags}, {t.id for t in tags},
            "the posted membership was thrown away by a load that had nothing to load",
        )

    async def test_a_saved_row_still_loads_its_relations(self):
        """The guard must not silence a real row — the failure mode of a filter is to
        filter too much."""
        tags = await self._tags()
        hub = await self._hub(name="Saved")
        await hub.update(tags=[["link", [tags[0].id]]])

        fresh = await get_model("OrmHub").filter(id=hub.id).first()
        await fresh.fetch_related("tags")
        self.assertEqual([t.id for t in fresh.tags], [tags[0].id])
