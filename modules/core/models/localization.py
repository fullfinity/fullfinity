# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class Country(Model):
    _verbose_name = "Country"
    name = Char(max_length=255, index=True, description="Name", required=True)
    currency = ManyToOne("Currency", related_name="countries", description="Currency", on_delete="SET NULL")
    code = Char(max_length=10, description="Code")
    flag = File(description="Flag")

    def identifier_for(cls, alpha_2: str) -> str:
        """The seed-data handle of the country with ISO 3166 alpha-2 code `alpha_2` —
        `country_fr`. Every generated country carries one, so a data file can name a country
        the way it names any other shipped record. The ONE spelling of it: the generator and
        the migration that backfilled older databases both call this."""
        return f"country_{alpha_2.lower()}"

    async def by_alpha_2(cls, alpha_2: str):
        """The Country whose ISO 3166-1 alpha-2 code is `alpha_2` ("DE"), or None — how a code
        from outside (a payment gateway, a browser locale) becomes a record. `code` holds
        alpha-3, so filtering it by two letters finds nothing."""
        import pycountry

        alpha_2 = (alpha_2 or "").strip().upper()
        if len(alpha_2) != 2:
            return None
        found = pycountry.countries.get(alpha_2=alpha_2)
        codes = [alpha_2] + ([found.alpha_3] if found else [])
        return await cls.filter(
            Q(identifier=cls.identifier_for(alpha_2)) | Q(code__in=codes)
        ).order_by("id ASC").first()

    def iso_alpha_2(self) -> str:
        """This country's ISO 3166-1 alpha-2 code ("DE"), or "" when it has none. `code`
        holds alpha-3 ("DEU"); a standard that names countries by two letters (EN 16931
        e-invoices, SEPA, VAT numbers) reads this instead of `code`."""
        import pycountry

        if not self.code:
            return ""
        found = pycountry.countries.get(alpha_3=self.code) or pycountry.countries.get(alpha_2=self.code)
        return found.alpha_2 if found else ""

    def vat_prefix(self) -> str:
        """The prefix a VAT identifier of this country opens with: its ISO alpha-2 code,
        except Greece's, which have always opened EL."""
        alpha_2 = self.iso_alpha_2()
        return _VAT_PREFIX_EXCEPTIONS.get(alpha_2, alpha_2)

    def vat_identifier(self, number) -> str:
        """`number` as a VAT identifier states it — what the EC Sales List and an EN 16931
        e-invoice (BT-31/BT-48, BR-CO-9) carry: no spaces or punctuation, and opening with
        the country's prefix, which is added when the number was entered without one."""
        cleaned = "".join(ch for ch in (number or "").upper() if ch.isalnum())
        if not cleaned:
            return ""
        if cleaned[:2].isalpha():
            return cleaned
        return f"{self.vat_prefix()}{cleaned}"


# Countries whose VAT identifiers do not open with their ISO alpha-2 code.
_VAT_PREFIX_EXCEPTIONS = {"GR": "EL"}


class CountryState(Model):
    _verbose_name = "State"
    name = Char(max_length=255, index=True, description="Name")
    country = ManyToOne("Country", related_name="states", description="Country", on_delete="CASCADE")
    code = Char(max_length=10, description="Code")
    tax_code = Char(
        max_length=10,
        description="Tax Code",
        hint="The code the tax authority gives this state, where it has one — India's two-digit "
        "GST state code (27 for Maharashtra), which also opens every GSTIN registered there.",
    )


class CountryGroup(Model):
    _verbose_name = "Country Group"
    # Shipped vocabulary ("European Union", "GCC") — seeded groups are translated per record.
    name = Char(max_length=255, index=True, description="Name", translate=True)
    countries = ManyToMany("Country", related_name="groups", through="FKCountryGroup", description="Countries")


class FKCountryGroup(Model):
    country = ManyToOne("Country", related_name="country_groups", on_delete="CASCADE")
    countrygroup = ManyToOne("CountryGroup", related_name="group_countries", on_delete="CASCADE")
