# SPDX-License-Identifier: Apache-2.0
"""The server's own error answers are a page for a browser and JSON for everyone else.

Opening a page while a module operation ran printed
`{"code":"MODULE_OP_IN_PROGRESS",...}` in the browser window: the middleware answered every
request it refused itself with the API's JSON. A page navigation now gets a plain, self-contained
page (`error_response` chooses), and every other caller — the app's API, a page script's
`fetch()`, a POST, any `/api/` path — keeps the byte-identical JSON it reads its `code` from.

Run: ./fullfinity-server -c config.yaml test --module core -k error_response_chooser
"""
import ast
import inspect
import json

from starlette.requests import Request

import fullfinity.engine.middleware as middleware
from fullfinity.engine.testing import TestCase

_NAVIGATION = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"

# Exactly what these answers were before the chooser existed — the safety promise to API callers.
_MODULE_OP_JSON = (b'{"code":"MODULE_OP_IN_PROGRESS","error":"Service temporarily unavailable",'
                   b'"details":"A module operation is in progress, please retry"}')
_DB_UNAVAILABLE_JSON = (b'{"code":"DATABASE_UNAVAILABLE","error":"Temporarily unavailable",'
                        b'"details":"The database connection was interrupted. Please try again in a moment."}')


def _request(path="/portal/servers/3", accept=_NAVIGATION, method="GET"):
    return Request({"type": "http", "method": method, "path": path, "query_string": b"",
                    "headers": [(b"accept", accept.encode())]})


class TestErrorResponseChooser(TestCase):
    async def setUp(self):
        await super().setUp()
        self.mw = middleware.RequestMiddleware(app=lambda *a: None)
        self._real_wait = middleware._wait_for_module_op

        async def still_running(db_name=None):
            return None

        middleware._wait_for_module_op = still_running

    async def tearDown(self):
        middleware._wait_for_module_op = self._real_wait
        await super().tearDown()

    async def _during_module_op(self, **kw):
        # The real call site: the request transaction's module-operation guard.
        return await self.mw.process_request_with_transaction(_request(**kw), None, "dev_scratch_x", None)

    async def test_a_navigation_during_a_module_operation_gets_a_page_that_reloads(self):
        response = await self._during_module_op()
        self.assertEqual(response.status_code, 503)
        self.assertIn("text/html", response.headers["content-type"])
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["retry-after"], "3")
        page = response.body.decode()
        self.assertIn('<meta http-equiv="refresh" content="5">', page)
        self.assertIn("Updating Fullfinity", page)
        self.assertNotIn("MODULE_OP_IN_PROGRESS", page)
        self.assertNotIn("{", page.split("<body>")[1], "the page body carries JSON")

    async def test_every_other_caller_keeps_the_identical_json(self):
        for kw in ({"accept": "*/*"},
                   {"accept": "application/json"},
                   {"method": "POST"},
                   {"path": "/api/execute/Contact/read"}):
            response = await self._during_module_op(**kw)
            self.assertEqual(response.status_code, 503, kw)
            self.assertEqual(response.body, _MODULE_OP_JSON, kw)
            self.assertEqual(response.headers["retry-after"], "3", kw)
            self.assertIn("application/json", response.headers["content-type"], kw)
            self.assertNotIn("cache-control", response.headers, kw)

    def test_database_unavailable(self):
        page = middleware._database_unavailable_response(_request())
        self.assertEqual(page.status_code, 503)
        self.assertIn("Temporarily unavailable", page.body.decode())
        self.assertIn('http-equiv="refresh"', page.body.decode())
        for kw in ({"accept": "*/*"}, {"method": "POST"}, {"path": "/api/x"}):
            response = middleware._database_unavailable_response(_request(**kw))
            self.assertEqual((response.status_code, response.body), (503, _DB_UNAVAILABLE_JSON), kw)
            self.assertNotIn("retry-after", response.headers, kw)

    def test_interpolated_text_is_escaped(self):
        response = middleware.error_response(
            _request(), 500, {}, title="<b>t</b>", line="<script>alert(1)</script>",
            reference='"><script>alert(2)</script>')
        page = response.body.decode()
        self.assertNotIn("<script>", page)
        self.assertNotIn("<b>t</b>", page)
        self.assertIn("&lt;script&gt;alert(2)&lt;/script&gt;", page)

    def test_an_internal_error_page_shows_no_technical_detail_and_does_not_reload(self):
        for staff in (True, False):
            req = _request()
            req.state.is_staff = staff
            try:
                raise LookupError("<ContextVar name='env_ctx' at 0x7f>")
            except LookupError as exc:
                response = self.mw._internal_error_response(req, "Server Error", str(exc))
            page = response.body.decode()
            self.assertEqual(response.status_code, 500)
            self.assertIn("Something went wrong", page)
            self.assertIn("Reference", page)
            for leak in ("Traceback", "ContextVar", "LookupError", 'File "'):
                self.assertNotIn(leak, page, f"staff={staff}")
            self.assertNotIn("refresh", page)
            self.assertEqual(response.headers["cache-control"], "no-store")


class TestNoErrorBypassesTheChooser(TestCase):
    """A new call site cannot answer a 5xx with JSON of its own: every 5xx the middleware
    builds is built inside `error_response`, and the helpers that wrap it are handed the request
    (without it they could not tell a navigation from an API call)."""

    def test_every_5xx_is_built_by_the_chooser(self):
        tree = ast.parse(inspect.getsource(middleware))
        offenders = []
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or fn.name == "error_response":
                continue
            for node in ast.walk(fn):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and node.func.id in ("JSONResponse", "HTMLResponse", "Response")):
                    continue
                status = next((k.value for k in node.keywords if k.arg == "status_code"), None)
                literal = status.value if isinstance(status, ast.Constant) else None
                if literal is None or literal >= 500:
                    offenders.append(f"{fn.name}:{node.lineno}")
        # `error_response` is defined at module level, so nested walks may list a site twice.
        self.assertEqual(sorted(set(offenders)), [],
                         "build a 5xx (or a computed status) through error_response")

    def test_the_wrapped_helpers_are_always_given_the_request(self):
        tree = ast.parse(inspect.getsource(middleware))
        calls = [n for n in ast.walk(tree)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                 and n.func.id in ("_module_op_busy_response", "_database_unavailable_response")]
        self.assertGreaterEqual(len(calls), 7)
        for call in calls:
            self.assertEqual(len(call.args), 1, f"line {call.lineno}")
        self.assertNotIn("_render_error_page", vars(middleware),
                         "the old HTML builder, which bypassed the chooser, is back")
