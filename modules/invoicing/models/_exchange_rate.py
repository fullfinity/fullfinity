# SPDX-License-Identifier: Apache-2.0
"""Exchange-rate resolution for documents created outside the interactive form.

`exchange_rate` on a document/payment is the rate that its journal entry uses to
translate the foreign-currency amounts into the company's books. The form fills it
via a ui_effect on currency/date — but a ui_effect only runs in the form. Every
programmatic door (SO -> invoice, PO -> bill, returns -> credit/debit note, rental,
repair, subscriptions, field service, recurring entries, POS, the API, imports) went
straight to `create()` and so kept the field default of 1.0, silently booking a
foreign-currency document at par.

These helpers resolve the rate from the currency/company/date carried in the create
or write vals, so the rate is right no matter which door the document came through.
"""


from fullfinity.engine.base import company_today, get_model, get_user_company


def _val_to_id(value):
    """Normalize a relational create/write value — an int id, a record, or an
    unresolved identifier string — to an int id (or None)."""
    if value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return None  # an unresolved seed identifier — nothing to look up
    return value.id


async def resolve_exchange_rate(company_val, currency_val, doc_date, required=True):
    """Rate at `doc_date`: 1 unit of `currency_val` = X units of the company's currency.

    Returns **None** when the currency or company cannot be resolved from the vals at all —
    there is nothing to compute against, and the field's own default takes over. It does NOT
    return 1.0 for that case any more: an unresolvable input and a genuine parity rate are
    different facts, and collapsing them is what let a foreign-currency document book at par.

    Raises when the inputs ARE resolvable but no rate is on file. That is the whole point of
    this helper — every programmatic door into a document comes through here, and the silent
    1.0 it used to hand back is the number that ended up in the books.
    """
    currency_id = _val_to_id(currency_val)
    if not currency_id:
        return None

    company_id = _val_to_id(company_val)
    if company_id is None and company_val is None:
        # No company in the vals — the field default will resolve to the company being
        # acted for, so resolve the rate against that same company.
        company = await get_user_company(None)
        company_id = company.id if company else None
    if not company_id:
        return None

    # get_rate is the single source of truth: it returns 1.0 for the company's own currency and
    # raises when a foreign currency has no rate for the date.
    CurrencyRate = get_model("CurrencyRate")
    return await CurrencyRate.get_rate(
        currency_id, company_id, doc_date or await company_today(company_id), required=required
    )


async def apply_create_rate(records, date_default=None):
    """Fill `exchange_rate` on create vals that didn't set one explicitly.

    An explicitly-passed rate always wins — a caller that computed its own rate (the
    credit-application wizard, an import replaying historical books) is never
    second-guessed.
    """
    for record in records:
        if record.get("exchange_rate") is not None:
            continue
        doc_date = record.get("date") or date_default
        # Seed records carry an `identifier` -- it is the cross-reference key the YAML loader
        # resolves relations by, and nothing a person creates has one. Those are DECLARED data,
        # not transactions: a module's demo invoices are dated across a window in whatever
        # currency reads well, against a company whose currency is chosen at database creation,
        # so demanding a rate for them would make `-u`/install fail on data that is fabricated
        # by definition. Companies are not seeded through YAML either, so a module cannot ship
        # the matching rates to satisfy it.
        #
        # Everything else -- a sales order becoming an invoice, a POS session closing, an API
        # call, an import replaying real books -- stays strict, which is the whole point of this
        # module.
        seeded = bool(record.get("identifier"))
        rate = await resolve_exchange_rate(
            record.get("company"), record.get("currency"), doc_date, required=not seeded
        )
        # Written whenever one was resolved — INCLUDING a genuine 1.0. The old `!= 1.0` guard
        # made a real parity rate indistinguishable from "never resolved", so it fell through to
        # the field default and nothing recorded that the rate had actually been looked up.
        if rate is not None:
            record["exchange_rate"] = rate


async def apply_write_rate(cls, records, vals):
    """Re-resolve `exchange_rate` after a write changed a draft record's currency or
    date (the form's ui_effect covers the interactive path only).

    Call this *after* `super().update(...)`, so the resolution reads the values that
    were actually stored. Skipped when the write sets the rate explicitly, and for
    records that are no longer Draft — a posted document's rate is history, not a
    live lookup. The re-write passes `exchange_rate` explicitly, which this function
    short-circuits on, so it cannot recurse.
    """
    if "exchange_rate" in vals:
        return
    if "currency" not in vals and "date" not in vals:
        return

    ids = [r.id for r in records if r.id]
    if not ids:
        return

    # Re-read rather than trusting the passed instances: a QuerySet.update() hands us
    # records whose state/currency/date may never have been loaded.
    by_rate = {}
    for record in await cls.filter(id__in=ids).all():
        if record.state != "Draft":
            continue
        rate = await resolve_exchange_rate(record.company_id, record.currency_id, record.date)
        if rate is not None and rate != record.exchange_rate:
            by_rate.setdefault(rate, []).append(record)

    for rate, group in by_rate.items():
        await cls.update(group, exchange_rate=rate)
