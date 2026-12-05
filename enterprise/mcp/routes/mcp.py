# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The Model Context Protocol endpoint — JSON-RPC 2.0 over HTTP.

**Stateless on purpose.** The protocol allows a server to hold a session and hand back an
id; this one does not, because it has nothing to keep. Every call is authenticated by the
credential it presents and answered from the database that credential belongs to, so two
calls in the same conversation are related only by what the assistant remembers. That means
no session store to expire, nothing to resume after a restart, and no way for one
conversation to inherit another's authority.

**No server-initiated messages.** The transport's `GET` leg exists so a server can push
notifications to a client. This one never has anything to push, so it declines the method
rather than holding a stream open that will stay silent forever.

**Authentication is the platform's.** The platform's authenticator accepts an `ff_` API key,
a session token, or an `mcp_` OAuth access token (audience-bound to this endpoint — see
`models/oauth.py`) on `Authorization: Bearer`. Whichever it was, the call runs as that account
with exactly its access rights; there is no MCP-specific permission to keep in step with them.
The platform also holds every call here to the seat rule a login is held to — a service
account's key is refused, and so is a person beyond the licensed seats (`enforce_assistant_seat`
in the engine) — so an assistant is always a seated person, never a shared key.
"""
import base64
import copy
import json
import time

import asyncpg.exceptions

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from fullfinity.engine.base import *
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.exceptions import FullfinityError
from fullfinity.engine.Q import QParseError
from fullfinity.engine.middleware import describe_constraint_violation

from ..routes.oauth import _base_url
from ..services.session import is_enabled, may_connect
from ..services import catalog

# Protocol revisions this server can speak, newest first. A client names the one it wants at
# `initialize`; an unknown one is answered with our newest rather than refused, which is what
# the spec asks for and what keeps an older client working against a newer server.
#
# These are the `initialize`-based ("legacy") revisions. 2026-07-28 dropped the handshake and
# the session for per-request metadata; a client that speaks both tries the new shape first
# and falls back to `initialize` when the server answers 400 with no modern error in the body —
# which is exactly what `_transport_refusal` sends for a version not listed here.
_SUPPORTED = ("2025-11-25", "2025-06-18", "2025-03-26")

# JSON-RPC's own codes. A tool that refuses is NOT one of these — see `_call_tool`.
_PARSE_ERROR = -32700
_INVALID_REQUEST = -32600
_METHOD_NOT_FOUND = -32601
_INVALID_PARAMS = -32602
_INTERNAL_ERROR = -32603

_SERVER_INFO = {"name": "fullfinity", "title": "Fullfinity", "version": "1.0"}


def _result(request_id, payload):
    return {"jsonrpc": "2.0", "id": request_id, "result": payload}


def _error(request_id, code, message, data=None):
    body = {"code": code, "message": message}
    if data is not None:
        body["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": body}


def _current_key_id():
    """The API key this request presented, if it was a key rather than a session.

    Stamped during authentication, where the key record was already in hand. Read rather
    than re-resolved so the log names the credential the door actually accepted, and so a
    person driving an assistant from their own signed-in session records no key at all —
    which is the truth about that call.
    """
    from fullfinity.engine.middleware import get_request_ctx

    return get_request_ctx("api_key_id")


async def _is_wizard(model_name: str) -> bool:
    """Whether a model is a wizard — an in-memory form with no stored records.

    Answering a wizard is pressing its button, which the execute endpoint runs as the user
    with no model-level check on the wizard itself: it has no rows to grant access to, and
    every write its method makes is checked as that user. Asked "may this account update
    GlobalDiscountWizard?", the per-model probe said no for every non-admin — so every
    `needs_input` the server handed out was a question no ordinary account could answer.

    Read from the model registry, which records it; elevated because the registry is
    metadata, not the caller's data.
    """
    with elevate():
        entry = await get_model("ModelRegistry").filter(name=model_name).first()
    return bool(entry and entry.is_transient)


def _current_client_id():
    """The MCP client a person's token was issued to, when OAuth was the credential."""
    from fullfinity.engine.middleware import get_request_ctx

    return get_request_ctx("mcp_client_id")


def _text_content(payload) -> list:
    """A tool result, as content blocks.

    JSON as text: every client renders it, and a model reads it as well as it reads any
    other serialization. Structured output rides alongside for the clients that use it.
    """
    return [{"type": "text", "text": json.dumps(payload, default=str, indent=2)}]


def _document_content(payload: dict) -> list:
    """A rendered document, as a block the client can save or show."""
    return [{
        "type": "resource",
        "resource": {
            "uri": f"fullfinity://document/{payload['filename']}",
            "name": payload["filename"],
            "mimeType": payload["mime_type"],
            "blob": base64.b64encode(payload["content"]).decode("ascii"),
        },
    }]


