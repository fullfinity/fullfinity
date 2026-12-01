# SPDX-License-Identifier: Apache-2.0
"""The request `receive` channel, which serves two different questions.

A transaction conflict is retried by running the handler again, so the request body has to
survive being taken more than once. The way that was first done — swapping in a `receive`
that answered every call with the buffered body — broke every streamed response in the
framework, silently: a stream asks the same channel whether the client has hung up, got a
body back instead, and the ASGI layer severed the connection mid-body with nothing in the
log. Both halves are pinned here because neither is visible from the outside.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k body_replay
"""

from starlette.middleware.base import _CachedRequest

from fullfinity.engine.middleware import _rewind_buffered_body
from fullfinity.engine.testing import TestCase

BODY = b'{"question": "how many bills are in draft?"}'


def _request():
    """A cached request holding a body, with a disconnect queued behind it — the exact shape
    the middleware sees, since an ASGI server sends the body and then nothing until the
    client goes away."""
    messages = [
        {"type": "http.request", "body": BODY, "more_body": False},
        {"type": "http.disconnect"},
    ]

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/ai/ask/stream",
        "headers": [(b"content-type", b"application/json")],
    }
    return _CachedRequest(scope, receive)


class TestRequestBodyReplay(TestCase):
    async def test_asking_again_after_the_body_gets_the_disconnect(self):
        """What a streaming response is actually asking on the second call.

        It listens here to learn the browser hung up so it can stop producing. Answered with
        another body, Starlette raises from inside the ASGI machinery — past this
        middleware's error handling, after the status line has gone out — and the response is
        cut mid-body. That is a severed connection and an empty log, on every stream.
        """
        request = _request()
        await request.body()

        self.assertEqual((await request.wrapped_receive())["body"], BODY)
        self.assertEqual((await request.wrapped_receive())["type"], "http.disconnect")

    async def test_a_retry_is_handed_the_body_again(self):
        """A retried handler re-reads the body; without the rewind it gets a disconnect and
        parses an empty request instead of the one that was sent."""
        request = _request()
        await request.body()
        await request.wrapped_receive()

        _rewind_buffered_body(request)

        self.assertEqual((await request.wrapped_receive())["body"], BODY)

    async def test_the_rewind_is_repeatable(self):
        """Retries are bounded but plural — the second one must be served like the first."""
        request = _request()
        await request.body()

        for _ in range(3):
            _rewind_buffered_body(request)
            self.assertEqual((await request.wrapped_receive())["body"], BODY)
