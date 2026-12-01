# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from .account import ACCOUNT_TYPES


async def all_key_accounts_mapped():
    """Module-level onboarding completion hook (referenced as
    ``fullfinity.modules.invoicing.models.account_role:all_key_accounts_mapped`` from the
    "Map Key Accounts" step's ``check_method``). Delegates to AccountRole."""
    return await get_model("AccountRole").all_required_mapped()


class AccountRole(Model):
    """Canonical catalog of GL-account *roles* — the stable, chart-independent handles a
    feature resolves ("the default income account", "bank charges") instead of shipping a
    blank-required Account setting.

    Seeded as DATA from each module's ``data/account_roles.yaml`` (loads in production and
    is extensible by third-party modules), never a hardcoded Python table. A role only
    *names a requirement* — the code/name/type of the account that fills it lives in the
    chart, and the per-company binding lives in :class:`AccountRoleMapping`, so the whole
    thing survives a customer swapping the chart of accounts.

    The role handle features resolve by is the record's ``identifier`` (a stable
    snake_case routing key, e.g. ``bank_charges``) — resolve via
    ``Account.resolve_role("bank_charges")``.
    """

    _verbose_name = "Account Role"
    _name_field = "name"
    _order_by = ["sequence ASC", "identifier ASC"]

    name = Char(max_length=255, required=True, description="Name", translate=True)
    description = Text(
        description="Description",
        hint="What this account role is used for — shown on the Key Accounts screen",
    )
    # The account type this role fills — used to pre-fill a new mapping and (via
    # `fallback_type`) to resolve a sensible default when the role is unmapped.
    account_type = Selection(
        choices=ACCOUNT_TYPES,
        required=True,
        description="Account Type",
        hint="The kind of account this role is",
    )
    fallback_type = Selection(
        choices=ACCOUNT_TYPES,
        description="Fallback Type",
        hint="Account type resolve_role falls back to when this role is unmapped "
        "(defaults to Account Type)",
    )
    # The account (by `identifier`) that plays this role in OUR shipped chart. Used only to
    # materialize the default per-company mapping on a company that adopted our chart; empty
    # for roles with no seeded default. A custom chart maps via onboarding, never this.
    default_account_identifier = Char(
        max_length=255,
        description="Default Account Identifier",
        hint="Identifier of the account that fills this role in the shipped chart",
    )
    # Roles a core feature genuinely cannot run without. The guardrail test asserts every
    # shipped chart can satisfy each required role, and onboarding highlights them.
    required = Boolean(default=False, description="Required")
    # Group heading on the Key Accounts screen (e.g. "Sales", "Payments", "Payroll").
    category = Char(max_length=64, description="Category")
    sequence = Integer(default=100, description="Sequence")

    async def _best_guess_account(cls, role, company_id):
        """The account to pre-bind a role to for one company, most-confident first:
        the exact shipped-chart account (by identifier), else — for a chart that doesn't
        carry it (a customer's imported chart) — the first account of the role's fallback
        type. Scoped to the company's own accounts plus global (unscoped) ones, mirroring
        the account company-isolation rule. May return None (nothing of the right kind)."""
        Account = get_model("Account")
        visible = Account.company_visibility_q(company_id)
        if role.default_account_identifier:
            account = await Account.filter(
                Q(identifier=role.default_account_identifier) & visible
            ).first()
            if account:
                return account
        ftype = role.fallback_type or role.account_type
        if ftype:
            return await Account.filter(Q(type=ftype) & visible).order_by("code ASC").first()
        return None

    async def apply_role_defaults(cls, defaults, field_role_map, company_id=None):
        """Pre-fill a form's Account fields from their roles, so a form opens showing the
        sensible resolved account (editable) instead of a blank picker. `field_role_map`
        is ``{field_name: role_slug}``. Only fills a field that isn't already set in
        `defaults` (a stored value / explicit override wins), and only when the role
        resolves — mutates and returns `defaults`. Call it from a model's ``_default_get``
        after ``super()``."""
        Account = get_model("Account")
        for field_name, role in field_role_map.items():
            if defaults.get(field_name):
                continue
            account = await Account.resolve_role(role, company_id=company_id, required=False)
            if account:
                defaults[field_name] = account
        return defaults

    async def materialize_current_company(cls):
        """``on_open`` hook for the Key Accounts action: ensure the viewed companies' role
        mappings exist before the list renders. New installs materialize on
        install/company-create, but a database that had invoicing installed (or a company
        created) BEFORE roles existed has none — this self-heals it to the pre-filled
        checklist on first open, instead of showing an empty list, with no reinstall."""
        env = env_ctx.get()
        for company_id in (env.active_company_ids or []):
            await cls.materialize_mappings(company_id)

    async def all_required_mapped(cls):
        """True when every REQUIRED role has a mapping WITH an account for the company
        being acted for — the onboarding "Map Key Accounts" step's completion check. A
        blank placeholder row (account unset) counts as not-yet-mapped, so the step stays
        actionable until the customer confirms each key account.

        Keyed on `env.company_id`, NOT `active_company_ids[0]`: a mapping is a per-company
        row with a real `company` FK, and the switcher's selection is an arbitrarily
        ordered set. Reading the first of it made the step tick and un-tick according to
        whichever company happened to sort first — for anyone with more than one company
        selected, a step about a company they were not looking at.
        """
        env = env_ctx.get()
        company_id = env.company_id
        if not company_id:
            return False
        Mapping = get_model("AccountRoleMapping")
        required = await cls.filter(required=True).all()
        for role in required:
            mapped = await Mapping.filter(
                company__id=company_id, role__id=role.id, account__isnull=False
            ).exists()
            if not mapped:
                return False
        return True

    async def materialize_mappings(cls, company_id):
        """Pre-bind account roles to one company's chart — the "Map Key Accounts" defaults.

        For each catalog role not already mapped for this company, bind it to its
        best-guess account (exact shipped-chart account, else first account of the
        fallback type). REQUIRED roles always get a row (even a blank one when the chart
        has nothing of the right kind) so the Key Accounts screen shows the full checklist
        to confirm; optional roles only get a row when a concrete account is found (no
        placeholder clutter for modules a company doesn't use).

        Runs on our-chart install, on company creation, and after a company adopts a
        fiscal localization (which brings the accounts into scope). Idempotent — it never
        overwrites an existing mapping, so a customer's confirmed choice is preserved.

        The whole body runs under `as_company(company_id)`: it materializes mappings for
        the company it was HANDED, which is routinely NOT one the caller has selected in the
        company switcher (a module post_update loops every company; company creation runs
        under the creator's own selection). Without narrowing the selection, the "already
        mapped" probe below is filtered to nothing for every other company, while the
        elevated create — which no company filter touches — inserts a duplicate and trips
        the (company, role) unique constraint.
        """
        if not company_id:
            return
        Mapping = get_model("AccountRoleMapping")

        with as_company(company_id):
            roles = await cls.filter().all()
            for role in roles:
                existing = await Mapping.filter(
                    company__id=company_id, role__id=role.id
                ).first()
                if existing:
                    continue
                account = await cls._best_guess_account(role, company_id)
                if account is None and not role.required:
                    continue  # don't seed empty placeholders for optional roles
                with elevate():
                    await Mapping.create(
                        company=company_id,
                        role=role.id,
                        account=account.id if account else None,
                    )


