# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class SkillType(Model):
    """A competency category (e.g. "Languages", "Programming"). Holds the ordered
    levels an employee can be rated at."""

    _verbose_name = "Skill Type"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Skill Type")
    active = Boolean(default=True, description="Active")
    color = Char(max_length=32, description="Color")
    levels = OneToMany("SkillLevel", related_name="skill_type", description="Levels", clone=True)


class SkillLevel(Model):
    """A rung on a skill type's scale (e.g. "Beginner" → "Expert"), with a 0–100
    progress used to render the proficiency bar."""

    _verbose_name = "Skill Level"
    _order_by = ["sequence ASC", "level_progress ASC"]

    name = Char(max_length=255, required=True, description="Level")
    skill_type = ManyToOne(
        "SkillType",
        related_name="levels",
        required=True,
        on_delete="CASCADE",
        description="Skill Type",
    )
    level_progress = Integer(default=0, description="Progress (%)", hint="0–100; drives the proficiency bar.")
    sequence = Integer(default=10, description="Sequence")


class EmployeeSkill(Model):
    """One employee rated at one level of one skill type. Optional certification
    dates drive an expiry reminder (added with the reminder cron later)."""

    _verbose_name = "Employee Skill"
    _name_field = "skill_type"
    _order_by = ["skill_type ASC"]

    employee = ManyToOne(
        "Employee",
        related_name="skills",
        required=True,
        on_delete="CASCADE",
        description="Employee",
    )
    skill_type = ManyToOne(
        "SkillType",
        related_name="employee_skills",
        required=True,
        on_delete="RESTRICT",
        description="Skill Type",
    )
    skill_level = ManyToOne(
        "SkillLevel",
        related_name="employee_skills",
        required=True,
        on_delete="RESTRICT",
        description="Level",
        filter="Q(skill_type=skill_type)",
    )
    certified_on = Date(description="Certified On")
    expires_on = Date(description="Expires On")
