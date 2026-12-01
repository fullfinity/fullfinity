# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Field Service data migrations — hooks referenced by `complex`/`data` ledger entries."""


async def field_service_tag_color_to_hex(env):
    """`complex` hook for FieldServiceTag.color: INTEGER palette index -> VARCHAR hex.

    A tag colour is a swatch from the tag palette; it was stored as the swatch's POSITION
    and is now its hex, so the tag's own form can edit it with `ColorInput` like every other
    colour field. The engine helper carries the index -> hex map and the type guard.
    """
    from fullfinity.engine.migration_helpers import retype_palette_index_to_hex

    await retype_palette_index_to_hex(env, "FieldServiceTag", "color")


async def field_service_team_color_to_hex(env):
    """`complex` hook for FieldServiceTeam.color: INTEGER palette index -> VARCHAR hex.

    A tag colour is a swatch from the tag palette; it was stored as the swatch's POSITION
    and is now its hex, so the tag's own form can edit it with `ColorInput` like every other
    colour field. The engine helper carries the index -> hex map and the type guard.
    """
    from fullfinity.engine.migration_helpers import retype_palette_index_to_hex

    await retype_palette_index_to_hex(env, "FieldServiceTeam", "color")
