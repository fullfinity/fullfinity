# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def post_install():
    await _submit_demo_bank_debit()


async def _submit_demo_bank_debit():
    """Debit Northwind's posted demo invoice through its saved bank mandate, on the sandbox
    gateway — the same `submit_ach` a real off-session bank payment takes. A bank debit does
    not settle at once, so the demo keeps one payment Settling: booked to the in-transit
    account, the invoice reading paid, until the bank's settlement (or a return) arrives."""
    from fullfinity.engine.middleware import get_param

    try:
        demo = await get_param("demo")
    except Exception:
        return
    if demo != "true":
        return

    FinancialDocument = get_model("FinancialDocument")
    PaymentToken = get_model("PaymentToken")
    PaymentTransaction = get_model("PaymentTransaction")

    invoice = await FinancialDocument.filter(identifier="demo_invoice_northwind_001").first()
    token = await PaymentToken.filter(identifier="demo_paytoken_northwind_ach").first()
    if not (invoice and token) or invoice.state != "Posted" or invoice.payment_status == "Paid":
        return
    if await PaymentTransaction.filter(financial_document=invoice.id, is_ach=True).exists():
        return
    txn = await PaymentTransaction.create(
        integration=token.integration_id,
        payment_token=token.id,
        financial_document=invoice.id,
        contact=invoice.contact_id,
        company=invoice.company_id,
        currency=invoice.currency_id,
        amount=invoice.total_due,
        is_ach=True,
        is_off_session=True,
        payment_method_type="ach",
        state="Pending",
    )
    await txn.submit_ach()
