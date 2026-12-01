# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class LocationMrp(Model):
    """Where a subcontractor's work happens, as a place stock can sit.

    Components sent out for a vendor to assemble are still ours until they are consumed
    — they have left our building, not our books. Modelling the vendor's floor as a
    Storage location is what keeps that true: the resupply transfer moves stock there
    rather than out of inventory, valuation follows it, and the count of what is at each
    subcontractor is an ordinary stock question with an ordinary answer.

    A Supplier-type location would have been the shortcut, and it is wrong: goods
    entering one leave our valuation, so a month of components sitting at an assembler
    would be expensed the day they were shipped and reappear from nowhere on receipt.
    """

    __inherit__ = "Location"

    subcontractor = ManyToOne(
        "Contact",
        related_name="subcontracting_locations",
        on_delete="CASCADE",
        description="Subcontractor",
        hint="Set on the location standing for this vendor's own site. Components sent "
             "for them to work on are held here and consumed from here.",
        filter="Q(is_vendor=True) & Q(entity_type__neq='Address')",
    )

    async def resolve_subcontracting(cls, subcontractor, warehouse):
        """The location standing for `subcontractor`'s site, created on first use.

        Resolved rather than configured: a vendor becomes a subcontractor the moment a
        bill names them, and requiring somebody to have pre-created a location for them
        would mean the first subcontracted order for every vendor fails on setup nobody
        was told to do.

        Hung under the warehouse that supplies them, for the same reason the virtual
        Production location is: a location takes its company from its warehouse, so a
        free-floating one belongs to no company and is therefore shared with all of
        them — two companies subcontracting to the same assembler would pool their
        stock on one bench. It also keeps the answer to "what have we sent them"
        per-warehouse, which is the warehouse that has to get it back.
        """
        if not subcontractor or not warehouse:
            return None
        Location = get_model("Location")

        subcontractor_id = subcontractor if isinstance(subcontractor, int) else subcontractor.id
        warehouse_id = warehouse if isinstance(warehouse, int) else warehouse.id

        existing = await Location.filter(
            subcontractor=subcontractor_id, warehouse=warehouse_id
        ).first()
        if existing:
            return existing

        Contact = get_model("Contact")
        Warehouse = get_model("Warehouse")
        vendor = await Contact.filter(id=subcontractor_id).first()
        warehouse_record = await Warehouse.filter(id=warehouse_id).first()
        parent = await cls._subcontracting_parent(warehouse_record)
        return await Location.create(
            name=vendor.name if vendor else t("Subcontractor"),
            parent=parent,
            warehouse=warehouse_id,
            location_type="Storage",
            subcontractor=subcontractor_id,
        )

    async def _subcontracting_parent(cls, warehouse):
        """The warehouse's one "Subcontracting" grouping, under which each assembler's
        site hangs — so a stock report reads as one line per assembler under one
        heading rather than vendor names scattered through the warehouse tree."""
        Location = get_model("Location")
        await warehouse.fetch_related("location_root")
        existing = await Location.filter(
            name="Subcontracting", location_type="Group", warehouse=warehouse.id
        ).first()
        if existing:
            return existing
        return await Location.create(
            name="Subcontracting",
            location_type="Group",
            warehouse=warehouse.id,
            parent=warehouse.location_root,
        )
