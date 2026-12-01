# SPDX-License-Identifier: Apache-2.0
"""No date reaches user-facing text in a fixed form.

A raw date in a message prints "2026-11-10"; `.strftime("%d %b %Y")` prints one order with
English month names; neither raises. Fifteen shipped — lock-date errors, booking
confirmations, backup notices, report subtitles. `readable_date` / `readable_datetime` /
`readable_date_range` write the reader's own form. Pinned both ways: the tree is clean,
and the scan can actually see each shape of the mistake (a scanner that matches nothing
looks identical to a clean tree).
"""

import os
import tempfile

import fullfinity
from fullfinity.engine.i18n_gate import scan_unlocalized_dates
from fullfinity.engine.locale_format import readable_date_range
from fullfinity.engine.context import format_locale_ctx
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))

SAMPLE = '''
from fullfinity.engine.base import *

def bad(self, lock, backup, start):
    t("Locked through {lock}.", lock=lock)                                  # 5 raw placeholder
    t("Posted on {when}.", when=self.posted_date)                           # 6 raw identifier
    t("Until {d}.", d=self.valid_until.strftime("%d %b %Y"))                # 7 strftime
    t("Taken {when}.", when=backup.created_date.isoformat() if backup else "-")  # 8 via a fallback
    raise UserError(f"Starts {start:%Y-%m-%d}")                             # 9 f-string spec
    audit(self, "Restored", f"Backup taken {backup.created_date or '-'}.")  # 10 sink + or

def good(self, lock, count):
    first = format_date_value(lock, "DD/MM/YYYY")
    t("Locked through {lock}.", lock=readable_date(lock))
    t("From {start}.", start=first)
    t("{count} items, {start}.", count=count, start=readable_datetime(self.start_date))
    t("Field {date_field} missing.", date_field=self.name)  # i18n: not-a-date
    logger.info(f"ran at {self.created_date}")
'''


class TestUnlocalizedDatesGate(TestCase):
    async def test_tree_is_clean(self):
        self.assertEqual(scan_unlocalized_dates(REPO_ROOT), {})

    async def test_sees_every_shape_and_spares_the_formatted(self):
        with tempfile.TemporaryDirectory() as root:
            folder = os.path.join(root, "fullfinity", "modules", "demo_mod", "models")
            os.makedirs(folder)
            with open(os.path.join(folder, "thing.py"), "w") as fh:
                fh.write(SAMPLE)
            found = scan_unlocalized_dates(root)
        lines = sorted({lineno for hits in found.values() for lineno, _problem in hits})
        self.assertEqual(lines, [5, 6, 7, 8, 9, 10])

    async def test_a_range_is_written_the_readers_way(self):
        from datetime import date

        shown = {}
        for tag in ("en_US", "de_DE"):
            token = format_locale_ctx.set(tag)
            try:
                shown[tag] = readable_date_range(date(2026, 1, 1), date(2026, 3, 31))
            finally:
                format_locale_ctx.reset(token)
        self.assertIn("Mar", shown["en_US"])
        self.assertIn("März", shown["de_DE"])
        self.assertNotIn(" to ", shown["en_US"])
