# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

# Consolidation methods. Full and Proportional line-consolidate the subsidiary
# (every account rolls up); Equity method does NOT — the investee contributes a
# single equity-pickup line (share of post-acquisition profit) instead.
CONSOLIDATION_METHODS = ["Full", "Proportional", "Equity"]


class ConsolidationGroup(Model):
    """A group reporting structure: a presentation currency plus a set of member
    entities (companies), each with an ownership percentage and a consolidation
    method. A company can belong to several groups at once (statutory vs
    management vs sub-group views) — which is why the scope is modelled explicitly
    here rather than as a single parent pointer on Company."""

    _verbose_name = "Consolidation Group"
    _name_field = "name"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Group Name")
    currency = ManyToOne(
        "Currency",
        related_name="consolidation_groups",
        required=True,
        on_delete="RESTRICT",
        description="Presentation Currency",
        hint="The currency the consolidated group is reported in. Each entity's balances are translated into it.",
        # The reporting company's own currency is the usual answer; a group reporting in a
        # different one changes it and that persists.
        default=lambda self: self._default_currency(),
        searchable=True,
    )

    async def _default_currency(self):
        """The acting company's currency, resolved at form-open so a new group shows its
        presentation currency rather than a required blank."""
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            if company.currency:
                return company.currency
        return await get_model("Currency").filter().first()
    reference_company = ManyToOne(
        "Company",
        related_name="consolidation_ref_groups",
        on_delete="SET NULL",
        description="Consolidating Entity",
        hint="The parent/holding company. Its rate table supplies default translation rates, and the group's "
        "CTA / NCI accounts resolve against it. Usually a company whose base currency is the presentation currency.",
        searchable=True,
    )
    cta_account = ManyToOne(
        "Account",
        related_name="consolidation_cta_groups",
        on_delete="SET NULL",
        description="CTA Account",
        hint="Equity account that absorbs the cumulative translation adjustment. Leave blank to resolve the "
        "'cta' role automatically.",
    )
    nci_account = ManyToOne(
        "Account",
        related_name="consolidation_nci_groups",
        on_delete="SET NULL",
        description="Non-Controlling Interest Account",
        hint="Equity account holding the minority share of partially-owned subsidiaries. Leave blank to resolve "
        "the 'non_controlling_interest' role automatically.",
    )
    active = Boolean(default=True, description="Active")
    description = Text(description="Notes")

    entities = OneToMany(related_model="ConsolidationEntity", related_name="group", clone=True)
    runs = OneToMany(related_model="ConsolidationRun", related_name="group")
    account_maps = OneToMany(related_model="ConsolidationAccountMap", related_name="group", clone=True)

    # Two counts over two DIFFERENT relations, so they resolve as two grouped queries —
    # and, unlike the single compute they replace, an entity changing no longer drags the
    # run count through a recompute with it.
    entity_count = Integer(aggregate=Count("entities"), store=False, description="Entities")
    run_count = Integer(aggregate=Count("runs"), store=False, description="Runs")

    async def action_view_runs(self):
        from fullfinity.engine.action_builder import get_action

        return await get_action(
            identifier="consolidation_run_action",
            global_filter=f"Q(group__id={self.id})",
        )


class ConsolidationEntity(Model):
    """A member of a consolidation group: one company, its ownership percentage,
    and the method by which it is brought into the group accounts."""

    _verbose_name = "Consolidation Entity"
    _name_field = "company"
    _order_by = ["sequence ASC"]
    _unique_together = [("group", "company")]

    group = ManyToOne(
        "ConsolidationGroup",
        related_name="entities",
        required=True,
        on_delete="CASCADE",
        description="Group",
    )
    company = ManyToOne(
        "Company",
        related_name="consolidation_entities",
        required=True,
        on_delete="RESTRICT",
        description="Company",
    )
    ownership_percent = Float(
        default=100.0,
        description="Ownership %",
        hint="The group's economic interest in this entity. Under Full method the minority share (100 - this) is "
        "carved out as non-controlling interest; under Proportional it scales every balance.",
    )
    method = Selection(
        choices=CONSOLIDATION_METHODS,
        default="Full",
        required=True,
        description="Method",
        hint=(
            "Full: line-by-line with NCI.\n"
            "Proportional: line-by-line scaled by ownership.\n"
            "Equity: a single share-of-profit pickup line (associates)."
        ),
    )
    # The contact that stands for this entity in the other members' books is the COMPANY's
    # Inter-Company Contact (Company.intercompany_contact) — one fact about the company, not
    # one per group it belongs to. Postings tagged to it are what gets eliminated.
    intercompany_contact = ManyToOne(
        "Contact",
        related_name="consolidation_entities_intercompany",
        related_field="company__intercompany_contact",
        on_delete="SET NULL",
        description="Inter-Company Contact",
        hint="Set on the company. Postings to this contact in the other members' books are eliminated; "
        "with none, nothing is eliminated for this entity.",
    )
    sequence = Integer(default=10, description="Sequence")

    @Model.validate("ownership_percent")
    async def _validate_ownership(self):
        for record in self:
            if record.ownership_percent is None or not (0 < record.ownership_percent <= 100):
                raise ValidationError("Ownership % must be greater than 0 and at most 100.")
