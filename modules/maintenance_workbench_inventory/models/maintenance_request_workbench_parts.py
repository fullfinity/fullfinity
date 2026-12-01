# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class MaintenanceRequestWorkbenchParts(Model):
    """Ties the offline Workbench into spare-parts consumption.

    Present ONLY when both the Workbench (offline client) and the parts bridge (stock-backed
    part lines) are installed, so it is the one place that knows about both. It declares the
    Workbench's ``parts`` ``type: list`` collection and ships the offline catalog — no new
    fields, no new endpoints. Parts are consumed from stock when the request closes (the parts
    bridge's stage hook). See engine/fielddeck.py for the generic apply/serialize.
    """

    __inherit__ = "MaintenanceRequest"

    # The `parts` capture creates MaintenancePartLine rows; `_fielddeck_derive` fills the
    # server-trusted cost/uom/description. Composes onto MaintenanceRequest via MRO.
    _fielddeck_lists = {
        "parts": {
            "model": "MaintenancePartLine",
            "parent_field": "request",
            "source_field": "part_lines",
            "payload_fields": ["description", "quantity", "move_done"],
        },
    }

    # ------------------------------------------------------------ bootstrap catalogs
    async def _kiosk_bootstrap_extras(cls):
        """Ship the offline spare-parts catalogs so the client `parts` list node shows and can
        add parts with no connection."""
        return {"catalogs": await cls._parts_catalogs()}

    async def _parts_catalogs(cls):
        """Offline catalogs for the parts ``type: list`` node: ``products`` (pickable variants)
        and ``lots`` (their lots/serials). Each entry carries a ``group`` (the product id) so
        the lot combo filters to the chosen product; a serial variant pins ``fixed_qty: 1``."""
        ProductVariant = get_model("ProductVariant")
        variants = (
            # Kits are excluded: a technician picks real parts off a shelf, and a bundle
            # that only explodes at delivery has no unit to hand over.
            await ProductVariant.filter(
                Q(active=True) & Q(product__track_inventory=True) & Q(product__is_kit=False)
            )
            .prefetch_related("product", "attribute_values")
            .order_by("id ASC")
            .limit(2000)
            .all()
        )
        products = []
        tracked_product_ids = []
        for v in variants:
            prod = v.product
            if not prod:
                continue
            # get_display_name() POPULATES a field and returns None, so build the label inline.
            name = prod.name or f"#{v.id}"
            if v.attribute_values:
                values = ", ".join(av.name for av in v.attribute_values if av.name)
                if values:
                    name = f"{prod.name} ({values})"
            entry = {"id": v.id, "name": name, "group": prod.id}
            if prod.tracking == "Serial":
                entry["fixed_qty"] = 1
            products.append(entry)
            if prod.tracking in ("Lot", "Serial"):
                tracked_product_ids.append(prod.id)
        return {"products": products, "lots": await cls._lots_catalog(tracked_product_ids)}

    async def _lots_catalog(cls, product_ids):
        """Flat lots/serials list for the parts picker, each keyed by ``group`` (its product id).
        Company isolation is applied automatically to the Lot read."""
        ids = list({pid for pid in product_ids if pid})
        if not ids:
            return []
        Lot = get_model("Lot")
        lots = await Lot.filter(Q(product__in=ids)).order_by("name ASC").all()
        return [{"id": lot.id, "name": lot.name, "group": lot.product_id} for lot in lots]

    # ------------------------------------------------------------ derive (server-trusted)
    async def _fielddeck_derive(self, key, vals):
        """Fill cost, UoM and a composed description for a captured parts row; enforce the
        tracked-lot rule. Never trust a client cost/label. Returns None to skip an unknown
        variant."""
        if key != "parts":
            return vals
        variant_id = vals.get("product_variant")
        lot_id = vals.get("lot")
        variant = await get_model("ProductVariant").filter(id=variant_id).first() if variant_id else None
        if not variant:
            return None
        await variant.fetch_related("product", "product__uom")
        product = variant.product
        # A tracked part must name a lot before it's recorded — the client blocks this, but a
        # bypassed/offline-synced patch reaches here. Fail clearly rather than with a cryptic
        # stock-move error at close.
        if not lot_id and product and product.tracking in ("Lot", "Serial"):
            raise UserError(t(
                "'{name}' is lot/serial tracked — a lot or serial must be selected before recording it.",
                name=product.name,
            ))
        vals.setdefault("uom", product.uom_id if product else None)
        vals.setdefault("unit_cost", (await variant.get_cost_price()) or 0.0)
        desc = (product.name if product else "") or f"#{variant_id}"
        if lot_id:
            lot = await get_model("Lot").filter(id=lot_id).first()
            if lot:
                desc = f"{desc} — {lot.name}"
        vals["description"] = desc  # overwrite any client-sent optimistic label — never trust it
        return vals
