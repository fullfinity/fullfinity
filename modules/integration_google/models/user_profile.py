# SPDX-License-Identifier: Apache-2.0
"""Google Calendar on the signed-in person's own profile.

A calendar token authorizes one person, so connecting it is a personal action, not an admin
one — but until My Profile existed there was nowhere for a non-admin to do it, which is why
this lived as a button on the shared calendar toolbar. It belongs here.
"""

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class GoogleUserProfile(Model):
    _verbose_name = "Google User Profile"
    __inherit__ = "UserProfile"

    google_calendar_available = Boolean(
        calculate="calc_google_calendar_available",
        store=False,
        description="Google Calendar Available",
    )

    google_calendar_connected = Boolean(
        calculate="calc_google_calendar_connected",
        store=False,
        description="Google Calendar Connected",
    )
    google_calendar_id = Char(
        max_length=255,
        description="Google Calendar",
        hint="Which calendar to sync — a calendar ID, or 'primary' for your default one.",
    )

    @Model.calculate()
    async def calc_google_calendar_connected(self):
        # A refresh token is what makes the connection durable — an access token alone expires
        # within the hour, so it would report "connected" for a link that no longer works.
        # The user is the ACTING user, not the record's — read once, not once per row.
        user = await get_model("User").filter(id=env_ctx.get().user_id).first()
        connected = bool(user and user.google_refresh_token)
        for record in self:
            record.google_calendar_connected = connected

    @Model.calculate()
    async def calc_google_calendar_available(self):
        """Whether this deployment has the provider's app registered at all.

        Without it there is nothing to authorize against, so offering the section would invite
        a user to connect something that cannot work. Probed under elevate(): whether a
        provider is configured is system plumbing, not something an ordinary user may read off
        the Integration record.
        """
        with elevate():
            integ = await get_model("Integration").filter(identifier="integration_google").first()
        available = bool(integ and integ.google_client_id and integ.google_client_secret)
        for record in self:
            record.google_calendar_available = available

    async def action_connect_google_calendar(self):
        """Start the consent flow for this user's own calendar."""
        Meeting = get_model("Meeting")
        return await Meeting.sync_google_calendar(auth_redirect=True)

    async def action_disconnect_google_calendar(self):
        """Forget this user's calendar tokens.

        There was no way out before: once connected, the only route to disconnecting was
        editing the database — a problem for anyone who linked the wrong account, and for an
        employer whose employee has left.
        """
        env = env_ctx.get()
        user = await get_model("User").filter(id=env.user_id).first()
        if not user:
            raise UserError(t("No user record found for the current session."))

        with elevate():
            await user.update(
                google_access_token=None,
                google_refresh_token=None,
                google_token_expiry=None,
                # The cursor belongs to the account being disconnected.
                google_calendar_sync_token=None,
            )

        return {
            "type": "notify",
            "title": t("Google Calendar disconnected"),
            "message": t("Your calendar will no longer sync. Reconnect any time."),
            "color": "orange",
        }

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context)
        user = await get_model("User").filter(id=env_ctx.get().user_id).first()
        if user:
            defaults["google_calendar_id"] = user.google_calendar_id
        return defaults

    @Model.client_callable
    async def action_save(self):
        result = await super().action_save()
        # Written separately from the base fields because it belongs to this module — the base
        # `_EDITABLE` list is deliberately closed, so a provider persists its own additions.
        user = await get_model("User").filter(id=env_ctx.get().user_id).first()
        if user:
            with elevate():
                await user.update(google_calendar_id=self.google_calendar_id or "primary")
        return result
