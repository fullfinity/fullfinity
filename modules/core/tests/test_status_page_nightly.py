# SPDX-License-Identifier: Apache-2.0
"""builds.fullfinity.dev shows the checks that run on their own schedule — the bridge crawl, the
Deploy boot, the customer journeys — beside each push's CI, so one page answers "is main good?"
(#383) — after the commits, before the releases, naming only each check, with no link to its run (#389). Each records its latest run with `status.py check`; a split check is done once every part
has recorded; the journeys' output is never published (they drive our own hosting)."""
import importlib.util
import json
import os
import tempfile
from argparse import Namespace
from pathlib import Path

from fullfinity.engine.testing import TestCase

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))


def _status(tmp):
    spec = importlib.util.spec_from_file_location("builds_status_nightly",
                                                  os.path.join(ROOT, "builds", "status", "status.py"))
    status = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(status)
    status.ROOT = Path(tmp)
    status.RUNS, status.SITE, status.CHECKS_DIR = Path(tmp) / "runs", Path(tmp) / "site", Path(tmp) / "checks"
    return status


def _check(status, name, result, part="", url="https://ci/run/1", log=None, sha="abc12345def"):
    status.record_check(Namespace(name=name, sha=sha, result=result, part=part, url=url, log=log))
    return json.loads((status.CHECKS_DIR / f"{name}.json").read_text())


class TestStatusPageNightlyChecks(TestCase):
    def test_a_split_check_is_done_once_every_part_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            status = _status(tmp)
            _check(status, "bridge-crawl", "running", "1/2")
            record = _check(status, "bridge-crawl", "success", "1/2")
            self.assertEqual(status._check_result(record), "running")
            log = Path(tmp) / "shard2.log"
            log.write_text("crawling sale_stock\nFAILED sale_stock: Salesperson cannot confirm the order\n")
            record = _check(status, "bridge-crawl", "failure", "2/2", log=str(log))
            self.assertEqual(status._check_result(record), "failure")
            page = (status.SITE / "index.html").read_text()
            self.assertIn("Nightly checks", page)
            self.assertIn("Salesperson cannot confirm the order", page)
            self.assertIn("part 2 of 2", page)

    def test_a_new_run_replaces_the_one_before(self):
        with tempfile.TemporaryDirectory() as tmp:
            status = _status(tmp)
            _check(status, "deploy-boot", "failure", url="https://ci/run/1")
            record = _check(status, "deploy-boot", "success", url="https://ci/run/2", sha="fedcba987")
            self.assertEqual((record["sha"], status._check_result(record)), ("fedcba987", "success"))

    def test_the_journeys_output_is_never_published(self):
        with tempfile.TemporaryDirectory() as tmp:
            status = _status(tmp)
            log = Path(tmp) / "journey.log"
            log.write_text("hub ffj123.hub.example: Stripe customer cus_secret refused\n")
            record = _check(status, "journeys", "failure", log=str(log))
            self.assertNotIn("log", record["parts"]["all"])
            page = (status.SITE / "index.html").read_text()
            self.assertIn("Customer journeys", page)
            self.assertNotIn("cus_secret", page)

    def test_a_check_with_no_run_yet_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            status = _status(tmp)
            status.render()
            page = (status.SITE / "index.html").read_text()
            for label in ("Bridge crawl", "Deploy boot", "Customer journeys"):
                self.assertIn(label, page)

    def test_the_checks_sit_between_commits_and_releases_without_describing_the_pipeline(self):
        """The page is public: a check shows its name and its run, not how our pipeline works."""
        with tempfile.TemporaryDirectory() as tmp:
            status = _status(tmp)
            _check(status, "deploy-boot", "success")
            page = (status.SITE / "index.html").read_text()
            commits, checks, releases = (page.index(f"<h2>{h}</h2>")
                                         for h in ("Commits", "Nightly checks", "Releases"))
            self.assertLess(commits, checks)
            self.assertLess(checks, releases)
            for internal in ("first-boot setup", "narrow install", "on real servers", "No run recorded yet",
                             "Full log", "https://ci/run/1"):
                self.assertNotIn(internal, page)

    def test_an_unknown_check_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            status = _status(tmp)
            with self.assertRaises(SystemExit):
                _check(status, "smoke", "success")
