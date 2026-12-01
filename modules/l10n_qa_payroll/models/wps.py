# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
import base64
import csv
import io
from datetime import date, timedelta, timezone
from zoneinfo import ZoneInfo

# Qatar's Wage Protection System Salary Information File (SIF), as the Ministry of Labour
# and Qatar Central Bank specify it (QCB Circular 2020/7; the banks publish it, e.g.
# Commercial Bank of Qatar's "WPS File Format Specifications"): CSV per RFC 4180, row 1 the
# header titles, row 2 the header values, row 3 the record titles, one record per employee
# from row 4. Paying through WPS is mandatory (Labour Law Art. 66 as amended by Law 1/2015),
# within seven days of the 1st of the month (Ministerial Decision 50 of 2026).

_HEADER_TITLES = [
    "Employer EID", "File Creation Date", "File Creation Time", "Payer EID", "Payer QID",
    "Payer Bank Short Name", "Payer IBAN", "Salary Year and Month", "Total Salaries",
    "Total Records", "SIF Version",
]
_RECORD_TITLES = [
    "Record Sequence", "Employee QID", "Employee Visa ID", "Employee Name",
    "Employee Bank Short Name", "Employee Account", "Salary Frequency", "Number of Working days",
    "Net Salary", "Basic Salary", "Extra hours", "Extra income", "Deductions", "Payment Type",
    "Notes / Comments", "Housing Allowance", "Food Allowance", "Transportation Allowance",
    "Over Time Allowance", "Deduction Reason Code", "Extra Field 1", "Extra Field 2",
]

# WPS deduction reasons: a record with deductions must name ONE.
_REASON_WORKING_HOURS = "01"   # unpaid absence
_REASON_ADVANCES = "04"        # an advance being taken back
_REASON_OTHER = "99"           # anything else — the notes then say what

# Why an off-cycle payslip exists, in the SIF's own Payment Type vocabulary.
_PAYMENT_TYPE = {
    "Regular": "Normal Payment",
    "Termination": "Final Settlement",
    "Leave Encashment": "Settlement Payment",
    "Leave Advance": "Settlement Payment",
}


def _qatar_now():
    """The file's creation time as the bank reads it — Qatar time (one zone, no daylight
    saving). Stored timestamps are UTC and the server can be anywhere."""
    return utc_now().replace(tzinfo=timezone.utc).astimezone(ZoneInfo("Asia/Qatar"))


def _as_date(value):
    return date.fromisoformat(value) if isinstance(value, str) else value


def _money(value):
    return f"{round(value or 0.0, 2):.2f}"


def _digits(value):
    return (value or "").replace(" ", "").strip()


class ConfigurationQatarWps(Model):
    """The employer's WPS identifiers, per company — read by the SIF header."""

    __inherit__ = "Configuration"

    qa_wps_employer_eid = Char(
        max_length=8, company_scoped=True, groups=["payroll_manager"],
        description="WPS Establishment ID",
        hint="The company's establishment ID from its Computer Card (7 or 8 digits).",
    )
    qa_wps_bank = Char(
        max_length=4, company_scoped=True, groups=["payroll_manager"],
        description="WPS Bank Code",
        hint="The WPS short code of the bank the salaries are paid from, e.g. QNB, CBQ, DBQ, QIB.",
    )
    qa_wps_iban = Char(
        max_length=29, company_scoped=True, groups=["payroll_manager"],
        description="WPS Account IBAN",
        hint="The IBAN of the account the salaries are paid from (29 characters).",
    )


class EmployeeQatarWps(Model):
    """What a Qatar SIF record needs beyond the employee's own record: the WPS code of
    their bank, and a visa ID for someone who has no Qatar ID yet. The Qatar ID is the
    employee's National ID; the account is their Bank Account (an IBAN when their bank is
    not the payer's)."""

    __inherit__ = "Employee"

    qa_wps_bank = Char(
        max_length=4, description="WPS Bank Code", groups=["hr_manager"],
        hint="The WPS short code of the employee's bank, e.g. QNB, CBQ, DBQ, QIB.",
    )
    qa_visa_id = Char(
        max_length=12, description="Visa ID", groups=["hr_manager"],
        hint="Only for someone who has no Qatar ID card yet — the SIF then identifies them by visa.",
    )


