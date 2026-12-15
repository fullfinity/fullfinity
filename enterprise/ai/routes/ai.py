# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The endpoint the client asks questions through.

`auth="user"` and no `elevate()`: the loop and every tool it calls run in the requesting
user's context, so the assistant reads exactly what that person could read through the
normal UI. The Anthropic key never leaves the server.

A composed view is returned as a **ready-to-navigate action payload**, not as a spec the
client has to interpret. That keeps the client dumb — it already knows how to navigate a
`window_action` — and it means the arch is built by the same composer, validated the same
way, whether it came from a question or from a menu.

The panel streams SSE framing over a POST. Two halves that are usually conflated:

  * The FRAMING (`text/event-stream`, `data: …`) is what proxies special-case. Caddy —
    which every Deploy and SaaS instance is provisioned with — flushes it immediately,
    where an `application/x-ndjson` body may sit in a buffer until the answer is finished
    and look exactly like streaming was never built. Nginx behaves the same way. Getting
    that for free matters here because the Caddyfile is generated per instance, so
    needing a directive would mean changing provisioning for every customer.
  * `EventSource` is the CLIENT, and we do not use it — it is GET-only with no body and
    no custom headers, and this request carries a question, the conversation so far, and
    the database and company scoping. `fetch` + `ReadableStream` reads the same framing
    on a POST.
