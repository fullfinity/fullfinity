# SPDX-License-Identifier: Apache-2.0
"""Whether a company keeps its books under German law (GoBD).

A plain helper module (kept out of model discovery by its leading underscore)."""
from fullfinity.engine.base import *


async def keeps_german_books(company_id) -> bool:
    """True when the company's accounting localization is Germany's — the explicit setting
    (`fiscal_localization`) that says whose bookkeeping rules its books follow, never a
    guess from its address."""
    if not company_id:
        return False
    with elevate():
        localization = await get_model("CompanyConfig").get_value("fiscal_localization", company_id)
        if not localization:
            return False
        german = await get_model("Module").filter(identifier="l10n_de").first()
    localization_id = localization if isinstance(localization, int) else localization.id
    return bool(german and localization_id == german.id)


async def german_books_companies(company_ids) -> set:
    """The companies among `company_ids` that keep German books — for a whole page of
    records at once: one lookup per distinct company (usually one), not one per record."""
    return {company_id for company_id in set(company_ids) - {None} if await keeps_german_books(company_id)}


async def fill_reopenable(records):
    """Fill `reopenable` on a page of invoices, payments or journal entries: a record that
    was posted (it holds a number) of a company keeping German books may not be reopened."""
    german = await german_books_companies(record.company_id for record in records)
    for record in records:
        record.reopenable = not (record.number and record.company_id in german)
