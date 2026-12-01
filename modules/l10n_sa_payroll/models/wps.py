# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
import base64
import csv
import io

# The pay a Saudi WPS wages file carries per employee (HRSD/SAMA "WPS Wages File
# Specification": MOL-BAS, MOL-HAL, MOL-OEA, MOL-DED), from the payslip's own lines.
_BASIC = ("basic",)
_HOUSING = ("housing",)


class PayslipRunSaudiWps(Model):
    """The salary data a Saudi WPS file needs, for a locked batch.

    There is no single file an employer sends: each bank takes salaries in its own format
    carrying the WPS fields, and returns the sealed file the employer uploads to Mudad. So
    this produces those fields — the employee's ID, name and IBAN, and the month's basic,
    housing, other earnings, deductions and net pay — for the bank's or Mudad's template.
    It records no payment: the bank's file is the payment instruction, not this one.
    """

    __inherit__ = "PayslipRun"

    async def _saudi_wps_rows(cls, slips):
        rows, missing = [], []
        for slip in slips:
            await slip.fetch_related("employee", "lines")
            employee = slip.employee
            if not employee or not employee.national_id or not employee.bank_account:
                missing.append(employee.name if employee else str(slip.id))
                continue
            amounts = {line.code: line.amount for line in (slip.lines or [])}
            basic = sum(amounts.get(code, 0.0) for code in _BASIC)
            housing = sum(amounts.get(code, 0.0) for code in _HOUSING)
            other = round(slip.gross - basic - housing, 2)
            rows.append([
                employee.national_id, employee.name, employee.bank_account.replace(" ", "").upper(),
                f"{basic:.2f}", f"{housing:.2f}", f"{other:.2f}", f"{slip.total_deductions:.2f}", f"{slip.net:.2f}",
            ])
        if missing:
            raise UserError(t_plural(
                "{names} has no National ID / Iqama or bank account (IBAN). Add it on the employee and try again.",
                "{names} have no National ID / Iqama or bank account (IBAN). Add them on the employees and try again.",
                count=len(missing), names=summarize_list(missing, limit=3, separator=", "),
            ))
        return rows

    @Model.method
    async def action_saudi_wps_data(cls, records):
        Payslip = get_model("Payslip")
        run = records[0]
        slips = await Payslip.filter(run=run.id, state="Locked").all()
        if not slips:
            raise UserError(t("Lock the payslips before exporting the WPS salary data."))
        rows = await cls._saudi_wps_rows(slips)
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow([
            "Employee ID", "Employee Name", "IBAN", "Basic Salary", "Housing Allowance",
            "Other Earnings", "Deductions", "Net Pay",
        ])
        writer.writerows(rows)
        return {
            "type": "file_download",
            "filename": f"WPS_{run.name or run.id}.csv",
            "content": base64.b64encode(out.getvalue().encode("utf-8")).decode("utf-8"),
            "mimetype": "text/csv",
        }
