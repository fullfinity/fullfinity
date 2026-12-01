# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def post_install():
    await _scrap_demo_equipment()


async def _scrap_demo_equipment():
    """Scrap the demo's worn-out compressor through its request's Scrap action — the only
    thing that retires equipment — so the demo carries one asset in the Scrapped state."""
    from fullfinity.engine.middleware import get_param

    try:
        if await get_param("demo") != "true":
            return
    except Exception:
        return
    request = await get_model("MaintenanceRequest").filter(identifier="demo_request_compressor_motor").first()
    if request:
        await request.fetch_related("stage")
        if not (request.stage and request.stage.is_scrap):
            await request.action_scrap()
