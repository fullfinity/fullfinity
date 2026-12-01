# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class PaymentMethod(Model):
    """How an outgoing payment physically reaches the payee: sent in a bank file (a SEPA
    credit transfer, an ACH/NACHA file) or printed as a check. A payment with no method is
    made outside the system (keyed in at the bank's own website).

    Each method is shipped as data by the module that implements it, identified by a stable
    `code`. What a method DOES is decided by its `kind`:

    - **Bank File** — the payment is collected into a Payment Batch, whose file the bank
      executes. The module shipping the method writes that file (see
      `PaymentBatch._build_bank_file`).
    - **Printed Check** — the payment is printed on check stock.

    The method a payment uses defaults from its vendor, then its bank journal, so a company
    that pays some vendors by ACH and others by check sets it once per vendor.
    """

    _verbose_name = "Payment Method"
    _order_by = ["sequence ASC", "id ASC"]

    name = Char(max_length=64, required=True, translate=True, description="Name")
    code = Char(
        max_length=32, required=True, unique=True, description="Code",
        hint="Stable handle the implementing module keys on.",
    )
    kind = Selection(
        choices=["Bank File", "Printed Check"],
        required=True,
        description="Kind",
    )
    currency = ManyToOne(
        "Currency",
        related_name="payment_methods",
        on_delete="SET NULL",
        description="Currency",
        hint="A method its scheme limits to one currency (SEPA: euros, ACH: US dollars). Blank for any.",
    )
    sequence = Integer(default=10, description="Sequence")
    active = Boolean(default=True, description="Active")
