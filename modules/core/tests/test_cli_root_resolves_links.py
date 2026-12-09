# SPDX-License-Identifier: Apache-2.0
"""The `fullfinity` command finds the product's files through the link it is run by.

The image runs the CLI as `/usr/local/bin/fullfinity`, a link to `/app/fullfinity-server`. Its
gates located the product's own files beside the script, computed with `abspath`, which does not
follow a link — so in the image every gate looked under `/usr/local/bin`. Gates needing a product
file failed on every module developer's correct code; gates that walk the product's modules found
none and passed having compared nothing. It was written out 40 times, so it is one constant now.
"""

import os
import re

from fullfinity.engine.testing import TestCase

SCRIPT = "fullfinity-server"


class TestCliRootResolvesLinks(TestCase):
    async def test_one_root_resolved_through_links(self):
        with open(SCRIPT, encoding="utf-8") as fh:
            source = fh.read()
        self.assertTrue(
            "REPO_ROOT = os.path.dirname(os.path.realpath(__file__))" in source,
            f"{SCRIPT} must define REPO_ROOT from os.path.realpath(__file__).",
        )
        self.assertEqual(
            re.findall(r"os\.path\.\w+\(__file__\)", source),
            ["os.path.realpath(__file__)"],
            "Find the product's files through REPO_ROOT; a second computation of the script's "
            "folder drifts from it, and `abspath` does not follow the link the image runs.",
        )

    async def test_the_root_holds_the_product(self):
        root = os.path.dirname(os.path.realpath(SCRIPT))
        self.assertTrue(os.path.isdir(os.path.join(root, "fullfinity", "modules", "core")))
