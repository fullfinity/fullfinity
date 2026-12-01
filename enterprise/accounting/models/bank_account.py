# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

from ._bank_codes import (
    ACCOUNT_NUMBER_LIMITS, ROUTING_VALIDATORS, iban_is_valid, normalize_domestic, normalize_iban,
)


class BankAccount(Model):
    """A bank account held by a contact (a vendor or customer) or by the company.

    One account, two ways a bank identifies it: an IBAN (+ BIC) for IBAN countries, or a
    domestic account number + routing code (a US ABA routing number, and in time a sort code,
    BSB or IFSC) for the rest. Bank-file formats read whichever their scheme needs — a SEPA
    credit transfer the IBAN, an ACH file the routing and account number.

    The account number is a secret, not a label: it is stored encrypted and never sent to
    the browser. People recognise the account by its bank and last four digits.
    """

    _verbose_name = "Bank Account"
    _name_field = "name"
    _order_by = ["contact ASC", "id ASC"]
    # A changed payee account is how vendor-payment fraud happens; every change is on the
    # record's history, with who made it.
    _track = True

    name = Char(
        max_length=255, calculate="compute_name", store=True, description="Account",
    )
    bank_name = Char(max_length=255, description="Bank")
    bank_country = ManyToOne(
        "Country",
        related_name="bank_accounts",
        on_delete="SET NULL",
        description="Bank Country",
        hint="Where the bank is. Decides what a valid routing code looks like.",
    )
    iban = Char(max_length=34, description="IBAN")
    bic = Char(max_length=11, description="BIC / SWIFT", hint="Optional for SEPA; required by some banks.")
    account_number = Encrypted(
        description="Account Number",
        hint="Stored encrypted. Once saved only its last four digits are shown.",
    )
    account_last4 = Char(max_length=4, description="Account Ending")
    routing_number = Char(
        max_length=11,
        description="Routing Number",
        hint="The bank's domestic code — in the US the nine-digit ABA routing number.",
    )
    account_type = Selection(
        choices=["Checking", "Savings"],
        default="Checking",
        description="Account Type",
    )
    account_holder = Char(max_length=255, description="Account Holder")

    contact = ManyToOne(
        "Contact",
        related_name="bank_accounts",
        on_delete="CASCADE",
        description="Account Holder (Contact)",
        hint="The vendor or customer this account belongs to. Blank for a company account.",
    )
    company = ManyToOne(
        "Company",
        related_name="bank_accounts",
        on_delete="CASCADE",
        description="Company",
    )
    currency = ManyToOne("Currency", related_name="bank_accounts", on_delete="SET NULL", description="Currency")

    @Model.calculate("bank_name", "iban", "account_last4")
    async def compute_name(self):
        for record in self:
            if record.iban:
                ident = record.iban
            elif record.account_last4:
                ident = f"•••• {record.account_last4}"
            else:
                ident = ""
            record.name = " ".join(part for part in (record.bank_name, ident) if part) or None

    @staticmethod
    def _normalize_vals(vals):
        if vals.get("iban"):
            vals["iban"] = normalize_iban(vals["iban"])
        if vals.get("bic"):
            vals["bic"] = (vals["bic"] or "").strip().upper()
        if vals.get("routing_number"):
            vals["routing_number"] = normalize_domestic(vals["routing_number"])
        if "account_number" in vals:
            number = vals["account_number"]
            # The masked placeholder a form sends back for an untouched secret keeps the
            # stored value — and the stored last four with it.
            if number and set(number) != {"•"}:
                number = normalize_domestic(number)
                vals["account_number"] = number
                # DERIVED: the display digits always follow the number itself.
                vals["account_last4"] = number[-4:]
            elif not number:
                vals["account_last4"] = None

    async def create(cls, records):
        for vals in records:
            cls._normalize_vals(vals)
            if not vals.get("bank_country"):
                country = await cls._default_bank_country(vals)
                if country:
                    vals["bank_country"] = country
        return await super().create(records)

    async def update(cls, records, **vals):
        cls._normalize_vals(vals)
        return await super().update(records, **vals)

    async def _default_bank_country(cls, vals):
        """A bank is usually where its holder is: the contact's country, else the company's."""
        for model_name, key in (("Contact", "contact"), ("Company", "company")):
            ref = vals.get(key)
            ref_id = ref.id if isinstance(ref, Model) else (ref.get("id") if isinstance(ref, dict) else ref)
            if ref_id:
                holder = await get_model(model_name).filter(id=ref_id).first()
                if holder and holder.country_id:
                    return holder.country_id
        return None

    async def _bank_country_code(self):
        if not self.bank_country_id:
            return None
        await self.fetch_related("bank_country")
        return (self.bank_country.code or "").upper() or None

    @Model.validate("iban", "account_number")
    def validate_identified(self):
        if not self.iban and not self.account_number:
            raise ValidationError(t("A bank account needs an IBAN or an account number."))

    @Model.validate("iban")
    def validate_iban(self):
        if self.iban and not iban_is_valid(self.iban):
            raise ValidationError(
                t("'{iban}' is not a valid IBAN (failed the ISO 13616 checksum).", iban=self.iban)
            )

    @Model.validate("bic")
    def validate_bic(self):
        code = (self.bic or "").strip()
        if code and len(code) not in (8, 11):
            raise ValidationError(t("A BIC must be 8 or 11 characters ('{bic}' is {n}).", bic=code, n=len(code)))

    @Model.validate("routing_number", "account_number", "bank_country")
    async def validate_domestic(self):
        country = await self._bank_country_code()
        if self.routing_number and country in ROUTING_VALIDATORS:
            check, rule = ROUTING_VALIDATORS[country]
            if not check(self.routing_number):
                raise ValidationError(
                    t("'{code}' is not a valid routing number: {rule}.", code=self.routing_number, rule=t(rule))
                )
        limit = ACCOUNT_NUMBER_LIMITS.get(country)
        if self.account_number and limit and len(self.account_number) > limit:
            raise ValidationError(
                t("An account number in this country is at most {limit} characters.", limit=limit)
            )
