# SPDX-License-Identifier: Apache-2.0
"""Battle-test the importer's per-field-type coercion and relation resolution.

These exercise transform_fields directly (the transform layer that coerces every
scalar and resolves every relation), across many conditions per type, so the
importer is verified field-type by field-type. End-to-end create/update flows are
covered in test_data_import.py (core) and test_sale_order_import.py (sales).

Models used for their field types:
  Contact          Char, Text, Selection, Boolean, Float, ManyToOne, ManyToMany
  ActivityType     Integer (default_scheduled_date)
  WorkScheduleHoliday  Date
  Activity         Datetime (done_date)
  User             OneToOne (contact)
  WorkSchedule     OneToMany (holidays)
"""

import datetime

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.models import elevate
from fullfinity.engine.api.api import transform_fields, _parse_import_number


class FieldTypeMatrixTest(TestCase):
    # ---------------------------------------------------------------- text
    async def test_char_text_coercion(self):
        with elevate():
            _, d = await transform_fields(
                {"name": 123, "website": "acme.com", "description": "hello"}, "Contact"
            )
            assert d["name"] == "123" and isinstance(d["name"], str)  # number -> str
            assert d["website"] == "acme.com"
            assert d["description"] == "hello"
            # Empty Char/Text stays "" (not None).
            _, d2 = await transform_fields({"website": ""}, "Contact")
            assert d2.get("website") == ""

    # ------------------------------------------------------------- integer
    async def test_integer_conditions(self):
        with elevate():
            field = "default_scheduled_date"
            _, d = await transform_fields({"name": "C", field: "5"}, "ActivityType")
            assert d[field] == 5 and isinstance(d[field], int)
            _, d = await transform_fields({field: "3.0"}, "ActivityType")  # float-string
            assert d[field] == 3
            _, d = await transform_fields({field: 7}, "ActivityType")  # already int
            assert d[field] == 7
            _, d = await transform_fields({field: ""}, "ActivityType")  # empty -> None
            assert d[field] is None
            msgs, _ = await transform_fields({field: "abc"}, "ActivityType")  # invalid
            assert msgs

    # --------------------------------------------------------------- float
    async def test_float_conditions(self):
        with elevate():
            _, d = await transform_fields({"latitude": "1.5"}, "Contact")
            assert d["latitude"] == 1.5 and isinstance(d["latitude"], float)
            _, d = await transform_fields({"latitude": 2}, "Contact")
            assert d["latitude"] == 2.0
            _, d = await transform_fields({"latitude": ""}, "Contact")  # empty -> None
            assert d["latitude"] is None
            msgs, _ = await transform_fields({"latitude": "not-a-number"}, "Contact")
            assert msgs

    # ------------------------------------------------------------- boolean
    async def test_boolean_all_forms(self):
        with elevate():
            for v in ("true", "True", "TRUE", "1", "yes", "YES", "y", "t", True):
                _, d = await transform_fields({"is_customer": v}, "Contact")
                assert d["is_customer"] is True, v
            for v in ("false", "False", "0", "no", "n", "f", False):
                _, d = await transform_fields({"is_customer": v}, "Contact")
                assert d["is_customer"] is False, v
            _, d = await transform_fields({"is_customer": ""}, "Contact")  # empty -> None
            assert d["is_customer"] is None
            msgs, _ = await transform_fields({"is_customer": "maybe"}, "Contact")
            assert msgs

    # ------------------------------------------------- number formats
    async def test_number_format_parsing(self):
        # US: comma thousands, dot decimal
        assert _parse_import_number("1,234.56", "1,234.56") == 1234.56
        assert _parse_import_number("1234.56", "1,234.56") == 1234.56
        # EU: dot thousands, comma decimal
        assert _parse_import_number("1.234,56", "1.234,56") == 1234.56
        assert _parse_import_number("1.234.567,89", "1.234,56") == 1234567.89
        # space grouping, comma decimal
        assert _parse_import_number("1 234,56", "1 234,56") == 1234.56
        # plain
        assert _parse_import_number("1234.56", "1234.56") == 1234.56
        # default accepts US and plain
        assert _parse_import_number("1,234.56") == 1234.56
        assert _parse_import_number("1234.56") == 1234.56
        # currency symbols / stray letters stripped
        assert _parse_import_number("$1,234.56", "1,234.56") == 1234.56
        assert _parse_import_number("€1.234,56", "1.234,56") == 1234.56
        assert _parse_import_number("1,234.56 USD", "1,234.56") == 1234.56
        # negatives
        assert _parse_import_number("-1,234.56", "1,234.56") == -1234.56
        # empty -> None
        assert _parse_import_number("") is None
        assert _parse_import_number("  ") is None

    async def test_number_format_through_transform(self):
        with elevate():
            # Float column parsed with EU grouping
            _, d = await transform_fields({"latitude": "1.234,56"}, "Contact", number_format="1.234,56")
            assert d["latitude"] == 1234.56
            # Integer column with US thousands
            _, d = await transform_fields(
                {"name": "C", "default_scheduled_date": "1,234"}, "ActivityType", number_format="1,234.56"
            )
            assert d["default_scheduled_date"] == 1234

    # ----------------------------------------------------------- selection
    async def test_selection_passthrough(self):
        with elevate():
            _, d = await transform_fields({"type": "Company"}, "Contact")
            assert d["type"] == "Company"  # stored verbatim (human-readable value)

    # ---------------------------------------------------------------- date
    async def test_date_conditions(self):
        with elevate():
            _, d = await transform_fields({"date_from": "2025-03-04"}, "WorkScheduleHoliday")
            assert d["date_from"] == datetime.date(2025, 3, 4)
            _, d = await transform_fields(
                {"date_from": "04/03/2025"}, "WorkScheduleHoliday", date_format="DD/MM/YYYY"
            )
            assert d["date_from"] == datetime.date(2025, 3, 4)
            _, d = await transform_fields(
                {"date_from": "03/04/2025"}, "WorkScheduleHoliday", date_format="MM/DD/YYYY"
            )
            assert d["date_from"] == datetime.date(2025, 3, 4)
            _, d = await transform_fields({"date_from": ""}, "WorkScheduleHoliday")  # empty -> None
            assert d["date_from"] is None
            msgs, _ = await transform_fields({"date_from": "not-a-date"}, "WorkScheduleHoliday")
            assert msgs

    # ------------------------------------------------------------ datetime
    async def test_datetime_conditions(self):
        with elevate():
            _, d = await transform_fields({"done_date": "2025-03-04T14:30:00"}, "Activity")
            assert d["done_date"] == datetime.datetime(2025, 3, 4, 14, 30)
            # A date-only value becomes midnight.
            _, d = await transform_fields({"done_date": "2025-03-04"}, "Activity")
            assert d["done_date"] == datetime.datetime(2025, 3, 4, 0, 0)
            _, d = await transform_fields({"done_date": ""}, "Activity")
            assert d["done_date"] is None

    # ----------------------------------------------------------- ManyToOne
    async def test_many_to_one_all_modes(self):
        with elevate():
            Contact = get_model("Contact")
            parent = await Contact.create(name="zzq FT Parent", identifier="zzq_ft_parent")

            # plain string -> resolved by display value
            _, d = await transform_fields({"parent": "zzq FT Parent"}, "Contact")
            assert d["parent"] == parent.id
            # nested dict by id
            _, d = await transform_fields({"parent": {"id": parent.id}}, "Contact")
            assert d["parent"] == parent.id
            # nested dict by identifier
            _, d = await transform_fields({"parent": {"identifier": "zzq_ft_parent"}}, "Contact")
            assert d["parent"] == parent.id
            # nested dict by name
            _, d = await transform_fields({"parent": {"name": "zzq FT Parent"}}, "Contact")
            assert d["parent"] == parent.id
            # empty -> None
            _, d = await transform_fields({"parent": ""}, "Contact")
            assert d["parent"] is None
            # not found -> error
            msgs, _ = await transform_fields({"parent": "zzq No Such Parent"}, "Contact")
            assert msgs
            # create-if-not-found
            _, d = await transform_fields(
                {"parent": "zzq FT Brand New Parent"}, "Contact", create_if_not_found={"parent"}
            )
            created = await Contact.filter(name="zzq FT Brand New Parent").first()
            assert created and d["parent"] == created.id

    # ----------------------------------------------------------- OneToOne
    async def test_one_to_one_resolution(self):
        with elevate():
            Contact = get_model("Contact")
            c = await Contact.create(name="zzq FT O2O Contact")
            _, d = await transform_fields({"contact": "zzq FT O2O Contact"}, "User")
            assert d["contact"] == c.id

    # ---------------------------------------------------------- ManyToMany
    async def test_many_to_many_conditions(self):
        with elevate():
            CC = get_model("ContactCategory")
            a = await CC.create(name="zzq FT Cat A", identifier="zzq_ft_cat_a")
            b = await CC.create(name="zzq FT Cat B", identifier="zzq_ft_cat_b")

            def link_ids(cmds):
                assert all(c[0] == "link" for c in cmds)
                return sorted(c[1] for c in cmds)

            # comma-separated names
            _, d = await transform_fields({"categories": "zzq FT Cat A, zzq FT Cat B"}, "Contact")
            assert link_ids(d["categories"]) == sorted([a.id, b.id])
            # dict of comma-separated identifiers
            _, d = await transform_fields(
                {"categories": {"identifier": "zzq_ft_cat_a,zzq_ft_cat_b"}}, "Contact"
            )
            assert link_ids(d["categories"]) == sorted([a.id, b.id])
            # dict of comma-separated ids
            _, d = await transform_fields({"categories": {"id": f"{a.id},{b.id}"}}, "Contact")
            assert link_ids(d["categories"]) == sorted([a.id, b.id])
            # single name
            _, d = await transform_fields({"categories": "zzq FT Cat A"}, "Contact")
            assert link_ids(d["categories"]) == [a.id]
            # not found -> error
            msgs, _ = await transform_fields({"categories": "zzq No Cat"}, "Contact")
            assert msgs
            # create-if-not-found
            _, d = await transform_fields(
                {"categories": "zzq FT New Cat"}, "Contact", create_if_not_found={"categories"}
            )
            newc = await CC.filter(name="zzq FT New Cat").first()
            assert newc and d["categories"][0][1] == newc.id

    # ----------------------------------------------------------- OneToMany
    async def test_one_to_many_create_and_edit(self):
        with elevate():
            WS = get_model("WorkSchedule")
            H = get_model("WorkScheduleHoliday")
            sched = await WS.create(name="zzq FT Sched")
            hol_by_id = await H.create(
                name="OldById",
                date_from=datetime.date(2025, 1, 1),
                date_to=datetime.date(2025, 1, 1),
                schedule=sched.id,
            )
            hol_by_ident = await H.create(
                name="OldByIdent",
                date_from=datetime.date(2025, 2, 1),
                date_to=datetime.date(2025, 2, 1),
                schedule=sched.id,
                identifier="zzq_ft_hol_ident",
            )
            _, d = await transform_fields(
                {
                    "name": sched.name,
                    "holidays": [
                        {"name": "NewHol", "date_from": "2025-06-01", "date_to": "2025-06-01"},
                        {"id": hol_by_id.id, "name": "EditedById"},
                        {"identifier": "zzq_ft_hol_ident", "name": "EditedByIdent"},
                    ],
                },
                "WorkSchedule",
                date_format="YYYY-MM-DD",
            )
            cmds = d["holidays"]
            creates = [c for c in cmds if c[0] == "create"]
            edits = [c for c in cmds if c[0] == "edit"]
            assert len(creates) == 1 and creates[0][1]["name"] == "NewHol"
            edit_map = {c[1]: c[2] for c in edits}
            assert edit_map.get(hol_by_id.id, {}).get("name") == "EditedById"
            assert edit_map.get(hol_by_ident.id, {}).get("name") == "EditedByIdent"

    # ------------------------------------------------- readonly / computed
    async def test_readonly_and_computed_stripped(self):
        with elevate():
            # formatted_address / state_country are computed on Contact -> dropped
            _, d = await transform_fields(
                {"name": "X", "formatted_address": "hack", "state_country": "hack"}, "Contact"
            )
            assert "formatted_address" not in d and "state_country" not in d