async def _call_tool(name: str, arguments: dict) -> dict:
    """Run one tool and answer in the protocol's shape.

    A refusal is returned as a RESULT with `isError`, not as a JSON-RPC error. The
    distinction is the whole point: a wrong field name or a record the account may not see
    is something the assistant can correct on its next turn, and a transport-level error
    ends the exchange instead of teaching it. JSON-RPC errors are reserved for the request
    being malformed.
    """
    arguments = arguments or {}
    started = time.monotonic()
    model_name = arguments.get("model")
    record_id = arguments.get("record_id")
    # The audit entry records the request as the assistant SENT it, so it is taken before
    # anything acts on it. The handlers pass values on to the ORM, which fills nested line
    # dicts in place — an order's `lines` came back holding live records, the entry could
    # not be serialised, and the one call an auditor most wants (the order with its lines)
    # was the one missing from the log.
    sent = copy.deepcopy(arguments)

    async def log(outcome, detail=None, touched_id=None):
        touched = touched_id if touched_id is not None else record_id
        await get_model("McpActivity").record(
            tool=name, arguments=sent, outcome=outcome,
            model_name=model_name if isinstance(model_name, str) else None,
            record_id=touched if isinstance(touched, int) else None,
            detail=detail, api_key_id=_current_key_id(), client_id=_current_client_id(),
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    async def refuse(text, detail=None):
        """Every refusal is recorded, including the ones decided before the handler runs.

        An attempt that was turned away is the single most interesting line in an audit log —
        it is where "the assistant tried to do something it shouldn't" is visible — so the
        refusals below must not be the ones that leave no trace.
        """
        await log("Refused", detail or text)
        return {"content": [{"type": "text", "text": text}], "isError": True}

    async def failed(e):
        """A genuine system failure: logged with its traceback, answered without one."""
        logger.exception("MCP tool %s failed", name)
        await log("Failed", f"{type(e).__name__}: {e}")
        return {"content": [{"type": "text", "text": (
            f"{name} could not be completed. Try a different approach."
        )}], "isError": True}

    handler = catalog.handler(name)
    if handler is None:
        return await refuse(f"No such tool: {name}")

    # A tool this connection was never offered is not a tool it may call, whatever it asks
    # for. The catalogue is a boundary, not a suggestion.
    offered = {tool["name"] for tool in await catalog.available()}
    if name not in offered:
        return await refuse(
            "This connection's account is not allowed to do that. It may read, but it has "
            "not been granted the right to make this change."
        )

    # The arguments against the schema this tool advertises, before anything acts on them —
    # so a malformed call is told what to fix rather than failing inside the handler.
    problem = catalog.argument_problem(name, arguments)
    if problem:
        return await refuse(f"{problem} Check the tool's inputSchema.")

    # And the precise question, for the model actually named. Passing the catalogue means
    # this connection can write SOMETHING — every internal account can post a message — not
    # that it may write this. Asked here so the answer is a sentence the assistant can act
    # on, rather than a permission error surfacing from somewhere inside a create.
    required = catalog.needs(name)
    if required and isinstance(model_name, str):
        try:
            model_class = get_model(model_name)
        except (ORMError, ConfigurationError):
            model_class = None
        if (
            model_class is not None
            and not (name == "run_action" and await _is_wizard(model_name))
            and not model_class.probe_access(required)
        ):
            return await refuse(
                f"This account may not {required} {model_name} records. Call describe_model "
                f"and read `you_may` before writing — it reports this per record type."
            )

    try:
        # One savepoint per call: the call lands whole or leaves nothing. Without it, a tool
        # refused halfway (a button that wrote, then raised) answered with a 200 result whose
        # partial writes the request then COMMITTED; and a database error poisoned the
        # transaction, so the activity entry for that very call — the one an auditor wants —
        # failed to write and was silently dropped. The savepoint also flushes inside the
        # call, so a constraint failure is reported as this call's outcome rather than
        # surfacing at commit, after a success was already composed.
        async with savepoint():
            payload = await handler(**arguments)
    except asyncpg.exceptions.IntegrityConstraintViolationError as e:
        # The same sentence the data API answers with ("“Pricelist” is required."), from
        # the same translation — a refusal the assistant can act on, not a system failure.
        _, message = describe_constraint_violation(e)
        return await refuse(message, detail=str(e))
    except FullfinityError as e:
        # The account was told no, or the assistant asked for something that does not exist.
        return await refuse(str(e))
    except HTTPException as e:
        if e.status_code >= 500:
            return await failed(e)
        # The data API the tools share speaks HTTP: a 4xx is its refusal (a method that is
        # not a button, a record the account may not reach), written for the person who
        # made the request. Not a FullfinityError, so it fell to the handler below and was
        # reported as a system failure — "could not be completed", which teaches nothing.
        return await refuse(str(e.detail), detail=f"{e.status_code}: {e.detail}")
    except QParseError as e:
        # A filter naming a field or lookup that does not exist. The parser's message names
        # the field and the model, which is exactly what the assistant needs to correct the
        # call — so it is a refusal, not the system failure it fell through to before (a
        # ValueError, not a FullfinityError).
        return await refuse(str(e))
    except TypeError as e:
        # A wrong argument name reaches the handler as a signature mismatch. That is the
        # assistant's mistake and it can fix it, so it is answered rather than raised.
        return await refuse(
            f"That call did not fit {name}: {e}. Check the tool's inputSchema.",
            detail=str(e),
        )
    except Exception as e:
        return await failed(e)

    # A create names its record only in the answer — without this the log could say that
    # a record was created but never which one.
    created = payload.get("created") if isinstance(payload, dict) else None
    await log("Succeeded", touched_id=created.get("id") if isinstance(created, dict) else None)

    if name == "render_report":
        return {"content": _document_content(payload), "isError": False}
    content = _text_content(payload)
    result = {"content": content, "isError": False}
    # The spec types `structuredContent` as a JSON OBJECT, and a strict client (the official
    # SDKs validate it) rejects the whole result when it is anything else — `list_models`
    # answers with a list, which failed every such client. It is optional when no
    # `outputSchema` is declared and the text block carries the same JSON, so a non-object
    # payload goes without it rather than being wrapped into a shape the text disagrees with.
    #
    # Parsed back FROM the text rather than handed the payload: the payload holds Python
    # values (a record's `date`), which the text's encoder renders and the response's does
    # not — so a create returning any date failed the whole response AFTER the record was
    # written, and an assistant retried a write that had succeeded. One encoding, two views.
    if isinstance(payload, dict):
        result["structuredContent"] = json.loads(content[0]["text"])
    return result


async def _handle(message: dict) -> dict | None:
    """One JSON-RPC message. Returns None for a notification, which gets no reply."""
    if message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return _error(message.get("id"), _INVALID_REQUEST, "Not a JSON-RPC 2.0 request.")

    method = message["method"]
    request_id = message.get("id")
    params = message.get("params") or {}
    is_notification = "id" not in message

    if method == "initialize":
        asked = params.get("protocolVersion")
        return _result(request_id, {
            "protocolVersion": asked if asked in _SUPPORTED else _SUPPORTED[0],
            # Only what is actually served. Declaring resources or prompts here would have
            # clients list them and find nothing.
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": _SERVER_INFO,
            "instructions": (
                "This is a Fullfinity workspace — a business system holding whichever apps "
                "this company has installed. Call whoami first: everything you read is "
                "scoped to one account's access and one company, and no result says so. "
                "Then list_models to see what exists, describe_model before filtering or "
                "writing, and aggregate_records rather than counting rows yourself."
            ),
        })

    if is_notification:
        # `notifications/initialized` and friends. Acknowledged by saying nothing, which is
        # what a notification means.
        return None

    if method == "ping":
        return _result(request_id, {})

    if method == "tools/list":
        return _result(request_id, {"tools": await catalog.available()})

    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str):
            return _error(request_id, _INVALID_PARAMS, "A tool call needs a name.")
        return _result(request_id, await _call_tool(name, params.get("arguments") or {}))

    return _error(request_id, _METHOD_NOT_FOUND, f"This server does not implement {method}.")


