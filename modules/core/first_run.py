# SPDX-License-Identifier: Apache-2.0
"""Whether a database's first-run setup screen is still waiting for its administrator.

One `params` row holds it, written in one shape by the functions here — by
`create_database` when a database is made, and by `IndustryPreset` when the administrator
finishes or skips the screen. A database created before the screen existed has no row, so
the screen never appears on it.

The row says the screen was OFFERED; whether it is still wanted is derived. The screen's
question is "which apps does this business run on", so once any app is installed — by this
screen, from Apps, or from the command line — it has been answered, and the screen does not
appear. That is what lets every new database be marked, demo or not: one someone is trying
out opens on it (and the industry's apps bring their demo data with them), while one a script
built with its apps already installed — the help screenshots, `--install` at creation — never
shows it.
"""
import json

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.middleware import get_param, set_param

SETUP_PARAM = "first_run_setup"


async def read_setup_state() -> dict:
    """The stored first-run state — `{}` when this database never had a first run."""
    raw = await get_param(SETUP_PARAM)
    try:
        state = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        state = {}
    return state if isinstance(state, dict) else {}


async def write_setup_state(state: dict):
    await set_param(SETUP_PARAM, json.dumps(state))


async def mark_setup_pending(preselect=None):
    """Called once, while a database is created: its administrator's first visit opens the
    setup screen, with `preselect` (an industry preset's identifier) already chosen when the
    customer was asked before the database existed — on a signup page."""
    await write_setup_state({"pending": True, "preselect": preselect or None})


async def any_app_installed() -> bool:
    """Is an app — something a user opens from the launcher — installed? The modules every
    database carries (core, portal, the integrations catalog) are not apps, so a fresh database
    answers no."""
    with elevate():
        return await get_model("Module").filter(application=True, state="Installed").exists()


async def setup_pending() -> bool:
    """Should the setup screen open? Offered at creation, not finished or skipped, and no app
    installed by any other route in the meantime."""
    if not (await read_setup_state()).get("pending"):
        return False
    return not await any_app_installed()
