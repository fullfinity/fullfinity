# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class Params(Model):
    _verbose_name = "Params"
    name = Char(max_length=255, index=True, description="Name", required=True)
    value = Char(max_length=255, description="Value")

    async def create(cls, records):
        result = await super().create(records)
        from fullfinity.engine.ormcache import params_cache

        params_cache.invalidate()

        # A setting can gate what a screen shows (`visible_setting` on a menu, a field or a
        # settings row is resolved per request against these values), so the browsers must
        # stop reusing the payloads they cached under the previous configuration.
        from fullfinity.engine.cache_version import bump_ui_metadata_version

        await bump_ui_metadata_version()
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        from fullfinity.engine.ormcache import params_cache

        params_cache.invalidate()

        # A setting can gate what a screen shows (`visible_setting` on a menu, a field or a
        # settings row is resolved per request against these values), so the browsers must
        # stop reusing the payloads they cached under the previous configuration.
        from fullfinity.engine.cache_version import bump_ui_metadata_version

        await bump_ui_metadata_version()
        return result

    async def delete(cls, records):
        result = await super().delete(records)
        from fullfinity.engine.ormcache import params_cache

        params_cache.invalidate()

        # A setting can gate what a screen shows (`visible_setting` on a menu, a field or a
        # settings row is resolved per request against these values), so the browsers must
        # stop reusing the payloads they cached under the previous configuration.
        from fullfinity.engine.cache_version import bump_ui_metadata_version

        await bump_ui_metadata_version()
        return result
