# SPDX-License-Identifier: Apache-2.0
"""The website's page counter: one call per page view, from the page's own script.

Safe to expose. It takes a path and, on a tab's first page, where the visit came from — and
nothing that identifies anyone. It refuses anything that is not a page of the site, ignores
crawlers and the site's own staff, is rate-limited per address, and always answers 204 so a
page never waits on it or learns anything from it.

How a visitor is counted without being identified: see `models/website_traffic.py`.
"""
import hashlib
import secrets
from zoneinfo import ZoneInfo

from fastapi import Request
from fastapi.responses import Response

from fullfinity.engine.base import client_ip, company_today, env_ctx, get_model
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.logging import logger
from fullfinity.engine.models import elevate
from fullfinity.engine.utils import get_current_user_group_identifiers, utc_now
from fullfinity.modules.core.timezones import zone_name

from .. import visits

_VIEWS_PER_ADDRESS_PER_HOUR = 600
# Scratch keys outlive their day by one, so a view a moment after midnight still finds the
# salt it was hashed with, and then everything about that day is gone.
_SCRATCH_TTL = 2 * 86400


async def _site_day(website):
    """Today on the website's own clock — its company's day when its zone is unknown."""
    try:
        return utc_now().astimezone(ZoneInfo(zone_name(website.timezone))).date()
    except Exception:
        return await company_today(website.company_id)


async def _visitor(store, website_id, day, request):
    """A visitor's identity for this site, for this day only: a daily random salt with their
    address and browser, hashed in memory. Never written anywhere a person could be followed:
    the salt is replaced daily and expires, so yesterday's hash cannot be recomputed."""
    key = f"salt:{website_id}:{day.isoformat()}"
    salt = await store.get(key)
    if not salt:
        async with store.lock(key):
            salt = await store.get(key)
            if not salt:
                salt = secrets.token_hex(16)
                await store.set(key, salt, ttl=_SCRATCH_TTL)
    agent = request.headers.get("user-agent", "")
    return hashlib.sha256(f"{salt}|{client_ip(request)}|{agent}".encode()).hexdigest()[:24]


class WebControllerWebsiteTraffic(Controller):
    __inherit__ = "web"

    @route("/website/traffic", methods=["POST"], auth="public")
    async def count_page_view(self, request: Request):
        """Count one page view; on a tab's first page, one visit and where it came from."""
        nothing = Response(status_code=204)
        agent = request.headers.get("user-agent", "")
        # Staff browsing their own site are not visitors: on a small site they would be most
        # of the figures. A signed-in customer (portal) is a visitor like any other.
        if visits.is_bot(agent) or "core_internal" in get_current_user_group_identifiers():
            return nothing
        try:
            body = await request.json()
        except Exception:
            return nothing
        if not isinstance(body, dict):
            return nothing
        path = visits.page_path(body.get("path"))
        if path is None:
            return nothing

        website = await self._get_website_for_request(request)
        if website is None:
            return nothing
        day = await _site_day(website)
        first_page = bool(body.get("first"))

        store = env_ctx.get().valstore("website")
        try:
            # The limit is per address, but the key holds a digest of it, not the address.
            address = hashlib.sha256(client_ip(request).encode()).hexdigest()[:24]
            if await store.hit(f"views:{address}", _VIEWS_PER_ADDRESS_PER_HOUR, 3600):
                return nothing
            visitor = await _visitor(store, website.id, day, request)
            stamp = f"{website.id}:{day.isoformat()}:{visitor}"
            # `hit` with a limit of one is an atomic "first time?": the first call is not over
            # the limit, every later one is — so two views at once cannot both count as new.
            new_site_visitor = not await store.hit(f"site:{stamp}", 1, _SCRATCH_TTL)
            new_page_visitor = not await store.hit(f"page:{stamp}:{path}", 1, _SCRATCH_TTL)
        except Exception:
            # No scratch store: count the view rather than lose it, without the dedupe.
            logger.exception("website traffic: scratch store unavailable")
            new_site_visitor = new_page_visitor = True

        visit = None
        if first_page:
            visit = visits.describe(body, request.headers.get("host", ""))
            visit["device"] = visits.device_of(agent)
        with elevate():
            await get_model("WebsiteTrafficDay").record_view(
                website.id, day, path, new_page_visitor=new_page_visitor,
                new_site_visitor=new_site_visitor, visit=visit)
        return nothing
