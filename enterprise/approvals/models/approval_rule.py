# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
import json
from datetime import date, datetime, time
from decimal import Decimal

from fullfinity.engine.base import *


class FkApprovalLevelGroup(Model):
    """Junction table for ApprovalLevel approver_groups."""

    _verbose_name = "Approval Level Group"

    level = ManyToOne("ApprovalLevel", related_name="level_groups", on_delete="CASCADE")
    group = ManyToOne("Group", related_name="approval_levels", on_delete="CASCADE")


class FkApprovalLevelUser(Model):
    """Junction table for ApprovalLevel approver_users."""

    _verbose_name = "Approval Level User"

    level = ManyToOne("ApprovalLevel", related_name="level_users", on_delete="CASCADE")
    user = ManyToOne("User", related_name="approval_levels", on_delete="CASCADE")


class ApprovalLevel(Model):
    """Defines each level in the approval chain."""

    _verbose_name = "Approval Level"
    _order_by = ["sequence ASC"]

    rule = ManyToOne(
        "ApprovalRule",
        related_name="levels",
        on_delete="CASCADE",
        required=True,
        description="Approval Rule",
    )
    sequence = Integer(default=10, description="Sequence", required=True)
    name = Char(max_length=255, required=True, description="Level Name")
    approver_groups = ManyToMany(
        "Group",
        through="FkApprovalLevelGroup",
        through_fields=("level", "group"),
        related_name="approver_for_levels",
        description="Approver Groups",
    )
    approver_users = ManyToMany(
        "User",
        through="FkApprovalLevelUser",
        through_fields=("level", "user"),
        related_name="approver_for_levels",
        description="Approver Users",
        filter="Q(groups__identifier='core_internal')",
    )
    # Mirror of the rule's model, so the Approver Field picker knows whose fields to offer
    # (it reads a sibling field). Resolves from the rule on load and, for a new level row,
    # from the parent context passed to Model.new(). Never edited.
    model = ManyToOne(
        "ModelRegistry",
        related_name="+",
        on_delete="SET NULL",
        related_field="rule__model",
        store=False,
        description="Model",
    )
    approver_field = Char(
        max_length=255,
        description="Approver Field",
        hint="The person on the record who approves: a user, or a contact whose user approves.",
    )
    min_approvals = Integer(
        default=1,
        description="Minimum Approvals",
        hint="Minimum number of approvals needed at this level",
    )
    require_all = Boolean(
        default=False,
        description="Require All Approvers",
        hint="If checked, ALL eligible approvers must approve",
    )

    async def create(cls, records):
        result = await super().create(records)
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(result)
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(records, only_fields=set(vals))
        return result

    @Model.validate("approver_field")
    async def validate_approver_field(self):
        """The Approver Field must be a relation to a User or a Contact. Anything else names
        nobody, so the level silently had no approver from the record. (That the field exists
        at all is the reference check's.)"""
        for level in self:
            if not level.approver_field:
                continue
            await level.fetch_related("rule")
            await level.rule.fetch_related("model")
            if level.rule.model is None:
                continue
            field = get_model(level.rule.model.model).get_fields().get(level.approver_field)
            if field is None:
                continue
            if not (isinstance(field, (ManyToOne, OneToOne)) and field.related_model in ("User", "Contact")):
                raise ValidationError(t("The Approver Field must point at a user or a contact."))

    async def get_display_name(self) -> str:
        for record in self:
            record.display_name = f"{record.name} (Level {record.sequence})"

    async def get_eligible_approvers(self, record=None):
        """
        Get all users eligible to approve at this level.
        Returns a list of User instances.
        """
        User = get_model("User")
        approvers = set()

        # Get users from approver_groups
        await self.fetch_related("approver_groups")
        if self.approver_groups:
            for group in self.approver_groups:
                await group.fetch_related("users")
                if group.users:
                    for user in group.users:
                        approvers.add(user.id)

        # Get directly assigned approver_users
        await self.fetch_related("approver_users")
        if self.approver_users:
            for user in self.approver_users:
                approvers.add(user.id)

        # Resolve a per-record approver from a single relation field on the record.
        if self.approver_field and record:
            await record.fetch_related(self.approver_field)
            # dynamic: approver_field is a user-configured field NAME on the rule's
            # target model (the model is chosen per-rule), so the attribute genuinely
            # isn't known until runtime — the one place a dynamic lookup is unavoidable.
            value = getattr(record, self.approver_field, None)
            if isinstance(value, Model):
                # A User points at the approver directly; a Contact via its linked user.
                if value.__class__.__name__ == "User":
                    approvers.add(value.id)
                elif value.__class__.__name__ == "Contact":
                    await value.fetch_related("user")
                    if value.user:
                        approvers.add(value.user.id)

        # Fetch actual user objects
        if approvers:
            return await User.filter(id__in=list(approvers)).all()
        return []


