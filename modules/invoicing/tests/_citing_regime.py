# SPDX-License-Identifier: Apache-2.0
"""Test helper: put a company in a country whose invoicing regime requires every credit note
to cite the invoice it corrects and say why (as Bahrain, the UK, Singapore and Australia do) —
so a test proves a credit note the system raises by itself still posts there."""
import uuid

from fullfinity.engine.base import get_model


async def require_credit_notes_to_cite_and_explain(company_id):
    code = "Z" + uuid.uuid4().hex[:2].upper()
    country = (await get_model("Country").create(name=f"Citeland {code}", code=code))[0]
    await get_model("Company").filter(id=company_id).update(country=country.id)
    await get_model("InvoiceRegime").create(
        country=country.id, credit_note_cites_invoice=True, credit_note_states_reason=True,
    )
    return country
