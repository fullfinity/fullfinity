from fullfinity.engine.base import *
import base64
from datetime import date


def _as_date(v):
    return date.fromisoformat(v) if isinstance(v, str) else v


class ConfigurationWps(Model):
    """Per-company UAE WPS employer identifiers for the SIF SCR header. Stored in
    CompanyConfig under these field names — the same keys _wps_records reads."""

    __inherit__ = "Configuration"

    wps_employer_id = Char(max_length=64, company_scoped=True, description="WPS Employer ID", hint="MOL establishment / employer ID.")
    wps_bank_routing = Char(max_length=32, company_scoped=True, description="WPS Bank Routing", hint="Employer bank / agent routing code.")


class EmployeeWps(Model):
    """UAE Wage Protection System identifiers — needed to file salaries through the
    bank / MOL. UAE-specific, so they ride on this localization, not on the base
    Employee."""

    __inherit__ = "Employee"

    wps_personal_id = Char(max_length=64, description="WPS Personal ID", hint="MOL personal number / labour card number.")
    wps_routing_code = Char(max_length=32, description="Bank Routing Code", hint="The employee bank's WPS routing code.")
    iban = Char(max_length=64, description="IBAN", hint="Salary account IBAN (falls back to Bank Account if unset).")


class PayslipRunWps(Model):
    """Generates the UAE WPS SIF (Salary Information File) for a locked run: one SCR
    header (employer identifiers, totals) plus one EDR per employee (bank routing,
    IBAN, amount). Employer identifiers come from company config (wps_employer_id,
    wps_bank_routing); per-employee details from the employee's WPS fields. The result
    is a downloadable .sif file."""

    __inherit__ = "PayslipRun"

    async def _wps_records(cls, run, slips):
        CompanyConfig = get_model("CompanyConfig")
        employer_id = await CompanyConfig.get_value("wps_employer_id", run.company_id, default="") or ""
        employer_routing = await CompanyConfig.get_value("wps_bank_routing", run.company_id, default="") or ""
        d_from, d_to = _as_date(run.date_from), _as_date(run.date_to)
        total = round(sum(s.net or 0.0 for s in slips), 2)
        lines = [",".join([
            "SCR", employer_id, employer_routing,
            d_to.strftime("%Y-%m-%d"), "0900", d_to.strftime("%m%Y"),
            str(len(slips)), f"{total:.2f}", "AED",
        ])]
        for slip in slips:
            await slip.fetch_related("employee")
            emp = slip.employee
            personal_id = (emp.wps_personal_id if emp else None) or ""
            routing = (emp.wps_routing_code if emp else None) or ""
            iban = (emp.iban if emp else None) or (emp.bank_account if emp else None) or ""
            lines.append(",".join([
                "EDR", personal_id, routing, iban,
                d_from.strftime("%Y-%m-%d"), d_to.strftime("%Y-%m-%d"),
                f"{round(slip.paid_days or 0.0, 2):.2f}",
                f"{round(slip.net or 0.0, 2):.2f}", "0.00",
            ]))
        return "\r\n".join(lines) + "\r\n"

    @Model.method
    async def action_generate_wps(cls, records):
        Payslip = get_model("Payslip")
        run = records[0]
        slips = await Payslip.filter(run=run.id, state="Locked").all()
        if not slips:
            raise UserError("Lock the payslips before generating the WPS file.")
        sif = await cls._wps_records(run, slips)
        return {
            "type": "file_download",
            "filename": f"WPS_{run.name or run.id}.sif",
            "content": base64.b64encode(sif.encode("utf-8")).decode("utf-8"),
            "mimetype": "text/plain",
        }
