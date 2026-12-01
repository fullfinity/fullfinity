# SPDX-License-Identifier: Apache-2.0
"""
Serialization-failure / deadlock auto-retry for the request transaction.

Exercises RequestMiddleware._run_txn_with_retry directly with a fake transaction context and a
scripted call_next, so we test the retry policy — not PostgreSQL:

  - a serialization failure (40001) is retried, and a request that stops conflicting succeeds;
  - a deadlock (40P01) is likewise retried;
  - sustained conflict exhausts the bounded retries and re-raises the last error;
  - a lock_not_available (55P03, from a deliberate FOR UPDATE NOWAIT) is NOT retried;
  - a non-conflict error is NOT retried;
  - a large request body bypasses buffering/retry (runs exactly once).
"""

from contextlib import asynccontextmanager

import asyncpg.exceptions
from starlette.requests import Request
from starlette.responses import JSONResponse

from fullfinity.engine.testing import TestCase
from fullfinity.engine import middleware as mw


def _make_request(body: bytes = b"{}", content_length: int | None = None):
    """A minimal ASGI POST request whose stream yields `body`."""
    cl = len(body) if content_length is None else content_length
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/update/Params/1",
        "headers": [(b"content-length", str(cl).encode())],
        "query_string": b"",
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


@asynccontextmanager
async def _fake_txn(db_name, user_id=None):
    # No real DB — call_next runs inside this no-op transaction. A raise inside propagates out,
    # exactly like db_manager.transaction() re-raising after rollback.
    yield None


class TestTxnRetry(TestCase):
    async def setUp(self):
        await super().setUp()
        self.rm = mw.RequestMiddleware(app=None)
        # Swap in the no-op transaction and a snappy, deterministic retry budget.
        self._orig_txn = mw.db_manager.transaction
        self._orig_get_config = mw.get_config
        mw.db_manager.transaction = _fake_txn

        def _fast_config(key, default=None):
            if key == "DB_TXN_MAX_RETRIES":
                return 4
            if key == "DB_TXN_RETRY_MAX_BODY":
                return 512 * 1024
            return self._orig_get_config(key, default)

        mw.get_config = _fast_config

    async def tearDown(self):
        mw.db_manager.transaction = self._orig_txn
        mw.get_config = self._orig_get_config
        await super().tearDown()

    def _scripted_call_next(self, fail_times: int, exc):
        state = {"n": 0}

        async def call_next(request):
            state["n"] += 1
            if state["n"] <= fail_times:
                raise exc
            return JSONResponse({"ok": True, "attempt": state["n"]})

        call_next.state = state
        return call_next

    async def test_retry_serialization_failure_then_succeeds(self):
        exc = asyncpg.exceptions.SerializationError("could not serialize access")
        call_next = self._scripted_call_next(fail_times=2, exc=exc)

        resp = await self.rm._run_txn_with_retry(_make_request(), call_next, "somedb")

        self.assertIsInstance(resp, JSONResponse)
        self.assertEqual(call_next.state["n"], 3, "should retry twice then succeed on the 3rd run")

    async def test_retry_deadlock_then_succeeds(self):
        exc = asyncpg.exceptions.DeadlockDetectedError("deadlock detected")
        call_next = self._scripted_call_next(fail_times=1, exc=exc)

        resp = await self.rm._run_txn_with_retry(_make_request(), call_next, "somedb")

        self.assertIsInstance(resp, JSONResponse)
        self.assertEqual(call_next.state["n"], 2, "deadlock is retryable")

    async def test_exhausts_retries_and_reraises(self):
        exc = asyncpg.exceptions.SerializationError("persistent conflict")
        call_next = self._scripted_call_next(fail_times=999, exc=exc)

        with self.assertRaises(asyncpg.exceptions.SerializationError):
            await self.rm._run_txn_with_retry(_make_request(), call_next, "somedb")

        # DB_TXN_MAX_RETRIES == 4 -> exactly 4 attempts, then the last error is re-raised.
        self.assertEqual(call_next.state["n"], 4)

    async def test_lock_not_available_is_not_retried(self):
        # 55P03 comes from a deliberate FOR UPDATE NOWAIT — fail fast, do not retry.
        exc = asyncpg.exceptions.LockNotAvailableError("could not obtain lock")
        call_next = self._scripted_call_next(fail_times=999, exc=exc)

        with self.assertRaises(asyncpg.exceptions.LockNotAvailableError):
            await self.rm._run_txn_with_retry(_make_request(), call_next, "somedb")
        self.assertEqual(call_next.state["n"], 1, "NOWAIT lock failure must not retry")

    async def test_non_conflict_error_is_not_retried(self):
        call_next = self._scripted_call_next(fail_times=999, exc=ValueError("boom"))

        with self.assertRaises(ValueError):
            await self.rm._run_txn_with_retry(_make_request(), call_next, "somedb")
        self.assertEqual(call_next.state["n"], 1, "an ordinary error must not retry")

    async def test_large_body_runs_once_without_retry(self):
        exc = asyncpg.exceptions.SerializationError("conflict on big upload")
        call_next = self._scripted_call_next(fail_times=999, exc=exc)
        # content-length beyond the buffer cap -> large-body path, single attempt.
        big = _make_request(body=b"x", content_length=1024 * 1024)

        with self.assertRaises(asyncpg.exceptions.SerializationError):
            await self.rm._run_txn_with_retry(big, call_next, "somedb")
        self.assertEqual(call_next.state["n"], 1, "large bodies are not buffered/retried")
