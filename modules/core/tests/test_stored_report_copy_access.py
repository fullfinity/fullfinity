# SPDX-License-Identifier: Apache-2.0
"""A stored report copy is handed only to someone who can read the record it was printed from.

A report with `store_copy` reprints its first rendering as-is (a certificate, an issued
document). The copy was looked up — elevated — and returned BEFORE the record itself was read,
so naming any record id handed back its stored PDF to any internal user, whatever their record
rules or companies said. The record is now read under the caller's own scope first.
"""

from fastapi import HTTPException

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.exceptions import AccessError, MissingError
from fullfinity.engine.reports import _store_report_copy, generate_pdf_bytes
from fullfinity.engine.testing import TestCase


class TestStoredReportCopyAccess(TestCase):
    async def test_a_stored_copy_is_not_served_for_a_record_the_caller_cannot_read(self):
        with elevate():
            report = await get_model("ReportAction").filter(identifier="preview_print_action").first()
            if not report:
                self.skipTest("no Company report action to store a copy of")
            await get_model("ReportAction").filter(id=report.id).update(store_copy=True)
            other = (await get_model("Company").create(name="Stored Copy Elsewhere Ltd"))[0]
            await _store_report_copy("Company", other.id, report, b"%PDF-secret", "secret.pdf")

        async with self.act_as_role("core_internal", email="stored.copy@example.com"):
            self.assertFalse(
                await get_model("Company").filter(id=other.id).exists(),
                "precondition: the caller must not be able to read the other company",
            )
            with self.assertRaises((HTTPException, AccessError, MissingError)):
                await generate_pdf_bytes(report_id=report.id, model="Company", instance_ids=[other.id])
