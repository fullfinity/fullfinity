# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Read a vendor bill PDF into a draft bill.

Everything vendor-bill-specific lives here — which fields appear on a bill, how to
describe one to the model, and how to resolve a printed supplier name to a contact. The
`ai` module knows none of it, which is what lets it install on a database with no
accounting.

The draft is created the way a person creating one would: normal `create`, so
`update_from_product` fires when a line's product is set and `@Model.calculate` rolls up
the totals. Nothing here computes a total itself — a total the document claims and a
total our own lines produce are different facts, and the second one is the one that
should end up in the books.
"""
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q

from fullfinity.engine.assistant import extract, resolve, resolve_all

from fullfinity.enterprise.ai.services.client import get_provider

# Only what is actually printed on a bill. Our own document number, state, journal and
# totals are ours to set or compute — putting them in the schema invites invention.
HEADER_FIELDS = ["reference", "date", "due_date", "currency"]
# The supplier comes back as an object, not a name. The tax number printed on the bill is
# what matches them to an existing vendor — and, when one is created, what stops the NEXT
# bill from the same supplier creating a second.
SUPPLIER_FIELDS = ["name", "tax_number", "email"]
LINE_FIELDS = ["description", "quantity", "unit_price", "product"]

INSTRUCTIONS = (
    "This is a vendor bill or supplier invoice — a document billing us for goods or services.\n"
    "- `contact` is the SUPPLIER issuing the bill, not the customer being billed. If both "
    "appear, the supplier is the one whose bank details or tax number head the document. "
    "Give their name, and their tax/VAT number and email if the document shows them.\n"
    "- `reference` is the supplier's own invoice number as printed, not any number of ours.\n"
    "- `currency` is the three-letter code if shown, otherwise the symbol as printed.\n"
    "- One line entry per billed item. Skip subtotal, tax and total rows — those are "
    "calculated from the lines, not read from the page.\n"
    "- `unit_price` is the price per unit before tax. If only a line total is shown, divide "
    "by the quantity; if there is no quantity, treat the quantity as 1."
)


async def read_bill(attachment, create_vendor: bool = True):
    """Read `attachment` into a Draft vendor bill. Returns the created document.

    `create_vendor` adds the supplier when none matches. On by default because a bill
    from a supplier you have never billed is an ordinary event — and it is exactly the
    case where the feature saves the most typing, since refusing there means the first
    bill from every new supplier does nothing but ask you to go and do data entry. The
    bill itself carries better details to create them from than a person would type.

    Records an `AiExtraction` either way, so a batch of forty is reportable rather than
    a pile of drafts you have to reconcile against an inbox by hand.
    """
    AiExtraction = get_model("AiExtraction")
    FinancialDocument = get_model("FinancialDocument")
    Journal = get_model("Journal")

    company = await get_user_company(env_ctx.get().user)
    company_id = company.id if company else None

    try:
        result = await extract(
            await get_provider(),
            attachment,
            "FinancialDocument",
            HEADER_FIELDS,
            children={"lines": LINE_FIELDS},
            related={"contact": SUPPLIER_FIELDS},
            instructions=INSTRUCTIONS,
        )
    except FullfinityError as e:
        await AiExtraction.create(
            attachment=attachment.id,
            target_model="FinancialDocument",
            state="Failed",
            error=str(e),
        )
        raise

    values = result["values"]

    journal = await Journal.resolve_default(company_id, "Purchase")
    if not journal:
        raise UserError(t("This company has no purchase journal, so a bill cannot be created."))

    # A bill must have a supplier. With `create_vendor` off, an unrecognised one stops
    # here and says who it read, so the person can add them and try again.
    details = values.get("contact") or {}
    supplier = await _resolve_supplier(details)
    if not supplier and create_vendor:
        supplier = await _create_supplier(details)
    if not supplier:
        printed = (details.get("name") or "").strip()
        await AiExtraction.create(
            attachment=attachment.id,
            target_model="FinancialDocument",
            state="Failed",
            error=f"Supplier not recognised: {printed or '(none found on the document)'}",
            usage=result["usage"],
        )
        if printed:
            raise UserError(t(
                "No vendor matches “{supplier}”. Add them as a vendor, then read this document again.",
                supplier=printed,
            ))
        raise UserError(t("No supplier could be read from this document. Enter the bill manually."))

    document = await FinancialDocument.create(
        type="Vendor Bill",
        journal=journal.id,
        reference=values.get("reference"),
        date=values.get("date"),
        due_date=values.get("due_date"),
        contact=supplier,
        currency=await _resolve_currency(values.get("currency")),
        lines=await _line_commands(values.get("lines") or []),
    )

    # Attach the source to the draft it produced. Without this the PDF is a free-floating
    # file and the reviewer is checking a bill against a document they have to go and find
    # — which is most of the way back to retyping it.
    await attachment.update(model="FinancialDocument", record=document[0].id)

    await AiExtraction.create(
        attachment=attachment.id,
        target_model="FinancialDocument",
        record=document[0].id,
        state="Extracted",
        usage=result["usage"],
    )
    return document[0]


async def _resolve_supplier(details):
    """Match the printed supplier to a vendor — identity first, name last.

    Two suppliers can share a trading name; a tax number identifies exactly one. Trying
    the weaker field first would resolve confidently to the wrong company.
    """
    if not details:
        return None
    for field in ("tax_number", "email", "name"):
        value = (details.get(field) or "").strip()
        if not value:
            continue
        found = await resolve("Contact", value, [field], filter_q=Q(is_vendor=True))
        if found:
            return found
    return None


async def _create_supplier(details):
    """Add the supplier from what the bill printed, or None if it printed no name.

    Created from the document rather than typed, so the tax number and email come along —
    which is what makes the vendor findable, and what keeps the next bill from this
    supplier from creating another one.
    """
    name = (details.get("name") or "").strip()
    if not name:
        return None
    Contact = get_model("Contact")
    contact = (await Contact.create(
        name=name,
        tax_number=(details.get("tax_number") or "").strip() or None,
        email=(details.get("email") or "").strip() or None,
        is_vendor=True,
    ))[0]
    return contact.id


async def _resolve_currency(text):
    """Blank falls through to the document's own default rather than guessing at a symbol.

    `Currency.name` is the three-letter code ("EUR"), so it is the identifying field here
    and the symbol is the weaker fallback — several currencies share "$".
    """
    return await resolve("Currency", text, ["name", "symbol"])


async def _line_commands(lines):
    """`[["create", {...}]]` create-commands for the document's lines.

    Products are resolved once per distinct name — a bill repeats the same item across
    lines, and forty near-identical lookups is forty round trips for one answer.
    """
    products = await resolve_all(
        "ProductVariant",
        [line.get("product") for line in lines],
        ["default_code", "barcode", "name"],
    )

    commands = []
    for line in lines:
        product_text = (line.get("product") or "").strip()
        commands.append(["create", {
            "description": line.get("description"),
            "quantity": line.get("quantity") or 1.0,
            "unit_price": line.get("unit_price") or 0.0,
            "product": products.get(product_text),
        }])
    return commands
