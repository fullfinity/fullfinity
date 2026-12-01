# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
import datetime
import logging

logger = logging.getLogger(__name__)


async def _notify_activity_assignees(instances):
    """Best-effort realtime ping so the assignee's Activities badge updates the moment an
    activity is scheduled for (or reassigned to) them — mirrors how a collaboration mention pings
    the Messages badge. Never raises into the create/update path; a self-assignment is not
    notified (no point pinging yourself about your own to-do).

    Sent after COMMIT: the assignee's client re-reads its count the moment the ping lands,
    in a transaction that cannot see this one's uncommitted rows."""
    env = env_ctx.get()
    current_uid = env.user.id if env and env.user else None
    pings = []
    seen = set()
    for inst in instances:
        assignee_id = inst.assigned_to_id
        if assignee_id and assignee_id != current_uid and assignee_id not in seen:
            seen.add(assignee_id)
            pings.append((assignee_id, inst.id))
    if not pings:
        return

    async def _deliver():
        try:
            from fullfinity.engine.websocket import send_activity_update

            for assignee_id, activity_id in pings:
                await send_activity_update(assignee_id, {"type": "activity", "activity_id": activity_id})
        except Exception as e:  # notification must never break activity creation
            logger.warning(f"Activity assignee notification failed: {e}")

    env.after_commit(_deliver)


async def _refresh_record_activities(placements):
    """Best-effort: re-read the activities of these records wherever they are on screen.

    Distinct from `_notify_activity_assignees`, which pings ONE person's badge because they
    were given something to do. This tells every client holding the record that its
    activity list is out of date — silently, and regardless of who is looking. Scheduling, completing and cancelling
    all change that list, and none of them touch a field the form would otherwise refetch.

    Takes ``(model, record)`` pairs rather than activities, so a delete can pass the
    placement it read before the rows went away.

    Also refreshes each record's Next Activity date — the stored earliest deadline its
    lists filter and group by. That one is NOT best-effort: a wrong date would put the
    record in the wrong "Overdue"/"Today" bucket with nothing to say so, so it fails the
    write rather than leave the date behind."""
    from fullfinity.engine.collaboration_state import refresh_next_activity

    placements = {(m, r) for m, r in placements if m and r}
    await refresh_next_activity(placements)
    try:
        from fullfinity.engine.websocket import notify_record_related

        for model, record in placements:
            await notify_record_related(model, record, "activities")
    except Exception as e:  # a stale list is not worth failing the write over
        logger.warning(f"Activity list refresh failed: {e}")


def _assert_real_placement(model_name, record_id):
    """An activity is a to-do ABOUT a record, so it needs a record that exists.

    A row someone is still filling in has no id yet: the client hands its unsaved rows a
    temporary one, always zero or negative, and it looks like a real id to anything that
    only checks the field is set. One of those reaching here writes an activity onto a
    record that will never exist — the row is given its real id when it is saved, so the
    activity stays pointed at the temporary one forever, attached to nothing and visible
    nowhere. (Shipped: scheduling an activity on a new contact card before saving the
    company it was being added to.)

    The rule is the client's rule, stated once on this side too: a saved row has a
    POSITIVE integer id. Existence is deliberately not queried — the id's sign already
    separates "not saved yet" from "saved", and a per-create lookup would buy nothing
    against a record deleted a moment later."""
    if not model_name or record_id is None or record_id == "":
        raise ValidationError(t("An activity has to be scheduled on a record."))
    try:
        record_id = int(record_id)
    except (TypeError, ValueError):
        raise ValidationError(t("An activity has to be scheduled on a record."))
    if record_id <= 0:
        raise ValidationError(
            t("Save this record before scheduling an activity on it.")
        )


