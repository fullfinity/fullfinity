# SPDX-License-Identifier: Apache-2.0
import os

import yaml

from fullfinity.engine.base import *


class AccountChart(Model):
    """One numbering of a fiscal localization's accounts — a chart a company can adopt.

    Most localizations number their accounts one way, and ship a single
    `data/chart_of_accounts.yaml` with no AccountChart at all. Some ship several standard
    charts for the SAME accounts: German companies keep their books on DATEV's SKR 03 or
    SKR 04, two complete numberings of one set of accounts, taxes and return boxes. A pack
    like that declares one AccountChart per numbering, and each company says which one it
    keeps (`Configuration.account_chart`); left blank, a company gets the pack's first
    chart by sequence.

    The accounts themselves are shared records keyed by `identifier` either way, so a chart
    is only the company's numbers and names for them (the FkAccountCompany overlay), plus
    the accounts that exist in this numbering only. Choosing another chart renumbers the
    company's accounts; it never copies them.
    """

    _verbose_name = "Chart of Accounts"
    _order_by = ["sequence ASC", "id ASC"]

    name = Char(max_length=100, required=True, description="Name")
    localization = ManyToOne(
        "Module",
        related_name="account_charts",
        required=True,
        on_delete="CASCADE",
        description="Fiscal Localization",
        hint="The l10n_* module that ships this chart.",
    )
    file = Char(
        max_length=255,
        required=True,
        description="Chart File",
        hint="Where the localization keeps the chart, relative to its module, e.g. charts/skr04.yaml.",
    )
    sequence = Integer(
        default=10,
        description="Sequence",
        hint="A company that has not chosen a chart keeps its localization's first one.",
    )

    async def for_company(cls, module, company_id):
        """The chart `company_id` keeps its books on under `module` — the one it chose, else
        the module's first. None when the module ships no AccountChart (a single-chart pack,
        read from its `data/chart_of_accounts.yaml`).

        A choice that belongs to ANOTHER localization (the company switched packs) is no
        choice for this one, so it falls back to this module's first chart."""
        if not module or not company_id:
            return None
        with elevate():
            charts = await cls.filter(localization=module.id).all()
            if not charts:
                return None
            chosen = await get_model("CompanyConfig").get_value("account_chart", company_id)
        for chart in charts:
            if chosen and chart.id == int(chosen):
                return chart
        return charts[0]

    async def entries(self):
        """The chart's account entries, read from the localization's file."""
        await self.fetch_related("localization")
        if not self.localization or not self.localization.path:
            return []
        path = os.path.join(self.localization.path, self.file)
        if not os.path.exists(path):
            raise ConfigurationError(  # i18n: diagnostic — a malformed localization pack, for its author
                f"{self.localization.identifier}: chart file '{self.file}' does not exist."
            )
        with open(path) as f:
            entries = yaml.safe_load(f) or []
        return [e for e in entries if isinstance(e, dict) and e.get("data_type") == "Account" and e.get("identifier")]
