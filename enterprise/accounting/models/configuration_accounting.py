# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ConfigurationAccounting(Model):
    """
    Extends Configuration with accounting-specific settings.
    """

    __inherit__ = "Configuration"

    # Feature toggles for the optional accounting modules. `installs_app` is the whole
    # wiring: the switch mirrors real module install state on load (so it reads correctly
    # however the app was installed) and the base Configuration.action_save applies the
    # install/uninstall centrally — no local action_save hook.
    #
    # Dimensions is NOT toggled here: `cost_center` is a free module and its switch
    # already lives on the Invoicing tab (Configuration.enable_dimensions). A second
    # toggle for the same module rendered twice in this Features panel and kept its own
    # (desyncable) Param.
    accounting_use_assets = Boolean(
        installs_app="accounting_asset",
        description="Fixed Assets",
        hint="Track fixed assets and post depreciation to the general ledger.",
        groups=["invoicing_admin"],
    )
    accounting_use_budgets = Boolean(
        installs_app="accounting_budget",
        description="Budgets",
        hint="Plan budgets per department, project or other dimension value and track planned vs actual.",
        groups=["invoicing_admin"],
    )
    accounting_use_sepa = Boolean(
        installs_app="accounting_sepa",
        description="SEPA Credit Transfers",
        hint="Pay vendors in euros with a SEPA credit-transfer (pain.001) file.",
        groups=["invoicing_admin"],
    )
    accounting_use_nacha = Boolean(
        installs_app="accounting_nacha",
        description="ACH Payments (NACHA)",
        hint="Pay US vendors by ACH with a NACHA file uploaded to your bank.",
        groups=["invoicing_admin"],
    )
    accounting_use_checks = Boolean(
        installs_app="accounting_check",
        description="Check Printing",
        hint="Print vendor checks on pre-printed check stock and send Positive Pay files to your bank.",
        groups=["invoicing_admin"],
    )

    # Account used to absorb the difference when a reconciled bank statement line
    # does not exactly equal the matched payment (netted bank charges, small FX
    # movement between payment date and clearing date). Booked on the
    # clearing→Bank reconciliation entry.
    followup_responsible = ManyToOne(
        "User",
        related_name="config_followup_responsible",
        description="Follow-Up Responsible",
        hint="Who chases overdue payments. Follow-up activities are assigned to this "
        "person, whoever triggers them — unless the customer names its own Follow-Up "
        "Responsible. Leave blank and they go to whoever runs the follow-up, or to the "
        "system when the daily job does.",
        company_scoped=True, groups=["invoicing_admin"],
        on_delete="SET NULL",
        filter="Q(groups__identifier='core_internal')",
    )
    # Bank charges and reconciliation rounding differences post to the `bank_charges` role,
    # resolved during reconciliation. It was a setting naming one role at the role's own
    # granularity — the same account asked for twice, in two places (see Key Accounts).

    # Each company closes its OWN books — on its own fiscal year end, when its own return is
    # filed — so both lock dates are per company. They were global: closing one company's
    # year locked every other company's books through the same date, open year or not.
    fiscal_lock_date = Date(
        description="Lock Date",
        hint="Journal entries on or before this date cannot be posted or modified",
        company_scoped=True, groups=["invoicing_admin"],
    )
    tax_lock_date = Date(
        description="Tax Lock Date",
        hint="Entries with tax lines dated on or before this date cannot be posted or cancelled — a filed tax return stays as filed. Entries without tax are unaffected; the Lock Date closes those.",
        company_scoped=True, groups=["invoicing_admin"],
    )

    # No account settings on this tab: an account that names one role at the role's own
    # granularity belongs in Setup → Key Accounts, resolved live at the posting (see
    # bank_statement_line), not restated here for a user to keep in sync.
