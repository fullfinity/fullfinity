# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

FORUM_URL = "/forum"


async def post_install():
    """Add a 'Forum' item to every website's navigation menu (idempotent).

    Install only, never update: a site owner who deletes the link has decided their site
    has no forum link, and an update must not put it back.
    """
    Website = get_model("Website")
    WebsiteMenu = get_model("WebsiteMenu")
    WebsiteMenuItem = get_model("WebsiteMenuItem")

    for website in await Website.filter(active__eq=True).all():
        for menu in await WebsiteMenu.filter(website__id__eq=website.id).all():
            # `include_archived`: a link the site deliberately hid is still present.
            existing = await (
                WebsiteMenuItem.filter(menu__id__eq=menu.id, url__eq=FORUM_URL).include_archived().first()
            )
            if existing:
                continue
            last = await (
                WebsiteMenuItem.filter(menu__id__eq=menu.id, parent__isnull=True)
                .order_by("sequence DESC")
                .first()
            )
            await WebsiteMenuItem.create(
                menu=menu.id, label="Forum", url=FORUM_URL, sequence=(last.sequence if last else 0) + 10,
            )

    await _moderate_demo_forum()


async def _moderate_demo_forum():
    """Give the demo moderation queue its working day, through the same calls the site and a
    moderator make: two new members start topics (held for review, since Help & Support
    reviews new members), members report posts, and a moderator rules on two of them — one
    spam topic rejected (its reports upheld), one reported answer approved (its report
    dismissed). The genuine question stays waiting in the queue."""
    from fullfinity.engine.middleware import get_param

    if await get_param("demo") != "true":
        return
    Contact = get_model("Contact")
    ForumTopic = get_model("ForumTopic")
    ForumPost = get_model("ForumPost")

    async def person(identifier):
        return await Contact.filter(identifier=identifier).first()

    forum = await get_model("Forum").filter(identifier="demo_forum_help").first()
    asker, spammer = await person("demo_person_ava_reyes"), await person("demo_person_tyler_kim")
    reporter_a, reporter_b = await person("demo_person_marcus_lee"), await person("demo_person_sophie_laurent")
    if not (forum and asker and spammer and reporter_a and reporter_b):
        return
    if await ForumTopic.filter(forum=forum.id, author=asker.id).first():
        return  # already played out

    await ForumTopic.submit_topic(
        forum, asker,
        "Can I import opening balances from a spreadsheet?",
        "We're moving over from our old system at the end of the quarter. Is there a way to "
        "bring in customer and supplier balances from a spreadsheet, or do they have to be "
        "entered one invoice at a time?",
    )

    spam = await ForumTopic.submit_topic(
        forum, spammer,
        "Cheap software licences — message me",
        "Lifetime licences for every business app at 90% off. Message me for a price list.",
    )
    spam_post = await ForumPost.filter(id=spam.opening_post_id).first()
    await spam_post.report(reporter_a, "Spam")
    await spam_post.report(reporter_b, "Spam")
    await spam_post.action_reject()

    answer = await ForumPost.filter(identifier="demo_forum_post_multi_currency_a2").first()
    if answer:
        await answer.report(reporter_a, "Off-Topic", "This is about payments, not invoicing.")
        answer = await ForumPost.filter(id=answer.id).first()
        await answer.action_approve()


async def pre_uninstall():
    """Remove the navigation links this module added, so the site has no link to a 404."""
    items = await get_model("WebsiteMenuItem").filter(url__eq=FORUM_URL).include_archived().all()
    for item in items:
        await item.delete()
