# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def post_install():
    await _cancel_demo_contract()


async def _cancel_demo_contract():
    """Cancel one demo contract through its Cancel action, so the demo shows a contract
    ended early beside the running and lapsed ones."""
    from fullfinity.engine.middleware import get_param

    try:
        if await get_param("demo") != "true":
            return
    except Exception:
        return
    contract = await get_model("VehicleContract").filter(identifier="demo_contract_truck_tracker").first()
    if contract and contract.state != "Cancelled":
        await contract.action_cancel()
