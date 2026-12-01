# SPDX-License-Identifier: Apache-2.0
"""What a signed-in request says about the person making it — recorded for services that must
pass it on, as HMRC's fraud prevention headers do.

- the browser's own report is kept to the fields and sizes it may carry, and nonsense is dropped;
- the client's port is the socket's, or — only behind a trusted proxy, which replaced the peer
  (port 0) — the one that proxy states;
- the second factor a session was opened with is recorded on its tokens and survives a refresh.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k ClientReport
"""

import json
from urllib.parse import quote

from jose import jwt
from starlette.requests import Request

from fullfinity.engine import middleware
from fullfinity.engine.api import auth as auth_api
from fullfinity.engine.base import get_model
from fullfinity.engine.config import get_config
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


def _request(client, headers=None, cookies=None):
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    if cookies:
        raw.append((b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()))
    return Request({"type": "http", "method": "POST", "path": "/api/execute/x/y", "headers": raw,
                    "query_string": b"", "client": client})


class ClientReportTest(TestCase):
    async def test_the_report_is_kept_to_what_may_be_passed_on(self):
        report = middleware._client_report(quote(json.dumps({
            "device_id": "beec798b-b366-47fa-b1f8-92cede14a1ce", "user_agent": "Mozilla/5.0",
            "screens": [{"width": 1920, "height": 1080, "scaling_factor": 1.25, "colour_depth": 24, "x": "y"}],
            "window": {"width": 1256, "height": 803}, "timezone_offset": 60, "extra": "dropped",
        })))
        self.assertEqual(report, {
            "device_id": "beec798b-b366-47fa-b1f8-92cede14a1ce", "user_agent": "Mozilla/5.0",
            "screens": [{"width": 1920, "height": 1080, "scaling_factor": 1.25, "colour_depth": 24}],
            "window": {"width": 1256, "height": 803}, "timezone_offset": 60,
        })
        self.assertIsNone(middleware._client_report("not json"))
        self.assertIsNone(middleware._client_report(quote(json.dumps([1, 2]))))
        self.assertIsNone(middleware._client_report(quote(json.dumps({"timezone_offset": 99999})))["timezone_offset"])

    async def test_the_port_comes_from_the_socket_or_the_trusted_proxy(self):
        middleware._record_client(_request(("198.51.100.7", 51234), {"X-Client-Port": "1"}), None, 1)
        self.assertEqual((middleware.get_request_ctx("client_ip"), middleware.get_request_ctx("client_port")),
                         ("198.51.100.7", 51234))
        middleware._record_client(_request(("198.51.100.7", 0), {"X-Client-Port": "40123"}), None, 1)
        self.assertEqual(middleware.get_request_ctx("client_port"), 40123)

    async def test_the_second_factor_stays_with_the_session(self):
        user = (await get_model("User").create(name="Two Factor", email="two.factor@example.com", timezone="UTC"))[0]
        passed = {"type": "TOTP", "at": "2026-11-23T10:00:00.000Z"}
        tokens = auth_api.mint_session(user.id, mfa=passed)
        response = await auth_api.refresh_token(auth_api.RefreshToken(refresh_token=tokens["refresh_token"]),
                                                _request(None))
        renewed = json.loads(response.body)["access_token"]
        self.assertEqual(jwt.decode(renewed, get_config("SECRET_KEY"), algorithms=["HS256"])["mfa"], passed)

        middleware._record_client(_request(("198.51.100.7", 1)), renewed, user.id)
        factor = middleware.get_request_ctx("client_multi_factor")[0]
        self.assertEqual((factor["type"], factor["timestamp"]), ("TOTP", "2026-11-23T10:00:00.000Z"))
        self.assertEqual(len(factor["unique_reference"]), 64)

        plain = auth_api.mint_session(user.id)
        middleware._record_client(_request(("198.51.100.7", 1)), plain["access_token"], user.id)
        self.assertEqual(middleware.get_request_ctx("client_multi_factor"), [])
