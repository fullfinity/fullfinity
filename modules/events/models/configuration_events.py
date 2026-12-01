# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.modules.core.timezones import TIMEZONE_CHOICES


class ConfigurationEvents(Model):
    """Events defaults, added to the base Configuration form.

    Scalar toggles are stored globally in ``Params``; the relational badge report
    default is ``company_scoped`` (per-company in ``CompanyConfig``).
    """

    __inherit__ = "Configuration"

    events_auto_confirm = Boolean(
        default=True, description="Auto-confirm Free Registrations",
        hint="Confirm free registrations immediately instead of leaving them in Draft.",
    )
    events_seats_limited = Boolean(
        default=False, description="Limit Seats by Default",
        hint="New events start with a seat cap enabled.",
    )
    events_allow_public_registration = Boolean(
        default=True, description="Allow Public Registration",
        hint="Let anonymous visitors register from the public event page.",
    )
    events_send_join_url = Boolean(
        default=True, description="Email Join Links",
        hint="Email the join link to confirmed attendees of online / hybrid events.",
    )
    events_send_confirmation = Boolean(
        default=True, description="Email Registration Confirmations",
        hint="Email attendees when their registration is confirmed — with the event's details, "
        "their badge and a calendar file — and tell them if the event is cancelled.",
    )
    events_default_timezone = Selection(
        choices=TIMEZONE_CHOICES, description="Default Timezone",
        hint="Prefilled on a new event when its type sets none. Leave blank to use the "
        "organiser's own timezone.",
    )

    events_badge_report = ManyToOne(
        "ReportAction", company_scoped=True, groups=["events_manager_group"], on_delete="SET NULL",
        related_name="default_for_config_events",
        description="Badge Template",
        # Blank RESOLVES to the badge this module ships in templates/, by its stable
        # identifier — so a fresh install prints a real badge without anyone opening
        # Settings, and clearing the picker goes back to it rather than to nothing.
        default=lambda self: self._resolve_shipped_report("event_badge_report"),
        # A badge is printed per attendee, so it renders against their registration.
        filter="Q(model__model='Registration')",
    )
