# SPDX-License-Identifier: Apache-2.0
"""What the forum's backend screens offer a moderator.

- **Approve on a reported, still-published post.** A post with fewer reports than "Reports to
  Hide a Post" stays up, so its status is Published — and Approve was shown only for posts
  that were NOT published. The Reports screen says "approving it dismisses the reports", but
  a moderator opening such a post found only Reject: there was no way to dismiss the reports
  and keep the post. The button now also shows while the post has open reports.
- **No New on Topics, Moderation or Reports.** Topics, posts and reports are written on the
  website. A topic created in the backend had no opening post, so no status: it saved,
  appeared in the list, and showed nowhere on the site.

Run: ./fullfinity-server -c config.yaml test --module forum -k test_forum_backend_screens
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.q_expression_utils import evaluate_parsed_q, parse_q_expression
from fullfinity.engine.testing import TestCase


class TestForumBackendScreens(TestCase):
    async def _approve_rule(self):
        view = await get_model("UiView").filter(identifier="forum_post_form_view").first()
        nodes = [
            n for n in view.arch
            if isinstance(n, dict) and n.get("type") == "actionButton" and n.get("anchor") == "action_approve"
        ]
        self.assertEqual(len(nodes), 1)
        return parse_q_expression(nodes[0]["properties"]["visible"])

    def _shows(self, rule, **record):
        return evaluate_parsed_q(rule, lambda path: record.get(path))

    async def test_approve_is_offered_on_a_reported_published_post(self):
        rule = await self._approve_rule()
        self.assertTrue(self._shows(rule, status="Published", open_flag_count=1),
                        "a published post with open reports must be approvable (dismisses them)")
        self.assertTrue(self._shows(rule, status="Pending", open_flag_count=0))
        self.assertTrue(self._shows(rule, status="Rejected", open_flag_count=0))
        self.assertFalse(self._shows(rule, status="Published", open_flag_count=0),
                         "nothing to approve on a published post nobody reported")

    async def test_the_form_loads_the_report_count_its_rule_reads(self):
        view = await get_model("UiView").filter(identifier="forum_post_form_view").first()
        names = set()

        def walk(node):
            if isinstance(node, dict):
                if node.get("type") == "field":
                    names.add(node.get("name"))
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(view.arch)
        self.assertIn("open_flag_count", names)

    async def test_website_born_records_have_no_new_button(self):
        for identifier in ("forum_topic_action", "forum_moderation_action", "forum_flag_action"):
            action = await get_model("WindowAction").filter(identifier=identifier).first()
            self.assertIsNotNone(action, identifier)
            self.assertIs((action.action_ctx or {}).get("create"), False,
                          f"{identifier} must not offer New: these records are written on the website")