"""
import asyncio
import json

from fastapi import Request
from fastapi.responses import StreamingResponse

from fullfinity.engine.action_builder import (
    construct_chart_view,
    construct_pivot_view,
    get_action,
    process_views,
)
from fullfinity.engine.base import UserError, env_ctx, get_model, t
from fullfinity.engine.exceptions import FullfinityError
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.db import DatabaseManager
from fullfinity.engine.logging import logger
from fullfinity.engine.middleware import get_registry

from fullfinity.engine.assistant import answer, answer_stream, draft_reply, summarize

_db_manager = DatabaseManager()
from ..services.client import get_provider, is_enabled


async def _as_action(view_spec: dict) -> dict:
    """Turn a composed view spec into the action payload the shell navigates to.

    `replace_filter=True` always, including when the assistant composed no filter at all.
    Resolving `model=` alone lands on whichever WindowAction was registered first for it and
    brings that action's own filter along — so "top customers across all sales orders" was
    served by the Quotes action and answered with an empty pivot, because the orders it had
    just counted are Confirmed and the action shows Draft. The assistant has resolved the
    set; the action is only the container the views travel in.
    """
    model = view_spec["model"]
    view_type = view_spec["view_type"]

    # A record id turns this into "open THAT one" — the form view of a single record,
    # rather than the model's list with a blank create form on top of it.
    record_id = view_spec.get("record_id")
    action = await get_action(
        model=model,
        record_id=record_id or None,
        global_filter=view_spec.get("filter") or None,
        replace_filter=True,
    )

    if view_type in ("Pivot", "Chart"):
        registry = get_registry(model)
        constructor = construct_pivot_view if view_type == "Pivot" else construct_chart_view
        view_dict, _ = await constructor(model, registry, view_spec.get("spec"))
        arch, fields = await process_views(
            view_dict["arch"], view_model=model, view_type=view_type
        )
        # First in the list is what opens. A pivot the person asked for should not arrive
        # behind the list view they didn't.
        action["views"].insert(0, {
            "id": None,
            "type": view_type,
            "identifier": f"{model.lower()}_ai_{view_type.lower()}_view",
            "arch": arch,
            "fields": fields,
        })
    elif view_type in ("List", "Kanban", "Form"):
        # These already exist in the payload; bring the requested one to the front.
        for index, view in enumerate(action.get("views") or []):
            if view.get("type") == view_type and index:
                action["views"].insert(0, action["views"].pop(index))
                break

    return action


class AiController(Controller):
    # Whether to offer AI at all is answered by `/api/load_profile` (see routes/profile.py),
    # not by an endpoint of its own: a route belonging to an uninstalled module answers 404,
    # so asking cost every install without this module a console error at startup.

    @route("/api/ai/thread", methods=["POST"], auth="user")
    async def thread(self, request: Request):
        """Summarise a record's conversation, or draft a reply to it.

        Body: `{"task": "summarize"|"reply", "model": str, "record_id": int,
                "guidance": str}`
        Returns: `{"text": str}` — which the composer puts in front of the person to
        edit. Nothing is written here and nothing is sent: the reply the thread ends up
        with is the one they chose to send.
        """
        if not await is_enabled():
            raise UserError(t("AI is not set up on this system."))

        body = await request.json()
        model = body.get("model")
        record_id = body.get("record_id")
        if not model or not record_id:
            raise UserError(t("There is no record here to read."))

        task = body.get("task")
        if task == "summarize":
            return {"text": await summarize(await get_provider(), model, int(record_id))}
        if task == "reply":
            return {
                "text": await draft_reply(
                    await get_provider(), model, int(record_id), body.get("guidance") or ""
                )
            }
        raise UserError(t("That is not something that can be done with a conversation."))

    @route("/api/ai/ask/stream", methods=["POST"], auth="user")
    async def ask_stream(self, request: Request):
        """Answer a question, streaming as it goes.

        Events: `tool` (what it is doing), `text` (a delta), `action` (the composed view,
        ready to navigate), `done`, `error`. A question is several tool calls over several
        seconds, and a panel that sits blank until it finishes can show no progress and
        cannot be told apart from a hang.

        The composed view is resolved into a full action here rather than on the client:
        the arch is then built by the same composer whether it came from a question or a
        menu, and the client only has to navigate.
        """
        if not await is_enabled():
            raise UserError(t("AI is not set up on this system."))

        body = await request.json()
        question = (body.get("question") or "").strip()
        if not question:
            raise UserError(t("Ask a question first."))

        context = body.get("context") or None
        history = body.get("history") or None

        # A StreamingResponse's body runs AFTER the handler returns, by which time the
        # per-request transaction has exited and released its connection — so tool queries
        # issued from the generator land on a connection already being reset ("another
        # operation is in progress"). The stream therefore opens its OWN transaction, the
        # way scheduled work does, and carries the requesting user into it.
        #
        # Carrying the identity is not a convenience: without it the loop would run with no
        # user, and every record rule keyed on `uid` would resolve against nobody. This is
        # the same person's authority, moved to a second connection — never elevated.
        env = env_ctx.get()
        db_name = env.db_name
        user_id = env.user_id
        company_ids = list(env.active_company_ids or [])

        async def produce(queue):
            """Run the loop inside ONE transaction, pushing events onto the queue.

            A task, not the generator itself. The transaction must NOT span the
            generator's yields: an async generator is resumed in the CALLER's context each
            time, so the contextvar the connection is bound to is not stable across
            suspensions — the transaction ends up open on a connection whose context has
            moved on, and it is released still active. Here the whole loop runs to
            completion in one coroutine with one context, and the generator below only
            reads what it produced.
            """
            try:
                async with _db_manager.transaction(db_name, user_id):
                    inner = env_ctx.get()
                    inner.user = await get_model("User").filter(id=user_id).first()
                    inner.active_company_ids = company_ids

                    # Resolved in HERE, not outside: the settings are a company-scoped read,
                    # so they need this transaction's context and this request's company
                    # selection — both of which are only set up on the line above.
                    provider = await get_provider()

                    async for event in answer_stream(
                        provider, question, context=context, history=history
                    ):
                        if event["type"] == "action" and event.get("action"):
                            # Resolving the view is a database read, so it belongs in here
                            # with everything else that touches a connection.
                            event = {"type": "action", "action": await _as_action(event["action"])}
                        await queue.put(event)
            except FullfinityError as e:
                await queue.put({"type": "error", "message": str(e)})
            except Exception:
                # The DETAIL goes to the log and nowhere else. A traceback rendered into a
                # conversation is unreadable to the person who asked, tells them nothing
                # they can act on, and pushes the answer they were reading off the screen.
                logger.exception("AI question failed")
                await queue.put({"type": "error", "message": t("Something went wrong answering that.")})
            finally:
                await queue.put(None)

        async def events():
            queue = asyncio.Queue()
            task = asyncio.create_task(produce(queue))
            # An opening comment frame, flushed before anything is asked. The first real
            # event is a whole model round-trip away, and a response that sends no bytes
            # for several seconds looks identical to a hung one — to the browser, and to
            # any proxy deciding whether to keep the connection. A `:` line is a no-op to
            # every SSE reader, so it costs nothing but proves the pipe is open.
            yield ": open\n\n"
            try:
                while True:
                    event = await queue.get()
                    if event is None:
                        break
                    yield f"data: {json.dumps(event, default=str)}\n\n"
            except asyncio.CancelledError:
                raise
            except Exception:
                # Nothing may escape this generator. Once the 200 has gone out there is no
                # status code left to fail with — an exception here just severs the body,
                # which reaches the person as a browser-level network error carrying no
                # explanation and leaves nothing in the log to work from.
                logger.exception("AI stream failed")
                message = t("Something went wrong answering that.")
                yield f"data: {json.dumps({'type': 'error', 'message': message})}\n\n"
            finally:
                # A closed panel or a dropped connection must stop the work, not leave it
                # running and spending on an answer nobody will read.
                if not task.done():
                    task.cancel()

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            # Belt and braces for anyone fronting the app with nginx configured to buffer
            # regardless; Caddy needs nothing beyond the media type above.
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
        )

    @route("/api/ai/ask", methods=["POST"], auth="user")
    async def ask(self, request: Request):
        """Answer a question about this database's data.

        Body: `{"question": str, "context": {"model": str, "record_id": int} | None}`
        Returns: `{"text": str, "action": <window_action payload> | None, "usage": {...}}`
        """
        if not await is_enabled():
            raise UserError(t("AI is not set up on this system."))

        body = await request.json()
        question = (body.get("question") or "").strip()
        if not question:
            raise UserError(t("Ask a question first."))

        result = await answer(
            await get_provider(), question, context=body.get("context") or None
        )

        return {
            "text": result["text"],
            "action": await _as_action(result["view"]) if result["view"] else None,
            "usage": result["usage"],
        }
