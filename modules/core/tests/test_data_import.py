# SPDX-License-Identifier: Apache-2.0
"""Tests for the generic data-import pipeline (`/api/import/{model}`).

Covers the correctness fixes made to the importer:

- scalar/date coercion actually runs (the type dispatch was keyed on lowercase
  aliases that never matched the registry's PascalCase field-class names, so it
  was dead code and dates were never parsed);
- match-on-any-field upsert (update existing records by a natural key, not only
  the internal external-ID);
- partial commit (valid rows persist; failures are reported per-row) instead of
  one bad row silently rolling the whole import back;
- OneToMany child update-by-id (used to always duplicate);
- ManyToMany "create if not found".
"""

import datetime
import os
import csv as _csv
import tempfile
import uuid as _uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.models import elevate
from fullfinity.engine.api.api import (
    _parse_import_datetime,
    transform_data,
    transform_fields,
    import_file,
    _parse_upload_to_store,
    import_batch,
    _cleanup_import_session,
)


class ParseImportDatetimeTest(TestCase):
    """The date parser is the crux of import date-handling — exercise it directly."""

    async def test_empty_values(self):
        assert _parse_import_datetime(None) is None
        assert _parse_import_datetime("") is None
        assert _parse_import_datetime("  ") is None

    async def test_native_temporal_objects(self):
        d = datetime.date(2024, 3, 9)
        dt = datetime.datetime(2024, 3, 9, 14, 30)
        assert _parse_import_datetime(d) == d
        assert _parse_import_datetime(dt, with_time=False) == d
        assert _parse_import_datetime(dt, with_time=True) == dt
        # A bare date promoted to datetime keeps midnight.
        assert _parse_import_datetime(d, with_time=True) == datetime.datetime(2024, 3, 9, 0, 0)

    async def test_iso_strings(self):
        assert _parse_import_datetime("2024-01-15") == datetime.date(2024, 1, 15)
        # Spreadsheet cellDates serialize as an ISO string with a trailing Z.
        assert _parse_import_datetime("2024-01-15T00:00:00.000Z") == datetime.date(2024, 1, 15)

    async def test_display_formats(self):
        assert _parse_import_datetime("15/01/2024", "DD/MM/YYYY") == datetime.date(2024, 1, 15)
        assert _parse_import_datetime("01/15/2024", "MM/DD/YYYY") == datetime.date(2024, 1, 15)
        assert _parse_import_datetime("15.01.2024", "DD.MM.YYYY") == datetime.date(2024, 1, 15)
        # The chosen format disambiguates an otherwise-ambiguous day/month.
        assert _parse_import_datetime("03/04/2024", "DD/MM/YYYY") == datetime.date(2024, 4, 3)
        assert _parse_import_datetime("03/04/2024", "MM/DD/YYYY") == datetime.date(2024, 3, 4)

    async def test_excel_serial(self):
        # 45000 = 2023-03-15 in the 1900 date system.
        assert _parse_import_datetime(45000) == datetime.date(2023, 3, 15)

    async def test_unparseable_raises(self):
        try:
            _parse_import_datetime("definitely not a date")
            raise AssertionError("expected ValueError")
        except ValueError:
            pass


