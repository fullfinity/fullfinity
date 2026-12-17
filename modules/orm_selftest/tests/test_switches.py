# SPDX-License-Identifier: Apache-2.0
"""The model-level switches, and the field kwargs that change how a value is stored.

Two of the switches are acquired by declaring a FIELD rather than by choosing them, which
makes them the easiest behaviour in the ORM to gain by accident and the least likely to be
reviewed. They are asserted here for exactly that reason.

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k switches
"""

from fullfinity.engine.base import get_model, FullfinityError
from fullfinity.engine.testing import TestCase


class ArchivableTest(TestCase):
    """`_archivable`, derived from declaring an `active` Boolean."""

    async def test_declaring_active_makes_the_model_archivable(self):
        self.assertTrue(
            get_model("OrmArchivable")._archivable,
            "a model declaring `active` must be archivable — the archive action and the "
            "default read filter both key on this",
        )
        self.assertFalse(
            get_model("OrmOrdered")._archivable,
            "a model with no `active` field must NOT be archivable",
        )

    async def test_an_archived_record_is_excluded_from_a_default_read(self):
        Archivable = get_model("OrmArchivable")
        live = (await Archivable.create(name="Live"))[0]
        gone = (await Archivable.create(name="Gone", active=False))[0]

        found = {r.id for r in await Archivable.filter(name__in=["Live", "Gone"]).all()}
        self.assertIn(live.id, found)
        self.assertNotIn(
            gone.id, found, "an archived record must not appear in an unfiltered read"
        )

    async def test_an_archived_record_is_still_reachable_when_asked_for(self):
        Archivable = get_model("OrmArchivable")
        gone = (await Archivable.create(name="Gone", active=False))[0]
        found = await Archivable.filter(id=gone.id, active=False).first()
        self.assertIsNotNone(
            found, "archiving hides a record from the default read; it does not delete it"
        )


class SystemProtectedTest(TestCase):
    """`_system_protected`, derived from declaring an `is_system` Boolean."""

    async def test_declaring_is_system_protects_the_model(self):
        self.assertTrue(get_model("OrmProtected")._system_protected)
        self.assertFalse(get_model("OrmOrdered")._system_protected)

    async def test_a_system_record_refuses_deletion(self):
        Protected = get_model("OrmProtected")
        seeded = (await Protected.create(name="Seeded", is_system=True))[0]
        with self.assertRaises(FullfinityError):
            await seeded.delete()
        self.assertIsNotNone(await Protected.filter(id=seeded.id).first())

    async def test_an_ordinary_record_on_the_same_model_still_deletes(self):
        """The guard is per-RECORD, not per-model — otherwise the flag would be a lock."""
        Protected = get_model("OrmProtected")
        ordinary = (await Protected.create(name="Ordinary", is_system=False))[0]
        await ordinary.delete()
        self.assertIsNone(await Protected.filter(id=ordinary.id).first())


class OrderByTest(TestCase):
    """`_order_by` — the sort an unordered read inherits."""

    async def test_the_default_order_applies_without_an_explicit_order_by(self):
        Ordered = get_model("OrmOrdered")
        await Ordered.create([
            {"name": "b", "sequence": 20},
            {"name": "a", "sequence": 10},
            {"name": "c", "sequence": 10},
        ])
        rows = await Ordered.filter(name__in=["a", "b", "c"]).all()
        # sequence ASC first, then name ASC — the second key is what proves the whole
        # list is honoured rather than just its head.
        self.assertEqual([r.name for r in rows], ["a", "c", "b"])

    async def test_an_explicit_order_by_overrides_the_default(self):
        Ordered = get_model("OrmOrdered")
        await Ordered.create([{"name": "a", "sequence": 10}, {"name": "b", "sequence": 20}])
        rows = await Ordered.filter(name__in=["a", "b"]).order_by("name DESC").all()
        self.assertEqual([r.name for r in rows], ["b", "a"])


