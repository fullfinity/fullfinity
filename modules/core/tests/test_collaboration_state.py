# SPDX-License-Identifier: Apache-2.0
"""The two facts every collaborating model's lists are worked by.

`next_activity_date` (stored: the earliest OPEN activity's due date) and
`has_unread_messages` (per reader: unread messages, not notes or change log) are injected
onto every collaborating model by the engine. Both fail SILENTLY when wrong — a record in
the wrong "Overdue" bucket, a missing unread dot — so the rules are pinned here:

- the date follows every way an activity changes (schedule, reschedule, complete, delete,
  move to another record), with no write to the record itself;
- the "due" grouping buckets against TODAY at query time, in the same order on the list
  path and the SQL path, and each bucket carries the filter that selects it;
- the unread compute (what a row shows) and its SQL predicate (what the filter selects)
  give the same answer — they state one rule twice;
- every collaborating model's search gets the filters, and an app's own item wins.
"""

import re
from datetime import date, timedelta
from pathlib import Path

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.Q import Q, DUE_INTERVAL, due_bucket, due_bucket_filter
from fullfinity.engine.exceptions import ORMError


class CollaborationStateBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()

    async def setUp(self):
        await super().setUp()
        self.Contact = get_model("Contact")
        self.Activity = get_model("Activity")
        self.activity_type = await get_model("ActivityType").filter().first()
        if not self.activity_type:
            self.skipTest("no seeded activity type")
        self.assignee = await get_model("User").filter(active=True).order_by("id ASC").first()
        self.today = date.today()

    async def _contact(self, name="Collab"):
        return (await self.Contact.create(name=name))[0]

    async def _activity(self, record, deadline, model="Contact", **vals):
        return (
            await self.Activity.create(
                name="Follow up",
                activity_type=self.activity_type.id,
                assigned_to=self.assignee.id,
                model=model,
                record=record.id,
                deadline=deadline,
                **vals,
            )
        )[0]

    async def _date_of(self, record):
        row = await self.Contact.filter(id=record.id).include_archived().values("next_activity_date").first()
        return row["next_activity_date"]


class TestNextActivityDate(CollaborationStateBase):
    async def test_injected_on_collaborating_models_only(self):
        self.assertIn("next_activity_date", self.Contact._fields)
        self.assertIn("has_unread_messages", self.Contact._fields)
        # Activity itself does not collaborate.
        self.assertNotIn("next_activity_date", self.Activity._fields)

    async def test_does_not_take_a_model_off_the_precompute_path(self):
        """Injected onto every collaborating model, so it must not change how they create:
        a compute declaring `id` makes create defer EVERY stored compute past the INSERT,
        and a required one (an invoice's due date) then fails NOT NULL."""
        from fullfinity.engine.models import _create_meta

        self.assertTrue(_create_meta(self.Contact)["precompute_safe"])

    async def test_follows_every_change_to_the_records_activities(self):
        contact = await self._contact()
        self.assertIsNone(await self._date_of(contact), "no activity, no date")

        later = await self._activity(contact, self.today + timedelta(days=5))
        self.assertEqual(self.today + timedelta(days=5), await self._date_of(contact))

        sooner = await self._activity(contact, self.today - timedelta(days=2))
        self.assertEqual(self.today - timedelta(days=2), await self._date_of(contact), "the EARLIEST")

        await sooner.update(deadline=self.today + timedelta(days=9))
        self.assertEqual(self.today + timedelta(days=5), await self._date_of(contact), "rescheduled")

        await later.action_done()
        self.assertEqual(self.today + timedelta(days=9), await self._date_of(contact), "done ones drop out")

        await sooner.delete()
        self.assertIsNone(await self._date_of(contact), "deleted ones drop out")

    async def test_moving_an_activity_refreshes_both_records(self):
        first, second = await self._contact("First"), await self._contact("Second")
        activity = await self._activity(first, self.today)
        await activity.update(record=second.id)
        self.assertIsNone(await self._date_of(first))
        self.assertEqual(self.today, await self._date_of(second))

    async def test_an_archived_record_still_follows(self):
        contact = await self._contact()
        await contact.update(active=False)
        await self._activity(contact, self.today)
        self.assertEqual(self.today, await self._date_of(contact))

    async def test_overdue_is_read_against_today_not_stored(self):
        overdue, due_today, upcoming, idle = [await self._contact(n) for n in ("O", "T", "U", "I")]
        await self._activity(overdue, self.today - timedelta(days=1))
        await self._activity(due_today, self.today)
        await self._activity(upcoming, self.today + timedelta(days=1))
        ids = [overdue.id, due_today.id, upcoming.id, idle.id]

        async def matching(q):
            rows = await self.Contact.filter(Q(id__in=ids) & q).values_list("id", flat=True).all()
            return set(rows)

        from fullfinity.engine.Q import D

        self.assertEqual({overdue.id}, await matching(Q(next_activity_date__lt=D("today"))))
        self.assertEqual({due_today.id}, await matching(Q(next_activity_date=D("today"))))


