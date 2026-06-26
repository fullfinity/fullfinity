from fullfinity.engine.base import *
from datetime import date


class PayslipAccounting(Model):
    """Links a payslip to its posted journal entry."""

    __inherit__ = "Payslip"

    journal_entry = ManyToOne("JournalEntry", related_name="payslips", on_delete="SET NULL", description="Journal Entry")


class PayslipRunAccounting(Model):
    """Posts a run's locked payslips to the GL. Balanced per payslip:
    debit salary expense (gross + employer); credit net-pay payable (net),
    deductions payable, and contributions payable. Reuses JournalEntry — no
    bespoke accounting."""

    __inherit__ = "PayslipRun"

    async def _cfg(self, key):
        return await get_model("CompanyConfig").get_value(key, self.company_id)

    @Model.method
    async def action_post_to_gl(cls, records):
        JournalEntry = get_model("JournalEntry")
        JEL = get_model("JournalEntryLine")
        Payslip = get_model("Payslip")
        for run in records:
            journal_id = await run._cfg("payroll_journal")
            expense_id = await run._cfg("salary_expense_account")
            net_payable_id = await run._cfg("net_pay_payable_account")
            deduction_payable_id = await run._cfg("deduction_payable_account")
            contribution_payable_id = await run._cfg("contribution_payable_account")
            if not (journal_id and expense_id and net_payable_id):
                raise UserError("Configure the payroll journal, salary expense and net-pay payable accounts in Settings → Payroll.")

            slips = await Payslip.filter(run=run.id, state="Locked").all()
            if not slips:
                raise UserError("Lock the payslips before posting to the GL.")
            for slip in slips:
                if slip.journal_entry_id:
                    continue
                # Guardrail: never post illustrative/unverified payroll to the books.
                await slip.fetch_related("contract")
                if slip.contract:
                    await slip.contract.fetch_related("salary_structure")
                    struct = slip.contract.salary_structure
                    if struct and not struct.verified:
                        raise UserError(
                            f"Salary structure '{struct.name}' is not verified — its rates have not "
                            "been confirmed against the tax authority for the stated year. Verify it "
                            "before posting payroll to the GL."
                        )
                gross = round(slip.gross or 0.0, 2)
                deductions = round(slip.total_deductions or 0.0, 2)
                net = round(slip.net or 0.0, 2)
                employer = round(slip.employer_cost or 0.0, 2)
                if gross <= 0:
                    continue

                await slip.fetch_related("employee")
                contact_id = None
                if slip.employee:
                    await slip.employee.fetch_related("work_contact")
                    if slip.employee.work_contact:
                        contact_id = slip.employee.work_contact.id

                entry = await JournalEntry.create(
                    number="Draft", date=slip.date_to, journal=journal_id,
                    state="Draft", reference=f"Payroll — {slip.id}",
                )
                lines = [{
                    "entry": entry.id, "account": expense_id, "label": "Salary expense",
                    "debit": round(gross + employer, 2), "credit": 0.0, "contact": contact_id,
                }, {
                    "entry": entry.id, "account": net_payable_id, "label": "Net pay payable",
                    "debit": 0.0, "credit": net, "contact": contact_id,
                }]
                if deductions and deduction_payable_id:
                    lines.append({"entry": entry.id, "account": deduction_payable_id, "label": "Deductions payable", "debit": 0.0, "credit": deductions, "contact": contact_id})
                if employer and contribution_payable_id:
                    lines.append({"entry": entry.id, "account": contribution_payable_id, "label": "Contributions payable", "debit": 0.0, "credit": employer, "contact": contact_id})
                await JEL.create(lines)
                await entry.post()
                await Payslip.update([slip], journal_entry=entry.id)
