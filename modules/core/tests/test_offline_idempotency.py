# SPDX-License-Identifier: Apache-2.0
"""
Offline mutation replay — server-side idempotency + optimistic-concurrency tests.

Exercises the generic /api/create and /api/update route handlers directly (that's where the
offline queue's replay-safety lives, see OFFLINE_SCOPE.md):

  - a client mutation UUID (_client_uuid) dedups a replayed create — the second submission
    returns the stored result instead of creating a duplicate;
  - a create without a UUID is unaffected (normal path);
  - a stale _base_updated_date is rejected 409 instead of clobbering;
  - the current version updates fine.

Route calls run under elevate() so this isolates the idempotency/conflict logic from ACL
(access control is covered elsewhere). act_as(admin) sets env.user_id, which the ledger
records against.
"""

from fastapi import HTTPException

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.models import elevate
from fullfinity.engine.api.api import create_record, update_record


class TestOfflineIdempotency(TestCase):
    async def setUp(self):
        await super().setUp()
        admin = await self.ensure_admin_user()
        self.act_as(admin)

    async def test_offlineidem_create_is_idempotent_by_client_uuid(self):
        Params = get_model("Params")
        IdempotencyKey = get_model("IdempotencyKey")
        uuid = "offline-test-create-1"

        with elevate():
            first = await create_record("Params", {"name": "offline_a", "value": "1", "_client_uuid": uuid})
            second = await create_record("Params", {"name": "offline_a", "value": "1", "_client_uuid": uuid})

        # Replay returns the SAME stored result (same id), and exactly ONE row was created.
        self.assertEqual(first["id"], second["id"])
        rows = await Params.filter(name="offline_a").all()
        self.assertEqual(len(rows), 1, "replayed create must not duplicate")

        keys = await IdempotencyKey.filter(client_uuid=uuid).all()
        self.assertEqual(len(keys), 1, "exactly one ledger key for the uuid")

    async def test_offlineidem_another_users_uuid_replays_nothing(self):
        """The stored result is a serialized record; matching on the UUID alone handed it to
        whoever presented that UUID."""
        uuid = "offline-test-foreign-1"
        with elevate():
            first = await create_record("Params", {"name": "offline_mine", "value": "1", "_client_uuid": uuid})
        other = await self.role_user("core_internal")
        self.act_as(other)
        with elevate():
            second = await create_record("Params", {"name": "offline_theirs", "value": "2", "_client_uuid": uuid})
        self.assertNotEqual(first["id"], second["id"], "another user's stored result was replayed")
        self.assertEqual(second["name"], "offline_theirs")

    async def test_offlineidem_create_without_uuid_is_not_deduped(self):
        Params = get_model("Params")
        with elevate():
            a = await create_record("Params", {"name": "no_uuid", "value": "1"})
            b = await create_record("Params", {"name": "no_uuid", "value": "1"})
        self.assertNotEqual(a["id"], b["id"], "no uuid => normal path, two distinct rows")

    async def test_offlineidem_update_conflict_on_stale_base_version(self):
        Params = get_model("Params")
        with elevate():
            created = await create_record(
                "Params", {"name": "conflict_target", "value": "orig", "_fields": ["id", "name", "value", "updated_date"]}
            )
            pid = created["id"]

            # Offline edit based on a clearly-stale version -> must be rejected, not applied.
            with self.assertRaises(HTTPException) as ctx:
                await update_record(
                    "Params", pid, {"value": "edited", "_base_updated_date": "2000-01-01T00:00:00"}
                )
        self.assertEqual(ctx.exception.status_code, 409)

        row = await Params.filter(id=pid).first()
        self.assertEqual(row.value, "orig", "rejected update must not have changed the record")

    async def test_offlineidem_update_succeeds_with_current_base_version(self):
        Params = get_model("Params")
        with elevate():
            created = await create_record(
                "Params", {"name": "fresh_target", "value": "orig", "_fields": ["id", "updated_date"]}
            )
            pid = created["id"]
            current = created["updated_date"]  # the version the client loaded

            await update_record(
                "Params", pid, {"value": "edited_ok", "_base_updated_date": current}
            )
        row = await Params.filter(id=pid).first()
        self.assertEqual(row.value, "edited_ok", "current-version update must apply")

    # For the field-level tests we force the coarse "record moved" gate with a clearly-stale
    # base version ("2000-01-01"), so what's actually under test is whether the 3-way field
    # check distinguishes a non-overlapping edit from a real same-field collision. (Relying on
    # real updated_date movement is flaky: it compares at second precision, and create + edit
    # in the same test run land in the same second.)
    STALE = "2000-01-01T00:00:00"

    async def test_offlineidem_field_level_non_overlapping_edit_applies(self):
        """Record moved, but the offline edit's field wasn't touched -> no conflict, must apply.

        Record-level concurrency would false-reject this; field-level (3-way) lets it through.
        """
        Params = get_model("Params")
        with elevate():
            created = await create_record(
                "Params", {"name": "n1", "value": "orig", "_fields": ["id"]}
            )
            pid = created["id"]

            # Someone else changed a DIFFERENT field (name); `value` is still "orig" on the server.
            await update_record("Params", pid, {"name": "n2"})

            # Offline edit to `value`, based on a stale version, but its base snapshot ("orig")
            # still matches the server's current `value` -> no real collision.
            await update_record(
                "Params",
                pid,
                {"value": "edited", "_base_updated_date": self.STALE, "_base_values": {"value": "orig"}},
            )
        row = await Params.filter(id=pid).first()
        self.assertEqual(row.value, "edited", "non-overlapping concurrent edit must apply")
        self.assertEqual(row.name, "n2", "the other user's change must survive")

    async def test_offlineidem_field_level_same_field_collision_rejects(self):
        """Record moved on the SAME field the offline edit changed -> genuine conflict, 409."""
        Params = get_model("Params")
        with elevate():
            created = await create_record(
                "Params", {"name": "n1", "value": "orig", "_fields": ["id"]}
            )
            pid = created["id"]

            # Someone else changed the SAME field to a different value.
            await update_record("Params", pid, {"value": "server_val"})

            with self.assertRaises(HTTPException) as ctx:
                await update_record(
                    "Params",
                    pid,
                    {"value": "edited", "_base_updated_date": self.STALE, "_base_values": {"value": "orig"}},
                )
        self.assertEqual(ctx.exception.status_code, 409)
        row = await Params.filter(id=pid).first()
        self.assertEqual(row.value, "server_val", "real collision must reject, keeping server value")