class ActivityType(Model):
    _verbose_name = "Activity Type"
    name = Char(description="Name", max_length=100, required=True, translate=True)
    # Retiring a type a company added (it is referenced by past activities, so it cannot be
    # deleted) — archived types leave the pickers; the history keeps its label.
    active = Boolean(default=True, description="Active")
    icon = Char(max_length=255, description="Icon")
    default_scheduled_date = Integer(description="Schedule After (Days)", default=1)
    # What finishing this kind of activity actually TAKES — the follow-through the drawer
    # offers as a button, so "Upload Document" says where to upload instead of leaving the
    # person holding a to-do with nowhere to do it.
    #
    # Every value is declared by the module that can perform it. Core can attach a file to
    # the record an activity sits on, so it declares that one and no other; scheduling a
    # meeting needs the Meetings app, which contributes "Meeting" via `_selection_add` and
    # implements it. Declared here regardless, "Meeting" was a promise nothing kept.
    action_type = Selection(
        choices=["None", "Upload Document"],
        default="None",
        # Stated, not derived: a value a module contributes ("Meeting") has to fit the
        # column that core's own choices sized.
        max_length=100,
        description="Action",
        hint="What the assignee has to do to complete it. Upload Document offers them a file "
        "picker that attaches the file to the record the activity is on.",
    )

    _protected_identifiers = {
        "activity_email",
        "activity_call",
        "activity_meeting",
        "activity_to_do",
        "activity_file_upload",
    }

    # The type everything falls back to when a shipped type code asks for is gone. It is
    # one of the protected identifiers, so it cannot be deleted.
    _fallback_identifier = "activity_to_do"

    async def resolve_shipped(cls, identifier):
        """The activity type a data file shipped under ``identifier``, for code that
        schedules one of its own.

        Looked up by identifier, never by name: the name is the company's to change
        ("Call" → "Phone Call"), and a lookup by name would quietly mint a second type the
        moment it did. A module's own shipped type is not protected from deletion, so a
        missing one resolves to the generic To Do rather than failing the caller — the
        activity still lands, just under the plainest kind.
        """
        found = await cls.filter(identifier=identifier).first()
        if found is None and identifier != cls._fallback_identifier:
            found = await cls.filter(identifier=cls._fallback_identifier).first()
        return found

    async def update(cls, records, **vals):
        # The standard types are what every module falls back to (`resolve_shipped`), so they
        # stay available: archiving one is refused just as deleting it is.
        if vals.get("active") is False:
            protected = [r for r in records if r.identifier in cls._protected_identifiers]
            if protected:
                raise UserError(
                    t(
                        "Cannot archive standard activity types: {names}",
                        names=summarize_list([r.name for r in protected]),
                    )
                )
        return await super().update(records, **vals)

    async def delete(cls, records):
        protected = [r for r in records if r.identifier in cls._protected_identifiers]
        if protected:
            raise UserError(
                t(
                    "Cannot delete standard activity types: {names}",
                    names=summarize_list([r.name for r in protected]),
                )
            )
        return await super().delete(records)


class Activity(Model):
    _verbose_name = "Activity"
    name = Char(description="Title", max_length=200, required=True)
    description = Text(description="Notes")
    deadline = Date(description="Due Date", required=True, default=lambda self: datetime.date.today())
    activity_type = ManyToOne(
        # RESTRICT: a type classifies activities; deleting it must not delete them.
        "ActivityType", related_name="activities", on_delete="RESTRICT", required=True, description="Type"
    )
    model = Char(max_length=255)
    record = Integer(nullable=True)
    assigned_to = ManyToOne(
        "User",
        related_name="activities",
        description="Assignee",
        on_delete="CASCADE",
        required=True,
        filter="Q(groups__identifier='core_internal')",
        # Whoever schedules it, unless they hand it to someone: the person filling the form
        # is by far the usual assignee. A RECORD, not an id, so the new-activity form can
        # draw the picker with a name.
        default=lambda self: get_current_user(self),
    )
    done = Boolean(default=False, description="Completed")
    done_date = Datetime(description="Completed On")

    async def create(cls, records):
        for vals in records:
            _assert_real_placement(vals.get("model"), vals.get("record"))
        result = await super().create(records)
        await _notify_activity_assignees(result)
        await _refresh_record_activities([(a.model, a.record) for a in result])
        return result

    async def update(cls, records, **vals):
        # Re-placing an activity has to land somewhere real too, and either half can move
        # on its own — so each record is checked against what it WOULD hold, not against
        # the half that happens to be in `vals`.
        if "model" in vals or "record" in vals:
            for activity in records:
                _assert_real_placement(
                    vals.get("model", activity.model), vals.get("record", activity.record)
                )
        # Where they sat before: a re-placed activity leaves a record whose next date moves.
        placements_before = [(a.model, a.record) for a in records]
        result = await super().update(records, **vals)
        # Reassignment: ping the new assignee. Re-read so assigned_to_id is the new value.
        if "assigned_to" in vals:
            ids = [r.id for r in records]
            fresh = await cls.filter(id__in=ids).all()
            await _notify_activity_assignees(fresh)
        await _refresh_record_activities(
            placements_before + [(a.model, a.record) for a in records]
        )
        return result

    async def delete(cls, records):
        # Read where they sat BEFORE they are gone — afterwards there is nothing left to
        # say which record's list to refresh. Covers action_cancel, which deletes.
        placements = [(a.model, a.record) for a in records]
        result = await super().delete(records)
        await _refresh_record_activities(placements)
        return result

    @Model.client_callable
    async def action_done(self):
        """Mark activity as done"""
        from datetime import datetime, timezone

        self.done = True
        self.done_date = datetime.now(timezone.utc)
        await self.save()
        await _refresh_record_activities([(self.model, self.record)])

    @Model.client_callable
    async def action_cancel(self):
        """Cancel activity by deleting it"""
        # Delete directly via filter to avoid lazy field issues
        await get_model("Activity").filter(id=self.id).delete()

    @Model.client_callable
    async def action_type_action(self):
        """Run the follow-through named by this activity's TYPE, and return an action to open.

        The extension point for `ActivityType.action_type`: a module that contributes a value
        implements it by overriding this method for its own value and delegating the rest.
        Core implements none of them here — its own "Upload Document" is a file picker, which
        only the client can put on screen, so it never reaches the server as a method call.
        """
        await self.fetch_related("activity_type")
        action = self.activity_type.action_type if self.activity_type else None
        raise UserError(
            t(
                "There is nothing to run for the “{action}” action. The app that provides it "
                "may not be installed.",
                action=action or t("None"),
            )
        )