class AccountRoleMapping(Model):
    """Per-company binding: which real Account plays a given role for this company.

    This is where a role resolves to an account — decoupled from account identifiers so a
    customer who tears down our chart and imports their own re-points these once (via the
    onboarding "Map Key Accounts" step) instead of hunting scattered blank config fields.
    One row per (company, role). Deleting the target account cascades the row away, so an
    unmapped role gracefully falls back to type until re-mapped.
    """

    # "Key Account" is what this is called everywhere a user meets it — the screen, the
    # onboarding step, every resolve_role error. The model is named for the mechanism, so
    # the verbose name has to carry the user's word or the breadcrumb reads as a fourth
    # name for the same thing.
    _verbose_name = "Key Account"
    _name_field = "role"
    _unique_together = [("company", "role")]
    # Category first so the screen reads as grouped sections rather than 32 flat rows.
    # Materialization walks the catalog in `sequence` order, so id keeps each section in
    # the order the roles were authored in.
    _order_by = ["role_category ASC", "id ASC"]

    company = ManyToOne(
        "Company",
        related_name="account_role_mappings",
        required=True,
        on_delete="CASCADE",
        description="Company",
        default=lambda self: get_user_company(self),
    )
    role = ManyToOne(
        "AccountRole",
        related_name="mappings",
        required=True,
        on_delete="CASCADE",
        description="Role",
    )
    # Optional so a required-role row can exist as a "needs mapping" placeholder on a
    # chart that has nothing of the right kind yet — resolve_role treats an empty account
    # as unmapped (falls back to type), and the Key Accounts screen flags it to fill in.
    account = ManyToOne(
        "Account",
        related_name="role_mappings",
        on_delete="CASCADE",
        description="Account",
    )

    # --- What the role IS, surfaced on the screen ------------------------------------
    # The catalog already carries a plain-English description, a grouping and a required
    # flag; without them the screen is two opaque columns and the user cannot tell what a
    # row is for, which ones matter, or how they relate. Category is stored so the list can
    # group and order by it in SQL; the rest are read-through.
    role_description = Text(
        related_field="role__description",
        store=False,
        description="What It's For",
    )
    role_category = Char(
        max_length=64,
        related_field="role__category",
        description="Category",
    )
    role_required = Boolean(
        related_field="role__required",
        store=False,
        description="Required",
    )

    resolution = Char(
        max_length=255,
        calculate="calc_resolution",
        store=False,
        description="Status",
        hint="What this key account currently resolves to when no account is mapped",
    )

    @Model.calculate("account", "role")
    async def calc_resolution(self):
        """Say what an unmapped row actually DOES.

        Leaving a key account blank is not "nothing happens": posting falls back to the
        first account of the role's type, so the books fill up with a choice nobody made
        and nothing on screen admits it. A mapped row needs no commentary — the account
        column speaks for itself.
        """
        Account = get_model("Account")
        resolved_by_row = {}
        for record in self:
            if record.account_id or not record.role:
                continue
            resolved = await Account.resolve_role(
                record.role.identifier, company_id=record.company_id, required=False,
            )
            if resolved:
                resolved_by_row[record.id] = (resolved.id, record.company_id)
        # The company's own number and label for each account: one read per company, asked
        # for that company (the overlay is per company) and asking for them explicitly —
        # the record the resolver hands back is not guaranteed to carry its calculated
        # display fields, and reading one it never loaded raises.
        labels = {}
        by_company = {}
        for account_id, company_id in resolved_by_row.values():
            by_company.setdefault(company_id, set()).add(account_id)
        for company_id, ids in by_company.items():
            with as_company(company_id):
                for account in await Account.filter(id__in=list(ids)).with_fields(
                    "id", "code", "name", "display_code", "display_name",
                ).all():
                    labels[(company_id, account.id)] = (
                        f"{account.display_code or account.code} {account.display_name or account.name}".strip()
                    )
        for record in self:
            if record.account_id:
                record.resolution = ""
            elif record.id in resolved_by_row:
                account_id, company_id = resolved_by_row[record.id]
                record.resolution = t(
                    "Not mapped — posting to {account}",
                    account=labels.get((company_id, account_id), ""),
                )
            else:
                record.resolution = t("Not mapped — no account of this kind exists yet")

    async def set_account(cls, role, account, company_id):
        """Point one company's `role` at `account` — the programmatic form of editing a row
        on the Key Accounts screen, and the single upsert every caller shares.

        `role` is an AccountRole slug (its `identifier`), `account` an Account record or id
        (None clears the binding, which makes the role resolve by type again). Returns the
        mapping, or None when no such role exists.

        Runs under `as_company(company_id)`: the mapping table is company-scoped, so callers
        acting for a company the reader has not selected (a migration looping every company,
        a localization adoption) would otherwise find no existing row and insert a duplicate
        that trips the (company, role) unique constraint.
        """
        catalog = await cls._catalog_role(role)
        if not catalog:
            return None
        account_id = account.id if hasattr(account, "id") else account
        with as_company(company_id):
            mapping = await cls.filter(
                company__id=company_id, role__id=catalog.id
            ).first()
            with elevate():
                if mapping:
                    await mapping.update(account=account_id)
                    return mapping
                return (await cls.create(
                    company=company_id, role=catalog.id, account=account_id
                ))[0]

    async def _catalog_role(cls, role):
        """The AccountRole for a slug, or None. Accepts a record or an `identifier`."""
        if isinstance(role, str):
            return await get_model("AccountRole").filter(identifier=role).first()
        return role
