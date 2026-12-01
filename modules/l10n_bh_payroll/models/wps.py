# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
import base64
import io
from datetime import date

from openpyxl import Workbook

# LMRA's WPS salary file template (lmra.gov.bh/files/cms/shared/wps-salary-file.xlsx),
# sheet and header row exactly as published.
_SHEET = "WPS - Salary File"
_HEADER = [
    "CPR/GCC ID", "Worker Name", "IBAN/Wallet Number", "Currency", "Fixed Salary",
    "Social Allowance", "Variable Salary BHD", "Total Amount BHD", "Salary Month", "Salary Year",
]
# The contract's fixed pay; anything else earned in the month (overtime, a bonus) is
# variable salary.
_FIXED = ("basic", "social_allowance", "housing", "transport", "other_allowances")


def _as_date(value):
    return date.fromisoformat(value) if isinstance(value, str) else value


class PayslipRunBahrainWps(Model):
    """The LMRA Wage Protection System salary file for a locked batch.

    Uploaded in LMRA's Expat Management System and approved through the employer's bank,
    which pays from it — so the file IS the payment instruction, and the payslips it
    covers are recorded as paid, with the file as their reference. Re-generating is safe:
    a payslip that already owes nothing is skipped.

    Total = Fixed + Social Allowance + Variable is what the worker receives: the net pay.
    The social allowance and the month's variable earnings are stated as they are, and
    the fixed salary is the rest, so deductions come off the fixed part.
    """

    __inherit__ = "PayslipRun"

    async def _bahrain_wps_rows(cls, run, slips):
        period = _as_date(run.date_to)
        rows, missing = [], []
        for slip in slips:
            await slip.fetch_related("employee", "lines", "currency")
            employee = slip.employee
            if not employee or not employee.national_id or not employee.bank_account:
                missing.append(employee.name if employee else str(slip.id))
                continue
            amounts = {line.code: line.amount for line in (slip.lines or [])}
            social = round(amounts.get("social_allowance", 0.0), 3)
            fixed_earned = sum(amounts.get(code, 0.0) for code in _FIXED)
            variable = round(max(0.0, slip.gross - fixed_earned), 3)
            total = round(slip.net, 3)
            rows.append([
                employee.national_id, employee.name, employee.bank_account.replace(" ", "").upper(),
                slip.currency.name if slip.currency else "BHD",
                round(total - social - variable, 3), social, variable, total, period.month, period.year,
            ])
        if missing:
            raise UserError(t_plural(
                "{names} has no CPR or bank account (IBAN). Add it on the employee and try again.",
                "{names} have no CPR or bank account (IBAN). Add them on the employees and try again.",
                count=len(missing), names=summarize_list(missing, limit=3, separator=", "),
            ))
        if len(rows) > 1000:
            raise UserError(t("LMRA accepts at most 1,000 workers in one salary file. Split the batch and try again."))
        return rows

    @Model.method
    async def action_bahrain_wps_file(cls, records):
        Payslip = get_model("Payslip")
        run = records[0]
        slips = await Payslip.filter(run=run.id, state="Locked").all()
        if not slips:
            raise UserError(t("Lock the payslips before generating the WPS salary file."))
        rows = await cls._bahrain_wps_rows(run, slips)
        book = Workbook()
        sheet = book.active
        sheet.title = _SHEET
        sheet.append(_HEADER)
        for row in rows:
            sheet.append(row)
        out = io.BytesIO()
        book.save(out)
        filename = f"WPS_{run.name or run.id}.xlsx"
        await Payslip.register_payment(slips, when=_as_date(run.date_to), reference=filename)
        return {
            "type": "file_download",
            "filename": filename,
            "content": base64.b64encode(out.getvalue()).decode("utf-8"),
            "mimetype": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        }
