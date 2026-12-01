# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class AttendanceTerminalPairing(Model):
    """A throwaway screen for pairing a device with the attendance terminal: a QR to scan
    and the same link to copy. Transient (in-memory) — it holds no data, it just renders the
    current terminal link, freshly built from the configured base URL + the minted token.

    Opened from Setup → Pair Terminal Device (a settingsLink), so a long URL never has to be
    crammed into a settings row. The QR is an SVG data URI shown by the Image widget; the link
    is a read-only TextInput (a boxed field scrolls a long URL instead of overflowing)."""

    _transient = True
    _verbose_name = "Pair Attendance Terminal"

    company_name = Char(
        max_length=255,
        store=False,
        description="Company",
        hint="The terminal you are pairing belongs to this (the active) company.",
    )
    qr_image = Char(
        max_length=100000,
        store=False,
        description="QR Code",
    )
    terminal_link = Char(
        max_length=512,
        store=False,
        description="Terminal Link",
        hint="Open this on the tablet once to pair it. The link only pairs a device — it can't "
        "clock anyone in by itself; a paired tablet holds its own credential. Remove a lost "
        "tablet under Paired Devices.",
    )
    status_note = Char(
        max_length=512,
        store=False,
        description="Note",
    )

    def _settings_company_id(cls):
        """The company this pairing screen is FOR — the user's DEFAULT company
        (`env.default_company_id`). This is the same deterministic anchor the base
        `Configuration` model uses to read AND write every company_scoped setting (it resolves
        via `Configuration._config_company_id()`), so the pairing shows the terminal for exactly
        the company the token was saved under. Not `active_company_ids[0]` — that's a view-only
        multi-select whose first element is arbitrary. The company name is surfaced on the form
        so which company it resolved to is always visible."""
        return env_ctx.get().company_id

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context)
        company_id = cls._settings_company_id()
        company = await get_model("Company").filter(id=company_id).first() if company_id else None
        defaults["company_name"] = company.name if company else ""
        qr, link, note = await cls._pairing_values()
        defaults["qr_image"] = qr
        defaults["terminal_link"] = link
        defaults["status_note"] = note
        return defaults

    async def _pairing_values(cls):
        """Return (qr_data_uri, url, note) for the settings company's terminal. qr/url are None
        when the link can't be built (terminal off for this company, or no base URL to make it
        scannable) — then note explains why."""
        company_id = cls._settings_company_id()
        Configuration = get_model("Configuration")
        enabled = await Configuration.get_config("hr_attendance_terminal_enabled", company_id)
        token = await Configuration.get_config("hr_attendance_terminal_token", company_id)
        mode = await Configuration.get_config("hr_attendance_terminal_mode", company_id) or "PIN"
        if not enabled or not token:
            return None, None, t("The attendance terminal is turned off for this company. Enable it, then reopen this screen.")

        base = (await get_app_config("base_url", company_id) or "").rstrip("/")
        if not base:
            return (
                None,
                None,
                t("Set the Base URL in General settings first — the terminal link needs a full web address to be scannable."),
            )

        url = f"{base}/hr_attendance/terminal?token={token}&db={env_ctx.get().db_name}"

        import segno

        qr = segno.make(url, error="m").svg_data_uri(scale=7, dark="#111111", light="#ffffff", border=2)
        note = t(
            "Scan the code on the terminal device, or open the link on it. Identification "
            "mode: {mode}. Anyone with the link can pair a device — treat it like a password.",
            mode=t(mode),
        )
        return qr, url, note
