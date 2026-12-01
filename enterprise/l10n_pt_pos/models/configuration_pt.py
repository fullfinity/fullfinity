# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ConfigurationPortuguesePos(Model):
    """Portuguese fiscalization settings."""

    __inherit__ = "Configuration"

    # Widens the regime list the base ships. The machinery never branches on the value; it
    # stamps it onto every record so a company that changes regime cannot reinterpret what it
    # already signed.
    _selection_add = {"fiscal_regime": ["Portugal"]}

    l10n_pt_pos_certificate_number = Char(
        max_length=4,
        description="Software Certificate Number",
        hint=(
            "The number the Tax and Customs Authority assigned to this software. It is field "
            "R of every QR code, and it is mandatory — until it is set, receipts print "
            "without a QR rather than with an invented one."
        ),
        company_scoped=True, groups=["pos_manager_group"],
    )

    l10n_pt_pos_private_key = Text(
        description="Signing Key (PEM)",
        hint=(
            "The producer's RSA private key, PEM encoded. Every document is signed with it "
            "and the signature chains each receipt to the one before. Treat it as a secret: "
            "anyone holding it can produce documents that verify as yours."
        ),
        company_scoped=True, groups=["pos_manager_group"],
    )
