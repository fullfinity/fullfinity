# SPDX-License-Identifier: Apache-2.0
"""A forum and a forum tag take their address from their name on every path, not only the form.

Run: ./fullfinity-server -c config.yaml test --module forum -k test_forum_slug
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class ForumSlugTest(TestCase):
    async def test_forum_slug_from_name(self):
        Forum = get_model("Forum")
        tag = uuid.uuid4().hex[:8]
        forum = (await Forum.create(name=f"Support Board {tag}"))[0]
        self.assertEqual(forum.slug, f"support-board-{tag}")

        given = (await Forum.create(name=f"Given Board {tag}", slug=f"given-{tag}"))[0]
        self.assertEqual(given.slug, f"given-{tag}")

        await forum.update(name=f"Support Board {tag} Renamed")
        fresh = await Forum.filter(id=forum.id).first()
        self.assertEqual(fresh.slug, f"support-board-{tag}", "a rename moved the forum's URL")

        on_form = await Forum.new({"name": f"Form Board {tag}"})
        on_form, _changed = await on_form.trigger_ui_effects("name")
        self.assertEqual(on_form.slug, f"form-board-{tag}")

    async def test_tag_slug_from_name(self):
        ForumTag = get_model("ForumTag")
        tag = uuid.uuid4().hex[:8]
        record = (await ForumTag.create(name=f"Billing {tag}"))[0]
        self.assertEqual(record.slug, f"billing-{tag}")

        on_form = await ForumTag.new({"name": f"Shipping {tag}"})
        on_form, _changed = await on_form.trigger_ui_effects("name")
        self.assertEqual(on_form.slug, f"shipping-{tag}")
