# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

DATEV_CHARTS = ["SKR 03", "SKR 04"]


class ConfigurationDatev(Model):
    """What a company's tax adviser's DATEV needs to take its books: whose client it is,
    in which chart, with how many digits — the header of every exported file.

    Per company: each company is its own DATEV client (Mandant), usually of the same
    adviser, with its own client number and often its own chart.
    """

    __inherit__ = "Configuration"

    # Blank until the adviser gives them: there is no number to assume, and the export
    # refuses to write a file without them rather than invent one.
    datev_consultant_number = Integer(
        nullable=True,
        min_value=1001,
        max_value=9999999,
        description="DATEV Consultant Number",
        hint="Your tax adviser's DATEV consultant number (Beraternummer), 1001 to 9999999.",
        company_scoped=True, groups=["invoicing_admin"],
    )
    datev_client_number = Integer(
        nullable=True,
        min_value=1,
        max_value=99999,
        description="DATEV Client Number",
        hint="This company's client number (Mandantennummer) at your tax adviser, 1 to 99999.",
        company_scoped=True, groups=["invoicing_admin"],
    )
    datev_chart = Selection(
        DATEV_CHARTS,
        default="SKR 03",
        description="DATEV Chart of Accounts",
        hint="The standard chart your adviser keeps this company's books in. It decides "
        "which accounts DATEV books VAT on by itself.",
        company_scoped=True, groups=["invoicing_admin"],
    )
    datev_account_length = Integer(
        default=4,
        min_value=4,
        max_value=8,
        description="General Ledger Account Length",
        hint="How many digits a general ledger account has in this client's DATEV books "
        "(Sachkontenlänge). Customer and vendor accounts have one more.",
        company_scoped=True, groups=["invoicing_admin"],
    )
    datev_lock_postings = Boolean(
        default=False,
        description="Lock Postings on Import",
        hint="DATEV locks the imported postings (Festschreibung), so they can only be "
        "corrected by a reversal there. Leave off for your adviser to review them first.",
        company_scoped=True, groups=["invoicing_admin"],
    )
