# SPDX-License-Identifier: Apache-2.0
"""Guard: a Form's title row must not be a dead copy of the record header.

Every Form record already shows its display name twice as chrome — in the breadcrumb and
in the record header beside the status badge. Both are rendered from the model's
``_name_field``. So an unlabelled field in the form BODY bound to that same field earns
its place only by being editable: it is where you type the record's name.

Rendered display-only instead — a ``display/`` widget (Text, Badge, …) or
``readonly: true`` — it shows the user a third copy of a string already on screen twice,
in a slot that looks like an input and isn't. It is pure noise, and it costs the form its
one editable title. That is what this test rejects.

The rule is deliberately narrow, and each half matters:

* ``nolabel: true`` — an unlabelled big field in the title slot IS the header repeated. A
  *labelled* readonly name field is different: the caption gives it meaning in context
  (ProductVariant's computed "Name" beside its image, a picking line's frozen "Product"),
  so those stay.
* bound to ``_name_field`` — a title row carrying some OTHER field is showing information
  the header does not (StockLedger leads with its product; the header shows the reference).

When a form has nothing editable to lead with, it needs no title row at all: the sales
order and invoice forms show their sequence number only in the header, and that is the
pattern to copy — see the "Backend Views & Forms" rules in CLAUDE.md and
docs/src/content/docs/views/form-views.md.

Scans statically (no DB) so it covers every module whether or not it is installed.
"""

import ast
import glob
import os

import yaml

import fullfinity
from fullfinity.engine.testing import TestCase

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))
SOURCE_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")

# Widgets that render a value and accept no input: app/src/components/ui/fields/display/.
# Anything here in the title slot is text the header already shows.
DISPLAY_ONLY_WIDGETS = frozenset({
    "Alert", "AreaChart", "Avatar", "Badge", "BarChart", "BoxedIcon", "Card", "ChartList",
    "CompactList", "Icon", "Image", "KeyValueList", "LinkedRecords", "ProgressBar",
    "Sparkline", "SummaryIndicator", "Tags", "Text", "Url", "WebsitePreview",
})

DEFAULT_NAME_FIELD = "name"


def _name_fields_by_model():
    """Map model class name -> its ``_name_field``, read straight from the source."""
    resolved = {}
    for root in SOURCE_ROOTS:
        for path in glob.glob(os.path.join(REPO_ROOT, root, "**", "*.py"), recursive=True):
            try:
                tree = ast.parse(open(path, encoding="utf-8").read())
            except Exception:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                for statement in node.body:
                    if (
                        isinstance(statement, ast.Assign)
                        and len(statement.targets) == 1
                        and isinstance(statement.targets[0], ast.Name)
                        and statement.targets[0].id == "_name_field"
                        and isinstance(statement.value, ast.Constant)
                    ):
                        resolved.setdefault(node.name, statement.value.value)
    return resolved


def _walk(nodes):
    for node in nodes or []:
        if isinstance(node, dict):
            yield node
            yield from _walk(node.get("content"))


def _offending_nodes(arch, name_field):
    """Field nodes in ``arch`` that repeat the header title without being editable."""
    offenders = []
    for node in _walk(arch):
        if node.get("type") != "field" or node.get("name") != name_field:
            continue
        properties = node.get("properties") or {}
        if not properties.get("nolabel"):
            continue
        if properties.get("widget") in DISPLAY_ONLY_WIDGETS or properties.get("readonly") is True:
            offenders.append(node)
    return offenders


class FormTitleNotDuplicatedTest(TestCase):
    async def test_no_form_repeats_its_header_title_readonly(self):
        name_fields = _name_fields_by_model()
        offenders = []
        for root in SOURCE_ROOTS:
            for path in glob.glob(os.path.join(REPO_ROOT, root, "**", "*.yaml"), recursive=True):
                try:
                    records = yaml.safe_load(open(path, encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(records, list):
                    continue
                for record in records:
                    if not isinstance(record, dict):
                        continue
                    if record.get("data_type") != "UiView" or record.get("type") != "Form":
                        continue
                    model, arch = record.get("model"), record.get("arch")
                    if not model or not isinstance(arch, list):
                        continue
                    name_field = name_fields.get(model, DEFAULT_NAME_FIELD)
                    for node in _offending_nodes(arch, name_field):
                        offenders.append(
                            f"{os.path.relpath(path, REPO_ROOT)}: {record.get('identifier')} "
                            f"({model}.{name_field}, widget="
                            f"{(node.get('properties') or {}).get('widget')})"
                        )
        self.assertEqual(
            offenders,
            [],
            "These Form views repeat the record header's title as an unlabelled, "
            "non-editable field. Make it editable (TextInput) if the name is the user's "
            "to set, otherwise drop the title row — the header already shows it:\n  "
            + "\n  ".join(offenders),
        )

    async def test_detector_flags_a_display_only_title(self):
        """Positive control: the sweep above is only worth its runtime if it still bites."""
        arch = [
            {"type": "row", "content": [
                {"type": "column", "span": 6, "content": [
                    {"type": "field", "name": "title",
                     "properties": {"widget": "Text", "nolabel": True, "size": "xl"}},
                ]},
            ]},
        ]
        self.assertEqual(len(_offending_nodes(arch, "title")), 1)

        arch[0]["content"][0]["content"][0]["properties"]["widget"] = "TextInput"
        self.assertEqual(_offending_nodes(arch, "title"), [])

        # readonly on an input widget is just as dead.
        arch[0]["content"][0]["content"][0]["properties"]["readonly"] = True
        self.assertEqual(len(_offending_nodes(arch, "title")), 1)

        # A labelled readonly name field is a different thing and stays allowed.
        del arch[0]["content"][0]["content"][0]["properties"]["nolabel"]
        self.assertEqual(_offending_nodes(arch, "title"), [])
