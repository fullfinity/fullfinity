# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


# Which of a lot's moves answer each direction is decided by WHERE they cross the company's
# boundary, not by their move type: a customer return is recorded as an internal move out
# of the customer's location, and a vendor return as one into the vendor's, so a list of
# move types would leave both out. Moves between our own locations (bin to bin, into and
# out of Production) answer neither: they are the warehouse's own business, listed in full
# by the lot's move history, and manufacturing is drawn as its own branch
# (`Lot._trace_links`) rather than as a pair of internal moves.
_OUTSIDE = ("Supplier", "Customer")


def _move_kind(move):
    """The row's label: the move type, except for a return, which the move type cannot say."""
    source = move.location_from.location_type if move.location_from else None
    dest = move.location_to.location_type if move.location_to else None
    if source == "Customer" and dest not in _OUTSIDE:
        return "Customer Return"
    if dest == "Supplier" and source not in _OUTSIDE:
        return "Vendor Return"
    return move.move_type


def _answers(move, direction):
    source = move.location_from.location_type if move.location_from else None
    dest = move.location_to.location_type if move.location_to else None
    if direction == "Backward":
        # Where it came from: a vendor, or stock found by an adjustment (no source).
        return source == "Supplier" or (move.move_type == "Adjustment" and not move.location_from_id)
    # Where it went: to a customer or back to a vendor, scrapped, or written off — and a
    # customer sending it back, so a delivery is never the last word on a unit that returned.
    return (
        dest in _OUTSIDE
        or source == "Customer"
        or move.move_type == "Scrap"
        or (move.move_type == "Adjustment" and not move.location_to_id)
    )


class LotTraceReport(Model):
    """The lot/serial trace tree — backward to where a lot came from, forward to where it went.

    ``ui_trace`` is the view's ``data_method``: it walks one lot and flattens the result
    into rows for a hierarchical List. Under each lot sit the moves that crossed the
    company's boundary in the asked direction (receipts from vendors; deliveries to
    customers, returns either way, scraps) and the links to OTHER lots that `Lot._trace_links` reports — none
    in base inventory, the consumed or produced lots once manufacturing is installed — each
    of which is walked the same way. So one tree answers both "what went into this
    finished serial, and from which supplier" and "which customers received anything made
    from this component lot" — the recall question (`Lot.action_recall`).

    Transient — the tree is recomputed on each open from the move records themselves.
    """

    _transient = True
    _verbose_name = "Lot Trace"

    # Row-level fields — declared for the List's column metadata; nothing is stored.
    parent = ManyToOne(
        "LotTraceReport",
        related_name="children",
        description="Parent",
        store=False,
        on_delete="SET NULL",
    )
    sequence = Integer(description="Sequence", store=False)
    name = Char(max_length=255, description="Lot/Serial or Document", store=False)
    product = Char(max_length=255, description="Product", store=False)
    kind = Char(max_length=30, description="Type", store=False)
    date = Datetime(description="Date", store=False)
    contact = Char(max_length=255, description="Contact", store=False)
    # The UNIT's precision, like every other quantity — the row carries its unit as a
    # record (id, name, rounding) so "8 Units" never prints as "8.000 Units".
    quantity = Float(precision="uom__rounding", description="Quantity", store=False, suffix_field="uom")
    uom = ManyToOne("UoM", related_name="lot_trace_rows", description="Unit", store=False,
                    on_delete="SET NULL")
    reference = Char(max_length=255, description="Source", store=False)
    lot = ManyToOne(
        "Lot",
        related_name="trace_rows",
        description="Lot",
        store=False,
        on_delete="SET NULL",
    )

    @staticmethod
    def _uom_payload(uom):
        if not uom:
            return None
        return {"id": uom.id, "display_name": uom.name, "name": uom.name, "rounding": uom.rounding}

    async def _move_rows(self, lot, direction):
        """The lot's moves across the company boundary, oldest first."""
        TransferMove = get_model("TransferMove")
        moves = (
            await TransferMove.filter(lot=lot.id)
            .prefetch_related("transfer", "uom", "location_from", "location_to")
            .order_by("move_date ASC", "id ASC")
            .all()
        )
        rows = []
        for move in moves:
            if not _answers(move, direction):
                continue
            contact = ""
            if move.transfer:
                await move.transfer.fetch_related("contact")
                contact = move.transfer.contact.display_name if move.transfer.contact else ""
            rows.append({
                "name": move.transfer.name if move.transfer else (move.origin or move.move_type),
                "kind": _move_kind(move),
                "date": move.move_date.isoformat() if move.move_date else None,
                "contact": contact,
                "quantity": move.quantity,
                "uom": self._uom_payload(move.uom),
                "reference": move.origin or "",
            })
        return rows

    async def ui_trace(self, lot_id=None, active_id=None, direction="Forward", **_):
        """The flattened trace tree of one lot, for a hierarchical List.

        The opening button puts ``lot_id``/``active_id`` and ``direction`` ("Backward" /
        "Forward") in the action context; the view forwards them here.
        """
        Lot = get_model("Lot")
        root = await Lot.filter(id=lot_id or active_id).prefetch_related("product").first()
        if not root:
            return {"rows": []}
        direction = "Backward" if direction == "Backward" else "Forward"

        rows = []
        counter = [0]

        def add(parent_id, seq, **vals):
            counter[0] += 1
            vals.update(id=counter[0], parent=parent_id, sequence=seq)
            vals.setdefault("lot", None)
            vals.setdefault("product", "")
            vals.setdefault("date", None)
            vals.setdefault("contact", "")
            vals.setdefault("quantity", None)
            vals.setdefault("uom", None)
            vals.setdefault("reference", "")
            rows.append(vals)
            return counter[0]

        async def walk(lot, qty, uom, parent_id, seq, visited):
            await lot.fetch_related("product")
            row_id = add(
                parent_id, seq,
                name=lot.name,
                product=lot.product.name if lot.product else "",
                kind=lot.lot_type or "Lot",
                quantity=qty,
                uom=self._uom_payload(uom),
                lot=lot.id,
            )
            if lot.id in visited:
                return  # cycle guard — never walk a lot already on this branch
            visited = visited | {lot.id}

            child_seq = 0
            for move_row in await self._move_rows(lot, direction):
                child_seq += 1
                add(row_id, child_seq, **move_row)

            for link in await lot._trace_links(direction):
                child_seq += 1
                link_id = add(
                    row_id, child_seq,
                    name=link["name"],
                    kind=link["kind"],
                    date=link["date"].isoformat() if link.get("date") else None,
                    reference=link.get("reference", ""),
                )
                for i, (other, other_qty, other_uom) in enumerate(link["lots"], start=1):
                    if other:
                        await walk(other, other_qty, other_uom, link_id, i, visited)

            # A lot reached through a link arrives prefetched, without its calculated
            # fields — read the on-hand figure off a loaded record.
            on_hand = 0
            if direction == "Forward":
                loaded = await get_model("Lot").filter(id=lot.id).first()
                on_hand = loaded.qty_on_hand
            if on_hand:
                # What has not gone anywhere yet — for a recall, the stock the recall
                # itself has just blocked.
                unit = None
                if lot.product:
                    await lot.product.fetch_related("uom")
                    unit = lot.product.uom
                child_seq += 1
                add(row_id, child_seq, name=t("On Hand"), kind="In Stock",
                    quantity=on_hand, uom=self._uom_payload(unit))

        # The queried lot is the root; its quantity is not part of the trace, so blank.
        await walk(root, None, None, None, 1, frozenset())
        return {"rows": rows}
