# SPDX-License-Identifier: Apache-2.0
"""Zoom on the signed-in person's own profile: a Zoom connection authorizes their own
account, so connecting and disconnecting it is a personal action, not an admin one."""

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx

from ._zoom import active_zoom_integration, revoke_zoom_token, start_zoom_connect


class ZoomUserProfile(Model):
    _verbose_name = "Zoom User Profile"
    __inherit__ = "UserProfile"

    zoom_available = Boolean(calculate="calc_zoom_available", store=False, description="Zoom Available")
    zoom_connected = Boolean(calculate="calc_zoom_connected", store=False, description="Zoom Connected")

    @Model.calculate()
    async def calc_zoom_available(self):
        """Whether this deployment has a Zoom app registered at all — without one there is
        nothing to connect, so the section is not offered."""
        available = bool(await active_zoom_integration())
        for record in self:
            record.zoom_available = available

    @Model.calculate()
    async def calc_zoom_connected(self):
        # A refresh token is what makes the connection last; an access token alone expires
        # within the hour. The user is the ACTING user — read once, not once per row.
        user = await get_model("User").filter(id=env_ctx.get().user_id).first()
        connected = bool(user and user.zoom_refresh_token)
        for record in self:
            record.zoom_connected = connected

    async def action_connect_zoom(self):
        """Start the consent flow for this user's own Zoom account."""
        integration = await active_zoom_integration()
        if not integration:
            raise UserError(t("Zoom is not set up. Add the Zoom Client ID and Client Secret under Integrations first."))
        from fullfinity.engine.environment import is_live

        if not await is_live():
            raise UserError(t("This database is a copy, so it does not connect to real Zoom accounts."))
        return {"type": "url", "url": await start_zoom_connect(integration, get_request_ctx("current_url"))}

    async def action_disconnect_zoom(self):
        """Forget this user's Zoom connection, and ask Zoom to revoke it."""
        user = await get_model("User").filter(id=env_ctx.get().user_id).first()
        if not user:
            raise UserError(t("No user record found for the current session."))
        integration = await active_zoom_integration()
        if integration and user.zoom_access_token:
            await revoke_zoom_token(integration, user.zoom_access_token)
        with elevate():
            await user.update(zoom_access_token=None, zoom_refresh_token=None,
                              zoom_token_expiry=None, zoom_user_id=None)
        return {
            "type": "notify",
            "title": t("Zoom disconnected"),
            "message": t("New video calls you organize will no longer get Zoom links. Reconnect any time."),
            "color": "orange",
        }
