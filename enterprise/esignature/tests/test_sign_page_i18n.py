# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The signing page speaks the signer's language.

The page a signer opens is an island whose every word ("Sign & Finish", "Decline", "Verify
your email") was a hard-coded English literal: nothing extracted them, so no catalogue held
them and the page stayed English in every language. They now go through the framework's
`t()`, and the page ships their translations — read from the island source itself, so the
strings the page sends and the strings the island asks for are one list.

Run with:
    ./fullfinity-server -c config.yaml test --module esignature -k test_sign_page_i18n
"""
from pathlib import Path

from fullfinity.engine.testing import TestCase
from fullfinity.engine.translation import extract_module_strings

MODULE_DIR = Path(__file__).resolve().parents[1]


class SignPageTranslationTest(TestCase):
    async def test_island_labels_reach_the_catalogue(self):
        strings = extract_module_strings(MODULE_DIR)
        for label in ("Sign & Finish", "Decline", "Verify your email", "Save Layout", "Draw", "Type"):
            self.assertIn(label, strings, f"{label!r} is not extracted from the signing page")

    async def test_page_ships_the_island_translations(self):
        from fullfinity.enterprise.esignature.routes import sign

        self.assertIn("Sign & Finish", sign._ISLAND_STRINGS)
        response = sign._render_page({"mode": "closed", "title": "NDA", "state": "Expired"}, "NDA")
        self.assertIn("window.__ffTranslations", response.body.decode())
