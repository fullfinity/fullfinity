# SPDX-License-Identifier: Apache-2.0
"""The route index picks the route Starlette's full scan would have picked — every time.

Starlette tried every one of ~500 routes on every request (0.15-0.19ms for the API's own
endpoints). The index tries only the routes that could match the path's leading segments. It is
only correct if it never skips a route that would have matched, so this compares it with the full
scan over every route the product registers, for every method, plus the shapes that are easy to
get wrong: a parameter as the first segment, a mount, a 405, a trailing-slash redirect, a 404.

Run: ./fullfinity-server -c config.yaml test --module core -k route_index
"""

import re

import httpx
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Match, Mount, Route

from fullfinity.engine.router import _RouteIndex, install_route_index, router
from fullfinity.engine.testing import TestCase

_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")


def _sample(path):
    """A concrete URL the route itself answers."""
    path = re.sub(r"\{[^}:]+:path\}", "a/b", path)
    path = re.sub(r"\{[^}:]+:(int|float)\}", "1", path)
    path = re.sub(r"\{[^}:]+:uuid\}", "00000000-0000-0000-0000-000000000000", path)
    return re.sub(r"\{([^}:]+)\}", r"zz\1", path)


def _chosen(routes, scope):
    """What Starlette's own loop answers with: the first full match, else the first partial."""
    partial = None
    for route in routes:
        match, _ = route.matches(scope)
        if match == Match.FULL:
            return route, "full"
        if match == Match.PARTIAL and partial is None:
            partial = route
    return (partial, "partial") if partial is not None else (None, None)


def _scope(method, path):
    return {"type": "http", "method": method, "path": path, "root_path": "", "query_string": b"",
            "headers": []}


class RouteIndexTest(TestCase):
    async def test_every_registered_route_resolves_as_the_full_scan_does(self):
        async def noop(scope, receive, send):
            pass

        # The routes the product registers, plus mounts like the app's static folders.
        routes = [Mount("/static", app=noop)] + list(router.routes) + [Mount("/files", app=noop)]
        self.assertGreater(len(routes), 50, "the product's routes are not loaded")
        index = _RouteIndex(routes)
        paths = {_sample(route.path) for route in routes if isinstance(getattr(route, "path", None), str)}
        # Paths no route has, at each depth, must agree too (they reach the 404).
        paths |= {"/", "/nowhere", "/api", "/api/nowhere", "/api/nowhere/deeper", "/zz/zz/zz"}
        # Under a mount: the mount answers, unless a route claims the path first.
        paths |= {"/static/x.js", "/static", "/files/a/b", "/files"}
        compared = 0
        for path in sorted(paths):
            for method in _METHODS:
                scope = _scope(method, path)
                self.assertEqual(
                    _chosen(index.candidates(path), scope), _chosen(routes, scope),
                    f"{method} {path}",
                )
                compared += 1
        self.assertGreater(compared, 250)

    async def test_the_index_answers_like_starlette_end_to_end(self):
        def route(path, methods=("GET",)):
            async def answer(request):
                return PlainTextResponse(path)

            return Route(path, answer, methods=list(methods))

        inner = Starlette(routes=[route("/")])
        app = Starlette(routes=[
            route("/api/query/{name}", ("POST",)),
            route("/api/{anything}"),
            route("/{slug}"),
            route("/shop/cart"),
            Mount("/files", app=inner),
        ])
        install_route_index(app.router)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            self.assertEqual((await client.post("/api/query/X")).text, "/api/query/{name}")
            # A literal second segment that is not this route's falls to the parameter route.
            self.assertEqual((await client.get("/api/other")).text, "/api/{anything}")
            # The method does not match anything literal → the first PARTIAL answers 405.
            self.assertEqual((await client.get("/api/query/X")).status_code, 405)
            self.assertEqual((await client.get("/shop/cart")).text, "/shop/cart")
            self.assertEqual((await client.get("/pricing")).text, "/{slug}")
            self.assertEqual((await client.get("/files/")).status_code, 200)
            # Nothing matches: Starlette's own path, so the slash redirect still happens…
            redirect = await client.get("/shop/cart/", follow_redirects=False)
            self.assertEqual((redirect.status_code, redirect.headers["location"]), (307, "http://t/shop/cart"))
            # …and an unknown path is still a 404.
            self.assertEqual((await client.get("/a/b/c")).status_code, 404)

    async def test_a_route_added_after_start_is_found(self):
        async def text(request):
            return PlainTextResponse("late")

        app = Starlette(routes=[Route("/early", text)])
        install_route_index(app.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            self.assertEqual((await client.get("/early")).status_code, 200)
            app.router.routes.append(Route("/late/route", text))
            self.assertEqual((await client.get("/late/route")).text, "late")
