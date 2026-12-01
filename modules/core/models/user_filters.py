# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class UserFilter(Model):
    _verbose_name = "Saved Filter"
    name = Char(max_length=255, required=True)
    model = ManyToOne("ModelRegistry", related_name="user_filters", on_delete="CASCADE")
    user = ManyToOne(
        "User",
        related_name="filters",
        default=lambda self: get_current_user(self),
        on_delete="CASCADE",
        description="User",
    )
    shared = Boolean(
        description="Share with all users",
    )
    default = Boolean(
        description="Use as default",
    )
    arch = JSON(description="Architecture")

    async def create(cls, records):
        result = await super().create(records)
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(result)

        # These rows are carried in the composed action payload the browser caches by the
        # UI-metadata version; a change that skipped this would go unseen until a deploy.
        from fullfinity.engine.cache_version import bump_ui_metadata_version

        await bump_ui_metadata_version()
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(records, only_fields=set(vals))

        # These rows are carried in the composed action payload the browser caches by the
        # UI-metadata version; a change that skipped this would go unseen until a deploy.
        from fullfinity.engine.cache_version import bump_ui_metadata_version

        await bump_ui_metadata_version()
        return result
