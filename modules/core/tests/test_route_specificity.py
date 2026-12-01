# SPDX-License-Identifier: Apache-2.0
"""The most specific route answers a request, whatever order the modules loaded in.

The router takes the FIRST route that matches, and registration order is module load order. The
portal's `/portal/{document_type}` loaded before the account portal's `/portal/organization`, so
"Your Accounts" answered "Document type 'organization' not found"; `/api/builder/view/{view_id}`
was declared above `/api/builder/view/overlay`, so the Builder's request for a view's saved
customisation read "overlay" as a view id and failed every time. Nothing raised: the wrong
handler answered. The router is now ordered by `route_specificity`; this pins that, after that
ordering, no route on disk is unreachable behind another.

Read from the source, so it covers every module on disk, installed here or not.

Run: ./fullfinity-server -c config.yaml test --module core -k route_specificity
"""

import re
from pathlib import Path

from fastapi import APIRouter
from starlette.routing import compile_path

from fullfinity.engine.router import order_routes_by_specificity, route_specificity
from fullfinity.engine.testing import TestCase

ROOT = Path(__file__).resolve().parents[4]
# `@route("/x", methods=[...])` on a controller, `@router.get("/x")` on a plain route file.
ROUTE = re.compile(r'@(?:route|router\.(get|post|put|patch|delete))\(\s*["\'](/[^"\']*)["\']([^\n]*)')
METHODS = re.compile(r'methods\s*=\s*\[([^\]]*)\]')


def _sample(path):
    """A concrete URL the route itself answers."""
    path = re.sub(r"\{[^}:]+:path\}", "a/b", path)
    path = re.sub(r"\{[^}:]+:(int|float)\}", "1", path)
    path = re.sub(r"\{[^}:]+:uuid\}", "00000000-0000-0000-0000-000000000000", path)
    return re.sub(r"\{([^}:]+)\}", r"zz\1", path)


def _routes_on_disk():
    routes = []
    for base in ("fullfinity/engine/api", "fullfinity/modules", "fullfinity/enterprise", "custom"):
        files = sorted((ROOT / base).glob("*.py")) if base.endswith("api") else \
            sorted((ROOT / base).glob("*/routes/**/*.py"))
        for file in files:
            for verb, url, rest in ROUTE.findall(file.read_text(encoding="utf-8")):
                if verb:
                    methods = {verb.upper()}
                else:
                    found = METHODS.search(rest)
                    methods = {m.strip().strip("\"'").upper() for m in found.group(1).split(",")} \
                        if found else {"GET"}
                routes.append((url, frozenset(methods), str(file.relative_to(ROOT))))
    return routes


class TestRouteSpecificity(TestCase):
    def test_a_literal_segment_wins_over_a_parameter(self):
        router = APIRouter()
        for path in ("/portal/{document_type}", "/portal/{document_type}/{record_id:int}",
                     "/files/{rest:path}", "/portal/organization", "/portal/organization/{org_id:int}",
                     "/files/report.pdf"):
            router.add_api_route(path, lambda: None, methods=["GET"])
        order_routes_by_specificity(router)
        paths = [r.path for r in router.routes]
        self.assertLess(paths.index("/portal/organization"), paths.index("/portal/{document_type}"))
        self.assertLess(paths.index("/portal/organization/{org_id:int}"),
                        paths.index("/portal/{document_type}/{record_id:int}"))
        self.assertLess(paths.index("/files/report.pdf"), paths.index("/files/{rest:path}"))

    def test_a_typed_parameter_wins_over_a_bare_one(self):
        self.assertLess(route_specificity("/x/{id:int}"), route_specificity("/x/{name}"))
        self.assertLess(route_specificity("/x/{name}"), route_specificity("/x/{rest:path}"))

    def test_no_route_on_disk_is_hidden_behind_another(self):
        routes = _routes_on_disk()
        self.assertGreater(len(routes), 200, "the scan found almost no routes — it is looking wrong")
        ordered = sorted(routes, key=lambda r: route_specificity(r[0]))
        compiled = [(url, methods, where, compile_path(url)[0]) for url, methods, where in ordered]
        hidden = []
        for j, (url, methods, where, _regex) in enumerate(compiled):
            sample = _sample(url)
            for other, other_methods, other_where, regex in compiled[:j]:
                if other != url and methods & other_methods and regex.match(sample):
                    hidden.append(f"{url} ({where}) answered by {other} ({other_where})")
                    break
        self.assertEqual(hidden, [], "these routes can never be reached")
