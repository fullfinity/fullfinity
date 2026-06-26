from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import datetime


class LotTraceability(Model):
    """
    Traceability records for lot/serial movements.
    """

    _verbose_name = "Lot Traceability"
    _order_by = ["move_date DESC", "id DESC"]
    _composite_indexes = [
        ("lot",),  # Primary query: filter by lot
        ("transfer",),  # Secondary query: all moves for a transfer
        ("move_date",),  # Range queries on date
    ]

    lot = ManyToOne(
        "Lot",
        related_name="traceability_entries",
        required=True,
        description="Lot/Serial",
        on_delete="CASCADE",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="traceability_entries",
        description="Product",
        on_delete="SET NULL",
    )
    transfer_move = ManyToOne(
        "TransferMove",
        related_name="traceability_entries",
        description="Transfer Move",
        on_delete="SET NULL",
    )
    transfer = ManyToOne(
        "Transfer",
        related_name="traceability_entries",
        description="Transfer",
        on_delete="SET NULL",
    )
    move_type = Selection(
        choices=["Receipt", "Delivery", "Internal", "Adjustment", "Scrap"],
        required=True,
        max_length=20,
        description="Move Type",
    )
    move_date = Datetime(
        description="Move Date",
        required=True,
    )
    location_from = ManyToOne(
        "Location",
        related_name="traceability_entries_from",
        description="Source Location",
        on_delete="SET NULL",
    )
    location_to = ManyToOne(
        "Location",
        related_name="traceability_entries_to",
        description="Destination Location",
        on_delete="SET NULL",
    )
    quantity = Float(default=0.0, precision=3, description="Quantity")
    owner = ManyToOne(
        "Contact",
        related_name="traceability_entries_owner",
        description="Owner",
        on_delete="SET NULL",
    )
    origin = Char(max_length=255, description="Origin")
    company = ManyToOne(
        "Company",
        related_name="traceability_entries",
        description="Company",
        on_delete="SET NULL",
    )

    async def rebuild_for_lot(cls, lot):
        """Repair tool: delete all existing entries for a lot and recreate from TransferMove records.

        Works regardless of how entries were created — whether by auto-creation in
        TransferMove.record() or by a previous rebuild. Deletes first, so calling
        multiple times is safe (idempotent).

        Use this to fix missing or corrupted traceability entries. Normal operation
        should rely on auto-creation in TransferMove.record().
        """
        if not lot:
            return 0

        # Use bulk_delete for efficient batch deletion instead of one-by-one
        await cls.filter(lot=lot).bulk_delete()

        env = env_ctx.get()
        TransferMove = get_model("TransferMove")
        moves = await TransferMove.filter(lot=lot).order_by("move_date ASC", "id ASC").all()

        created = 0
        for move in moves:
            await move.fetch_related(
                "product_variant",
                "location_from",
                "location_to",
                "transfer",
                "owner",
            )
            company = None
            if move.transfer:
                await move.transfer.fetch_related("warehouse")
                if move.transfer.warehouse:
                    await move.transfer.warehouse.fetch_related("company")
                    company = move.transfer.warehouse.company

            await cls.create(
                lot=lot,
                product_variant=move.product_variant,
                transfer_move=move,
                transfer=move.transfer,
                move_type=move.move_type,
                move_date=move.move_date or datetime.now(),
                location_from=move.location_from,
                location_to=move.location_to,
                quantity=move.quantity,
                owner=move.owner,
                origin=move.origin,
                company=company,
            )
            created += 1

        return created

    async def get_forward_chain(cls, lot):
        """Return all traceability entries for a lot in chronological order.

        This is the forward trace: starting from the first inbound move (receipt),
        following every subsequent move (internal transfers, deliveries, scraps)
        to the final destination.

        Returns:
            List of LotTraceability entries ordered by move_date ASC, id ASC.
        """
        if not lot:
            return []
        return (
            await cls.filter(lot=lot)
            .prefetch_related("transfer", "location_from", "location_to", "product_variant", "transfer_move")
            .order_by("move_date ASC", "id ASC")
            .all()
        )

    async def get_backward_chain(cls, lot):
        """Return all traceability entries for a lot in reverse chronological order.

        This is the backward trace: starting from the most recent move (delivery or scrap)
        and working back to the origin (receipt). Useful for answering "where did this lot
        come from?" and "what happened to it most recently?"

        Returns:
            List of LotTraceability entries ordered by move_date DESC, id DESC.
        """
        if not lot:
            return []
        return (
            await cls.filter(lot=lot)
            .prefetch_related("transfer", "location_from", "location_to", "product_variant", "transfer_move")
            .order_by("move_date DESC", "id DESC")
            .all()
        )
