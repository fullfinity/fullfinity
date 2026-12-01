# SPDX-License-Identifier: Apache-2.0
"""One Python version, written once — `.python-version` — and every consumer pinned to it.

The version used to be written in eleven places: three Dockerfiles, eight CI steps, the ruff
target and the pyright config. They had already drifted (lint and typecheck ran 3.10, the gates
and the image 3.12) and nothing noticed, because a mismatch raises nothing: the typecheck job's
`pip install -r requirements.txt || true` quietly failed on 3.10 for every pin without a 3.10
wheel. Then the dev machine's OS moved to 3.14 and nothing could run locally at all.

CI reads the file directly (`python-version-file`). A Dockerfile `FROM` cannot read a file, so
its `ARG PYTHON_VERSION` default is compared here; the ruff target and pyright version likewise.
"""

import os
import re

import fullfinity
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))

DOCKERFILES = ("Dockerfile", "deploy_agent/Dockerfile", "fx_service/Dockerfile")
WORKFLOW_DIR = ".github/workflows"


def _read(rel):
    with open(os.path.join(REPO_ROOT, rel), encoding="utf-8") as fh:
        return fh.read()


class TestPythonVersionSingleSource(TestCase):
    @property
    def version(self):
        version = _read(".python-version").strip()
        self.assertTrue(re.fullmatch(r"3\.\d+", version), ".python-version must be a bare MAJOR.MINOR")
        return version

    async def test_dockerfiles_default_to_it_and_never_hardcode(self):
        for rel in DOCKERFILES:
            text = _read(rel)
            self.assertIn(
                f"ARG PYTHON_VERSION={self.version}\n", text,
                f"{rel}: ARG PYTHON_VERSION default must equal .python-version ({self.version})",
            )
            for line in re.findall(r"^FROM\s+python:\S+", text, re.M):
                self.assertIn("${PYTHON_VERSION}", line, f"{rel}: {line!r} hardcodes the Python version")

    async def test_workflows_read_the_file(self):
        wf_dir = os.path.join(REPO_ROOT, WORKFLOW_DIR)
        files = sorted(f for f in os.listdir(wf_dir) if f.endswith((".yml", ".yaml")))
        self.assertTrue(files, "no workflows found — the scan would pass vacuously")
        for name in files:
            text = _read(os.path.join(WORKFLOW_DIR, name))
            self.assertIsNone(
                re.search(r"(?m)^\s*python-version:", text), f"{name}: use `python-version-file: .python-version`",
            )

    async def test_tooling_targets_match(self):
        major, minor = self.version.split(".")
        pyproject = _read("pyproject.toml")
        self.assertIn(f'target-version = "py{major}{minor}"', pyproject, "pyproject ruff target-version")
        self.assertIn(f'requires-python = ">={self.version}"', pyproject, "pyproject requires-python")
        self.assertIn(f'"pythonVersion": "{self.version}"', _read("pyrightconfig.json"), "pyrightconfig pythonVersion")

    async def test_gate_sees_a_drifted_file(self):
        # A matcher that quietly matches nothing looks identical to a clean tree.
        drifted = "ARG PYTHON_VERSION=3.12\nFROM python:3.12-slim\n"
        self.assertNotIn(f"ARG PYTHON_VERSION={self.version}\n", drifted)
        self.assertNotIn("${PYTHON_VERSION}", re.findall(r"^FROM\s+python:\S+", drifted, re.M)[0])
        self.assertIsNotNone(re.search(r"(?m)^\s*python-version:", '      - uses: x\n        with:\n          python-version: "3.12"\n'))
