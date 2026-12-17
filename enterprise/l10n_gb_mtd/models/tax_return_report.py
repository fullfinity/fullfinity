# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Filing from the Tax Return screen, for a company that files the UK VAT return.

The Tax Return already shows the nine VAT100 boxes for any dates. For a UK company it also
offers HMRC's own periods, and on one of them says where the return stands at HMRC: open
(with Submit to HMRC once the period has ended), filed from here (with HMRC's receipt), or
filed elsewhere. One screen for the return, whether it is read, printed or filed.
"""

from datetime import timedelta

from fullfinity.engine.base import *
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.template_compiler import format_monetary
from fullfinity.engine.utils import is_zero

from .hmrc_integration import vrn_of

_COLORS = {"Open": "blue", "Submitted": "green", "Filed Elsewhere": "gray"}


class MtdTaxReturnReport(Model):
    __inherit__ = "FinancialReportData"

    async def extend_report(self, result):
        result = await super().extend_report(result)
        if self.report_type != "Tax Return" or not self.company_id:
            return result
        uk = await get_model("Module").filter(identifier="l10n_gb").first()
        localization = await get_model("CompanyConfig").get_value("fiscal_localization", self.company_id)
        if not uk or not localization or int(localization) != uk.id:
            return result

        with as_company(self.company_id):
            company = await get_model("Company").filter(id=self.company_id).first()
            integration = await get_model("Integration").hmrc()
            returns = await get_model("MtdVatReturn").filter(company=self.company_id).order_by("period_start DESC").all()

        # HMRC's own periods replace the company's return periods — once there are any.
        status = {"Open": t("Open"), "Submitted": t("Filed"), "Filed Elsewhere": t("Filed elsewhere")}
        if returns:
            result["periods"] = [
                {"label": f"{r.name} · {status.get(r.state, r.state)}", "date_from": r.period_start.isoformat(),
                 "date_to": r.period_end.isoformat(), "status": r.state, "color": _COLORS.get(r.state, "gray")}
                for r in returns
            ]
        # Where the screen opens when the user has not picked dates: the next return to file
        # (the oldest open period that has ended), else the period under way, else the latest.
        today = await company_today(self.company_id)
        due = sorted((r for r in returns if r.state == "Open" and r.period_end < today), key=lambda r: r.period_start)
        current = [r for r in returns if r.state == "Open"]
        opening = (due or current or returns or [None])[0]
        if opening is not None:
            result["default_period"] = {"date_from": opening.period_start.isoformat(),
                                        "date_to": opening.period_end.isoformat()}
        actions = []
        if integration.hmrc_connected and vrn_of(company.tax_number):
            actions.append({"label": t("Fetch Periods from HMRC"), "model": "MtdVatReturn",
                            "method": "action_fetch_periods", "icon": "RefreshCw"})
        else:
            result["notice"] = {
                "title": t("Not connected to HMRC"), "color": "orange",
                "text": t("To file this return with HMRC, enter the company's VAT registration number as "
                          "its Tax ID and connect it in Integrations → HMRC Making Tax Digital."),
            }

        selected = next((r for r in returns if r.period_start == self.date_from and r.period_end == self.date_to), None)
        if selected is not None:
            result["notice"] = await self._hmrc_notice(selected)
            if selected.state == "Open" and selected.period_end < today and integration.hmrc_connected:
                actions.append({"label": t("Submit to HMRC"), "model": "MtdVatReturn",
                                "method": "action_open_submit", "record_id": selected.id,
                                "icon": "Send", "primary": True})
            if selected.state == "Submitted":
                actions.append({"label": t("Check What Is Owed"), "model": "MtdVatReturn",
                                "method": "action_check_liability", "record_id": selected.id, "icon": "Search"})
        elif returns and "notice" not in result:
            result["notice"] = {
                "title": t("HMRC VAT periods"), "color": "blue",
                "text": t("Choose one of HMRC's periods to see where its return stands and to file it."),
            }
        result["actions"] = actions
        return result

    async def _hmrc_notice(self, vat_return):
        currency = None
        await vat_return.fetch_related("company", "company__currency", "submitted_by")
        if vat_return.company and vat_return.company.currency:
            currency = vat_return.company.currency

        number_format = await ambient_number_locale()

        def money(value):
            return format_monetary(value, currency, locale=number_format)

        if vat_return.state == "Submitted":
            rows = [
                {"label": t("Submitted"), "value": readable_datetime(vat_return.submitted_at) if vat_return.submitted_at else ""},
                {"label": t("Submitted By"), "value": vat_return.submitted_by.display_name if vat_return.submitted_by else ""},
                {"label": t("Form Bundle Number"), "value": vat_return.form_bundle_number or ""},
                {"label": t("Box 5 as Filed"), "value": money(vat_return.box_5)},
            ]
            if vat_return.charge_reference:
                rows.append({"label": t("Payment Reference"), "value": vat_return.charge_reference})
            if vat_return.outstanding_amount is not None:
                rows.append({"label": t("Outstanding at HMRC"), "value": money(vat_return.outstanding_amount)})
            notice = {"title": t("Filed with HMRC"), "color": "green", "rows": rows}
            live = await vat_return._computed_boxes()
            if is_zero(live["box_5"] - vat_return.box_5, digits=2):
                return notice
            notice["color"] = "orange"
            notice["text"] = t("The books have changed since this return was filed: Box 5 now reads {now}. "
                               "Correct the difference in your next return, or by a voluntary disclosure to "
                               "HMRC if it is too large to.", now=money(live["box_5"]))
            return notice
        if vat_return.state == "Filed Elsewhere":
            return {"title": t("Filed outside Fullfinity"), "color": "gray",
                    "text": t("HMRC already has a return for this period, sent from other software.")}
        if vat_return.period_end >= await company_today(vat_return.company_id):
            text = t("Due {due}. It can be filed once the period has ended, from {date}.",
                     due=readable_date(vat_return.due_date) if vat_return.due_date else "",
                     date=readable_date(vat_return.period_end + timedelta(days=1)))
        else:
            text = t("Due {due}. Review the boxes below, then Submit to HMRC.",
                     due=readable_date(vat_return.due_date) if vat_return.due_date else "")
        return {"title": t("Open at HMRC"), "color": "blue", "text": text}
