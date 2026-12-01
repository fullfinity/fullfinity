# SPDX-License-Identifier: Apache-2.0
"""One request for everything a record Form opens with.

A Form used to open with FIVE requests — the record, its attachments, its followers, its
pending activities and its chatter page — four of which describe the collaboration panel
the user has not looked at yet. Each one is a full round trip, so the cost of opening a
record was set by the network, not by the server: measured against a demo deployment, the
five handlers together did ~70ms of work inside a ~1.4s wall clock.

This endpoint returns the same five payloads in one response. It composes them from the
very functions the individual endpoints call, so there is one implementation of each and
no second contract to keep in step:

    record      -> engine.api.api.build_record_payload      (POST /api/fetch/<model>/<id>)
    files       -> routes.attachment.record_files           (GET  /api/files/<model>/<id>)
    followers   -> routes.message.record_followers_payload  (POST /api/document_followers)
    activities  -> routes.activity_stream.record_activities_payload
    messages    -> routes.activity_stream.record_messages_payload

**The five endpoints above are unchanged and remain supported.** This is an addition, not
a replacement — an integration that already calls them keeps working, and a caller that
wants one slice should keep asking the endpoint that serves it. The bundle earns its place
only when you want several at once for the same record.

The parts are built SEQUENTIALLY, not gathered. They share the request's transaction, and
a transaction is one connection: issuing them concurrently would multiplex queries onto a
connection that does not support it. Sequential is also enough — the point is to remove
four round trips, not four queries.
"""
from typing import Any, Dict, List, Optional

from fastapi import Request
from pydantic import BaseModel

from fullfinity.engine.base import *
from fullfinity.engine.exceptions import FullfinityError
from fullfinity.modules.core.routes.activity_stream import (
    record_activities_payload,
    record_messages_payload,
)
from fullfinity.modules.core.routes.attachment import record_files
from fullfinity.modules.core.routes.message import record_followers_payload

# Every slice this endpoint knows how to build. A caller names the ones it wants; an
# unknown name is rejected rather than ignored, so a typo surfaces as an error instead of
# a silently missing panel.
_PARTS = ("record", "files", "followers", "activities", "messages")


class FormBundlePayload(BaseModel):
    # Which slices to build. Omitted means all of them.
    parts: Optional[List[str]] = None
    # Field list for the `record` slice — exactly what POST /api/fetch takes.
    fields: Optional[List[str]] = None
    # Field list for the `activities` slice. Omitted falls back to the server's own set;
    # a caller that names fields gets exactly the rows its own query would have returned.
    activities_fields: Optional[List[str]] = None
    # First page of the chatter thread; the panel paginates from the messages endpoint.
    messages_limit: Optional[int] = 20


class FormBundleController(Controller):
    _name = "form_bundle"

    @route("/api/form-bundle/{model}/{record_id}", methods=["POST"], auth="internal")
    async def form_bundle(
        self, request: Request, model: str, record_id: int, payload: FormBundlePayload
    ):
        """Everything one record's Form opens with, in a single response.

        Returns `{record, files, followers, activities, messages}`, carrying only the keys
        named in `parts`. Each value is byte-for-byte what that slice's own endpoint
        returns, so a client can move onto this endpoint without reshaping what it already
        parses.

        `record` is the point of the call: if it fails — no such record, no access — the
        whole request fails, exactly as `/api/fetch` would. The four panel slices are
        isolated: one that raises leaves its key `null` and names itself under `errors`,
        because a followers query the user has no rights for should not blank the record
        they are entitled to read. `errors` is absent when everything succeeded.
        """
        requested = payload.parts or list(_PARTS)
        unknown = [p for p in requested if p not in _PARTS]
        if unknown:
            raise ValidationError(
                t("Unknown bundle part: {parts}. Valid parts are: {valid}.").format(
                    parts=summarize_list(unknown), valid=", ".join(_PARTS)
                )
            )

        result: Dict[str, Any] = {}
        errors: Dict[str, str] = {}

        # The record first and unguarded — the rest of the payload describes it, so there
        # is nothing worth returning if it cannot be read.
        if "record" in requested:
            from fullfinity.engine.api.api import build_record_payload

            result["record"] = await build_record_payload(model, record_id, payload.fields)

        panels = (
            ("files", lambda: record_files(model, record_id)),
            ("followers", lambda: record_followers_payload(model, record_id)),
            (
                "activities",
                lambda: record_activities_payload(
                    model, record_id, fields=payload.activities_fields
                ),
            ),
            (
                "messages",
                lambda: record_messages_payload(
                    model, record_id, page=1, limit=payload.messages_limit
                ),
            ),
        )
        for name, build in panels:
            if name not in requested:
                continue
            try:
                result[name] = await build()
            except FullfinityError as e:
                # A panel the caller may not read, or a model without that facet. Report
                # it and keep the rest — the alternative is one unreadable panel taking
                # the whole form down with it.
                result[name] = None
                errors[name] = str(e)

        if errors:
            result["errors"] = errors
        return result
