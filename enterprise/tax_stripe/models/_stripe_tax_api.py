# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Plain helpers for the Stripe Tax API — amounts, form encoding, error text. No models."""
# outbound: nothing here makes a request — httpx is imported for its error types. Every call
# goes through StripeTaxIntegration._stripe_tax_request, which resolves its host with
# Integration.api_base_url (so a copy of the database never reaches Stripe in Live mode).
from decimal import ROUND_HALF_UP, Decimal

import httpx

from fullfinity.engine.base import UserError, t

STRIPE_API_URL = "https://api.stripe.com"

# Every request names the API version it was written against, so a merchant whose account
# defaults to a newer version gets the shapes this code reads (docs.stripe.com/upgrades).
STRIPE_TAX_API_VERSION = "2026-11-18.endive"

# Stripe's minor-unit rules (docs.stripe.com/currencies): not ISO 4217 everywhere.
_ZERO_DECIMAL = frozenset({
    "BIF", "CLP", "DJF", "GNF", "JPY", "KMF", "KRW", "MGA", "PYG", "RWF", "UGX", "VND",
    "VUV", "XAF", "XOF", "XPF",
})
_THREE_DECIMAL = frozenset({"BHD", "JOD", "KWD", "OMR", "TND"})


def exponent(currency: str) -> int:
    code = (currency or "").upper()
    if code in _ZERO_DECIMAL:
        return 0
    if code in _THREE_DECIMAL:
        return 3
    return 2


def to_minor(amount, currency: str) -> int:
    """`amount` in the major unit as the integer Stripe reads, rounded half up."""
    scale = Decimal(10) ** exponent(currency)
    return int((Decimal(str(amount or 0)) * scale).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def to_major(minor, currency: str) -> float:
    """Stripe's integer minor units back to the major unit — exact, by Stripe's own
    decimals table (`exponent`), not the currency record's."""
    return float(Decimal(int(minor or 0)) / (Decimal(10) ** exponent(currency)))


def form_encode(data, prefix=""):
    """Stripe takes form parameters with bracketed nesting — `line_items[0][amount]=100`.
    A None value is left out (Stripe reads an empty string as "clear this")."""
    pairs = []
    if isinstance(data, dict):
        for key, value in data.items():
            pairs += form_encode(value, f"{prefix}[{key}]" if prefix else key)
    elif isinstance(data, (list, tuple)):
        for index, value in enumerate(data):
            pairs += form_encode(value, f"{prefix}[{index}]")
    elif data is not None:
        if isinstance(data, bool):
            data = "true" if data else "false"
        pairs.append((prefix, str(data)))
    return pairs


def error_text(error: httpx.HTTPError) -> str:
    """What Stripe said went wrong, in its own words — never the raw response body."""
    if isinstance(error, httpx.TimeoutException):
        return t("Stripe did not respond in time.")
    response = error.response if isinstance(error, httpx.HTTPStatusError) else None
    if response is None:
        return t("Stripe could not be reached.")
    try:
        body = response.json() or {}
    except ValueError:
        body = {}
    detail = body.get("error") if isinstance(body, dict) else None
    detail = detail if isinstance(detail, dict) else {}
    if detail.get("code") == "stripe_tax_inactive":
        return t("Stripe Tax is not active on this Stripe account. In Stripe, open Tax → "
                 "Settings, enter the head office address and add the registrations you "
                 "collect tax under.")
    if detail.get("code") == "more_permissions_required" or response.status_code == 403:
        return t("The Stripe key does not have the permissions Stripe Tax needs. {message}",
                 message=detail.get("message") or "")
    if response.status_code == 401:
        return t("Stripe did not accept the key. Check that it is copied in full and has not "
                 "been revoked.")
    return detail.get("message") or t("Stripe refused the request (HTTP {status}).",
                                      status=response.status_code)


class StripeTaxError(UserError):
    """A request Stripe refused or could not answer — the message is Stripe's own words."""


def raise_for(error: httpx.HTTPError):
    raise StripeTaxError(t("Stripe Tax: {message}", message=error_text(error))) from error
