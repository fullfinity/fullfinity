# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from ._permissions import refresh_permissions


class FkGroupImpliedGroup(Model):
    """Junction table for Group implied_groups (self-referential M2M)."""

    _verbose_name = "Group Implied Group"
    _table_name = "fkgroupimpliedgroup"

    group = ManyToOne("Group", related_name="implied_group_links", on_delete="CASCADE")
    implied_group = ManyToOne("Group", related_name="implying_group_links", on_delete="CASCADE")


class Group(Model):
    _verbose_name = "User Group"
    _track = True
    _table_name = "sysgroup"
    name = Char(max_length=255, index=True, required=True, translate=True)
    category = Char(max_length=255, translate=True, searchable=True)
    description = Text(
        description="Description",
        hint="Plain-language summary of what this group grants — the rights and actions "
        "it allows. Shown on an info tooltip beside the group in the access picker so an "
        "admin can tell the access levels apart.",
    )
    module = Char(max_length=255, description="Module")
    exclusive = Boolean(
        default=True,
        description="Exclusive",
        hint="If false, group can be selected independently (switch). If true (default), groups in same category are mutually exclusive (radio).",
    )
    # Carried by every group in the category, because a category is not a record — it is a
    # label repeated on the groups that share it. The access picker reads it off the options
    # it already fetched, so nothing has to name the category in code: naming it would be a
    # bug in any case, since `category` is translated and would stop matching in French.
    category_required = Boolean(
        default=False,
        description="Mandatory Category",
        hint="Every user must hold one group from this category — the access picker offers "
        "no 'No Access' option for it, and a user saved without one is refused. Set it on "
        "every group in the category.",
    )
    implied_groups = ManyToMany(
        "Group",
        through="FkGroupImpliedGroup",
        through_fields=("group", "implied_group"),
        related_name="implying_groups",
        description="Implied Groups",
    )
    users_count_display = Char(
        description="Users Count", max_length=45, calculate="get_users_count_display", store=False
    )
    implied_groups_flat = JSON(
        calculate="compute_implied_groups_flat", store=False, description="All implied groups (recursive)"
    )

    async def get_display_name(self) -> str:
        for record in self:
            record.display_name = f"{record.category} / {record.name}"

    @Model.calculate("users")
    async def get_users_count_display(self) -> int:
        """Get users count using efficient COUNT query instead of fetching all users."""
        for record in self:
            if record.id:
                # Count via the through table (FkUserGroup) for efficiency
                FkUserGroup = get_model("FkUserGroup")
                count = await FkUserGroup.filter(group__id__eq=record.id).count()
                record.users_count_display = f"{count} Users"
            else:
                record.users_count_display = "0 Users"

    @Model.calculate("implied_groups")
    async def compute_implied_groups_flat(self):
        """Recursively expand implied_groups chain."""
        for record in self:
            result = []
            seen = set()
            await record._expand_implied_groups(record, result, seen)
            record.implied_groups_flat = result

    async def _expand_implied_groups(self, group, result, seen):
        """Helper to recursively traverse implied groups."""
        if group.id in seen:
            return
        seen.add(group.id)
        await group.fetch_related("implied_groups")
        for implied in group.implied_groups or []:
            result.append(
                {"id": implied.id, "name": implied.name, "identifier": implied.identifier, "category": implied.category}
            )
            await self._expand_implied_groups(implied, result, seen)

    async def update(cls, records, **vals):
        FkGIG = get_model("FkGroupImpliedGroup")

        async def _implied_ids_for(record):
            links = (
                await FkGIG.filter(
                    group__id__eq=record.id,
                )
                .prefetch_related("implied_group")
                .all()
            )
            return frozenset(link.implied_group.id for link in links if link.implied_group)

        FkUserGroup = get_model("FkUserGroup")

        async def _holder_ids(record):
            links = await FkUserGroup.filter(group__id__eq=record.id).all()
            return {link.user_id for link in links}

        # Snapshot implied_groups AND membership before the write so we can (a) tell a real
        # change from a no-op re-save and (b) reach users who were REMOVED from the group —
        # they no longer hold it, so a post-update holder query alone would miss them.
        old_implied = {}
        holders_before = {}
        if "implied_groups" in vals:
            for record in records:
                old_implied[record.id] = await _implied_ids_for(record)
        if "users" in vals:
            for record in records:
                holders_before[record.id] = await _holder_ids(record)

        result = await super().update(records, **vals)

        # If users or implied_groups changed, refresh permissions for exactly the affected
        # users (union of who held the group before and after the change) — never a blanket
        # broadcast to every connected client.
        affected_dbs = set()
        affected_users = set()
        if "users" in vals:
            for record in records:
                before = holders_before.get(record.id, set())
                after = await _holder_ids(record)
                if before != after:
                    affected_users |= before | after
                    affected_dbs.add(record.db_name)
        elif "implied_groups" in vals:
            for record in records:
                new_implied = await _implied_ids_for(record)
                if old_implied.get(record.id) != new_implied:
                    await record._sync_implied_groups_for_all_users()
                    affected_users |= await _holder_ids(record)
                    affected_dbs.add(record.db_name)

        for db_name in affected_dbs:
            await refresh_permissions(db_name, user_ids=affected_users)

        return result

    async def _sync_implied_groups_for_all_users(self):
        """
        Sync implied groups for all users who have this group.
        Called when implied_groups of this group changes.
        """
        env = env_ctx.get()
        User = get_model("User")

        # Find all users who have this group (directly or via implication)
        await self.fetch_related("users")
        if self.users:
            for user in self.users:
                await user.sync_implied_groups()

    async def name_search(cls, term=None, limit=5, filters=None, operator="icontains"):
        # What a term matches is declared on the fields (name, category). Here only the
        # options' hierarchy is filled in: the GroupAccessManager sorts exclusive groups by it.
        instances = await super().name_search(term=term, limit=limit, filters=filters, operator=operator)
        for instance in instances:
            await instance.compute_implied_groups_flat()
        return instances

