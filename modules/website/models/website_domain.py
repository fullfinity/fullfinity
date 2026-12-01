# SPDX-License-Identifier: Apache-2.0
"""Every host that reaches a site, and the one it should be reached at.

A site used to be found by a single exact string on `Website.domain`, compared against the
Host header verbatim. That is one host per site and no tolerance at all: configure
``www.example.com`` and a visitor typing ``example.com`` matches nothing, falls through to
whichever site is the default, and is served that site's homepage on your domain. Nothing
raises, and the page that comes back looks entirely successful — so the report arrives as
"our new site isn't live yet" and gets debugged in DNS, where the problem is not.

So: additional hosts live here, one row apiece, normalised on the way in. `Website.domain`
stays the site's CANONICAL host — the one absolute links and share URLs are built from —
and these are the other spellings that must also arrive. There is still only one matcher
(`Website.for_host`); two columns feeding one lookup is fine, two lookups is what drifts.
"""

from fullfinity.engine.base import *


class WebsiteDomain(Model):
    _verbose_name = "Website Domain"
    _name_field = "host"
    _order_by = ["host ASC"]

    website = ManyToOne(
        "Website",
        related_name="extra_domains",
        required=True,
        on_delete="CASCADE",
        description="Website",
    )

    host = Char(
        max_length=255,
        required=True,
        unique=True,
        index=True,
        description="Domain",
        hint="Another host this site answers on, e.g. example.com when the main one is www.example.com",
    )

    # A visitor who arrives on an alias should end up on the canonical host — one URL per
    # page keeps links, analytics and search results from being split three ways. Opt-out
    # rather than opt-in because redirecting is what an alias is FOR; a host deliberately
    # served in place (a staging name, a vanity domain someone wants to stay visible in the
    # address bar) turns it off.
    redirect_to_canonical = Boolean(
        default=True,
        description="Redirect to Main Domain",
        hint="Send visitors on to the site's main domain instead of serving the page here.",
    )

    async def create(cls, records):
        # Same reason as Website.domain: whatever was pasted has to be reduced to the bare
        # hostname a Host header will actually carry, or the alias silently does nothing.
        Website = get_model("Website")
        for record in records:
            if record.get("host"):
                record["host"] = Website.normalize_host(record["host"])
        return await super().create(records)

    async def update(cls, records, **vals):
        if vals.get("host"):
            vals["host"] = get_model("Website").normalize_host(vals["host"])
        return await super().update(records, **vals)

    @Model.validate("host")
    async def validate_host(self):
        """Refuse a host another site already answers on.

        Without it two sites can each claim the same host and which one a visitor gets is
        decided by row order. Normalisation happens on the write path (see `create`).
        """
        Website = get_model("Website")
        host = Website.normalize_host(self.host)
        if not host:
            raise ValidationError(t("Enter a domain, for example example.com."))

        clash = await Website.site_claiming_host(host, excluding_domain_id=self.id)
        if clash and clash.id != self.website_id:
            raise ValidationError(
                t("'{host}' is already used by the website '{name}'.", host=host, name=clash.name)
            )
