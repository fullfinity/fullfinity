# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
import base64
from datetime import date, timezone
from zoneinfo import ZoneInfo

# Payment codes of the CPF EZPay (FTP) file, by what the line pays.
_CPF, _SDL = "01", "11"
_FUND_CODES = {"MBMF": "02", "SINDA": "03", "CDAC": "04", "ECF": "05"}
# Characters CPF refuses anywhere in the file.
_FORBIDDEN = set('_+$<>:;?!=[]`^|\\"~')


def _singapore_now():
    """The file's creation time as CPF Board reads it — Singapore time. Stored timestamps are
    UTC and the server's own clock can be anywhere; Singapore keeps one zone, with no daylight
    saving, so this is the whole conversion."""
    return utc_now().replace(tzinfo=timezone.utc).astimezone(ZoneInfo("Asia/Singapore"))


def _as_date(value):
    return date.fromisoformat(value) if isinstance(value, str) else value


def _amount(value, digits):
    """9(n)V99: the amount in cents, zero-padded, decimal point implied."""
    return f"{int(round((value or 0.0) * 100)):0{digits + 2}d}"


def _text(value, width):
    clean = "".join(" " if ch in _FORBIDDEN else ch for ch in (value or ""))
    return clean[:width].ljust(width)


class ConfigurationCpf(Model):
    """The company's CPF Submission Number (CSN): UEN + payment type + serial number."""

    __inherit__ = "Configuration"

    sg_cpf_uen = Char(max_length=10, company_scoped=True, groups=["payroll_manager"], description="CPF UEN",
                      hint="The company's Unique Entity Number, as registered with CPF Board.")
    sg_cpf_payment_type = Char(max_length=3, company_scoped=True, default="PTE", groups=["payroll_manager"],
                               description="CPF Payment Type", hint="The CSN's payment type — PTE for most employers.")
    sg_cpf_serial = Char(max_length=2, company_scoped=True, default="01", groups=["payroll_manager"],
                         description="CPF Serial Number", hint="The CSN's two-digit serial number.")


class PayslipRunCpf(Model):
    """The CPF EZPay (FTP) file for a locked batch, in CPF Board's layout ("CPF EZPay (FTP)
    File Specifications", effective 16 January 2025): fixed 150-byte records — a header, a
    summary per payment code (CPF, each self-help group fund, SDL), a detail per employee
    for CPF and the funds, and a trailer. SDL has no detail record; its total is rounded
    down to the dollar, as CPF requires. It records no payment: CPF collects by GIRO."""

    __inherit__ = "PayslipRun"

    async def _cpf_file(cls, run, slips, created):
        CompanyConfig = get_model("CompanyConfig")
        uen = (await CompanyConfig.get_value("sg_cpf_uen", run.company_id, default="") or "").strip().upper()
        ptype = (await CompanyConfig.get_value("sg_cpf_payment_type", run.company_id, default="PTE") or "PTE").strip().upper()
        sno = (await CompanyConfig.get_value("sg_cpf_serial", run.company_id, default="01") or "01").strip()
        if not (9 <= len(uen) <= 10 and len(ptype) == 3 and len(sno) == 2):
            raise UserError(t("Set the company's CPF UEN, Payment Type and Serial Number in Payroll settings first."))
        d_from, d_to = _as_date(run.date_from), _as_date(run.date_to)
        month = f"{d_to.year:04d}{d_to.month:02d}"
        advice = "01"
        key = f"F{{}}{uen.ljust(10)}{ptype}{sno} {advice}"

        details, missing = [], []
        totals = {_CPF: 0.0, _SDL: 0.0, **{code: 0.0 for code in _FUND_CODES.values()}}
        donors = {code: 0 for code in _FUND_CODES.values()}
        for slip in slips:
            await slip.fetch_related("employee", "lines", "contract")
            employee = slip.employee
            amounts = {line.code: line.amount for line in (slip.lines or [])}
            cpf = round(amounts.get("cpf_emp", 0.0) + amounts.get("cpf_er", 0.0), 2)
            totals[_SDL] += amounts.get("sdl", 0.0)
            if not cpf and not amounts.get("shg", 0.0):
                continue
            account = (employee.national_id or "").strip().upper() if employee else ""
            if len(account) != 9:
                missing.append(employee.name if employee else str(slip.id))
                continue
            name = employee.name
            if cpf:
                hired = employee.hire_date and (employee.hire_date.year, employee.hire_date.month) == (d_to.year, d_to.month)
                end = slip.contract.date_end if slip.contract else None
                leaving = end and (end.year, end.month) == (d_to.year, d_to.month)
                status = "O" if hired and leaving else "N" if hired else "L" if leaving else "E"
                details.append(key.format("1") + month + _CPF + account + _amount(cpf, 10)
                               + _amount(slip.cpf_ordinary_wages, 8) + _amount(slip.cpf_additional_wages, 8)
                               + status + _text(name, 66) + " " * 14)
                totals[_CPF] += cpf
            fund = employee.sg_shg_fund
            if fund and amounts.get("shg", 0.0):
                code = _FUND_CODES[fund]
                details.append(key.format("1") + month + code + account + _amount(amounts["shg"], 10)
                               + _amount(0, 8) + _amount(0, 8) + " " + _text(name, 66) + " " * 14)
                totals[code] += amounts["shg"]
                donors[code] += 1
        if missing:
            raise UserError(t_plural(
                "{names} has no CPF account number (the 9-character NRIC). Add it as the employee's National ID.",
                "{names} have no CPF account number (the 9-character NRIC). Add it as the employees' National ID.",
                count=len(missing), names=summarize_list(missing, limit=3, separator=", "),
            ))
        totals[_SDL] = float(int(totals[_SDL] + 1e-9))
        summaries = []
        for code in (_CPF, *_FUND_CODES.values(), _SDL):
            if totals[code]:
                summaries.append(key.format("0") + month + code + _amount(totals[code], 10)
                                 + f"{donors.get(code, 0):07d}" + " " * 103)
        header = key.format(" ") + created.strftime("%Y%m%d%H%M%S") + "FTP.DTL".ljust(13) + " " * 103
        records = [header, *summaries, *details]
        trailer = key.format("9") + f"{len(records) + 1:07d}" + _amount(sum(totals.values()), 13) + " " * 108
        records.append(trailer)
        filename = f"{uen}{ptype}{sno}{d_to.strftime('%b').upper()}{d_to.year}{advice}.DTL"
        return "\r\n".join(records) + "\r\n", filename

    @Model.method
    async def action_cpf_file(cls, records):
        Payslip = get_model("Payslip")
        run = records[0]
        slips = await Payslip.filter(run=run.id, state="Locked").all()
        if not slips:
            raise UserError(t("Lock the payslips before generating the CPF file."))
        content, filename = await cls._cpf_file(run, slips, _singapore_now())
        return {
            "type": "file_download",
            "filename": filename,
            "content": base64.b64encode(content.encode("ascii", "replace")).decode("ascii"),
            "mimetype": "text/plain",
        }