class ThroughFieldsTest(TestCase):
    """A SELF-referential ManyToMany, and the hand-written join model behind it."""

    async def test_a_self_referential_m2m_links_the_named_sides(self):
        Linked = get_model("OrmLinked")
        first = (await Linked.create(name="first"))[0]
        second = (await Linked.create(name="second"))[0]
        await first.update(peers=[["link", [second.id]]])

        fresh = await Linked.filter(id=first.id).prefetch_related("peers").first()
        self.assertEqual([p.id for p in fresh.peers], [second.id])

    async def _chain(self):
        """a → b → c: a's peers are [b], b's are [c]. So b is a peer OF a, c a peer of b."""
        Linked = get_model("OrmLinked")
        a, b, c = await Linked.create([{"name": "a"}, {"name": "b"}, {"name": "c"}])
        await a.update(peers=[["link", [b.id]]])
        await b.update(peers=[["link", [c.id]]])
        return Linked, a, b, c

    async def test_the_reverse_side_reads_the_link_from_the_other_end(self):
        """The generated reverse (`peer_of`) shares the forward's link table, so it must read
        it from the OTHER column. It used to read the same one, and handed back what a record
        links TO instead of what links to it — task dependents came back as dependencies,
        silently (fullfinity/fullfinity#482)."""
        Linked, a, b, c = await self._chain()
        rows = await Linked.filter(id__in=[a.id, b.id, c.id]).prefetch_related("peers", "peer_of").all()
        by_name = {r.name: r for r in rows}
        self.assertEqual([p.name for p in by_name["a"].peer_of], [])
        self.assertEqual([p.name for p in by_name["b"].peer_of], ["a"])
        self.assertEqual([p.name for p in by_name["c"].peer_of], ["b"])
        self.assertEqual([p.name for p in by_name["b"].peers], ["c"])

    async def test_filters_follow_each_side_from_its_own_end(self):
        """`Q(peers__id=X)` finds what links TO X; `Q(peer_of__id=X)` what X links to. Both
        sides used to resolve to one column and match the record itself."""
        Linked, a, b, c = await self._chain()
        linking_to_b = await Linked.filter(peers__id=b.id).all()
        self.assertEqual([r.name for r in linking_to_b], ["a"])
        b_links_to = await Linked.filter(peer_of__id=b.id).all()
        self.assertEqual([r.name for r in b_links_to], ["c"])
        self.assertEqual([r.name for r in await Linked.filter(peers__in=[c.id]).all()], ["b"])

    async def test_a_count_over_the_reverse_side_counts_what_links_here(self):
        Linked, a, b, c = await self._chain()
        rows = await Linked.filter(id__in=[a.id, b.id, c.id]).order_by("name ASC").all()
        self.assertEqual([r.peer_of_count for r in rows], [0, 1, 1])

    async def test_the_join_model_is_marked_as_plumbing(self):
        """`_is_through_table` exempts it from record rules — a rule applied to a join row
        would filter the relation rather than the records."""
        self.assertTrue(get_model("FkOrmLinkedPeer")._is_through_table)


