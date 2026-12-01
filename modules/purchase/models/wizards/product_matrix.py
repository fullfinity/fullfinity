# SPDX-License-Identifier: Apache-2.0
from itertools import product as _cartesian

from fullfinity.engine.base import *

# A grid stops being a grid long before it stops being drawable. Past this the buyer is
# scrolling a spreadsheet looking for the four cells they want, and picking the variant
# directly (the Variant column, which alternates with Product) is the faster door — so the
# matrix says so rather than rendering a wall.
_MAX_GRID_CELLS = 400


class ProductMatrix(Model):
    """How many of each combination — a grid, not a question per line.

    A configurable product on a SALES order is one line: the customer wants one desk, and
    the only question is which one. On a PURCHASE order it is the opposite — a buyer
    restocking a shirt orders eight smalls, twenty mediums and twelve larges in one go, and
    asking "which one" twenty times over is not a configurator, it is data entry.

    So this asks the whole grid at once. **Every** attribute the product asks about is an
    axis, whether or not it defines a variant: a sport cap and an engraving are part of
    what the vendor is being asked to supply, and a buyer needs them per QUANTITY (twenty
    standard lids and ten sport caps are two lines). Values that do not define a variant
    ride on the line instead, which is what `no_variant_values` on the line is for.

    Axes: the attribute with the most values spreads across the COLUMNS — it is the one a
    buyer scans left-to-right filling in numbers — and every combination of the rest makes
    a row. That covers all three cases without a special case: one attribute is a single
    row of cells, two is the familiar size/colour grid, and three or more stack into the
    row axis rather than needing a dimension nothing can draw.

    Transient, and it writes nothing: `action_add` hands back one row per non-zero cell and
    the client fills them into the grid the buyer is already typing in. Creating them
    server-side would mean saving the order first and reloading it afterwards, discarding
    every other line in progress — the same trade the sales configurator refuses.
    """

    _transient = True
    _verbose_name = "Choose Quantities"

    # Pricing and currency context only. NOT required: a purchase order that has never been
    # saved is exactly where the first line gets typed.
    order = ManyToOne(
        "PurchaseOrder",
        related_name="product_matrices",
        description="Order",
        on_delete="CASCADE",
    )
    product = ManyToOne(
        "Product",
        related_name="product_matrices",
        required=True,
        description="Product",
        on_delete="CASCADE",
    )
    image = File(
        related_field="product__image",
        store=False,
        public=True,
        description="Image",
    )
    product_name = Char(
        related_field="product__name",
        store=False,
        description="Product",
    )

    # The whole grid, as one payload: the axes to draw, which cells the rules permit, and
    # any free-text option in play.
    # A JSON blob rather than a row model because the cells are not records — nothing here
    # is ever persisted, and a transient O2M would round-trip through the client stripped
    # (which is the failure the sales configurator's own rows had to work around).
    grid = JSON(
        default={},
        store=False,
        calculate="compute_grid",
        description="Grid",
    )
    # What the buyer typed, keyed by the combination's sorted value ids joined with "-".
    # Written by the widget, read by `action_add`.
    quantities = JSON(default={}, description="Quantities")
    # Free text for an is_custom option, keyed by attribute-value id. One box per option,
    # applying to every line ordered WITH that option — the cell says whether a run is
    # engraved, this says what it says. Two different engravings is two runs of the matrix,
    # which is the honest shape: they are different goods bought in different quantities.
    custom_values = JSON(default={}, description="Custom Values")
    # When the grid is reopened to EDIT, which lines already sit in each cell:
    # `{cell key: {"ids": [line ids], "quantity": total, "custom": {value id: text}}}`.
    # It is what lets the answer address those lines BY ID — a cell left as it was touches
    # nothing, a changed cell changes its own line, a cleared one removes it — instead of
    # reusing lines by position, which swapped which line held which combination and
    # re-derived (re-priced) every line of the product. Empty when adding.
    rows_by_cell = JSON(default={}, description="Lines by Combination")

    @Model.calculate("product")
    async def compute_grid(self):
        """The axes, the permitted cells, and any free-text option."""
        Rule = get_model("ProductConfigurationRule")
        AttributeValue = get_model("ProductAttributeValue")

        # The attribute lines first, for every record on the page — then ONE query for the
        # whole values vocabulary they use. The values hanging off a line are partials, so
        # `is_custom` has to be read from whole records; doing that per record would be a
        # query per row.
        lines_of = {}
        for rec in self:
            await rec.fetch_related("product__uom")
            lines_of[rec.id] = (
                await rec.product.get_configurable_attribute_lines() if rec.product else []
            )
        all_value_ids = {v.id for lines in lines_of.values() for line in lines
                         for v in (line.value_ids or [])}
        whole_values = (
            await AttributeValue.filter(id__in=list(all_value_ids)).all()
            if all_value_ids
            else []
        )
        custom_flags = {v.id: v.is_custom for v in whole_values}
        names_of = {v.id: v.name for v in whole_values}

        for rec in self:
            if not rec.product:
                rec.grid = {"columns": [], "rows": []}
                continue

            lines = lines_of[rec.id]
            if not lines:
                rec.grid = {"columns": [], "rows": []}
                continue

            # The widest attribute spreads across the columns: a buyer scans a row of
            # numbers faster than a column of them, so the axis with the most values is the
            # one worth putting there. Ties keep declaration order by taking the later.
            col_index = max(range(len(lines)), key=lambda i: len(lines[i].value_ids or []))
            col_line = lines[col_index]
            row_lines = [line for i, line in enumerate(lines) if i != col_index]

            columns = [
                {"id": v.id, "name": v.name, "htmlColor": v.html_color or ""}
                for v in (col_line.value_ids or [])
            ]

            # One row per combination of the remaining attributes; none of them means a
            # single unlabelled row, which is what a one-attribute product should draw.
            row_value_sets = (
                list(_cartesian(*[list(line.value_ids or []) for line in row_lines]))
                if row_lines
                else [()]
            )

            if len(columns) * len(row_value_sets) > _MAX_GRID_CELLS:
                rec.grid = {
                    "columns": [],
                    "rows": [],
                    "message": t(
                        "This product has too many combinations to show as a grid. "
                        "Pick the variant directly instead."
                    ),
                }
                continue

            # Loaded ONCE, not per cell: a rules check per cell is a query per cell, and a
            # grid is hundreds of them.
            rules = await Rule.load_for(rec.product)

            rows = []
            for values in row_value_sets:
                cells = []
                for col in columns:
                    combination = sorted([*(v.id for v in values), col["id"]])
                    cells.append(
                        {
                            "key": rec._cell_key(combination),
                            "valueIds": combination,
                            # A combination the rules forbid is refused where it is OFFERED,
                            # not after the buyer has typed a quantity into it. Every cell is
                            # a complete selection, so this is the final answer, not a hint.
                            "allowed": (
                                Rule.first_violation(rules, set(combination)) is None
                                if rules
                                else True
                            ),
                        }
                    )
                rows.append(
                    {
                        # A middle dot, not a slash: these values are all true at once,
                        # and a slash between them reads as a choice between them.
                        "label": " · ".join(v.name for v in values) if values else "",
                        "valueIds": sorted(v.id for v in values),
                        "cells": cells,
                    }
                )

            # An option whose value is typed, not picked. It is still an axis — the cells
            # say how many are engraved — but the text itself has nowhere to live in a cell.
            custom_values = [
                {
                    "id": value.id,
                    "name": names_of.get(value.id, value.name),
                    "label": (
                        f"{line.attribute.name} : {names_of.get(value.id, value.name)}"
                        if line.attribute
                        else names_of.get(value.id, value.name)
                    ),
                }
                for line in lines
                for value in (line.value_ids or [])
                if custom_flags.get(value.id)
            ]

            rec.grid = {
                "columnLabel": col_line.attribute.name if col_line.attribute else "",
                "rowLabel": " · ".join(
                    line.attribute.name for line in row_lines if line.attribute
                ),
                "columns": columns,
                "rows": rows,
                "customValues": custom_values,
                # What the unit of measure allows in a cell. A bottle is bought in whole
                # Units, and a grid that accepts 1.5 of one is asking for a quantity the
                # line itself would refuse — every other quantity input in the document is
                # held to `uom__rounding`, and a cell is a quantity input.
                "rounding": (rec.product.uom.rounding if rec.product.uom else None) or None,
                "uomName": rec.product.uom.name if rec.product.uom else "",
            }

    def _cell_key(cls, value_ids):
        """The stable key a cell's quantity is stored under — the combination itself, so a
        redrawn grid finds what was typed even if the axes are rebuilt."""
        return "-".join(str(i) for i in sorted(value_ids))

    async def action_add(self):
        """Hand the grid's answer back to the lines grid — by line, never by position.

        A cell with no line yet becomes a NEW row (one per non-zero cell), resolved through
        `get_or_create_variant`, which enforces the product's configuration rules and splits
        the selection into the values that define the variant and the ones the LINE
        carries; both come back so the line describes what was actually ordered.

        Reopened to edit (`rows_by_cell`), a cell that already has lines answers for THEM:
          * unchanged — nothing is sent, so the line keeps its price, wording and notes;
          * a new quantity — `{id, quantity}` for its line, nothing else;
          * cleared to zero — its lines are listed in `remove`;
          * two lines of one combination whose total changed — the first takes the total
            and the others are removed, and the buyer is told so (a cell holds one number,
            so it cannot say how to share a new total between them).
        A changed free-text option re-sends the combination, so that line re-derives its
        description from it.
        """
        if not self.product:
            raise UserError(t("Select a product first."))

        await self.fetch_related("product", "product__uom")
        uom = self.product.uom

        # Rounded BEFORE the zero test, not after: at whole Units a typed 0.4 is not "a
        # small order", it is nothing ordered, and letting it through would put a line on the
        # order for a quantity the vendor cannot ship. The input applies the same rule, but
        # the input is a convenience — this is the answer.
        quantities = dict(self.quantities or {})
        wanted = {}
        for key, raw in quantities.items():
            qty = float(raw or 0)
            if uom:
                qty = uom.round_qty(qty)
            if qty > 0:
                wanted[key] = qty
        cells = dict(self.rows_by_cell or {})
        # Clearing every cell is a real answer when editing (take this product off the
        # order); when adding, it is a grid submitted empty.
        if not wanted and not cells:
            raise UserError(t("Enter a quantity for at least one combination."))

        typed = dict(self.custom_values or {})
        rows = []
        remove = []
        merged = 0
        for key, existing in cells.items():
            ids = list(existing.get("ids") or [])
            if not ids:
                continue
            qty = wanted.pop(key, 0.0)
            if qty <= 0:
                remove += ids
                continue
            value_ids = [int(part) for part in key.split("-") if part]
            carried = {
                str(v): typed[str(v)] for v in value_ids if str(v) in typed
            }
            text_changed = carried != {
                str(k): v for k, v in (existing.get("custom") or {}).items()
            }
            same_total = abs(qty - float(existing.get("quantity") or 0.0)) < 1e-9
            if same_total and not text_changed:
                continue
            update = {"id": ids[0], "quantity": qty}
            if text_changed:
                # The line's description is built from the option text — re-send the
                # combination so the line re-derives it, exactly as a changed one would.
                update.update(await self._answer_for(value_ids, qty, typed))
                update["id"] = ids[0]
            rows.append(update)
            if len(ids) > 1:
                remove += ids[1:]
                merged += len(ids) - 1

        for key, qty in wanted.items():
            value_ids = [int(part) for part in key.split("-") if part]
            rows.append(await self._answer_for(value_ids, qty, typed))

        result = {"type": "close", "rows": rows, "remove": remove}
        if merged:
            result["notify"] = t_plural(
                "{count} more line of the same combination was merged into one.",
                "{count} more lines of the same combination were merged into one.",
                count=merged,
            )
            result["color"] = "blue"
        return result

    async def _answer_for(self, value_ids, qty, typed):
        """One line's answer for a combination: what it is, how many, and its options."""
        AttributeValue = get_model("ProductAttributeValue")
        values = await AttributeValue.filter(id__in=value_ids).all()
        variant, _variant_values, no_variant = await self.product.get_or_create_variant(values)
        await variant.get_display_name()
        # Only the text for options this line actually carries — a bottle ordered plain must
        # not arrive at the vendor carrying the engraving typed for another row.
        carried = {str(v.id): typed[str(v.id)] for v in no_variant if str(v.id) in typed}
        return {
            "product": {
                "id": self.product.id,
                "display_name": self.product.display_name or self.product.name,
            },
            "product_variant": {
                "id": variant.id,
                "display_name": variant.display_name or variant.name,
            },
            "quantity": qty,
            "no_variant_values": [
                {"id": v.id, "name": v.name, "display_name": v.name, "command": "link"}
                for v in no_variant
            ],
            "custom_values": carried,
            # Not something the grid CHOSE — it mirrors the product — but the Product
            # picker's "Edit Configuration" is gated on it, and a value the row does not
            # carry reads as False. Without this only the line that opened the grid could be
            # reconfigured; every line the grid ADDED lost the action until the document was
            # saved and reloaded.
            "is_configurable": bool(self.product.configurable),
        }
