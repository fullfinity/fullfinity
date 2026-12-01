# SPDX-License-Identifier: Apache-2.0
"""No new "today" from the server's clock — `company_today()` is the one answer.

`date.today()` is the server's date (UTC on a Cloud node) and `utc_now().date()` the UTC date;
neither is the company's day, which is what a document's date, "due" and "overdue" mean. An
evening invoice in New York and a pre-dawn one in Dubai both landed on the wrong day — at a
month's end, in the wrong tax period. `company_today()` / `company_now()` read the company's own
time zone.

The uses that predate this are pinned per file in `_today_ratchet.json` and may only shrink: a
new one fails here, and so does a file that has dropped below its count until the file is lowered
(so the list stays exact). Calls are found in the syntax tree, through whatever name `date` /
`datetime` was imported as. Tests and the engine (which works in UTC by design) are not scanned.

Run: ./fullfinity-server -c config.yaml test --module core -k test_company_today_gate
"""
import ast
import json
from collections import Counter
from pathlib import Path

from fullfinity.engine.testing import TestCase

_REPO = Path(__file__).resolve().parents[4]
_RATCHET = Path(__file__).with_name("_today_ratchet.json")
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


def _count(tree):
    dates, datetimes, modules = _clock_names(tree)
    found = 0
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and not node.args and not node.keywords
                and isinstance(node.func, ast.Attribute)):
            continue
        attr, target = node.func.attr, node.func.value
        if attr == "today" and _is(target, dates, modules, "date"):
            found += 1                                  # date.today()
        elif attr == "date" and isinstance(target, ast.Call) and not target.args and not target.keywords:
            inner = target.func
            if isinstance(inner, ast.Name) and inner.id == "utc_now":
                found += 1                              # utc_now().date()
            elif (isinstance(inner, ast.Attribute) and inner.attr in ("now", "utcnow")
                  and _is(inner.value, datetimes, modules, "datetime")):
                found += 1                              # datetime.now().date()
    return found


def server_today_uses():
    """{repo-relative path: count} of every server-clock "today" in app code."""
    found = Counter()
    for root in _ROOTS:
        for path in (_REPO / root).rglob("*.py"):
            rel = path.relative_to(_REPO).as_posix()
            if "/tests/" in rel or "/migrations" in rel:
                continue
            count = _count(ast.parse(path.read_text(encoding="utf-8", errors="ignore")))
            if count:
                found[rel] = count
    return dict(found)


class TestCompanyTodayGate(TestCase):
    def test_no_new_server_clock_today(self):
        pinned = json.loads(_RATCHET.read_text())
        actual = server_today_uses()
        grew = {f: (n, pinned.get(f, 0)) for f, n in actual.items() if n > pinned.get(f, 0)}
        shrank = {f: (actual.get(f, 0), n) for f, n in pinned.items() if actual.get(f, 0) < n}
        self.assertEqual(grew, {}, "New 'today' from the server's clock (file: (now, pinned)). Use "
                         "company_today() / company_now() from fullfinity.engine.base — the company's day.")
        self.assertEqual(shrank, {}, "Fewer server-clock 'today' uses than pinned (file: (now, pinned)) "
                         "— lower _today_ratchet.json so the list stays exact.")
