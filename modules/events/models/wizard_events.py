# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EventCheckinWizard(Model):
    """A kiosk scan box — enter/scan a badge token to check an attendee in.

    Transient: it holds no data of its own. Each scan resolves the registration by
    its ``public_token``, checks it in, and re-opens the box (carrying the last
    result) so an operator can scan continuously.
    """

    _transient = True
    _verbose_name = "Check In"

    event = ManyToOne("Event", related_name="checkin_wizards", on_delete="CASCADE", description="Event")
    barcode = Char(max_length=64, description="Scan / Enter Badge")
    last_result = Char(max_length=255, store=False, description="Last Scan")

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context or {})
        context = context or {}
        if context.get("default_event"):
            defaults["event"] = context["default_event"]
        if context.get("default_last_result"):
            defaults["last_result"] = context["default_last_result"]
        return defaults

    async def action_scan(self):
        token = (self.barcode or "").strip()
        if not token:
            raise UserError("Scan or enter a badge token.")
        Registration = get_model("Registration")
        query = Registration.filter(public_token=token)
        if self.event:
            query = query.filter(event=self.event.id)
        registration = await query.first()
        if registration is None:
            result = f"✗ Unknown badge: {token}"
        elif registration.state == "Cancelled":
            result = f"✗ {registration.attendee_name}: registration cancelled"
        elif registration.state == "Attended":
            result = f"• {registration.attendee_name}: already checked in"
        else:
            await registration.action_check_in()
            result = f"✓ {registration.attendee_name}: checked in"

        event_id = self.event.id if self.event else None
        # Re-open the box (carrying the result) so the operator scans continuously.
        return {
            "type": "wizard",
            "model": "EventCheckinWizard",
            "title": "Check In",
            "ctx": {"default_event": event_id, "default_last_result": result},
        }


class EventRegisterWizard(Model):
    """Register several contacts for an event at once (back-office registration)."""

    _transient = True
    _verbose_name = "Register Attendees"

    event = ManyToOne("Event", related_name="register_wizards", on_delete="CASCADE", required=True, description="Event")
    ticket = ManyToOne("EventTicket", related_name="register_wizards", on_delete="CASCADE", description="Ticket", filter="Q(event=event)")
    attendees = ManyToMany("Contact", through="EventRegisterWizardAttendee", related_name="register_wizards", description="Attendees", clone=False)

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context or {})
        context = context or {}
        if context.get("default_event") or context.get("active_id"):
            defaults["event"] = context.get("default_event") or context.get("active_id")
        return defaults

    async def action_register(self):
        await self.fetch_related("event", "ticket", "attendees")
        event = self.event
        if not event:
            raise UserError("Select an event.")
        contacts = self.attendees or []
        if not contacts:
            raise UserError("Select at least one attendee.")
        Registration = get_model("Registration")
        ticket_id = self.ticket.id if self.ticket else None
        created = 0
        for contact in contacts:
            await Registration.create([{
                "event": event.id,
                "ticket": ticket_id,
                "attendee": contact.id,
                "state": "Confirmed" if event.auto_confirm else "Draft",
                "source": "Backend",
            }])
            created += 1
        return await get_action(
            identifier="registrations_action",
            global_filter=f"Q(event={event.id})",
            ctx={"default_event": event.id},
        )
