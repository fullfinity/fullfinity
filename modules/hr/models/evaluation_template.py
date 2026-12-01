# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EvaluationTemplate(Model):
    """A reusable set of evaluation items — competency ratings, rating scales, and
    open questions, grouped into sections. Shared HR primitive: consumed by
    hr_appraisal (review forms) and hr_recruitment (interview scorecards). Not a
    generic survey engine — fit-for-purpose competency evaluation."""

    _verbose_name = "Evaluation Template"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Template")
    active = Boolean(default=True, description="Active")
    items = OneToMany("EvaluationTemplateItem", related_name="template", description="Items", clone=True)


class EvaluationTemplateItem(Model):
    """One thing to evaluate. A Competency item links a SkillType (so a review can
    feed the skills matrix); Rating is a plain 0–5 scale; Text is an open question."""

    _verbose_name = "Evaluation Item"
    _name_field = "title"
    _order_by = ["sequence ASC"]

    template = ManyToOne(
        "EvaluationTemplate",
        related_name="items",
        required=True,
        on_delete="CASCADE",
        description="Template",
    )
    section = Char(max_length=255, description="Section", hint="Groups items under a heading.")
    title = Char(max_length=512, required=True, description="Item")
    item_type = Selection(
        choices=["Rating", "Competency", "Text"],
        default="Rating",
        description="Type",
    )
    skill_type = ManyToOne(
        "SkillType",
        related_name="evaluation_items",
        on_delete="SET NULL",
        description="Competency",
        hint="For a Competency item — the skill this rates; results can feed the skills matrix.",
    )
    sequence = Integer(default=10, description="Sequence")
