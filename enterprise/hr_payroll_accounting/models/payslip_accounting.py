# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.utils import round_float, round_money
from datetime import date


# The provision each benefit obligation is carried on (see Payslip.benefit_obligation).
_PROVISION_ROLES = {
    "End of Service": "end_of_service_provision",
    "Leave": "leave_provision",
}


def _as_date(value):
    return date.fromisoformat(value) if isinstance(value, str) else value


class PayslipAccounting(Model):
    """Links a payslip to its posted journal entry, and books the bank movement when the
    salary is actually paid."""

    __inherit__ = "Payslip"

    journal_entry = ManyToOne("JournalEntry", related_name="payslips", on_delete="SET NULL", description="Journal Entry")
    payment_entry = ManyToOne(
        "JournalEntry",
        related_name="paid_payslips",
        on_delete="SET NULL",
        description="Payment Entry",
        clone=False,
    )
    # The rate the accrual was booked at: 1 unit of the payslip's currency = X units of the
    # company's, on the payslip's period end. Stamped when the accrual posts and never
    # re-read — a payment made later at a different rate realises the difference as an
    # exchange gain or loss instead of rewriting what was accrued.
    exchange_rate = Float(
        default=1.0,
        precision=10,
        readonly=True,
        clone=False,
        description="Exchange Rate",
        hint="Rate the accrual was booked at: 1 unit of the payslip currency = X units of "
        "the company currency.",
    )

    async def delete(cls, records):
        """A payslip that reached the ledger is the record behind its entries — even a
        cancelled one, whose entry still points at it. It is never deleted."""
        for slip in records:
            if slip.journal_entry_id or slip.payment_entry_id:
                raise UserError(t(
                    "A payslip that has been posted to the ledger can't be deleted. Cancel it "
                    "instead."
                ))
        return await super().delete(records)

    @Model.method
    async def action_cancel(cls, records):
        """Cancelling a payslip cancels its accrual, so the salary expense and payables it
        booked leave every report. A payment already made is unmatched, not undone — that
        money left the bank — and is matched again when the corrected payslip is posted."""
        result = await super().action_cancel(records)
        JournalEntry = get_model("JournalEntry")
        Reconciliation = get_model("Reconciliation")
        for slip in records:
            if not slip.journal_entry_id:
                continue
            entry = await JournalEntry.filter(id=slip.journal_entry_id).prefetch_related("lines").first()
            if not entry:
                continue
            line_ids = [line.id for line in (entry.lines or [])]
            # Unmatching and cancelling the entry are trusted side effects of cancelling the
            # payslip — writes the payroll user can't make by hand — so they are elevated.
            with elevate():
                if line_ids:
                    for reconciliation in await Reconciliation.filter(
                        Q(debit_line__in=line_ids) | Q(credit_line__in=line_ids)
                    ).all():
                        await reconciliation.unlink()
                if entry.state == "Posted":
                    await entry.cancel()
        return result

    async def register_payment(cls, records, amount=None, when=None, reference=None):
        """Add the ledger side to a payroll payment: money out of the bank, salary payable
        cleared.

        The payroll state stays the base module's answer — this is not a second one. What
        the ledger adds is the *matching*: each payment's payable debit is reconciled
        against the payable credit that this same payslip raised, so the control account's
        residue is exactly the slips still owed rather than a lump sum somebody has to
        attribute by hand. Reconciliation is line-to-line, so it needs no contact on either
        side — which is the whole reason payroll can stay out of the aged payables report
        and still be answerable.

        A payslip whose accrual has not been posted yet is ACCRUED HERE rather than
        refused. Refusing looked principled and was a lockout: Post to GL is an
        invoicing_admin button and Mark Paid is any payroll user's, so the person paying
        generally cannot do the thing they were being told to do first. And the accrual is
        not a judgement — it is the mechanical double entry a locked payslip already
        implies — so raising it on demand keeps the books coherent at every moment and
        leaves exactly one place where a payment is matched to what it settles.
        """
        accruals = {}
        for slip in records:
            if slip.state == "Locked":
                accruals[slip.id] = await cls._post_accrual(slip)
        settled = await super().register_payment(records, amount=amount, when=when, reference=reference)
        for slip, applied in settled:
            await cls._post_payment_entry(
                slip, applied, when or await company_today(slip.company_id), reference, accruals.get(slip.id)
            )
        return settled

    async def _posting_accounts(cls, company_id):
        """The journal and account roles a salary accrual posts to, resolved once.

        Kept separate from `_post_accrual` so a whole run resolves them a single time
        rather than per payslip.
        """
        journal = await get_model("Journal").resolve_default(
            company_id, "Miscellaneous", config_key="payroll_journal"
        )
        if not journal:
            raise UserError("No Miscellaneous journal exists to post payroll to. Add one in Accounting.")
        Account = get_model("Account")
        return {
            "journal": journal.id,
            "expense": (await Account.resolve_role("salary_expense", company_id=company_id, required=True)).id,
            "net_payable": (await Account.resolve_role("net_pay_payable", company_id=company_id, required=True)).id,
            "deduction_payable": (await Account.resolve_role("deduction_payable", company_id=company_id, required=True)).id,
            "contribution_payable": (await Account.resolve_role("contribution_payable", company_id=company_id, required=True)).id,
        }

    async def _company_rounding(cls, company_id):
        company = await get_model("Company").filter(id=company_id).prefetch_related("currency").first()
        currency = company.currency if company else None
        return (currency.id if currency else None), (currency.rounding if currency and currency.rounding else 0.01)

    async def _post_accrual(cls, slip, accounts=None):
        """Raise this payslip's salary accrual in the ledger, and return its entry.

        The ONE place a payslip becomes a journal entry — reached from the run's Post to
        GL button and from paying a payslip that has not been posted yet. Idempotent: a
        payslip that already carries a live entry returns it untouched, so neither caller
        has to check first. A cancelled payslip's entry was cancelled with it, so a
        corrected payslip raises a fresh one. Returns None for a payslip with nothing to
        accrue.

        Every amount is converted into the company's currency at the rate on the payslip's
        period end, and the rate is kept on the payslip. A payslip that pays out a benefit
        obligation (a gratuity, an encashment) draws the benefit down from its provision
        instead of expensing it a second time.
        """
        JournalEntry = get_model("JournalEntry")
        JEL = get_model("JournalEntryLine")
        if slip.journal_entry_id:
            existing = await JournalEntry.filter(id=slip.journal_entry_id).first()
            if existing and existing.state != "Cancelled":
                return existing

        # Guardrail: never post illustrative/unverified payroll to the books.
        await slip.fetch_related("contract")
        if slip.contract:
            await slip.contract.fetch_related("salary_structure")
            struct = slip.contract.salary_structure
            if struct and not struct.verified:
                raise UserError(
                    t(
                        "Salary structure '{name}' is not verified — its rates have not "
                        "been confirmed against the tax authority for the stated year. Verify it "
                        "before posting payroll to the GL.",
                        name=struct.name,
                    )
                )

        # The slip's figures, in its own currency's step (a dinar slip keeps its fils).
        await slip.fetch_related("currency")
        slip_currency = slip.currency
        gross = round_money(slip.gross, slip_currency)
        deductions = round_money(slip.total_deductions, slip_currency)
        net = round_money(slip.net, slip_currency)
        employer = round_money(slip.employer_cost, slip_currency)
        if gross <= 0:
            return None

        accounts = accounts or await cls._posting_accounts(slip.company_id)
        company_currency_id, rounding = await cls._company_rounding(slip.company_id)
        slip_currency_id = slip.currency_id or company_currency_id
        period_end = _as_date(slip.date_to)
        # A foreign-currency payslip is booked at the rate on its period end — never at
        # par. get_rate answers 1.0 for the company's own currency and raises, naming the
        # missing rate, when a foreign one has none on file.
        rate = await get_model("CurrencyRate").get_rate(
            slip_currency_id, slip.company_id, period_end, required=True
        )

        def conv(amount):
            return round_float(amount * rate, rounding=rounding)

        # Leave salary paid in advance and taken back here (a deduction), or an advance
        # cancelled after part of it was taken back, handed back (an allowance). Neither is
        # owed to anyone else, so neither is a payable: both settle the advance itself.
        recovered, returned = await cls._leave_advance_settlement(slip)
        # Deductions that settle money the employee owes the company (an employee advance):
        # credited to the account the line names, never to Deductions Payable — nobody else
        # is owed them.
        settled_roles = await cls._role_settlements(slip)

        # Each credit converted once; the debit side is their sum, so the entry balances by
        # construction and each payable is exactly what will be paid against it.
        net_c, ded_c, emp_c = conv(net), conv(deductions), conv(employer)
        recovered_c, returned_c = conv(recovered), conv(returned)
        settled_c = {role: conv(amount) for role, amount in settled_roles.items()}
        settled_accounts = {
            role: (await get_model("Account").resolve_role(role, company_id=slip.company_id, required=True)).id
            for role in settled_c
        }
        gross_c = round_float(net_c + ded_c, rounding=rounding)

        # Paying out a benefit that has been accruing (a gratuity, untaken leave): the
        # obligation was expensed as it was earned and sits on its provision, so the payout
        # settles the provision rather than hitting salary expense a second time.
        obligation = await slip.settled_obligation()
        if obligation:
            provision, role_name = await cls._provision_account(_PROVISION_ROLES[obligation], slip.company_id)
            if provision is None:
                raise UserError(t(
                    "No account plays the {role} role. Map one under Setup → Key Accounts.",
                    role=role_name,
                ))
            gross_account = provision.id
        elif slip.settlement_type == "Leave Advance":
            # Salary paid before the period it is for: an asset until the payslips covering
            # the leave recover it, expensed there and only there.
            gross_account = (await cls._salary_advance_account(slip.company_id)).id
        else:
            gross_account = accounts["expense"]
        advance_account = (
            (await cls._salary_advance_account(slip.company_id)).id
            if (recovered_c or returned_c) else None
        )

        # NO PARTNER on a payroll line, deliberately. The GL has a far wider
        # audience than payroll does, and a per-employee partner would put each
        # person's net pay in the aged payables report under their own name — for
        # everyone with accounting access. Payroll aggregates on the way to the
        # ledger; the per-person detail is the payslip, which is the subledger of
        # record and carries its own permissions. (Expenses are the opposite case:
        # a reimbursement is a debt to a named individual, and does carry one.)
        def line(entry_id, account, label, debit_c, credit_c, amount_currency):
            return {
                "entry": entry_id, "account": account, "label": label,
                "debit": debit_c, "credit": credit_c,
                "currency": slip_currency_id, "amount_currency": amount_currency,
            }

        # Posting to the GL creates system-maintained JournalEntry/Line records
        # (invoicing_admin/bookkeeper only). The actor here is authorized for this
        # action but isn't an accounting user, so post the ledger as a system op.
        with elevate():
            entry = await JournalEntry.create(
                date=period_end, journal=accounts["journal"],
                state="Draft", reference=f"Payroll — {slip.id}",
                currency=slip_currency_id,
            )
            if gross_account == accounts["expense"]:
                # An advance handed back is not salary earned in this period: it reverses the
                # recovery, so it goes back onto the advance, not into salary expense.
                expense_c = round_float(gross_c - returned_c + emp_c, rounding=rounding)
                lines = [line(entry.id, accounts["expense"], "Salary expense",
                              expense_c, 0.0, round_money(gross - returned + employer, slip_currency))]
                if returned_c:
                    lines.append(line(entry.id, advance_account, "Leave salary advance returned",
                                      returned_c, 0.0, returned))
            else:
                label = "Leave salary advance" if slip.settlement_type == "Leave Advance" else "Benefit settled"
                lines = [line(entry.id, gross_account, label, gross_c, 0.0, gross)]
                if emp_c:
                    lines.append(line(entry.id, accounts["expense"], "Salary expense", emp_c, 0.0, employer))
            lines.append(line(entry.id, accounts["net_payable"], "Net pay payable", 0.0, net_c, -net))
            payable_ded_c = round_float(ded_c - recovered_c - sum(settled_c.values()), rounding=rounding)
            if payable_ded_c:
                lines.append(line(entry.id, accounts["deduction_payable"], "Deductions payable",
                                  0.0, payable_ded_c,
                                  -round_money(deductions - recovered - sum(settled_roles.values()), slip_currency)))
            for role, amount_c in settled_c.items():
                if amount_c:
                    lines.append(line(entry.id, settled_accounts[role], "Recovered from pay",
                                      0.0, amount_c, -settled_roles[role]))
            if recovered_c:
                lines.append(line(entry.id, advance_account, "Leave salary advance recovered",
                                  0.0, recovered_c, -recovered))
            if emp_c:
                lines.append(line(entry.id, accounts["contribution_payable"], "Contributions payable", 0.0, emp_c, -employer))
            await JEL.create(lines)
            await entry.post()
            await get_model("Payslip").update([slip], journal_entry=entry.id, exchange_rate=rate)
        # A payment made before this payslip was cancelled and corrected is still money
        # the employee has had: match it against the corrected payable.
        await cls._rematch_earlier_payments(slip, entry, accounts["net_payable"], rounding)
        return entry

    async def _leave_advance_settlement(cls, slip):
        """(recovered, returned) — the amounts of this payslip's lines that settle a leave
        salary advance: taken back as a deduction, or handed back as an allowance."""
        lines = await get_model("PayslipLine").filter(
            Q(payslip__id=slip.id) & Q(leave_advance__isnull=False)
        ).all()
        await slip.fetch_related("currency")
        recovered = round_money(sum(l.amount for l in lines if l.component_type == "Deduction"), slip.currency)
        returned = round_money(sum(l.amount for l in lines if l.component_type == "Allowance"), slip.currency)
        return recovered, returned

    async def _role_settlements(cls, slip):
        """{account role: amount} — this payslip's deductions that settle a balance the employee
        owes the company, by the role each line names (`PayslipLine.settles_account_role`)."""
        lines = await get_model("PayslipLine").filter(
            Q(payslip__id=slip.id) & Q(component_type="Deduction") & Q(settles_account_role__isnull=False)
        ).all()
        await slip.fetch_related("currency")
        totals = {}
        for l in lines:
            if l.settles_account_role:
                totals[l.settles_account_role] = totals.get(l.settles_account_role, 0.0) + l.amount
        return {role: round_money(amount, slip.currency) for role, amount in totals.items()}

    async def _salary_advance_account(cls, company_id):
        """The account leave salary advances are carried on — the company's mapping for the
        role, else the one this module ships; never a borrowed account (see the role)."""
        account, role_name = await cls._provision_account("salary_advance", company_id)
        if account is None:
            raise UserError(t(
                "No account plays the {role} role. Map one under Setup → Key Accounts.",
                role=role_name,
            ))
        return account

    async def _rematch_earlier_payments(cls, slip, entry, payable_id, rounding):
        """Settle a re-raised accrual against payments this payslip already received."""
        JEL = get_model("JournalEntryLine")
        Reconciliation = get_model("Reconciliation")
        payments = await get_model("JournalEntry").filter(
            reference=f"Payroll payment — {slip.id}", state="Posted"
        ).all()
        if not payments:
            return
        debits = await JEL.filter(
            entry__in=[p.id for p in payments], account=payable_id, debit__gt=0
        ).all()
        credit = await JEL.filter(entry=entry.id, account=payable_id, credit__gt=0).first()
        if not credit or not debits:
            return
        remaining = abs(credit.amount_residual)
        with elevate():
            for debit in debits:
                amount = round_float(min(remaining, abs(debit.amount_residual)), rounding=rounding)
                if amount <= 0:
                    continue
                await Reconciliation.create(
                    debit_line=debit.id, credit_line=credit.id, amount=amount,
                    currency=slip.currency_id, date=entry.date,
                )
                remaining = round_float(remaining - amount, rounding=rounding)

    async def _post_payment_entry(cls, slip, amount, when, reference, accrual):
        """Debit net-pay payable, credit the bank — then match it to the original credit.

        `amount` is in the payslip's currency. The payable is cleared at the rate it was
        accrued at; the bank pays it at the rate on the payment date, and any difference is
        a realised exchange gain or loss — booked in the same entry, so the payable closes
        exactly."""
        JournalEntry = get_model("JournalEntry")
        JEL = get_model("JournalEntryLine")
        Account = get_model("Account")

        journal = await get_model("Journal").resolve_default(
            slip.company_id, ["Bank", "Cash"], config_key="payroll_payment_journal"
        )
        if not journal:
            raise UserError("No Bank or Cash journal exists to pay salaries from. Add one in Accounting.")
        await journal.fetch_related("default_account")
        bank_account = journal.default_account
        if not bank_account:
            raise UserError(
                t("The journal '{name}' has no default account to pay from.", name=journal.name)
            )
        payable = await Account.resolve_role("net_pay_payable", company_id=slip.company_id, required=True)
        company_currency_id, rounding = await cls._company_rounding(slip.company_id)
        slip_currency_id = slip.currency_id or company_currency_id

        fresh = await get_model("Payslip").filter(id=slip.id).first()
        accrual_rate = fresh.exchange_rate or 1.0
        pay_rate = await get_model("CurrencyRate").get_rate(
            slip_currency_id, slip.company_id, when, required=True
        )
        # What this payment clears off the payable, at the accrual's rate. The payment
        # that settles the slip in full clears whatever is left on its payable line, so a
        # cent of rounding across part payments can't strand on the control account.
        payable_debit = round_float(amount * accrual_rate, rounding=rounding)
        credit_line = await cls._accrual_payable_line(accrual, payable)
        if fresh.payment_status == "Paid" and credit_line is not None:
            payable_debit = round_float(abs(credit_line.amount_residual), rounding=rounding)
        bank_credit = round_float(amount * pay_rate, rounding=rounding)
        difference = round_float(payable_debit - bank_credit, rounding=rounding)

        # Line labels are stored data read back as content, not UI copy — the same reason
        # the posting entry above writes "Salary expense" verbatim. No employee is named:
        # the ledger records the movement, the payslip records who it was for.
        label = reference or "Salary payment"

        # Posting to the GL creates system-maintained JournalEntry/Line records
        # (invoicing_admin/bookkeeper only). The actor here is authorized for this
        # action but isn't an accounting user, so post the ledger as a system op.
        with elevate():
            entry = await JournalEntry.create(
                date=when, journal=journal.id, state="Draft",
                reference=f"Payroll payment — {slip.id}",
                currency=slip_currency_id,
            )
            lines = [
                {"entry": entry.id, "account": payable.id, "label": label,
                 "debit": payable_debit, "credit": 0.0,
                 "currency": slip_currency_id, "amount_currency": amount},
                {"entry": entry.id, "account": bank_account.id, "label": label,
                 "debit": 0.0, "credit": bank_credit,
                 "currency": slip_currency_id, "amount_currency": -amount},
            ]
            if difference:
                # Cleared more payable than the bank paid → a gain; less → a loss.
                role = "currency_exchange_gain" if difference > 0 else "currency_exchange_loss"
                fx_account = await Account.resolve_role(role, company_id=slip.company_id, required=True)
                lines.append({
                    "entry": entry.id, "account": fx_account.id, "label": label,
                    "debit": -difference if difference < 0 else 0.0,
                    "credit": difference if difference > 0 else 0.0,
                    "currency": slip_currency_id, "amount_currency": 0.0,
                })
            await JEL.create(lines)
            await entry.post()
            await get_model("Payslip").update([slip], payment_entry=entry.id)
            await cls._reconcile_payable(accrual, entry, payable, slip.currency_id, payable_debit)

    async def _accrual_payable_line(cls, accrual, payable):
        if accrual is None:
            return None
        return await get_model("JournalEntryLine").filter(
            entry=accrual.id, account=payable.id, credit__gt=0
        ).first()

    async def _reconcile_payable(cls, accrual, payment_entry, payable, currency_id, amount):
        """Match this payment against the payable THIS payslip raised.

        Matching per payslip rather than per run is what makes a partly-paid run legible in
        the books: the unmatched credits on the control account are precisely the people
        still owed, in the right amounts. `amount` is the company-currency value the
        payment cleared.

        The accrual is passed in rather than re-read off the payslip because it may have
        been raised moments ago by `_post_accrual` in this same call — the payslip record
        in hand still remembers having no entry.
        """
        Reconciliation = get_model("Reconciliation")
        if accrual is None:
            raise InternalError("A payroll payment was booked for a payslip with no accrual.")
        await accrual.fetch_related("lines")
        await payment_entry.fetch_related("lines")
        credit_line = next(
            (line for line in (accrual.lines or [])
             if line.account_id == payable.id and (line.credit) > 0),
            None,
        )
        if not credit_line:
            # Loud, not skipped: silently leaving the payment unmatched is exactly the
            # "control account shows a residue and you work the names out by hand" state
            # this whole path exists to remove. Raising here rolls the payment back.
            raise UserError(
                t(
                    "This payslip's ledger entry has no outstanding salary payable to settle "
                    "— the Net Pay Payable account has changed since it was posted."
                )
            )
        debit_line = next(
            (line for line in (payment_entry.lines or [])
             if line.account_id == payable.id and (line.debit) > 0),
            None,
        )
        if not debit_line:
            raise InternalError("The payroll payment entry is missing its payable debit line.")
        await Reconciliation.create(
            debit_line=debit_line.id,
            credit_line=credit_line.id,
            amount=amount,
            currency=currency_id,
            date=payment_entry.date,
        )

    # ---- employee benefit provisions (IAS 19) -------------------------------

    async def remeasure_benefit_provisions(cls, company_id, as_of=None):
        """Bring the company's benefit provisions to what is owed as of `as_of`.

        ONE balance per benefit, continuously true: the provision account's balance IS the
        liability. Each remeasurement measures the whole obligation afresh (every running
        contract's end-of-service benefit and untaken leave, from the same structures that
        will pay them out) and posts only the difference from the balance already carried —
        an increase is benefit expense, a decrease (a settlement drew it down, a leaver
        dropped out, a raise was reversed) releases it. There is no per-period accrual batch
        to keep in step, and running it twice books nothing the second time.

        Aggregated, like payroll: no employee is named on the ledger. Returns the entries it
        posted (empty when the books already agree).
        """
        as_of = _as_date(as_of) or await company_today(company_id)
        Payslip = get_model("Payslip")
        CurrencyRate = get_model("CurrencyRate")
        company_currency_id, rounding = await cls._company_rounding(company_id)
        posted = []
        with as_company(company_id):
            contracts = await get_model("Contract").filter(
                state="Running", company=company_id
            ).prefetch_related("employee", "salary_structure").all()
            for kind, role in _PROVISION_ROLES.items():
                obligation = 0.0
                for contract in contracts:
                    # Measured in the payroll currency, as the payslip settling it will be.
                    amount = await Payslip.benefit_obligation(contract, kind, as_of)
                    if not amount:
                        continue
                    payroll_currency = await contract.payroll_currency()
                    rate = await CurrencyRate.get_rate(
                        payroll_currency.id if payroll_currency else company_currency_id,
                        company_id, as_of, required=True,
                    )
                    obligation += round_float(amount * rate, rounding=rounding)
                obligation = round_float(obligation, rounding=rounding)
                # Nothing owed and no account to carry it: there is nothing to true up. When
                # something IS owed, an unresolvable provision is an error worth raising.
                provision, role_name = await cls._provision_account(role, company_id)
                if provision is None:
                    if obligation:
                        raise UserError(t(
                            "No account plays the {role} role. Map one under Setup → Key "
                            "Accounts.",
                            role=role_name,
                        ))
                    continue
                carried = await cls._provision_balance(company_id, provision.id, as_of)
                delta = round_float(obligation - carried, rounding=rounding)
                if not delta:
                    continue
                posted.append(await cls._post_provision_delta(
                    company_id, kind, provision, delta, as_of, company_currency_id
                ))
        return posted

    async def _provision_account(cls, role, company_id):
        """The account carrying a benefit provision: the company's mapping for the role,
        else the account this module ships for it. `(account, role name)`.

        Deliberately WITHOUT `resolve_role`'s any-account-of-the-type fallback. A true-up
        sets the account's balance to the obligation, so on a borrowed account (the first
        Non-Current Liability in the chart — a loan, say) it would "release" a balance
        that was never a provision. A provision account is either named or absent."""
        AccountRole = get_model("AccountRole")
        catalog = await AccountRole.filter(identifier=role).first()
        if not catalog:
            return None, role
        with as_company(company_id):
            mapping = await get_model("AccountRoleMapping").filter(
                company__id=company_id, role__id=catalog.id
            ).prefetch_related("account").first()
        if mapping and mapping.account:
            return mapping.account, catalog.name
        if catalog.default_account_identifier:
            Account = get_model("Account")
            account = await Account.filter(
                Q(identifier=catalog.default_account_identifier)
                & Account.company_visibility_q(company_id)
            ).first()
            if account:
                return account, catalog.name
        return None, catalog.name

    async def _provision_balance(cls, company_id, account_id, as_of):
        """The provision carried in the ledger as of `as_of` — its credit balance."""
        rows = await (
            get_model("JournalEntryLine")
            .filter(
                Q(company__id=company_id) & Q(entry__state="Posted")
                & Q(entry__date__lte=as_of) & Q(account__id=account_id)
            )
            .order_by()
            .annotate(debit=Sum("debit"), credit=Sum("credit"))
            .group_by("account__id")
            .all()
        )
        if not rows:
            return 0.0
        return float(rows[0].get("credit") or 0.0) - float(rows[0].get("debit") or 0.0)

    async def _post_provision_delta(cls, company_id, kind, provision, delta, as_of, currency_id):
        journal = await get_model("Journal").resolve_default(
            company_id, "Miscellaneous", config_key="payroll_journal"
        )
        if not journal:
            raise UserError("No Miscellaneous journal exists to post payroll to. Add one in Accounting.")
        expense = await get_model("Account").resolve_role(
            "employee_benefit_expense", company_id=company_id, required=True
        )
        # Stored labels (read back as ledger content), not UI copy.
        label = "End-of-service benefit provision" if kind == "End of Service" else "Leave liability provision"
        amount = abs(delta)
        increase = delta > 0
        with elevate():
            entry = await get_model("JournalEntry").create(
                date=as_of, journal=journal.id, state="Draft",
                reference=f"{label} — {as_of.isoformat()}", currency=currency_id,
            )
            await get_model("JournalEntryLine").create([
                {"entry": entry.id, "account": expense.id, "label": label,
                 "debit": amount if increase else 0.0, "credit": 0.0 if increase else amount,
                 "currency": currency_id, "amount_currency": delta},
                {"entry": entry.id, "account": provision.id, "label": label,
                 "debit": 0.0 if increase else amount, "credit": amount if increase else 0.0,
                 "currency": currency_id, "amount_currency": -delta},
            ])
            await entry.post()
        return entry

    async def cron_remeasure_benefit_provisions(cls):
        """Keep every company's benefit provisions current, daily — so the balance sheet
        carries what is owed on any day, not only at the last payroll run. One job per company
        (`remeasure_benefit_provisions_job`): each posts its own entries, and an error in one
        company used to undo every other company's. Returns how many it queued."""
        companies = await get_model("Company").filter().all()
        for company in companies:
            await enqueue(cls.remeasure_benefit_provisions_job, company.id,
                          key=f"benefit_provisions:{company.id}", attempts=1)
        return len(companies)

    async def remeasure_benefit_provisions_job(cls, company_id):
        """Remeasure one company's benefit provisions — a background job. A failure ends the job
        Failed, with its reason, and is reported to the administrators."""
        await cls.remeasure_benefit_provisions(company_id, await company_today(company_id))

    async def action_view_payment_entry(self):
        """Open the bank entry recorded when this salary was actually paid."""
        await self.fetch_related("payment_entry")
        if not self.payment_entry:
            raise UserError("No payment entry linked to this payslip.")
        return await get_action(model="JournalEntry", record_id=self.payment_entry.id)

    async def action_view_journal_entry(self):
        """Open the ledger entry this payslip was posted to."""
        await self.fetch_related("journal_entry")
        if not self.journal_entry:
            raise UserError("No journal entry linked to this payslip.")
        return await get_action(model="JournalEntry", record_id=self.journal_entry.id)


class PayslipRunAccounting(Model):
    """Posts a run's locked payslips to the GL. Balanced per payslip:
    debit salary expense (gross + employer); credit net-pay payable (net),
    deductions payable, and contributions payable. Reuses JournalEntry — no
    bespoke accounting."""

    __inherit__ = "PayslipRun"

    @Model.method
    async def action_post_to_gl(cls, records):
        """Raise the salary accrual for every locked payslip in the batch, and bring the
        benefit provisions to what is owed at the run's period end.

        The posting itself lives on Payslip (`_post_accrual`) because paying a payslip
        that has not been posted yet has to raise the same entry — two places building a
        payroll journal entry would drift, and only one of them would be the one an
        auditor looked at. Here it is a loop; the accounts resolve once for the run.
        """
        Payslip = get_model("Payslip")
        for run in records:
            slips = await Payslip.filter(run=run.id, state="Locked").all()
            if not slips:
                raise UserError("Lock the payslips before posting to the GL.")
            accounts = await Payslip._posting_accounts(run.company_id)
            for slip in slips:
                await Payslip._post_accrual(slip, accounts)
            await Payslip.remeasure_benefit_provisions(run.company_id, run.date_to)
