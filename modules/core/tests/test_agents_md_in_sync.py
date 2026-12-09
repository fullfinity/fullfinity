# SPDX-License-Identifier: Apache-2.0
"""The deploy folder's AGENTS.md carries the module rules exactly as MODULE_RULES.md states them.

MODULE_RULES.md is their one source (our CLAUDE.md and the deploy CLAUDE.md import it). AGENTS.md
needs a copy because the assistants that read it do not follow imports, and a copy edited on
either side would drift with no error — so the copy is generated, and this fails when it is stale.
"""

import os
import subprocess
import sys

from fullfinity.engine.testing import TestCase


class TestAgentsMdInSync(TestCase):
    async def test_the_copy_matches_its_source(self):
        script = os.path.join("scripts", "gen_agents_md.py")
        proc = subprocess.run([sys.executable, script, "--check"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
