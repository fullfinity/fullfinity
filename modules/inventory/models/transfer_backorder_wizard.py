# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from ._validation_result import forward_validation_result


class TransferBackorderWizard(Model):
    """
    Wizard shown when validating a partial transfer (some demand still
    undelivered). Lets the user choose whether the remaining quantity flows into
    a backorder or is dropped.
    """

    _transient = True
    _verbose_name = "Create Backorder?"

    transfer = ManyToOne(
        "Transfer",
        related_name="backorder_wizards",
        required=True,
        on_delete="CASCADE",
    )

    # Display info
    transfer_name = Char(
        max_length=255,
        description="Transfer",
        readonly=True,
    )
    # One row per demand plan that still has a balance — the same rows
    # `Transfer._create_backorder` would raise, so what the user is shown IS what
    # the backorder will contain. A grid rather than a formatted string: each
    # quantity then renders through its own UoM's rounding with the unit beside it,
    # and repeated products stay tellable apart by their demand description.
    lines = OneToMany(
        "TransferBackorderLine",
        related_name="wizard",
        description="Remaining Quantity",
        hint="The products and quantities that would be moved to a backorder.",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        """Populate defaults from the active transfer, listing the remainder."""
        defaults = await super()._default_get(context)

        if not context:
            return defaults

        transfer_id = context.get("active_id") or context.get("default_transfer")
        if not transfer_id:
            return defaults

        transfer = (
            await get_model("Transfer")
            .filter(id=transfer_id)
            .prefetch_related("plans")
            .first()
        )
        if not transfer:
            return defaults

        defaults["transfer"] = transfer_id
        defaults["transfer_name"] = transfer.name or ""
        defaults["lines"] = await cls._build_remainder_rows(transfer)

        return defaults

    async def _build_remainder_rows(cls, transfer):
        """Grid rows for the undelivered demand — one per plan with a balance."""
        TransferBackorderLine = get_model("TransferBackorderLine")

        # One derivation for every plan, not one per plan — done_qty is summed for the
        # whole set in a single read (see TransferPlan.compute_line_totals).
        plans = list(transfer.plans or [])
        if plans:
            await RecordList(plans).hydrate_calculated_fields(only_fields={"done_qty"})

        rows = []
        for plan in plans:
            remaining = plan.quantity - plan.done_qty
            if remaining <= 0:
                continue
            await plan.fetch_related("product_variant", "uom")
            if not plan.product_variant:
                continue
            # A plan with no unit of its own measures in the product's stocking unit —
            # that is what its own conversion helpers assume (see TransferPlan's UoM
            # BOUNDARY note), and a plan raised programmatically often carries none
            # because the unit is filled in by the form's product picker. Resolving it
            # here is what lets the quantity print its unit and round to it.
            uom = plan.uom or await plan.product_variant.stock_uom()
            # Relations are seeded with the RECORD, never its id: a transient row lives
            # only in the payload the wizard opens with, and an id hydrates into an
            # {id}-only stub with no name — the grid would show a raw record number.
            rows.append(
                await TransferBackorderLine.new(
                    {
                        "transfer_plan": plan,
                        "product_variant": plan.product_variant,
                        "uom": uom,
                        "quantity": remaining,
                        "description": plan.description,
                    },
                    init_mode=False,
                    _skip_defaults=True,
                )
            )
        return rows

    async def _validate(self, create_backorder):
        """Validate the transfer, carrying the backorder decision."""
        if not self.transfer:
            raise UserError("No transfer selected.")
        await self.fetch_related("transfer")
        result = await self.transfer.with_ctx(create_backorder=create_backorder).action_validate()
        return forward_validation_result(result)

    async def action_create_backorder(self):
        """Validate and move the remaining quantity to a new backorder."""
        return await self._validate(True)

    async def action_no_backorder(self):
        """Validate and drop the remaining quantity (no backorder)."""
        return await self._validate(False)


class TransferBackorderLine(Model):
    """One outstanding demand row in the Create Backorder? wizard.

    Transient (in-memory) and read-only — it reports what the backorder would
    carry, it is not an input. The quantity keeps its plan's unit so it rounds and
    reads the way the same figure does on the transfer itself.
    """

    _transient = True
    _verbose_name = "Remaining Quantity"
    _name_field = "product_variant"

    wizard = ManyToOne(
        "TransferBackorderWizard",
        related_name="lines",
        required=True,
        on_delete="CASCADE",
        description="Backorder Wizard",
    )
    transfer_plan = ManyToOne(
        "TransferPlan",
        related_name="backorder_wizard_lines",
        on_delete="CASCADE",
        description="Demand",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="backorder_wizard_lines",
        required=True,
        on_delete="CASCADE",
        description="Product",
    )
    # What the source document said about these goods beyond naming them. Blank on a
    # plain restock, which is why the column disappears when no row carries one — and
    # why it is here at all: it is what tells two rows of the same product apart.
    description = Text(
        description="Description",
        readonly=True,
    )
    uom = ManyToOne(
        "UoM",
        related_name="backorder_wizard_lines",
        on_delete="SET NULL",
        description="Unit",
    )
    quantity = Float(
        default=0.0,
        readonly=True,
        description="Remaining",
        suffix_field="uom",
        precision="uom__rounding",
    )
