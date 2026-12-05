# SPDX-License-Identifier: Apache-2.0
"""Portal sections — the one declaration the portal's menu and its home page both read.

A module adds what a customer has with it (their servers, their accounts, their wishlist) by
overriding `portal_sections` on a `web` controller and appending `portal_section(...)` entries;
see `PortalController.portal_sections` for the keys. Kept here, outside the controller module,
so a contributing module imports a helper rather than another module's routes.
"""


def portal_section(*, key, group, label, url, icon="bi-circle", count=0, count_label=None,
                   always_visible=False, attention=None, sequence=100, card=True):
    """One portal section, with every key the menu and the home page read. Built through here
    so a contributor cannot leave one out — a missing key would only show as a card that never
    appears."""
    return {
        "key": key, "group": group, "label": label, "icon": icon, "url": url,
        "count": int(count or 0),
        "count_label": count_label if count_label is not None else str(int(count or 0)),
        "always_visible": bool(always_visible), "attention": list(attention or []),
        "sequence": sequence,
        # Whether an offered section also gets a card on the home page. A page that is about
        # the visitor rather than a list of their things (their settings) is a menu entry only.
        "card": bool(card),
    }


def section_is_offered(section: dict) -> bool:
    """THE rule for whether a section is offered — in the menu and as a home card alike:
    the visitor has something in it, or it says it is always there. Nothing else decides."""
    return bool(section["count"]) or section["always_visible"]
