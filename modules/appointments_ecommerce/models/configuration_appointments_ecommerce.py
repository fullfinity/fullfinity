# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationAppointmentsEcommerce(Model):
    __inherit__ = "Configuration"

    appointments_hold_minutes = Integer(
        default=30,
        description="Payment Hold (minutes)",
        hint="Release a slot held for an unpaid booking after this many minutes without payment.",
    )
