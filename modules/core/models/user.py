# SPDX-License-Identifier: Apache-2.0
from html import escape as html_escape
from urllib.parse import urlparse
from fullfinity.engine.base import *
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.context import env_ctx, name_search_ctx
from datetime import date, datetime, timedelta

from ..timezones import TIMEZONE_CHOICES, iana_zone, zone_name
from ._permissions import refresh_permissions
from typing import Dict, Any, Set

# How long an emailed credential link works. The emails state these, so the wording and the
# token's real lifetime come from one place.
INVITE_LINK_DAYS = 7
RESET_LINK_HOURS = 24


# The plain User columns the access registry snapshots per user (see the query in
# `Env.build_access_registry`). `/api/load_profile` serves them from that cache and never
# re-reads the row, so writing one of them WITHOUT invalidating the registry leaves the app
# showing the old value until the worker process restarts — which is exactly how changing
# your own language did nothing until the server was restarted. Group and company membership
# are registry-backed too, but each carries extra work of its own and is handled separately
# in `update`. Keep this list in step with that query.
_REGISTRY_FIELDS = frozenset(
    {"name", "email", "image", "active", "timezone", "language", "service_account"}
)

# The staff answer to the mandatory "User Type" category — the other two, `core_portal` and
# `core_public`, are a customer's login and an anonymous visitor's. Named here as well as in
# the engine's own gates (`menu_gate`, `security_gate`) because those cannot import from a
# module — keep them in step.
_INTERNAL_GROUP = "core_internal"

_TIMEZONE_CHOICE_SET = frozenset(TIMEZONE_CHOICES)


