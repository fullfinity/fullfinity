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
    )
    approver_field = Char(
        max_length=255,
        description="Approver Field",
        hint="Field path on the record that points to the approver (e.g., 'manager' or 'sales_rep')",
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

    async def get_display_name(self) -> str:
        self.display_name = f"{self.name} (Level {self.sequence})"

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

        # Get approver from dynamic field on record
        if self.approver_field and record:
            field_parts = self.approver_field.split(".")
            value = record
            for part in field_parts:
                if value is None:
                    break
                if isinstance(value, Model):
                    await value.fetch_related(part)
                # dynamic: part is a segment of a user-configured dotted field path,
                # so the attribute name genuinely isn't known until runtime.
                value = getattr(value, part, None)

            if value:
                # Could be a User or a Contact with a user
                if isinstance(value, Model):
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
    )
    trigger_condition = JSON(
        default={},
        description="Trigger Condition",
        hint="Visual filter builder condition that triggers this approval rule",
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
        calculate="compute_levels_count",
        store=False,
        description="Levels",
    )
    model_name = Char(
        max_length=255,
        calculate="compute_model_name",
        store=False,
        description="Model Name",
    )

    @Model.calculate("levels")
    async def compute_levels_count(self):
        await self.fetch_related("levels")
        self.levels_count = len(self.levels) if self.levels else 0

    @Model.calculate("model")
    async def compute_model_name(self):
        if self.model:
            await self.fetch_related("model")
            self.model_name = self.model.display_name or self.model.model
        else:
            self.model_name = ""

    async def check_applies(self, record) -> bool:
        """
        Check if this rule's trigger condition matches the given record.
        Returns True if the approval should be triggered.
        """
        if not self.trigger_condition:
            return False

        # Check company scope
        if self.company:
            if "company" in record._fields:
                await record.fetch_related("company")
                if record.company and record.company.id != self.company.id:
                    return False

        # Convert FilterGroup JSON to Q expression and evaluate
        from fullfinity.engine.filter_utils import evaluate_filter_group

        return await evaluate_filter_group(self.trigger_condition, record)

    async def get_first_level(self):
        """Get the first approval level (lowest sequence)."""
        await self.fetch_related("levels")
        if self.levels:
            sorted_levels = sorted(self.levels, key=lambda x: x.sequence)
            return sorted_levels[0] if sorted_levels else None
        return None
