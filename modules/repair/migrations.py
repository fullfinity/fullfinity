# SPDX-License-Identifier: Apache-2.0
"""Repair data migrations — hooks referenced by `complex`/`data` ledger entries."""


async def repair_tag_color_to_hex(env):
    """`complex` hook for RepairTag.color: INTEGER palette index -> VARCHAR hex.

    A tag colour is a swatch from the tag palette; it was stored as the swatch's POSITION
    and is now its hex, so the tag's own form can edit it with `ColorInput` like every other
    colour field. The engine helper carries the index -> hex map and the type guard.
    """
    from fullfinity.engine.migration_helpers import retype_palette_index_to_hex

    await retype_palette_index_to_hex(env, "RepairTag", "color")


async def repair_settings_per_company(env):
    """`data` hook: the two Repairs settings become per-company.

    `Default Repair Warehouse` and `Bill Labor by Default` were stored once for the whole
    database, so a second company could neither choose its own warehouse nor its own labor
    policy (and a warehouse belonging to one company was offered as every company's default).
    They are now company-scoped. A value saved under the old storage is carried over as the
    shared fallback every company reads until it saves its own, then the old row is removed —
    so nobody's configured setting silently reverts. Idempotent: a second run finds no rows.
    """
    from fullfinity.engine.base import get_model

    def warehouse_id(raw):
        return int(raw) if raw and raw.strip().isdigit() else None

    def flag(raw):
        return None if raw is None else raw.strip().lower() == "true"

    Params = get_model("Params")
    CompanyConfig = get_model("CompanyConfig")
    for key, parse in (("repair_default_warehouse", warehouse_id), ("repair_invoice_labor", flag)):
        for row in await Params.filter(name=key).all():
            value = parse(row.value)
            if value is not None and await CompanyConfig.get_value(key, None) is None:
                await CompanyConfig.set_value(key, value, None)
            await row.delete()
