# SPDX-License-Identifier: Apache-2.0
"""Guard: a `File(public=True)` field is a deliberate act, and the list is pinned.

The filestore route serves a public attachment to anyone who names its id, with no session
and no signature — and attachment ids are sequential. So `public=True` means "every file
ever stored in this field is readable by the whole internet, by counting". That is right for
storefront images and nothing else, and nothing warns when it is wrong: the files serve, the
screens work, and the exposure is invisible until someone enumerates ids.

It shipped three times — executed contracts and signature images, work-order worksheet
documents (engineering drawings), and the documents of enrolled-only eLearning courses —
each declared public so a template could link `/filestore/view/<id>` without signing it.
The fix for that is a signed URL (`build_file_url`) issued after the page's own access
check, never a public field.

Adding a public File fails this test first, which forces a reviewer to confirm the content
is meant for anonymous visitors. Source-scanned so it covers every module on disk.
"""

import ast
import pathlib

from fullfinity.engine.testing import TestCase

SCAN_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")

# Content shown to anonymous website visitors by design. Format "<path>:<field>". Keep sorted.
PUBLIC_FILE_ALLOWLIST = {
    # An App Store listing's pictures: set only when a version is published, shown on its page.
    "custom/apps_store/models/app.py:icon",
    "custom/apps_store/models/app_screenshot.py:image",
    "custom/partner_program/models/partner_listing.py:logo",
    "fullfinity/modules/appointments/models/appointment_type.py:image",
    "fullfinity/modules/blog/models/blog_post.py:featured_image",
    # The company logo: what a website draws in its header when it has no logo of its own.
    "fullfinity/modules/core/models/company.py:image",
    "fullfinity/modules/elearning/models/course.py:image",
    "fullfinity/modules/events/models/event.py:image",
    "fullfinity/modules/ecommerce/models/ecommerce_category.py:image",
    "fullfinity/modules/ecommerce/models/ecommerce_category.py:og_image",
    "fullfinity/modules/ecommerce/models/product_ecommerce.py:image",
    "fullfinity/modules/ecommerce/models/product_ecommerce.py:website_og_image",
    "fullfinity/modules/ecommerce/models/product_variant_ecommerce.py:website_og_image",
    "fullfinity/modules/events/models/event_speaker.py:photo",
    "fullfinity/modules/product/models/product.py:image",
    "fullfinity/modules/product/models/product_variant.py:image",
    # The image a variant is shown with: its own `image`, else the product's — both public.
    "fullfinity/modules/product/models/product_variant.py:display_image",
    # Wizards that re-declare a product's image for display; the stored file is the product's.
    "fullfinity/modules/purchase/models/wizards/product_matrix.py:image",
    "fullfinity/modules/sales/models/wizards/product_configurator.py:image",
    # A site's brand, drawn on every page it serves.
    "fullfinity/modules/website/models/website.py:default_og_image",
    "fullfinity/modules/website/models/website.py:favicon",
    "fullfinity/modules/website/models/website.py:logo",
    "fullfinity/modules/website/models/website.py:logo_dark",
}


def _is_true(node):
    return isinstance(node, ast.Constant) and node.value is True


def _scan_public_files():
    found = set()
    for root in SCAN_ROOTS:
        root_path = pathlib.Path(root)
        if not root_path.is_dir():
            continue
        for path in root_path.rglob("*.py"):
            if "/tests/" in str(path):
                continue
            try:
                tree = ast.parse(path.read_text())
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)):
                    continue
                func = node.value.func
                name = (func.id if isinstance(func, ast.Name)
                        else func.attr if isinstance(func, ast.Attribute) else None)
                if name not in ("File", "Image"):
                    continue
                if not any(kw.arg == "public" and _is_true(kw.value) for kw in node.value.keywords):
                    continue
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        found.add(f"{path.as_posix()}:{target.id}")
    return found


class TestPublicFileAllowlist(TestCase):
    def test_public_file_fields_are_pinned(self):
        found = _scan_public_files()
        added = sorted(found - PUBLIC_FILE_ALLOWLIST)
        self.assertEqual(
            added,
            [],
            "these File fields are declared public=True: every file stored in them is served "
            "to anyone who names its (sequential) attachment id, no login. If the content is "
            "for anonymous website visitors, add it to PUBLIC_FILE_ALLOWLIST; otherwise drop "
            "public=True and link it with build_file_url(...) after an access check: "
            + ", ".join(added),
        )

    def test_allowlist_has_no_stale_entries(self):
        stale = sorted(PUBLIC_FILE_ALLOWLIST - _scan_public_files())
        self.assertEqual(stale, [], "no longer public — remove from the allowlist: " + ", ".join(stale))
