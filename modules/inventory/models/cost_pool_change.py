# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class CostPoolChange(Model):
    """One change to an open cost layer's remaining quantity or value, and the move that
    made it.

    A layer's remaining quantity and value are the one mutable part of the cost ledger: an
    issue draws them down, a landed cost adds to them. On their own they say only where the
    pool stands NOW. Recording each change with its cause is what lets a movement be dated
    behind movements already recorded: the engine undoes exactly what each later move did to
    the pool, then values them again in the order the goods really moved
    (`CostLayer._recost_from`).

    Written only by `CostLayer.write_remaining` — the single door to a layer's remaining
    figures — so no change can bypass it. A change no move made (a landed cost folded in, a
    vendor bill's price difference) belongs to no move and is carried onto whatever layer
    replaces the one it was folded into.
    """

    _verbose_name = "Cost Pool Change"
    _name_field = "product_variant"
    _order_by = ["id DESC"]

    layer = ManyToOne(
        "CostLayer",
        related_name="pool_changes",
        required=True,
        description="Cost Layer",
        on_delete="RESTRICT",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="cost_pool_changes",
        description="Product",
        on_delete="RESTRICT",
        related_field="layer__product_variant",
    )
    transfer_move = ManyToOne(
        "TransferMove",
        related_name="pool_changes",
        description="Transfer Move",
        on_delete="SET NULL",
        hint="The move that made this change. Blank for a value added to the goods "
        "outside a move — a landed cost, a vendor bill's price difference.",
    )
    adjustment = ManyToOne(
        "CostLayer",
        related_name="adjustment_changes",
        description="Value Adjustment",
        on_delete="SET NULL",
        hint="The value-only layer of the landed cost or bill price difference that made "
        "this change, when one did.",
    )
    quantity = Float(
        default=0.0,
        precision="uom__rounding",
        description="Quantity Change",
        suffix_field="uom",
    )
    uom = ManyToOne(
        "UoM",
        related_name="cost_pool_changes",
        description="Unit of Measure",
        on_delete="RESTRICT",
        related_field="layer__uom",
    )
    value = Monetary(default=0.0, description="Value Change", currency_field="currency")
    currency = ManyToOne(
        "Currency",
        related_name="cost_pool_changes",
        description="Currency",
        on_delete="RESTRICT",
        related_field="layer__currency",
    )
    company = ManyToOne(
        "Company",
        related_name="cost_pool_changes",
        description="Company",
        on_delete="SET NULL",
        related_field="layer__company",
    )

    async def update(cls, records, **vals):
        raise UserError("Cost pool changes cannot be modified. They record what happened to the pool.")
