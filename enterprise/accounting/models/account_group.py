# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

# A group is anchored on account TYPE — the reliable, required, code-agnostic signal —
# never on account code, because customers don't follow numbering conventions. The
# vocabulary is the Account model's own, imported rather than copied so the two can't drift.
from fullfinity.modules.invoicing.models._ledger import ACCOUNT_TYPES


class AccountGroup(Model):
    """A reporting grouping of accounts, used by configurable financial reports.

    Membership resolves to the UNION of:
    - accounts whose `type` is in this group's `types` (the automatic, type-backed
      anchor — works for any chart of accounts, no per-account setup),
    - accounts explicitly listed in `accounts` (finer grouping than type can express),
    - the membership of all descendant groups (the hierarchy rolls up).

    Codes carry no structural weight. Standard groups ship as `is_system` seed data
    (deletion blocked by the ORM `_system_protected` guard); customers add their own.
    """

    _verbose_name = "Account Group"
    _name_field = "name"
    _order_by = ["sequence ASC", "name ASC"]

    # Opt into the hierarchy primitive — auto-maintained indexed `parent_path` + cycle
    # guard. Descendant rollup: Q(parent_path__startswith=<node>.parent_path).
    _parent_field = "parent"

    name = Char(max_length=255, required=True, description="Group Name", translate=True)
    code = Char(
        max_length=64,
        description="Code",
        hint="Optional handle; report lines may target a group by code.",
    )
    parent = ManyToOne(
        "AccountGroup",
        related_name="children",
        on_delete="SET NULL",
        description="Parent Group",
    )
    sequence = Integer(default=10, description="Sequence")
    company = ManyToOne(
        "Company",
        related_name="account_groups",
        on_delete="CASCADE",
        description="Company",
        hint="Leave blank to share the group across all companies.",
    )

    # Type-backed membership — the reliable anchor. Stored as a JSON list of type
    # strings (each must be one of ACCOUNT_TYPES); an account belongs to the group
    # when its `type` is in this list.
    types = JSON(
        description="Account Types",
        hint="Accounts of these types belong to the group (the code-agnostic anchor).",
    )

    # Explicit membership for grouping finer than `type` can express (bulk multi-select).
    accounts = ManyToMany(
        "Account",
        through="FkAccountGroupAccount",
        related_name="account_groups",
        description="Extra Accounts",
        hint="Specific accounts to include beyond the type-backed match.",
    )

    is_system = Boolean(
        default=False,
        description="System Group",
        hint="Shipped/standard group — auto-managed, cannot be deleted.",
    )

    @Model.validate("types")
    async def _validate_types(self):
        for account_type in self.types or []:
            if account_type not in ACCOUNT_TYPES:
                raise ValidationError(t("'{account_type}' is not a valid account type. Choose from: {choices}", account_type=account_type, choices=', '.join(ACCOUNT_TYPES)))


class FkAccountGroupAccount(Model):
    account_group = ManyToOne("AccountGroup", related_name="group_account_links", on_delete="CASCADE")
    account = ManyToOne("Account", related_name="account_group_links", on_delete="CASCADE")
