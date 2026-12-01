# SPDX-License-Identifier: Apache-2.0
"""A public link's query string must survive the `db` cookie bounce.

Every server-rendered public page goes through `_handle_database_selection` first, and a
visitor arriving without a `db` cookie gets redirected back to the same address so the
cookie can be planted. That redirect used to be built from the PATH alone — so the query
string was dropped on the way, on precisely the visit where it always happens: the first
one, from a link someone was sent.

For a page whose whole authorisation IS the query string — an online-payment checkout link
(`?token=…`), a payment-link portal page (`?payment_token=…`), an emailed invitation
(`/reset-password?token=…`) — the visitor then landed on the same URL stripped of the token
and was refused, with nothing in the UI to explain it and nothing wrong with the link.

There are TWO bounces to get right, on the same first visit: the controller's and the
engine router's. Fixing only the controller left the invitation link still arriving at a
token-less password form ("password and token are required"), so both are pinned here.

Run: ./fullfinity-server -c config.yaml test --module core -k query_survives
"""

from types import SimpleNamespace

from fullfinity.engine.testing import TestCase
from fullfinity.engine.web_page import _redirect_target
from fullfinity.modules.core.routes.web import WebController


class _Request:
    """Just the parts `_same_path_redirect` reads."""

    def __init__(self, query: str):
        pairs = [p.split("=", 1) for p in query.split("&") if p]
        self._items = [(k, v) for k, v in pairs]
        self.query_params = SimpleNamespace(
            multi_items=lambda: list(self._items),
            get=lambda key, default=None: dict(self._items).get(key, default),
        )


class TestPublicUrlQuerySurvivesDbBounce(TestCase):
    def test_token_is_carried_through_the_redirect(self):
        response = WebController()._same_path_redirect(
            _Request("token=s3cret-token"), "online_payment/checkout/TXN-ABC"
        )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            response.headers["location"],
            "/online_payment/checkout/TXN-ABC?token=s3cret-token",
            "the token was dropped — the payer lands on a page that refuses them",
        )

    def test_the_consumed_db_param_is_the_only_thing_dropped(self):
        response = WebController()._same_path_redirect(
            _Request("db=books&payment_token=abc&amount=50"),
            "portal/invoices/7/pay",
            drop=("db",),
        )

        location = response.headers["location"]
        self.assertNotIn("db=books", location)
        self.assertIn("payment_token=abc", location)
        self.assertIn("amount=50", location)

    def test_a_bare_url_stays_bare(self):
        """No query in, no trailing `?` out — the redirect target must not change shape."""
        response = WebController()._same_path_redirect(_Request(""), "login")

        self.assertEqual(response.headers["location"], "/login")

    # --- the engine router's own bounce (web_page.py) ---------------------------------

    def test_the_engine_router_carries_the_invite_token(self):
        """An emailed set-password link is nothing but its token."""
        target = _redirect_target(_Request("token=SZGd8Bmihf-90aPXU6Q"), "/reset-password")

        self.assertEqual(
            target,
            "/reset-password?token=SZGd8Bmihf-90aPXU6Q",
            "the invitation lands on a token-less form: 'password and token are required'",
        )

    def test_the_engine_router_drops_only_the_db_selector(self):
        target = _redirect_target(_Request("db=books&next=/portal&token=abc"), "/login")

        self.assertNotIn("db=books", target)
        self.assertIn("next=%2Fportal", target)
        self.assertIn("token=abc", target)

    def test_the_engine_router_leaves_a_bare_url_bare(self):
        self.assertEqual(_redirect_target(_Request(""), "/"), "/")
