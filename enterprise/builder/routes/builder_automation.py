# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Builder — automation authoring API.

Backs the visual automation editor. The base rule engine (AutomationRule + the dispatch seam)
lives in the always-present `core` module; Builder layers the no-code editing experience on
top. This endpoint surfaces the instance methods a target model exposes to a "Call Method"
action, computed by the same reflection the save-time validator uses — so the picker and the
validator can never disagree.
"""

from fastapi import Request

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.automation_registry import automation_methods

from ._authorization import assert_builder_admin


class BuilderAutomationController(Controller):
    _name = "builder_automation"

    @route("/api/builder/automation/methods", methods=["GET"], auth="internal")
    async def list_methods(self, request: Request):
        """Return the callable instance methods of a model for the Call Method picker:
        [{name, label, doc}]. `model` query param is the model's class name."""
        assert_builder_admin()
        model = request.query_params.get("model")
        if not model:
            return {"methods": []}
        surfaced = automation_methods(model)
        return {
            "methods": [
                {"name": name, "label": info["label"], "doc": info["doc"]}
                for name, info in sorted(surfaced.items())
            ]
        }
