# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

from ._check_text import POSITIVE_PAY_AMOUNT_FORMATS, POSITIVE_PAY_DATE_FORMATS


class JournalCheck(Model):
    """A bank journal's check stock and its bank's Positive Pay file layout."""

    __inherit__ = "Journal"

    check_next_number = Integer(
        default=1001,
        description="Next Check Number",
        hint="The number printed on the next sheet of check stock loaded in the printer.",
    )
    check_layout = Selection(
        choices=["Check on Top", "Check in Middle", "Check on Bottom"],
        default="Check on Top",
        description="Check Stock",
        hint="Where the check sits on your letter-size voucher stock; the other two parts are stubs.",
    )
    check_offset_top = Float(
        default=0.0,
        description="Nudge Down (mm)",
        hint="Move everything printed down (negative: up) to line up with your stock.",
    )
    check_offset_left = Float(
        default=0.0,
        description="Nudge Right (mm)",
        hint="Move everything printed right (negative: left).",
    )
    check_print_address = Boolean(
        default=True,
        description="Print Payee Address",
        hint="Print the vendor's address under the payee line, for window envelopes.",
    )

    positive_pay_date_format = Selection(
        choices=POSITIVE_PAY_DATE_FORMATS, default="MM/DD/YYYY", description="Date Format",
    )
    positive_pay_amount_format = Selection(
        choices=POSITIVE_PAY_AMOUNT_FORMATS, default="Decimal (1234.56)", description="Amount Format",
    )
    positive_pay_header = Boolean(default=True, description="Header Row")
    positive_pay_include_payee = Boolean(
        default=True, description="Payee Name",
        hint="Include the payee, for banks that check it (Payee Positive Pay).",
    )
    positive_pay_issue_code = Char(max_length=4, default="I", description="Issued Code")
    positive_pay_void_code = Char(max_length=4, default="V", description="Void Code")
