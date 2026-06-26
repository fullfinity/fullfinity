from fullfinity.engine.base import *
from fullfinity.engine.logging import logger
from datetime import date


class LandedCost(Model):
    """Distribute additional costs (freight, duty, insurance, …) over the products
    received on a transfer, increasing their inventory valuation.

    Validating the document allocates the total across the transfer's incoming
    valuation layers — by value or by quantity — and posts a value-only
    `Adjustment` CostLayer per product (quantity 0, value = its share). Because the
    cost ledger is immutable, the original receipt layers are never modified; the
    adjustment raises the running average cost / total on-hand value instead.
    """

    _verbose_name = "Landed Cost"
    _name_field = "name"

    name = Char(max_length=50, required=True, default="Draft", clone=False, description="Reference")
    date = Date(default=lambda self: date.today(), required=True, description="Date")
    transfer = ManyToOne(
        "Transfer",
        related_name="landed_costs",
        required=True,
        on_delete="CASCADE",
        description="Receipt",
        hint="The incoming transfer whose received goods these costs are added to.",
    )
    split_method = Selection(
        choices=["By Value", "By Quantity"],
        default="By Value",
        description="Split Method",
    )
    state = Selection(choices=["Draft", "Done"], default="Draft", clone=False, description="Status")
    company = ManyToOne(
        "Company",
        related_name="landed_costs",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )
    currency = ManyToOne("Currency", related_name="landed_costs", on_delete="RESTRICT")
    cost_lines = OneToMany("LandedCostLine", related_name="landed_cost", description="Cost Lines")
    amount_total = Monetary(
        default=0.0,
        currency_field="currency",
        store=True,
        calculate="compute_amount_total",
        description="Total",
    )

    @Model.calculate("cost_lines", "cost_lines__amount")
    async def compute_amount_total(self):
        await self.fetch_related("cost_lines")
        self.amount_total = round(sum(l.amount or 0 for l in (self.cost_lines or [])), 2)

    async def create(cls, records):
        Sequence = get_model("Sequence")
        for record in records:
            if not record.get("name") or record.get("name") == "Draft":
                rdate = record.get("date") or date.today()
                if isinstance(rdate, str):
                    rdate = date.fromisoformat(rdate)
                record["name"] = await Sequence.get_next("landed_cost_sequence", rdate)
        return await super().create(records)

    async def action_validate(self):
        if self.state != "Draft":
            raise UserError("Only draft landed costs can be validated.")

        await self.fetch_related("cost_lines", "transfer", "company", "currency")
        total = round(sum(l.amount or 0 for l in (self.cost_lines or [])), 2)
        if total <= 0:
            raise UserError("Add at least one cost line with a positive amount.")

        CostLayer = get_model("CostLayer")
        receipt_layers = (
            await CostLayer.filter(
                transfer=self.transfer,
                move_type="Receipt",
            )
            .prefetch_related("product_variant", "location", "uom")
            .all()
        )
        if not receipt_layers:
            raise UserError("The selected transfer has no incoming valuation layers to apply costs to.")

        # Weight each receipt layer by value or quantity per the split method.
        weighted = []
        total_weight = 0.0
        for layer in receipt_layers:
            weight = (layer.quantity or 0.0) if self.split_method == "By Quantity" else (layer.total_cost or 0.0)
            weighted.append((layer, weight))
            total_weight += weight

        if total_weight <= 0:
            raise UserError("Cannot distribute landed cost: the receipt has no value/quantity to split on.")

        allocated = 0.0
        with elevate():
            for idx, (layer, weight) in enumerate(weighted):
                if idx == len(weighted) - 1:
                    share = round(total - allocated, 2)  # last layer absorbs rounding drift
                else:
                    share = round(total * (weight / total_weight), 2)
                    allocated += share
                if share == 0:
                    continue
                await CostLayer.create(
                    product_variant=layer.product_variant,
                    location=layer.location,
                    uom=layer.uom,
                    quantity=0.0,
                    remaining_qty=0.0,
                    # Value-only adjustment: the lump share is carried in unit_cost
                    # (total_cost is a computed field, so it can't be set directly).
                    unit_cost=share,
                    move_type="Adjustment",
                    transfer=self.transfer,
                    company=self.company,
                    currency=self.currency,
                )

        await self.update(state="Done")
        return await get_action(model="LandedCost", record_id=self.id)


class LandedCostLine(Model):
    _verbose_name = "Landed Cost Line"

    landed_cost = ManyToOne(
        "LandedCost",
        related_name="cost_lines",
        description="Landed Cost",
        required=True,
        on_delete="CASCADE",
    )
    description = Char(max_length=255, required=True, description="Description")
    amount = Monetary(default=0.0, description="Amount")
