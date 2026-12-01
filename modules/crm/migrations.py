# SPDX-License-Identifier: Apache-2.0
"""CRM data migrations — hooks referenced by `complex`/`data` ledger entries."""


async def crm_tag_color_to_hex(env):
    """`complex` hook for CrmTag.color: INTEGER palette index -> VARCHAR hex.

    A tag colour is a swatch from the tag palette; it was stored as the swatch's POSITION
    and is now its hex, so the tag's own form can edit it with `ColorInput` like every other
    colour field. The engine helper carries the index -> hex map and the type guard.
    """
    from fullfinity.engine.migration_helpers import retype_palette_index_to_hex

    await retype_palette_index_to_hex(env, "CrmTag", "color")
