# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class CannedResponse(Model):
    """A reusable fragment of text an agent drops into a message they're already writing.

    Deliberately NOT an `EmailTemplate`. A template is a whole message — subject, recipients,
    an optional report — rendered against one record and *replacing* what you were composing.
    A canned response is a paragraph *inserted at the cursor*, with no subject and no
    recipients, so it works in the email composer and in a chat reply alike. The two are
    different operations, not one operation with different data.

    Scope: a response with no `owner` is shared with everyone; one with an owner is personal
    to them. On a shortcut collision the personal one wins (see `resolve`), so an agent can
    shadow a shared wording with their own without renaming it."""

    _verbose_name = "Canned Response"
    _name_field = "shortcut"
    # Personal shortcuts are unique per owner. Shared ones (owner IS NULL) are NOT covered by
    # this constraint — Postgres treats NULLs as distinct — so `_assert_shortcut_free` guards
    # that case explicitly.
    _unique_together = [("company", "owner", "shortcut")]

    shortcut = Char(
        max_length=64,
        required=True,
        description="Shortcut",
        hint="Type / followed by this in a message to insert the response.",
    )
    body = Text(
        required=True,
        description="Response",
        hint="Supports {{ record.field }} placeholders, rendered against the record you're writing on.",
    )
    owner = ManyToOne(
        "User",
        related_name="canned_responses",
        on_delete="CASCADE",
        description="Owner",
        hint="Leave empty to share this response with everyone.",
        filter="Q(groups__identifier='core_internal')",
    )
    company = ManyToOne(
        "Company",
        related_name="canned_responses",
        on_delete="CASCADE",
        description="Company",
        default=lambda self: get_user_company(self),
        required=True,
    )
    active = Boolean(default=True, description="Active")

    # ------------------------------------------------------------------ lifecycle
    async def create(cls, records):
        for record in records:
            record["shortcut"] = cls._normalize_shortcut(record.get("shortcut"))
        result = await super().create(records)
        for response in result:
            await response._assert_shortcut_free()
        return result

    async def update(cls, records, **vals):
        if "shortcut" in vals:
            vals["shortcut"] = cls._normalize_shortcut(vals["shortcut"])
        result = await super().update(records, **vals)
        if "shortcut" in vals or "owner" in vals:
            for response in records:
                await response._assert_shortcut_free()
        return result

    def _normalize_shortcut(cls, value):
        """One canonical form, so lookup is a plain equality match. The user may type `/refund`,
        `Refund ` or `refund` — all three store as `refund`."""
        cleaned = (value or "").strip().lstrip("/").strip().lower()
        if not cleaned:
            raise ValidationError(t("A canned response needs a shortcut."))
        if " " in cleaned:
            raise ValidationError(t("A shortcut cannot contain spaces — try {suggestion}.", suggestion=cleaned.replace(" ", "_")))
        return cleaned

    async def _assert_shortcut_free(self):
        """Reject a duplicate the DB constraint can't see: two *shared* responses (owner IS NULL)
        with the same shortcut, which Postgres allows because NULLs compare distinct."""
        if self.owner_id:
            return
        clash = await (
            get_model("CannedResponse")
            .filter(Q(company=self.company_id) & Q(shortcut=self.shortcut) & Q(owner=None) & Q(id__neq=self.id))
            .first()
        )
        if clash:
            raise ValidationError(
                t("A shared canned response for /{shortcut} already exists.", shortcut=self.shortcut)
            )

    # -------------------------------------------------------------------- lookup
    async def _visibility_q(cls, user):
        """The responses `user` may insert: their own plus everyone's shared ones, in this
        company. Extension point — helpdesk narrows this by team (see CannedResponseHelpdesk)."""
        env = env_ctx.get()
        return Q(company=env.company_id) & (Q(owner=user.id) | Q(owner=None))

    async def available_for(cls, term=None, limit=20):
        """The composer's type-ahead source: what the current user can insert, optionally
        filtered by a leading fragment of the shortcut, personal entries first."""
        env = env_ctx.get()
        user = await get_model("User").filter(id=env.user_id).first()
        if not user:
            return []
        query = await cls._visibility_q(user)
        if term:
            query &= Q(shortcut__startswith=cls._normalize_shortcut(term))
        matches = await cls.filter(query).order_by("shortcut ASC").all()
        # Personal beats shared on an identical shortcut, and personal sorts first overall so a
        # user's own wording is what they reach for.
        matches.sort(key=lambda r: (r.owner_id is None, r.shortcut))
        seen, unique = set(), []
        for response in matches:
            if response.shortcut in seen:
                continue
            seen.add(response.shortcut)
            unique.append(response)
        return unique[:limit]

    def _render_body(self, jinja_env, render_ctx):
        """This response's body with `{{ }}` placeholders resolved against a prepared context.
        Falls back to the raw body on any failure — a snippet with a bad placeholder should still
        insert as text rather than block an agent mid-reply."""
        if not jinja_env or "{{" not in (self.body or ""):
            return self.body
        try:
            return jinja_env.from_string(self.body).render(**render_ctx)
        except Exception:
            return self.body

    async def composer_options(cls, class_name=None, instance_id=None, term=None):
        """What the message composer's insert menu shows: the current user's available responses,
        each with the text that would actually be inserted.

        The render context is built ONCE for the whole menu — it prefetches every relation on the
        target record, so doing it per response would multiply that by the list length."""
        responses = await cls.available_for(term=term)
        if not responses:
            return []

        jinja_env = render_ctx = None
        if class_name and instance_id and any("{{" in (r.body or "") for r in responses):
            from .email_template import build_render_context

            try:
                jinja_env, render_ctx, _instance = await build_render_context(class_name, instance_id)
            except Exception:
                # An unrenderable record (deleted, or a model the caller got wrong) degrades to
                # raw bodies rather than an empty menu.
                jinja_env = render_ctx = None

        return [
            {"id": r.id, "shortcut": r.shortcut, "body": r._render_body(jinja_env, render_ctx)}
            for r in responses
        ]

    async def resolve(cls, shortcut):
        """The single response a shortcut maps to for the current user — personal over shared."""
        matches = await cls.available_for(term=shortcut)
        wanted = cls._normalize_shortcut(shortcut)
        for response in matches:
            if response.shortcut == wanted:
                return response
        return None
