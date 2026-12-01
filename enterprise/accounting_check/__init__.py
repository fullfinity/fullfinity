# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


async def post_install():
    """On a demo database, make the check screens alive: two supplier bills paid by check —
    one printed (in the Check Register, and sent to the bank in a Positive Pay file), one still
    waiting in Checks to Print. Made through the product's own steps (post, pay, print,
    generate), so every record is what a user doing it would have produced."""
    from fullfinity.engine.middleware import get_param

    try:
        demo_enabled = await get_param("demo")
    except Exception:
        return
    if demo_enabled != "true":
        return
    with elevate():
        await _create_demo_checks()


async def _demo_check_payment(bill, journal, method):
    """Post the bill if it is still a draft, pay it in full from `journal`, and make that
    payment a check. None when the bill is not there or is already paid."""
    if bill is None:
        return None
    if bill.state == "Draft":
        await bill.post()
        bill = await get_model("FinancialDocument").filter(id=bill.id).first()
    if bill.state != "Posted" or not bill.total_due:
        return None
    wizard = await get_model("RecordPaymentWizard").new({
        "financial_document": bill.id, "amount": bill.total_due, "date": await company_today(journal.company_id),
        "journal": journal.id, "currency": bill.currency_id, "invoice_number": bill.number,
        "amount_due": bill.total_due, "invoice_total": bill.total_amount,
    })
    await wizard.action_confirm()
    payment = await get_model("Payment").filter(
        contact=bill.contact_id, journal=journal.id, state="Posted",
    ).last()
    if payment is not None and payment.payment_method_id != method.id:
        await payment.update(payment_method=method.id)
    return payment


async def _create_demo_checks():
    IssuedCheck = get_model("IssuedCheck")
    if await IssuedCheck.filter().exists():
        return  # seeded once
    journal = await get_model("Journal").filter(identifier="bank_journal").first()
    method = await get_model("PaymentMethod").filter(code="check").first()
    if journal is None or method is None:
        return

    # Positive Pay reports the account the checks are drawn on.
    await journal.fetch_related("bank_account")
    if journal.bank_account is None or not journal.bank_account.account_number:
        account = await get_model("BankAccount").create(
            bank_name="JPMorgan Chase", routing_number="021000021", account_number="000123456789",
            account_type="Checking", company=journal.company_id,
        )
        await journal.update(bank_account=account.id)

    Bill = get_model("FinancialDocument")
    printed = await _demo_check_payment(
        await Bill.filter(identifier="demo_bill_pacific_001").first(), journal, method,
    )
    waiting = await _demo_check_payment(
        await Bill.filter(identifier="demo_bill_ironbark_002").first(), journal, method,
    )

    if printed is not None:
        Payment = get_model("Payment")
        action = await Payment.action_print_checks([printed])
        Wizard = get_model("PrintChecksWizard")
        wizard = await Wizard.new(await Wizard._default_get(action["ctx"]))
        await wizard.action_print()
        positive_pay = await get_model("PositivePayFile").create(
            journal=journal.id, company=journal.company_id,
        )
        await positive_pay.action_generate()
    # `waiting` stays posted and unprinted: the row Checks to Print shows.
    return waiting
