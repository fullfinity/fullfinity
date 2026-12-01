# SPDX-License-Identifier: Apache-2.0
"""Live-chat data migrations — hooks referenced by this module's schema-change ledger.

Each hook takes ``env``, is idempotent, and is a no-op where it does not apply, so it
replays safely once per database via the id clock.
"""

import logging

logger = logging.getLogger(__name__)


async def release_seeded_accent_to_follow_the_website_theme(env):
    """Free every widget that never chose an accent, so it wears the site's own.

    `color` was a stored setting with ``default="#1a1a1a"`` and the seeded website widget
    carried that same literal, so every existing row holds it. It is now an OVERRIDE, where
    blank means "use the page's --theme-primary" — and a stored value reads as a deliberate
    choice, which is exactly what kept the chat bubble near-black on a site whose buttons,
    links and header were the theme's green.

    Converting those to NULL is safe because the two states were indistinguishable before
    this change: near-black was the only accent the widget could have, so nobody could have
    set it to mean anything other than what the default already meant, and a site with no
    theme installed resolves --theme-primary to that same near-black. Any other colour is
    left alone — that one IS a choice somebody made.

    Idempotent: only rows still holding the old default are touched.
    """
    conn = env.conn
    result = await conn.execute(
        "UPDATE livechatchannel SET color = NULL WHERE lower(color) = '#1a1a1a'"
    )
    logger.info("Live chat accent released to follow the website theme (%s)", result)
