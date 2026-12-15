# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.modules.core.timezones import TIMEZONE_CHOICES
from fullfinity.modules.website._section_settings import sample_settings
from fullfinity.modules.website._seo import SEPARATOR, without_site_suffix
from fullfinity.modules.website.translatable_text import collect_text_values


class FkWebsiteLanguage(Model):
    """Junction table for Website <-> Language (the languages a site offers)."""

    _verbose_name = "Website Language Link"

    website = ManyToOne(
        "Website",
        related_name="language_links",
        required=True,
        on_delete="CASCADE",
    )
    language = ManyToOne(
        "Language",
        related_name="website_links",
        required=True,
        on_delete="CASCADE",
    )


class Website(Model):
    """
    Website model - represents a single website within a company.
    Each company can have multiple websites, each with its own theme,
    pages, menus, and settings.
    """

    _verbose_name = "Website"
    _track = True
    _order_by = ["name ASC"]

    active = Boolean(default=True, description="Active")
    name = Char(
        max_length=255,
        required=True,
        description="Website Name",
    )

    code = Char(
        max_length=100,
        description="Website Code",
        index=True,
        hint="Used for ?website= query param in dev/preview mode",
    )

    company = ManyToOne(
        "Company",
        related_name="websites",
        on_delete="CASCADE",
        required=True,
        description="Company",
        default=lambda self: get_user_company(self),
    )

    # Domain/URL settings
    domain = Char(
        max_length=255,
        description="Primary Domain",
        hint="e.g., www.example.com",
    )

    # The site's own clock. A traffic "day" is a day where the site's visitors and owner are,
    # not wherever the server happens to run: counted in UTC, a Sydney shop's Monday morning
    # landed on Sunday's figures.
    timezone = Selection(
        choices=TIMEZONE_CHOICES,
        required=True,
        default=lambda self: self._default_timezone(),
        description="Time Zone",
        hint="Traffic is counted in days of this time zone.",
    )

    # === Languages ===
    # Per SITE, not per install: two sites on one database routinely sell into different
    # markets, and offering a visitor a language whose content nobody wrote for that site
    # is worse than not offering it. Blank means "every active language", which is what
    # every existing site behaved as before this field existed.
    languages = ManyToMany(
        "Language",
        through="FkWebsiteLanguage",
        related_name="websites",
        description="Languages Offered",
        hint=(
            "Languages a visitor may switch this site into. Leave empty to offer every "
            "active language on the system."
        ),
    )
    default_language = ManyToOne(
        "Language",
        related_name="default_for_websites",
        on_delete="SET NULL",
        description="Default Language",
        hint=(
            "The language a visitor gets when their browser asks for one this site does not "
            "offer. Leave blank to fall back to English."
        ),
    )

    # Active theme for this website
    theme = ManyToOne(
        "WebsiteTheme",
        related_name="websites",
        on_delete="SET NULL",
        description="Active Theme",
    )

    # Homepage
    homepage = ManyToOne(
        "WebPage",
        related_name="homepage_for_websites",
        on_delete="SET NULL",
        description="Homepage",
    )

    # Default menu for navigation
    default_menu = ManyToOne(
        "WebsiteMenu",
        related_name="default_for_websites",
        on_delete="SET NULL",
        description="Main Navigation Menu",
    )

    # Global header template (rendered on all pages including system pages).
    # Blank falls back to the built-in navbar, so a site that never picks one is unaffected
    # and no existing website changes appearance on upgrade. Header and footer are declared
    # the same way on purpose: the footer was selectable while the header was hardcoded in
    # the base template, so a theme could express its identity in one and not the other.
    header_template = ManyToOne(
        "WebsiteSectionTemplate",
        related_name="header_for_websites",
        on_delete="SET NULL",
        description="Header Template",
        hint="Displayed on all pages. Leave empty for the built-in navigation bar.",
        filter="Q(category='Header')",
    )

    header_settings = JSON(
        description="Header Settings",
        default={},
        hint="Layout options for the chosen header — sticky, transparent over hero, etc.",
    )

    # Provenance, so a theme switch knows what it may replace. Activating a theme used to
    # fill the chrome only when it was EMPTY, and every site gets a header on its first
    # activation — so from then on no theme's own header or footer ever applied again, and
    # switching theme left the previous theme's chrome in place. Skipping that check instead
    # would be worse: it would silently discard a header someone deliberately chose.
    #
    # Defaults to True because that is true of essentially every existing site: its chrome
    # arrived with a theme, not by choice. A site that HAD chosen deliberately gets that
    # choice replaced once on the next switch, and can pick it again — recoverable, unlike
    # the alternative of nothing ever following the theme.
    header_from_theme = Boolean(
        default=True,
        description="Header Set By Theme",
        hint="Cleared when a header is chosen directly. A theme switch only replaces chrome "
             "that a theme put there.",
    )

    footer_from_theme = Boolean(
        default=True,
        description="Footer Set By Theme",
        hint="Cleared when a footer is chosen directly. A theme switch only replaces chrome "
             "that a theme put there.",
    )

    # Global footer template (rendered on all pages including system pages)
    footer_template = ManyToOne(
        "WebsiteSectionTemplate",
        related_name="footer_for_websites",
        on_delete="SET NULL",
        description="Footer Template",
        hint="Displayed on all pages including login, signup, etc.",
        filter="Q(category='Footer')",
    )

    # SEO defaults — applied to any page that doesn't set its own meta.
    # Translated per record for the same reason a page's own meta is: this is the title a
    # reader sees on every page that sets none, so an untranslated default silently pins the
    # whole site's tab title and search snippet to English.
    default_meta_title = Char(
        max_length=255,
        description="Default Meta Title",
        hint="The home page's title in search results and browser tabs when it sets none of its own. "
             "Leave blank to use the site name. Other pages without a title show their own name "
             "followed by the site name.",
        translate=True,
    )
    default_meta_description = Text(
        description="Default Meta Description",
        hint="Used as the search-result/social description on pages that don't set their own.",
        translate=True,
    )
    default_og_image = File(
        description="Default Social Share Image",
        public=True,
        hint="Fallback image shown when a page without its own social image is shared.",
    )

    # Branding. Public, because every visitor is shown them: the header draws the logo on
    # every page, and a crawler or a link preview fetches it with no session at all. Stored
    # private, a page that opens no visitor session (the 404 page) drew a broken image.
    logo = File(
        description="Logo",
        public=True,
    )
    # A second image rather than a filter over the first: inverting a logo turns a coloured
    # mark into its photographic negative, and only a monochrome one survives it. The header
    # draws both and the page's colour scheme picks one, so the switch costs no request.
    logo_dark = File(
        description="Dark Mode Logo",
        hint="Shown in the header when a visitor views the site in dark mode. Leave blank to use the Logo in both.",
        public=True,
    )
    favicon = File(
        description="Favicon",
        public=True,
    )

    # Social links
    social_links = JSON(
        description="Social Media Links",
        default={},
        hint='e.g., {"facebook": "https://...", "twitter": "https://..."}',
    )

    # Footer settings (managed via page builder)
    footer_settings = JSON(
        description="Footer Settings",
        default={},
        hint="Company name, description, link columns, legal links, etc.",
    )

    # How the customer portal is framed on this site (managed via page builder). A store keeps
    # its own header and footer around the shopper's account; a site whose portal is a place
    # customers work in gives it the app's compact header instead.
    portal_frame = Selection(
        ["Website", "App"],
        default="Website",
        description="Portal Frame",
        hint="Website keeps this site's header and footer around the customer portal. App gives "
             "signed-in customers a compact header with the site's logo, and no footer.",
    )

    # Analytics
    google_analytics_id = Char(
        max_length=50,
        description="Google Analytics ID",
    )

    is_default = Boolean(
        description="Default Website",
        default=False,
        hint=(
            "The site served when a visitor's address matches no configured domain. One per "
            "company; ticking it here unticks the company's previous default."
        ),
    )

    # Computed field for the website preview URL (renders home page as image)
    preview_url = Char(url=True,
        max_length=500,
        calculate="calculate_preview_url",
        store=False,
        description="Preview URL",
    )

    # Computed field for theme name display
    theme_name = Char(
        max_length=255,
        calculate="calculate_theme_name",
        store=False,
        description="Theme Name",
    )

    # Related fields from theme for display
    theme_icon = Char(
        max_length=50,
        related_field="theme__theme_icon",
        store=False,
        description="Theme Icon",
    )
    theme_color = Char(
        max_length=50,
        related_field="theme__theme_color",
        store=False,
        description="Theme Color",
    )

    async def _default_timezone(self):
        """A new site counts its days in the time zone of the person setting it up."""
        user = await get_current_user(self)
        return (user.timezone if user else None) or "UTC"

    async def provision_starter_content(self):
        """Give a site the minimum it needs to be a site: a home page and a navigation menu.

        Idempotent and additive, so it is safe to call on a site that already has content —
        it fills what is missing and touches nothing that exists. That matters because it is
        also the repair path for a site whose home page was deleted, not only the path for a
        brand-new one.

        The install's first site is seeded by `data/default_website.yaml` instead, because
        the demo data references those records by identifier. Two producers of one shape is
        exactly the arrangement that drifts, so `test_multi_website_routing` pins that a
        newly created site ends up with the same content the seeded one has.
        """
        WebPage = get_model("WebPage")
        WebsiteMenu = get_model("WebsiteMenu")
        WebsiteMenuItem = get_model("WebsiteMenuItem")

        home = await WebPage.filter(website__id__eq=self.id, slug__eq="").first()
        if not home:
            home = (
                await WebPage.create(
                    name=t("Home"),
                    slug="",
                    website=self.id,
                    published=True,
                    meta_title=t("Home"),
                )
            )[0]

        menu = await WebsiteMenu.filter(website__id__eq=self.id).order_by("id ASC").first()
        if not menu:
            menu = (
                await WebsiteMenu.create(
                    name=t("Main Navigation"),
                    # Unique across the install, so it cannot be the fixed string the seed
                    # file uses — a second site would collide with the first on install.
                    identifier=f"main_navigation_site_{self.id}",
                    website=self.id,
                )
            )[0]
            await WebsiteMenuItem.create(
                menu=menu.id, label=t("Home"), url="/", sequence=1
            )

        # Point the site at what was just built. Without this the record still reads as
        # unconfigured everywhere the fields are consulted, and `root()` falls back to
        # searching for a page by slug on every single request.
        vals = {}
        if not self.homepage_id:
            vals["homepage"] = home.id
        if not self.default_menu_id:
            vals["default_menu"] = menu.id
        if vals:
            await self.update(**vals)

    # === Host resolution ===
    # One matcher, used by the public request path and by anything that needs to know which
    # site a host belongs to. It reads both the canonical `domain` and the WebsiteDomain
    # aliases; having two places to STORE a host is fine, having two places to MATCH one is
    # what drifts, so nothing else may compare a Host header to a domain itself.

    @staticmethod
    def normalize_host(value):
        """A bare lowercase hostname, from whatever was typed or sent.

        Applied to both sides of every comparison, which is the only way the two can be
        relied on to meet: the Host header is `example.com:8000`, and the field holds
        whatever an administrator pasted — often a whole URL copied from the address bar.
        Strips scheme, credentials, path, port and the trailing dot of a fully-qualified
        name, none of which distinguish one host from another.
        """
        host = (value or "").strip().lower()
        if "//" in host:
            host = host.split("//", 1)[1]
        if "@" in host:
            host = host.rsplit("@", 1)[1]
        host = host.split("/", 1)[0].split("?", 1)[0]
        # IPv6 literals arrive bracketed ([::1]:8000); the brackets are the only thing
        # separating the address from the port, so strip the port only outside them.
        if host.startswith("["):
            host = host.split("]", 1)[0].lstrip("[")
        else:
            host = host.split(":", 1)[0]
        return host.rstrip(".")

    @staticmethod
    def host_variants(host):
        """`host`, then the same name with `www.` added or removed — in preference order.

        The apex and its `www` are the same site to everyone except a string comparison,
        and configuring one while visitors reach the other is the single most common way a
        site ends up served from the wrong place. Treating them as equivalent at MATCH time
        (rather than rewriting what was stored) keeps the field showing what was typed and
        leaves the canonical host a separate, deliberate choice.

        The exact host always wins, so a deployment that really does serve `www` and the
        apex as two different sites can still do that by configuring both.
        """
        if not host:
            return []
        if host.startswith("www."):
            stripped = host[4:]
            return [host, stripped] if stripped else [host]
        return [host, f"www.{host}"]

    async def site_claiming_host(cls, host, excluding_domain_id=None):
        """The site that answers on `host` — canonical domain or alias — or None.

        Exact only: no `www` equivalence and no fallbacks. This is the question a uniqueness
        check asks ("is this host taken?"), which must not be softened, and it is the
        primitive `for_host` layers its preference order on top of.
        """
        host = cls.normalize_host(host)
        if not host:
            return None

        # Both lifts are HERE rather than at the call site, because "which site owns this
        # host" is intrinsically neither the caller's permissions nor the caller's company:
        #
        #   elevate()     — an anonymous visitor has no read on WebsiteDomain by design
        #                   (see security.yaml), and none is needed to answer this.
        #   any_company() — the host names the site and the site names the company, so
        #                   filtering by the READER's company is what made a second
        #                   company's website unreachable in the first place.
        #
        # A primitive that only worked when someone remembered to wrap it would fail in
        # exactly the case it exists for. Only the site is ever returned; the alias rows
        # never leave this method, and the caller is expected to enter `as_company()` with
        # the company of what comes back.
        with elevate(), any_company():
            site = await cls.filter(domain__eq=host, active__eq=True).first()
            if site:
                return site

            links = await get_model("WebsiteDomain").filter(host__eq=host).all()
            for link in links:
                if excluding_domain_id and link.id == excluding_domain_id:
                    continue
                await link.fetch_related("website")
                if link.website and link.website.active:
                    return link.website
        return None

    async def for_host(cls, raw_host):
        """The site serving `raw_host`, trying the exact host before its `www` counterpart.

        Returns None when nothing claims it — the caller decides what an unclaimed host
        means, because the answer differs by install size (see the route's fallback).
        """
        for candidate in cls.host_variants(cls.normalize_host(raw_host)):
            site = await cls.site_claiming_host(candidate)
            if site:
                return site
        return None

    def canonical_redirect_host(self, raw_host):
        """The host this request should be sent to instead, or None to serve it here.

        An instance method rather than a lookup by host, because the caller has already
        resolved the site — re-deriving it here would be a second answer to "which site is
        this?", reached by a different route and free to disagree with the first.

        None whenever there is nothing to move the visitor to: the site has no canonical
        domain configured, they are already on it, or the alias they arrived on is one that
        was deliberately marked as served in place (a staging name, a vanity domain someone
        wants to stay in the address bar).
        """
        cls = type(self)
        host = cls.normalize_host(raw_host)
        canonical = cls.normalize_host(self.domain)
        if not host or not canonical or host == canonical:
            return None
        return canonical

    async def alias_serves_in_place(self, raw_host) -> bool:
        """True when `raw_host` is an alias of this site that opted out of redirecting.

        Separate from `canonical_redirect_host` because it needs a query and that one does
        not: the common request arrives on the canonical host, answers None from pure
        string comparison, and never reaches the database at all.

        Elevated for the same reason the host lookup is — this runs for an anonymous
        visitor, who is not a user of this model and must not be granted read on it. A
        site's alias list is its owner's business: readable by the public, `/api/query/
        WebsiteDomain` would hand any visitor every hostname of every site on the install
        and say which site each belongs to. Reading it here under `elevate()` is what lets
        that grant not exist.
        """
        host = type(self).normalize_host(raw_host)
        if not host:
            return False
        with elevate():
            link = await get_model("WebsiteDomain").filter(
                host__eq=host, website__id__eq=self.id
            ).first()
        # No row means the host matched by `www` equivalence rather than by configuration.
        # There is no preference recorded to honour, and sending the visitor to the host
        # that IS configured is the entire reason that equivalence exists.
        return bool(link and not link.redirect_to_canonical)

    async def create(cls, records):
        # Canonicalising the domain is not overriding the caller's answer, it is storing the
        # same answer in the one spelling that can ever match a Host header — a pasted
        # "https://example.com/" is the same site as "example.com", and left as typed it
        # matches nothing and the site is simply dark.
        for record in records:
            if record.get("domain"):
                record["domain"] = cls.normalize_host(record["domain"])

        result = await super().create(records)
        await cls._settle_default(result)

        # A site created from the UI arrives empty — no home page, no navigation — and every
        # route that looks for one falls through, so the new site's own domain redirects to
        # /app and the builder has nothing to open. The install's first site never showed
        # this because its content is seeded by a data file; every site after it had to be
        # assembled by hand, and nothing said so.
        for site in result:
            if not site.ctx.get("from_data_file"):
                await site.provision_starter_content()
        return result

    async def update(cls, records, **vals):
        if vals.get("domain"):
            vals["domain"] = cls.normalize_host(vals["domain"])

        result = await super().update(records, **vals)
        if vals.get("header_template") or vals.get("footer_template") or "theme" in vals:
            for record in records:
                await record._take_chrome_sample_text()
        # Archiving matters as much as the flag itself: archive the default and the company
        # is left with none, so an unmatched host would fall through to whichever site the
        # database happened to return first — the arbitrariness this whole mechanism exists
        # to remove.
        #
        # The settling pass writes this same field, so it marks its own writes and they are
        # ignored here. Without that the two re-enter each other until the flags happen to
        # settle: it terminates, but it re-reads the company's sites once per write for no
        # reason, and "it converges" is a poor thing to be relying on.
        settling = any(
            record.ctx.get("website_settling_default") for record in records
        )
        if not settling and ("is_default" in vals or "active" in vals):
            await cls._settle_default(records)
        return result

    async def _take_chrome_sample_text(self):
        """Copy the sample text of the header and footer this site now draws into every
        setting the site has never had.

        A header or footer taken on is one created, whether a theme brought it or the owner
        picked it in the builder: its words are copied in here and owned by the site from then
        on, because a render never reads a template's sample text (see
        `merge_section_settings`). A value the site already holds is never replaced, so a
        theme switch keeps every word the header already says.

        The sample is that of the copy the site DRAWS: its theme's own version of the
        identifier when the theme ships one, else the chosen record."""
        from fullfinity.modules.website._section_settings import drawn_template

        await self.fetch_related("theme", "header_template", "footer_template")
        theme_module_id = self.theme.theme_module_id if self.theme else None

        async def filled(template, saved):
            if not template:
                return saved
            drawn = await drawn_template(template.identifier, theme_module_id)
            merged = sample_settings(drawn or template)
            merged.update(saved or {})
            return merged

        changes = {}
        header = await filled(self.header_template, self.header_settings)
        if header != (self.header_settings or {}) and self.header_template:
            changes["header_settings"] = header
        footer = await filled(self.footer_template, self.footer_settings)
        if footer != (self.footer_settings or {}) and self.footer_template:
            changes["footer_settings"] = footer
        if changes:
            await self.update(**changes)

    async def _settle_default(cls, records):
        """Leave every company touched by this write with exactly one default site.

        Two halves, and skipping either one puts the arbitrariness back. Ticking the flag
        must untick the company's previous default, or two sites claim it and the winner is
        row order. And a company with sites but no default has the same problem from the
        other direction, so the oldest is promoted — an install's first site is its default
        without anyone choosing, which is what someone with one site expects.

        Scoped per company, because that is the scope the writer can see: a site is only
        ever compared with the ones it shares a company with, so this never needs to read or
        write across a company boundary.
        """
        companies = {record.company_id for record in records if record.company_id}
        for company_id in companies:
            claimants = await cls.filter(
                company__id__eq=company_id, is_default__eq=True, active__eq=True
            ).order_by("id ASC").all()

            if len(claimants) > 1:
                # The one written last wins: it is the one someone just ticked.
                keep = max(claimants, key=lambda site: site.id)
                for site in claimants:
                    if site.id != keep.id:
                        await site.with_ctx(website_settling_default=True).update(
                            is_default=False
                        )
                continue

            if not claimants:
                oldest = await cls.filter(
                    company__id__eq=company_id, active__eq=True
                ).order_by("id ASC").first()
                if oldest:
                    await oldest.with_ctx(website_settling_default=True).update(
                        is_default=True
                    )

    @Model.validate("domain")
    async def validate_domain(self):
        """Refuse a domain another site already answers on.

        Unchecked, two sites could each claim the same host and which one a visitor reached
        was decided by row order. Normalisation happens on the write path (see `create`),
        so by the time this runs both sides of the comparison are bare hostnames.
        """
        if not self.domain:
            return
        host = type(self).normalize_host(self.domain)
        if not host:
            raise ValidationError(t("Enter a domain, for example example.com."))

        clash = await type(self).site_claiming_host(host)
        if clash and clash.id != self.id:
            raise ValidationError(
                t("'{host}' is already used by the website '{name}'.", host=host, name=clash.name)
            )

    async def capture_contact_lead(cls, fields, settings):
        """Hook: turn a website contact-form submission into a CRM lead.

        Base website has no CRM dependency, so this is a no-op. The `website_crm`
        bridge overrides it to create a CrmLead. Called by the contact controller
        after the notification email, so capture is additive (email still sent).
        `fields` is the submitted {field_id: value} dict.
        """
        return None

    @Model.client_callable
    async def lead_mappable_fields(cls):
        """Hook: the CRM targets a contact-form field can be mapped onto.

        Base website has no CRM dependency, so there is nothing to map to — this
        returns an empty list, and the section builder therefore hides the
        "Map to CRM field" control entirely. The `website_crm` bridge overrides
        it to return the mappable CrmLead fields. Each entry is:

            {"value": <CrmLead field>, "label": <human label>,
             "field_types": [<form field types that may map to it>]}

        `field_types` is the type-compatibility whitelist the builder uses to
        keep an incompatible mapping from being authored in the first place
        (e.g. a relational/Selection target is never offered to a free-text
        field). Only text-assignable scalar targets are ever exposed here.
        """
        return []

    async def calculate_preview_url(self):
        """Calculate the preview URL for the website homepage."""
        # Build the URL to the website homepage
        # Use the code if available, otherwise use a direct path
        for record in self:
            if record.code:
                record.preview_url = f"/?website={record.code}"
            elif record.domain:
                record.preview_url = f"https://{record.domain}/"
            else:
                record.preview_url = "/"

    async def calculate_theme_name(self):
        """Calculate the theme name for display."""
        for record in self:
            if record.theme:
                await record.fetch_related("theme")
                if record.theme:
                    record.theme_name = record.theme.name
                else:
                    record.theme_name = ""
            else:
                record.theme_name = "No theme"

    async def action_open_builder(self):
        """Open the website builder for the homepage of this website."""
        # Get the homepage for this website
        homepage_id = None
        if self.homepage:
            await self.fetch_related("homepage")
            homepage_id = self.homepage if isinstance(self.homepage, int) else self.homepage.id
        else:
            # Fall back to finding the homepage (empty slug) for this website
            WebPage = get_model("WebPage")
            homepage = await WebPage.filter(
                website__id__eq=self.id,
                slug__eq="",
            ).first()
            if homepage:
                homepage_id = homepage.id

        if not homepage_id:
            # No homepage found, try to get any page for this website
            WebPage = get_model("WebPage")
            any_page = await WebPage.filter(website__id__eq=self.id).first()
            if any_page:
                homepage_id = any_page.id

        if not homepage_id:
            from fullfinity.engine.base import UserError

            raise UserError("No pages found for this website. Create a page first.")

        return {
            "type": "url",
            "url": f"/app/website/page-builder/{homepage_id}",
            "target": "self",
        }

    async def action_switch_theme(self, theme_id: int):
        """Switch this website to a new theme (see `_adopt_theme`).

        Page layouts (sections) are preserved: they reference templates by identifier, and
        the new theme's templates are used at render time. User content in settings_data is
        kept intact.
        """
        WebsiteTheme = get_model("WebsiteTheme")
        theme = await WebsiteTheme.filter(id=theme_id).first()
        if not theme:
            raise UserError("Theme not found.")
        await self._adopt_theme(theme)

    async def _adopt_theme(self, theme):
        """Make `theme` this website's theme — the one answer for every activation path
        (the theme card on a single-site install, the activation wizard, the site's own
        theme switch). Returns whether a module install ran, which the caller needs to
        decide whether the client must boot again.

        Installs the theme's module if it is not installed yet, then `adopt_theme`.
        """
        await theme.fetch_related("theme_module")
        installed_module = False
        if theme.theme_module and theme.theme_module.state != "Installed":
            await theme.theme_module.immediate_install()
            installed_module = True

        # Re-read after the module operation: an install rebuilds the model registry, and
        # the record this method was called on belongs to the registry from before it.
        website = await get_model("Website").filter(id=self.id).first()
        await website.adopt_theme(theme)
        return installed_module

    async def adopt_theme(self, theme):
        """Set `theme` on this website together with the header and footer it is designed
        around. Never installs anything — a theme module's own install hook calls this
        (through `WebsiteTheme.adopt_on_sites_without_one`) while that module is still being
        installed, where starting its install again would recurse.

        Setting `theme` alone is not adopting it: a theme's `default_header`/`default_footer`
        are read here, never at render, so a site given only the theme keeps its previous
        chrome — which the new theme's CSS may not style.

        The chrome is replaced only where a theme put it (`*_from_theme`) or where there is
        none. A header someone picked directly is their decision; adopting never discards it.
        """
        vals = {"theme": theme.id}

        SectionTemplate = get_model("WebsiteSectionTemplate")
        theme_module_id = theme.theme_module_id

        async def resolve_chrome(identifier):
            """A section-template record for this identifier, preferring one that is NOT
            this theme's own copy: every theme ships its own, and storing a theme-private
            id would dangle the next time the site switched theme."""
            if not identifier:
                return None
            candidates = await SectionTemplate.filter(identifier__eq=identifier).all()
            if not candidates:
                return None
            return next(
                (c for c in candidates if c.source_module_id != theme_module_id), candidates[0]
            )

        if not self.header_template_id or self.header_from_theme:
            header = await resolve_chrome(theme.default_header)
            if header:
                vals["header_template"] = header.id
                vals["header_from_theme"] = True
        if not self.footer_template_id or self.footer_from_theme:
            footer = await resolve_chrome(theme.default_footer)
            if footer:
                vals["footer_template"] = footer.id
                vals["footer_from_theme"] = True

        await self.update(**vals)

    async def action_go_to_website(self):
        """Open the website in a new browser tab."""
        # Build the URL based on available info
        if self.code:
            url = f"/?website={self.code}"
        elif self.domain:
            url = f"https://{self.domain}/"
        else:
            url = "/"

        return {
            "type": "url",
            "url": url,
            "target": "_blank",
        }

    async def action_change_theme(self):
        """Open theme selector for this website."""
        from fullfinity.engine.action_builder import get_action

        return await get_action(
            identifier="theme_action",
            ctx={
                "website_id": self.id,
                "select_mode": True,
            },
        )

    def page_title(cls, website, page_name, *, is_home, section=None, typed_title=None) -> str:
        """The title a page on ``website`` carries in browser tabs, search results and social
        cards, when nobody has replaced it outright.

        - The home page is the site: its own typed title, else the website's default title,
          else the site's name.
        - Any other page ENDS in the site name, always: "Page name | Site name", or
          "Page name | Section | Site name" when it sits inside an app's section (an article in
          the Help Center, a lesson in its course). A title someone typed (``typed_title``)
          replaces the page name and section, not the site name — and one that already ends in
          the site name, by whatever separator, is normalised rather than branded twice.

        **The one answer, and the seam to change it.** The page render (the web controller's
        `_page_title`) and every SEO panel's placeholder ask this, so the title a visitor's tab
        shows and the "automatic" title an editor sees are the same string. A module that wants
        another pattern overrides this method (``__inherit__ = "Website"``, then ``super()``) and
        both follow — overriding the controller alone would leave the panels showing the old
        pattern. Written against ``cls`` with the website passed in, because a page can render
        with no website at all; ``website`` may be None.

        Typed titles were once used exactly as written, so a site's tabs ended in its name only
        where the writer remembered to add it, each with its own separator ("— Site", "| Site",
        none). And every untitled page once took the website's default title whole — one title
        for every page — which on a new install was "Fullfinity - Modern Business Software",
        titling the customer's site after us.
        """
        website_name = (website.name if website else None) or None
        if is_home:
            site_default_title = (
                website.translated("default_meta_title") if website and website.default_meta_title else None
            )
            return typed_title or site_default_title or website_name or page_name or ""
        if typed_title:
            parts = [without_site_suffix(typed_title.strip(), website_name), website_name]
        else:
            parts = [page_name, section if section != page_name else None, website_name]
        return SEPARATOR.join(p for p in parts if p)

    async def _collect_translatable_strings(self) -> dict:
        """Every English string this site DISPLAYS, keyed by itself.

        The whole pipeline is keyed by the English source text, so a harvested string and
        the `t()` call that renders it are the same value — which is why this and the
        templates must agree about what gets collected. A string the templates translate
        but nobody harvests silently renders in English forever, and the reverse just costs
        a wasted row.

        **The seam other content modules extend.** A module that puts its own records on
        the site (the shop's products, a blog's posts) overrides this, calls `super()` and
        adds its own — so the website module never has to name an optional model, exactly
        as `collect_content_sitemap_urls` works for the sitemap.
        """
        strings = {}

        # Page and post SECTIONS are not here: their copy is translated onto the section
        # itself (`_translatable_owners`), which the section renders before `t()` sees it.
        # What remains is what the templates translate through the shared catalogue.
        if self.footer_settings:
            collect_text_values(strings, self.footer_settings)

        # Menu item labels and mega-menu settings. These were already harvested before the
        # header rendered them through `t()` — collected, translated, stored, and then
        # printed in English because the template interpolated the raw label. The nav is
        # the most visible text on the site, so it read as if nothing had been translated.
        await self.fetch_related("default_menu")
        if self.default_menu:
            MenuItem = get_model("WebsiteMenuItem")
            menu_items = await MenuItem.filter(menu__id__eq=self.default_menu.id).all()
            for item in menu_items:
                collect_text_values(strings, item.label)
                if item.mega_menu_settings:
                    collect_text_values(strings, item.mega_menu_settings)

        return strings

    async def _translatable_owners(self) -> list:
        """[(record, sections)] — every record on this site whose copy is translated onto
        itself, as the page builder's Translate button does for one of them.

        **The seam other content modules extend** (blog adds its posts): override, call
        `super()` and append, so the website module never names an optional model.
        """
        WebPage = get_model("WebPage")
        pages = await WebPage.filter(website__id__eq=self.id).prefetch_related("page_blocks").all()
        return [(page, page.page_blocks or []) for page in pages]

    async def action_translate_all_pages(self):
        """Translate the whole site into every active language with AI — the same result as
        pressing Translate on each page, plus the site-wide text.

        Pages and posts are translated onto THEMSELVES, exactly as the page builder's
        Translate button does it (`WebPageLayout.translate_targets`), in one AI call per
        language for the whole site. It used to put every section's text into the shared
        catalogue instead, keyed by the English: one page's wording became every page's,
        and page copy shared entries with the app's own vocabulary. The catalogue now takes
        only what the templates translate through it — the menu, the footer and what other
        modules add there (the shop's products) — see `_collect_translatable_strings`.
        """
        from fullfinity.engine.translation import translate_strings_with_ai

        # The catalogue write below is elevated (it is core_admin-only), so the caller's own
        # right to change this site is checked here: a read-only website user would otherwise
        # rewrite the site's translations through the API, button or no button.
        await type(self).validate_access([self], "update", env_ctx.get())

        Layout = get_model("WebPageLayout")
        languages = await Layout.translation_languages()

        # Pages and posts, onto themselves — as the caller, who may edit this site.
        per_record = {}
        for owner, sections in await self._translatable_owners():
            per_record.update(await Layout.translation_targets(owner, sections))
        total_created = await Layout.translate_targets(per_record, languages) if per_record else 0

        # Elevated: it reads what the site PUBLISHES — pages, menus, and whatever the content
        # modules add through this seam (the shop's products and categories) — which a
        # website admin edits but need not hold the apps that own it. All of it is already
        # public on the site.
        with elevate():
            strings_to_translate = await self._collect_translatable_strings()

        if not strings_to_translate and not per_record:
            raise UserError(t("No translatable text was found on this website."))

        # The site-wide text, into the shared catalogue the templates read it from.
        Translation = get_model("Translation")

        for language in languages:
            lang_code = language.code
            lang_name = language.name or lang_code

            # The catalogue is core_admin-only (the write below is elevated for the same reason).
            with elevate():
                existing = await Translation.filter(
                    language=language.id, source__in=list(strings_to_translate.keys())
                ).all()
            existing_sources = {row.source for row in existing if row.value}

            new_strings = {k: v for k, v in strings_to_translate.items() if k not in existing_sources}

            if not new_strings:
                continue

            translated = await translate_strings_with_ai(new_strings, lang_code, lang_name)

            for source, value in translated.items():
                if value and value != source:
                    # Translation is core_admin-only; the website admin running AI-translate
                    # isn't core_admin — trusted side-effect of the action, so elevate the write.
                    with elevate():
                        await Translation.create(
                            language=language.id,
                            key=source[:255],
                            source=source,
                            value=value,
                            module="website",
                        )
                    total_created += 1

        if not total_created:
            return {
                "type": "notify",
                "color": "blue",
                "message": t("Everything on this website is already translated."),
            }
        return Layout.translated_message(total_created, languages)

    @Model.client_callable
    async def store_preview_draft(cls, draft_settings: dict) -> dict:
        """
        Store draft settings for preview and return a token.

        This allows POST-based preview instead of encoding large draft data
        in URL parameters. The token can be used in the preview URL:
        /?preview=1&preview_token=<token>

        Args:
            draft_settings: Dictionary containing section settings, _newSections,
                           _deletedSections, _theme, _footer, etc.

        Returns:
            {"token": "<uuid>"}
        """
        import uuid
        from fullfinity.engine.context import env_ctx

        # Generate a unique token
        token = str(uuid.uuid4())

        # Stash in the module scratchpad with a 10-minute TTL (plenty for preview editing).
        store = env_ctx.get().valstore("website")
        await store.set(f"preview_draft:{token}", draft_settings, ttl=600)

        return {"token": token}

    async def get_preview_draft(cls, token: str) -> dict:
        """
        Retrieve draft settings from cache using a preview token.

        Args:
            token: The preview token returned by store_preview_draft

        Returns:
            The draft settings dict, or None if not found/expired
        """
        from fullfinity.engine.context import env_ctx

        store = env_ctx.get().valstore("website")
        return await store.get(f"preview_draft:{token}")