class TestDueGrouping(CollaborationStateBase):
    async def test_bucket_rule(self):
        self.assertEqual(0, due_bucket(self.today - timedelta(days=1)))
        self.assertEqual(1, due_bucket(self.today))
        self.assertEqual(2, due_bucket(self.today.isoformat().replace(str(self.today.year), str(self.today.year + 1))))
        self.assertIsNone(due_bucket(None))
        self.assertEqual("Q(d__lt=D('today'))", due_bucket_filter("d", 0))
        self.assertEqual("Q(d=D('today'))", due_bucket_filter("d", 1))
        self.assertEqual("Q(d__isnull=True)", due_bucket_filter("d", None))

    async def _fixture(self):
        records = {}
        for label, offset in (("O1", -3), ("O2", -1), ("T", 0), ("U", 4)):
            contact = await self._contact(f"due {label}")
            await self._activity(contact, self.today + timedelta(days=offset))
            records[label] = contact
        records["N"] = await self._contact("due N")
        ids = ",".join(str(c.id) for c in records.values())
        return records, f"Q(id__in=[{ids}])"

    async def test_list_path_buckets_orders_and_selects(self):
        from fullfinity.engine.api.api import fetch_model_data, get_registry, group_data

        records, filter_str = await self._fixture()
        registry = get_registry("Contact")
        group_fields = [{"field": "next_activity_date", "interval": DUE_INTERVAL}]
        data, _ = await fetch_model_data(
            "Contact", page=1, limit=None, filter_str=filter_str,
            model_registry=registry, fields=["id", "name", "next_activity_date"],
            group_fields=group_fields, group_limit=1,
        )
        groups = group_data(data, group_fields, registry)

        # Urgency order, whatever order the rows came back in; no date last.
        # The no-date group keeps the empty-group key every grouping uses ("undefined").
        self.assertEqual([0, 1, 2, "undefined"], [g["id"] for g in groups])
        self.assertEqual(["Overdue", "Today", "Upcoming"], [g["title"] for g in groups][:3])
        # The lane window partitions by BUCKET: two overdue records, one shown, total 2.
        overdue = groups[0]
        self.assertEqual(1, len(overdue["items"]))
        self.assertEqual(2, overdue["total"])
        # Each bucket says which rows are its own — what "load more" asks for.
        for group in groups:
            rows = await self.Contact.filter(
                Q(id__in=[c.id for c in records.values()])
            ).values_list("id", flat=True).all()
            selected = await fetch_model_data(
                "Contact", page=1, limit=None,
                filter_str=f"{filter_str} & {group['filter']}",
                model_registry=registry, fields=["id"],
            )
            got = {row["id"] for row in selected[0]}
            expected = {
                0: {records["O1"].id, records["O2"].id},
                1: {records["T"].id},
                2: {records["U"].id},
                "undefined": {records["N"].id},
            }[group["id"]]
            self.assertEqual(expected, got, f"bucket {group['title']}")
            self.assertTrue(rows)

    async def test_sql_path_agrees(self):
        from fullfinity.engine.api.api import fetch_model_data, get_registry

        _records, filter_str = await self._fixture()
        rows, _ = await fetch_model_data(
            "Contact", page=1, limit=None, filter_str=filter_str,
            model_registry=get_registry("Contact"),
            group_fields=[{"field": "next_activity_date", "interval": DUE_INTERVAL}],
            measure="id", mode="count",
        )
        labels = [row["label"] for row in rows]
        self.assertEqual(["Overdue", "Today", "Upcoming"], labels[:3])
        self.assertEqual([2, 1, 1], [row["value"] for row in rows][:3])

    async def test_refused_for_a_moment(self):
        from fullfinity.engine.Q import DateTrunc, QParseError

        with self.assertRaises(QParseError):
            DateTrunc(DUE_INTERVAL, "created_date").to_sql("contact", self.Contact)

    async def test_month_buckets_carry_their_filter_too(self):
        """A month label is not a value of the field; the bucket says which rows it holds."""
        from fullfinity.engine.api.api import fetch_model_data, get_registry, group_data

        _records, filter_str = await self._fixture()
        registry = get_registry("Contact")
        group_fields = [{"field": "next_activity_date", "interval": "month"}]
        data, _ = await fetch_model_data(
            "Contact", page=1, limit=None, filter_str=filter_str, model_registry=registry,
            fields=["id", "next_activity_date"], group_fields=group_fields, group_limit=50,
        )
        for group in group_data(data, group_fields, registry):
            selected, _ = await fetch_model_data(
                "Contact", page=1, limit=None, filter_str=f"{filter_str} & {group['filter']}",
                model_registry=registry, fields=["id"],
            )
            self.assertEqual(len(group["items"]), len(selected), group["title"])


