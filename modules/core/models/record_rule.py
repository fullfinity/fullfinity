# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from ._permissions import refresh_permissions


async def _rule_group_ids(rule_id):
    """Group ids a record rule is scoped to (empty ⇒ the rule is global / applies to all)."""
    FkRuleGroup = get_model("FkRuleGroup")
    links = await FkRuleGroup.filter(record_rule__id__eq=rule_id).all()
    return {link.group_id for link in links}


async def _notify_rule_change(records, groups_before=None):
    """Refresh permissions for the users a record-rule change affects.

    A rule scoped to groups refreshes just those groups' holders — union'd with the rule's
    pre-change groups (passed in) so a group reassignment or deletion also reaches users who
    are no longer in scope. A rule with NO groups is never loaded (rules reach a user only
    through a group), but a rule just stripped of its groups changed what its old holders
    see, so it refreshes every client to be safe. Batched per db.
    """
    # db_name -> {"groups": set(group_id), "global": bool}
    agg = {}
    for record in records:
        entry = agg.setdefault(record.db_name, {"groups": set(), "global": False})
        gids = set(await _rule_group_ids(record.id))
        if groups_before:
            gids |= groups_before.get(record.id, set())
        if gids:
            entry["groups"] |= gids
        else:
            entry["global"] = True
    for db_name, entry in agg.items():
        if entry["global"]:
            await refresh_permissions(db_name, broadcast=True)
        else:
            await refresh_permissions(db_name, group_ids=list(entry["groups"]))


class RecordRule(Model):
    _verbose_name = "Record Rule"
    _name_field = "name"

    name = Char(max_length=255, description="Name")
    model = Char(max_length=255, required=True)
    groups = ManyToMany("Group", related_name="record_rules", through="FkRuleGroup")
    create_perm = Boolean(default=False)
    read_perm = Boolean(default=False)
    write_perm = Boolean(default=False)
    delete_perm = Boolean(default=False)
    rule = Text()
    module = Char(max_length=255, description="Module")

    async def create(cls, records):
        result = await super().create(records)
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(result)
        await _notify_rule_change(result)
        return result

    async def update(cls, records, **vals):
        # Snapshot the rule's groups before the write so a group change/removal still reaches
        # users who fall out of scope.
        groups_before = {record.id: set(await _rule_group_ids(record.id)) for record in records}
        result = await super().update(records, **vals)
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(records, only_fields=set(vals))
        await _notify_rule_change(records, groups_before=groups_before)
        return result

    async def delete(cls, records):
        # Groups are gone (CASCADE) after delete — capture holders first.
        groups_before = {record.id: set(await _rule_group_ids(record.id)) for record in records}
        result = await super().delete(records)
        await _notify_rule_change(records, groups_before=groups_before)
        return result


class FkRuleGroup(Model):
    record_rule = ManyToOne("RecordRule", related_name="rule_groups", on_delete="CASCADE")
    group = ManyToOne("Group", related_name="group_rules", on_delete="CASCADE")
