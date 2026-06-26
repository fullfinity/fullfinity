from fastapi import Request
from fastapi.responses import RedirectResponse
import requests
from fullfinity.engine.base import *
from urllib.parse import urlparse, parse_qs, unquote


class GoogleCalendarController(Controller):
    _name = "google_calendar"

    @route("/google_auth", methods=["GET"], auth="internal")
    async def google_auth(self, request: Request):
        """
        Handles the redirect from Google after authentication.
        Exchanges the authorization code for tokens.
        """
        integration = await get_model("Integration").filter(identifier="integration_google_calendar").first()
        if not integration:
            raise UserError("Couldn't find Integration with identifier integration_google_calendar")
        client_id = integration.google_client_id
        client_secret = integration.google_client_secret
        redirect_url = await get_param("base_url")
        code = request.query_params.get("code")
        if not code:
            raise UserError("Authorization code not found")

        state = request.query_params.get("state")

        decoded_state = unquote(state)

        # Parse the URL to extract query parameters
        parsed_url = urlparse(decoded_state)
        fragment_params = parse_qs(parsed_url.fragment)

        # Extract user_id from the query parameters
        user_id = fragment_params.get("user_id", [None])[0]

        user = await get_model("User").filter(id=user_id).first()
        if not user:
            raise UserError(f"Couldn't find user with id {user_id}")

        integration = await get_model("Integration").filter(identifier="integration_google_calendar").first()
        if not integration:
            raise UserError("Couldn't find Integration with identifier integration_google_calendar")

        # Exchange the authorization code for tokens
        token_url = "https://oauth2.googleapis.com/token"
        payload = {
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": f"{redirect_url}/google_auth",
        }
        headers = {"Content-Type": "application/x-www-form-urlencoded"}

        response = requests.post(token_url, data=payload, headers=headers)

        if response.status_code == 200:
            tokens = response.json()
            access_token = tokens.get("access_token")
            refresh_token = tokens.get("refresh_token")
            user.google_access_token = access_token
            user.google_refresh_token = refresh_token
            await user.save()
            return RedirectResponse(url=state)
        else:
            raise UserError("Token exchange failed: {response.text}")
