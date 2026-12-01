# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
import base64
from datetime import date, timezone
from zoneinfo import ZoneInfo


def _uae_now():
    """The file's creation time as the bank reads it — UAE time. Stored timestamps are UTC
    and the server's own clock can be anywhere; the UAE keeps one zone, with no daylight
    saving, so this is the whole conversion."""
    return utc_now().replace(tzinfo=timezone.utc).astimezone(ZoneInfo("Asia/Dubai"))


def _as_date(v):
    return date.fromisoformat(v) if isinstance(v, str) else v


def _money(value):
    return f"{round(value or 0.0, 2):.2f}"


# The contract's fixed pay; anything else earned in the month (overtime, a bonus) is the
# SIF's variable income, itemised on an EVP record.
_FIXED = ("basic", "housing", "transport", "other_allowances")


class ConfigurationWps(Model):
    """Per-company UAE WPS employer identifiers for the SIF control record. Stored in
    CompanyConfig under these field names — the same keys `_wps_records` reads."""

    __inherit__ = "Configuration"

    wps_employer_id = Char(max_length=64, company_scoped=True, groups=["payroll_manager"], description="WPS Employer ID", hint="The establishment number MOHRE gave the company (13 digits).")
    wps_bank_routing = Char(max_length=32, company_scoped=True, groups=["payroll_manager"], description="WPS Bank Routing", hint="The 9-digit WPS routing code of the bank the salaries are paid from.")


class EmployeeWps(Model):
    """UAE Wage Protection System identifiers — needed to file salaries through the
    bank / MOHRE. UAE-specific, so they ride on this localization, not on the base
    Employee."""

    __inherit__ = "Employee"

    wps_personal_id = Char(max_length=64, description="WPS Personal ID", hint="The 14-digit person ID MOHRE prints on the labour card.")
    wps_routing_code = Char(max_length=32, description="Bank Routing Code", hint="The 9-digit WPS routing code of the employee's bank or exchange house.")
    iban = Char(max_length=64, description="IBAN", hint="Salary account IBAN (falls back to Bank Account if unset).")


class PayslipRunWps(Model):
    """The UAE WPS Salary Information File (SIF) for a locked batch, in the layout the
    Central Bank's WPS publishes through the banks: per employee an EDR (and an EVP
    itemising variable pay, when there is some), then one SCR control record LAST, comma
    separated, no header. Employer identifiers come from company config, per-employee
    ones from the employee's WPS fields.

    Issuing the file IS the payment instruction — the bank credits each EDR from it — so
    the payslips it covers are recorded as paid, with the file as their reference.
    """

    __inherit__ = "PayslipRun"

    async def _wps_records(cls, run, slips, created):
        CompanyConfig = get_model("CompanyConfig")
        employer_id = (await CompanyConfig.get_value("wps_employer_id", run.company_id, default="") or "").strip()
        employer_routing = (await CompanyConfig.get_value("wps_bank_routing", run.company_id, default="") or "").strip()
        if not (employer_id.isdigit() and len(employer_id) <= 13 and employer_routing.isdigit() and len(employer_routing) == 9):
            raise UserError(t(
                "Set the company's WPS Employer ID (up to 13 digits) and WPS Bank Routing (9 digits) "
                "in Payroll settings first."
            ))
        d_from, d_to = _as_date(run.date_from), _as_date(run.date_to)
        if (d_from.year, d_from.month) != (d_to.year, d_to.month):
            raise UserError(t("A WPS file covers one calendar month. Use a batch that starts and ends in the same month."))
        lines, missing, total = [], [], 0.0
        for slip in slips:
            await slip.fetch_related("employee", "lines")
            employee = slip.employee
            person = (employee.wps_personal_id or "").strip() if employee else ""
            routing = (employee.wps_routing_code or "").strip() if employee else ""
            iban = ((employee.iban or employee.bank_account or "") if employee else "").replace(" ", "").upper()
            if not (person.isdigit() and len(person) <= 14 and routing.isdigit() and len(routing) == 9 and len(iban) == 23):
                missing.append(employee.name if employee else str(slip.id))
                continue
            amounts = {line.code: line.amount for line in (slip.lines or [])}
            variable = round(max(0.0, slip.gross - sum(amounts.get(code, 0.0) for code in _FIXED)), 2)
            fixed = round(slip.net - variable, 2)
            unpaid = await slip._unpaid_time_off_days(slip.employee_id, d_from, d_to)
            lines.append(",".join([
                "EDR", person.zfill(14), routing, iban, d_from.isoformat(), d_to.isoformat(),
                str((d_to - d_from).days + 1), _money(fixed), _money(variable), str(int(round(unpaid))),
            ]))
            if variable:
                overtime = round(min(amounts.get("overtime", 0.0), variable), 2)
                # Housing, conveyance, medical, annual passage, overtime, all other, leave encashment.
                lines.append(",".join([
                    "EVP", person.zfill(14), routing, "0.00", "0.00", "0.00", "0.00",
                    _money(overtime), _money(variable - overtime), "0.00",
                ]))
            total += fixed + variable
        if missing:
            raise UserError(t_plural(
                "{names} has no valid WPS Personal ID (up to 14 digits), Bank Routing Code (9 digits) or IBAN (23 characters).",
                "{names} have no valid WPS Personal ID (up to 14 digits), Bank Routing Code (9 digits) or IBAN (23 characters).",
                count=len(missing), names=summarize_list(missing, limit=3, separator=", "),
            ))
        lines.append(",".join([
            "SCR", employer_id.zfill(13), employer_routing, created.date().isoformat(), created.strftime("%H%M"),
            d_to.strftime("%m%Y"), str(len(slips)), _money(total), "AED", (run.name or "")[:35].replace(",", " "),
        ]))
        filename = f"{employer_id.zfill(13)}{created.strftime('%y%m%d%H%M%S')}.SIF"
        return "\r\n".join(lines) + "\r\n", filename

    @Model.method
    async def action_generate_wps(cls, records):
        """Build the SIF and record that the salaries in it have been filed for payment.
        Re-generating is safe: a payslip that already owes nothing is skipped, so the
        file is rebuilt without a second payment."""
        Payslip = get_model("Payslip")
        run = records[0]
        slips = await Payslip.filter(run=run.id, state="Locked").all()
        if not slips:
            raise UserError(t("Lock the payslips before generating the WPS file."))
        sif, filename = await cls._wps_records(run, slips, _uae_now())
        await Payslip.register_payment(slips, when=_as_date(run.date_to), reference=filename)
        return {
            "type": "file_download",
            "filename": filename,
            "content": base64.b64encode(sif.encode("utf-8")).decode("utf-8"),
            "mimetype": "text/plain",
        }
