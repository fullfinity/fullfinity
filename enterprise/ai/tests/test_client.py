# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The Anthropic client the assistant is handed, the connection test, and the one call that
bypassed both. (The OpenAI side is pinned in `test_openai.py`.)

Three things this pins:

  * The client goes to Anthropic, with retries and a timeout stated — never to whatever an
    `ANTHROPIC_BASE_URL` left in the server's environment names.
  * Test Connection answers in the same sentences every other surface uses, never the
    service's own error body.
  * Reading a document turns a rejected key or a rate limit into something the person can act
    on. It used to be the one call that let the SDK's exception out raw.

Run with:
    ./fullfinity-server -c config.yaml test --module ai -k test_client
"""
from types import SimpleNamespace

from fullfinity.engine.base import UserError
from fullfinity.engine.testing import TestCase

from fullfinity.engine.assistant import client as assistant_client
from fullfinity.engine.assistant import extraction
from fullfinity.engine.assistant.providers import AnthropicProvider
from fullfinity.enterprise.ai.services.client import probe


def _provider(error=None):
    return AnthropicProvider(_Client(error))


def _status_error(cls, status, message="error"):
    return cls(
        message,
        response=SimpleNamespace(status_code=status, headers={}, request=None),
        body=None,
    )


class _Messages:
    """`client.messages.create` that answers, or raises what it was given."""

    def __init__(self, error=None):
        self._error = error
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return SimpleNamespace(content=[], stop_reason="max_tokens", usage=None)


class _Client:
    def __init__(self, error=None):
        self.messages = _Messages(error)


class TestTheClientIsPinned(TestCase):
    """What the client is built WITH. The constructor is recorded, never run — the harness
    refuses a real one, and a real one is not what is under test: the arguments are."""

    def _built_with(self):
        from unittest import mock

        recorded = {}

        def _record(**kwargs):
            recorded.update(kwargs)
            return SimpleNamespace(**kwargs)

        with mock.patch("anthropic.AsyncAnthropic", side_effect=_record):
            assistant_client.build_client("sk-ant-test")
        return recorded

    async def test_the_key_goes_to_anthropic_whatever_the_environment_says(self):
        """The SDK falls back to ANTHROPIC_BASE_URL when no base URL is passed — so a server
        with one set for an unrelated tool would send this company's key there."""
        self.assertEqual(self._built_with()["base_url"], "https://api.anthropic.com")

    async def test_the_key_is_the_one_handed_over(self):
        self.assertEqual(self._built_with()["api_key"], "sk-ant-test")

    async def test_retries_and_a_timeout_are_set(self):
        built = self._built_with()
        self.assertGreaterEqual(built["max_retries"], 2)
        self.assertEqual(built["timeout"], assistant_client.REQUEST_TIMEOUT)


class TestProbe(TestCase):
    async def test_working_settings_say_so(self):
        result = await probe(_provider())
        self.assertEqual(result["color"], "green")
        self.assertIn("Anthropic", result["message"])
        self.assertFalse(result["reload"])

    async def test_a_rejected_key_says_so_in_our_words(self):
        import anthropic

        error = _status_error(
            anthropic.AuthenticationError, 401,
            "Error code: 401 - {'type': 'error', 'error': {'type': 'authentication_error'}}",
        )
        result = await probe(_provider(error))
        self.assertEqual(result["color"], "red")
        self.assertIn("rejected", result["message"])
        self.assertNotIn("authentication_error", result["message"])

    async def test_a_rate_limited_key_says_so(self):
        import anthropic

        result = await probe(_provider(_status_error(anthropic.RateLimitError, 429)))
        self.assertEqual(result["color"], "red")
        self.assertIn("rate-limiting", result["message"])

    async def test_an_unrecognised_refusal_shows_no_provider_body(self):
        import anthropic

        error = _status_error(
            anthropic.BadRequestError, 400, "Error code: 400 - {'error': {'message': 'odd'}}",
        )
        result = await probe(_provider(error))
        self.assertEqual(result["color"], "red")
        self.assertNotIn("{", result["message"])


class TestExtractionSaysProviderFailuresPlainly(TestCase):
    async def _extract_with(self, error):
        async def _block(attachment):
            return {"type": "text", "text": "a bill"}

        original = extraction._document_block
        extraction._document_block = _block
        try:
            return await extraction.extract(_provider(error), None, "Contact", ["name"])
        finally:
            extraction._document_block = original

    async def test_a_rejected_key_is_a_user_error(self):
        import anthropic

        with self.assertRaises(UserError) as caught:
            await self._extract_with(_status_error(anthropic.AuthenticationError, 401))
        self.assertIn("Integrations", str(caught.exception))

    async def test_a_rate_limit_is_a_user_error(self):
        import anthropic

        with self.assertRaises(UserError):
            await self._extract_with(_status_error(anthropic.RateLimitError, 429))

    async def test_a_real_bug_keeps_its_traceback(self):
        with self.assertRaises(ValueError):
            await self._extract_with(ValueError("ours"))

    async def test_a_cut_off_read_is_refused_rather_than_half_parsed(self):
        with self.assertRaises(UserError):
            await self._extract_with(None)
