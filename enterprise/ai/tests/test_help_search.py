# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""`search_help`: the assistant reading the help center to answer "how do I…".

The help center itself is stubbed — these tests are about what this side does with it: what
is allowed to leave the server, what the reader is told to press, which links exist, and
what happens when fullfinity.com cannot be reached.

Run with:
    ./fullfinity-server -c config.yaml test --module ai -k help_search
"""

import random
import string
from unittest import mock

from fullfinity.engine import vendor_service
from fullfinity.engine.assistant import tools
from fullfinity.engine.assistant.tools import help_search_words, search_help
from fullfinity.engine.testing import TestCase


def _topic():
    """A topic no other test has cached (the cache is keyed by the words sent)."""
    return "".join(random.choices(string.ascii_lowercase, k=10)) + " credit note"


_ARTICLE = {
    "title": "How do I issue a credit note?",
    "url": "/help/article/credit-notes",
    "text": "1. Open the posted invoice.\n2. Choose **Create Credit Note**, then **Post**.",
}


class TestWhatLeavesTheServer(TestCase):
    """The search runs on fullfinity.com, so its words leave the install. Only the topic may."""

    def test_numbers_references_amounts_and_emails_are_never_sent(self):
        """What code can recognise is removed in code. (A NAME cannot be told from a topic word
        — "Stripe" is both — so keeping names out is the tool description's job.)"""
        words = help_search_words("credit INV-0042 for €4,200 to ops@acme.test via https://x.y #12")
        self.assertEqual(words, ["credit", "via"])

    def test_filler_words_are_dropped_so_the_topic_can_match(self):
        """Every word must appear in an article, so "how", "do" and "I" would match nothing."""
        self.assertEqual(help_search_words("How do I send a credit note?"), ["send", "credit", "note"])

    async def test_a_question_with_no_topic_sends_nothing(self):
        async def never(*args, **kwargs):
            raise AssertionError("nothing should have been sent")

        with mock.patch.object(tools.vendor_service, "get_public", never):
            result = await search_help("how do I 42")
        self.assertEqual(result["articles"], [])


class TestReadingTheHelpCenter(TestCase):
    async def _search(self, answer, topic=None, language="en", catalogue=None):
        calls = []

        async def get_public(path, params=None, **kwargs):
            calls.append((path, params))
            if isinstance(answer, Exception):
                raise answer
            return answer

        async def translations(env, lang):
            return catalogue or {}

        with mock.patch.object(tools.vendor_service, "get_public", get_public), \
                mock.patch.object(tools, "current_language", lambda: language), \
                mock.patch.object(tools, "get_cached_translations", translations):
            result = await search_help(topic or _topic())
        return result, calls

    async def test_articles_come_back_with_their_text_and_an_absolute_link(self):
        result, calls = await self._search({"release": "0.0.1", "articles": [_ARTICLE]})
        path, params = calls[0]
        self.assertEqual(path, "/help/search.json")
        self.assertEqual(params["text"], 1)
        article = result["articles"][0]
        self.assertEqual(article["url"], vendor_service.base_url() + "/help/article/credit-notes")
        self.assertIn("**Create Credit Note**", article["text"])
        self.assertNotIn("older_release", result)

    async def test_labels_are_put_into_the_reader_s_language(self):
        """A French reader's screen says "Créer un avoir"; that is the button to name."""
        result, _ = await self._search(
            {"release": "0.0.1", "articles": [_ARTICLE]},
            language="fr",
            catalogue={"Create Credit Note": "Créer un avoir"},
        )
        text = result["articles"][0]["text"]
        self.assertIn("**Créer un avoir**", text)
        # No catalogue entry: the label stays as the article wrote it.
        self.assertIn("**Post**", text)

    async def test_an_unreachable_help_center_is_an_answer_not_an_error(self):
        result, _ = await self._search(vendor_service.VendorServiceError("offline"))
        self.assertTrue(result["unavailable"])
        self.assertNotIn("articles", result)

    async def test_an_older_server_is_told_a_screen_may_differ(self):
        result, _ = await self._search({"release": "999.0.0", "articles": [_ARTICLE]})
        self.assertIn("999.0.0", result["older_release"])

    async def test_no_match_says_to_try_broader_words(self):
        result, _ = await self._search({"release": "0.0.1", "articles": []})
        self.assertEqual(result["articles"], [])
        self.assertIn("fewer", result["note"])

    async def test_the_same_topic_is_asked_once(self):
        topic = _topic()
        await self._search({"release": "0.0.1", "articles": [_ARTICLE]}, topic=topic)
        result, calls = await self._search({"release": "0.0.1", "articles": []}, topic=topic)
        self.assertEqual(calls, [])
        self.assertEqual(len(result["articles"]), 1)
