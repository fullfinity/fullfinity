# SPDX-License-Identifier: Apache-2.0
"""Outlook Calendar on the signed-in person's own Preferences screen.

Mirrors the Google half: a calendar token authorizes one person, so connecting it is a
personal action rather than an admin one.
"""

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class MicrosoftUserProfile(Model):
    _verbose_name = "Microsoft User Profile"
    __inherit__ = "UserProfile"

    microsoft_calendar_available = Boolean(
        calculate="calc_microsoft_calendar_available",
        store=False,
        description="Outlook Calendar Available",
    )

    microsoft_calendar_connected = Boolean(
        calculate="calc_microsoft_calendar_connected",
        store=False,
        description="Outlook Calendar Connected",
    )

    @Model.calculate()
    async def calc_microsoft_calendar_connected(self):
        # The refresh token is what survives the hour — an access token alone would report a
        # connection that has already lapsed. The user is the ACTING user, not the record's —
        # read once, not once per row.
        user = await get_model("User").filter(id=env_ctx.get().user_id).first()
        connected = bool(user and user.microsoft_refresh_token)
        for record in self:
            record.microsoft_calendar_connected = connected

    @Model.calculate()
    async def calc_microsoft_calendar_available(self):
        """Whether this deployment has the provider's app registered at all.

        Without it there is nothing to authorize against, so offering the section would invite
        a user to connect something that cannot work. Probed under elevate(): whether a
        provider is configured is system plumbing, not something an ordinary user may read off
        the Integration record.
        """
        with elevate():
            integ = await get_model("Integration").filter(identifier="integration_microsoft365").first()
        available = bool(integ and integ.microsoft_client_id and integ.microsoft_client_secret)
        for record in self:
            record.microsoft_calendar_available = available

    async def action_connect_microsoft_calendar(self):
        """Start the consent flow for this user's own Outlook calendar."""
        Meeting = get_model("Meeting")
        return await Meeting.sync_microsoft_calendar(auth_redirect=True)

    async def action_disconnect_microsoft_calendar(self):
        """Forget this user's Outlook tokens.

        The delta link goes too: it is a cursor into the *previous* account's change feed, so
        leaving it would make a later reconnect resume against a stream that no longer belongs
        to the connected mailbox.
        """
        env = env_ctx.get()
        user = await get_model("User").filter(id=env.user_id).first()
        if not user:
            raise UserError(t("No user record found for the current session."))

        with elevate():
            await user.update(
                microsoft_access_token=None,
                microsoft_refresh_token=None,
                microsoft_calendar_token_expiry=None,
                microsoft_calendar_delta_link=None,
            )

        return {
            "type": "notify",
            "title": t("Outlook Calendar disconnected"),
            "message": t("Your calendar will no longer sync. Reconnect any time."),
            "color": "orange",
        }