class TestLineConflicts(TestCase):
    """A document's lines are their own rows: changing one elsewhere does not move the
    document's version, so the document-level check never fired and a save edited the line
    straight over the other change. Each edited line is now checked against the values the
    client loaded it with — on every save, not only an offline replay."""

    async def setUp(self):
        await super().setUp()
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        with elevate():
            parent = await create_record(
                "Contact", {"name": "Line Conflict Co", "_fields": ["id", "updated_date"]}
            )
            self.parent_id = parent["id"]
            self.version = parent["updated_date"]  # what the form loaded
            child = await get_model("Contact").create(
                name="Jo Line", email="orig@example.com", phone="1", parent=self.parent_id
            )
            self.child_id = child.id

    async def _save(self, vals, base):
        return await update_record(
            "Contact",
            self.parent_id,
            {
                "contacts": [["edit", self.child_id, vals]],
                "_base_updated_date": self.version,
                "_base_values": {"contacts": {str(self.child_id): base}},
            },
        )

    async def test_the_same_line_field_changed_elsewhere_is_refused(self):
        with elevate():
            await get_model("Contact").filter(id=self.child_id).update(email="theirs@example.com")
            with self.assertRaises(HTTPException) as ctx:
                await self._save({"email": "mine@example.com"}, {"email": "orig@example.com"})
        self.assertEqual(409, ctx.exception.status_code)
        self.assertIn("Email", str(ctx.exception.detail))
        row = await get_model("Contact").filter(id=self.child_id).first()
        self.assertEqual("theirs@example.com", row.email, "the other change was overwritten")

    async def test_a_different_field_of_the_line_applies(self):
        with elevate():
            await get_model("Contact").filter(id=self.child_id).update(phone="2")
            await self._save({"email": "mine@example.com"}, {"email": "orig@example.com"})
        row = await get_model("Contact").filter(id=self.child_id).first()
        self.assertEqual(("mine@example.com", "2"), (row.email, row.phone))

    async def test_making_the_same_change_is_not_a_clash(self):
        with elevate():
            await get_model("Contact").filter(id=self.child_id).update(email="same@example.com")
            await self._save({"email": "same@example.com"}, {"email": "orig@example.com"})

    async def test_a_line_deleted_elsewhere_is_refused(self):
        with elevate():
            await get_model("Contact").filter(id=self.child_id).delete()
            with self.assertRaises(HTTPException) as ctx:
                await self._save({"email": "mine@example.com"}, {"email": "orig@example.com"})
        self.assertEqual(409, ctx.exception.status_code)

    async def test_a_line_edited_only_in_a_set_saves(self):
        """An edit to only a line's many-to-many (an order line's Taxes) has no field to
        compare, so the line was never read back — and was reported as deleted by someone
        else, refusing every such save."""
        with elevate():
            category = await get_model("ContactCategory").create(name="Line Conflict Tag")
            await self._save({"categories": [["link", [category.id]]]}, {"categories": []})
        row = await get_model("Contact").filter(id=self.child_id).prefetch_related("categories").first()
        self.assertEqual([category.id], [c.id for c in row.categories])

    async def test_an_untouched_line_saves_as_before(self):
        with elevate():
            await self._save({"email": "mine@example.com"}, {"email": "orig@example.com"})
        row = await get_model("Contact").filter(id=self.child_id).first()
        self.assertEqual("mine@example.com", row.email)


class TestConflictKeyDates(TestCase):
    """A line's Date compares as a calendar day. A freshly read value is a `date`, the client's
    base and payload are text; the Datetime path crashed on a `date` (no `.tzinfo`) and never
    matched it to its own text, so editing any line that carries a date failed to save."""

    async def test_a_date_and_its_text_are_the_same_day(self):
        from datetime import date
        from fullfinity.engine.api.api import _conflict_key

        self.assertEqual(_conflict_key(date(2026, 12, 15), "Date"), _conflict_key("2026-12-15", "Date"))
        self.assertNotEqual(_conflict_key(date(2026, 12, 15), "Date"), _conflict_key("2026-12-16", "Date"))
        # A `date` reaching the key with no field type (a caller that does not pass one).
        self.assertEqual("2026-12-15", _conflict_key(date(2026, 12, 15)))
        self.assertIsNone(_conflict_key(None, "Date"))

    async def test_datetimes_still_compare_at_the_second(self):
        from datetime import datetime
        from fullfinity.engine.api.api import _conflict_key

        self.assertEqual(
            _conflict_key(datetime(2026, 12, 15, 9, 30, 0, 123456), "Datetime"),
            _conflict_key("2026-12-15T09:30:00Z", "Datetime"),
        )
