# SPDX-License-Identifier: Apache-2.0
"""Every workflow that runs the CLI passes it a config file.

`fullfinity-server` and `fullfinity-translate` refuse to start without `-c`. A workflow that
forgets it fails only when that workflow runs, and the release workflow runs once per release,
after Prepare release has spent over an hour translating. That is how 0.9.0's first Release run
died at its first check. So every invocation in `.github/workflows/` is checked here instead.
"""
import os
import re

from fullfinity.engine.testing import TestCase

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")
_CALL = re.compile(r"\./fullfinity-(server|translate)\b(.*)")
_CONFIG = re.compile(r"(^|\s)(-c|--config)(\s|=)")


def missing_config(text: str) -> list[int]:
    """Line numbers of CLI calls with no `-c`/`--config`, ignoring comments."""
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        code = line.split("#", 1)[0] if line.lstrip().startswith("#") else line
        match = _CALL.search(code)
        if match and not _CONFIG.search(match.group(2)):
            found.append(number)
    return found


class TestWorkflowCliConfig(TestCase):
    def test_the_rule_reads_calls_and_skips_comments(self):
        self.assertEqual(missing_config("  run: ./fullfinity-server check --only views"), [1])
        self.assertEqual(missing_config("  run: ./fullfinity-server -c config.yaml check"), [])
        self.assertEqual(missing_config("  ./fullfinity-translate --config=config.yaml x"), [])
        self.assertEqual(missing_config("  # run `./fullfinity-server release-version`"), [])

    def test_every_workflow_call_passes_a_config(self):
        offenders = []
        for name in sorted(os.listdir(WORKFLOWS)):
            if not name.endswith((".yml", ".yaml")):
                continue
            with open(os.path.join(WORKFLOWS, name), encoding="utf-8") as fh:
                offenders += [f".github/workflows/{name}:{n}" for n in missing_config(fh.read())]
        self.assertEqual(offenders, [], "These CLI calls have no `-c config.yaml`, so the "
                         "workflow fails when it reaches them:\n  " + "\n  ".join(offenders))


class TestTagWorkflowsAreDispatched(TestCase):
    """Every workflow that runs on a tag push or a release is also started by another workflow.

    Release tags are pushed by prepare-release with GITHUB_TOKEN, and GitHub starts no workflow
    for an event that token raises. A workflow relying on `on: push: tags` alone therefore never
    runs for a release, and nothing reports it: v0.9.1 shipped while the public mirror stayed on
    v0.9.0. A `release: published` trigger has the same hole, since release.yml
    publishes with it. Such a workflow must be started with `gh workflow run <file>`.
    """

    def test_every_tag_workflow_is_dispatched(self):
        import yaml

        texts = {}
        for name in sorted(os.listdir(WORKFLOWS)):
            if name.endswith((".yml", ".yaml")):
                with open(os.path.join(WORKFLOWS, name), encoding="utf-8") as fh:
                    texts[name] = fh.read()
        scripts_dir = os.path.join(os.path.dirname(WORKFLOWS), "scripts")
        scripts = {}
        if os.path.isdir(scripts_dir):
            for name in sorted(os.listdir(scripts_dir)):
                with open(os.path.join(scripts_dir, name), encoding="utf-8") as fh:
                    scripts[name] = fh.read()
        undispatched = []
        for name, text in texts.items():
            # PyYAML reads the bare key `on:` as the boolean True.
            triggers = yaml.safe_load(text).get(True) or {}
            if not isinstance(triggers, dict):
                continue
            push = triggers.get("push")
            on_tag = isinstance(push, dict) and bool(push.get("tags"))
            # A release GITHUB_TOKEN publishes raises no `release` event either.
            if not (on_tag or "release" in triggers):
                continue
            started = re.compile(r"gh\s+workflow\s+run\s+" + re.escape(name) + r"\b")
            # A workflow may start it through a script it runs (.github/scripts/tag-release.sh).
            if not any(started.search(other) for o, other in texts.items() if o != name) and \
                    not any(started.search(script) for script in scripts.values()):
                undispatched.append(name)
        self.assertEqual(undispatched, [], "These workflows run only on a tag push, which never "
                         "happens for a tag prepare-release pushes; start them with `gh workflow "
                         "run` from the release:\n  " + "\n  ".join(undispatched))
