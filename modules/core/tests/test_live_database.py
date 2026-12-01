# SPDX-License-Identifier: Apache-2.0
"""Live or copy: a copy of a database reaches nothing outside until someone says it is the live one.

A database records the Postgres identity it was declared live under. A copy — always on a new oid —
no longer matches and is not live, without anyone configuring anything; `FULLFINITY_ENV` takes a
whole server out of live on top. `adopt` is the one way back, and it settles the filestore in the same act.

Also the fixture for core ledger entry 57 (`stamp_live_database`).

Run: ./fullfinity-server -c config.yaml test --module core -k test_live_database
"""
import os

from starlette.requests import Request

from fullfinity.engine import environment
from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import AccessError, UserError
from fullfinity.engine.filestore_identity import OWNER_PARAM, live_owner, same_identity
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.migrations import stamp_live_database

#: An identity no database here can have: oid 0 is never assigned.
_ELSEWHERE = "7000000000000000000:0"


def _request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/api/environment/adopt",
                    "headers": [], "query_string": b""})


class LiveBase(TestCase):
    def _set_env(self, value):
        old = os.environ.get("FULLFINITY_ENV")

        def restore():
            if old is None:
                os.environ.pop("FULLFINITY_ENV", None)
            else:
                os.environ["FULLFINITY_ENV"] = old

        self.addCleanup(restore)
        if value is None:
            os.environ.pop("FULLFINITY_ENV", None)
        else:
            os.environ["FULLFINITY_ENV"] = value

    @property
    def conn(self):
        return type(self).env.conn

    async def _stamp(self, value):
        await environment._write_param(self.conn, value)

    async def _as_copy(self):
        """What a database copied by Postgres looks like from inside: the stamp it carries names
        the oid it was copied FROM."""
        self._set_env(None)
        await self._stamp(_ELSEWHERE)


class TestNotLiveReason(LiveBase):
    async def test_a_database_stamped_here_is_live(self):
        self._set_env(None)
        await environment.mark_live(self.conn)
        self.assertIsNone(await environment.not_live_reason())
        self.assertTrue(await environment.is_live())

    async def test_an_unstamped_database_is_live(self):
        """Databases created before the stamp keep behaving exactly as they did."""
        self._set_env(None)
        await self.conn.execute("DELETE FROM params WHERE name = $1", environment.LIVE_PARAM)
        self.assertIsNone(await environment.not_live_reason())

    async def test_a_copy_is_not_live_without_any_configuration(self):
        await self._as_copy()
        self.assertEqual(await environment.not_live_reason(), environment.REASON_COPY)

    async def test_a_deliberate_copy_mark_is_not_live(self):
        self._set_env(None)
        await environment.mark_copy(self.conn)
        self.assertEqual(await environment.not_live_reason(), environment.REASON_COPY)

    async def test_fullfinity_env_overrides_even_the_live_database(self):
        await environment.mark_live(self.conn)
        for value in ("staging", "test", "STAGING", "Test"):
            self._set_env(value)
            self.assertEqual(await environment.not_live_reason(),
                             environment.REASON_ENVIRONMENT, value)

    async def test_production_setting_never_makes_a_copy_live(self):
        await self._as_copy()
        self._set_env("production")
        self.assertEqual(await environment.not_live_reason(), environment.REASON_COPY)


class TestAdopt(LiveBase):
    async def test_adopt_makes_it_live_and_takes_the_files(self):
        await self._as_copy()
        await self.conn.execute(
            "UPDATE params SET value = $1 WHERE name = $2", _ELSEWHERE, OWNER_PARAM)

        await environment.adopt(self.conn)

        self.assertIsNone(await environment.not_live_reason())
        owner = await self.conn.fetchval("SELECT value FROM params WHERE name = $1", OWNER_PARAM)
        self.assertTrue(same_identity(owner, await live_owner(self.conn)))


class TestSameIdentity(TestCase):
    async def test_oid_decides(self):
        self.assertTrue(same_identity("123:45", "123:45"))
        self.assertFalse(same_identity("123:45", "123:46"))

    async def test_cluster_compared_only_when_both_sides_can_read_it(self):
        """Whether the cluster id is readable depends on the ROLE asking: a stamp written by the
        superuser during a restore must still match when a per-tenant role checks it."""
        self.assertTrue(same_identity("123:45", ":45"))
        self.assertTrue(same_identity(":45", "123:45"))
        self.assertFalse(same_identity("123:45", "999:45"))

    async def test_a_mark_is_never_an_identity(self):
        self.assertFalse(same_identity(environment.COPY_MARK, ":45"))
        self.assertFalse(same_identity("", ":45"))


class TestLedgerStampsExistingDatabasesLive(LiveBase):
    async def test_unstamped_database_is_stamped_live(self):
        self._set_env(None)
        await self.conn.execute("DELETE FROM params WHERE name = $1", environment.LIVE_PARAM)

        await stamp_live_database(type(self).env)

        stamp = await self.conn.fetchval(
            "SELECT value FROM params WHERE name = $1", environment.LIVE_PARAM)
        self.assertTrue(same_identity(stamp, await live_owner(self.conn)))
        self.assertIsNone(await environment.not_live_reason())

    async def test_a_stamped_copy_is_left_a_copy(self):
        await self._as_copy()
        await stamp_live_database(type(self).env)
        self.assertEqual(await environment.not_live_reason(), environment.REASON_COPY)


class TestOutboundSuppressed(LiveBase):
    async def test_message_in_a_copy_is_not_transmitted(self):
        # Live, this would attempt a real SMTP send (and, with no server, Fail). In a copy,
        # _deliver short-circuits → marked Sent without transmitting.
        await self._as_copy()
        msg = (await get_model("Message").create(
            delivery_channel="Email", direction="Outbound", send_state="Queued"))[0]
        await msg.send_now()
        self.assertEqual(msg.send_state, "Sent")
        self.assertFalse(msg.error_message)

    async def test_message_on_a_test_server_is_not_transmitted(self):
        self._set_env("test")
        msg = (await get_model("Message").create(
            delivery_channel="Email", direction="Outbound", send_state="Queued"))[0]
        await msg.send_now()
        self.assertEqual(msg.send_state, "Sent")


class TestTheShell(LiveBase):
    async def test_profile_reports_a_copy(self):
        from fullfinity.modules.core.routes.main import MainController

        admin = await self.ensure_admin_user()
        self.act_as(admin)
        await self._as_copy()
        payload = await MainController().load_profile(_request())
        self.assertEqual(payload["_config"]["_notLive"], "copy")

    async def test_an_administrator_adopts_from_the_notice(self):
        from fullfinity.modules.core.routes.main import MainController

        admin = await self.ensure_admin_user()
        self.act_as(admin)
        await self._as_copy()
        result = await MainController().adopt_live_database(_request())
        self.assertIsNone(result["not_live"])
        self.assertIsNone(await environment.not_live_reason())

    async def test_only_an_administrator_may_adopt(self):
        from fullfinity.modules.core.routes.main import MainController

        await self._as_copy()
        async with self.act_as_role():
            with self.assertRaises(AccessError):
                await MainController().adopt_live_database(_request())
        self.assertEqual(await environment.not_live_reason(), environment.REASON_COPY)

    async def test_a_test_server_cannot_be_adopted_away(self):
        from fullfinity.modules.core.routes.main import MainController

        admin = await self.ensure_admin_user()
        self.act_as(admin)
        self._set_env("staging")
        with self.assertRaises(UserError):
            await MainController().adopt_live_database(_request())
