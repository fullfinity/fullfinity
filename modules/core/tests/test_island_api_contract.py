# SPDX-License-Identifier: Apache-2.0
"""What `/api/execute` and `/api/query` READ — the server half of the `window.fullfinity.api`
contract.

The browser helper and the endpoints are two sides of one request shape, and both of these
drifted apart without an error: `api.execute` sent a method's arguments beside `ids`, where
the endpoint never looks (every argument dropped, the method ran on its defaults), and
`api.query` sent one `order` string to an endpoint that takes a list (a 500 on any sort).

The client half — the request each helper actually sends — is pinned by
`app/src/utils/islandApi.test.js`, which runs the real framework.js. Change one, change both.

Run: ./fullfinity-server -c config.yaml test --module core -k island_api_contract
"""

import inspect
import typing

from fullfinity.engine.api import api as api_module
from fullfinity.engine.testing import TestCase


class TestIslandApiContract(TestCase):
    async def test_execute_reads_method_arguments_from_request_body(self):
        # `execute_method` is the route; `_execute_method` reads the request and runs the method.
        source = inspect.getsource(api_module._execute_method)
        self.assertIn('body.get("request_body"', source,
                      "the execute endpoint no longer reads arguments from `request_body` — "
                      "window.fullfinity.api.execute sends them there")
        self.assertIn('body.get("ids"', source)

    async def test_query_takes_order_by_as_a_list(self):
        annotation = api_module.QueryPayload.model_fields["order_by"].annotation
        args = typing.get_args(annotation)
        is_list = typing.get_origin(annotation) is list or any(
            typing.get_origin(a) is list for a in args)
        self.assertTrue(is_list, f"QueryPayload.order_by is {annotation!r}, not a list — "
                                 "window.fullfinity.api.query sends a list")
