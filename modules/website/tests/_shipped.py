# SPDX-License-Identifier: Apache-2.0
"""Which installed section templates are part of the SHIPPED product.

Some contracts describe what we hand to customers — a theme from the product tree must not
publish our brand as the customer's company name, must render something on a site nobody has
configured, must not fork the base's mega-menu vocabulary. A module outside the product tree
(`custom/` — our own fullfinity.com site and its theme, or a customer's own module) is a site
built for one brand with its content seeded alongside it, so those contracts do not describe
it. The static sibling of the mega-menu check already scans only `fullfinity/modules/website_*`;
this gives the database-level checks the same scope, from the record's own module path.
"""

import os

import fullfinity
from fullfinity.engine.base import get_model

_PRODUCT_ROOT = os.path.dirname(os.path.abspath(fullfinity.__file__))


def _in_product(path) -> bool:
    if not path:
        return False
    return os.path.commonpath([os.path.abspath(path), _PRODUCT_ROOT]) == _PRODUCT_ROOT


async def shipped_section_templates():
    """Every installed `WebsiteSectionTemplate` whose module lives in the product tree.

    A record with no source module (one created through the product, as tests do) counts:
    it is not someone else's site."""
    shipped_modules = {
        module.id for module in await get_model("Module").filter().all() if _in_product(module.path)
    }
    templates = await get_model("WebsiteSectionTemplate").filter().order_by("identifier ASC").all()
    return [t for t in templates if t.source_module_id is None or t.source_module_id in shipped_modules]
