# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class CompanyEInvoice(Model):
    """Peppol participant identity for the company (the sender / Corner 1)."""

    _verbose_name = "Company (E-Invoice)"
    __inherit__ = "Company"

    peppol_endpoint_id = Char(
        max_length=64,
        description="Peppol Endpoint ID",
        hint="Your electronic address on the Peppol network — usually your VAT number or GLN.",
    )
    peppol_scheme = Char(
        max_length=8,
        description="Peppol Scheme",
        hint="The EAS scheme code for the endpoint (e.g. 9930 = DE VAT, 0088 = GLN, 0009 = FR SIRET).",
    )
    # Collection account for the SEPA credit-transfer payment means on the e-invoice.
    # Emitted as cac:PaymentMeans when present; required by some national profiles (XRechnung BR-DE-1).
    iban = Char(max_length=34, description="IBAN", hint="Bank account the customer pays into (shown on the e-invoice).")
    bic = Char(max_length=11, description="BIC / SWIFT")


class ContactEInvoice(Model):
    """Peppol participant identity for a trading partner (the receiver / Corner 4)."""

    _verbose_name = "Contact (E-Invoice)"
    __inherit__ = "Contact"

    peppol_endpoint_id = Char(
        max_length=64,
        description="Peppol Endpoint ID",
        hint="The partner's electronic address on the Peppol network — usually their VAT number or GLN.",
    )
    peppol_scheme = Char(
        max_length=8,
        description="Peppol Scheme",
        hint="The EAS scheme code for the endpoint (e.g. 9930 = DE VAT, 0088 = GLN, 0009 = FR SIRET).",
    )
