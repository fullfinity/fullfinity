# SPDX-License-Identifier: Apache-2.0
"""The forum's rules: moderation, bans and the posting rate, votes, accepted answers,
reports, authors' own edits and deletes, and notifying followers exactly once.

Run: ./fullfinity-server -c config.yaml test --module forum -k test_forum
"""

import uuid

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.middleware import set_param
from fullfinity.engine.testing import TestCase


class _ForumFixture(TestCase):
    async def setUp(self):
        await set_param("forum_hourly_post_limit", "0")
        await set_param("forum_report_threshold", "3")
        await set_param("forum_notify_by_email", "true")
        self.Forum = get_model("Forum")
        self.Topic = get_model("ForumTopic")
        self.Post = get_model("ForumPost")
        self.Vote = get_model("ForumVote")
        self.Sub = get_model("ForumSubscription")

    async def _contact(self, name="Member"):
        tag = uuid.uuid4().hex[:8]
        return (await get_model("Contact").create(name=f"{name} {tag}", email=f"{tag}@forum.test"))[0]

    async def _forum(self, **vals):
        tag = uuid.uuid4().hex[:8]
        defaults = {"name": f"Forum {tag}", "slug": f"forum-{tag}", "moderation": "Publish Immediately"}
        defaults.update(vals)
        return (await self.Forum.create(**defaults))[0]

    async def _topic(self, forum, author, title="A question", content="Body", trusted=False):
        return await self.Topic.submit_topic(forum, author, title, content, trusted=trusted)

    async def _reload(self, record):
        return await type(record).filter(id=record.id).first()


class TestForumModeration(_ForumFixture):
    async def test_publish_immediately_links_the_opening_post_and_follows_the_author(self):
        forum = await self._forum()
        author = await self._contact()
        topic = await self._topic(forum, author)
        self.assertEqual(topic.status, "Published")
        self.assertIsNotNone(topic.opening_post_id)
        opening = await self.Post.filter(id=topic.opening_post_id).first()
        self.assertTrue(opening.is_opening)
        self.assertTrue(await self.Sub.is_following(author, topic=topic))
        self.assertEqual(topic.slug, "a-question")

    async def test_new_member_is_held_until_one_post_is_approved(self):
        forum = await self._forum(moderation="Review New Members")
        author = await self._contact()
        topic = await self._topic(forum, author)
        self.assertEqual(topic.status, "Pending")
        opening = await self.Post.filter(id=topic.opening_post_id).first()
        self.assertEqual(opening.hold_reason, "New Member")

        await opening.action_approve()
        topic = await self._reload(topic)
        self.assertEqual(topic.status, "Published", "the topic mirrors its opening post")
        # The moderator is recorded — it used to be handed an un-awaited coroutine and lost.
        approved = await self._reload(opening)
        self.assertIsNotNone(approved.moderated_by_id)
        self.assertIsNotNone(approved.moderated_date)

        reply = await self.Post.submit_reply(topic, author, "And a follow-up")
        self.assertEqual(reply.status, "Published", "one approved post earns trust")

    async def test_review_every_post_holds_trusted_members_too(self):
        forum = await self._forum(moderation="Review Every Post")
        author = await self._contact()
        first = await self._topic(forum, author)
        opening = await self.Post.filter(id=first.opening_post_id).first()
        await opening.action_approve()
        reply = await self.Post.submit_reply(await self._reload(first), author, "Again")
        self.assertEqual(reply.status, "Pending")
        self.assertEqual(reply.hold_reason, "Every Post Reviewed")

    async def test_moderators_are_never_held(self):
        forum = await self._forum(moderation="Review Every Post")
        topic = await self._topic(forum, await self._contact(), trusted=True)
        self.assertEqual(topic.status, "Published")

    async def test_moderators_only_forum_refuses_members(self):
        forum = await self._forum(topic_policy="Moderators Only")
        with self.assertRaises(UserError):
            await self._topic(forum, await self._contact())
        topic = await self._topic(forum, await self._contact(), trusted=True)
        reply = await self.Post.submit_reply(topic, await self._contact(), "Members can still reply")
        self.assertEqual(reply.status, "Published")

    async def test_rejecting_the_opening_post_hides_the_topic(self):
        forum = await self._forum()
        topic = await self._topic(forum, await self._contact())
        opening = await self.Post.filter(id=topic.opening_post_id).first()
        await opening.action_reject()
        self.assertEqual((await self._reload(topic)).status, "Rejected")
        self.assertIsNotNone((await self._reload(opening)).moderated_by_id)
        published = await self.Topic.filter(forum=forum.id, status="Published").count()
        self.assertEqual(published, 0)

    async def test_banned_member_cannot_post(self):
        forum = await self._forum()
        author = await self._contact()
        await get_model("ForumBan").ban(author, reason="Spam")
        with self.assertRaises(UserError):
            await self._topic(forum, author)

    async def test_expired_ban_no_longer_applies(self):
        from datetime import timedelta

        from fullfinity.engine.utils import utc_now

        author = await self._contact()
        await get_model("ForumBan").create(contact=author.id, banned_until=utc_now() - timedelta(days=1))
        self.assertFalse(await get_model("ForumBan").is_banned(author.id))

    async def test_reject_and_ban(self):
        forum = await self._forum()
        author = await self._contact()
        topic = await self._topic(forum, author)
        opening = await self.Post.filter(id=topic.opening_post_id).first()
        await opening.action_reject_and_ban()
        self.assertTrue(await get_model("ForumBan").is_banned(author.id))
        self.assertEqual((await self._reload(opening)).status, "Rejected")

    async def test_posting_rate_is_limited(self):
        await set_param("forum_hourly_post_limit", "2")
        forum = await self._forum()
        author = await self._contact()
        topic = await self._topic(forum, author)
        await self.Post.submit_reply(topic, author, "second")
        with self.assertRaises(UserError):
            await self.Post.submit_reply(topic, author, "third")
        # Moderators are not limited.
        await self.Post.submit_reply(topic, author, "as a moderator", trusted=True)