async def _challenge_if_anonymous(request: Request):
    """A 401 that TEACHES, or None when the caller is authenticated.

    The specification requires the MCP server to answer an unauthenticated request with
    `WWW-Authenticate` naming its protected-resource metadata — that header is how a client
    discovers there is an authorization server at all, and where. Without it a connector can
    only report "unauthorized" and stop.

    An API key and an OAuth access token are both accepted; which one arrived is settled by
    the platform's authenticator, not here.
    """
    from fullfinity.engine.middleware import _get_user_group_identifiers

    env = env_ctx.get()
    user = env.user
    user_id = user.id if user else None
    groups = _get_user_group_identifiers(user_id) if user_id else None
    if not _is_anonymous(user_id, groups):
        return None

    base = await _base_url(request)
    return JSONResponse(
        status_code=401,
        content={
            "error": "unauthorized",
            "error_description": (
                "This workspace requires authorization. Connect through the authorization "
                "server named in the WWW-Authenticate header."
            ),
        },
        headers={
            "WWW-Authenticate": (
                'Bearer realm="fullfinity", '
                f'resource_metadata="{base}/.well-known/oauth-protected-resource"'
            ),
        },
    )


def _transport_refusal(headers):
    """The transport's own checks, answered before anything else. None when the request may go on.

    **Origin.** The specification requires every incoming connection's `Origin` to be
    validated — it is how a page in someone's browser is stopped from driving the endpoint
    with whatever credential that browser carries (DNS rebinding being the textbook case). The
    platform's own cookie check covers a session cookie; this covers every request, whatever
    authenticated it. One answer for "is this page foreign": the same test the platform uses.
    A request with no Origin is not a browser's, which is every assistant connector there is.

    **MCP-Protocol-Version.** A version this server does not speak is refused with 400, as the
    revisions it implements require — not served as though it were one it does. A request
    without the header is a client older than the header and is served as 2025-03-26. The body
    of the refusal is deliberately a plain JSON-RPC error, not the newer revisions' "unsupported
    protocol version" error: that is what tells a client speaking both that this server wants
    the `initialize` handshake, so it falls back instead of retrying in a shape we cannot read.
    """
    from fullfinity.engine.middleware import foreign_origin

    if foreign_origin(headers):
        return JSONResponse(
            status_code=403,
            content=_error(None, _INVALID_REQUEST, "Requests from that origin are not accepted."),
        )

    version = headers.get("mcp-protocol-version")
    if version is not None and version not in _SUPPORTED:
        return JSONResponse(
            status_code=400,
            content=_error(
                None, _INVALID_REQUEST,
                f"Unsupported MCP-Protocol-Version {version!r}. This server speaks "
                f"{', '.join(_SUPPORTED)} and starts each session with initialize.",
            ),
        )
    return None