class TransformFieldsTest(TestCase):
    async def test_scalar_coercion_runs(self):
        """Booleans/floats coerce (this was silently broken by a case mismatch)."""
        with elevate():
            _, data = await transform_fields(
                {"name": "Acme", "is_customer": "true", "latitude": "1.5"}, "Contact"
            )
            assert data["is_customer"] is True
            assert data["latitude"] == 1.5
            assert isinstance(data["latitude"], float)

            for truthy in ("1", "yes", "TRUE", "y"):
                _, d = await transform_fields({"is_customer": truthy}, "Contact")
                assert d["is_customer"] is True, truthy
            for falsy in ("0", "no", "False", "n"):
                _, d = await transform_fields({"is_customer": falsy}, "Contact")
                assert d["is_customer"] is False, falsy

    async def test_computed_and_nonstored_fields_are_dropped(self):
        """Import must never write system-managed (computed/non-stored) fields,
        even if a column is mapped to one."""
        with elevate():
            # formatted_address and state_country are computed (calculate) on Contact.
            _, data = await transform_fields(
                {"name": "Acme", "formatted_address": "injected", "state_country": "injected"},
                "Contact",
            )
            assert "formatted_address" not in data, "computed field must be stripped"
            assert "state_country" not in data, "computed field must be stripped"
            assert data.get("name") == "Acme"

    async def test_invalid_boolean_reports_error(self):
        with elevate():
            messages, _ = await transform_fields({"is_customer": "banana"}, "Contact")
            assert messages and "boolean" in messages[0].lower()

    async def test_date_field_parsed_with_format(self):
        with elevate():
            _, data = await transform_fields(
                {"name": "Xmas", "date_from": "25/12/2025", "date_to": "26/12/2025"},
                "WorkScheduleHoliday",
                date_format="DD/MM/YYYY",
            )
            assert data["date_from"] == datetime.date(2025, 12, 25)
            assert data["date_to"] == datetime.date(2025, 12, 26)

    async def test_m2m_create_if_not_found(self):
        with elevate():
            ContactCategory = get_model("ContactCategory")
            unique = "zzq_import_cat_new"
            assert await ContactCategory.filter(name=unique).first() is None

            # Without the create flag: unresolved value is an error.
            messages, _ = await transform_fields({"categories": unique}, "Contact")
            assert messages and "matching record" in messages[0].lower()

            # With the create flag: the category is created and linked.
            messages, data = await transform_fields(
                {"categories": unique}, "Contact", create_if_not_found={"categories"}
            )
            assert not messages, messages
            assert data["categories"] and data["categories"][0][0] == "link"
            created = await ContactCategory.filter(name=unique).first()
            assert created is not None and data["categories"][0][1] == created.id

    async def test_m2o_create_uses_supplied_name_not_identifier(self):
        """Auto-creating a missing ManyToOne prefers a mapped name over the id."""
        with elevate():
            Contact = get_model("Contact")
            ident = "zzq_parent_ext_1"
            assert await Contact.filter(identifier=ident).first() is None

            _, data = await transform_fields(
                {"name": "Child Co", "parent": {"identifier": ident, "name": "Parent Co"}},
                "Contact",
                create_if_not_found={"parent"},
            )
            created = await Contact.filter(identifier=ident).first()
            assert created is not None
            assert created.name == "Parent Co", "should use the mapped name, not the identifier"
            assert data["parent"] == created.id

    async def test_o2m_child_update_by_id_emits_edit_command(self):
        """A child mapped with an id must become an ['edit', id, ...] edit, not a create."""
        with elevate():
            WorkSchedule = get_model("WorkSchedule")
            Holiday = get_model("WorkScheduleHoliday")
            sched = await WorkSchedule.create(name="zzq_sched_o2m")
            holiday = await Holiday.create(
                name="Old Name",
                date_from=datetime.date(2025, 1, 1),
                date_to=datetime.date(2025, 1, 1),
                schedule=sched.id,
            )
            _, data = await transform_fields(
                {"name": sched.name, "holidays": [{"id": holiday.id, "name": "New Name"}]},
                "WorkSchedule",
            )
            assert data["holidays"] == [["edit", holiday.id, {"name": "New Name"}]]


