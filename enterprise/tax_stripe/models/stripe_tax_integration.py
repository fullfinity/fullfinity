# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Stripe Tax — sales tax worked out per order by Stripe, from the customer's account.

The customer brings their own Stripe account and a restricted key. Stripe knows where
they are registered to collect, every jurisdiction's rate, and how each kind of product
is taxed there; this integration asks it for each invoice's tax, records the answer on
the invoice's lines as ordinary taxes (one per jurisdiction and rate, booked to the tax
payable), and reports every posted invoice and credit note back to Stripe as a tax
transaction, so Stripe's filing reports hold the same sales the books do.

Restricted key permissions: Tax Calculations and Transactions — Write; Tax Settings and
Tax Registrations — Read; and, for the product tax code list, the permission Stripe names
when it refuses the list (it asks for Quotes — Read).
"""
import base64
from datetime import timedelta

import httpx
from urllib.parse import urlencode

from fullfinity.engine.base import *

from ._stripe_tax_api import (
    STRIPE_API_URL,
    STRIPE_TAX_API_VERSION,
    StripeTaxError,
    form_encode,
    raise_for,
    to_major,
    to_minor,
)

MODULE = "tax_stripe"

def _idempotency_key(reference: str) -> str:
    """The key a retried transaction request is recognised by. A header is ASCII only and a
    reference names the company (any script), so the key is the reference's digest."""
    import hashlib

    return "fullfinity-tax-" + hashlib.sha256(reference.encode()).hexdigest()[:40]


# A tax code list page: Stripe's maximum.
_PAGE = 100


