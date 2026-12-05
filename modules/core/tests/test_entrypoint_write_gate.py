# SPDX-License-Identifier: Apache-2.0
"""The image's entrypoint refuses to START a server on folders its user cannot write — and only that.

`check` only reads, and a Deploy build runs it on the repository's modules mounted read-only. The
gate refused it too, so every build failed at the check on a real server ("cannot write to
/app/custom_modules") while every unit test passed. The exemption is decided by the subcommand, so
no setting can turn the gate off for a server.
"""
import os
import re
import stat
import subprocess
import sys
import tempfile

from fullfinity.engine.testing import TestCase

_ENTRYPOINT = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "docker-entrypoint.sh")


def _gate_script(root):
    """The entrypoint's Python, with /app moved to `root`."""
    with open(_ENTRYPOINT) as fh:
        text = fh.read()
    body = re.search(r"<<'PY'\n(.*?)\nPY\n", text, re.S).group(1)
    return body.replace("/app/", f"{root}/").replace('"/app"', repr(root))


class TestEntrypointWriteGate(TestCase):
    def _run(self, *args):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(f"{root}/custom_modules")
            os.makedirs(f"{root}/filestore")
            os.chmod(f"{root}/custom_modules", stat.S_IRUSR | stat.S_IXUSR)
            try:
                return subprocess.run([sys.executable, "-", *args], input=_gate_script(root),
                                      capture_output=True, text=True, timeout=60,
                                      env={k: v for k, v in os.environ.items()
                                           # The interpreter's own library path: a Python
                                           # built as a shared library (a CI runner's tool
                                           # cache) cannot start without it.
                                           if k in ("PATH", "LD_LIBRARY_PATH", "PYTHONHOME")})
            finally:
                os.chmod(f"{root}/custom_modules", stat.S_IRWXU)

    def test_a_server_on_a_folder_it_cannot_write_is_refused(self):
        if os.getuid() == 0:
            self.skipTest("root can write anything; the gate is for the app's own user")
        for args in (["-c", "/app/config.yaml"], ["-c", "config.yaml", "-db", "x", "-i", "sales"],
                     ["-c", "config.yaml", "--module", "check"]):
            proc = self._run(*args)
            self.assertNotEqual(proc.returncode, 0, args)
            self.assertIn("cannot write to", proc.stderr)

    def test_check_runs_on_a_read_only_folder(self):
        if os.getuid() == 0:
            self.skipTest("root can write anything; the gate is for the app's own user")
        for args in (["-c", "config.yaml", "check", "--module", "acme"],
                     ["--config=config.yaml", "check"], ["-c", "/app/config.yaml", "check"]):
            proc = self._run(*args)
            self.assertEqual(proc.returncode, 0, f"{args}: {proc.stderr}")