class ImportFileEndToEndTest(TestCase):
    async def test_create_rows(self):
        with elevate():
            Contact = get_model("Contact")
            body = {
                "fields": ["name", "email", "is_customer"],
                "data": [
                    ["Name", "Email", "Customer"],
                    ["zzq Alice", "zzq_alice@example.com", "true"],
                    ["zzq Bob", "zzq_bob@example.com", "false"],
                ],
                "date_format": "MM/DD/YYYY",
            }
            result = await import_file("Contact", body)
            assert result["summary"]["created"] == 2
            assert result["summary"]["errors"] == 0
            alice = await Contact.filter(email="zzq_alice@example.com").first()
            assert alice is not None and alice.name == "zzq Alice" and alice.is_customer is True

    async def test_match_field_upsert(self):
        """match_fields updates the existing record and creates only the new one."""
        with elevate():
            Contact = get_model("Contact")
            await Contact.create(name="Old Name", email="zzq_dup@example.com", is_customer=False)

            body = {
                "fields": ["name", "email", "is_customer"],
                "data": [
                    ["Name", "Email", "Customer"],
                    ["Updated Name", "zzq_dup@example.com", "true"],   # matches -> update
                    ["Fresh Contact", "zzq_fresh@example.com", "true"],  # no match -> create
                ],
                "match_fields": ["email"],
            }
            result = await import_file("Contact", body)
            assert result["summary"]["updated"] == 1, result["summary"]
            assert result["summary"]["created"] == 1, result["summary"]

            dup = await Contact.filter(email="zzq_dup@example.com").all()
            assert len(dup) == 1, "match upsert must not duplicate"
            assert dup[0].name == "Updated Name" and dup[0].is_customer is True

    async def test_match_upsert_on_many_to_one_field(self):
        """Matching on a ManyToOne column updates the right record (regression:
        the match used the '<rel>_id' spelling which the ORM filter rejects)."""
        with elevate():
            Contact = get_model("Contact")
            parent = await Contact.create(name="zzq M2O Parent Uniq")
            child = await Contact.create(name="Old Child", parent=parent.id)
            body = {
                "fields": ["name", "parent"],
                "data": [["Name", "Parent"], ["Updated Child", "zzq M2O Parent Uniq"]],
                "match_fields": ["parent"],
            }
            result = await import_file("Contact", body)
            assert result["summary"]["updated"] == 1, result["summary"]
            assert result["summary"]["errors"] == 0, result["details"]
            refreshed = await Contact.filter(id=child.id).first()
            assert refreshed.name == "Updated Child"

    async def test_match_on_collection_field_is_rejected(self):
        """Matching on a ManyToMany/OneToMany is meaningless and must error clearly."""
        with elevate():
            body = {
                "fields": ["name", "categories"],
                "data": [["Name", "Tags"], ["zzq MMrej", "zzq_tag_rej"]],
                "create_fields": [False, True],
                "match_fields": ["categories"],
            }
            result = await import_file("Contact", body)
            assert result["summary"]["errors"] == 1, result["details"]
            assert "match" in result["details"]["errors"][0]["error"].lower()

    async def test_composite_match_key_ands_fields(self):
        """Multiple match columns form a composite AND key."""
        with elevate():
            Contact = get_model("Contact")
            await Contact.create(name="Old A", phone="zzq-555", city="Springfield")
            await Contact.create(name="Old B", phone="zzq-555", city="Shelbyville")
            body = {
                "fields": ["name", "phone", "city"],
                "data": [["Name", "Phone", "City"], ["New A", "zzq-555", "Springfield"]],
                "match_fields": ["phone", "city"],
            }
            result = await import_file("Contact", body)
            assert result["summary"]["updated"] == 1, result["summary"]
            a = await Contact.filter(phone="zzq-555", city="Springfield").first()
            b = await Contact.filter(phone="zzq-555", city="Shelbyville").first()
            assert a.name == "New A" and b.name == "Old B"

    async def test_blank_cells_on_update_leave_fields_unchanged(self):
        """A blank cell in an update row must not wipe the existing value."""
        with elevate():
            Contact = get_model("Contact")
            c = await Contact.create(
                name="zzq Keep", email="zzq_keep@example.com", phone="12345", city="Metropolis"
            )
            body = {
                "fields": ["name", "email", "phone", "city"],
                "data": [["Name", "Email", "Phone", "City"], ["Renamed", "zzq_keep@example.com", "", ""]],
                "match_fields": ["email"],
            }
            result = await import_file("Contact", body)
            assert result["summary"]["updated"] == 1, result["details"]
            refreshed = await Contact.filter(id=c.id).first()
            assert refreshed.name == "Renamed"
            assert refreshed.phone == "12345", "blank cell must not wipe existing value"
            assert refreshed.city == "Metropolis"

    async def test_partial_commit_keeps_valid_rows(self):
        """A bad row is skipped and reported; the good rows still commit."""
        with elevate():
            Contact = get_model("Contact")
            body = {
                "fields": ["name", "email", "is_customer"],
                "data": [
                    ["Name", "Email", "Customer"],
                    ["zzq Good", "zzq_good@example.com", "true"],
                    ["zzq Bad", "zzq_bad@example.com", "not-a-bool"],
                ],
            }
            result = await import_file("Contact", body)
            assert result["summary"]["created"] == 1
            assert result["summary"]["errors"] == 1
            assert result["success"] is False
            assert await Contact.filter(email="zzq_good@example.com").first() is not None
            assert await Contact.filter(email="zzq_bad@example.com").first() is None

    async def test_atomic_rolls_everything_back(self):
        with elevate():
            Contact = get_model("Contact")
            body = {
                "fields": ["name", "email", "is_customer"],
                "data": [
                    ["Name", "Email", "Customer"],
                    ["zzq AtomicGood", "zzq_atomicgood@example.com", "true"],
                    ["zzq AtomicBad", "zzq_atomicbad@example.com", "not-a-bool"],
                ],
                "atomic": True,
            }
            raised = False
            try:
                await import_file("Contact", body)
            except Exception:
                raised = True
            assert raised, "atomic import with an error must raise (roll back all)"
            # The good row must NOT have persisted.
            assert await Contact.filter(email="zzq_atomicgood@example.com").first() is None

    async def test_o2m_lines_import_with_dates(self):
        """Parent + continuation rows collapse into one record with O2M child lines."""
        with elevate():
            WorkSchedule = get_model("WorkSchedule")
            body = {
                "fields": ["name", "holidays/name", "holidays/date_from", "holidays/date_to"],
                "data": [
                    ["Schedule", "Holiday", "From", "To"],
                    ["zzq Sched A", "Xmas", "25/12/2025", "25/12/2025"],
                    ["", "New Year", "01/01/2026", "01/01/2026"],
                ],
                "date_format": "DD/MM/YYYY",
            }
            result = await import_file("WorkSchedule", body)
            assert result["summary"]["created"] == 1, result["summary"]

            sched = await WorkSchedule.filter(name="zzq Sched A").first()
            assert sched is not None
            await sched.fetch_related("holidays")
            holidays = sorted(sched.holidays or [], key=lambda h: h.date_from)
            assert len(holidays) == 2, [h.name for h in (sched.holidays or [])]
            assert holidays[0].date_from == datetime.date(2025, 12, 25)
            assert holidays[1].date_from == datetime.date(2026, 1, 1)