class TestForumThreads(_ForumFixture):
    async def test_reply_counts_and_activity(self):
        forum = await self._forum()
        topic = await self._topic(forum, await self._contact())
        self.assertEqual(topic.reply_count, 0)
        await self.Post.submit_reply(topic, await self._contact(), "one")
        await self.Post.submit_reply(topic, await self._contact(), "two")
        topic = await self._reload(topic)
        self.assertEqual(topic.reply_count, 2)
        self.assertIsNotNone(topic.last_activity_date)
        forum = await self._reload(forum)
        self.assertEqual(forum.topic_count, 1)
        self.assertEqual(forum.post_count, 3)

    async def test_closed_topic_takes_no_replies(self):
        forum = await self._forum()
        topic = await self._topic(forum, await self._contact())
        await topic.action_close()
        topic = await self._reload(topic)
        with self.assertRaises(UserError):
            await self.Post.submit_reply(topic, await self._contact(), "too late")
        reply = await self.Post.submit_reply(topic, await self._contact(), "moderator note", trusted=True)
        self.assertEqual(reply.status, "Published")

    async def test_title_change_regenerates_the_slug(self):
        forum = await self._forum()
        topic = await self._topic(forum, await self._contact(), title="Old title")
        await topic.update(title="New title!")
        self.assertEqual((await self._reload(topic)).slug, "new-title")

    async def test_author_edits_and_others_cannot(self):
        forum = await self._forum()
        author = await self._contact()
        topic = await self._topic(forum, author)
        opening = await self.Post.filter(id=topic.opening_post_id).first()
        await opening.edit_by_author(author, "Edited body")
        opening = await self._reload(opening)
        self.assertEqual(opening.content, "Edited body")
        self.assertIsNotNone(opening.edited_date)
        with self.assertRaises(UserError):
            await opening.edit_by_author(await self._contact(), "Hijack")

    async def test_author_deletes_reply_but_not_a_topic_others_answered(self):
        forum = await self._forum()
        author = await self._contact()
        topic = await self._topic(forum, author)
        mine = await self.Post.submit_reply(topic, author, "my own reply")
        self.assertIsNone(await mine.delete_by_author(author))
        self.assertIsNone(await self.Post.filter(id=mine.id).first())

        await self.Post.submit_reply(topic, await self._contact(), "someone else")
        opening = await self.Post.filter(id=topic.opening_post_id).first()
        with self.assertRaises(UserError):
            await opening.delete_by_author(author)

    async def test_author_deletes_unanswered_topic(self):
        forum = await self._forum()
        author = await self._contact()
        topic = await self._topic(forum, author)
        opening = await self.Post.filter(id=topic.opening_post_id).first()
        removed = await opening.delete_by_author(author)
        self.assertIsNotNone(removed)
        self.assertIsNone(await self.Topic.filter(id=topic.id).first())


