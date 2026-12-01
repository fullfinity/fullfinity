# SPDX-License-Identifier: Apache-2.0
"""The Support tab in the app's "?" menu: this installation's requests to Fullfinity support.

A thin client. Every call goes to fullfinity.com through `vendor_service`, which attaches this
installation's licence; whether it may ask, which customer account it is, and what the signed-in
person may see are all decided THERE, from our records of the licence. Nothing here decides
entitlement, so there is nothing here to edit out.

What it adds is what only the installation knows: who is signed in (name, email, and whether
they administer this installation — an administrator sees every request of the account), and
what to tell support about the installation itself (version, apps, database, and the screen the
request was raised from), which is what makes a request answerable without a round of questions.

Transient: nothing is stored on this side. A request lives on fullfinity.com, where support
works it, and is read back from there each time.
"""

from fullfinity import __version__
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.module_registry import get_installed_modules
from fullfinity.engine.vendor_service import VendorServiceError, post

# How long the unread count behind the "?" dot is reused. The Support tab asks with `fresh`
# whenever it opens, so this only bounds how often the dot's poll reaches fullfinity.com.
_STATUS_TTL = 300
# When fullfinity.com cannot be reached at all, the whole installation waits before trying again
# — 2, then 5, then 15 minutes for as long as it stays down — rather than every person's every
# poll making an outbound call that fails (an offline or firewalled install did exactly that).
# The streak outlives the longest wait so the steps keep growing; one answer clears both.
_OUTAGE_KEY = "support_outage"
_OUTAGE_STREAK_KEY = "support_outage_streak"
_OUTAGE_BACKOFF = (120, 300, 900)
_UNAVAILABLE = {"available": False, "reason": "unreachable", "unread": 0}
_KINDS = ("Product", "Billing")


class SupportDesk(Model):
    _verbose_name = "Support"
    _transient = True
    # The client-callable methods take `self`, not `cls`: /api/execute calls a transient model's
    # method on an in-memory instance it builds for the call, so a `cls`-first one can never be
    # reached from the app (pinned for every transient model by test_transient_callables_take_self).

    async def _support_person(cls):
        env = env_ctx.get()
        user = env.user
        is_admin = await get_model("User").filter(id=user.id, groups__identifier="core_admin").exists()
        return {"name": user.name, "email": user.email, "is_admin": is_admin}

    async def _support_call(cls, path, body):
        return await post(path, {**body, "person": await cls._support_person()})

    async def _support_forget_status(cls):
        env = env_ctx.get()
        await env.valstore("core").delete(f"support_status:{env.user_id}")

    @Model.client_callable
    async def support_status(self, fresh: bool = False):
        """Whether this person can use Support from the app, and how many answers await them.

        `{available, reason, unread}` — `reason` is unlicensed (no licence: support
        comes with a subscription), unidentified (licensed, but support cannot tell yet which
        customer this is), not_entitled, or unreachable. Never raises: the "?" menu must open
        whatever fullfinity.com says.

        `fresh` asks fullfinity.com now, past every remembered answer — the Support tab passes
        it when it opens, because someone looking at it is owed the true state. The dot's
        background poll does not, and is answered from what was last heard.
        """
        env = env_ctx.get()
        store = env.valstore("core")
        key = f"support_status:{env.user_id}"
        if not fresh:
            cached = await store.get(key)
            if cached is not None:
                return cached
            if await store.exists(_OUTAGE_KEY):
                return dict(_UNAVAILABLE)
        try:
            data = await self._support_call("/api/support/requests", {})
        except VendorServiceError as exc:
            if exc.error in ("unlicensed", "unidentified", "not_entitled"):
                # The reason, not fullfinity.com's sentence: the menu says it in the reader's language.
                status = {"available": False, "reason": exc.error, "unread": 0}
            elif exc.status_code is None or exc.status_code >= 500:
                await self._support_note_outage()
                return dict(_UNAVAILABLE)
            else:
                # fullfinity.com answered, but with something the menu has no words for: this
                # person's answer, remembered as briefly as an outage's first step.
                status = dict(_UNAVAILABLE)
                await store.set(key, status, ttl=_OUTAGE_BACKOFF[0])
                return status
        else:
            status = {"available": True, "reason": None, "unread": int(data.get("unread") or 0)}
        await store.delete(_OUTAGE_KEY, _OUTAGE_STREAK_KEY)
        await store.set(key, status, ttl=_STATUS_TTL)
        return status

    async def _support_note_outage(cls):
        """fullfinity.com could not be reached: hold every poll off for the next back-off step."""
        store = env_ctx.get().valstore("core")
        streak = await store.incr(_OUTAGE_STREAK_KEY)
        await store.expire(_OUTAGE_STREAK_KEY, _OUTAGE_BACKOFF[-1] * 2)
        await store.set(_OUTAGE_KEY, True, ttl=_OUTAGE_BACKOFF[min(streak, len(_OUTAGE_BACKOFF)) - 1])

    @Model.client_callable
    async def list_requests(self):
        """This person's requests — every request of the account, for an administrator."""
        data = await self._support_ask("/api/support/requests", {})
        return {"requests": data.get("requests") or [], "unread": int(data.get("unread") or 0)}

    @Model.client_callable
    async def open_request(self, request_id: int):
        """One request and its conversation. Opening it marks our answer read."""
        data = await self._support_ask("/api/support/request", {"request": int(request_id)})
        await self._support_forget_status()
        return data

    @Model.client_callable
    async def raise_request(self, subject: str, description: str, kind: str = "Product", urgent: bool = False,
                            app: str = None, screen: str = None, files: list = None):
        """Send a new request, with what support needs to know about this installation."""
        if kind not in _KINDS:
            raise ValidationError(t("Choose whether this is about the product or about billing."))
        env = env_ctx.get()
        context = {
            "version": __version__,
            "database": env.db_name,
            "apps": sorted(get_installed_modules(env.db_name)),
            "app": (app or "")[:100],
            "screen": (screen or "")[:500],
            "base_url": await get_base_url(),
        }
        data = await self._support_ask("/api/support/raise", {
            "subject": subject, "description": description, "kind": kind, "urgent": bool(urgent),
            "context": context, "files": files or [],
        })
        await self._support_forget_status()
        return data

    @Model.client_callable
    async def answer_request(self, request_id: int, message: str = "", files: list = None):
        """Reply on a request."""
        data = await self._support_ask("/api/support/answer", {
            "request": int(request_id), "message": message or "", "files": files or [],
        })
        await self._support_forget_status()
        return data

    async def _support_ask(cls, path, body):
        """A call whose refusal is the person's to read: fullfinity.com's own words, as a toast."""
        try:
            return await cls._support_call(path, body)
        except VendorServiceError as exc:
            raise UserError(t("Support could not do this: {reason}", reason=str(exc)))
