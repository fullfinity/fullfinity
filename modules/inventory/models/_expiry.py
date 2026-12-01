# SPDX-License-Identifier: Apache-2.0
"""Shelf-life arithmetic shared by everything that mints or updates a lot.

Kept out of `lot.py` so the transfer, manufacturing and barcode paths can reach it
without importing a model module. Underscore-prefixed so it never looks like a model
file. See `Product.shelf_life_days` for the semantics of the durations.
"""
from datetime import date, datetime, timedelta


def as_date(value):
    """Coerce whatever a caller passed for a date field into a `date`.

    `create()` sees raw vals — an API client, an import or a YAML seed can hand us an
    ISO string or a datetime where the form hands us a date. Deriving arithmetic from
    those needs one shape.
    """
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value:
        return date.fromisoformat(value[:10])
    return None


def derive_expiry_dates(product, *, today, expiration_date=None, manufacturing_date=None,
                        alert_date=None, removal_date=None):
    """Work out a lot's expiry dates from its product's shelf life.

    Returns only the dates that were BLANK and could be derived — an explicitly supplied
    date always wins, because the operator reading a printed carton knows more than a
    shelf-life default does.

    The clock starts at the manufacturing date when it is known, otherwise today — which
    on the receipt path is the day the goods came in, since lots are minted at validation.
    A receipt genuinely does not know when the goods were made, so `manufacturing_date`
    is never invented here, only used.

    `today` is the caller's: the day of the company the lot is received or made in
    (`company_today(...)`), which this module cannot ask for itself — it is synchronous and
    knows no company. The server's date would start a shelf life on the wrong day for any
    company not in its time zone.
    """
    if not product or not product.use_expiration_dates:
        return {}

    expiration = as_date(expiration_date)
    if not expiration:
        shelf_life = product.shelf_life_days
        if not shelf_life:
            # Expiry is tracked but the product carries no shelf life — dates are
            # entered by hand. Nothing to derive, and nothing to complain about.
            return {}
        start = as_date(manufacturing_date) or today
        expiration = start + timedelta(days=shelf_life)

    derived = {}
    if not as_date(expiration_date):
        derived["expiration_date"] = expiration

    if not as_date(removal_date):
        # A zero lead is meaningful, not "unset": remove it the day it expires.
        derived["removal_date"] = expiration - timedelta(days=product.removal_lead_days)

    if not as_date(alert_date):
        alert_lead = product.alert_lead_days
        if alert_lead:
            derived["alert_date"] = expiration - timedelta(days=alert_lead)
        # Left blank on purpose when no lead is configured: `compute_expiration_state`
        # falls back to its 30-day "expires soon" window, which is a better default than
        # pinning an arbitrary alert date onto the record.

    return derived
