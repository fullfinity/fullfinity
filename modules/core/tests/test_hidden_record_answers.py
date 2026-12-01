# SPDX-License-Identifier: Apache-2.0
"""A record the caller cannot see is answered exactly like one that does not exist.

`/api/fetch`, `/api/update` and `/api/delete` used to re-read a missing record with elevated
rights and answer 403 "may belong to a company you don't have access to" when it was there,
404 when it was not — so walking ids told anyone which records existed in companies they
cannot see.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k HiddenRecordAnswers
"""
from fastapi import HTTPException

from fullfinity.engine.api.api import build_record_payload
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestHiddenRecordAnswers(TestCase):
    async def setUp(self):
        other = (await get_model("Company").create(name="Hidden Answers Other Co"))[0]
        self.hidden = (await get_model("Contact").create(name="Zq Elsewhere", company=other.id))[0]
        last = await get_model("Contact").filter().include_archived().order_by("id DESC").first()
        self.missing_id = last.id + 1000

    async def _answer(self, record_id):
        try:
            await build_record_payload("Contact", record_id, ["id", "name"])
        except HTTPException as exc:
            return exc.status_code, exc.detail
        return 200, None

    async def test_another_companys_record_reads_as_missing(self):
        async with self.act_as_role("core_internal"):
            hidden = await self._answer(self.hidden.id)
            missing = await self._answer(self.missing_id)
        self.assertEqual(hidden[0], 404)
        self.assertEqual(hidden, missing, "a hidden record answered differently from a missing one")