class StreamingImportTest(TestCase):
    """The upload -> streamed batch path (large-file import)."""

    def _write_csv(self, rows):
        fd, path = tempfile.mkstemp(suffix=".csv")
        with os.fdopen(fd, "w", newline="") as f:
            w = _csv.writer(f)
            for r in rows:
                w.writerow(r)
        return path

    async def test_streaming_csv_create_in_batches(self):
        with elevate():
            Contact = get_model("Contact")
            path = self._write_csv([
                ["Name", "Email", "Customer"],
                ["zzq S1", "zzq_s1@example.com", "true"],
                ["zzq S2", "zzq_s2@example.com", "false"],
                ["zzq S3", "zzq_s3@example.com", "true"],
            ])
            token = _uuid.uuid4().hex
            try:
                headers, sample, total = _parse_upload_to_store(path, ".csv", token)
                assert headers == ["Name", "Email", "Customer"]
                assert total == 3
                assert len(sample) == 3

                fields = ["name", "email", "is_customer"]
                offset, created, batches = 0, 0, 0
                while True:
                    res = await import_batch(
                        "Contact", token, {"fields": fields, "offset": offset, "batch_size": 2}
                    )
                    created += res["summary"]["created"]
                    offset = res["next_offset"]
                    batches += 1
                    if res["done"]:
                        break
                assert created == 3
                assert batches == 2, "batch_size=2 over 3 rows should take 2 batches"
                alice = await Contact.filter(email="zzq_s1@example.com").first()
                assert alice is not None and alice.is_customer is True
            finally:
                _cleanup_import_session(token)
                os.remove(path)

    async def test_a_batch_stops_on_time_and_hands_back_where_to_continue(self):
        """A batch is bounded by time, not only by its record count: a model whose records
        are slow (an invoice with lines) must not run a batch past the request's timeout,
        which rolls the whole batch back. With no time to spare, a batch imports one step
        and says where the next one starts — and nothing is skipped or done twice."""
        from fullfinity.engine.api import api

        with elevate():
            Contact = get_model("Contact")
            rows = [["Name", "Email"]] + [[f"zzq T{i}", f"zzq_t{i}@example.com"] for i in range(60)]
            path = self._write_csv(rows)
            token = _uuid.uuid4().hex
            budget = api.ROUND_SECONDS
            api.ROUND_SECONDS = 0
            try:
                _parse_upload_to_store(path, ".csv", token)
                offset, created, batches = 0, 0, 0
                while True:
                    res = await import_batch(
                        "Contact", token, {"fields": ["name", "email"], "offset": offset, "batch_size": 2000}
                    )
                    created += res["summary"]["created"]
                    self.assertGreater(res["next_offset"], offset, "every batch moves on")
                    offset = res["next_offset"]
                    batches += 1
                    if res["done"]:
                        break
                self.assertEqual(created, 60)
                self.assertEqual(batches, 3, "60 records at 25 a step, one step per batch")
                self.assertEqual(await Contact.filter(email__startswith="zzq_t").count(), 60)
            finally:
                api.ROUND_SECONDS = budget
                _cleanup_import_session(token)
                os.remove(path)

    async def test_streaming_batch_never_splits_o2m_group(self):
        """A batch of size 1 must still pull a whole parent+children group."""
        with elevate():
            WorkSchedule = get_model("WorkSchedule")
            path = self._write_csv([
                ["Schedule", "Holiday", "From", "To"],
                ["zzq StreamSched", "Xmas", "25/12/2025", "25/12/2025"],
                ["", "New Year", "01/01/2026", "01/01/2026"],
                ["", "Diwali", "20/10/2025", "20/10/2025"],
            ])
            token = _uuid.uuid4().hex
            try:
                _, _, total = _parse_upload_to_store(path, ".csv", token)
                assert total == 3
                fields = ["name", "holidays/name", "holidays/date_from", "holidays/date_to"]
                res = await import_batch(
                    "WorkSchedule",
                    token,
                    {"fields": fields, "offset": 0, "batch_size": 1, "date_format": "DD/MM/YYYY"},
                )
                # batch_size=1 but the group spans all 3 rows -> consumed fully, done.
                assert res["next_offset"] == 3, res
                assert res["done"] is True
                assert res["summary"]["created"] == 1
                sched = await WorkSchedule.filter(name="zzq StreamSched").first()
                assert sched is not None
                await sched.fetch_related("holidays")
                assert len(sched.holidays or []) == 3, [h.name for h in (sched.holidays or [])]
            finally:
                _cleanup_import_session(token)
                os.remove(path)

    async def test_streaming_partial_reports_errors_and_keeps_good(self):
        with elevate():
            Contact = get_model("Contact")
            path = self._write_csv([
                ["Name", "Email", "Customer"],
                ["zzq SG", "zzq_sg@example.com", "true"],
                ["zzq SB", "zzq_sb@example.com", "not-a-bool"],
            ])
            token = _uuid.uuid4().hex
            try:
                _parse_upload_to_store(path, ".csv", token)
                res = await import_batch(
                    "Contact", token, {"fields": ["name", "email", "is_customer"], "offset": 0, "batch_size": 100}
                )
                assert res["done"] is True
                assert res["summary"]["created"] == 1
                assert res["summary"]["errors"] == 1
                assert await Contact.filter(email="zzq_sg@example.com").first() is not None
                assert await Contact.filter(email="zzq_sb@example.com").first() is None
            finally:
                _cleanup_import_session(token)
                os.remove(path)

    async def test_streaming_xlsx_with_real_date_cells(self):
        """xlsx parsed server-side via openpyxl; date cells (datetime) round-trip."""
        import xlsxwriter

        with elevate():
            Holiday = get_model("WorkScheduleHoliday")
            fd, path = tempfile.mkstemp(suffix=".xlsx")
            os.close(fd)
            wb = xlsxwriter.Workbook(path)
            ws = wb.add_worksheet()
            dfmt = wb.add_format({"num_format": "yyyy-mm-dd"})
            ws.write_row(0, 0, ["Name", "From", "To"])
            ws.write(1, 0, "zzq XlsxHol")
            ws.write_datetime(1, 1, datetime.datetime(2025, 12, 25), dfmt)
            ws.write_datetime(1, 2, datetime.datetime(2025, 12, 26), dfmt)
            wb.close()
            token = _uuid.uuid4().hex
            try:
                headers, sample, total = _parse_upload_to_store(path, ".xlsx", token)
                assert headers == ["Name", "From", "To"]
                assert total == 1
                res = await import_batch(
                    "WorkScheduleHoliday",
                    token,
                    {"fields": ["name", "date_from", "date_to"], "offset": 0, "batch_size": 100},
                )
                assert res["summary"]["created"] == 1, res
                h = await Holiday.filter(name="zzq XlsxHol").first()
                assert h is not None and h.date_from == datetime.date(2025, 12, 25)
            finally:
                _cleanup_import_session(token)
                os.remove(path)

    async def test_streaming_dry_run_commits_nothing_and_keeps_session(self):
        with elevate():
            Contact = get_model("Contact")
            path = self._write_csv([["Name", "Email"], ["zzq DR", "zzq_dr@example.com"]])
            token = _uuid.uuid4().hex
            try:
                _parse_upload_to_store(path, ".csv", token)
                res = await import_batch(
                    "Contact", token,
                    {"fields": ["name", "email"], "offset": 0, "batch_size": 100, "dry_run": True},
                )
                assert res["done"] is True
                assert res["summary"]["created"] == 1  # would-create
                assert await Contact.filter(email="zzq_dr@example.com").first() is None  # nothing committed
                # Session survives a dry-run so the real import can follow.
                res2 = await import_batch(
                    "Contact", token, {"fields": ["name", "email"], "offset": 0, "batch_size": 100}
                )
                assert res2["summary"]["created"] == 1
                assert await Contact.filter(email="zzq_dr@example.com").first() is not None
            finally:
                _cleanup_import_session(token)
                os.remove(path)

    async def test_streaming_multi_sheet_selection(self):
        """Selecting a non-active sheet re-parses to it; only that sheet imports."""
        import xlsxwriter
        from fullfinity.engine.api.api import _list_source_sheets

        with elevate():
            Contact = get_model("Contact")
            fd, path = tempfile.mkstemp(suffix=".xlsx")
            os.close(fd)
            wb = xlsxwriter.Workbook(path)
            for sheet_name, who, email in [
                ("Ignore", "zzq WrongSheet", "zzq_wrong@example.com"),
                ("Import Me", "zzq RightSheet", "zzq_right@example.com"),
            ]:
                ws = wb.add_worksheet(sheet_name)
                ws.write_row(0, 0, ["Name", "Email"])
                ws.write_row(1, 0, [who, email])
            wb.close()
            token = _uuid.uuid4().hex
            try:
                assert _list_source_sheets(path, ".xlsx") == ["Ignore", "Import Me"]
                headers, sample, total = _parse_upload_to_store(path, ".xlsx", token, sheet="Import Me")
                assert headers == ["Name", "Email"] and total == 1
                res = await import_batch(
                    "Contact", token, {"fields": ["name", "email"], "offset": 0, "batch_size": 10}
                )
                assert res["summary"]["created"] == 1, res
                assert await Contact.filter(email="zzq_right@example.com").first() is not None
                assert await Contact.filter(email="zzq_wrong@example.com").first() is None
            finally:
                _cleanup_import_session(token)
                os.remove(path)

    async def test_reap_stale_import_sessions(self):
        """The reaper deletes old session temp files but keeps recent ones."""
        import time
        from fullfinity.engine.api.api import _reap_stale_import_sessions, _import_tmp_dir

        with elevate():
            d = _import_tmp_dir()
            stale = os.path.join(d, "zzqstalesession.jsonl")
            fresh = os.path.join(d, "zzqfreshsession.jsonl")
            with open(stale, "w") as f:
                f.write("x")
            with open(fresh, "w") as f:
                f.write("y")
            old = time.time() - 48 * 3600  # 48h ago
            os.utime(stale, (old, old))
            try:
                _reap_stale_import_sessions(max_age_hours=24)
                assert not os.path.exists(stale), "stale session file should be reaped"
                assert os.path.exists(fresh), "fresh session file should be kept"
            finally:
                for p in (stale, fresh):
                    if os.path.exists(p):
                        os.remove(p)

    async def test_failed_rows_export_basic(self):
        """The failed-rows CSV contains only the failed rows + an Error column."""
        from fullfinity.engine.api.api import import_error_rows

        with elevate():
            path = self._write_csv([
                ["Name", "Email", "Customer"],
                ["zzq OK1", "zzq_fx_ok1@example.com", "true"],
                ["zzq BadBool", "zzq_fx_bad@example.com", "not-a-bool"],  # fails
                ["zzq OK2", "zzq_fx_ok2@example.com", "false"],
            ])
            token = _uuid.uuid4().hex
            fields = ["name", "email", "is_customer"]
            try:
                _parse_upload_to_store(path, ".csv", token)
                res = await import_batch("Contact", token, {"fields": fields, "offset": 0, "batch_size": 100})
                assert res["summary"]["errors"] == 1
                resp = await import_error_rows("Contact", token, {"fields": fields, "errors": res["errors"]})
                text = resp.body.decode()
                lines = text.splitlines()
                assert lines[0] == "Name,Email,Customer,Error"
                assert "zzq BadBool" in text
                assert "zzq OK1" not in text and "zzq OK2" not in text  # valid rows excluded
                assert "boolean" in text.lower()  # the reason is in the Error column
            finally:
                _cleanup_import_session(token)
                os.remove(path)

    async def test_failed_rows_export_includes_whole_o2m_group(self):
        """When a parent (with lines) fails, the CSV brings its WHOLE row group —
        the parent row plus all its continuation/line rows — not just the bad line."""
        from fullfinity.engine.api.api import import_error_rows

        with elevate():
            WorkSchedule = get_model("WorkSchedule")
            path = self._write_csv([
                ["Schedule", "Holiday", "From", "To"],
                ["zzq WS OK", "H1", "2025-01-01", "2025-01-01"],
                ["", "H2", "2025-02-01", "2025-02-01"],
                ["zzq WS BAD", "H3", "not-a-date", "2025-03-01"],  # bad line -> whole schedule fails
                ["", "H4", "2025-04-01", "2025-04-01"],
            ])
            token = _uuid.uuid4().hex
            fields = ["name", "holidays/name", "holidays/date_from", "holidays/date_to"]
            try:
                _parse_upload_to_store(path, ".csv", token)
                res = await import_batch(
                    "WorkSchedule", token,
                    {"fields": fields, "offset": 0, "batch_size": 100, "date_format": "YYYY-MM-DD"},
                )
                assert res["summary"]["created"] == 1  # OK schedule imported
                assert res["summary"]["errors"] == 1   # BAD schedule failed as one unit
                assert await WorkSchedule.filter(name="zzq WS OK").first() is not None
                assert await WorkSchedule.filter(name="zzq WS BAD").first() is None

                resp = await import_error_rows("WorkSchedule", token, {"fields": fields, "errors": res["errors"]})
                text = resp.body.decode()
                lines = text.splitlines()
                assert lines[0] == "Schedule,Holiday,From,To,Error"
                # the whole failed group: parent row (H3) AND its continuation line (H4)
                assert "zzq WS BAD" in text and "H3" in text and "H4" in text
                # the successful group is NOT exported
                assert "zzq WS OK" not in text and "H1" not in text and "H2" not in text
                # error text lands on the parent row of the group
                assert any("zzq WS BAD" in ln and "date" in ln.lower() for ln in lines)
            finally:
                _cleanup_import_session(token)
                os.remove(path)
