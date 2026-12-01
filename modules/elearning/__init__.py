# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


async def post_install():
    """Add a 'Courses' item to every website's navigation menu (idempotent)."""
    env = env_ctx.get()
    Website = get_model("Website")
    WebsiteMenu = get_model("WebsiteMenu")
    WebsiteMenuItem = get_model("WebsiteMenuItem")

    websites = await Website.filter(active__eq=True).all()
    for website in websites:
        menus = await WebsiteMenu.filter(website__id__eq=website.id).all()
        for menu in menus:
            # `include_archived`: an archived link is still present. Without it the check reads
            # "no link here" for one a site deliberately hid, so every upgrade builds a
            # replacement — putting it back in the navigation and leaving the hidden row
            # behind, one more each time.
            existing = await (
                WebsiteMenuItem.filter(menu__id__eq=menu.id, url__eq="/courses")
                .include_archived()
                .first()
            )
            if existing:
                continue
            items = (
                await WebsiteMenuItem.filter(menu__id__eq=menu.id, parent__isnull=True)
                .order_by("sequence DESC").limit(1).all()
            )
            max_sequence = items[0].sequence if items else 0
            await WebsiteMenuItem.create(
                menu=menu.id, label="Courses", url="/courses", sequence=max_sequence + 10,
            )

    await _complete_demo_course()


async def _complete_demo_course():
    """Record the demo learner working through Reporting Essentials lesson by lesson, the way
    the course player does: a progress row per lesson, marked complete, which advances the
    enrollment to Completed. YAML could only write the state, not earn it."""
    from fullfinity.engine.middleware import get_param

    if await get_param("demo") != "true":
        return
    enrollment = await get_model("Enrollment").filter(identifier="demo_enroll_diego_reporting").first()
    if enrollment is None or enrollment.state != "Enrolled":
        return
    LessonProgress = get_model("LessonProgress")
    lessons = await get_model("Lesson").filter(course=enrollment.course_id).order_by("sequence ASC").all()
    for lesson in lessons:
        progress = await LessonProgress.filter(enrollment=enrollment.id, lesson=lesson.id).first()
        if progress is None:
            progress = (await LessonProgress.create([{"enrollment": enrollment.id, "lesson": lesson.id}]))[0]
        await progress.mark_complete()
