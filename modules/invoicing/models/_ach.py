# SPDX-License-Identifier: Apache-2.0
"""The US ACH return reason codes — one catalogue for every module that sends or collects
ACH entries (online-payment bank debits, NACHA vendor payment files).

A plain helper module (kept out of model discovery by its leading underscore). The codes and
wording are the Nacha Operating Rules' own; what a code MEANS for the account it came back
from depends on the direction of the entry, so each direction names its own set below.
"""

ACH_RETURN_REASONS = {
    "R01": "Insufficient Funds",
    "R02": "Account Closed",
    "R03": "No Account / Unable to Locate Account",
    "R04": "Invalid Account Number",
    "R05": "Unauthorized Debit to Consumer Account",
    "R06": "Returned per Originating Bank's Request",
    "R07": "Authorization Revoked by Customer",
    "R08": "Payment Stopped",
    "R09": "Uncollected Funds",
    "R10": "Customer Advises Not Authorized",
    "R11": "Entry Not in Accordance with Authorization",
    "R12": "Account Sold to Another Bank",
    "R13": "Invalid Routing Number",
    "R14": "Representative Payee Deceased",
    "R15": "Account Holder Deceased",
    "R16": "Account Frozen",
    "R17": "File Record Edit Criteria",
    "R20": "Non-Transaction Account",
    "R23": "Credit Entry Refused by Receiver",
    "R24": "Duplicate Entry",
    "R29": "Corporate Customer Advises Not Authorized",
    "R31": "Permissible Return Entry",
}

# A returned DEBIT whose code means the customer's authorization (or the account it was
# given for) is permanently bad: the saved mandate is revoked, never retried. Codes not
# listed (R01 insufficient funds, R09 uncollected funds) are transient.
MANDATE_REVOKING_CODES = frozenset(
    {"R02", "R03", "R04", "R05", "R07", "R08", "R10", "R11", "R16", "R20", "R29"}
)

# A returned CREDIT (a payment we sent) whose code means the payee's account cannot receive
# money as recorded: the account is marked failed and no further payment is sent to it until
# its details are corrected. Codes not listed (R06, R17, R23 refused, R24 duplicate) are
# about that one entry, not the account.
ACCOUNT_UNUSABLE_CODES = frozenset(
    {"R02", "R03", "R04", "R12", "R13", "R14", "R15", "R16", "R20"}
)


def ach_return_choices():
    """The readable choices a return is recorded with: "R02 Account Closed"."""
    return [f"{code} {reason}" for code, reason in ACH_RETURN_REASONS.items()]


def ach_return_code(choice):
    """The code a recorded choice leads with ("R02 Account Closed" → "R02")."""
    return (choice or "").split(" ", 1)[0]
