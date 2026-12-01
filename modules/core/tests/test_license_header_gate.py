# SPDX-License-Identifier: Apache-2.0
"""The per-file license-header gate and its stamper.

A file's licence follows the DIRECTORY it lives in (see license_gate's scope table), so the
two ways to get it wrong are a missing notice and a notice belonging to another scope — the
second of which shipped, six times, because the stamper used to refuse every file that
already carried any SPDX tag and told the reader to run it anyway.

What is pinned here: the shipped repo is clean; the stamper inserts a missing header; it
retags one of OUR tags left over from another scope; and it still refuses to rewrite a
genuinely third-party notice, because relicensing someone else's file is not a formatting
fix. Static — a throwaway tree, never a probe file inside the real one.

Run: ./fullfinity-server -c config.yaml test --module core -k license_header_gate
"""

import os
import tempfile

import fullfinity
from fullfinity.engine import license_gate as gate
from fullfinity.engine.testing import TestCase

THIRD_PARTY = "# SPDX-License-Identifier: MIT\n\"\"\"Vendored.\"\"\"\n"


def _repo_root():
    # .../fullfinity/__init__.py -> .../fullfinity -> repo root
    return os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


def _tree(root, files):
    """Write {repo-relative path: source} into a throwaway root."""
    for rel, source in files.items():
        full = os.path.join(root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as handle:
            handle.write(source)


def _read(root, rel):
    with open(os.path.join(root, rel), encoding="utf-8") as handle:
        return handle.read()


class LicenseHeaderGateTest(TestCase):
    async def test_the_shipped_repo_carries_its_headers(self):
        self.assertEqual(gate.check_license_headers(_repo_root()), [])

    async def test_a_tag_from_another_scope_is_reported_as_wrong_not_missing(self):
        """The distinction matters: 'missing' and 'wrong' have different remedies, and the
        gate's job is to say which one the reader is looking at."""
        with tempfile.TemporaryDirectory() as root:
            _tree(root, {
                "fullfinity/engine/probe/mistagged.py":
                    "# Copyright (C) 2026 Fullfinity Inc. All rights reserved.\n"
                    "# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise\n",
                "fullfinity/engine/probe/bare.py": '"""No notice at all."""\n',
            })
            violations = gate.check_license_headers(root)

        self.assertEqual(len(violations), 2)
        self.assertTrue(any("mistagged.py: carries a different SPDX" in v for v in violations))
        self.assertTrue(any("bare.py: missing license header" in v for v in violations))

    async def test_the_stamper_retags_our_own_tag_from_another_scope(self):
        """The case that shipped: engine files carrying the enterprise tag. Only the tag line
        changes — the copyright line and the body are the file, not the notice."""
        with tempfile.TemporaryDirectory() as root:
            rel = "fullfinity/engine/probe/mistagged.py"
            _tree(root, {rel:
                "# Copyright (C) 2026 Fullfinity Inc. All rights reserved.\n"
                "# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise\n"
                '"""The body."""\n'
            })
            stamped, retagged, _skipped, foreign = gate.apply_license_headers(root)
            after = _read(root, rel)

            self.assertEqual((stamped, retagged, foreign), ([], [rel], []))
            self.assertIn("# SPDX-License-Identifier: LicenseRef-Fullfinity-Engine", after)
            self.assertNotIn("LicenseRef-Fullfinity-Enterprise", after)
            self.assertEqual(after.count("SPDX-License-Identifier:"), 1, "two notices, one file")
            self.assertIn('"""The body."""', after)
            self.assertEqual(gate.check_license_headers(root), [], "the gate is now clean")

    async def test_an_open_source_file_wrongly_marked_proprietary_is_corrected_too(self):
        """The dangerous direction — a proprietary tag on an Apache-2.0 module — is the same
        mistake and gets the same fix."""
        with tempfile.TemporaryDirectory() as root:
            rel = "fullfinity/modules/probe/models/thing.py"
            _tree(root, {rel: "# SPDX-License-Identifier: LicenseRef-Fullfinity-Engine\n"})
            _stamped, retagged, _skipped, _foreign = gate.apply_license_headers(root)

            self.assertEqual(retagged, [rel])
            self.assertIn("# SPDX-License-Identifier: Apache-2.0", _read(root, rel))

    async def test_a_third_party_notice_is_never_rewritten(self):
        """Retagging someone else's file would be relicensing it. Reported for a human — even
        under a proprietary scope, where `Apache-2.0` is ALSO one of our own tags elsewhere and
        so cannot be assumed to be ours here."""
        with tempfile.TemporaryDirectory() as root:
            mit = "fullfinity/engine/probe/vendored.py"
            apache = "fullfinity/enterprise/probe/vendored.py"
            _tree(root, {mit: THIRD_PARTY, apache: "# SPDX-License-Identifier: Apache-2.0\n"})
            stamped, retagged, _skipped, foreign = gate.apply_license_headers(root)

            self.assertEqual((stamped, retagged), ([], []))
            self.assertEqual(sorted(foreign), sorted([mit, apache]))
            self.assertEqual(_read(root, mit), THIRD_PARTY, "the file was modified")

    async def test_stamping_a_bare_file_is_idempotent(self):
        with tempfile.TemporaryDirectory() as root:
            rel = "fullfinity/engine/probe/bare.py"
            _tree(root, {rel: '"""No notice."""\n'})

            stamped, retagged, _skipped, _foreign = gate.apply_license_headers(root)
            self.assertEqual((stamped, retagged), ([rel], []))

            _stamped2, retagged2, skipped2, _foreign2 = gate.apply_license_headers(root)
            self.assertEqual((retagged2, skipped2), ([], [rel]))
            self.assertEqual(_read(root, rel).count("SPDX-License-Identifier:"), 1)

    async def test_a_shebang_stays_on_the_first_line(self):
        with tempfile.TemporaryDirectory() as root:
            rel = "fullfinity/engine/probe/script.py"
            _tree(root, {rel: "#!/usr/bin/env python3\nprint('hi')\n"})
            gate.apply_license_headers(root)
            after = _read(root, rel).split("\n")

            self.assertEqual(after[0], "#!/usr/bin/env python3")
            self.assertIn("LicenseRef-Fullfinity-Engine", after[2])
