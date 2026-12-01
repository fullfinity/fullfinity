# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
import secrets


class ConfigurationHrAttendance(Model):
    """Extends Configuration with the attendance-terminal settings.

    The terminal is a public, token-scoped page (no login) mounted on a shared wall
    tablet — employees identify themselves (PIN / badge / name) and punch in/out.
    Every setting is `company_scoped`: each company runs its own terminal, with its own
    link token, identification mode, and roster (the terminal only serves that company's
    employees). The setup form operates on the active company, so enabling the terminal
    enables it for whichever company you're currently in. The Setup panels gate on the
    enable toggle with `visible:` (record-level) rather than `visible_setting` (which only
    reads global params) precisely because the toggle is now per-company.
    """

    __inherit__ = "Configuration"

    # --- Punctuality ---
    hr_attendance_grace_minutes = Integer(
        default=5,
        company_scoped=True, groups=["hr_manager"],
        description="Punctuality Grace (minutes)",
        hint=(
            "Leeway before a check-in is flagged Late or a check-out an Early Leave, "
            "measured against the employee's expected start/end for the day — their work "
            "schedule, or their rostered shift when Employee Scheduling is installed."
        ),
    )

    # --- Feature toggle ---
    hr_attendance_terminal_enabled = Boolean(
        default=False,
        company_scoped=True, groups=["hr_manager"],
        description="Attendance Terminal",
        hint=(
            "Enable a self-service terminal where this company's employees clock in and out. "
            "It runs as a public page on a shared device (a wall tablet); no login is needed — "
            "the link token is the device's key."
        ),
    )

    # --- Terminal settings (domain panel, shown only when enabled) ---
    hr_attendance_terminal_mode = Selection(
        choices=["PIN", "Badge / RFID", "Name Only"],
        default="PIN",
        company_scoped=True, groups=["hr_manager"],
        description="Identification",
        hint=(
            "How an employee identifies themselves at the terminal. PIN = type a personal "
            "code; Badge / RFID = scan a badge (the reader types the badge id + Enter); "
            "Name Only = tap your name from the list (no secret — lowest security)."
        ),
    )
    hr_attendance_terminal_require_photo = Boolean(
        default=True,
        company_scoped=True, groups=["hr_manager"],
        description="Require Photo at Terminal",
        hint=(
            "Capture a webcam photo on every terminal punch and attach it to the attendance "
            "record — the standard deterrent against buddy punching. When on and the camera "
            "is unavailable or blocked, the punch is refused rather than recorded without a "
            "photo. Turn off for camera-less terminals."
        ),
    )
    hr_attendance_terminal_token = Char(
        max_length=64,
        company_scoped=True, groups=["hr_manager"],
        description="Terminal Access Token",
        hint="Secret in this company's terminal link. Minted automatically when the terminal is "
        "enabled. The pairing screen (Setup → Pair Terminal Device) turns it into a scannable link.",
    )
    async def action_save(self):
        # Mint this company's link token the first time its terminal is turned on; it persists
        # across saves and is written to CompanyConfig by the base action_save alongside the toggle.
        # Scanning the link on a tablet pairs it (gives it the credential cookie); the link itself
        # can't punch. A lost tablet is handled by revoking its device, not by any pairing setting.
        # Assigned through persist_setting, NOT a plain attribute write: action_save only
        # persists settings the caller submitted, and a token minted here never was — so a
        # bare assignment minted a fresh token on every save and stored none of them, leaving
        # the pairing link pointing at a token no company owned.
        if self.hr_attendance_terminal_enabled and not self.hr_attendance_terminal_token:
            self.persist_setting("hr_attendance_terminal_token", secrets.token_urlsafe(24))
        return await super().action_save()
