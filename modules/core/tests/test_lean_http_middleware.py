# SPDX-License-Identifier: Apache-2.0
"""`LeanHTTPMiddleware` behaves as Starlette's `BaseHTTPMiddleware` does, scenario for scenario.

The request middleware moved off Starlette's base class to cut its per-request cost. What the
middleware's `dispatch` relies on must not move with it: the route's response comes back as soon
as it STARTS (so the transaction commits before the client sees anything), a streamed body is
relayed afterwards, the app's exceptions surface where they did, a body read in `dispatch` is
replayed to the route, a retry may call the route again, and a background task still runs after
the body. Each scenario runs through both classes, with the same `dispatch`, and must produce the
same response and the same order of events.

Run: ./fullfinity-server -c config.yaml test --module core -k lean_http_middleware
"""

import httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, PlainTextResponse, StreamingResponse
from starlette.routing import Route

from fullfinity.engine.http_middleware import LeanHTTPMiddleware
from fullfinity.engine.testing import TestCase


class Conflict(Exception):
    pass


def _build(base):
    """One app per run: routes and a dispatch that log what happened, in order."""
    events = []
    attempts = {"n": 0}

    async def json_route(request):
        events.append("route")
        return JSONResponse({"ok": True})

    async def echo(request):
        body = await request.body()
        events.append(f"route-read:{body.decode()}")
        return PlainTextResponse(body)

    async def stream(request):
        async def chunks():
            for part in ("a", "b", "c"):
                events.append(f"chunk:{part}")
                yield part

        return StreamingResponse(chunks(), media_type="text/plain")

    async def stream_boom(request):
        async def chunks():
            yield "first"
            raise ValueError("mid-stream")

        return StreamingResponse(chunks(), media_type="text/plain")

    async def boom(request):
        raise ValueError("before the response")

    async def background(request):
        return PlainTextResponse("done", background=BackgroundTask(lambda: events.append("background")))

    async def retry(request):
        attempts["n"] += 1
        await request.body()
        if attempts["n"] == 1:
            raise Conflict()
        return PlainTextResponse(f"attempt {attempts['n']}")

    async def nothing(request):
        raise AssertionError("dispatch answers this one itself")

    class Middleware(base):
        async def dispatch(self, request, call_next):
            if request.url.path == "/early":
                events.append("early")
                return PlainTextResponse("early", status_code=418)
            body = await request.body()
            events.append(f"dispatch-read:{body.decode()}")
            try:
                response = await call_next(request)
            except Conflict:
                events.append("conflict")
                # What the transaction retry does: let the route read the body again.
                request._wrapped_rcv_consumed = False
                request._wrapped_rcv_disconnected = False
                response = await call_next(request)
            events.append(f"after-call-next:{response.status_code}")
            response.headers["X-After"] = "yes"
            return response

    app = Starlette(routes=[
        Route("/json", json_route), Route("/echo", echo, methods=["POST"]), Route("/stream", stream),
        Route("/stream-boom", stream_boom), Route("/boom", boom), Route("/background", background),
        Route("/retry", retry, methods=["POST"]), Route("/early", nothing),
    ])
    app.add_middleware(Middleware)
    return app, events


async def _run(base, method, path, body=None):
    app, events = _build(base)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        try:
            response = await client.request(method, path, content=body)
        except Exception as exc:  # the app's exception reaches the server, as in production
            return ("raised", type(exc).__name__, str(exc)), events
    return (response.status_code, response.text, response.headers.get("x-after")), events


class LeanHTTPMiddlewareTest(TestCase):
    async def _same(self, method, path, body=None):
        theirs = await _run(BaseHTTPMiddleware, method, path, body)
        ours = await _run(LeanHTTPMiddleware, method, path, body)
        self.assertEqual(ours, theirs, f"{method} {path}")
        return ours

    async def test_a_plain_response(self):
        (status, text, after), events = await self._same("GET", "/json")
        self.assertEqual((status, after), (200, "yes"))
        self.assertEqual(events, ["dispatch-read:", "route", "after-call-next:200"])

    async def test_the_body_dispatch_read_reaches_the_route(self):
        (status, text, _), events = await self._same("POST", "/echo", b"payload")
        self.assertEqual(text, "payload")
        self.assertEqual(events, ["dispatch-read:payload", "route-read:payload", "after-call-next:200"])

    async def test_a_streamed_body_is_relayed_after_dispatch_returns(self):
        (status, text, _), events = await self._same("GET", "/stream")
        self.assertEqual(text, "abc")
        # The first chunk is produced while `call_next` hands the response back (an unbuffered
        # hand-off lets the app run one step); the rest only once dispatch has returned.
        self.assertLess(events.index("after-call-next:200"), events.index("chunk:b"))

    async def test_an_exception_before_the_response_reaches_dispatch(self):
        result, events = await self._same("GET", "/boom")
        self.assertEqual(result[:2], ("raised", "ValueError"))
        self.assertNotIn("after-call-next:200", events)

    async def test_an_exception_mid_stream_is_raised_when_the_body_ends(self):
        result, _ = await self._same("GET", "/stream-boom")
        self.assertEqual(result[:2], ("raised", "ValueError"))

    async def test_a_background_task_runs_after_dispatch(self):
        _, events = await self._same("GET", "/background")
        self.assertLess(events.index("after-call-next:200"), events.index("background"))

    async def test_a_retry_calls_the_route_again_with_the_same_body(self):
        (status, text, _), events = await self._same("POST", "/retry", b"x")
        self.assertEqual((status, text), (200, "attempt 2"))
        self.assertIn("conflict", events)

    async def test_dispatch_may_answer_without_the_route(self):
        (status, text, after), events = await self._same("GET", "/early")
        self.assertEqual((status, text, after), (418, "early", None))
        self.assertEqual(events, ["early"])
