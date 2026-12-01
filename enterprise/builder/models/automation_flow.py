# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Builder — the visual automation editor (enterprise).

The base `AutomationRule` engine and its authoring FORMS ship free in `core`. Builder layers the
visual **flow canvas** on top by adding the data-method contract the reusable FlowCanvas React
component drives, plus `action_open_flow` to launch it.

The methods are here because the contract is a MODEL contract — the client calls
`flow_data`/`add_step`/… on `AutomationRule`, so they have to exist on it. The work behind them is
in `engine.builder.automation`: an editor for automation rules speaks only of triggers, action
trees and the model registry, and knows nothing about what any rule automates, so it belongs
beside the rules rather than inside an app. What this file contributes is the surface, and this
module's identity as the thing that is licensed.

No licence check appears here, and none should. These methods extend a FREE model, so the ORM's
data gate never fired for them, and they used to assert the licence one by one — nine deletable
lines in source that ships readable, standing between an unlicensed install and the whole visual
builder. An install past its grace now refuses the licensee's staff before a handler runs.
"""

from fullfinity.engine.base import *
from fullfinity.engine.builder import automation


class AutomationRuleFlow(Model):
    __inherit__ = "AutomationRule"

    async def action_open_flow(self):
        """Open the full-screen visual flow editor for this automation."""
        return {"type": "url", "url": f"/app/builder/automation-flow/{self.id}", "target": "self"}

    @Model.client_callable
    async def flow_list(cls):
        """Automations for the Builder's Automation section."""
        return await automation.flow_list(cls)

    @Model.client_callable
    async def create_automation(cls, name=None, model_name=None, trigger="On Creation"):
        """Create an automation from the Builder 'New automation' dialog."""
        return await automation.create_automation(cls, name=name, model_name=model_name, trigger=trigger)

    @Model.client_callable
    async def flow_data(cls, automation_id=None):
        """Render-ready shape for the flow canvas."""
        return await automation.flow_data(cls, automation_id=automation_id)

    async def add_step(cls, automation_id=None, parent_id=None, kind="Update Record"):
        """Add an action node — a root when it has no parent, else a child branch under it."""
        return await automation.add_step(cls, automation_id=automation_id, parent_id=parent_id, kind=kind)

    async def update_step(cls, step_id=None, vals=None):
        return await automation.update_step(cls, step_id=step_id, vals=vals)

    async def delete_step(cls, step_id=None):
        """Delete an action and its whole subtree."""
        return await automation.delete_step(cls, step_id=step_id)

    async def set_settings(cls, automation_id=None, vals=None):
        """Update rule-level settings from the canvas settings panel."""
        return await automation.set_settings(cls, automation_id=automation_id, vals=vals)

    @Model.client_callable
    async def save_flow(cls, automation_id=None, settings=None, nodes=None):
        """Persist the WHOLE flow in one shot — the explicit-Save path."""
        return await automation.save_flow(cls, automation_id=automation_id, settings=settings, nodes=nodes)
