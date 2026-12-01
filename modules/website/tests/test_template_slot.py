# SPDX-License-Identifier: Apache-2.0
"""A section template declares what it can be USED as, and every picker asks it.

Chrome and a page band are rendered by different paths: chrome is compiled with the shared
behaviour macros prepended (`chrome_nav_links`, `chrome_social`) and a chrome render context,
a page section is not. So offering a footer in the "Add Section" palette produced a card
reading "Preview error: 'chrome_nav_links' is undefined", and adding one would have placed a
template on a page that cannot render it.

`slot` is that declaration. It replaced three pickers each keying on `category` — the
palette's GROUPING, and a closed Selection no third-party template can add a value to, so a
theme or app shipping its own chrome had no way to be listed.

Run with:
    ./fullfinity-server -c config.yaml test --module website -k TemplateSlot
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

# What the chrome pickers and the renderer treat as site chrome.
CHROME_SLOTS = ("Header", "Footer", "Navigation")


class TestTemplateSlot(TestCase):
    async def test_chrome_never_reaches_the_add_section_palette(self):
        """The palette offers page sections; chrome is chosen in the website's settings.

        Asserted over every installed template — base module and every theme pack — because
        the failure is per-record: one header shipped without a slot is one broken card in
        the picker, and the other twenty rendering fine is what hides it.
        """
        Template = get_model("WebsiteSectionTemplate")
        chrome = await Template.filter(slot__in=list(CHROME_SLOTS)).all()
        self.assertTrue(chrome, "no chrome templates installed — the check would pass vacuously")

        # This is the palette's own rule (PageBuilder: not locked, and slot Page/unset).
        addable = [t for t in chrome if not t.locked and t.slot in (None, "", "Page")]
        self.assertEqual(
            [], addable,
            "chrome templates would be offered as page sections: "
            + ", ".join(sorted(t.identifier for t in addable)),
        )

    async def test_a_template_that_says_nothing_is_a_page_section(self):
        """The default has to be the common case, or every third-party section needs a note.

        A module or theme shipping an ordinary band should appear in the palette for writing
        no annotation at all; only chrome is unusual enough to declare itself.
        """
        Template = get_model("WebsiteSectionTemplate")
        created = await Template.create(
            name="Third Party Band",
            identifier="third_party_band_slot_probe",
            category="Custom",
            template="<section>hi</section>",
        )
        self.assertEqual(created[0].slot, "Page")

    async def test_every_chrome_template_declares_its_slot(self):
        """The inverse: a header that forgot `slot` is invisible to the chrome picker.

        Keyed off the template's own identifier prefix rather than its category, so the check
        does not lean on the same field `slot` exists to stop being overloaded.
        """
        Template = get_model("WebsiteSectionTemplate")
        undeclared = []
        for template in await Template.filter().all():
            identifier = template.identifier or ""
            looks_like_chrome = (
                identifier.startswith("header") or identifier.startswith("footer")
                or identifier.startswith("mega_menu")
            )
            if looks_like_chrome and template.slot not in CHROME_SLOTS:
                undeclared.append(f"{identifier} (slot={template.slot!r})")

        self.assertEqual(
            [], sorted(undeclared),
            "chrome templates missing a slot — they will not appear in the header/footer picker",
        )
