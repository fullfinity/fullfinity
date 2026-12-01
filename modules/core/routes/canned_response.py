# SPDX-License-Identifier: Apache-2.0
from fastapi import Request
from pydantic import BaseModel, ConfigDict
from fullfinity.engine.base import *


class CannedResponseQuery(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    # The record being composed against, so `{{ }}` placeholders resolve. Both optional — a
    # composer with no record (or a brand-new one) still gets the raw bodies.
    model_name: str | None = None
    instance_id: int | None = None
    term: str | None = None


class CannedResponseController(Controller):
    _name = "canned_response"

    @route("/api/canned-responses", methods=["POST"], auth="internal")
    async def list_canned_responses(self, request: Request, payload: CannedResponseQuery):
        """The insert menu's source: the responses this user may use, already rendered against
        the record they're writing on."""
        return {
            "items": await get_model("CannedResponse").composer_options(
                class_name=payload.model_name,
                instance_id=payload.instance_id,
                term=payload.term,
            )
        }
