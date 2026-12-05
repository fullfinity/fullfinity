# SPDX-License-Identifier: Apache-2.0
"""Every background RUNNER must mark itself as a system context.

`env.active_company_ids` is the company switcher's selection, so an empty one is ambiguous:
for a user it means "allowed no companies" (read nothing), for background work it means "no
selection applies" (read across companies). `system_context()` disambiguates — and it is
consulted ONLY in the empty-selection branch, so it can never widen a scoped read.

The marker belongs at the RUNNER, not on each function: `system_ctx` is a ContextVar, so
wrapping the job-execution block covers everything the job calls. That makes the surface
tiny — the runners pinned below — and means module code never writes it.

It also makes forgetting cheap and silent: a background runner without the marker attributes
a bot user, looks exactly like a user allowed no companies, and reads NOTHING. Its jobs then
do nothing, successfully. This test exists because that is invisible at runtime — the suite
never executes the scheduler, so a missing marker would ship unnoticed.

ADDING A BACKGROUND RUNNER? Wrap its execution block in `system_context()` and add it here.
"""

import ast
import os

from fullfinity.engine.testing import TestCase

_ENGINE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "engine"))

# (file, function) whose body must execute app code inside `system_context()`.
_BACKGROUND_RUNNERS = [
    ("scheduler.py", "_queue_due_crons"),     # sweeps for due jobs as the bot user
    # A queued job runs in the context it was queued in (engine/jobs.py `_flags`): a scheduled
    # run is queued as the system (`queue_cron_run`), which test_background_jobs pins by running
    # one and reading the context from inside its method.
    ("automation_dispatch.py", "_fire"),      # runs a rule's actions, optionally as System
]


def _function_node(path, func_name):
    tree = ast.parse(open(path).read())
    for node in ast.walk(tree):
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and node.name == func_name:
            return node
    return None


def _uses_system_context(func_node):
    """True when the function has a `with ... system_context() ...` block."""
    for node in ast.walk(func_node):
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                call = item.context_expr
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Name):
                    if call.func.id == "system_context":
                        return True
    return False


class BackgroundRunnerContextTest(TestCase):
    async def test_every_background_runner_marks_itself_as_system(self):
        missing = []
        for filename, func_name in _BACKGROUND_RUNNERS:
            path = os.path.join(_ENGINE_DIR, filename)
            assert os.path.exists(path), f"{filename} not found — update this test"
            func = _function_node(path, func_name)
            if func is None:
                missing.append(f"{filename}:{func_name} — function not found (renamed?)")
                continue
            if not _uses_system_context(func):
                missing.append(
                    f"{filename}:{func_name} — no system_context() block; its jobs would read "
                    f"nothing and silently do nothing"
                )

        assert not missing, "background runners not marked as system contexts:\n  " + "\n  ".join(missing)

    async def test_system_context_only_affects_an_empty_selection(self):
        """The safety property: the marker must not widen a scoped read.

        A background job triggered inside a user's request (an automation, say) still runs
        under that user's selection. If `system_context` lifted the filter outright it would
        be a cross-company leak; it must only decide how an EMPTY selection is read.
        """
        from fullfinity.engine.base import env_ctx, get_model
        from fullfinity.engine.models import system_context

        Company = get_model("Company")
        Contact = get_model("Contact")
        company_a = await Company.create(name="Runner Ctx A")
        company_b = await Company.create(name="Runner Ctx B")
        contact_a = await Contact.create(name="Runner Ctx Contact A", company=company_a.id)
        contact_b = await Contact.create(name="Runner Ctx Contact B", company=company_b.id)

        env = env_ctx.get()
        original = env.active_company_ids
        try:
            env.active_company_ids = [company_a.id]
            with system_context():
                rows = await Contact.filter(id__in=[contact_a.id, contact_b.id]).all()
                names = sorted(r.name for r in rows)
        finally:
            env.active_company_ids = original

        assert names == ["Runner Ctx Contact A"], (
            f"system_context must not widen a non-empty selection — got {names}, which means "
            f"a background job running inside a request could read other companies' data"
        )
