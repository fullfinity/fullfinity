# SPDX-License-Identifier: Apache-2.0
"""A server error shows its traceback to staff only.

The 500 page and the API's error body carried the full traceback and the raw exception text for
every caller — an anonymous visitor to fullfinity.com saw file paths and engine internals on a
public URL. Staff still get both in the API's body (the in-app error modal is how a useful bug
report happens); everyone else, and every page a browser loads, gets a plain sentence and a
reference that finds the error in the server log.

Run: ./fullfinity-server -c config.yaml test --module core -k hides_internals
"""
import json

from starlette.requests import Request

import fullfinity.engine.middleware as middleware
from fullfinity.engine.testing import TestCase


def _request(accept):
    return Request({"type": "http", "method": "GET", "path": "/.well-known/x", "query_string": b"",
                    "headers": [(b"accept", accept.encode())]})


class TestErrorPageHidesInternalsFromPublic(TestCase):
    async def setUp(self):
        await super().setUp()
        self._real = middleware._is_internal_request
        self.mw = middleware.RequestMiddleware(app=lambda *a: None)

    async def tearDown(self):
        middleware._is_internal_request = self._real
        await super().tearDown()

    def _fail(self, accept):
        try:
            raise LookupError("<ContextVar name='env_ctx' at 0x7f>")
        except LookupError as exc:
            return self.mw._internal_error_response(_request(accept), "Server Error", str(exc))

    def test_a_visitor_sees_no_traceback_or_error_text(self):
        middleware._is_internal_request = lambda request=None: False
        page = self._fail("text/html").body.decode()
        self.assertNotIn("Traceback", page)
        self.assertNotIn("ContextVar", page)
        self.assertIn("reference", page)

        body = json.loads(self._fail("application/json").body)
        self.assertNotIn("traceback", body)
        self.assertNotIn("ContextVar", body["details"])

    def test_staff_still_get_the_traceback(self):
        middleware._is_internal_request = lambda request=None: True
        self.assertIn("traceback", json.loads(self._fail("application/json").body))
        # A page a browser loads is read by whoever loaded it: never the traceback, even for
        # staff — the reference finds it in the server log.
        page = self._fail("text/html").body.decode()
        self.assertNotIn("Traceback", page)
        self.assertIn("Reference", page)


def _request_with_state(accept, is_staff):
    req = _request(accept)
    req.state.is_staff = is_staff
    return req


class TestStaffIsRecognisedAfterTheTransactionEnds(TestCase):
    """The REAL staff check, not a stand-in.

    The tests above replace `_is_internal_request`, so they passed while the real one never
    recognised anybody: it read the user off the request's env, and the DB transaction resets
    that env before the exception reaches the middleware. Every staff user got the anonymous
    reference and lost the traceback and its Copy Error button. The answer is now recorded on
    `request.state` at authentication; these run with NO user in the env — the state the error
    handler actually sees — and expect the request's own record to decide.
    """

    async def setUp(self):
        await super().setUp()
        self.mw = middleware.RequestMiddleware(app=lambda *a: None)

    def _fail(self, req):
        try:
            raise LookupError("<ContextVar name='env_ctx' at 0x7f>")
        except LookupError as exc:
            return self.mw._internal_error_response(req, "Server Error", str(exc))

    def test_staff_recorded_on_the_request_get_the_traceback(self):
        body = json.loads(self._fail(_request_with_state("application/json", True)).body)
        self.assertIn("traceback", body, "staff were shown the anonymous reference")
        self.assertIn("ContextVar", body["details"])

    def test_a_request_recorded_as_not_staff_stays_hidden(self):
        body = json.loads(self._fail(_request_with_state("application/json", False)).body)
        self.assertNotIn("traceback", body)
        self.assertIn("reference", body["details"])

    def test_an_unauthenticated_request_fails_closed(self):
        body = json.loads(self._fail(_request("application/json")).body)
        self.assertNotIn("traceback", body)
