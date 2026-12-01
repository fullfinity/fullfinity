# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationAppointments(Model):
    __inherit__ = "Configuration"

    appointments_allow_public_booking = Boolean(
        default=True,
        description="Allow Public Booking",
        hint="Let anyone book through the public /book page. Turn off to keep booking staff-only.",
    )
    appointments_reminder_minutes = Integer(
        default=60,
        description="Reminder Before (minutes)",
        hint="Add a calendar reminder this many minutes before each appointment. 0 = no reminder.",
    )
