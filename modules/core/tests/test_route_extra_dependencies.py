# SPDX-License-Identifier: Apache-2.0
"""A route's own `dependencies=` add to the one its `auth=` attaches — never replace it.

`@route(..., auth="internal", dependencies=[Depends(x)])` used to register with ONLY `x`: the
route kwargs were spread after the auth dependency and overwrote it, so the route served
everyone with nothing raised anywhere.

Run: ./fullfinity-server -c config.yaml test --module core -k route_extra_dependencies
"""
from fastapi import APIRouter, Depends, Request
from fastapi.routing import APIRoute

from fullfinity.engine.controller import _register_route, route
from fullfinity.engine.middleware import requires_internal
from fullfinity.engine.testing import TestCase


async def _extra_guard():
    return None


class _Probe:
    @route("/__probe/extra-deps", methods=["GET"], auth="internal", dependencies=[Depends(_extra_guard)])
    async def probe(self, request: Request):
        return {}


class TestRouteExtraDependencies(TestCase):
    async def test_auth_dependency_survives_extra_dependencies(self):
        info = _Probe.probe._route_info
        router = APIRouter()
        _register_route(
            router,
            "get",
            info.path,
            _Probe,
            {"info": info, "method": _Probe.probe},
            [Depends(requires_internal)],
            None,
            info.kwargs,
            None,
        )
        registered = next(r for r in router.routes if isinstance(r, APIRoute) and r.path == info.path)
        guards = [d.call for d in registered.dependant.dependencies]
        self.assertIn(requires_internal, guards)
        self.assertIn(_extra_guard, guards)
        # The declaration itself is left untouched for the next registration (per database).
        self.assertIn("dependencies", info.kwargs)
