# SPDX-License-Identifier: Apache-2.0
import re

from fullfinity.engine.base import *


# The CrmLead fields a contact-form answer may be mapped onto. Only text-assignable
# scalar targets are exposed — a relational (source/campaign/team) or Selection
# (type/priority) target can't take arbitrary form text and is deliberately absent,
# so an incompatible mapping can't be authored. `field_types` is the type-compat
# whitelist the builder uses to decide which targets to offer for a given form field.
_TEXT_FIELD_TYPES = ["text", "email", "tel", "textarea", "select"]
_LEAD_MAP_TARGETS = [
    {"value": "name", "label": "Lead Title", "field_types": _TEXT_FIELD_TYPES},
    {"value": "contact_name", "label": "Contact Name", "field_types": ["text", "select"]},
    {"value": "email_from", "label": "Email", "field_types": ["email", "text"]},
    {"value": "phone", "label": "Phone", "field_types": ["tel", "text"]},
    {"value": "mobile", "label": "Mobile", "field_types": ["tel", "text"]},
    {"value": "job_position", "label": "Job Position", "field_types": ["text", "select"]},
    {"value": "website", "label": "Website", "field_types": ["text"]},
    {"value": "street", "label": "Street", "field_types": ["text"]},
    {"value": "city", "label": "City", "field_types": ["text"]},
    {"value": "zip", "label": "Zip / Postal Code", "field_types": ["text"]},
    {"value": "description", "label": "Notes / Message", "field_types": _TEXT_FIELD_TYPES},
]

# Scalar targets are set directly on the lead. `description` (notes) is handled
# separately: everything mapped to it — plus every unmapped-but-filled answer — is
# folded into the notes body, so nothing a visitor typed is ever dropped.
_SCALAR_TARGETS = {t["value"] for t in _LEAD_MAP_TARGETS} - {"description"}

# Legacy fallback: sections seeded before per-field mapping existed have no `crm_map`
# key. Infer a target from the field's id so those installs keep capturing leads.
_LEGACY_ID_MAP = {
    "name": "contact_name",
    "full_name": "contact_name",
    "email": "email_from",
    "phone": "phone",
    "mobile": "mobile",
    "subject": "name",
    "message": "description",
    "comments": "description",
    "comment": "description",
    "enquiry": "description",
}

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class WebsiteCrmBridge(Model):
    """Capture website contact-form submissions as CRM leads.

    Overrides the base Website hooks (called by the contact controller after the
    notification email). Each contact-form field declares, in the section builder,
    which CrmLead field its answer maps onto (`crm_map`); this reads that mapping
    explicitly instead of guessing, and folds every unmapped answer into the lead's
    notes so nothing the visitor typed is lost.
    """

    __inherit__ = "Website"

    @Model.client_callable
    async def lead_mappable_fields(cls):
        """The CrmLead targets the section builder may map a form field onto."""
        return [dict(t) for t in _LEAD_MAP_TARGETS]

    async def capture_contact_lead(cls, fields, settings):
        fields = fields or {}
        settings = settings or {}
        field_defs = settings.get("fields") or []

        # Map each field def to its submission key + declared/inferred CRM target.
        vals = {}          # CrmLead field -> value (explicit scalar targets)
        notes = []         # "Label: value" lines for description + unmapped answers

        seen_keys = set()
        for fdef in field_defs:
            key = fdef.get("id") or fdef.get("_id")
            if not key:
                continue
            seen_keys.add(key)
            raw = fields.get(key)
            value = str(raw).strip() if raw is not None else ""
            if not value:
                continue

            label = fdef.get("label") or key.replace("_", " ").title()

            # Explicit mapping wins; a field with no `crm_map` key at all (legacy
            # seed data) falls back to inferring from its id. An explicit empty
            # string means "intentionally unmapped" → notes only.
            if "crm_map" in fdef:
                target = (fdef.get("crm_map") or "").strip()
            else:
                target = _LEGACY_ID_MAP.get(key, "")

            cls._apply_mapping(target, label, value, vals, notes)

        # Submissions can arrive with keys not present in the section's field defs
        # (older cached forms). Don't lose them — infer a target or drop into notes.
        for key, raw in fields.items():
            if key in seen_keys:
                continue
            value = str(raw).strip() if raw is not None else ""
            if not value:
                continue
            label = key.replace("_", " ").title()
            cls._apply_mapping(_LEGACY_ID_MAP.get(key, ""), label, value, vals, notes)

        # Nothing usable to identify the enquirer → don't create an empty lead.
        if not (vals.get("email_from") or vals.get("contact_name") or vals.get("phone") or vals.get("name")):
            return None

        # Lead title: an explicit `name` mapping, else a sensible synthesis.
        if not vals.get("name"):
            who = vals.get("contact_name")
            vals["name"] = f"Website enquiry from {who}" if who else "Website enquiry"

        # Everything destined for notes (description-mapped + unmapped answers) is
        # folded into the lead's description so nothing the visitor typed is lost.
        if notes:
            vals["description"] = "\n\n".join(notes)

        await cls._resolve_lead_owner(vals)

        CrmLead = get_model("CrmLead")
        return await CrmLead.create(**vals)

    async def _resolve_lead_owner(cls, vals):
        """Stamp the salesperson and team a website lead should land on.

        A visitor is not a salesperson, so CrmLead's own "the creator owns it" default
        deliberately stands down here and the bridge decides instead:

        1. the configured Website Lead Salesperson — an explicit choice wins outright,
        2. nobody, when CRM auto-assign is on — its round-robin owns the decision, and
           create() only assigns leads that arrive without a user, so naming one here
           would quietly defeat the setting,
        3. any sales user, so an enquiry on an install that never opened the settings
           screen still reaches a person instead of sitting unowned.

        The team follows the same order, falling back to the resolved salesperson's own
        team — the same tie the lead form draws when you pick a rep by hand.
        """
        env = env_ctx.get()
        CompanyConfig = get_model("CompanyConfig")
        company_id = env.company_id

        user_id = await CompanyConfig.get_value("website_crm_default_user", company_id)
        team_id = await CompanyConfig.get_value("website_crm_default_team", company_id)

        if not user_id and not await CompanyConfig.get_value("crm_auto_assign", company_id):
            User = get_model("User")
            with elevate():
                # A salesperson to hand the lead to — so a service account is not a
                # candidate however its groups are set: it never opens a screen, and a lead
                # assigned to one is a lead nobody is working.
                fallback = await User.filter(
                    Q(groups__identifier="sales_user_group"),
                    active=True,
                    service_account=False,
                ).order_by("id ASC").first()
            user_id = fallback.id if fallback else None

        if user_id:
            vals["user"] = user_id
        if team_id:
            vals["team"] = team_id
        elif not vals.get("team"):
            User = get_model("User")
            with elevate():
                owner = await User.filter(id=user_id).first() if user_id else None
                team = await get_model("SalesTeam").resolve_default(owner)
            if team:
                vals["team"] = team.id

    def _apply_mapping(cls, target, label, value, vals, notes):
        """Route one answer to its CRM target, degrading gracefully on a bad value.

        Scalar targets are set on `vals`. A value that fails its target's
        validation (e.g. an email target that isn't a valid email), an unmapped
        answer, or one mapped to notes/description, is appended to `notes` — so
        the answer still reaches the lead rather than being dropped.
        """
        if target == "email_from" and not _EMAIL_RE.match(value):
            notes.append(f"{label}: {value}")
            return

        if target in _SCALAR_TARGETS:
            vals[target] = value
        else:
            # description target, unmapped, or an unknown/relational target.
            notes.append(f"{label}: {value}")