class User(Model):
    _verbose_name = "User"
    # A person: every relation to this model shows their picture beside the name.
    _avatar_field = "image"
    # `state` says whether the person has activated their login (Pending/Activated) — an
    # account flag, not a workflow. Nothing locks: an activated user's name, groups and
    # preferences stay editable by them and by an administrator.
    _controlled_edits = []
    _table_name = "sysuser"
    _collaborate = False
    _track = True
    name = Char(max_length=255, index=True, description="Name", required=True)
    active = Boolean(default=True, description="Active")
    email = Char(max_length=255, description="Email", required=True, searchable=True)
    # write_only: the User model is readable by every internal user (name_search,
    # assignment dropdowns), so these secrets must never appear in serialized output.
    # Read in-process by auth (verify_password against user.hashed_password, filter(reset_token=…)).
    hashed_password = Char(max_length=255, description="Hashed Password", write_only=True)
    # When every session the user held was ended — set by a password change or a
    # deactivation. A refresh token minted before it is refused (see engine/api/auth.py).
    sessions_revoked_at = Datetime(description="Sessions Revoked At", readonly=True)
    image = File(description="Image")
    signature = Text(description="Signature")
    timezone = Selection(
        choices=TIMEZONE_CHOICES,
        description="Timezone",
        default="UTC",
        required=True,
    )
    # Always a real stored zone, never blank: emails, PDFs and scheduled jobs write times
    # with no browser to ask, so "follow the device" cannot mean "store nothing". While this
    # is on, the zone a signed-in browser reports is written into `timezone`
    # (`adopt_device_timezone`); choosing a zone turns it off (see `update`).
    timezone_auto = Boolean(
        default=True,
        description="Set Time Zone Automatically",
        hint="Follow the time zone of the device you sign in from. Choosing a zone turns this off.",
    )
    language = ManyToOne(
        "Language",
        related_name="users",
        on_delete="SET NULL",
        description="Language",
        # Setup's Default Language — the setting existed and nothing read it, so every new
        # user started in English whatever it said. Blank there leaves this blank too, which
        # reads as the source language (English) everywhere.
        default=lambda self: self._default_language(),
    )
    # The everywhere-default. A record can still override it for this person from its
    # discussion panel (NotificationPreference) — including "Never", which is deliberately
    # NOT offered here: muting everything everywhere is not a preference, it is a person who
    # will miss the message that mattered.
    notify_by = Selection(
        choices=["Email", "In App"],
        default="Email",
        required=True,
        description="Notifications",
        hint="How you hear about messages on records you follow or are mentioned in. "
             "Any record can override this from its discussion panel.",
    )
    groups = ManyToMany(
        "Group",
        related_name="users",
        default=lambda self: self._default_group_commands(),
        through="FkUserGroup",
        description="Groups",
        # Cloneable on purpose: "duplicate this user" means "give this person the same role",
        # and it's an access-management action performed by an admin on a specific existing
        # user, not something that fires on an anonymous create path.
        clone=True,
    )
    state = Selection(choices=["Activated", "Pending"], default="Pending", max_length=60)
    default_company = ManyToOne(
        "Company",
        related_name="users_with_default_company",
        required=True,
        on_delete="CASCADE",
        default=lambda self: self.get_default_company(),
        description="Default Company",
    )
    allowed_companies = ManyToMany(
        "Company",
        related_name="users",
        through="FkUserCompany",
        description="Allowed Companies",
        # Defaults to the company being worked in, not every company: on a single-company
        # install those are the same, and on a multi-company one it avoids silently widening
        # a new user's data scope. A default is required rather than leaving this to
        # _ensure_default_company_in_allowed — the field is auto-gated to core_multi_company,
        # so on a single-company database it is HIDDEN yet still required by the form, and an
        # empty value blocks save with no field on screen to fix.
        default=lambda self: self._default_allowed_company_commands(),
        # Cloneable for the same reason as `groups`: a duplicate is meant to mirror the
        # user it was copied from.
        clone=True,
    )
    work_schedule = ManyToOne(
        "WorkSchedule",
        related_name="users",
        on_delete="SET NULL",
        description="Work Schedule",
        hint="The user's working hours; drives calendar non-working shading.",
    )

    groups_count = Char(description="Groups Count", max_length=40, calculate="get_groups_count", store=False)
    contact = OneToOne(
        "Contact",
        related_name="user",
        description="Contact",
        on_delete="SET NULL",
    )
    # The SHA-256 digest of the reset/invite token, never the token itself: the token is a
    # live account-takeover credential (whoever holds it can set this user's password at
    # /reset-password?token=…), and only the emailed link ever carries it. A copy of the
    # column — a backup, a leaked dump, a query side channel — is then worth nothing.
    # Looked up by digest (`_reset_token_digest`). write_only: never serialized either.
    reset_token = Char(
        max_length=128,
        description="Password Reset/Invite Token",
        clone=False,
        write_only=True,
    )
    reset_token_expiry = Datetime(
        description="Reset Token Expiry",
        clone=False,
        write_only=True,
    )
    # Two-factor auth (TOTP). Secret + backup-code hashes are write_only like the password —
    # auth reads them in-process (engine/api/auth.py) and they must never serialize. Whether
    # 2FA is on is a non-secret status the account page needs, so it stays readable.
    # A service account is a user that can never hold an interactive session: `mint_session`
    # refuses it, so there is no password login, no SSO, no browser session and no UI for it —
    # it is reachable only by presenting one of its API keys. Two things follow from that single
    # restriction rather than being separate exemptions: it consumes no seat (the cap counts
    # people who log in, and this account definitionally cannot), and 2FA/password/reset flows
    # never apply to it (they exist to establish a session).
    service_account = Boolean(
        default=False,
        description="Service Account",
        hint="A login-less account used by an integration. It acts only through its API keys "
             "and carries whatever access its groups grant.",
    )
    totp_secret = Char(max_length=64, description="TOTP Secret", clone=False, write_only=True)
    totp_enabled = Boolean(default=False, description="Two-Factor Enabled", clone=False)
    backup_codes = JSON(description="Backup Code Hashes", clone=False, write_only=True)

    async def name_search(cls, term=None, limit=None, filters=None, operator="icontains"):
        """A picker offers PEOPLE — a service account is never one of the answers.

        A service account is a credential's identity, not a colleague: it cannot hold a
        session, has no mailbox, and never opens a screen. Offering it as a salesperson, an
        assignee, a channel member or an approver offers a row nobody can act as — and it
        showed up in *every* such dropdown because every relation to `User` resolves its
        options through this one search.

        Scoped here, once, rather than as a `filter=` on the dozens of relations that point
        at `User` — a per-field scope only covers the fields somebody remembered, and the
        next relation added would arrive wrong again.

        The same holds for an external login — a portal account is a customer, a public
        account is a visitor, and neither is ever the answer to "who is handling this?".
        Every relation in the tree that points at `User` names a staff role; the customer
        side of a document is a `Contact`, and the link between the two runs from the login
        to the contact (`User.contact`), never through a picker. So no field anywhere loses
        a legitimate option to this. Read the two together and the scope is one sentence:
        the internal people, minus the ones that are not people.

        The two populations get their own opt-in — an administration screen listing
        integrations wants service accounts without also being handed the customer list.

        This is the picker scope only. The Users list is a query, not a name search, so an
        administrator still sees, edits and archives every account there. A picker that
        genuinely wants one of these populations opts in on the field with
        `ctx: {include_service_accounts: true}` / `{include_external_users: true}`, which
        the /api/name_search endpoint exposes here.
        """
        ctx = name_search_ctx.get()
        if not ctx.get("include_service_accounts"):
            # `service_account` is NOT NULL (every Boolean column is), so the positive form
            # is exact — and it avoids the negated-wrapper path a `~Q(...)` would take.
            people = Q(service_account=False)
            filters = (filters & people) if filters is not None else people
        if not ctx.get("include_external_users"):
            # A POSITIVE membership test, which is only possible because "User Type" is a
            # mandatory category (`Group.category_required`): every account holds exactly
            # one of Internal / Portal / Public, so "is Internal" is a total question with
            # no third answer for a user to fall through. It is also the cheaper half — one
            # join instead of an anti-join over the membership table (measured on 3k users,
            # 2.4k of them portal: 3.4ms unfiltered, 11ms this way, 22ms excluding the two
            # external types instead) — and the right answer for the one account that holds
            # both, an employee who also has a portal login on their own customer record.
            internal_only = Q(groups__identifier=_INTERNAL_GROUP)
            filters = (filters & internal_only) if filters is not None else internal_only
        return await super().name_search(term=term, limit=limit, filters=filters, operator=operator)

    async def calendar_nonworking(cls, date_from=None, date_to=None):
        """The current user's non-working time over ``[date_from, date_to)`` for Calendar
        shading: ``[[iso_start, iso_end], ...]`` in UTC. Classmethod (no record needed) —
        called via the view data_method path with no ids."""
        if not date_from or not date_to:
            return []
        env = env_ctx.get()
        user = await get_model("User").filter(id=env.user_id).first()
        if not user:
            return []
        WorkSchedule = get_model("WorkSchedule")
        return WorkSchedule.iso_bands(await cls.nonworking_utc(user, date_from, date_to))

    async def board_unavailability(cls, resource_ids=None, date_from=None, date_to=None):
        """Each listed user's non-working time, for a resource board's rows:
        ``{"<user id>": [[iso_start, iso_end], ...]}`` in UTC.

        The same answer as ``calendar_nonworking``, per person instead of for the viewer.
        Read elevated: a dispatcher sees THAT a technician is off, never why, and needs no
        HR rights to see it."""
        if not resource_ids or not date_from or not date_to:
            return {}
        WorkSchedule = get_model("WorkSchedule")
        with elevate():
            users = await get_model("User").filter(id__in=[int(i) for i in resource_ids]).all()
            memo = {}
            return {
                str(user.id): WorkSchedule.iso_bands(await cls.nonworking_utc(user, date_from, date_to, memo))
                for user in users
            }

    async def nonworking_utc(cls, user, date_from, date_to, memo=None):
        """``user``'s non-working time over ``[date_from, date_to)`` as merged naive-UTC
        bands: their schedule's off-hours and holidays plus ``unavailable_intervals``
        (leave, when hr is installed). The one answer behind the Calendar's shading and a
        board's rows. ``memo`` shares one schedule's bands across the people on it."""
        WorkSchedule = get_model("WorkSchedule")
        schedule, company = await cls.work_schedule_for(user)
        bands = []
        if schedule:
            key = (schedule.id, company.id if company else None)
            if memo is None or key not in memo:
                computed = await schedule.nonworking_bands(date_from, date_to, company=company)
                if memo is not None:
                    memo[key] = computed
            else:
                computed = memo[key]
            bands.extend([s, e] for s, e in computed)
        bands.extend(await cls.unavailable_intervals(user, date_from, date_to))
        zone = schedule.timezone if schedule else user.timezone
        return WorkSchedule.merge_time_bands(WorkSchedule.wall_bands_to_utc(bands, zone))

    async def work_schedule_for(cls, user):
        """``(schedule, company)`` that governs ``user``'s working time — their own in core;
        hr answers from the employment record instead."""
        await user.fetch_related("work_schedule", "default_company")
        return user.work_schedule, user.default_company

    async def unavailable_intervals(cls, user, date_from, date_to):
        """Ad-hoc unavailability for a *specific* user over ``[date_from, date_to)``,
        on top of their work-schedule off-hours and holidays — e.g. an individual's
        approved leave. Empty in core; modules like hr override it (keyed to the
        passed user, not the current one) so availability and booking flows can
        subtract a given staff member's time off. Returns ``[[start_dt, end_dt], ...]``
        naive datetime bands.
        """
        return []

    @Model.calculate("groups")
    async def get_groups_count(self) -> str:
        """Number of groups on the record — including ones not saved yet.

        This used to run a COUNT over the join table instead, which made it blind to the
        form: editing groups changed nothing until save, and a new user always read "0"
        because an unsaved record has no rows to count.
        """
        for record in self:
            record.groups_count = str(record.count_of("groups"))

    async def update(cls, records, **vals):
        FkUserGroup = get_model("FkUserGroup")

        async def _group_ids(uid):
            links = await FkUserGroup.filter(user__id__eq=uid).all()
            return frozenset(link.group_id for link in links)

        # Snapshot each user's group set BEFORE the write. A permission refresh is expensive
        # (every one of the user's live tabs re-fetches its profile), so it must fire only on
        # a REAL change — not on a no-op re-save that resubmits the identical set (a common
        # source of self-inflicted refresh spam).
        groups_before = {}
        if "groups" in vals:
            for record in records:
                if record.id is not None:
                    groups_before[record.id] = await _group_ids(record.id)

        # Choosing a zone is a decision, so it stops the device from overriding it. Only on
        # a real CHANGE, and only when the caller didn't say otherwise: a form re-saving the
        # unchanged zone must not switch automatic off, and the device sync writes
        # `timezone_auto=True` alongside the zone it adopted.
        chose_zone = []
        if "timezone" in vals and "timezone_auto" not in vals:
            chose_zone = [r for r in records if r.id is not None and r.timezone != vals["timezone"]]

        # A new password or a deactivation ends every session the user holds, everywhere:
        # whoever knew the old password, or held the account before it was withdrawn, must not
        # stay signed in on a device they still have.
        revoke_sessions = "hashed_password" in vals or ("active" in vals and not vals["active"])
        if revoke_sessions:
            vals["sessions_revoked_at"] = datetime.utcnow()

        result = await super().update(records, **vals)

        if revoke_sessions:
            from fullfinity.engine.api.auth import revoke_user_sessions

            for record in records:
                if record.id is not None:
                    revoke_user_sessions(record.id, env_ctx.get().db_name)

        if chose_zone:
            await super().update(chose_zone, timezone_auto=False)

        # The active sync runs ONE WAY: archiving a contact takes their login with it
        # (Contact.update), but archiving a login does NOT archive the person. A login is a
        # credential the party holds, not the party — so withdrawing it must leave the
        # customer, vendor or employee in the address book, still selectable on the orders
        # and invoices that name them. Mirroring it back is what made revoking portal access
        # (`Contact.action_revoke_portal_account`, one click from the contact form) quietly
        # archive the customer as well.

        # Users whose access-registry entry the write invalidated. Collected across the
        # blocks below and refreshed ONCE at the end: a refresh rebuilds the whole registry
        # and pushes a profile re-fetch to every one of that user's live tabs, so a save
        # touching groups AND companies must not pay for it twice.
        refresh_user_ids: Set[int] = set()
        registry_columns_written = bool(_REGISTRY_FIELDS & vals.keys())

        if vals and ("groups" in vals or registry_columns_written):
            for record in records:
                if record.id is None:
                    continue
                if "groups" in vals:
                    # Compare against the pre-write set (both from the junction table, before
                    # sync_implied_groups materializes implied rows) so an unchanged re-save
                    # is a no-op here.
                    if await _group_ids(record.id) != groups_before.get(record.id, frozenset()):
                        await record.sync_implied_groups()
                        refresh_user_ids.add(record.id)

                # A registry-backed column always forces a refresh: the profile serves it from
                # the cache, not the row, so skipping this leaves the app on the old value.
                if registry_columns_written:
                    refresh_user_ids.add(record.id)

        # Keep default_company ⊆ allowed_companies whenever either side changed: a new
        # default must be allowed, and a replaced allowed set must not drop the default.
        # The registry caches that same company scope alongside the groups, so it has to be
        # invalidated here too — otherwise widening or narrowing a user's companies has no
        # effect until some unrelated permission change happens to bump the version.
        if "default_company" in vals or "allowed_companies" in vals:
            for record in records:
                if record.id is not None:
                    await record._ensure_default_company_in_allowed()
                    refresh_user_ids.add(record.id)

        if refresh_user_ids:
            await refresh_permissions(env_ctx.get().db_name, user_ids=sorted(refresh_user_ids))

        return result

    async def adopt_device_timezone(self, zone) -> bool:
        """Follow the zone this user's browser reports, while they let it (`timezone_auto`).

        `zone` is the browser's IANA name (the `ff_tz` cookie). Ignored when automatic is
        off, when the runtime does not know the zone, or when it is not one of the choices
        `timezone` can hold. Elevated: a user has no write access to their own `User` row,
        and the only thing written here is the zone their own device reported. Returns
        whether the stored zone changed.
        """
        if not self.timezone_auto:
            return False
        name = iana_zone(zone)
        choice = name.replace("_", " ") if name else None
        if not choice or choice == self.timezone or choice not in _TIMEZONE_CHOICE_SET:
            return False
        with elevate():
            await self.update(timezone=choice, timezone_auto=True)
        return True

    async def reader_timezone(self, device_zone):
        """The zone to write THIS user's dates in, for a request whose browser reports
        `device_zone` (the `ff_tz` cookie, or None). The one answer for every surface a
        signed-in person reads — public pages, the portal, the app's boot.

        Adopts the device's zone first (while automatic is on), so what is stored and what is
        shown agree. While automatic is on the DEVICE's zone is what they read even when it
        cannot be stored — a zone newer than the pinned choice list — rather than a stale
        stored one; once they have chosen, the stored zone wins over any device. Returns a
        tzinfo, or None for UTC.
        """
        from fullfinity.engine.locale_format import resolve_timezone

        await self.adopt_device_timezone(device_zone)
        if self.timezone_auto:
            device = resolve_timezone(iana_zone(device_zone))
            if device is not None:
                return device
        return resolve_timezone(zone_name(self.timezone))

    async def get_all_groups(self):
        groups = await get_model("Group").filter().all()

        return groups

    async def get_all_companies(self):
        companies = await get_model("Company").filter().all()
        return companies

    async def _default_group_commands(self):
        """Groups a brand-new user starts with — the Default User Template's set.

        A user created with no groups can log in but reach nothing, so new users start from
        a template record an admin controls (Users -> "Default User Template"). Editing that
        one record changes what every new user gets, with no code change.

        Returned in command notation. A relational default expressed as bare records is
        evaluated, set on the in-memory record, and then silently dropped on save — the
        commands are what actually reach the join table. This default deliberately does NOT
        use `get_all_groups()`: that would make every programmatically-created user a full
        administrator.

        Returns None (no groups) during early bootstrap, before the template exists.
        """
        template_id = await get_param("default_user_template_id")
        if not template_id:
            return None

        with elevate():
            template = await get_model("User").filter(id=int(template_id)).include_archived().first()
            if not template:
                return None
            await template.fetch_related("groups")
            group_ids = [group.id for group in (template.groups or [])]

        return [["link", group_ids]] if group_ids else None

    async def _default_language(self):
        """The language a new user starts in: Setup's Default Language, or none."""
        language_id = await get_model("Configuration").get_config("default_language")
        if not language_id:
            return None
        return await get_model("Language").filter(id=language_id).first()

    async def get_default_company(self):
        company = await get_model("Company").filter().first()
        return company

    async def _default_allowed_company_commands(self):
        """The companies a new user starts out allowed into — just the current one.

        Kept in step with `default_company` so the two agree from the outset (the
        _ensure_default_company_in_allowed invariant then keeps them that way).
        """
        env = env_ctx.get()
        company_id = env.company_id
        if not company_id:
            company = await get_model("Company").filter().first()
            company_id = company.id if company else None
        return [["link", [company_id]]] if company_id else None

    async def _ensure_default_company_in_allowed(self):
        """Enforce the invariant: a user's default_company is always among its allowed_companies.

        default_company (a required M2O) gets its default on every create path, but M2M
        values are not defaulted on create at all — seed/demo imports and plain
        `User.create(...)` both insert the row with an empty allowed set — and an update can
        replace allowed_companies with a set that omits the default. Either
        leaves a user whose default company isn't in their allowed set: their effective company
        scope (active_company_ids, and thus the Company record rule's `cids`) is empty, so they
        can't even read their own company and every company-scoped save fails with a spurious
        "No matching record for company". Re-link the default whenever it's missing.

        Self-terminating: the re-link goes through update() again, but by then the default is
        already in the set, so the nested call is a no-op — no recursion guard needed.
        """
        dc_id = self.default_company_id
        if not dc_id:
            return
        await self.fetch_related("allowed_companies")
        if dc_id in {c.id for c in (self.allowed_companies or [])}:
            return
        # "L" links (adds) without disturbing the user's other allowed companies.
        await self.update(allowed_companies=[["link", [dc_id]]])

    @Model.validate("groups")
    async def check_mandatory_group_categories(self):
        """A user must hold a group from every category marked `category_required`.

        "User Type" is the one that ships marked: Internal, Portal or Public. There is no
        fourth answer and "none of them" was never one — an account with no type can sign in
        and reach nothing, consumes a seat while doing it, and is invisible to any code that
        asks who the staff are. The access picker stops offering "No Access" for such a
        category; this refuses the same thing on every other write path.

        Implied groups count: choosing Settings answers "User Type" through the implication
        chain (Settings -> Access Management -> Internal), and the answer must be the same
        here as on the form, where the radio shows Internal already selected. So the check
        runs over the CLOSURE of the prospective set, not the rows the user is about to get
        — `sync_implied_groups` materialises those only after the write.
        """
        Group = get_model("Group")
        FkGroupImpliedGroup = get_model("FkGroupImpliedGroup")

        with elevate():
            required = await Group.filter(category_required=True).all()
            if not required:
                return  # nothing declares a mandatory category

            await self.fetch_related("groups")
            held = {g.id for g in (self.groups or [])}

            # Closure over the implication graph, same walk `sync_implied_groups` performs.
            if held:
                links = await FkGroupImpliedGroup.filter().prefetch_related("group", "implied_group").all()
                implied_map: Dict[int, Set[int]] = {}
                for link in links:
                    if link.group and link.implied_group:
                        implied_map.setdefault(link.group.id, set()).add(link.implied_group.id)
                pending = list(held)
                while pending:
                    for implied_id in implied_map.get(pending.pop(), ()):
                        if implied_id not in held:
                            held.add(implied_id)
                            pending.append(implied_id)

        # Group the requirement by category so the message names the choice, not the flag.
        by_category: Dict[str, list] = {}
        for group in required:
            by_category.setdefault(group.category, []).append(group)

        for category, options in by_category.items():
            if any(group.id in held for group in options):
                continue
            raise ValidationError(
                t(
                    "{category} is required — choose one of {options}.",
                    category=category,
                    options=summarize_list([g.name for g in options], limit=5),
                )
            )

    async def sync_implied_groups(self):
        """
        Sync implied groups for this user.
        Recursively resolves all implied groups from directly assigned groups
        and adds the user to those groups in the junction table.
        """
        env = env_ctx.get()
        Group = get_model("Group")
        FkUserGroup = get_model("FkUserGroup")

        # Get user's current direct group assignments
        await self.fetch_related("groups")
        if not self.groups:
            return

        direct_group_ids = {g.id for g in self.groups}

        # Build implied groups map from all groups
        FkGroupImpliedGroup = get_model("FkGroupImpliedGroup")
        implied_links = await FkGroupImpliedGroup.filter().prefetch_related("group", "implied_group").all()

        implied_map: Dict[int, Set[int]] = {}
        for link in implied_links:
            if not link.group or not link.implied_group:
                continue
            implied_map.setdefault(link.group.id, set()).add(link.implied_group.id)

        # Recursively resolve all implied groups
        all_group_ids = set(direct_group_ids)
        to_process = list(direct_group_ids)
        while to_process:
            current = to_process.pop()
            if current in implied_map:
                for implied_id in implied_map[current]:
                    if implied_id not in all_group_ids:
                        all_group_ids.add(implied_id)
                        to_process.append(implied_id)

        # Find which implied groups are missing from user's groups
        missing_group_ids = all_group_ids - direct_group_ids

        # Add missing implied groups to the user
        for group_id in missing_group_ids:
            # Check if link already exists
            existing = await FkUserGroup.filter(user=self.id, group=group_id).first()
            if not existing:
                await FkUserGroup.create(user=self.id, group=group_id)

    async def sync_implied_groups_for_users(cls, user_ids: list):
        """Sync implied groups for multiple users."""
        for user_id in user_ids:
            user = await cls.filter(id=user_id).first()
            if user:
                await user.sync_implied_groups()

    async def delete(cls, records):
        """Block deletion of the seeded system users (System / Guest / Portal / Default
        Template), which underpin auth, the portal and record defaults. This is integrity
        hygiene to stop accidental UI/API deletes — NOT a security boundary (a direct DB
        delete still bypasses it; licensing no longer depends on any user record)."""
        SYSTEM_USER_IDS = (1, 2, 3, 4)
        for record in records:
            if record.id in SYSTEM_USER_IDS:
                raise UserError("System users cannot be deleted — they are required by the platform.")
        return await super().delete(records)

    async def create(cls, records):
        """Create a User, giving it a linked Contact when the caller didn't name one."""
        Contact = get_model("Contact")

        for record in records:
            # A zone named at creation (an import, an admin who picked one) is a choice, so the
            # first sign-in must not replace it; a user given none follows their device.
            # A default, not an override — an explicit `timezone_auto` stands.
            if "timezone_auto" not in record:
                record["timezone_auto"] = record.get("timezone") in (None, "", "UTC")

        for record in records:
            # An explicit contact means "this person already exists in the address book" —
            # giving an existing customer portal access, for instance. Manufacturing a
            # second Contact for them would split their history in two, so only create one
            # when the caller supplied none.
            if record.get("contact"):
                continue
            contact_vals = {
                "name": record.get("name"),
                "email": record.get("email"),
                "entity_type": "Person",
            }
            if "active" in record:
                contact_vals["active"] = record["active"]
            # The person's language belongs on the contact too: a document or email
            # addressed to them reads the CONTACT, not the login.
            if record.get("language"):
                contact_vals["language"] = record["language"]
            contact = await Contact.create(**contact_vals)
            # Contact.create() returns RecordList, get first item
            record["contact"] = contact[0] if contact else None

        result = await super().create(records)

        # Sync implied groups for all created users
        for user in result:
            await user.sync_implied_groups()
            await user._ensure_default_company_in_allowed()

        # A brand-new user is absent from every worker's access registry until the registry
        # version moves, and the registry — not the row — is what a request reads for groups
        # and allowed companies. Without this the account authenticates but arrives with no
        # groups and no company scope: every company-scoped read returns nothing (logged as
        # "User N has no allowed companies") and the first record it tries to create dies on
        # a not-null column whose default it could not resolve. Nothing else on the create
        # path bumps it — sync_implied_groups and the allowed-companies invariant write the
        # junction tables directly, and update()'s refresh only fires on a group change.
        user_ids = [user.id for user in result if user.id is not None]
        if user_ids:
            await refresh_permissions(env_ctx.get().db_name, user_ids=user_ids)

        # Somebody who joins the company is already in the company-wide channels — they
        # don't have to go looking for them. The mirror of this lives on `Channel.create`,
        # which does the same for a channel added after the people.
        await get_model("Channel").join_new_users(result)

        return result

    async def _signup_claimable_contact(cls, email: str):
        """The existing Contact a self-registered login takes over, or None for a new one.

        Asked ONLY once the person has proved they own `email` (the confirmation link of
        `/auth/signup`): the portal shows a login everything on its contact, so a contact
        claimed on a typed address alone would hand anyone who knows a customer's email that
        customer's orders, invoices and tickets.

        Exactly one contact may match the address (case-insensitively, archived ones counted,
        because two matches mean the address book cannot say which one is this person), and
        that one must be:
          - a Person — a company contact often carries an owner's address but stands for the
            business, so it never becomes one person's login;
          - without contact people of its own (child Person/Company rows) — then it is acting
            as an organisation. Its saved ADDRESSES are not people: a checkout files the
            delivery address under the customer, and those addresses are this person's own;
          - active, and holding no login, archived logins included — a contact that already
            has an account is never taken over (re-granting a revoked one is the contact's
            own Grant Portal Access, which restores that account).
        """
        email = (email or "").strip()
        if not email:
            return None
        Contact = get_model("Contact")
        matches = await Contact.filter(Q(email__iexact=email)).include_archived().limit(2).all()
        if len(matches) != 1:
            return None
        contact = matches[0]
        if contact.entity_type != "Person" or not contact.active:
            return None
        people = await Contact.filter(
            Q(parent=contact.id) & Q(entity_type__in=["Person", "Company"])
        ).include_archived().count()
        if people:
            return None
        if await cls.filter(contact=contact.id).include_archived().count():
            return None
        return contact

    async def _create_from_signup(cls, *, name, email, hashed_password, group_ids,
                                  language_id=None, company_id=None):
        """The login a CONFIRMED self-registration creates — claiming the person's existing
        contact when `_signup_claimable_contact` finds exactly one, else a new one as any
        other user gets.

        A claimed contact keeps what the address book already says about the person: the
        name, addresses and language typed or recorded there stand, and signup only fills a
        blank (the language the browser asked for, when the contact has none). The signup
        form is anonymous input; it never overwrites a record a business keeps.
        """
        contact = await cls._signup_claimable_contact(email)
        vals = {
            "name": name,
            "email": email,
            "timezone": "UTC",
            "hashed_password": hashed_password,
            # The address was proven by the confirmation link and the password chosen at
            # signup, so the account is in use from the start — never an unanswered invite.
            "state": "Activated",
            "groups": [["link", list(group_ids)]] if group_ids else [],
        }
        if language_id:
            vals["language"] = language_id
        if company_id:
            vals["default_company"] = company_id
        if contact is not None:
            vals["contact"] = contact.id
            if language_id and not contact.language_id:
                await contact.update(language=language_id)
        return (await cls.create(**vals))[0]

    def _reset_token_digest(cls, token: str) -> str:
        """What `reset_token` stores for `token`, and what a presented token is looked up by.

        A plain SHA-256 is enough: the token is 256 random bits, so there is nothing to
        guess and no need for a slow hash — the digest only has to make the stored value
        useless as a credential.
        """
        import hashlib

        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    async def _generate_reset_token(self, hours: int) -> str:
        """Generate a single-use, time-limited token, store its digest on the user, and
        return the token itself — the only copy, for the emailed link."""
        import secrets

        token = secrets.token_urlsafe(32)
        with elevate():
            await self.update(
                reset_token=self._reset_token_digest(token),
                reset_token_expiry=datetime.utcnow() + timedelta(hours=hours),
            )
        return token

    async def _send_credential_email(self, token: str, kind: str):
        """Email the user a link to set (invite) or reset their password.

        ``kind`` is "invite" or "reset" and selects the copy + link path. The email names the
        company and how long the link works — an invitation that names neither reads like
        phishing, and the validity stated is the token's real lifetime (the same constants
        `send_invite`/`reset_password` issue it with).
        """
        if not self.email:
            raise UserError("Cannot send an email to a user without an email address.")

        base_url = await get_base_url()
        link = f"{base_url}/reset-password?token={token}"
        await self.fetch_related("default_company")
        company = html_escape(self.default_company.name or "")

        if kind == "invite":
            subject = t("Your account at {company}", company=self.default_company.name or "")
            paragraphs = [
                t("{company} has created an account for you. Use the link below to set your "
                  "password and sign in.", company=company),
                t_plural("The link is valid for {count} day.", "The link is valid for {count} days.",
                         count=INVITE_LINK_DAYS),
            ]
            # Where they will sign in from now on, named: a person can hold several sign-ins
            # that all look alike, and the sign-in page names the same company and address.
            host = urlparse(base_url).netloc if base_url else ""
            if host:
                sign_in = f'<a href="{html_escape(base_url)}/login">{html_escape(host)}</a>'
                paragraphs.append(t("You sign in to {company} at {address}. Keep this address: it "
                                    "is where you sign in from now on.",
                                    company=company, address=sign_in))
            action_label = t("Set your password")
        else:
            subject = t("Reset your password for {company}", company=self.default_company.name or "")
            paragraphs = [
                t("We received a request to reset the password for your account at {company}. "
                  "Use the link below to choose a new one.", company=company),
                t_plural("The link is valid for {count} hour.", "The link is valid for {count} hours.",
                         count=RESET_LINK_HOURS),
                t("If you did not request this, you can ignore this email and your password will "
                  "not change."),
            ]
            action_label = t("Reset your password")

        greeting = t("Hello {name},", name=html_escape(self.name)) if self.name else t("Hello,")
        body = (
            f"<p>{greeting}</p>"
            + "".join(f"<p>{paragraph}</p>" for paragraph in paragraphs[:1])
            + f'<p><a href="{link}">{action_label}</a></p>'
            + f"<p>{t('Or paste this link into your browser:')}<br/>{link}</p>"
            + "".join(f"<p>{paragraph}</p>" for paragraph in paragraphs[1:])
        )

        # Branding company is named here rather than left to the delivering environment:
        # the queue is flushed by a cron whose environment is the scheduler's, not the
        # inviter's, so the footer would otherwise be whichever company that resolves to.
        OutgoingMailServer = get_model("OutgoingMailServer")
        await OutgoingMailServer.send_email(
            # Authorless on purpose: this is system mail ABOUT the recipient, so naming an
            # author would put the recipient's own name in the From line ("Portal User
            # <noreply@…>") and set Reply-To to their own address. With no author it sends
            # under the brand name, which is what a credential email must look like.
            author=None,
            contact_emails=[self.email],
            subject=subject,
            body=body,
            attachments=[],
            tracking_identifier=f"user_{self.id}_{kind}",
            layout="Branded",
            company=self.default_company,
            send_immediately=False,
        )

    async def _send_signup_confirmation(cls, *, email: str, name: str, token: str, hours: int,
                                        company_id=None):
        """Email the link that completes a self-registration (`/auth/signup`).

        Nothing exists yet — no login, no contact — so this is addressed to the typed address,
        not to a user. Following the link is what proves the address belongs to the person,
        and only then is the account created (see `_create_from_signup`). `hours` is the link's
        real lifetime, which the signup endpoint sets, so the email states what is true.
        """
        base_url = await get_base_url()
        link = f"{base_url}/confirm-signup?token={token}"
        company = await get_model("Company").filter(id=company_id).first() if company_id else None
        company_name = company.name if company else ""
        greeting = t("Hello {name},", name=html_escape(name)) if name else t("Hello,")
        body = (
            f"<p>{greeting}</p>"
            f"<p>{t('Confirm your email address to finish creating your account at {company}.', company=html_escape(company_name))}</p>"
            f'<p><a href="{link}">{t("Confirm my email")}</a></p>'
            f"<p>{t('Or paste this link into your browser:')}<br/>{link}</p>"
            f"<p>{t_plural('The link is valid for {count} hour.', 'The link is valid for {count} hours.', count=hours)}</p>"
            f"<p>{t('If you did not sign up, you can ignore this email: no account is created until the link is followed.')}</p>"
        )
        # Authorless, like every credential email: system mail about the recipient, sent under
        # the brand name of the company the signup was made on.
        await get_model("OutgoingMailServer").send_email(
            author=None,
            contact_emails=[email],
            subject=t("Confirm your email address for {company}", company=company_name),
            body=body,
            attachments=[],
            tracking_identifier=f"signup_{cls._reset_token_digest(token)[:12]}",
            layout="Branded",
            company=company,
            send_immediately=False,
        )

    async def _invite(self) -> str:
        """Issue a 7-day invitation, email it, and return its set-password link — for a caller
        that also hands it to the person directly (a hosted workspace's buyer, taken straight from
        their purchase to setting a password). Issuing another replaces it."""
        token = await self._generate_reset_token(hours=24 * INVITE_LINK_DAYS)
        await self._send_credential_email(token, kind="invite")
        return f"{await get_base_url()}/reset-password?token={token}"

    async def send_invite(self):
        """Invite the user: issue a 7-day token and email a set-password link."""
        await self._invite()
        return {
            "type": "notify",
            "message": t("Invitation sent to {email}.", email=self.email),
        }

    async def action_turn_off_two_step(self):
        """Turn off someone's two-step verification — the way back in after a lost phone.

        Without it, losing the authenticator AND the backup codes locked the person out for good:
        Preferences, where two-step is switched off, is behind the sign-in it guards. The button
        is administrators' only; the User model's own access rules are checked too, because
        /api/execute reaches this method directly."""
        env = env_ctx.get()
        await type(self).validate_access([self], "update", env)
        if not self.totp_enabled:
            raise UserError(t("Two-step verification is already off for {user}.", user=self.display_name))
        with elevate():
            await self.update(totp_enabled=False, totp_secret=None, backup_codes=None)
        return {"type": "notify", "color": "green",
                "message": t("Two-step verification is off for {user}. They sign in with their password and "
                             "can set it up again from Preferences.", user=self.display_name)}

    async def action_change_password(self):
        """Open Change Password for this user: set one now, or email them a reset link."""
        return {"type": "wizard", "model": "ChangePasswordWizard", "title": t("Change Password"),
                "ctx": {"active_id": self.id, "default_user": self.id}}

    async def reset_password(self):
        """Trigger a password reset: issue a 24h token and email a reset link."""
        token = await self._generate_reset_token(hours=RESET_LINK_HOURS)
        await self._send_credential_email(token, kind="reset")
        return {
            "type": "notify",
            "message": t("Password reset link sent to {email}.", email=self.email),
        }

    async def action_user_groups(self):

        if self.id:
            query = f"Q(users__id__in = {[self.id]})"

            action_id = await get_model("WindowAction").filter(identifier="groups_action").first()
            if action_id:
                action = await get_action(action_id.id, global_filter=query)
                return action


class FkUserGroup(Model):
    user = ManyToOne("User", related_name="user_groups", on_delete="CASCADE")
    group = ManyToOne("Group", related_name="group_users", on_delete="CASCADE")


class FkUserCompany(Model):
    user = ManyToOne("User", related_name="user_companies", on_delete="CASCADE")
    company = ManyToOne("Company", related_name="company_users", on_delete="CASCADE")
