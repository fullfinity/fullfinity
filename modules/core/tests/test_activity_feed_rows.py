# SPDX-License-Identifier: Apache-2.0
"""The Activities feed (top bar + Collaborate) and the badge above it agree.

The badge counts activities due today or earlier; the list shows the next ones including
future ones, so each row says whether it is one the badge counts (`due`) and the list marks
where those end. The row's title is the activity's own name: its type travels as
`activity_type` and is drawn as a badge beside it, so prefixing the title with it showed the
type twice.
"""

import datetime
import uuid

from fullfinity.engine.base import company_today, get_model
from fullfinity.engine.testing import TestCase


class TestActivityFeedRows(TestCase):
    async def test_rows_say_which_ones_the_badge_counts(self):
        from fullfinity.modules.core.routes.activity_stream import ActivityStreamController, StreamQueryPayload

        User, Activity = get_model("User"), get_model("Activity")
        me = (await User.create(name="feed owner", email=f"af-{uuid.uuid4().hex[:6]}@x.com"))[0]
        kind = (await get_model("ActivityType").create(name="Feed Call"))[0]
        on = {
            "model": "Contact",
            "record": (await get_model("Contact").create(name="Feed Customer"))[0].id,
            "activity_type": kind.id,
        }
        today = await company_today()
        await Activity.create([
            {**on, "name": "Call back", "deadline": today - datetime.timedelta(days=1), "assigned_to": me.id},
            {**on, "name": "Send quote", "deadline": today, "assigned_to": me.id},
            {**on, "name": "Follow up", "deadline": today + datetime.timedelta(days=5), "assigned_to": me.id},
        ])

        self.act_as(me)
        controller = ActivityStreamController(request=None)
        page = await controller.get_activity_stream(None, StreamQueryPayload(filter_type="activities"))
        rows = {r["title"]: r for r in page["items"] if r["type"] == "activity"}
        self.assertEqual(set(rows), {"Call back", "Send quote", "Follow up"}, "titled by name, no type prefix")
        self.assertEqual({t for t, r in rows.items() if r["due"]}, {"Call back", "Send quote"})

        counts = await controller.get_unread_count(None)
        self.assertEqual(counts["breakdown"]["activities"], sum(1 for r in rows.values() if r["due"]))
