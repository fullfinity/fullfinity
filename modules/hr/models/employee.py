# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q
from fullfinity.engine.context import env_ctx, name_search_ctx
from fullfinity.engine.utils import get_current_user_group_identifiers
from datetime import date

# The one canonical list, shared with User.timezone — a value synced from the linked
# user is therefore always a valid Employee.timezone choice too.
from fullfinity.modules.core.timezones import TIMEZONE_CHOICES

# Groups whose members act across the whole org (no self-service subtree limit).
_ORG_WIDE_GROUPS = {"hr_manager", "hr_assistant", "core_admin"}


class EmployeeTag(Model):
    """A free-form label for grouping/filtering employees."""

    _verbose_name = "Employee Tag"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Tag")
    color = Char(max_length=32, description="Color")
    active = Boolean(default=True, description="Active")


class Employee(Model):
    """An employee. The single source of truth for employment data; it **links to**
    identity records rather than duplicating them — ``work_contact`` (the public
    Contact row, if any) and ``user`` (login for self-service). HR-private fields
    (date of birth, personal contact, national id, bank) live here behind the
    ``hr_manager`` group, never copied to the public Contact.

    ``manager`` opts into the hierarchy primitive (``_parent_field``), giving an
    indexed ``parent_path`` + cycle guard for the org chart."""

    _verbose_name = "Employee"
    # A person: every relation to this model shows their picture beside the name.
    _avatar_field = "image"
    # Unique within the COMPANY, matching how it is numbered: each company
    # counts its own, so two may hold the same reference.
    _unique_together = [("company", "employee_ref")]
    # Numbered from the documents that exist, not a stored counter — see
    # `_numbering`. Scope and period are stated rather than assumed.
    _numbering = {
        "employee_ref": {
            "when": "create",
            "sequence": "hr_employee_sequence",
            "date": None,
        },
    }
    _name_field = "name"
    _parent_field = "manager"
    _track = True
    _global_search = True
    _order_by = ["name ASC"]
    _collaborate = True
    _follow_fields = ["work_contact", "manager.work_contact"]

    name = Char(max_length=255, required=True, index=True, description="Employee Name")
    # Unique: this is the document's identity. Nothing refused a second row carrying
    # the same number, so a concurrency bug in the generator went unnoticed until two
    # orders turned up as SO-2026-00022. The number is assigned in create(), so the
    # "Draft" placeholder is never what lands in the column.
    employee_ref = Char(max_length=64, readonly=True, index=True, description="Reference")
    active = Boolean(default=True, description="Active")
    image = File(description="Photo")

    # --- identity links (never duplicated) ---
    work_contact = ManyToOne(
        "Contact",
        related_name="employees",
        on_delete="SET NULL",
        description="Work Contact",
        # A human, not a company or one of its addresses.
        filter="Q(entity_type='Person')",
    )
    user = ManyToOne(
        "User",
        related_name="employees",
        on_delete="SET NULL",
        description="Related User",
        filter="Q(groups__identifier='core_internal')",
    )

    # --- work information ---
    job_position = ManyToOne(
        "JobPosition",
        related_name="employees",
        on_delete="SET NULL",
        description="Job Position",
    )
    department = ManyToOne(
        "Department",
        related_name="employees",
        on_delete="SET NULL",
        description="Department",
    )
    manager = ManyToOne(
        "Employee",
        related_name="team_members",
        on_delete="SET NULL",
        description="Manager",
    )
    work_schedule = ManyToOne(
        "WorkSchedule",
        related_name="employees",
        on_delete="SET NULL",
        description="Working Schedule",
    )
    work_email = Char(max_length=255, description="Work Email", searchable=True)
    work_phone = Char(max_length=150, phone=True, description="Work Phone")
    work_location = Char(max_length=255, description="Work Location")
    timezone = Selection(
        choices=TIMEZONE_CHOICES,
        default="UTC",
        description="Timezone",
        hint="The timezone this employee's shifts and attendance are read in. Kept in "
        "sync with their linked user account when one is set; set it directly for "
        "employees who have no login.",
    )
    hire_date = Date(
        required=True,
        default=lambda self: self._default_hire_date(),
        description="Date of Joining",
        hint="Start of service — the anchor for leave accrual and tenure.",
    )
    employment_status = Selection(
        choices=["Active", "On Leave", "Notice Period", "Offboarded"],
        default="Active",
        description="Status",
    )
    tags = ManyToMany(
        "EmployeeTag",
        related_name="employees",
        through="FkEmployeeTag",
        description="Tags",
    )
    skills = OneToMany("EmployeeSkill", related_name="employee", description="Skills", clone=True)
    # Direct reports, for the form's Team button.
    team_members = OneToMany("Employee", related_name="manager", description="Team")
    team_member_count = Integer(
        default=0, store=False, aggregate=Count("team_members"), description="Team",
    )
    company = ManyToOne(
        "Company",
        related_name="employees",
        on_delete="CASCADE",
        required=True,
        default=lambda self: get_user_company(self),
        description="Company",
    )

    # --- private information ---
    # Gated to hr_manager at the MODEL level (`groups=`), not just in the views: this
    # makes serialize() omit the field VALUES for anyone outside hr_manager, so the
    # data is withheld from the API too — not merely hidden in the form. Employee is a
    # company-wide directory (every user reads it), so without this a colleague could
    # pull another's bank account / national id / DOB via a direct query. Filtering is
    # OUTPUT-only: internal Python reads (payroll using nationality/bank_account) are
    # unaffected. The matching `groups: [hr_manager]` in employee_views.yaml stays as the
    # UI half of the same gate.
    date_of_birth = Date(description="Date of Birth", groups=["hr_manager"])
    # Some statutory rules depend on it — Maharashtra's professional tax exempts women
    # earning up to Rs 25,000 a month, men only up to Rs 7,500.
    gender = Selection(choices=["Female", "Male", "Other"], description="Gender", groups=["hr_manager"])
    personal_email = Char(max_length=255, description="Personal Email", groups=["hr_manager"])
    personal_phone = Char(max_length=150, phone=True, description="Personal Phone", groups=["hr_manager"])
    emergency_contact_name = Char(max_length=255, description="Emergency Contact", groups=["hr_manager"])
    emergency_contact_phone = Char(max_length=150, phone=True, description="Emergency Phone", groups=["hr_manager"])
    national_id = Char(max_length=100, description="National ID", groups=["hr_manager"])
    nationality = ManyToOne(
        "Country",
        related_name="nationals",
        on_delete="SET NULL",
        description="Nationality",
        hint="Drives national-vs-expat treatment in payroll (e.g. GCC social insurance).",
        groups=["hr_manager"],
    )
    bank_account = Char(max_length=100, description="Bank Account", groups=["hr_manager"])

    async def assign_document_company(cls, documents):
        """Give each HR document (time off, attendance, overtime, appraisal, goal, contract,
        payslip, expense report) its employee's company — the one answer every such
        `compute_company` calls. A document used to take the company of whoever created it,
        so HR staff working in one company could not record leave or pay for an employee of
        another: the write was refused as a cross-company reference. An employee shared
        across companies leaves the company the document already has, else the creator's."""
        await documents.fetch_related("employee", "employee__company")
        fallback = None
        for document in documents:
            employee = document.employee
            if employee is not None and employee.company is not None:
                document.company = employee.company
            elif document.company_id is None:
                if fallback is None:
                    fallback = await get_user_company(document)
                document.company = fallback

    async def _default_hire_date(self):
        """The first day of service when nobody typed one: the day the employee was added —
        today on a new record. It is the ONE start of service: time off accrues from it and
        payroll counts tenure from it, so it is required. (Blank, accrual answered 0 forever
        while payroll fell back to the contract's start — two answers to one question.)

        Also how employees recorded before it was required were dated, so an existing record
        gets the day it was created. Modules that know an earlier start extend this
        (`hr_contract`: the first contract)."""
        if self.created_date is None:
            return await company_today(self.company_id)
        return await company_date(self.created_date, self.company_id)

    async def create(cls, records):
        for record in records:
            # Numbered by the engine from `_numbering`.
            # When the employee is linked to a user, the user's timezone is authoritative —
            # seed it here unless the caller passed an explicit one.
            if record.get("user") and not record.get("timezone"):
                tz = await cls._user_timezone(record["user"])
                if tz:
                    record["timezone"] = tz
            # The work contact is the party record the rest of the system needs — the payee
            # on an expense payable, the follower on this employee's own documents, the
            # address a schedule notice reaches. It is resolved here rather than typed into
            # a form field: a field nobody fills leaves every one of those silently doing
            # nothing. A caller that supplied one has answered the question already.
            if not record.get("work_contact"):
                record["work_contact"] = await cls._resolve_work_contact(
                    record.get("name"), record.get("work_email"), record.get("user")
                )
        return await super().create(records)

    async def update(cls, records, **vals):
        # Re-linking to a (different) user re-mirrors that user's timezone, unless the
        # caller is explicitly setting a timezone in the same write.
        if vals.get("user") and "timezone" not in vals:
            tz = await cls._user_timezone(vals["user"])
            if tz:
                vals["timezone"] = tz
        # An employee who gains a login adopts that login's contact rather than keeping a
        # second row for the same person — but only when they have none yet: an existing
        # contact may already be the partner on posted journal lines.
        if vals.get("user") and "work_contact" not in vals:
            for record in records:
                if not record.work_contact_id:
                    contact = await cls._user_contact(vals["user"])
                    if contact:
                        vals["work_contact"] = contact
                    break
        # `work_email` owns the address, so it flows to the contact. It does NOT overwrite
        # one somebody else set: the contact may be shared with the person's login or be a
        # pre-existing address-book entry for a customer who also works here. Write only
        # where the slot is empty or still holds the value we put there.
        if "work_email" in vals and "work_contact" not in vals:
            await cls._sync_contact_email(records, vals["work_email"])
        return await super().update(records, **vals)

    async def action_view_team(self):
        """Open this employee's direct reports."""
        return await get_action(
            identifier="hr_employee_action",
            global_filter=f"Q(manager__id={self.id})",
            ctx={"default_manager": self.id},
        )

    @Model.method
    async def action_create_user(cls, records):
        """Give these employees a login, reusing the identity they already have.

        MATCH BEFORE MINT, the same rule the work contact follows: an account already on
        that work email is LINKED rather than duplicated — a second login costs a seat and
        splits the person's access. A new one is created against the employee's own work
        contact, so `User.create` adopts it instead of manufacturing a second Contact for
        someone the address book already knows.
        """
        User = get_model("User")
        created, linked, no_email = 0, 0, 0
        for record in records:
            if record.user_id:
                continue  # already has a login; the button is hidden for these anyway
            if not record.work_email:
                no_email += 1
                continue
            existing = await User.filter(Q(email__iexact=record.work_email)).first()
            if existing:
                await cls.update([record], user=existing)
                linked += 1
                continue
            await record.fetch_related("work_contact")
            user = await User.create(
                name=record.name,
                email=record.work_email,
                contact=record.work_contact,
                default_company=record.company_id,
                timezone=record.timezone or "UTC",
            )
            await cls.update([record], user=user[0])
            created += 1

        parts = []
        if created:
            parts.append(t_plural("Created {count} login.", "Created {count} logins.", count=created))
        if linked:
            parts.append(t_plural(
                "Linked {count} existing account.", "Linked {count} existing accounts.", count=linked,
            ))
        if no_email:
            parts.append(t_plural(
                "{count} employee has no work email, so no login could be made for them.",
                "{count} employees have no work email, so no login could be made for them.",
                count=no_email,
            ))
        if not parts:
            return {"type": "notify", "color": "blue", "message": t("Every one of these employees already has a login.")}
        return {
            "type": "notify",
            "color": "orange" if no_email and not (created or linked) else "green",
            "message": " ".join(parts),
        }

    async def _resolve_work_contact(cls, name, work_email, user_ref):
        """The Contact standing for this employee.

        The linked user's contact when there is one — a login already carries an identity,
        and minting a second splits the person in two. Otherwise an address-book match on
        the work email, so a rehire or someone who is already a customer is recognised
        rather than duplicated. Otherwise a new Person.

        MATCH BEFORE MINT is the whole rule; the same one `action_create_user` applies to
        logins. The contact is left **company-less** on purpose: it is master data, and
        stamping it with the employee's company would hide the person from every other
        company in the group.
        """
        contact = await cls._user_contact(user_ref)
        if contact:
            return contact
        Contact = get_model("Contact")
        if work_email:
            existing = await Contact.filter(
                Q(email__iexact=work_email) & Q(entity_type="Person")
            ).first()
            if existing:
                return existing
        created = await Contact.create(
            name=name or "",
            email=work_email or None,
            entity_type="Person",
        )
        return created[0] if created else None

    async def _user_contact(cls, user_ref):
        """The Contact belonging to a user given as an id or a record — `User.create`
        always mints one, so a login is never contact-less."""
        uid = user_ref if user_ref is None or isinstance(user_ref, int) else user_ref.id
        if not uid:
            return None
        user = await get_model("User").filter(id=uid).prefetch_related("contact").first()
        return user.contact if user else None

    async def _sync_contact_email(cls, records, new_email):
        """Push a changed `work_email` onto the employee's contact, without clobbering an
        address someone else owns (see the caller)."""
        Contact = get_model("Contact")
        for record in records:
            if not record.work_contact_id:
                continue
            await record.fetch_related("work_contact")
            contact = record.work_contact
            if not contact:
                continue
            if contact.email and contact.email != record.work_email:
                continue  # somebody else set this address — leave it alone
            await Contact.update([contact], email=new_email or None)

    async def _user_timezone(cls, user_ref):
        """The timezone of a user given as an id or a record; None if unset."""
        uid = user_ref if user_ref is None or isinstance(user_ref, int) else user_ref.id
        if not uid:
            return None
        user = await get_model("User").filter(id=uid).first()
        return user.timezone if user else None

    async def org_reports_filter(cls):
        """A ``Q`` selecting the employees the CURRENT user may act *for* in a
        self-service sense — themselves plus everyone below them in the org tree
        (direct **and** indirect reports, via the indexed ``parent_path``).

        Returns ``None`` when the user is org-wide (HR/admin) — meaning "no
        restriction, every employee". Returns an empty-match ``Q`` when the user has
        no linked employee (they manage no one). Callers AND this into their query;
        a ``None`` result means skip the restriction.

        Consumed by both this model's ``name_search`` (to scope a picker) and leave
        filing enforcement, so the dropdown and the save agree on one definition.
        """
        if get_current_user_group_identifiers() & _ORG_WIDE_GROUPS:
            return None
        env = env_ctx.get()
        me = await cls.filter(user=env.user_id).first() if env and env.user_id else None
        if not me:
            return Q(id__in=[])
        # parent_path is "<ancestors>/<self_id>/", so a startswith match returns the
        # subtree rooted at me — me included. Fall back to just self if it's unset.
        if me.parent_path:
            return Q(parent_path__startswith=me.parent_path)
        return Q(id=me.id)

    async def name_search(cls, term=None, limit=None, filters=None, operator="icontains"):
        # A picker that asks for org-scoped options (e.g. the leave form's employee
        # field sends ctx {scope: org_reports}) is narrowed to the current user's
        # subtree. Every other Employee picker sends no such ctx and is unaffected.
        if name_search_ctx.get().get("scope") == "org_reports":
            filter_q = await cls.org_reports_filter()
            if filter_q is not None:
                filters = (filters & filter_q) if filters is not None else filter_q
        return await super().name_search(term=term, limit=limit, filters=filters, operator=operator)


class FkEmployeeTag(Model):
    """M2M join: Employee ↔ EmployeeTag."""

    _verbose_name = "Employee Tag Relation"

    employee = ManyToOne("Employee", related_name="tag_relations", on_delete="CASCADE", description="Employee")
    tag = ManyToOne("EmployeeTag", related_name="employee_relations", on_delete="CASCADE", description="Tag")
