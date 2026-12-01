# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class NotificationPreference(Model):
    """One person's override for ONE record: "notify me about this order by email / in app /
    never".

    Their everywhere-default is not a row here — it is `User.notify_by`, a single field on
    the person. That was once a row with a blank model and document (plus a third,
    per-model tier nothing ever set), so "what does this user want by default?" meant a
    lookup for the one row whose keys happened to be empty, repeated per recipient per
    message. The default is a fact about the person; the override is a fact about a
    (person, record) pair — each lives where it belongs, and resolving a whole audience is
    two queries however many people follow the record (`for_contacts`).

    A row exists only while it DIFFERS from the person's default (`set_for_record` deletes
    it when the choice matches), so changing the default later moves every record that was
    simply following it, and leaves the deliberate exceptions alone.
    """

    _verbose_name = "Notification Preference"
    _order_by = ["created_date DESC"]

    user = ManyToOne(
        "User",
        related_name="notification_preferences",
        description="User",
        required=True,
        on_delete="CASCADE",
        searchable=True,
    )
    # Both keys are always set (enforced in `create`). The columns stay nullable only
    # because tightening them would fail an upgrade on a database still holding the retired
    # blank-keyed default rows before ledger entry 45 moves them onto the user.
    model = Char(max_length=255, description="Model", index=True)
    document = Integer(nullable=True, description="Record", index=True)

    preference = Selection(
        choices=["Email", "In App", "Never"],
        default="Email",
        max_length=20,
        description="Notify Me",
        required=True,
    )

    async def get_display_name(self):
        for record in self:
            await record.fetch_related("user")
            user_name = record.user.name if record.user else ""
            scope = f"{record.model} #{record.document}" if record.model else ""
            record.display_name = " - ".join(p for p in (user_name, scope) if p) or str(record.id)

    async def create(cls, records):
        for record in records:
            if not record.get("model") or not record.get("document"):
                raise ValidationError(t("A notification preference applies to one record."))
        return await super().create(records)

    async def for_contacts(cls, contacts, model=None, document=None):
        """How each contact wants to hear about this record: `{contact_id: (user_id, pref)}`.

        `user_id` is None for a contact with no login (a customer, a vendor) — they have no
        preferences to consult and are always reached by email. Everyone else gets their
        override for this record if they set one, else their own default. Two queries for the
        whole audience: one for the users behind the contacts, one for their overrides.
        """
        contact_ids = [c.id for c in contacts]
        if not contact_ids:
            return {}
        users = await (
            get_model("User")
            .filter(contact__in=contact_ids)
            .with_fields("id", "contact", "notify_by")
            .all()
        )
        user_by_contact = {}
        for u in users:
            user_by_contact.setdefault(u.contact_id, u)

        overrides = {}
        if model and document and user_by_contact:
            # Elevated: this answers "who gets told", which the AUTHOR's session asks about
            # every recipient — and the record rule rightly hides other people's rows from it.
            with elevate():
                rows = await cls.filter(
                    user__in=[u.id for u in user_by_contact.values()],
                    model=model,
                    document=int(document),
                ).all()
            overrides = {r.user_id: r.preference for r in rows}

        result = {}
        for contact_id in contact_ids:
            user = user_by_contact.get(contact_id)
            if user is None:
                result[contact_id] = (None, "Email")
            else:
                result[contact_id] = (user.id, overrides.get(user.id, user.notify_by))
        return result

    async def _current_user_and_override(cls, model, document):
        """The signed-in user and their override row for a record they can read."""
        if not model or not document:
            raise ValidationError(t("A notification preference applies to one record."))
        # Reading the record under the caller's own rights is the check that they may have
        # an opinion about it at all — no preference rows for records they cannot open.
        record = await get_model(model).filter(id=int(document)).skip_calculated_fields().first()
        if not record:
            raise MissingError(t("This record no longer exists or you cannot access it."))
        env = env_ctx.get()
        user = await get_model("User").filter(id=env.user_id).with_fields("id", "notify_by").first()
        if not user:
            raise UserError(t("No user record found for the current session."))
        row = await cls.filter(user=user.id, model=model, document=int(document)).first()
        return user, row

    async def for_record(cls, model, document):
        """The signed-in user's setting for one record, for the discussion panel:
        `{preference, default, overridden}`."""
        user, row = await cls._current_user_and_override(model, document)
        return {
            "preference": row.preference if row else user.notify_by,
            "default": user.notify_by,
            "overridden": row is not None,
        }

    async def set_for_record(cls, model, document, preference):
        """Set the signed-in user's setting for one record. Choosing their own default
        removes the override, so the record follows the default again."""
        choices = cls._fields["preference"].choices
        if preference not in choices:
            raise ValidationError(
                t("Choose one of: {choices}.", choices=", ".join(t(c) for c in choices))
            )
        user, row = await cls._current_user_and_override(model, document)
        if preference == user.notify_by:
            if row:
                await row.delete()
        elif row:
            await row.update(preference=preference)
        else:
            await cls.create(user=user.id, model=model, document=int(document), preference=preference)
        return await cls.for_record(model, document)
