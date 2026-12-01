# SPDX-License-Identifier: Apache-2.0
"""Maintenance–Inventory bridge data migrations — hooks referenced by `data` ledger entries."""


async def parts_warehouse_per_company(env):
    """`data` hook: the Parts Warehouse setting becomes per-company.

    It was stored once for the whole database, so a second company could not choose its own
    warehouse (and one company's warehouse was offered as every company's). It is now
    company-scoped. A value saved under the old storage is carried over as the shared
    fallback every company reads until it saves its own, then the old row is removed — so a
    configured warehouse does not silently revert. Idempotent: a second run finds no rows.
    """
    from fullfinity.engine.base import get_model

    key = "maintenance_default_warehouse"
    Params = get_model("Params")
    CompanyConfig = get_model("CompanyConfig")
    for row in await Params.filter(name=key).all():
        raw = (row.value or "").strip()
        if raw.isdigit() and await CompanyConfig.get_value(key, None) is None:
            await CompanyConfig.set_value(key, int(raw), None)
        await row.delete()