class TestForumVotesAndAnswers(_ForumFixture):
    async def test_vote_toggles_and_sums(self):
        forum = await self._forum(forum_type="Questions & Answers")
        topic = await self._topic(forum, await self._contact())
        answer = await self.Post.submit_reply(topic, await self._contact(), "An answer")
        a, b = await self._contact(), await self._contact()

        self.assertEqual((await self.Vote.cast(answer, a, 1))["score"], 1)
        self.assertEqual((await self.Vote.cast(answer, b, -1))["score"], 0)
        result = await self.Vote.cast(answer, b, 1)
        self.assertEqual(result, {"score": 2, "mine": 1}, "changing a vote replaces it")
        result = await self.Vote.cast(answer, b, 1)
        self.assertEqual(result, {"score": 1, "mine": 0}, "the same vote twice withdraws it")

    async def test_question_score_follows_its_opening_post(self):
        forum = await self._forum(forum_type="Questions & Answers")
        topic = await self._topic(forum, await self._contact())
        opening = await self.Post.filter(id=topic.opening_post_id).first()
        await self.Vote.cast(opening, await self._contact(), 1)
        self.assertEqual((await self._reload(topic)).score, 1)

    async def test_cannot_vote_on_own_post_or_vote_down_a_discussion(self):
        forum = await self._forum()
        author = await self._contact()
        topic = await self._topic(forum, author)
        opening = await self.Post.filter(id=topic.opening_post_id).first()
        with self.assertRaises(UserError):
            await self.Vote.cast(opening, author, 1)
        with self.assertRaises(UserError):
            await self.Vote.cast(opening, await self._contact(), -1)

    async def test_accepting_an_answer(self):
        forum = await self._forum(forum_type="Questions & Answers")
        asker = await self._contact()
        topic = await self._topic(forum, asker)
        first = await self.Post.submit_reply(topic, await self._contact(), "first")
        second = await self.Post.submit_reply(topic, await self._contact(), "second")

        with self.assertRaises(UserError):
            await topic.accept_answer(first, await self._contact())

        await topic.accept_answer(first, asker)
        self.assertTrue((await self._reload(topic)).is_solved)

        await topic.accept_answer(await self._reload(second), asker)
        self.assertFalse((await self._reload(first)).is_accepted, "one accepted answer per question")
        self.assertTrue((await self._reload(second)).is_accepted)

        await topic.accept_answer(await self._reload(second), asker)
        self.assertFalse((await self._reload(topic)).is_solved, "accepting again withdraws it")

    async def test_discussions_have_no_accepted_answer(self):
        forum = await self._forum()
        asker = await self._contact()
        topic = await self._topic(forum, asker)
        reply = await self.Post.submit_reply(topic, await self._contact(), "reply")
        with self.assertRaises(UserError):
            await topic.accept_answer(reply, asker)


