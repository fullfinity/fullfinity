# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class TransferType(Model):
    _verbose_name = "Transfer Type"
    _order_by = ["sequence ASC", "name ASC"]
    _unique_together = [("code", "warehouse")]

    name = Char(
        max_length=100,
        required=True,
        description="Name",
        hint="Shown wherever transfers of this type are listed or grouped, e.g. 'MCW: Receipts'.",
        translate=True,
    )
    code = Char(
        max_length=20,
        required=True,
        description="Code",
        hint="Short identifier used to reference this type from routes and reports. Unique per warehouse, e.g. MCW-INT.",
    )
    sequence = Integer(
        default=10,
        description="Sequence",
        hint="Order this type appears in pickers and on the Transfers overview — lower comes first.",
    )
    direction = Selection(
        choices=["Inbound", "Outbound", "Internal"],
        required=True,
        max_length=20,
        description="Direction",
        hint="Where the goods travel relative to the warehouse: Inbound arrives from outside, "
        "Outbound leaves for a customer, Internal moves between the warehouse's own locations.",
    )
    move_type = Selection(
        choices=["Receipt", "Delivery", "Internal", "Dropship"],
        required=True,
        max_length=20,
        description="Move Type",
        hint="What the transfer actually does, which decides how stock is handled: Receipt brings "
        "stock in and reserves nothing at the source. Delivery and Internal consume stock and so "
        "follow the reservation policy below. Dropship ships vendor to customer without touching "
        "warehouse stock.",
    )
    warehouse = ManyToOne(
        "Warehouse",
        related_name="transfer_types",
        description="Warehouse",
        on_delete="CASCADE",
        hint="Leave empty for global types, or select a warehouse to restrict",
    )
    default_source_location = ManyToOne(
        "Location",
        related_name="transfer_types_as_source",
        description="Default Source Location",
        on_delete="SET NULL",
        hint="Pre-filled as the source on new transfers of this type. Stock is taken from here "
        "(and any location beneath it) unless a transfer or one of its lines overrides it.",
        filter="Q(location_type__neq='Group')",
    )
    default_dest_location = ManyToOne(
        "Location",
        related_name="transfer_types_as_dest",
        description="Default Destination Location",
        on_delete="SET NULL",
        hint="Pre-filled as the destination on new transfers of this type. Putaway rules may still "
        "route received goods to a more specific bin beneath it.",
        filter="Q(location_type__neq='Group')",
    )
    backorder_policy = Selection(
        choices=["Ask", "Always", "Never"],
        default="Ask",
        max_length=10,
        description="Backorder Policy",
        hint="What happens to the undelivered remainder when a transfer is validated with less "
        "than the full demand: Ask prompts the user, Always auto-creates the backorder, Never "
        "drops the remainder (only sensible where the shortfall is tracked elsewhere, as it is "
        "on a dropship purchase order).",
    )
    reservation_policy = Selection(
        choices=["Strict", "Partial", "None"],
        # Partial is what a warehouse does by default: ship/move what you have and let the
        # backorder policy carry the rest. Strict blocks completion outright, so it is an
        # opt-in for operations that must never move an incomplete load — never a default
        # a user inherits without asking for it.
        default="Partial",
        max_length=20,
        description="Reservation Policy",
        hint=(
            "How much stock must be held before this transfer can be completed.\n"
            "Strict: every line must be fully reserved — the transfer stays Waiting and refuses validation while anything is short.\n"
            "Partial: whatever is available is reserved and the transfer becomes Ready, so it can be validated for what was picked.\n"
            "None: no reservations at all (receipts, returns, dropship). Ignored for receipts and returns, which take nothing from stock."
        ),
    )
    color = Char(
        max_length=20,
        description="Color",
        default="#6366F1",
        hint="Colour used for this type's cards and badges in kanban and calendar views.",
    )

    async def get_internal_transfer_type(cls, warehouse=None):
        """Resolve an internal transfer type, preferring warehouse-specific types."""
        if warehouse:
            # First try warehouse-specific internal transfer type
            internal = await cls.filter(
                warehouse=warehouse,
                direction="Internal",
            ).first()
            if internal:
                return internal
        # Fall back to global internal transfer type
        return await cls.filter(code="INT", warehouse__isnull=True).first()
