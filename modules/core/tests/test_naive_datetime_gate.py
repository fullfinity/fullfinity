# SPDX-License-Identifier: Apache-2.0
"""The naive-datetime gate — a stored timestamp is naive UTC, `datetime.now()` is not.

The two compare without complaint and are wrong by the server's offset, so the same code
is right on a UTC machine and skewed everywhere else. The gate reads source rather than
runtime, because by then the value is a bare datetime carrying no record of where it came
from.

Reading source is also how it went wrong: matched against raw lines, it flagged its own
explanation. A comment saying "this was built from a naive `datetime.now()`" IS the fix
being documented, and the only ways to silence it were to delete the sentence or to mark
the line exempt — a lie in the one place the gate teaches from. These tests pin both
directions: the real call is still caught, and prose about it is not.
"""

import os
import tempfile

import fullfinity
from fullfinity.engine.testing import TestCase
from fullfinity.engine import naive_datetime_gate as gate


def _repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


def _scan_source(source: str):
    """Run the gate over one throwaway module in a throwaway REPO ROOT.

    Not a temp dir inside the real tree: a probe file there is visible to every other gate
    while it exists, and a crashed run would leave it behind.
    """
    with tempfile.TemporaryDirectory() as root:
        package = os.path.join(root, "fullfinity", "modules", "probe", "models")
        os.makedirs(package)
        with open(os.path.join(package, "probe.py"), "w", encoding="utf-8") as handle:
            handle.write(source)
        return gate.check_naive_datetimes(root)


class TestNaiveDatetimeGate(TestCase):

    def test_repo_is_clean(self):
        self.assertEqual(
            gate.check_naive_datetimes(_repo_root()),
            [],
            "a naive datetime.now() reached a stored timestamp",
        )

    def test_a_real_call_is_caught(self):
        found = _scan_source(
            "from datetime import datetime\n"
            "\n"
            "def stamp(record):\n"
            "    record.sent_at = datetime.now()\n"
        )
        self.assertEqual(len(found), 1, f"the naive call was not reported: {found}")
        self.assertIn("probe.py:4", found[0])

    def test_a_comment_about_it_is_not(self):
        """The sentence explaining the fix must not be the thing that fails the build."""
        self.assertEqual(
            _scan_source(
                "from fullfinity.engine.base import *\n"
                "\n"
                "def stamp(record):\n"
                "    # utc_now(), because this was built from a naive datetime.now() and\n"
                "    # compared against a UTC column.\n"
                "    record.sent_at = utc_now()\n"
            ),
            [],
        )

    def test_a_docstring_about_it_is_not(self):
        self.assertEqual(
            _scan_source(
                "from fullfinity.engine.base import *\n"
                "\n"
                "def stamp(record):\n"
                '    """Stamps in UTC — never datetime.now(), which is local."""\n'
                "    record.sent_at = utc_now()\n"
            ),
            [],
        )

    def test_an_aliased_import_is_caught_too(self):
        """`from datetime import datetime as _dt` reads the same to Python and used to read
        as nothing at all here — which is how a campaign test scheduled on the local clock
        against a cron reading UTC, and failed only west of the runner."""
        found = _scan_source(
            "from datetime import datetime as _dt\n"
            "\n"
            "def stamp(record):\n"
            "    record.sent_at = _dt.now()\n"
        )
        self.assertEqual(len(found), 1, f"the aliased call was not reported: {found}")

    def test_a_module_alias_is_caught_too(self):
        found = _scan_source(
            "import datetime as dt\n"
            "\n"
            "def stamp(record):\n"
            "    record.sent_at = dt.datetime.now()\n"
        )
        self.assertEqual(len(found), 1, f"the module-aliased call was not reported: {found}")

    def test_an_unrelated_now_is_not_caught(self):
        """`.now()` on something that is not the datetime class is somebody else's method."""
        self.assertEqual(
            _scan_source(
                "def stamp(clock, record):\n"
                "    record.sent_at = clock.now()\n"
            ),
            [],
        )

    def test_a_calendar_question_is_not(self):
        """"What day is it" is a person's question, not the server's clock."""
        self.assertEqual(
            _scan_source(
                "from datetime import datetime\n"
                "\n"
                "def today():\n"
                "    return datetime.now().date()\n"
            ),
            [],
        )

    def test_the_line_exemption_still_works(self):
        """It is written as a comment — which the code-only scan blanks out."""
        self.assertEqual(
            _scan_source(
                "from datetime import datetime\n"
                "\n"
                "def local_clock():\n"
                "    # naive-datetime: local\n"
                "    return datetime.now()  # naive-datetime: local\n"
            ),
            [],
        )

    def test_an_unparseable_file_still_reports(self):
        """A gate that goes quiet on a file it cannot read is a gate you cannot trust."""
        found = _scan_source(
            "from datetime import datetime\n"
            "\n"
            "def broken(\n"
            "    record.sent_at = datetime.now()\n"
        )
        self.assertEqual(len(found), 1, f"the fallback scan reported nothing: {found}")


class TestTimestampCalls(TestCase):
    """`.timestamp()` reads a naive datetime as LOCAL time — the same skew, the other way.

    Fullfinity ID signed `int((now + ttl).timestamp())` with `now = utc_now()`, and on a
    +05:30 machine every token it issued was already expired. `epoch_seconds()` reads naive
    as UTC; a bare `.timestamp()` is flagged."""

    def test_a_bare_timestamp_is_caught(self):
        found = _scan_source(
            "from fullfinity.engine.base import *\n"
            "\n"
            "def token(record):\n"
            "    return {'exp': int(record.expires_at.timestamp())}\n"
        )
        self.assertEqual(len(found), 1, f"the .timestamp() call was not reported: {found}")
        self.assertIn("probe.py:4", found[0])
        self.assertIn("epoch_seconds", found[0])

    def test_fstring_text_is_not_code_but_its_expressions_are(self):
        """Since Python 3.12 an f-string's text is its own token, not a STRING — the gate
        once reported a message that merely NAMED `.timestamp()` (this file's own)."""
        found = _scan_source(
            "def message(dt):\n"
            "    note = f'use epoch_seconds, never .timestamp() — got {dt}'\n"
            "    return f'{note}: {dt.timestamp()}'\n"
        )
        self.assertEqual([v.split(": ", 1)[0] for v in found], ["fullfinity/modules/probe/models/probe.py:3"])

    def test_epoch_seconds_reads_naive_as_utc(self):
        from datetime import datetime, timezone

        from fullfinity.engine.utils import epoch_seconds

        naive = datetime(2026, 3, 1, 12, 0, 0)
        aware = naive.replace(tzinfo=timezone.utc)
        self.assertEqual(epoch_seconds(naive), 1772366400)
        self.assertEqual(epoch_seconds(aware), 1772366400)