class TestForumReports(_ForumFixture):
    async def test_enough_reports_take_a_post_down_and_approval_settles_them(self):
        await set_param("forum_report_threshold", "2")
        forum = await self._forum()
        topic = await self._topic(forum, await self._contact())
        reply = await self.Post.submit_reply(topic, await self._contact(), "buy now")

        await reply.report(await self._contact(), "Spam")
        self.assertEqual((await self._reload(reply)).status, "Published")
        await (await self._reload(reply)).report(await self._contact(), "Spam")
        reply = await self._reload(reply)
        self.assertEqual(reply.status, "Pending")
        self.assertEqual(reply.hold_reason, "Reported by Members")

        await reply.action_approve()
        flags = await get_model("ForumFlag").filter(post=reply.id).all()
        self.assertEqual({f.state for f in flags}, {"Dismissed"})

    async def test_rejecting_upholds_reports_and_unaccepts(self):
        forum = await self._forum(forum_type="Questions & Answers")
        asker = await self._contact()
        topic = await self._topic(forum, asker)
        answer = await self.Post.submit_reply(topic, await self._contact(), "answer")
        await topic.accept_answer(answer, asker)
        answer = await self._reload(answer)
        await answer.report(await self._contact(), "Off-Topic")
        await answer.action_reject()
        answer = await self._reload(answer)
        self.assertFalse(answer.is_accepted)
        flags = await get_model("ForumFlag").filter(post=answer.id).all()
        self.assertEqual({f.state for f in flags}, {"Upheld"})

    async def test_reporting_twice_is_one_report_and_own_posts_cannot_be_reported(self):
        forum = await self._forum()
        author = await self._contact()
        topic = await self._topic(forum, author)
        opening = await self.Post.filter(id=topic.opening_post_id).first()
        reporter = await self._contact()
        await opening.report(reporter, "Spam")
        await opening.report(reporter, "Spam")
        self.assertEqual(await get_model("ForumFlag").filter(post=opening.id).count(), 1)
        with self.assertRaises(UserError):
            await opening.report(author, "Spam")


class TestForumNotifications(_ForumFixture):
    async def _queued_for(self, post):
        return await get_model("Message").filter(tracking_identifier__startswith=f"forum_post_{post.id}_").all()

    async def test_followers_are_emailed_once_when_a_reply_goes_live(self):
        forum = await self._forum(moderation="Review Every Post")
        asker = await self._contact()
        topic = await self._topic(forum, asker, trusted=True)
        follower = await self._contact()
        await self.Sub.follow(follower, topic=topic)

        reply = await self.Post.submit_reply(topic, await self._contact(), "pending reply")
        self.assertEqual(reply.status, "Pending")
        self.assertEqual(await self._queued_for(reply), [], "nobody hears about a post nobody can read")

        await reply.action_approve()
        queued = await self._queued_for(reply)
        # The asker (auto-follower) and the follower; never the reply's own author.
        self.assertEqual(len(queued), 2)

        # Reported down and approved again: no second email.
        reply = await self._reload(reply)
        await reply.update(status="Pending")
        await (await self._reload(reply)).action_approve()
        self.assertEqual(len(await self._queued_for(reply)), 2)

    async def test_forum_followers_hear_about_new_topics(self):
        forum = await self._forum()
        follower = await self._contact()
        await self.Sub.follow(follower, forum=forum)
        topic = await self._topic(forum, await self._contact())
        opening = await self.Post.filter(id=topic.opening_post_id).first()
        self.assertEqual(len(await self._queued_for(opening)), 1)

    async def test_switching_notifications_off(self):
        await set_param("forum_notify_by_email", "false")
        forum = await self._forum()
        await self.Sub.follow(await self._contact(), forum=forum)
        topic = await self._topic(forum, await self._contact())
        opening = await self.Post.filter(id=topic.opening_post_id).first()
        self.assertEqual(await self._queued_for(opening), [])

    async def test_follow_is_idempotent_with_a_private_token_each(self):
        forum = await self._forum()
        member = await self._contact()
        first = await self.Sub.follow(member, forum=forum)
        again = await self.Sub.follow(member, forum=forum)
        self.assertEqual(first.id, again.id)
        topic = await self._topic(forum, await self._contact())
        other = await self.Sub.follow(member, topic=topic)
        self.assertNotEqual(first.token, other.token)
        self.assertGreaterEqual(len(first.token), 32)
