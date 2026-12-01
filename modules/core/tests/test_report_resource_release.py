# SPDX-License-Identifier: Apache-2.0
"""The report renderer's native state must be releasable while the process is healthy.

WeasyPrint's font configuration and parsed CSS are cffi handles whose destructors live in
libraries it `dlopen`s (`FcConfigDestroy` in fontconfig, `g_object_unref` in gobject).
Cached in module globals they otherwise survive to interpreter finalization, which unloads
those libraries in an order the garbage collector knows nothing about — the destructor then
calls into an unmapped page and the process dies with SIGSEGV *after* doing its job. That is
how a fully green test run used to exit 139 and read as a failed build.

So `release_pdf_resources()` is the contract these tests pin: it really drops the caches
(nothing native survives the call), it is safe to call repeatedly, and the renderer still
works afterwards — because the server calls it at exit and the test runner calls it while
the suite's results are already printed.
"""

import ast
from pathlib import Path

from fullfinity.engine.testing import TestCase
from fullfinity.engine import reports


class TestReportResourceRelease(TestCase):
    async def test_release_drops_every_cached_handle(self):
        reports.get_font_config()
        reports.get_report_css()
        reports._get_pdf_executor()
        self.assertIsNotNone(reports._font_config, "font config should be cached after use")

        reports.release_pdf_resources()

        self.assertIsNone(reports._font_config, "font config must not survive the release")
        self.assertIsNone(reports._report_css, "parsed report CSS must not survive the release")
        self.assertEqual(reports._css_cache, {}, "per-file CSS cache must not survive the release")
        self.assertIsNone(reports._pdf_executor, "the render worker must be joined and dropped")
        self.assertFalse(reports._warmed_up, "warm-up must be re-done against fresh state")

    async def test_release_is_idempotent_and_state_rebuilds(self):
        """It runs at exit and from the test runner, so a second call must be a no-op — and
        a process that keeps serving after one must still be able to render."""
        reports.get_font_config()
        reports.release_pdf_resources()
        reports.release_pdf_resources()

        self.assertIsNotNone(reports.get_font_config(), "font config must rebuild lazily")
        self.assertIsNotNone(reports.get_report_css(), "report CSS must rebuild lazily")
        self.assertIsNotNone(reports._get_pdf_executor(), "render worker must rebuild lazily")

    async def test_release_runs_at_interpreter_exit(self):
        """The server never calls it explicitly, so the atexit registration IS the fix for
        every process other than the test runner.

        Read from the source rather than from `atexit`, which exposes no registry: what must
        not silently disappear is the registration itself.
        """
        tree = ast.parse(Path(reports.__file__).read_text(encoding="utf-8"))
        registered = {
            node.args[0].id
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "register"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "atexit"
            and node.args
            and isinstance(node.args[0], ast.Name)
        }
        self.assertIn(
            "release_pdf_resources",
            registered,
            "engine/reports.py must keep registering release_pdf_resources with atexit — "
            "without it the renderer's cffi destructors run after their libraries are "
            "unloaded and the process segfaults at exit",
        )
