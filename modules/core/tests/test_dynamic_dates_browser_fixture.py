# SPDX-License-Identifier: Apache-2.0
"""The browser's D() arithmetic is pinned to the server's — one answer, generated from Python.

A form rule (`visible:`, `readonly:`, a freeze the form greys out) is judged in the browser, so
`D('today')` has a second implementation there (app/src/utils/companyDay.js). Two
implementations drift without a word, so neither is trusted by hand: this test owns
`companyDay.fixtures.generated.json` — Python's answer for every D() form on the dates where
calendars are awkward (month ends, leap days, quarter and year boundaries) — and fails when the
file is not exactly what `D.on` says. `companyDay.test.js` checks the browser gets every answer
in it.

Regenerate after changing D or the moment arithmetic:  .venv/bin/python -m fullfinity.modules.core.tests.test_dynamic_dates_browser_fixture

Run: ./fullfinity-server -c config.yaml test --module core -k test_dynamic_dates_browser_fixture
"""
import json
from datetime import date
from pathlib import Path

from fullfinity.engine.testing import TestCase

FIXTURE = Path(__file__).resolve().parents[4] / "app/src/utils/companyDay.fixtures.generated.json"

RULES = [
    "D('today')", "D('today', days=-30)", "D('today', days=7)", "D('today', weeks=-2)",
    "D('today', months=-3)", "D('today', months=1)", "D('today', years=-1)",
    "D('today', months=1, days=1)", "D('today', years=1, months=-1)",
    "D('start_of_week', 0)", "D('end_of_week', 0)", "D('start_of_week', -1)", "D('end_of_week', 2)",
    "D('start_of_month', 0)", "D('end_of_month', 0)", "D('start_of_month', -1)",
    "D('end_of_month', -1)", "D('end_of_month', 13)",
    "D('start_of_quarter', 0)", "D('end_of_quarter', 0)", "D('start_of_quarter', -5)",
    "D('end_of_quarter', 1)", "D('start_of_year', 0)", "D('end_of_year', -1)",
]
TODAYS = [
    date(2024, 2, 29), date(2025, 1, 31), date(2025, 3, 31), date(2025, 5, 31), date(2025, 12, 31),
    date(2026, 1, 1), date(2026, 6, 30), date(2026, 11, 26), date(2027, 3, 1), date(2028, 2, 28),
]
ZONE_CHOICES = ["UTC", "America/New York", "Pacific/Pago Pago", "Asia/Kolkata", "America/Argentina/Buenos Aires"]


def expected_fixture() -> dict:
    """Python's answers — `D.on` for the arithmetic, `zone_name` for the zone spelling."""
    from fullfinity.engine.q_expression_utils import eval_q
    from fullfinity.modules.core.timezones import zone_name

    cases = []
    for text in RULES:
        rule = eval_q(f"Q(x={text})").conditions["x"]
        for today in TODAYS:
            cases.append({"rule": text, "today": today.isoformat(), "expected": rule.on(today).isoformat()})
    zones = [{"choice": choice, "name": zone_name(choice)} for choice in ZONE_CHOICES]
    return {"cases": cases, "zones": zones, "moments": moment_cases()}


# Stored moments (naive UTC) either side of midnight, of a month's end and of a DST change.
MOMENTS = [
    "2026-11-26 00:30:00", "2026-11-26 04:59:59", "2026-11-26 05:00:00", "2026-11-26 23:30:00",
    "2026-12-31 23:30:00", "2027-01-01 03:00:00", "2026-03-08 06:30:00", "2026-11-01 05:30:00",
]


def moment_cases() -> list:
    """The day each stored moment falls on in each zone — `moment_day_in`, the arithmetic the
    query's day boundary and `moment_day` use."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from fullfinity.engine.Q import moment_day_in
    from fullfinity.modules.core.timezones import zone_name

    return [
        {"moment": text, "choice": choice,
         "expected": moment_day_in(datetime.fromisoformat(text), ZoneInfo(zone_name(choice))).isoformat()}
        for text in MOMENTS for choice in ZONE_CHOICES
    ]


def render() -> str:
    return json.dumps(expected_fixture(), indent=1) + "\n"


class TestDynamicDatesBrowserFixture(TestCase):
    async def test_the_browser_fixture_is_what_python_says(self):
        self.assertTrue(FIXTURE.exists(), f"{FIXTURE} is missing — regenerate it (see this file).")
        self.assertEqual(
            FIXTURE.read_text(), render(),
            "companyDay.fixtures.generated.json is not what D.on says — regenerate it (see this "
            "file), then run the browser test: npx vitest run src/utils/companyDay.test.js",
        )


if __name__ == "__main__":
    FIXTURE.write_text(render())
    print(f"wrote {FIXTURE}")