class TrackedTest(TestCase):
    """`_track` — field changes are logged to the record's messages."""

    async def test_the_model_is_marked_tracked(self):
        self.assertTrue(get_model("OrmTracked")._track)

    async def test_a_tracked_change_is_logged(self):
        Tracked = get_model("OrmTracked")
        record = (await Tracked.create(name="T"))[0]
        await record.update(state="Done")
        await Tracked.flush()

        Message = get_model("Message")
        logged = await Message.filter(model="OrmTracked", document=record.id).all()
        self.assertTrue(
            len(logged) > 0,
            "a tracked field changed and nothing reached the record's messages — the audit trail the "
            "flag promises is not being written",
        )

    async def test_a_derived_field_is_not_logged_unless_it_asks_to_be(self):
        """`track` is three-valued so "nobody said" is separable from "the author said yes".

        Both fields below are computed from `name`, so neither was edited by a person. The
        one that says nothing is a consequence of the `name` change sitting next to it in
        the same entry; the one that says `track=True` is an event in its own right.
        """
        Tracked = get_model("OrmTracked")
        record = (await Tracked.create(name="T"))[0]
        # Written the way a form save arrives — the computed values come back with the
        # payload, which is how a rollup reaches `update()` as an ordinary val at all.
        await record.update(name="Tracked", name_length=7, size="Long")
        await Tracked.flush()

        Message = get_model("Message")
        entries = await Message.filter(
            model="OrmTracked", document=record.id, message_type="Tracking"
        ).all()
        changed = [
            change
            for entry in entries
            for change in ((entry.tracking_changes or {}).get("changes") or [])
        ]
        fields = {change["field"] for change in changed}

        self.assertIn("name", fields, "an authored field stopped being logged")
        self.assertIn(
            "size",
            fields,
            "a derived field that declares track=True lost its line — there is now no way "
            "for a computed value that IS an event (payment_status reaching Paid) to be "
            "logged at all",
        )
        self.assertNotIn(
            "name_length",
            fields,
            "a derived field nobody asked for is still being logged — the rollup noise "
            "this default exists to remove is back",
        )

    async def test_a_money_change_carries_the_currency_it_is_held_in(self):
        """Without this the panel prints the raw Python float — no symbol, no separators,
        no currency precision, which is how a total once read as `2082239.5`."""
        Tracked = get_model("OrmTracked")
        currency = await get_model("Currency").filter(name="USD").first()
        self.assertIsNotNone(currency, "the zoo needs a seeded currency to denominate in")

        record = (await Tracked.create(name="T", currency=currency.id))[0]
        await record.update(amount=2082239.5)
        await Tracked.flush()

        Message = get_model("Message")
        entries = await Message.filter(
            model="OrmTracked", document=record.id, message_type="Tracking"
        ).all()
        money = [
            change
            for entry in entries
            for change in ((entry.tracking_changes or {}).get("changes") or [])
            if change["field"] == "amount"
        ]
        self.assertEqual(len(money), 1, "the money change was not logged")
        self.assertEqual(money[0]["new"], 2082239.5, "the amount must stay a NUMBER")
        self.assertEqual(
            money[0].get("currency", {}).get("symbol"),
            currency.symbol,
            "the entry resolved no currency, so nothing downstream can print the amount",
        )

    async def test_money_on_a_non_stored_currency_does_not_break_the_write(self):
        """A currency with no column must still leave the record writable.

        The log resolves the currency an amount is held in; asking the DATABASE for it
        assumes a column, and a computed relation has none. The failure was not a missing
        symbol — the driver error aborted the surrounding transaction, so the update that
        triggered the log entry died too.
        """
        Tracked = get_model("OrmTracked")
        currency = await get_model("Currency").filter(name="USD").first()
        record = (await Tracked.create(name="T", currency=currency.id))[0]

        await record.update(live_amount=99.0)
        await Tracked.flush()

        fresh = await Tracked.filter(id=record.id).first()
        self.assertEqual(fresh.live_amount, 99.0, "the write itself did not survive")

        Message = get_model("Message")
        entries = await Message.filter(
            model="OrmTracked", document=record.id, message_type="Tracking"
        ).all()
        money = [
            change
            for entry in entries
            for change in ((entry.tracking_changes or {}).get("changes") or [])
            if change["field"] == "live_amount"
        ]
        self.assertEqual(len(money), 1, "the money change was not logged")
        self.assertEqual(
            money[0].get("currency", {}).get("symbol"),
            currency.symbol,
            "a computed currency still has to resolve — it is read, not joined",
        )

    async def test_a_creation_is_logged_as_an_event_not_a_change(self):
        Tracked = get_model("OrmTracked")
        record = (await Tracked.create(name="T"))[0]
        await Tracked.flush()

        Message = get_model("Message")
        entries = await Message.filter(
            model="OrmTracked", document=record.id, message_type="Tracking"
        ).all()
        self.assertEqual(
            [(entry.tracking_changes or {}).get("event") for entry in entries],
            ["created"],
            "a creation must say what it is — a panel reading only message_type badges it "
            "as a CHANGE, and its text has no structured form to translate",
        )