class TestUnreadMessages(CollaborationStateBase):
    async def _unread_for(self, user, contact, read=False, message_type="Message"):
        message = (
            await get_model("Message").create(
                content="hello", message_type=message_type, model="Contact", document=contact.id
            )
        )[0]
        await user.fetch_related("contact")
        await get_model("FkMessageNotifiedContact").create(
            contact=user.contact.id, message=message.id, read=read
        )
        return message

    async def test_compute_and_filter_agree(self):
        unread, read, note_only, tracking_only, quiet = [
            await self._contact(n) for n in ("unread", "read", "note", "tracking", "quiet")
        ]
        ids = [c.id for c in (unread, read, note_only, tracking_only, quiet)]
        async with self.act_as_role("core_internal") as user:
            pass
        await self._unread_for(user, unread)
        await self._unread_for(user, read, read=True)
        await self._unread_for(user, note_only, message_type="Note")
        await self._unread_for(user, tracking_only, message_type="Tracking")

        async with self.act_as_role("core_internal"):
            shown = {
                c.id for c in await self.Contact.filter(id__in=ids).all() if c.has_unread_messages
            }
            filtered = set(
                await self.Contact.filter(Q(id__in=ids) & Q(has_unread_messages=True))
                .values_list("id", flat=True).all()
            )
            not_filtered = set(
                await self.Contact.filter(Q(id__in=ids) & Q(has_unread_messages=False))
                .values_list("id", flat=True).all()
            )
        # A note counts only when it notified you; tracking never does.
        self.assertEqual({unread.id, note_only.id}, shown)
        self.assertEqual(shown, filtered, "the row and the filter must agree")
        self.assertEqual(set(ids) - shown, not_filtered)

    async def test_it_is_the_readers_own(self):
        contact = await self._contact()
        async with self.act_as_role("core_internal") as someone:
            pass
        await self._unread_for(someone, contact)
        async with self.act_as_role("core_internal", email="other-reader@example.com"):
            record = await self.Contact.filter(id=contact.id).first()
            self.assertFalse(record.has_unread_messages)

    async def test_only_true_or_false_can_be_asked(self):
        from fullfinity.engine.Q import QParseError

        with self.assertRaises(QParseError):
            await self.Contact.filter(Q(has_unread_messages__in=[True])).all()

    async def test_a_stored_field_cannot_declare_a_predicate(self):
        from fullfinity.engine.fields import Boolean

        with self.assertRaises(ORMError):
            Boolean(store=True, calculate="x", sql_predicate="y")


class TestSearchFacets(CollaborationStateBase):
    async def test_added_for_a_collaborating_model_only(self):
        from fullfinity.engine.action_builder import add_collaboration_facets
        from fullfinity.engine.api.api import get_registry

        view = add_collaboration_facets(None, get_registry("Contact"))
        identifiers = {item["identifier"] for item in view["arch"]}
        self.assertEqual(
            {"collab_unread_messages", "collab_activity_overdue", "collab_activity_today",
             "collab_next_activity"},
            identifiers,
        )
        self.assertIsNone(add_collaboration_facets(None, get_registry("ActivityType")))

    async def test_an_apps_own_item_wins(self):
        from fullfinity.engine.action_builder import add_collaboration_facets
        from fullfinity.engine.api.api import get_registry

        own = {
            "arch": [
                {"type": "filter", "identifier": "collab_activity_overdue", "description": "Mine"},
                {"type": "group", "identifier": "my_steps", "name": "next_activity_date:due"},
            ]
        }
        view = add_collaboration_facets(own, get_registry("Contact"))
        overdue = [i for i in view["arch"] if i["identifier"] == "collab_activity_overdue"]
        self.assertEqual(["Mine"], [i["description"] for i in overdue])
        self.assertFalse([i for i in view["arch"] if i["identifier"] == "collab_next_activity"])

    async def test_every_filter_compiles(self):
        from fullfinity.engine.action_builder import add_collaboration_facets
        from fullfinity.engine.api.api import fetch_model_data, get_registry

        view = add_collaboration_facets(None, get_registry("Contact"))
        for item in view["arch"]:
            if item["type"] == "filter":
                await fetch_model_data(
                    "Contact", page=1, limit=1, filter_str=item["filter"],
                    model_registry=get_registry("Contact"), fields=["id"],
                )


class TestIntervalVocabulary(TestCase):
    async def test_client_and_server_offer_the_same_periods(self):
        """The period chip's list lives in the client; the server truncates by its own. A
        token one side offers and the other does not groups on the raw column instead,
        which reads as "grouping is broken" rather than raising."""
        from fullfinity.engine.action_builder import PIVOT_DATE_INTERVALS

        root = Path(__file__).resolve().parents[4]
        source = (root / "app/src/utils/dateGrouping.js").read_text()
        match = re.search(r"DATE_GROUP_INTERVALS\s*=\s*\[([^\]]*)\]", source)
        self.assertTrue(match, "DATE_GROUP_INTERVALS not found in dateGrouping.js")
        client = tuple(re.findall(r"'([a-z]+)'", match.group(1)))
        self.assertEqual(tuple(PIVOT_DATE_INTERVALS), client)
