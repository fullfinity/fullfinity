# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from ._permissions import refresh_permissions


class ModelAccess(Model):
    _verbose_name = "Access Right"
    name = Char(max_length=255, index=True, required=True)
    model = ManyToOne(
        "ModelRegistry",
        related_name="access_rights",
        on_delete="CASCADE",
        # A junction table is reached only through the relation that owns it, and is
        # governed by the access rights on the two models it joins.
        filter="Q(is_through_table=False)",
    )
    read_perm = Boolean()
    write_perm = Boolean()
    create_perm = Boolean()
    delete_perm = Boolean()
    group = ManyToOne("Group", related_name="access_rights", on_delete="CASCADE")
    module = Char(max_length=255, description="Module")

    # An access right IS a permission — creating, retuning, or removing one changes what the
    # holders of its group may do, so each mutation refreshes exactly those holders' tabs.
    # A group-less (global) ACL falls back to a broadcast via refresh_permissions.

    async def create(cls, records):
        result = await super().create(records)
        by_db = {}
        for record in result:
            by_db.setdefault(record.db_name, set())
            if record.group_id:
                by_db[record.db_name].add(record.group_id)
        for db_name, group_ids in by_db.items():
            await refresh_permissions(db_name, group_ids=list(group_ids))
        return result

    async def update(cls, records, **vals):
        # Capture the pre-write group so a reassignment refreshes the OLD holders too.
        by_db = {}
        for record in records:
            by_db.setdefault(record.db_name, set())
            if record.group_id:
                by_db[record.db_name].add(record.group_id)

        result = await super().update(records, **vals)

        for record in records:
            if record.group_id:
                by_db[record.db_name].add(record.group_id)
        for db_name, group_ids in by_db.items():
            await refresh_permissions(db_name, group_ids=list(group_ids))
        return result

    async def delete(cls, records):
        by_db = {}
        for record in records:
            by_db.setdefault(record.db_name, set())
            if record.group_id:
                by_db[record.db_name].add(record.group_id)
        result = await super().delete(records)
        for db_name, group_ids in by_db.items():
            await refresh_permissions(db_name, group_ids=list(group_ids))
        return result
