# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


async def post_install():
    await _apply_demo_change()


async def _apply_demo_change():
    """Apply one demo change order, so the demo shows a bill that has history.

    Every other demo change is left pending for the user to apply. Applying is what
    supersedes a revision and cuts the next one, and only `action_apply` does that —
    a revision declared Superseded in YAML would have no successor and no ECO behind it.
    """
    from fullfinity.engine.middleware import get_param

    try:
        if await get_param("demo") != "true":
            return
    except Exception:
        return
    eco = await get_model("EngineeringChangeOrder").filter(identifier="demo_plm_eco_riser_hardware").first()
    if eco and eco.state == "Approved":
        await eco.action_apply()
