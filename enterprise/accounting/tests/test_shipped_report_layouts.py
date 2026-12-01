# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Every shipped financial report draws each total once, after what it totals.

Two layout mistakes render without any error, and both shipped in the statutory balance
sheets:

* a section header with `show_total: true` next to an explicit Formula "Total ..." line for
  the same sum: the section is totalled twice, under two different labels;
* a total line whose `sequence` puts it before the lines it adds up ("Total assets" drawn above
  the Assets section), or two sibling lines sharing a `sequence`, which leaves their order to
  the database.

This reads the shipped report data, so it pins every module's reports, not only the ones a
test happens to render.

Run with:
    ./fullfinity-server -c config.yaml test --module accounting -k shipped_report_layouts
"""
import glob
import os
import re

import yaml

from fullfinity.engine.testing import TestCase

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _shipped_reports():
    """{report identifier: [line dicts]} from every module's data files."""
    reports = {}
    for path in sorted(glob.glob(os.path.join(_ROOT, "*", "*", "data", "*.yaml"))):
        with open(path) as fh:
            text = fh.read()
        if "data_type: FinancialReportLine" not in text:
            continue
        for record in yaml.safe_load(text) or []:
            if isinstance(record, dict) and record.get("data_type") == "FinancialReportLine":
                record = dict(record, _file=os.path.relpath(path, _ROOT))
                reports.setdefault(record["report"], []).append(record)
    return reports


def _layout_problems(lines):
    problems = []
    by_id = {line["identifier"]: line for line in lines}
    by_code = {line["code"]: line for line in lines if line.get("code")}
    children = {}
    for line in lines:
        children.setdefault(line.get("parent"), []).append(line)

    def is_total(line):
        return line.get("style") in ("Subtotal", "Total")

    for parent, siblings in children.items():
        seen = {}
        for line in siblings:
            other = seen.setdefault(line.get("sequence", 0), line)
            if other is not line:
                problems.append(
                    f"{line['identifier']} and {other['identifier']} share sequence "
                    f"{line.get('sequence', 0)}, so their order is undefined"
                )

    def leaves(line, trail=()):
        if line["identifier"] in trail:
            return frozenset()
        trail = trail + (line["identifier"],)
        if line.get("engine") == "Header":
            out = set()
            for child in children.get(line["identifier"], []):
                if not is_total(child):
                    out |= leaves(child, trail)
            return frozenset(out)
        if line.get("engine") == "Formula":
            out = set()
            for name in _NAME.findall(line.get("formula") or ""):
                if name in by_code:
                    out |= leaves(by_code[name], trail)
            return frozenset(out)
        return frozenset({line["identifier"]})

    # Drawing order: each line, then its children, then the header's own total row.
    position, order = {}, []

    def walk(parent):
        for line in sorted(children.get(parent, []), key=lambda l: l.get("sequence", 0)):
            position[line["identifier"]] = len(order)
            order.append(line["identifier"])
            walk(line["identifier"])
            position[line["identifier"] + "#end"] = len(order)
            order.append(line["identifier"] + "#end")

    walk(None)

    formulas = [l for l in lines if l.get("engine") == "Formula"]
    for header in lines:
        if header.get("engine") == "Header" and header.get("show_total"):
            mine = leaves(header)
            for formula in formulas:
                if mine and leaves(formula) == mine:
                    problems.append(
                        f"{header['identifier']} draws its own total and {formula['identifier']} "
                        f"totals the same lines again"
                    )
    for formula in formulas:
        if formula["identifier"] not in position:
            continue
        for name in _NAME.findall(formula.get("formula") or ""):
            ref = by_code.get(name)
            if ref is None or ref["identifier"] not in position:
                continue
            if by_id.get(formula.get("parent")) is ref:
                continue
            if position[ref["identifier"] + "#end"] > position[formula["identifier"]]:
                problems.append(
                    f"{formula['identifier']} is drawn before {ref['identifier']}, which it totals"
                )
    return problems


class ShippedReportLayoutTest(TestCase):
    async def test_every_total_is_drawn_once_and_after_what_it_totals(self):
        reports = _shipped_reports()
        self.assertTrue(reports, "no shipped financial report lines were found")
        problems = []
        for report, lines in sorted(reports.items()):
            for problem in _layout_problems(lines):
                problems.append(f"{lines[0]['_file']} ({report}): {problem}")
        self.assertFalse(problems, "\n".join(problems))