class PayslipQatarWps(Model):
    """Builds the Salary Information File for a set of locked payslips."""

    __inherit__ = "Payslip"

    async def qatar_sif(cls, slips, company_id, created):
        """(file text, file name) of the SIF paying `slips` — one record per employee."""
        CompanyConfig = get_model("CompanyConfig")
        eid = _digits(await CompanyConfig.get_value("qa_wps_employer_eid", company_id, default=""))
        bank = _digits(await CompanyConfig.get_value("qa_wps_bank", company_id, default="")).upper()
        iban = _digits(await CompanyConfig.get_value("qa_wps_iban", company_id, default="")).upper()
        if not (eid.isdigit() and 7 <= len(eid) <= 8 and 2 <= len(bank) <= 4 and len(iban) == 29):
            raise UserError(t(
                "Set the company's WPS Establishment ID (7 or 8 digits), WPS Bank Code and WPS "
                "Account IBAN (29 characters) in Payroll settings first."
            ))
        months = {(_as_date(s.date_to).year, _as_date(s.date_to).month) for s in slips}
        if len(months) != 1:
            raise UserError(t("A WPS file pays one salary month. Choose payslips that end in the same month."))
        employees = [s.employee_id for s in slips]
        if len(set(employees)) != len(employees):
            raise UserError(t(
                "A WPS file carries one record per employee, and these payslips name someone "
                "twice. Pay the off-cycle payslip in a file of its own."
            ))

        records, missing, total = [], [], 0.0
        for sequence, slip in enumerate(slips, start=1):
            await slip.fetch_related("employee", "lines")
            employee = slip.employee
            qid = _digits(employee.national_id)
            visa = _digits(employee.qa_visa_id)
            account = _digits(employee.bank_account).upper()
            emp_bank = _digits(employee.qa_wps_bank).upper()
            identified = (qid.isdigit() and len(qid) == 11) or (visa and len(visa) <= 12)
            if not (identified and account and 2 <= len(emp_bank) <= 4):
                missing.append(employee.name)
                continue
            amounts = {}
            for line in slip.lines or []:
                amounts[line.code] = amounts.get(line.code, 0.0) + line.amount
            basic = round(amounts.get("basic", 0.0), 2)
            if basic <= 0 and slip.settlement_type == "Regular":
                raise UserError(t(
                    "{employee}'s payslip has no basic salary, and a WPS record needs one.",
                    employee=employee.name,
                ))
            deductions = round(slip.total_deductions, 2)
            # The SIF reads Net = Basic + Extra income − Deductions; every other earning
            # (allowances, overtime, a leave advance) is extra income.
            extra = round(slip.net + deductions - basic, 2)
            reason, notes = await cls._qatar_deduction_reason(slip, deductions)
            records.append([
                f"{sequence:06d}",
                "" if visa and not qid else qid,
                visa if visa and not qid else "",
                employee.name[:70],
                emp_bank,
                account,
                "M",
                str(await cls._qatar_days_worked(slip)),
                _money(slip.net),
                _money(basic),
                f"{round(slip.overtime_hours, 2):g}",
                _money(extra),
                _money(deductions),
                _PAYMENT_TYPE.get(slip.settlement_type, "Normal Payment"),
                notes,
                _money(amounts.get("housing", 0.0)),
                _money(amounts.get("food", 0.0)),
                _money(amounts.get("transport", 0.0)),
                _money(amounts.get("overtime", 0.0)),
                reason,
                "",
                "",
            ])
            total += slip.net
        if missing:
            raise UserError(t_plural(
                "{names} has no Qatar ID (11 digits) or Visa ID, Bank Account or WPS Bank Code.",
                "{names} have no Qatar ID (11 digits) or Visa ID, Bank Account or WPS Bank Code.",
                count=len(missing), names=summarize_list(missing, limit=3, separator=", "),
            ))

        month = _as_date(slips[0].date_to)
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\r\n")
        writer.writerow(_HEADER_TITLES)
        writer.writerow([
            eid, created.strftime("%Y%m%d"), created.strftime("%H%M"), eid, "", bank, iban,
            month.strftime("%Y%m"), _money(total), str(len(records)), "",
        ])
        writer.writerow(_RECORD_TITLES)
        writer.writerows(records)
        filename = f"SIF_{eid}_{bank}_{created.strftime('%Y%m%d')}_{created.strftime('%H%M')}.csv"
        return out.getvalue(), filename

    async def _qatar_days_worked(cls, slip):
        """Days worked in the salary month, out of 30 — every day of approved time off
        taken off, so a month spent on leave reads 0, as the SIF asks."""
        if slip.settlement_type != "Regular":
            return 0
        d_from, d_to = _as_date(slip.date_from), _as_date(slip.date_to)
        requests = await get_model("TimeOffRequest").filter(
            Q(employee__id=slip.employee_id) & Q(state="Approved")
            & Q(date_from__lte=d_to) & Q(date_to__gte=d_from)
        ).all()
        away = set()
        for request in requests:
            day = max(_as_date(request.date_from), d_from)
            while day <= min(_as_date(request.date_to), d_to):
                away.add(day)
                day += timedelta(days=1)
        return max(0, 30 - len(away))

    async def _qatar_deduction_reason(cls, slip, deductions):
        """(reason code, notes) for a record's deductions. One code per record: unpaid days
        alone are working hours, an advance taken back alone is an advance, and anything
        else — social insurance, or a mix — is "other", which the notes then explain."""
        if not deductions:
            return "", ""
        lines = [line for line in (slip.lines or []) if line.component_type == "Deduction" and line.amount]
        codes = {line.code for line in lines}
        if codes == {"unpaid_days"}:
            return _REASON_WORKING_HOURS, ""
        if codes == {"leave_advance_recovery"}:
            return _REASON_ADVANCES, ""
        # Notes are free text the bank reads, written in the source language like the line
        # labels they repeat.
        names = summarize_list([line.name for line in lines], limit=3, separator=", ")
        return _REASON_OTHER, f"Deductions: {names}"[:300]

    async def _qatar_sif_download(cls, slips, company_id):
        if not slips:
            raise UserError(t("Lock the payslips before generating the WPS file."))
        sif, filename = await cls.qatar_sif(slips, company_id, _qatar_now())
        # Issuing the file IS the payment instruction — the bank pays each record from it —
        # so the payslips it covers are recorded as paid, with the file as their reference.
        # Paying again is safe: a payslip that owes nothing is skipped.
        await cls.register_payment(slips, when=_as_date(slips[0].date_to), reference=filename)
        return {
            "type": "file_download",
            "filename": filename,
            "content": base64.b64encode(sif.encode("utf-8")).decode("utf-8"),
            "mimetype": "text/csv",
        }

    @Model.method
    async def action_generate_qatar_wps(cls, records):
        """The SIF for one off-cycle payslip — a final settlement, a leave advance."""
        slips = [slip for slip in records if slip.state == "Locked"]
        if len(slips) != len(records):
            raise UserError(t("Lock the payslip before generating its WPS file."))
        return await cls._qatar_sif_download(slips, slips[0].company_id)


class PayslipRunQatarWps(Model):
    """The SIF for a locked pay run."""

    __inherit__ = "PayslipRun"

    @Model.method
    async def action_generate_qatar_wps(cls, records):
        Payslip = get_model("Payslip")
        run = records[0]
        slips = await Payslip.filter(run=run.id, state="Locked").all()
        return await Payslip._qatar_sif_download(slips, run.company_id)