def _is_anonymous(user_id, group_identifiers) -> bool:
    """Whether this request arrived without a credential the platform accepted.

    A POSITIVE test — "is this the public visitor?" — rather than the negative one it replaced
    ("is this neither internal nor portal?"). The difference only shows when the group lookup
    answers with nothing, and there the negative form refuses a real user who simply had no
    groups resolved, which reads as the server being broken.

    Failing open here is deliberate and safe: this decision does not authorise anything. It
    chooses between "answer with a challenge" and "carry on to the tools", and the tools apply
    the account's own access rights to every call regardless. The cost of guessing wrong in
    this direction is one unnecessary trip through a permission error; in the other direction
    it is a working connection told, with no explanation, that it is unauthorized.
    """
    from fullfinity.engine.middleware import GROUP_PUBLIC

    if not user_id:
        return True
    return GROUP_PUBLIC in (group_identifiers or ())


class McpController(Controller):
    _name = "mcp"

    @route("/mcp", methods=["POST"], auth="public")
    async def endpoint(self, request: Request):
        refused = _transport_refusal(request.headers)
        if refused is not None:
            return refused

        # `public` at the door so an UNAUTHENTICATED call can be answered with the challenge
        # below rather than a bare 401 — that header is the first step of the discovery chain
        # a client walks to find the authorization server, and a route that refuses before
        # reaching here can never emit it. Authentication is not skipped: the request is
        # rejected immediately unless it carried a credential the platform accepted.
        unauthorized = await _challenge_if_anonymous(request)
        if unauthorized is not None:
            return unauthorized

        if not await is_enabled():
            return JSONResponse(
                status_code=403,
                content={"detail": (
                    "This workspace is not open to assistants. An administrator can switch "
                    "it on under Integrations → MCP Server."
                )},
            )

        # Staff only — see `may_connect`. The consent screen already refuses to mint a token
        # for anyone else; this catches a token whose owner has since lost staff access.
        from fullfinity.engine.middleware import _get_user_group_identifiers

        if not may_connect(_get_user_group_identifiers(env_ctx.get().user.id)):
            return JSONResponse(
                status_code=403,
                content={"detail": t("Only staff accounts can connect an assistant to this workspace.")},
            )

        try:
            body = await request.json()
        except Exception:
            return JSONResponse(_error(None, _PARSE_ERROR, "Body is not valid JSON."))

        # A batch is a list. Notifications inside one contribute no reply, and a batch of
        # nothing but notifications is answered with no body at all.
        if isinstance(body, list):
            if not body:
                return JSONResponse(_error(None, _INVALID_REQUEST, "Empty batch."))
            replies = [reply for reply in [await _handle(m) for m in body] if reply is not None]
            return JSONResponse(replies) if replies else JSONResponse(None, status_code=202)

        if not isinstance(body, dict):
            return JSONResponse(_error(None, _INVALID_REQUEST, "Not a JSON-RPC message."))

        reply = await _handle(body)
        return JSONResponse(None, status_code=202) if reply is None else JSONResponse(reply)

    @route("/mcp", methods=["GET"], auth="public")
    async def stream(self, request: Request):
        """Declined, deliberately — see the module docstring."""
        refused = _transport_refusal(request.headers)
        if refused is not None:
            return refused
        return JSONResponse(
            status_code=405,
            content={"detail": "This server sends no unsolicited messages. Use POST."},
        )
