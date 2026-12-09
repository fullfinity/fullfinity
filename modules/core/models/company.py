# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from ..timezones import TIMEZONE_CHOICES


class Company(Model):
    _verbose_name = "Company"
    _track = True
    name = Char(max_length=255, index=True, description="Name", required=True)
    street = Char(max_length=255, description="Street")
    street2 = Char(max_length=255, description="Street 2")
    zip = Char(max_length=50, description="Zip")
    city = Char(max_length=255, description="City")
    state = ManyToOne(
        "CountryState",
        related_name="companies",
        description="State",
        on_delete="SET NULL",
    )
    country = ManyToOne("Country", related_name="companies", description="Country", on_delete="SET NULL")
    # A company with no base currency has nothing to value in — no entry to book against,
    # no rate to convert a foreign bill at. The database's FIRST company gets one at
    # creation time (the chosen country's, else USD); every company created after that
    # starts from the currency of the company it is being created under. A deliberate
    # change on the form overrides it and persists, which is what a subsidiary trading in
    # another currency does.
    currency = ManyToOne(
        "Currency",
        related_name="companies",
        description="Currency",
        on_delete="RESTRICT",
        filter="Q(active__in=[True, False])",
        default=lambda self: get_user_company_currency(self),
    )
    # The clock the company's day runs on: what "today" is for its documents, what is due or
    # overdue, when a daily job's day turns (company_today / company_now). A new company takes the
    # zone of whoever creates it — the one their browser reports — which they can change.
    timezone = Selection(
        choices=TIMEZONE_CHOICES,
        description="Time Zone",
        hint="Decides which day it is for this company: the date new documents get, and what is "
             "due or overdue.",
    )
    # Public: a website without a logo of its own draws the company's in its header, so it is
    # shown to anonymous visitors like the website's own logo.
    image = File(description="Logo", public=True)
    active = Boolean(default=True, description="Active")
    website = Char(url=True, max_length=255, description="Website")
    phone = Char(max_length=200, phone=True, description="Phone")
    email = Char(max_length=200, description="Email")
    tax_number = Char(max_length=50, description="Tax ID")
    company_registry = Char(max_length=50, description="Company Registry")

    # Social media links
    social_facebook = Char(max_length=255, description="Facebook URL")
    social_linkedin = Char(url=True, max_length=255, description="LinkedIn URL")
    social_twitter = Char(max_length=255, description="Twitter/X URL")
    social_youtube = Char(max_length=255, description="YouTube URL")
    social_instagram = Char(max_length=255, description="Instagram URL")

    async def create(cls, records):
        # DEFAULT, not a field default: an upgrade backfills a new column from the field's
        # default, and with nobody signed in that would stamp every existing company "UTC"
        # before give_companies_their_timezone could read its users' zones.
        creator_zone = await cls._creator_timezone()
        for record in records:
            if not record.get("timezone"):
                record["timezone"] = creator_zone
        # Currencies ship inactive (only the ones a business actually uses are
        # enabled). Assigning a currency as a company's base currency is such a
        # use, so enable it automatically.
        result = await super().create(records)
        await refresh_company_zones()  # its day is read on its zone from now on
        for company in result:
            await cls._ensure_currency_active(company.currency_id)
        await cls._allow_creator_into(result)
        return result

    async def delete(cls, records):
        result = await super().delete(records)
        await refresh_company_zones()
        return result

    async def _creator_timezone(cls):
        # Read the row, not env.user: touching the session's user object here, before the
        # company exists, pins the access registry it carries to the old company list.
        env = env_ctx.get(None)
        user_id = env.user_id if env is not None else None
        if not user_id:
            return "UTC"
        with elevate():
            rows = await get_model("User").filter(id=user_id).values("timezone").all()
        return (rows[0]["timezone"] if rows else None) or "UTC"

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if "timezone" in vals:
            await refresh_company_zones()  # every company_today / D() reads the new zone at once
        if "currency" in vals:
            await cls._ensure_currency_active(cls._currency_id_of(vals["currency"]))
        return result

    async def _allow_creator_into(cls, companies):
        """Let whoever created a company work in it.

        A company no user is allowed into is inert: the switcher lists a user's allowed
        companies, so a second company is invisible to its own creator until someone
        edits a user record — and it is a company the creator, by definition, meant to
        start using. The grant is theirs alone (never widened to other users) and one
        edit undoes it.

        Writing through User.update keeps the default_company invariant and refreshes
        the creator's access registry, so their open tabs pick the new company up
        without a reload.
        """
        env = env_ctx.get()
        user_id = env.user_id
        if not user_id:  # bootstrap / system context — no creator to grant
            return
        company_ids = [company.id for company in companies if company.id]
        if not company_ids:
            return
        with elevate():
            await get_model("User").filter(id=user_id).update(allowed_companies=[["link", company_ids]])

    @staticmethod
    def _currency_id_of(val):
        """Resolve a currency update value (a Currency record or an id) to its id."""
        if val is None or isinstance(val, int):
            return val
        return val.id

    async def _ensure_currency_active(cls, currency_id):
        """Enable a currency the moment it becomes a company's base currency.

        Runs elevated because base-currency assignment is a legitimate system
        side effect that must succeed even for a user without direct write
        access to the Currency reference model.
        """
        if not currency_id:
            return
        Currency = get_model("Currency")
        with elevate():
            currency = await Currency.filter(id=currency_id).include_archived().first()
            if currency and not currency.active:
                await currency.update(active=True)

    async def adopt_installed_modules(cls, identifiers):
        """Every company's turn to take up modules that have just been installed.

        Called once per install batch, after every module's `post_install` hook, by every
        install route — Apps, a settings toggle, the command line, an implicit or a missing
        dependency. An app that gives each company its own pick of a module (a country's
        chart of accounts, a country's payroll rules) extends this to adopt a newly
        installed one for the companies it belongs to.

        Each override handles its own modules and passes the call on with `super()`, so
        every app on the shared Company model gets its turn. Core adopts nothing."""

    async def adopt_first_run_setup(cls, company):
        """The company's turn once the first-run setup screen has installed its apps.

        That screen is where the administrator states the company's country and what it
        does, so it is the one moment a choice the rest of the app avoids making
        automatically is welcome — installing the country's accounting package even when
        the accounting app was already there before the country was confirmed. An app
        extends this, does its part for `company`, and calls `super()`. Core does nothing."""
