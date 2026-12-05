# SPDX-License-Identifier: Apache-2.0
"""The assistant endpoint is held to the seat rule a login is held to.

A seat prices a person using the product, and it is enforced where a session is minted. Service
accounts are left out of the count because they cannot hold a session. An assistant connection
breaks both premises: it IS a person using the product, and it arrives with a credential no
login ever checked. Before this gate, one service-account key could be shared by a whole office
through an assistant, and a person beyond the licensed cap could be handed a key and work on
without a seat.

These drive the real authenticator with real keys, so the assertion is on what a request to
`/mcp` is answered — not on a helper that a caller might forget to call.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k assistant_seats
"""

from fastapi import HTTPException
from starlette.requests import Request

from fullfinity.engine import middleware
from fullfinity.engine.api.auth import is_assistant_path
from fullfinity.engine.base import get_model
from fullfinity.engine.licensing.seats import billable_user_q
from fullfinity.engine.models import elevate
from fullfinity.engine.testing import TestCase
import fullfinity.engine.licensing.check as check


def _request(path: str, key: str) -> Request:
    return Request({
        "type": "http", "method": "POST", "path": path, "query_string": b"",
        "headers": [(b"authorization", f"Bearer {key}".encode())],
    })


class _cap:
    """Patch the engine's SIGNED seat cap for a block — what the licence token carries."""

    def __init__(self, cap):
        self.cap = cap

    def __enter__(self):
        self._oc, self._og = check.get_max_users, check.get_seat_grace_until

        async def _max(env=None):
            return self.cap

        async def _grace(env=None):
            return 0

        check.get_max_users, check.get_seat_grace_until = _max, _grace
        return self

    def __exit__(self, *exc):
        check.get_max_users, check.get_seat_grace_until = self._oc, self._og


async def _key_for(user) -> str:
    _record, raw = await get_model("UserApiKey").issue(user.id, f"{user.name} key")
    return raw


async def _staff(name):
    User, Group = get_model("User"), get_model("Group")
    internal = await Group.filter(identifier="core_internal").first()
    return (await User.create(
        name=name, email=f"{name.lower().replace(' ', '.')}@seats.example",
        hashed_password="x", groups=[["link", [internal.id]]],
    ))[0]


async def _service_account(name):
    User, Group = get_model("User"), get_model("Group")
    internal = await Group.filter(identifier="core_internal").first()
    with elevate():
        return (await User.create(
            name=name, email=f"{name.lower().replace(' ', '-')}@service.invalid",
            service_account=True, state="Activated", groups=[["link", [internal.id]]],
        ))[0]


class TestAssistantSeats(TestCase):
    async def _answer(self, path, key, required=False):
        """`(user_id, None)` when the call authenticates, `(None, detail)` when it is refused.

        `required=False` is what the endpoint's own `public` dependency passes — the refusal must
        hold there too, not only on routes that demand a login."""
        try:
            _user, user_id, _token = await middleware._authenticate_user(
                _request(path, key), required=required
            )
        except HTTPException as exc:
            self.assertEqual(exc.status_code, 403)
            return None, exc.detail
        return user_id, None

    async def test_a_service_account_key_cannot_connect_an_assistant(self):
        account = await _service_account("Shared Office Key")
        key = await _key_for(account)
        with _cap(0):  # even uncapped: an assistant connects as a person, never as a key
            user_id, detail = await self._answer("/mcp", key)
        self.assertIsNone(
            user_id,
            "a service-account key authenticated on the assistant endpoint — one key handed to "
            "a whole office would be any number of people on no seat",
        )
        self.assertEqual(detail, "SERVICE_ACCOUNT_NO_ASSISTANT")

    async def test_the_same_key_still_works_for_the_data_api(self):
        account = await _service_account("Integration Key")
        key = await _key_for(account)
        with _cap(1):
            user_id, detail = await self._answer("/api/query/Contact", key, required=True)
        self.assertEqual(user_id, account.id, f"the data API refused an integration's key: {detail}")

    async def test_a_person_beyond_the_cap_is_refused_on_the_assistant_endpoint(self):
        """A person over the cap cannot log in; a key must not be the way round that."""
        base = await get_model("User").filter(billable_user_q()).count()
        seated = await _staff("Seated Person")
        over = await _staff("Unseated Person")
        seated_key, over_key = await _key_for(seated), await _key_for(over)

        with _cap(base + 1):
            seated_id, seated_detail = await self._answer("/mcp", seated_key)
            over_id, over_detail = await self._answer("/mcp", over_key)

        self.assertEqual(seated_id, seated.id, f"a seated person was refused: {seated_detail}")
        self.assertIsNone(over_id, "a person beyond the licensed seats reached the assistant endpoint")
        self.assertEqual(over_detail, "SEAT_LIMIT_EXCEEDED")

    async def test_an_uncapped_install_lets_a_person_connect(self):
        person = await _staff("Free Install Person")
        key = await _key_for(person)
        with _cap(0):
            user_id, detail = await self._answer("/mcp", key)
        self.assertEqual(user_id, person.id, f"an uncapped install refused a person: {detail}")

    async def test_the_endpoint_is_matched_exactly(self):
        self.assertTrue(is_assistant_path("/mcp"))
        self.assertTrue(is_assistant_path("/mcp/"))
        self.assertFalse(is_assistant_path("/mcp-tools"))
        self.assertFalse(is_assistant_path("/api/mcp"))
        self.assertFalse(is_assistant_path(""))
