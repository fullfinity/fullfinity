# SPDX-License-Identifier: Apache-2.0
"""An aggregate counts each record ONCE, whatever its filters join through.

A filter that walks a to-many relation compiles to a join, and the join repeats a record once
per matching child. Record queries collapse that (DISTINCT; `count()` is COUNT(DISTINCT id)),
but aggregates did not: `sum`/`avg` and every grouped Count/Sum came back multiplied — on
grouped lists, list totals, kanban columns, pivots, stat cards and facet counts, whenever a
search went through lines/tags/members, and for every user under a record rule that ORs a
to-many branch (`own OR team__members`). Here a message's channel has three members, so a
filter through `channel__members` repeats each message three times.
"""

import uuid
from contextlib import asynccontextmanager

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.Q import Q, Avg, Count, Sum


class TestAggregatesCountEachRecordOnce(TestCase):
    async def _setup(self, kind="Private"):
        User, Channel, Member, Message = (get_model(n) for n in ("User", "Channel", "ChannelMember", "Message"))
        users = [
            (await User.create(name=f"agg{i}", email=f"agg{i}-{uuid.uuid4().hex[:6]}@x.com"))[0]
            for i in range(3)
        ]
        channel = (await Channel.create(name=f"agg-{uuid.uuid4().hex[:6]}", kind=kind))[0]
        await Member.create([{"channel": channel.id, "user": u.id} for u in users])
        msgs = await Message.create([
            {"channel": channel.id, "content": "a", "document": 10},
            {"channel": channel.id, "content": "b", "document": 30},
        ])
        return users, channel, [m.id for m in msgs]

    async def test_a_to_many_filter_does_not_multiply_totals(self):
        users, channel, ids = await self._setup()
        Message = get_model("Message")
        through_members = Message.filter(Q(id__in=ids) & Q(channel__members__id__in=[u.id for u in users]))

        self.assertEqual(await through_members.count(), 2)
        self.assertEqual(float(await through_members.sum("document")), 40.0)
        self.assertEqual(float(await through_members.avg("document")), 20.0)
        grouped = await through_members.order_by().annotate(n=Count("id"), s=Sum("document")).group_by("channel__id").all()
        self.assertEqual([(int(r.get("n")), float(r.get("s"))) for r in grouped], [(2, 40.0)])
        averaged = await through_members.order_by().annotate(a=Avg("document")).group_by("channel__id").all()
        self.assertEqual([float(r.get("a")) for r in averaged], [20.0])

    async def test_grouping_by_the_relation_keeps_the_filter_narrowing_it(self):
        """Grouped BY the to-many relation (a facet per member/tag), filtered on it: the
        filter says WHICH members form the groups, and must keep doing so."""
        users, channel, _ = await self._setup()
        Channel = get_model("Channel")
        rows = await (
            # The second condition walks another to-many relation (its messages), so the
            # filters do add a join of their own — which is when the rewrite would take the
            # member condition away from the grouping.
            Channel.filter(Q(id=channel.id) & Q(members__id=users[0].id) & Q(messages__content="a")).order_by()
            .annotate(n=Count("id")).group_by("members__id").all()
        )
        self.assertEqual([(r.get("members__id"), int(r.get("n"))) for r in rows], [(users[0].id, 1)])

    async def test_a_rule_with_a_to_many_branch_does_not_multiply_a_users_totals(self):
        """`channel__kind='Public' | channel__members=me` admits every member row of a public
        channel — the shape of every "own OR team" rule."""
        from fullfinity.engine.context import elevate_ctx

        users, channel, ids = await self._setup(kind="Public")
        Message = get_model("Message")
        await type(self).env.build_caches(only_user_registry=True)
        self.act_as(users[1])
        token = elevate_ctx.set(False)
        try:
            mine = Message.filter(id__in=ids)
            total = await mine.sum("document")
            average = await mine.avg("document")
            grouped = await mine.order_by().annotate(n=Count("id")).group_by("channel__id").all()
        finally:
            elevate_ctx.reset(token)
        self.assertEqual(float(total), 40.0)
        self.assertEqual(float(average), 20.0)
        self.assertEqual([int(r.get("n")) for r in grouped], [2])
