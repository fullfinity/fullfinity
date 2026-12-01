# SPDX-License-Identifier: Apache-2.0
"""Shared fixtures: a lot-tracked production, made the way a user makes one."""

from fullfinity.engine.base import get_model


async def lot_tracked_production(test, *, suffix, finished_tracking="Lot"):
    """A company with a lot-tracked component (lot CMP-<suffix> in stock) and a tracked
    finished product built from it, 2 per unit. Returns a dict of the records."""
    Currency = get_model("Currency")
    Product = get_model("Product")
    ProductVariant = get_model("ProductVariant")

    currency = await Currency.filter(name="USD").first()
    company = await get_model("Company").create(name=f"Genealogy Co {suffix}", currency=currency)
    warehouse = await get_model("Warehouse").create(
        name=f"Genealogy WH {suffix}", code=f"G{suffix}", company=company
    )
    await warehouse.fetch_related("location_stock")

    comp = await Product.create(
        name=f"Genealogy Component {suffix}", track_inventory=True, tracking="Lot", company=company
    )
    finished = await Product.create(
        name=f"Genealogy Finished {suffix}", track_inventory=True, tracking=finished_tracking,
        company=company,
    )
    comp_v = await ProductVariant.filter(product=comp.id).first()
    finished_v = await ProductVariant.filter(product=finished.id).first()
    bom = await get_model("Bom").create(product=finished.id, quantity=1.0)
    await get_model("BomLine").create(bom=bom.id, component_variant=comp_v.id, quantity=2.0)

    comp_lot = await get_model("Lot").create(name=f"CMP-{suffix}", product=comp.id, lot_type="Lot")
    await get_model("StockLevel").update_quantity(
        product_variant=comp_v, location=warehouse.location_stock, quantity_change=50, lot=comp_lot
    )
    return {
        "company": company, "currency": currency, "warehouse": warehouse, "comp": comp,
        "comp_v": comp_v, "finished": finished, "finished_v": finished_v, "bom": bom,
        "comp_lot": comp_lot,
    }


async def produce(fx, quantity, **wizard_vals):
    """Confirm an order for `quantity` and produce all of it through the Produce panel."""
    MO = get_model("ManufacturingOrder")
    mo = await MO.create(
        product_variant=fx["finished_v"].id, bom=fx["bom"].id, quantity=quantity,
        warehouse=fx["warehouse"].id, currency=fx["currency"].id,
    )
    await mo.action_confirm()
    mo = await MO.filter(id=mo.id).get()
    wizard = await get_model("ProduceWizard").new(
        {"manufacturing_order": mo.id, "quantity": quantity, **wizard_vals}
    )
    await wizard.action_produce()
    return await MO.filter(id=mo.id).get()