class StripeTaxIntegration(Model):
    __inherit__ = "Integration"

    stripe_tax_key = Encrypted(
        description="Restricted Key",
        company_scoped=True,
        hint="A restricted key from Stripe (Developers → API keys): rk_test_… in Test mode, "
             "rk_live_… in Live. It needs Tax Calculations and Transactions (write) and Tax "
             "Settings and Registrations (read).",
    )
    stripe_tax_default_code = ManyToOne(
        "StripeTaxCode",
        related_name="default_for_integrations",
        on_delete="SET NULL",
        company_scoped=True,
        description="Default Product Tax Code",
        hint="Used for a product that names no tax code. Leave blank to use the default "
             "set in your Stripe Tax settings.",
    )
    stripe_tax_status = Selection(
        choices=["Active", "Pending"],
        company_scoped=True,
        description="Stripe Tax Status",
        hint="Pending means Stripe cannot calculate yet — usually the head office address "
             "is missing from your Stripe Tax settings.",
    )
    stripe_tax_collecting_in = Text(
        company_scoped=True,
        description="Collecting In",
        hint="The registrations on your Stripe account. Stripe charges tax only where you "
             "are registered; add a registration in Stripe when you start collecting "
             "somewhere new.",
    )
    stripe_tax_checked_on = Datetime(
        company_scoped=True, description="Checked With Stripe On",
    )

    # ---------------------------------------------------------------- identity

    async def _is_stripe_tax(self) -> bool:
        await self.fetch_related("module")
        return bool(self.module) and self.module.identifier == MODULE

    async def stripe_tax_for(cls, company_id):
        """The Stripe Tax integration switched on for `company_id`, or None."""
        with as_company(company_id), elevate():
            record = await cls.filter(module__identifier=MODULE).bypass_cache().first()
            if record is None or not record.enabled:
                return None
            return record

    @Model.calculate()
    async def calc_supports_test_mode(self):
        """Stripe has one host for both, and the key decides which environment answers —
        the Mode switch is what checks that the key matches, and Test is where the Sandbox
        URL override is allowed."""
        await super().calc_supports_test_mode()
        for record in self:
            if record.identifier == MODULE:
                record.supports_test_mode = True

    async def enable_integration(self):
        """Ask Stripe before switching on: a wrong key or an account without Stripe Tax is
        told now, not at the first invoice someone tries to post."""
        if await self._is_stripe_tax():
            await self.stripe_tax_refresh()
        return await super().enable_integration()

    # ---------------------------------------------------------------- transport

    async def _stripe_tax_request(self, method, path, data=None, params=None, idempotency_key=None):
        key = self.stripe_tax_key
        if not key:
            raise UserError(t("Enter the Stripe restricted key on the Stripe Tax integration."))
        live_key = "_live_" in key
        if self.integration_mode == "Live" and not live_key:
            raise UserError(t("Stripe Tax is in Live mode, but its key is a test key."))
        if self.integration_mode != "Live" and live_key:
            raise UserError(t("Stripe Tax is in Test mode, but its key is a live key. Use a "
                              "test key, or switch the integration to Live."))
        base = await self.api_base_url(STRIPE_API_URL, STRIPE_API_URL)
        token = base64.b64encode(f"{key}:".encode()).decode()
        headers = {"Authorization": f"Basic {token}", "Stripe-Version": STRIPE_TAX_API_VERSION}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        content = None
        if data:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            content = urlencode(form_encode(data))
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.request(
                    method, f"{base}/v1/{path}", headers=headers,
                    params=form_encode(params) if params else None,
                    content=content,
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPError as error:
            raise_for(error)

    # ---------------------------------------------------------------- account

    async def stripe_tax_refresh(self):
        """Read the account's Stripe Tax status and registrations into the integration."""
        settings = await self._stripe_tax_request("GET", "tax/settings")
        registrations, after = [], None
        while True:
            params = {"limit": _PAGE, "status": "active"}
            if after:
                params["starting_after"] = after
            page = await self._stripe_tax_request("GET", "tax/registrations", params=params)
            registrations += page.get("data") or []
            if not page.get("has_more") or not page.get("data"):
                break
            after = page["data"][-1]["id"]
        await self.update(
            stripe_tax_status="Active" if settings.get("status") == "active" else "Pending",
            stripe_tax_collecting_in=await self._stripe_tax_describe(registrations),
            stripe_tax_checked_on=utc_now(),
        )

    async def _stripe_tax_describe(self, registrations) -> str:
        """The registrations as a reader names them: "United States — Washington"."""
        names = []
        for registration in registrations:
            country = registration.get("country") or ""
            options = (registration.get("country_options") or {}).get(country.lower()) or {}
            state = options.get("state")
            names.append(f"{country}-{state}" if state else country)
        if not names:
            return t("Nowhere yet — Stripe charges no tax until a registration is added.")
        States = get_model("CountryState")
        readable = []
        for code in names:
            state = await States.filter(code=code).first() if "-" in code else None
            readable.append(state.name if state else code)
        return ", ".join(sorted(readable))

    async def stripe_tax_sync_codes(self):
        """Every product tax code Stripe offers, by its code — shared by every company."""
        Code = get_model("StripeTaxCode")
        after, seen = None, 0
        while True:
            params = {"limit": _PAGE}
            if after:
                params["starting_after"] = after
            page = await self._stripe_tax_request("GET", "tax_codes", params=params)
            rows = page.get("data") or []
            for row in rows:
                vals = {"name": row.get("name") or row["id"], "description": row.get("description")}
                existing = await Code.filter(code=row["id"]).first()
                if existing is None:
                    await Code.create(code=row["id"], **vals)
                elif existing.name != vals["name"] or existing.description != vals["description"]:
                    await existing.update(**vals)
            seen += len(rows)
            if not page.get("has_more") or not rows:
                return seen
            after = rows[-1]["id"]

    async def sync_now(self):
        if not await self._is_stripe_tax():
            return await super().sync_now()
        await self.stripe_tax_refresh()
        codes = await self.stripe_tax_sync_codes()
        retried = await get_model("FinancialDocument").stripe_tax_retry_reports(self)
        message = t_plural("Checked with Stripe and read {count} product tax code.",
                           "Checked with Stripe and read {count} product tax codes.", count=codes)
        if retried:
            message += " " + t_plural("Reported {count} document Stripe had not received.",
                                      "Reported {count} documents Stripe had not received.",
                                      count=retried)
        return {"type": "notify", "color": "green", "title": self.name, "message": message}

    async def sync_stripe_tax(cls):
        """Send Stripe whatever failed to reach it, and once a day re-read each company's
        status and registrations. Runs in the shared integration sweep (every few minutes),
        so the status read is spaced out rather than repeated on every pass."""
        Company = get_model("Company")
        for company in await Company.filter(active=True).with_fields("id").all():
            integration = await cls.stripe_tax_for(company.id)
            if integration is None:
                continue
            with as_company(company.id):
                checked = integration.stripe_tax_checked_on
                # Naive UTC, the shape a stored Datetime is read back in: an aware "now"
                # raised here on every pass once a check had been recorded, so the daily
                # re-read never ran again.
                if checked is None or utc_now() - checked > timedelta(days=1):
                    try:
                        async with savepoint():
                            await integration.stripe_tax_refresh()
                    except StripeTaxError as error:
                        logger.warning("Stripe Tax status check failed for company %s: %s",
                                       company.id, error)
                await get_model("FinancialDocument").stripe_tax_retry_reports(integration)

    # ---------------------------------------------------------------- tax

    async def stripe_tax_calculate(self, currency, address, items, exempt=False):
        """Ask Stripe for the tax on `items`, sold to `address`.

        `address` holds line1, line2, city, state (ISO 3166-2, no country prefix),
        postal_code and country (alpha-2). Each item: reference, amount (major unit, before
        tax), quantity, tax_code (or None for the default). Returns the calculation's id
        and, per reference, Stripe's tax on it and its breakdown by jurisdiction.
        """
        default_code = None
        if self.stripe_tax_default_code_id:
            await self.fetch_related("stripe_tax_default_code")
            default_code = self.stripe_tax_default_code.code
        payload = {
            "currency": currency.lower(),
            "customer_details": {
                "address": address,
                "address_source": "shipping",
                "taxability_override": "customer_exempt" if exempt else "none",
            },
            "line_items": [
                {
                    "amount": to_minor(item["amount"], currency),
                    "reference": item["reference"],
                    "tax_behavior": "exclusive",
                    "tax_code": item.get("tax_code") or default_code,
                    "quantity": item.get("quantity"),
                }
                for item in items
            ],
            "expand": ["line_items", "line_items.data.tax_breakdown"],
        }
        calculation = await self._stripe_tax_request("POST", "tax/calculations", data=payload)
        line_items = list((calculation.get("line_items") or {}).get("data") or [])
        listed = calculation.get("line_items") or {}
        if listed.get("has_more"):
            line_items += await self._stripe_tax_remaining_lines(calculation["id"], line_items)
        lines = {}
        for line in line_items:
            lines[line["reference"]] = {
                "amount": to_major(line.get("amount"), currency),
                "tax": to_major(line.get("amount_tax"), currency),
                "breakdown": [
                    {
                        "amount": to_major(entry.get("amount"), currency),
                        "taxable_amount": to_major(entry.get("taxable_amount"), currency),
                        "jurisdiction": entry.get("jurisdiction") or {},
                        "rate": entry.get("tax_rate_details") or {},
                        "reason": entry.get("taxability_reason"),
                    }
                    for entry in (line.get("tax_breakdown") or [])
                ],
            }
        return {
            "id": calculation["id"],
            "tax": to_major(calculation.get("tax_amount_exclusive"), currency),
            "lines": lines,
        }

    async def _stripe_tax_remaining_lines(self, calculation_id, first):
        """The response carries the first 100 lines; an invoice can hold more."""
        lines, after = [], first[-1]["id"]
        while True:
            page = await self._stripe_tax_request(
                "GET", f"tax/calculations/{calculation_id}/line_items",
                params={"limit": _PAGE, "starting_after": after, "expand": ["data.tax_breakdown"]},
            )
            lines += page.get("data") or []
            if not page.get("has_more") or not page.get("data"):
                return lines
            after = page["data"][-1]["id"]

    async def stripe_tax_record(self, calculation_id, reference):
        """Turn a calculation into a tax transaction — a sale Stripe now reports. Returns the
        transaction id and its line items' ids by our reference."""
        transaction = await self._stripe_tax_request(
            "POST", "tax/transactions/create_from_calculation",
            data={"calculation": calculation_id, "reference": reference, "expand": ["line_items"]},
            idempotency_key=_idempotency_key(reference),
        )
        items = list((transaction.get("line_items") or {}).get("data") or [])
        if (transaction.get("line_items") or {}).get("has_more"):
            items += await self._stripe_tax_transaction_lines(transaction["id"], items)
        return transaction["id"], {item["reference"]: item for item in items}

    async def _stripe_tax_transaction_lines(self, transaction_id, first):
        lines, after = [], first[-1]["id"]
        while True:
            page = await self._stripe_tax_request(
                "GET", f"tax/transactions/{transaction_id}/line_items",
                params={"limit": _PAGE, "starting_after": after},
            )
            lines += page.get("data") or []
            if not page.get("has_more") or not page.get("data"):
                return lines
            after = page["data"][-1]["id"]

    async def stripe_tax_reverse(self, original, reference, line_items=None, flat_amount=None):
        """Reverse a recorded transaction: whole (neither given), by line, or by a total."""
        data = {"original_transaction": original, "reference": reference}
        if line_items:
            data.update(mode="partial", line_items=line_items)
        elif flat_amount is not None:
            data.update(mode="partial", flat_amount=flat_amount)
        else:
            data["mode"] = "full"
        reversal = await self._stripe_tax_request(
            "POST", "tax/transactions/create_reversal", data=data,
            idempotency_key=_idempotency_key(reference),
        )
        return reversal["id"]
