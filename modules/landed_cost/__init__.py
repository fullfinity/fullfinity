# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def post_install():
    """Make the app look alive on a demo database: apply a freight landed cost to
    an existing receipt so the Landed Costs list isn't empty on first open.
    """
    from fullfinity.engine.middleware import get_param

    try:
        demo_enabled = await get_param("demo")
    except Exception:
        return
    if demo_enabled != "true":
        return

    await _create_demo_landed_cost()


async def _create_demo_landed_cost():
    LandedCost = get_model("LandedCost")
    # Idempotent — only seed once.
    if await LandedCost.filter().exists():
        return

    CostLayer = get_model("CostLayer")
    Product = get_model("Product")

    receipt_layer = (
        await CostLayer.filter(move_type="Receipt")
        .prefetch_related("transfer", "transfer__company")
        .first()
    )
    if not receipt_layer or not receipt_layer.transfer:
        return
    transfer = receipt_layer.transfer

    freight = await Product.filter(default_code="LC-FREIGHT").first()
    if not freight:
        return

    with elevate():
        landed_cost = await LandedCost.create(company=transfer.company, applies_to="Receipts")
        await landed_cost.update(transfers=[["link", transfer.id]])
        await get_model("LandedCostLine").create(
            landed_cost=landed_cost.id,
            product=freight.id,
            description="Freight",
            amount=150.0,
            split_method="By Value",
        )
        try:
            await landed_cost.action_validate()
        except Exception:
            # If the demo company hasn't configured valuation accounts (perpetual
            # inventory off by default), leaving it in Draft is fine for the demo.
            pass

        # The import duty on another receipt has been entered but not applied yet — a
        # landed cost waiting for its customs invoice to be checked.
        other = (
            await CostLayer.filter(move_type="Receipt", transfer__neq=transfer.id)
            .prefetch_related("transfer", "transfer__company")
            .first()
        )
        duty = await Product.filter(default_code="LC-DUTY").first()
        if other and other.transfer and duty:
            pending = await LandedCost.create(company=other.transfer.company, applies_to="Receipts")
            await pending.update(transfers=[["link", other.transfer.id]])
            await get_model("LandedCostLine").create(
                landed_cost=pending.id,
                product=duty.id,
                description="Import Duty",
                amount=320.0,
                split_method="By Value",
            )
