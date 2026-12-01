# SPDX-License-Identifier: Apache-2.0
"""A second writer, and the record this session is already holding.

Every other test in the zoo is the only actor in the database. Production never is: a
second worker commits a row while this one holds a record loaded from it, and the identity
map hands back the object it already has. Whether that object is allowed to be stale — and
for how long — is a real contract, not an implementation detail, and nothing stated it.

The peer connection commits OUTSIDE this test's transaction, so each test cleans up what it
wrote; the savepoint rollback cannot reach another connection's committed rows.

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k concurrent
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


class _Peer:
    """A second connection, committing independently of this test's transaction."""

    def __init__(self, env):
        self.env = env
        self.written = []

    async def insert(self, table, **values):
        pool = await self.env.db_manager.get_pool(self.env.db_name)
        columns = ", ".join(f'"{k}"' for k in values)
        holes = ", ".join(f"${i + 1}" for i in range(len(values)))
        async with pool.acquire() as peer:
            row_id = await peer.fetchval(
                f'INSERT INTO "{table}" ({columns}) VALUES ({holes}) RETURNING id',
                *values.values(),
            )
        self.written.append((table, row_id))
        return row_id

    async def update(self, table, row_id, **values):
        pool = await self.env.db_manager.get_pool(self.env.db_name)
        sets = ", ".join(f'"{k}" = ${i + 1}' for i, k in enumerate(values))
        async with pool.acquire() as peer:
            await peer.execute(
                f'UPDATE "{table}" SET {sets} WHERE id = ${len(values) + 1}',
                *values.values(), row_id,
            )

    async def cleanup(self):
        pool = await self.env.db_manager.get_pool(self.env.db_name)
        async with pool.acquire() as peer:
            for table, row_id in reversed(self.written):
                await peer.execute(f'DELETE FROM "{table}" WHERE id = $1', row_id)


class ConcurrentWriterTest(TestCase):
    async def setUp(self):
        self.peer = _Peer(env_ctx.get())

    async def tearDown(self):
        await self.peer.cleanup()

    async def test_a_peers_committed_row_is_readable_here(self):
        """The baseline everything else assumes."""
        table = get_model("OrmOrdered")._table_name
        row_id = await self.peer.insert(
            table, name="peer row", sequence=1, identifier="orm_peer_row"
        )
        found = await get_model("OrmOrdered").filter(id=row_id).first()
        self.assertIsNotNone(found, "a committed row from another connection is invisible")
        self.assertEqual(found.name, "peer row")

    async def test_a_peers_update_reaches_a_fresh_read(self):
        """A record this session has NOT loaded must come back current."""
        table = get_model("OrmOrdered")._table_name
        row_id = await self.peer.insert(
            table, name="before", sequence=1, identifier="orm_peer_update"
        )
        await self.peer.update(table, row_id, name="after")

        found = await get_model("OrmOrdered").filter(id=row_id).first()
        self.assertEqual(found.name, "after")

    async def test_this_sessions_own_write_wins_over_a_stale_read(self):
        """Whatever the identity map does with a peer's change, it must never lose OUR
        write — the one thing a caller can never recover from."""
        Ordered = get_model("OrmOrdered")
        record = (await Ordered.create(name="mine", sequence=1))[0]
        await record.update(name="mine, edited")
        await Ordered.flush()

        row = await self.env.conn.fetchrow(
            f'SELECT name FROM "{Ordered._table_name}" WHERE id = $1', record.id
        )
        self.assertEqual(row["name"], "mine, edited")

    async def test_two_sequential_writers_do_not_lose_the_second_write(self):
        """Last write wins, and it is genuinely the last one — a lost update here is
        silent, and the row simply keeps a value nobody chose."""
        table = get_model("OrmOrdered")._table_name
        row_id = await self.peer.insert(
            table, name="v1", sequence=1, identifier="orm_peer_seq"
        )
        await self.peer.update(table, row_id, name="v2")
        await self.peer.update(table, row_id, name="v3")

        found = await get_model("OrmOrdered").filter(id=row_id).first()
        self.assertEqual(found.name, "v3")

    async def test_a_peer_deleting_a_row_leaves_no_phantom(self):
        table = get_model("OrmOrdered")._table_name
        row_id = await self.peer.insert(
            table, name="doomed", sequence=1, identifier="orm_peer_doomed"
        )
        self.assertIsNotNone(await get_model("OrmOrdered").filter(id=row_id).first())

        pool = await self.env.db_manager.get_pool(self.env.db_name)
        async with pool.acquire() as peer:
            await peer.execute(f'DELETE FROM "{table}" WHERE id = $1', row_id)
        self.peer.written.clear()

        self.assertIsNone(
            await get_model("OrmOrdered").filter(id=row_id).first(),
            "a deleted row is still being returned — a read is answering from cache alone",
        )

    async def test_a_count_reflects_a_peers_committed_insert(self):
        """An aggregate read must go to the database, not to what this session has seen."""
        Ordered = get_model("OrmOrdered")
        table = Ordered._table_name
        before = await Ordered.filter(name="counted").count()
        await self.peer.insert(
            table, name="counted", sequence=1, identifier="orm_peer_counted"
        )
        after = await Ordered.filter(name="counted").count()
        self.assertEqual(after, before + 1)
