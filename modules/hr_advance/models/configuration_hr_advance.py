# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationHrAdvance(Model):
    """Advance settings. The journal is an OVERRIDE: blank resolves to the company's first
    Bank or Cash journal, so an advance can be paid out on a fresh install."""

    __inherit__ = "Configuration"

    hr_advance_journal = ManyToOne(
        "Journal",
        related_name="config_hr_advance_journal",
        description="Advances Journal",
        hint="Bank or Cash journal advances are paid out of and repaid into. Leave blank to "
        "use the company's first Bank or Cash journal automatically.",
        company_scoped=True, groups=["hr_manager"],
        on_delete="SET NULL",
        default=lambda self: self._resolve_journal_default(["Bank", "Cash"]),
        filter="Q(type__in=['Bank', 'Cash'])",
    )