def _condition_fields(trigger_condition) -> set:
    """The record's own fields a trigger condition reads — the first segment of each
    condition's path (`partner.country` reads `partner`)."""
    found = set()
    if not isinstance(trigger_condition, dict):
        return found
    if trigger_condition.get("type") == "group":
        for condition in trigger_condition.get("conditions") or []:
            found |= _condition_fields(condition)
        return found
    path = trigger_condition.get("field") or ""
    head = path.split(".")[0].split("__")[0]
    if head:
        found.add(head)
    return found


def _comparable(value):
    """A field value reduced to what an approval is about, in a JSON-stable shape: a
    related record is its id (renaming the partner is not a change to this record), a
    collection is its sorted ids, a date its ISO text."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Model):
        return value.id
    if isinstance(value, (list, tuple, set)):
        return sorted((_comparable(v) for v in value), key=lambda v: json.dumps(v, default=str))
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return json.loads(json.dumps(value, sort_keys=True, default=str))
    return str(value)


def _trigger_is_match_all(trigger_condition) -> bool:
    """A trigger with no configured conditions matches every record of the model.

    Covers both an absent/empty trigger (``{}``/``None``) and the value the visual
    filter builder emits when opened but left empty:
    ``{"type": "group", "match": "ALL"|"ANY", "conditions": []}``. A nested
    condition or non-empty group is NOT match-all — it must be evaluated normally.
    """
    if not trigger_condition:
        return True
    if not isinstance(trigger_condition, dict):
        return False
    if trigger_condition.get("type") == "group":
        return not trigger_condition.get("conditions")
    return False


class ApprovalRule(Model):
    """Configures when and how approvals are triggered."""

    _verbose_name = "Approval Rule"
    _collaborate = True
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(max_length=255, required=True, index=True, description="Rule Name")
    sequence = Integer(default=10, description="Sequence")
    model = ManyToOne(
        "ModelRegistry",
        related_name="approval_rules",
        required=True,
        on_delete="CASCADE",
        description="Model",
        filter="Q(is_through_table=False)",
    )
    trigger_condition = JSON(
        default={},
        description="Trigger Condition",
        hint="Visual filter builder condition that triggers this approval rule. Leave empty to require approval for every record of this model.",
    )
    blocking_actions = JSON(
        default=[],
        description="Blocking Actions",
        hint="List of action method names to block while pending approval (e.g., ['action_post', 'action_confirm'])",
    )
    block_edit = Boolean(
        default=False,
        description="Block Editing",
        hint="Block editing while pending approval (except for approvers at current level)",
    )
    allow_requestor_edit = Boolean(
        default=False,
        description="Allow Requestor Edit",
        hint="Allow the person who triggered the approval to edit during pending approval",
    )
    allow_requestor_cancel = Boolean(
        default=True,
        description="Allow Requestor Cancel",
        hint="Allow the person who triggered the approval to cancel the request",
    )
    reapproval_fields = JSON(
        default=[],
        description="Re-Approve When Changed",
        hint="Once a record is approved, editing it needs approving again only when a "
        "field the trigger condition checks, or one of these, changes.",
    )
    company = ManyToOne(
        "Company",
        related_name="approval_rules",
        on_delete="CASCADE",
        description="Company",
        hint="Leave empty to apply to all companies",
    )
    active = Boolean(default=True, description="Active")

    # Computed fields
    levels_count = Integer(
        aggregate=Count("levels"),
        store=False,
        description="Levels",
    )
    model_name = Char(
        max_length=255,
        calculate="compute_model_name",
        store=False,
        description="Model Name",
    )

    async def create(cls, records):
        result = await super().create(records)
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(result)
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        from fullfinity.engine.reference_surfaces import check_references_on_save
        await check_references_on_save(records, only_fields=set(vals))
        return result


    @Model.calculate("model")
    async def compute_model_name(self):
        for record in self:
            if record.model:
                record.model_name = record.model.display_name or record.model.model
            else:
                record.model_name = ""

    async def check_applies(self, record) -> bool:
        """
        Check if this rule's trigger condition matches the given record.
        Returns True if the approval should be triggered.
        """
        # Company scope is an independent gate: a company-specific rule never
        # applies to another company's record, regardless of the trigger filter.
        if self.company:
            if "company" in record._fields:
                await record.fetch_related("company")
                if record.company and record.company.id != self.company.id:
                    return False

        # An empty trigger condition means "no narrowing filter" — the rule
        # applies to EVERY record of its model. This is the natural reading of a
        # rule that gates an action (blocking_actions) without a condition ("all
        # sales orders need approval to confirm"), and mirrors how automation
        # rules treat an empty condition as match-all. Without this, such a rule
        # would silently never fire: evaluate_filter_group() returns False for a
        # group with no conditions, so no ApprovalRequest is ever created and the
        # blocked action sails through ungated.
        if _trigger_is_match_all(self.trigger_condition):
            return True

        # Convert FilterGroup JSON to Q expression and evaluate
        from fullfinity.engine.filter_utils import evaluate_filter_group

        return await evaluate_filter_group(self.trigger_condition, record)

    def material_fields(self) -> list:
        """The fields an approval under this rule is about: the ones its trigger condition
        checks, plus the ones listed in Re-Approve When Changed. Changing any of them after
        approval needs a new approval; changing anything else does not."""
        listed = {name for name in (self.reapproval_fields or []) if name}
        return sorted(listed | _condition_fields(self.trigger_condition))

    async def material_snapshot(self, record) -> dict:
        """The record's material field values as they stand now, in a comparable shape —
        stored on a request when it is approved, and compared on every later save."""
        names = [n for n in self.material_fields() if n in type(record).get_fields()]
        if not names:
            return {}
        fresh = await type(record).filter(id=record.id).include_archived().first()
        if fresh is None:
            return {}
        fields = type(fresh).get_fields()
        relations = [n for n in names
                     if isinstance(fields[n], (ManyToOne, OneToOne, OneToMany, ManyToMany))]
        if relations:
            await fresh.fetch_related(*relations)
        # dynamic: the names are user-configured fields of the rule's target model (chosen
        # per rule), so the attribute is genuinely unknown until runtime — as approver_field.
        return {name: _comparable(getattr(fresh, name, None)) for name in names}

    async def approval_still_stands(self, record, approved_values) -> bool:
        """Whether an approval granted with `approved_values` still covers the record as it
        is now. A field added to the rule after the approval was granted has no approved
        value to compare against, so it is not counted against that approval."""
        if approved_values is None:
            return False
        now = await self.material_snapshot(record)
        return all(now[name] == approved_values[name] for name in now if name in approved_values)

    async def get_first_level(self):
        """Get the first approval level (lowest sequence)."""
        await self.fetch_related("levels")
        if self.levels:
            sorted_levels = sorted(self.levels, key=lambda x: x.sequence)
            return sorted_levels[0] if sorted_levels else None
        return None
