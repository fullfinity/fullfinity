# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.template_compiler import currency_display_dict


class BomStructureReport(Model):
    """Computed read model behind the BoM Cost & Structure tree.

    ``ui_structure`` is the view's ``data_method`` (see docs/views/data-method.md):
    it explodes a BoM via :meth:`Bom.explode` and flattens the resulting tree into
    render-ready rows for a hierarchical (tree-table) List. Each row is a full
    columnar line — component/sub-assembly/operation — carrying its quantity, unit
    cost, rolled-up cost and cost share, plus a ``parent`` link that the List's
    ``hierarchy`` mode indents by. There is no configurable report definition here:
    the shape is fixed to BoM cost/structure, so this is not a generic drill-down.

    Transient — nothing persists; the rows are recomputed on each open.
    """

    _transient = True
    _verbose_name = "BoM Cost & Structure"

    # Row-level fields — declared so the List resolves column metadata (widths,
    # types, the Monetary currency). The data_method returns plain dicts keyed by
    # these names; none of it is stored.
    currency = ManyToOne(
        "Currency",
        related_name="bom_structure_reports",
        description="Currency",
        store=False,
        on_delete="SET NULL",
        default=lambda self: get_user_company_currency(self),
    )
    parent = ManyToOne(
        "BomStructureReport",
        related_name="children",
        description="Parent",
        store=False,
        on_delete="SET NULL",
    )
    sequence = Integer(description="Sequence", store=False)
    name = Char(max_length=255, description="Component", store=False)
    kind = Char(max_length=20, description="Type", store=False)
    variant = ManyToOne(
        "ProductVariant",
        related_name="bom_structure_rows",
        description="Product",
        store=False,
        on_delete="SET NULL",
    )
    quantity = Float(precision=3, description="Quantity", store=False, suffix_field="uom")
    uom = Char(max_length=64, description="Unit", store=False)
    unit_cost = Monetary(description="Unit Cost", store=False, currency_field="currency")
    cost = Monetary(description="Cost", store=False, currency_field="currency")
    cost_share = Float(precision=1, description="Cost Share %", store=False)
    manufactured = Boolean(description="Manufactured", store=False)

    async def _resolve_currency(self):
        """Currency for the cost columns — the acting company's, as the object shape the
        Monetary widget reads (symbol/position/rounding), since data_method rows carry a
        plain dict, not a serialized relation."""
        c = await get_user_company_currency(self)
        if c is None:
            return None
        return {"id": c.id, "name": c.name, **currency_display_dict(c)}

    async def _resolve_bom(self, bom_id=None, product_id=None, variant_id=None):
        """Resolve which BoM to explode from the triggering record's context.

        Opened from a BoM → ``bom_id``. Opened from a product/variant → look up the
        best-matching BoM. Returns ``None`` when the product has no BoM.
        """
        Bom = get_model("Bom")
        if bom_id:
            return await Bom.filter(id=bom_id).first()
        if variant_id:
            ProductVariant = get_model("ProductVariant")
            variant = await ProductVariant.filter(id=variant_id).prefetch_related("product").first()
            if variant and variant.product:
                return await Bom.find_bom(product=variant.product.id, product_variant=variant.id)
        if product_id:
            return await Bom.find_bom(product=product_id)
        return None

    async def ui_structure(self, bom_id=None, product_id=None, variant_id=None, active_id=None, quantity=None, **_):
        """Return the flattened BoM cost/structure tree rows for a hierarchical List.

        The view forwards the action context (``bom_id``/``active_id`` set by the
        opening button) as params. Returns ``{"rows": [...], "currency": id,
        "total_cost": float}`` — an empty ``rows`` when the product has no BoM.
        """
        bom = await self._resolve_bom(bom_id=bom_id or active_id, product_id=product_id, variant_id=variant_id)
        if not bom:
            return {"rows": [], "currency": None, "total_cost": 0.0}

        qty = quantity if (quantity and quantity > 0) else None
        # Opened from a variant, the tree is that variant's. Opened from a bill, it is the
        # bill's own variant if it has one; a product-level bill whose components differ by
        # variant comes back with one tree per variant (see `Bom.explode`).
        root = await bom.explode(variant_id or None, quantity=qty)
        currency = await self._resolve_currency()
        # None when the root holds one tree per variant: no single figure is the bill's.
        total_cost = root.get("cost")

        rows = []
        counter = [0]

        def share(cost, basis):
            if cost is None or not basis:
                return None if cost is None else 0.0
            return round(cost / basis * 100, 1)

        def add_row(name, kind, parent_row_id, seq, *, cost, depth, is_branch, qty=None, uom="", unit_cost=None, variant=None, basis=None):
            counter[0] += 1
            row_id = counter[0]
            rows.append(
                {
                    "id": row_id,
                    "parent": parent_row_id,
                    "sequence": seq,
                    "name": name,
                    "kind": kind,
                    "variant": variant,
                    "quantity": qty,
                    "uom": uom,
                    "unit_cost": unit_cost,
                    "cost": cost,
                    "cost_share": share(cost, basis),
                    "manufactured": kind == "Product",
                    # depth/is_branch let the flat PDF (no client-side tree ordering) indent
                    # and bold branch rows the way the on-screen tree-table does; the React
                    # List ignores them (it recomputes depth via orderAsTree).
                    "depth": depth,
                    "is_branch": is_branch,
                    "currency": currency,
                }
            )
            return row_id

        def flatten(node, parent_row_id, seq, depth, basis):
            children = node.get("children", [])
            # Each variant's tree is costed on its own, so its shares are of its own total.
            if node.get("kind") == "Variant":
                basis = node.get("cost") or 0.0
            row_id = add_row(
                node.get("name", ""),
                node.get("kind", "Component"),
                parent_row_id,
                seq,
                cost=node.get("cost"),
                depth=depth,
                is_branch=bool(children),
                qty=node.get("qty", 0.0),
                uom=node.get("uom", ""),
                unit_cost=node.get("unit_cost"),
                variant=node.get("variant_id"),
                basis=basis,
            )
            # Group a node's children by type ("Components" / "Operations") under a section
            # header, so each product/sub-assembly reads as labelled groups. A blank-kind
            # section carries the group's rolled-up cost but no per-unit metrics.
            groups = [("Components", "Component"), ("Operations", "Operation")]
            seq_i = 1
            grouped_kinds = {k for _label, k in groups}
            for label, kind in groups:
                members = [c for c in children if c.get("kind") == kind]
                if not members:
                    continue
                section_cost = sum((c.get("cost", 0.0) or 0.0) for c in members)
                # Blank kind on the section header so no Badge pill clutters the group row.
                section_id = add_row(
                    label, None, row_id, seq_i, cost=section_cost, depth=depth + 1, is_branch=True, basis=basis
                )
                seq_i += 1
                for j, child in enumerate(members, start=1):
                    flatten(child, section_id, j, depth + 2, basis)
            # Per-variant trees (a bill read without its variant) sit directly under the node.
            for child in children:
                if child.get("kind") not in grouped_kinds:
                    flatten(child, row_id, seq_i, depth + 1, basis)
                    seq_i += 1

        # The root product is the tree's single top row; its components/operations nest
        # under "Components" / "Operations" sections beneath it.
        flatten(root, None, 1, 0, total_cost or 0.0)

        return {"rows": rows, "currency": currency, "total_cost": total_cost}
