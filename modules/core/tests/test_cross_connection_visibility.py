# SPDX-License-Identifier: Apache-2.0
"""What one worker COMMITS, the next worker's read must see.

Two questions that had no test at all, and that get answered together because the first
decides whether the second is even askable:

  1. What transaction isolation do we actually run at? Nothing in the engine configures it,
     so it is Postgres's default — but "we never set it" is a claim worth pinning, because
     the answer changes the visibility rules every concurrency assumption rests on. Under
     READ COMMITTED a live transaction DOES see other transactions' commits; under
     REPEATABLE READ it would not, and half the cache-invalidation machinery would be
     pointless.

  2. Given that, does a peer's committed write actually reach a reader — or does an ORM
     cache serve the value it loaded earlier? That is the cross-worker version of the
     staleness class found throughout this cycle: the reader holds an answer, the database
     has moved on, and nothing tells the reader.

A second REAL connection stands in for the other worker. Its rows are committed (that is
the point — an uncommitted write is invisible by definition and would prove nothing), so
this test cleans up after itself explicitly rather than relying on the suite's savepoint
rollback, which cannot reach another connection's committed data.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k cross_connection
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


class TestCrossConnectionVisibility(TestCase):
    async def test_we_run_at_read_committed(self):
        """Pinned because nothing sets it — a silent change of default would invalidate
        every visibility assumption below."""
        level = await env_ctx.get().conn.fetchval("SHOW transaction_isolation")
        self.assertEqual(
            level, "read committed",
            f"transaction isolation is {level!r}; the cross-worker visibility this suite "
            f"assumes (and the cache-invalidation machinery) is written for read committed",
        )

    async def test_a_peers_committed_insert_is_visible(self):
        """The baseline: another connection commits a row, this one must be able to read it."""
        env = env_ctx.get()
        Company = get_model("Company")
        table = Company._table_name

        pool = await env.db_manager.get_pool(env.db_name)
        row_id = None
        async with pool.acquire() as peer:
            row_id = await peer.fetchval(
                f'INSERT INTO "{table}" (name, identifier) VALUES ($1, $2) RETURNING id',
                "XConn Peer Co", "xconn_peer_co",
            )
        try:
            seen = await env.conn.fetchval(
                f'SELECT name FROM "{table}" WHERE id = $1', row_id
            )
            self.assertEqual(
                seen, "XConn Peer Co",
                "a row committed by another connection is not visible to this one — "
                "cross-worker reads cannot work under these semantics",
            )
        finally:
            async with pool.acquire() as peer:
                await peer.execute(f'DELETE FROM "{table}" WHERE id = $1', row_id)

    async def test_a_peers_committed_update_is_not_masked_by_a_cached_read(self):
        """The real question: read a record through the ORM (populating its caches), have a
        peer commit a change to that row, then read it again through the ORM.

        A stale answer here is the cross-worker form of every defect found this cycle — the
        reader holds a value the database no longer has, and nothing raises.
        """
        env = env_ctx.get()
        Company = get_model("Company")
        table = Company._table_name

        pool = await env.db_manager.get_pool(env.db_name)
        async with pool.acquire() as peer:
            row_id = await peer.fetchval(
                f'INSERT INTO "{table}" (name, identifier) VALUES ($1, $2) RETURNING id',
                "XConn Before", "xconn_update_co",
            )
        try:
            first = await Company.filter(id=row_id).first()
            self.assertEqual(first.name, "XConn Before")

            async with pool.acquire() as peer:
                await peer.execute(
                    f'UPDATE "{table}" SET name = $1 WHERE id = $2', "XConn After", row_id
                )

            env.invalidate_cached("Company", row_id)
            again = await Company.filter(id=row_id).first()
            self.assertEqual(
                again.name, "XConn After",
                "a peer's committed update is masked by a cached read — a second worker's "
                "change never reaches this one",
            )
        finally:
            async with pool.acquire() as peer:
                await peer.execute(f'DELETE FROM "{table}" WHERE id = $1', row_id)

    async def test_what_a_reader_sees_WITHOUT_invalidating(self):
        """Pins the real contract, which the test above quietly sidesteps.

        Answer, measured: the reader DOES see the peer's value. A query re-reads the row
        rather than replaying a cached one, so a second worker's committed change reaches
        the first without either of them coordinating.

        That test calls `invalidate_cached` before re-reading — but a second worker does not
        know to do that, so it proves invalidation WORKS rather than that a peer's change is
        noticed. This one asks the honest question: with no invalidation, does a reader that
        already loaded the record see a peer's committed update?

        Whatever the answer, it is the contract, and it should be written down rather than
        assumed. A cached read inside one request is legitimate — a request is meant to see a
        consistent view. What must not happen is that state persisting ACROSS requests, which
        is the job of the DB-backed cache version (see test_stale_registry).
        """
        env = env_ctx.get()
        Company = get_model("Company")
        table = Company._table_name

        pool = await env.db_manager.get_pool(env.db_name)
        async with pool.acquire() as peer:
            row_id = await peer.fetchval(
                f'INSERT INTO "{table}" (name, identifier) VALUES ($1, $2) RETURNING id',
                "XConn Cached", "xconn_cached_co",
            )
        try:
            first = await Company.filter(id=row_id).first()
            self.assertEqual(first.name, "XConn Cached")

            async with pool.acquire() as peer:
                await peer.execute(
                    f'UPDATE "{table}" SET name = $1 WHERE id = $2', "XConn Moved", row_id
                )

            again = await Company.filter(id=row_id).first()      # no invalidation
            row_now = await env.conn.fetchval(
                f'SELECT name FROM "{table}" WHERE id = $1', row_id
            )
            self.assertEqual(
                row_now, "XConn Moved",
                "the peer's update did not commit — the rest of this test means nothing",
            )
            # MEASURED: the ORM returns the peer's new value with no invalidation — a
            # query re-reads and adopts what the row now holds. That is the contract, and
            # it is the one that makes multi-worker deployment safe, so it is asserted
            # rather than merely observed. A regression here would mean one worker serving
            # data another worker has already changed, with nothing to signal it.
            self.assertEqual(
                again.name, "XConn Moved",
                "a reader served a value a peer had already changed, without invalidation "
                "— one worker is now serving stale data to users",
            )
        finally:
            async with pool.acquire() as peer:
                await peer.execute(f'DELETE FROM "{table}" WHERE id = $1', row_id)

    async def test_two_workers_editing_different_fields_do_not_clobber_each_other(self):
        """The lost update: two workers hold one row and each changes a DIFFERENT field.

        If a write sends the whole row, the second writer silently reverts the first one's
        field — in an ERP that is one user's edit vanishing while the UI reports success.
        It is avoided only if a write sends the columns it actually CHANGED, which is a
        property worth pinning rather than assuming.

        Getting this to run at all is the fiddly part. The peer needs a COMMITTED row to
        act on, but our own uncommitted write then holds a row lock that the peer's cleanup
        waits on — a first attempt deadlocked for five minutes. The fix is to take a
        savepoint before our write and roll back to it once the assertions have been read:
        that releases the locks acquired since, so the peer can delete the row. The
        verification happens while the write is still live, which is the only moment it is
        observable.
        """
        env = env_ctx.get()
        Company = get_model("Company")
        table = Company._table_name

        pool = await env.db_manager.get_pool(env.db_name)
        async with pool.acquire() as peer:
            row_id = await peer.fetchval(
                f'INSERT INTO "{table}" (name, identifier) VALUES ($1, $2) RETURNING id',
                "Clobber Base", "xconn_clobber_co",
            )
        observed = {}
        try:
            record = await Company.filter(id=row_id).first()
            self.assertEqual(record.name, "Clobber Base")

            # The other worker renames it while we are holding the record.
            async with pool.acquire() as peer:
                await peer.execute(
                    f'UPDATE "{table}" SET name = $1 WHERE id = $2', "Peer Renamed", row_id
                )

            await env.conn.execute("SAVEPOINT lost_update_probe")
            try:
                await record.update(identifier="xconn_clobber_co2")
                await Company.flush()
                row = await env.conn.fetchrow(
                    f'SELECT name, identifier FROM "{table}" WHERE id = $1', row_id
                )
                observed = dict(row) if row else {}
            finally:
                # Releases the row lock taken by our write, so the peer can clean up.
                await env.conn.execute("ROLLBACK TO SAVEPOINT lost_update_probe")
                env.discard_dirty("Company", row_id)
                env.invalidate_cached("Company", row_id)
        finally:
            async with pool.acquire() as peer:
                await peer.execute(f'DELETE FROM "{table}" WHERE id = $1', row_id)

        self.assertEqual(
            observed.get("identifier"), "xconn_clobber_co2",
            "our own change never landed — the rest of this proves nothing",
        )
        self.assertEqual(
            observed.get("name"), "Peer Renamed",
            "our write reverted the other worker's change to a field we never touched — "
            "a lost update: one user's edit disappears while the save reports success",
        )

    # NOT TESTED HERE: the lost-update case (two workers changing DIFFERENT fields of one
    # row). It was attempted and removed. The peer needs a COMMITTED row to act on, but this
    # test's own uncommitted write then holds a lock the peer's cleanup waits on — the
    # attempt deadlocked for five minutes before erroring. Doing it properly needs a
    # separate harness: its own database, real commits, explicit teardown. The visibility
    # questions above do NOT have that problem, which is why they are here.
