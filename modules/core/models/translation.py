# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class Translation(Model):
    _verbose_name = "Translation"
    _name_field = "key"
    _table_name = "systranslation"
    _order_by = ["key ASC"]
    _unique_together = [("language", "key")]

    language = ManyToOne(
        "Language",
        related_name="translations",
        on_delete="CASCADE",
        required=True,
        index=True,
    )
    # Text, not Char(255). The English source text IS the key in this system, and UI text
    # is not bounded by any number we get to choose — 59 shipped strings are longer than
    # 255 characters (the longest is 510). Under the old column, enabling a language whose
    # catalog contained one failed the whole load with "Translation key: cannot be longer
    # than 255 characters", so those languages could not be switched on at all.
    #
    # Still indexed, and still half of `_unique_together` below: Postgres indexes text
    # fine up to ~2704 bytes per entry, comfortably above the longest string here.
    key = Text(required=True, index=True, description="Translation key")
    source = Text(description="Source text (English)")
    value = Text(description="Translated text")
    module = Char(max_length=100, index=True, description="Source module")

    async def create(cls, records):
        result = await super().create(records)
        from fullfinity.engine.ormcache import translation_cache

        translation_cache.invalidate()
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        from fullfinity.engine.ormcache import translation_cache

        translation_cache.invalidate()
        return result

    async def delete(cls, records):
        result = await super().delete(records)
        from fullfinity.engine.ormcache import translation_cache

        translation_cache.invalidate()
        return result
