# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A VAT period HMRC expects a return for, and the return filed for it.

The periods are HMRC's own obligations, fetched per company — never periods we work out —
so a return is always filed against the period HMRC is waiting for (its period key is kept
for the API only; HMRC asks that it is never shown). The nine boxes come from the UK VAT100
return (l10n_gb) for the period's dates. Submitting sends them with the user's legal
declaration and keeps HMRC's receipt on the record.
"""

from datetime import date, datetime, timedelta, timezone

from fullfinity.engine.base import *
from fullfinity.engine.template_compiler import format_monetary
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.utils import compare

from ._hmrc_api import HmrcError
from .hmrc_integration import vrn_of

BOXES = (
    ("1", "box_1", "vatDueSales"),
    ("2", "box_2", "vatDueAcquisitions"),
    ("3", "box_3", "totalVatDue"),
    ("4", "box_4", "vatReclaimedCurrPeriod"),
    ("5", "box_5", "netVatDue"),
    ("6", "box_6", "totalValueSalesExVAT"),
    ("7", "box_7", "totalValuePurchasesExVAT"),
    ("8", "box_8", "totalValueGoodsSuppliedExVAT"),
    ("9", "box_9", "totalAcquisitionsExVAT"),
)
WHOLE_POUNDS = {"box_6", "box_7", "box_8", "box_9"}
# The earliest date HMRC's VAT liabilities endpoint answers for (its published `from` minimum).
HMRC_LIABILITIES_FROM = date(2017, 12, 1)


class MtdVatReturn(Model):
    _verbose_name = "VAT Return (MTD)"
    _name_field = "name"
    _order_by = ["period_start DESC"]
    _track = True
    # Once HMRC holds a return for the period — sent from here or filed elsewhere — the record
    # is what HMRC has, so nobody edits or deletes it. Only HMRC's answer to "what is still
    # owed" keeps changing (action_check_liability). The update()/delete() overrides below
    # go further on purpose: the filed figures and period identity stay fixed even for
    # elevated code, which this freeze (like every freeze) lets through.
    _controlled_edits = [
        {
            "id": "filed",
            "condition": "Q(state__in=['Submitted', 'Filed Elsewhere'])",
            "exclusions": ["state", "outstanding_amount", "liability_checked_at"],
            "message": "HMRC already has the return for this period, so it cannot be changed or "
                       "deleted. Use Check What Is Owed to see where it stands.",
        },
    ]

    name = Char(max_length=64, description="Period", calculate="calc_name", store=False)
    company = ManyToOne(
        "Company", related_name="mtd_vat_returns", required=True, on_delete="CASCADE",
        default=lambda self: get_user_company(self), description="Company",
    )
    currency = ManyToOne("Currency", related_field="company__currency", store=False, on_delete="SET NULL",
                         related_name="mtd_vat_returns", description="Currency")
    period_start = Date(required=True, description="Period Start")
    period_end = Date(required=True, description="Period End")
    due_date = Date(description="Due Date")
    period_key = Char(max_length=8, required=True, readonly=True, searchable=True)
    state = Selection(
        choices=["Open", "Submitted", "Filed Elsewhere"], default="Open", description="Status",
        hint="Filed Elsewhere: HMRC has a return for this period that was not sent from here.",
    )

    box_1 = Monetary(description="Box 1: VAT Due on Sales", currency_field="currency")
    box_2 = Monetary(description="Box 2: VAT Due on Acquisitions from the EU", currency_field="currency")
    box_3 = Monetary(description="Box 3: Total VAT Due", currency_field="currency")
    box_4 = Monetary(description="Box 4: VAT Reclaimed", currency_field="currency")
    box_5 = Monetary(description="Box 5: Net VAT", currency_field="currency")
    box_6 = Monetary(description="Box 6: Total Sales excluding VAT", currency_field="currency")
    box_7 = Monetary(description="Box 7: Total Purchases excluding VAT", currency_field="currency")
    box_8 = Monetary(description="Box 8: Goods Supplied to the EU", currency_field="currency")
    box_9 = Monetary(description="Box 9: Goods Acquired from the EU", currency_field="currency")
    net_direction = Selection(
        choices=["To Pay", "To Reclaim"], calculate="calc_net_direction", store=False, description="Net VAT Is",
    )

    submitted_at = Datetime(description="Submitted At", readonly=True)
    submitted_by = ManyToOne("User", related_name="mtd_vat_returns_submitted", on_delete="SET NULL",
                             description="Submitted By", readonly=True)
    processing_date = Char(max_length=40, description="HMRC Processing Date", readonly=True)
    form_bundle_number = Char(max_length=12, description="Form Bundle Number", readonly=True)
    charge_reference = Char(max_length=16, description="Payment Reference", readonly=True,
                            hint="HMRC's charge reference, when there is VAT to pay.")
    payment_indicator = Char(max_length=8, description="Payment Method on File", readonly=True,
                             hint="DD: HMRC holds a Direct Debit; BANK: it holds bank details for a repayment.")
    receipt_id = Char(max_length=36, description="Receipt ID", readonly=True)
    correlation_id = Char(max_length=36, description="Correlation ID", readonly=True)

    outstanding_amount = Monetary(currency_field="currency", nullable=True, readonly=True,
                                  description="Outstanding at HMRC")
    liability_checked_at = Datetime(description="Checked At", readonly=True)

    _unique_together = [("company", "period_key")]

    @Model.calculate("period_start", "period_end")
    async def calc_name(self):
        for record in self:
            if record.period_start and record.period_end:
                record.name = readable_date_range(record.period_start, record.period_end)
            else:
                record.name = ""

    @Model.calculate("box_3", "box_4")
    async def calc_net_direction(self):
        for record in self:
            record.net_direction = "To Reclaim" if record.box_4 > record.box_3 else "To Pay"

    async def update(cls, records, **vals):
        if set(vals) & ({field for _code, field, _api in BOXES} | {"period_key", "period_start", "period_end"}):
            for record in records:
                if record.state != "Open" and not record.ctx.get("mtd_receipt"):
                    raise UserError(t("A VAT return sent to HMRC cannot be changed."))
        return await super().update(records, **vals)

    async def delete(cls, records):
        for record in records:
            if record.state == "Submitted":
                raise UserError(t("A VAT return sent to HMRC cannot be deleted."))
        return await super().delete(records)

    # --- periods ------------------------------------------------------------------------

    @Model.client_callable
    async def action_fetch_periods(cls):
        """Bring the company's VAT periods from HMRC: every open one, and those fulfilled in
        the last year (HMRC answers at most 366 days at a time)."""
        env = env_ctx.get()
        company = await get_model("Company").filter(id=env.company_id).first()
        vrn = vrn_of(company.tax_number)
        if not vrn:
            raise UserError(t("Enter {company}'s VAT registration number as its Tax ID.", company=company.display_name))
        integration = await get_model("Integration").hmrc()
        client = await integration.client()
        try:
            obligations = await client.obligations(vrn, status="O")
            today = await company_today(company)
            obligations += await client.obligations(vrn, date_from=today - timedelta(days=365), date_to=today)
        except HmrcError as exc:
            raise UserError(t("HMRC refused the request: {reason}", reason=str(exc))) from exc

        added = 0
        for obligation in obligations:
            key = obligation["periodKey"]
            existing = await cls.filter(company=company.id, period_key=key).first()
            fulfilled = obligation.get("status") == "F"
            if existing is None:
                await cls.create(
                    company=company.id, period_key=key,
                    period_start=date.fromisoformat(obligation["start"]),
                    period_end=date.fromisoformat(obligation["end"]),
                    due_date=date.fromisoformat(obligation["due"]) if obligation.get("due") else None,
                    state="Filed Elsewhere" if fulfilled else "Open",
                )
                added += 1
            elif fulfilled and existing.state == "Open":
                await existing.with_ctx(mtd_receipt=True).update(state="Filed Elsewhere")
        return {
            "type": "notify", "color": "green",
            "message": t_plural("{count} new VAT period from HMRC.", "{count} new VAT periods from HMRC.", count=added),
        }

    # --- the return ---------------------------------------------------------------------

    async def _computed_boxes(self):
        """The VAT100 boxes for this period, from the company's books."""
        module = await get_model("Module").filter(identifier="l10n_gb").first()
        localization = await get_model("CompanyConfig").get_value("fiscal_localization", self.company_id)
        if not module or not localization or int(localization) != module.id:
            raise UserError(t("This company does not file the UK VAT return: choose United Kingdom as its "
                              "fiscal localization in Invoicing settings."))
        wizard = await get_model("TaxReturnWizard").new({
            "date_from": self.period_start, "date_to": self.period_end, "company": self.company_id,
        })
        boxes = {row["code"]: row["value"] for row in await wizard.compute_box_report(module.id)}
        return {field: round(float(boxes.get(code, 0.0)), 2) for code, field, _api in BOXES}

    async def _assert_fileable(self):
        if self.state != "Open":
            raise UserError(t("HMRC already has a return for this period."))
        # The period has ended when the company's own day is past its last day.
        if self.period_end >= await company_today(self.company_id):
            raise UserError(t("The VAT period has not ended yet; it can be filed from {date}.",
                              date=readable_date(self.period_end + timedelta(days=1))))

    @Model.client_callable
    async def action_open_submit(self):
        """Open the declaration for this period (from the Tax Return screen)."""
        await self._assert_fileable()
        return {
            "type": "wizard",
            "model": "MtdSubmitWizard",
            "title": t("Submit VAT Return to HMRC"),
            "ctx": {"active_id": self.id, "default_vat_return": self.id},
        }

    async def submit(self, reviewed):
        """Send the return to HMRC — the figures the user reviewed and declared (`reviewed`,
        {box_1..box_9}), which must still be what the books say: a posting since they were
        shown means showing them again, never filing figures nobody looked at.

        Returns HMRC's receipt, or None when HMRC already had a return for the period (the
        period is then recorded as Filed Elsewhere)."""
        await self._assert_fileable()
        current = await self._computed_boxes()
        if any(compare(current[field], float(reviewed.get(field) or 0.0), 2) for _code, field, _api in BOXES):
            raise UserError(t("The books changed while the return was open. Close this and submit "
                              "again to review the current figures."))

        body = {"periodKey": self.period_key, "finalised": True}
        for _code, field, api in BOXES:
            body[api] = int(current[field]) if field in WHOLE_POUNDS else round(current[field], 2)

        await self.fetch_related("company")
        vrn = vrn_of(self.company.tax_number)
        integration = await get_model("Integration").hmrc()
        client = await integration.client()
        try:
            receipt, headers = await client.submit_return(vrn, body)
        except HmrcError as exc:
            if exc.has_code("DUPLICATE_SUBMISSION"):
                # An outcome, not an error: raising would roll this back with the request, and
                # the period would keep offering a submission HMRC will always refuse.
                await self.with_ctx(mtd_receipt=True).update(state="Filed Elsewhere")
                return None
            detail = summarize_list([e.get("message") or e.get("code") for e in exc.errors]) if exc.errors else str(exc)
            raise UserError(t("HMRC refused the return: {reason}", reason=detail)) from exc

        # The figures filed are kept on the return with HMRC's receipt.
        await self.with_ctx(mtd_receipt=True).update(
            **current,
            state="Submitted",
            submitted_at=datetime.now(timezone.utc),
            submitted_by=env_ctx.get().user_id,
            processing_date=receipt.get("processingDate"),
            form_bundle_number=receipt.get("formBundleNumber"),
            charge_reference=receipt.get("chargeRefNumber"),
            payment_indicator=receipt.get("paymentIndicator"),
            receipt_id=headers.get("Receipt-ID"),
            correlation_id=headers.get("X-CorrelationId"),
        )
        return receipt

    @Model.client_callable
    async def action_check_liability(self):
        """What HMRC says is still owed for this period — and it says so, whatever the answer:
        an amount, nothing owed, or nothing recorded."""
        await self.fetch_related("company", "company__currency")
        if self.period_end < HMRC_LIABILITIES_FROM:
            # HMRC finds a liability by its end date, and answers nothing before this date.
            return {"type": "notify", "color": "blue",
                    "message": t("HMRC's record of amounts owed starts in December 2017, so it cannot be "
                                 "checked for a period that ended before then.")}
        vrn = vrn_of(self.company.tax_number)
        client = await (await get_model("Integration").hmrc()).client()
        start = max(self.period_start, HMRC_LIABILITIES_FROM)
        end = min(await company_today(self.company_id), start + timedelta(days=364))     # HMRC allows 365 days at most
        try:
            liabilities = await client.liabilities(vrn, start, end)
        except HmrcError as exc:
            raise UserError(t("HMRC refused the request: {reason}", reason=str(exc))) from exc
        mine = [
            item for item in liabilities
            if (item.get("taxPeriod") or {}).get("from") == self.period_start.isoformat()
            and (item.get("taxPeriod") or {}).get("to") == self.period_end.isoformat()
        ]
        outstanding = sum(float(item.get("outstandingAmount") or 0.0) for item in mine) if mine else None
        await self.with_ctx(mtd_receipt=True).update(
            outstanding_amount=outstanding, liability_checked_at=datetime.now(timezone.utc),
        )
        if outstanding is None:
            return {"type": "notify", "color": "blue",
                    "message": t("HMRC has no amount owed recorded for this period yet.")}
        if compare(outstanding, 0.0, 2) <= 0:
            return {"type": "notify", "color": "green", "message": t("HMRC shows nothing owed for this period.")}
        return {"type": "notify", "color": "orange",
                "message": t("HMRC shows {amount} still owed for this period.",
                             amount=format_monetary(outstanding, self.company.currency, locale=await ambient_number_locale()))}

