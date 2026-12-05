# SPDX-License-Identifier: Apache-2.0
"""A re-run of a commit on builds.fullfinity.dev shows as running, not as the attempt before it.

The page renders a commit from its final record once one exists. A re-run used to leave the
earlier attempt's final record in place, so a run whose runners were shut down went on reading
"Build failed" for the whole of the re-run that was passing.
"""
import importlib.util
import json
import os
import tempfile
from argparse import Namespace
from pathlib import Path

from fullfinity.engine.testing import TestCase

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))


def _status_module():
    spec = importlib.util.spec_from_file_location("builds_status", os.path.join(ROOT, "builds", "status", "status.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestStatusPageRerun(TestCase):
    def test_a_rerun_clears_the_earlier_attempts_result_and_keeps_its_preview(self):
        status = _status_module()
        with tempfile.TemporaryDirectory() as tmp:
            status.RUNS = Path(tmp) / "runs"
            run_dir = status.RUNS / "abc1234"
            run_dir.mkdir(parents=True)
            start = Namespace(sha="abc1234", ref="refs/heads/main", message_file=None, author="dev",
                              time="2026-12-02T06:05:33Z", log_url="https://ci/1")
            status._record_start(run_dir, start)
            (run_dir / "job-gates.json").write_text(json.dumps({"result": "failure"}))
            status._record_run(run_dir, Namespace(
                sha="abc1234", ref="refs/heads/main", message_file=None, author="dev",
                time="2026-12-02T06:05:33Z", jobs=json.dumps({"gates": {"result": "failure"}}),
                preview_url="https://abc1234.preview", roles=None, log_url="https://ci/1"))

            status._record_start(run_dir, start)  # the re-run begins
            runs = status._load_runs()
            self.assertEqual([(r["sha"], r["state"], r["jobs"]) for r in runs], [("abc1234", "running", {})])
            self.assertEqual(runs[0]["refs"], ["refs/heads/main"])

            status._record_run(run_dir, Namespace(
                sha="abc1234", ref="refs/heads/main", message_file=None, author="dev",
                time="2026-12-02T06:05:33Z", jobs=json.dumps({"gates": {"result": "success"}}),
                preview_url=None, roles=None, log_url="https://ci/2"))
            final = json.loads((run_dir / "run.json").read_text())
            self.assertEqual(final["jobs"], {"gates": "success"})
            self.assertEqual(final["preview_url"], "https://abc1234.preview")
