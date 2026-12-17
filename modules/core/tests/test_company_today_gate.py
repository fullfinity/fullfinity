# SPDX-License-Identifier: Apache-2.0
"""No "today" from the server's clock — `company_today()` is the one answer.

`date.today()` is the server's date (UTC on a Cloud node) and `utc_now().date()` the UTC date;
neither is the company's day, which is what a document's date, "due" and "overdue" mean. An
evening invoice in New York and a pre-dawn one in Dubai both landed on the wrong day — at a
month's end, in the wrong tax period. `company_today()` / `company_now()` /
`company_date(moment)` read the company's own time zone.

This was a ratchet once: the uses that predated it were pinned per file and "may only shrink".
They never did — 174 sat there, among them journal entries, invoices and tax periods dated by
the server — because a ratchet only stops the NEXT one. They are fixed and the list is gone.

Calls are found in the syntax tree, through whatever name `date` / `datetime` was imported as:
`date.today()`, `datetime.today()`, `datetime.now(...).date()`, `utc_now().date()`, and the UTC
date of an instant built from the clock — `(utc_now() + timedelta(days=1)).date()`,
`(record.at or utc_now()).date()`. A date that genuinely means UTC (a window an outside service
counts in UTC days) is marked on its line `# server-date: <why>`. Tests and the engine (which
works in UTC by design) are not scanned.

Run: ./fullfinity-server -c config.yaml test --module core -k test_company_today_gate
"""
import ast
import re
from pathlib import Path

from fullfinity.engine.testing import TestCase

_REPO = Path(__file__).resolve().parents[4]
_EXEMPT = re.compile(r"#\s*server-date:\s*\S")
_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")


def _clock_names(tree):
    """The names this file binds to `datetime.date`, `datetime.datetime` and the module itself.

    Read from the imports, so an alias (`from datetime import date as _date`) is followed —
    a regex on `date.today()` let `_date.today()` through."""
    dates, datetimes, modules = set(), set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "datetime":
            for alias in node.names:
                if alias.name == "date":
                    dates.add(alias.asname or "date")
                elif alias.name == "datetime":
                    datetimes.add(alias.asname or "datetime")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "datetime":
                    modules.add(alias.asname or "datetime")
    return dates, datetimes, modules


def _is(node, names, modules, attr):
    """`node` is one of `names`, or `<module>.<attr>`."""
    if isinstance(node, ast.Name):
        return node.id in names
    return (isinstance(node, ast.Attribute) and node.attr == attr
            and isinstance(node.value, ast.Name) and node.value.id in modules)


def _reads_the_clock(node, datetimes, modules):
    """Does this expression take the time from the server's clock (`utc_now()`,
    `datetime.now(...)`, `datetime.utcnow()`) — anywhere inside it?"""
    for inner in ast.walk(node):
        if not isinstance(inner, ast.Call):
            continue
        func = inner.func
        if isinstance(func, ast.Name) and func.id == "utc_now":
            return True
        if (isinstance(func, ast.Attribute) and func.attr in ("now", "utcnow")
                and _is(func.value, datetimes, modules, "datetime")):
            return True
    return False


def _server_days(tree):
    """Line numbers of every "what day is it?" answered by the server's clock."""
    dates, datetimes, modules = _clock_names(tree)
    lines = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and not node.args and not node.keywords
                and isinstance(node.func, ast.Attribute)):
            continue
        attr, target = node.func.attr, node.func.value
        if attr == "today" and (_is(target, dates, modules, "date")
                                or _is(target, datetimes, modules, "datetime")):
            lines.append(node.lineno)                   # date.today(), datetime.today()
        elif attr == "date" and _reads_the_clock(target, datetimes, modules):
            # The UTC date of a clock reading. Converted to a zone first, it is that zone's
            # day — `utc_now().astimezone(zone).date()` is a deliberate answer, not this.
            if (isinstance(target, ast.Call) and isinstance(target.func, ast.Attribute)
                    and target.func.attr == "astimezone"):
                continue
            lines.append(node.lineno)
    return lines


def server_today_uses(roots=_ROOTS, repo=_REPO):
    found = []
    for root in roots:
        for path in (repo / root).rglob("*.py"):
            rel = path.relative_to(repo).as_posix()
            if "/tests/" in rel or "/migrations" in rel:
                continue
            source = path.read_text(encoding="utf-8", errors="ignore")
            raw = source.splitlines()
            for line in _server_days(ast.parse(source)):
                if not _EXEMPT.search(raw[line - 1]):
                    found.append(f"{rel}:{line}")
    return sorted(found)


class TestCompanyTodayGate(TestCase):
    def test_no_server_clock_today(self):
        self.assertEqual(server_today_uses(), [], (
            "'Today' from the server's clock. Use `await company_today()` (pass the record's "
            "company when you hold one), `default=lambda self: company_today()` on a field, or "
            "`await company_date(moment, company)` for a stored instant. A date that genuinely "
            "means UTC is marked `# server-date: <why>`."))

    def _scan(self, source):
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "fullfinity" / "modules" / "probe" / "models"
            folder.mkdir(parents=True)
            (folder / "probe.py").write_text(source)
            return sorted(int(hit.split(":")[1]) for hit in server_today_uses(repo=Path(root)))

    def test_every_spelling_is_caught(self):
        self.assertEqual(self._scan(
            "import datetime as dtm\n"
            "from datetime import date, datetime\n"
            "from datetime import date as _d\n"
            "\n"
            "def days(record):\n"
            "    a = date.today()\n"
            "    b = datetime.today()\n"
            "    c = datetime.now().date()\n"
            "    d = utc_now().date()\n"
            "    e = (utc_now() + timedelta(days=1)).date()\n"
            "    f = (record.at or utc_now()).date()\n"
            "    g = _d.today()\n"
            "    h = dtm.date.today()\n"
            "    i = datetime.now(timezone.utc).date()\n"
        ), list(range(6, 15)))

    def test_the_company_day_and_a_marked_utc_day_are_not(self):
        self.assertEqual(self._scan(
            "async def days(record):\n"
            "    a = await company_today(record.company_id)\n"
            "    b = (await company_now()).date()\n"
            "    c = utc_now().astimezone(zone).date()\n"
            "    d = record.at.date()\n"
            "    e = utc_now().date()  # server-date: the provider counts UTC days\n"
            "    f = utc_now().date()  # server-date:\n"   # no reason given: still reported
        ), [7])
