# SPDX-License-Identifier: Apache-2.0
"""Campaign backend tests (headless — no SMTP).

Covers the render pipeline (CSS inliner + var resolution + merge fields), audience
resolution with suppression/opt-out/dedup, the enqueue → Message-queue handoff, the stats
rollup from Message signals, and the stateless consent tokens.
"""

from datetime import datetime

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError

from fullfinity.modules.campaign.models._render import (
    inline_css,
    resolve_vars,
    assemble_email,
    render_body,
    DEFAULT_BRAND,
)
from fullfinity.modules.campaign.models._tokens import make_token, read_token
from fullfinity.engine.utils import utc_now


class TestRenderPipeline(TestCase):
    async def test_resolve_vars(self):
        html = 'a { color: var(--brand-primary); font: var(--missing, sans-serif); }'
        out = resolve_vars(html, {"--brand-primary": "#111"})
        self.assertIn("#111", out)
        self.assertIn("sans-serif", out)
        self.assertNotIn("var(", out)

    async def test_inline_css_inlines_base_keeps_media(self):
        html = (
            "<style>.btn { color: red; padding: 4px } "
            "@media (max-width: 600px){ .btn{ color: blue } }</style>"
            '<a class="btn" style="font-weight:bold">Hi</a>'
        )
        out = inline_css(html)
        # Base rule inlined onto the element, existing inline style preserved.
        self.assertIn("color: red", out)
        self.assertIn("padding: 4px", out)
        self.assertIn("font-weight: bold", out)  # existing inline decl preserved (normalized)
        # Media query kept in a head <style>, not inlined.
        self.assertIn("@media", out)

    async def test_inline_css_inline_wins_over_stylesheet(self):
        html = '<style>p { color: red }</style><p style="color: green">x</p>'
        out = inline_css(html)
        self.assertIn("color: green", out)
        self.assertNotIn("color: red", out.split("<p")[1])

    async def test_assemble_email_has_unsubscribe_and_preheader(self):
        html = assemble_email(
            "<table><tr><td>Body</td></tr></table>",
            subject="Hello",
            preview_text="Peek",
            unsubscribe_url="https://x/campaign/unsubscribe/tok",
            address="Acme Inc",
            brand=DEFAULT_BRAND,
            inline=True,
        )
        self.assertIn("unsubscribe/tok", html)
        self.assertIn("Peek", html)
        self.assertNotIn("var(--brand", html)  # all tokens resolved for the final send
        self.assertIn("<!DOCTYPE", html)

    async def test_render_body_merge_fields(self):
        Contact = get_model("Contact")
        c = await Contact.create(name="Dana", email="dana@example.com")
        templates = {
            "t": ("<p>Hi {{ contact.name }} / {{ settings.body }}</p>", {}),
        }
        blocks = [{"template_identifier": "t", "settings_data": {"body": "welcome {{ contact.name }}"}}]
        out = render_body(blocks, templates, {"contact": c[0], "record": c[0], "campaign": None})
        self.assertIn("Hi Dana", out)
        self.assertIn("welcome Dana", out)


class TestAudienceResolution(TestCase):
    async def _mk_campaign_over_list(self):
        Contact = get_model("Contact")
        AudienceList = get_model("AudienceList")
        Campaign = get_model("Campaign")

        alice = (await Contact.create(name="Alice", email="alice@example.com"))[0]
        bob = (await Contact.create(name="Bob", email="bob@example.com"))[0]
        carol = (await Contact.create(name="Carol", email="carol@example.com"))[0]

        lst = (await AudienceList.create(name="Newsletter", is_public=True))[0]
        await lst.subscribe(alice)
        await lst.subscribe(bob)
        sub_carol = await lst.subscribe(carol)
        await sub_carol.opt_out_of_list()  # opted out — excluded

        camp = (await Campaign.create(
            name="Spring Sale",
            subject="Spring is here, {{ contact.name }}",
            from_email="news@acme.com",
            from_name="Acme",
            audience_mode="Audience Lists",
            audience_lists=[["link", lst.id]],
            body_arch=[{"template_identifier": "email_block_text", "settings_data": {"body": "Hello {{ contact.name }}"}}],
        ))[0]
        return camp, alice, bob, carol

    async def test_resolve_excludes_optout_and_suppressed(self):
        SuppressionList = get_model("SuppressionList")
        camp, alice, bob, carol = await self._mk_campaign_over_list()
        await SuppressionList.suppress_email("bob@example.com")  # suppressed — excluded

        recipients = await camp._resolve_recipients()
        emails = {e for (_r, _c, e) in recipients}
        self.assertEqual(emails, {"alice@example.com"})

    async def test_send_enqueues_and_dedups(self):
        Message = get_model("Message")
        CampaignRecipient = get_model("CampaignRecipient")
        camp, alice, bob, carol = await self._mk_campaign_over_list()

        count = await camp.send()
        self.assertEqual(count, 2)  # alice + bob (carol opted out)

        recs = await CampaignRecipient.filter(campaign=camp.id).all()
        self.assertEqual(len(recs), 2)
        # This campaign's own messages — a demo database has other campaigns' mail queued too.
        camp_msgs = await Message.filter(
            id__in=[r.message_id for r in recs], delivery_channel="Email", send_state="Queued",
        ).all()
        self.assertTrue(all(m.tracking_identifier and m.tracking_identifier.endswith("@campaign") for m in camp_msgs))
        self.assertEqual(len(camp_msgs), 2)
        # Each carries the campaign identity + one-click unsubscribe header URL.
        self.assertTrue(all(m.from_email == "news@acme.com" for m in camp_msgs))
        self.assertTrue(all(m.list_unsubscribe and "/campaign/unsubscribe/" in m.list_unsubscribe for m in camp_msgs))

        # A second send finds no NEW recipients (dedup guard) → raises.
        await camp.update(state="Draft")
        with self.assertRaises(UserError):
            await camp.send()

    async def test_send_now_queues_the_send_and_returns_at_once(self):
        CampaignRecipient = get_model("CampaignRecipient")
        camp, *_ = await self._mk_campaign_over_list()
        result = await camp.action_send_now()
        self.assertEqual(result["type"], "progress")
        self.assertEqual(await CampaignRecipient.filter(campaign=camp.id).count(), 0,
                         "the audience was resolved inside the request")
        await self.run_jobs()
        self.assertEqual((await get_model("Campaign").filter(id=camp.id).first()).state, "Sending")
        self.assertEqual(await CampaignRecipient.filter(campaign=camp.id).count(), 2)

    async def test_rollup_stats_from_message_signals(self):
        CampaignRecipient = get_model("CampaignRecipient")
        Campaign = get_model("Campaign")
        camp, *_ = await self._mk_campaign_over_list()
        await camp.send()

        recs = await CampaignRecipient.filter(campaign=camp.id).prefetch_related("message").all()
        # Simulate delivery + one open.
        for r in recs:
            await r.message.update(send_state="Sent", sent_at=utc_now())
        await recs[0].message.update(opened_at=utc_now(), open_count=1)

        await Campaign.cron_rollup_stats()

        camp = await Campaign.filter(id=camp.id).first()
        self.assertEqual(camp.state, "Sent")  # queue drained
        self.assertEqual(camp.opened_count, 1)
        self.assertGreater(camp.open_rate, 0)


class TestResubscribe(TestCase):
    async def test_signing_up_again_does_not_unconfirm_a_subscriber(self):
        """A public form re-run with a confirmed subscriber's address must not knock them back to
        Pending — that would stop their mail until they confirmed again, at a stranger's say-so."""
        contact = (await get_model("Contact").create(name="Confirmed", email="confirmed.sub@example.com"))[0]
        lst = (await get_model("AudienceList").create(name="Resubscribe List"))[0]
        await lst.subscribe(contact)
        again = await lst.subscribe(contact, double_opt_in=True)
        self.assertEqual(again.opt_in_state, "Confirmed")

    async def test_an_unsubscribed_contact_signing_up_again_must_confirm(self):
        contact = (await get_model("Contact").create(name="Left", email="left.sub@example.com"))[0]
        lst = (await get_model("AudienceList").create(name="Rejoin List"))[0]
        sub = await lst.subscribe(contact)
        await sub.opt_out_of_list()
        again = await lst.subscribe(contact, double_opt_in=True)
        # Still opted out until THEY confirm — a signup form does not lift an opt-out.
        self.assertEqual((again.opt_in_state, again.opt_out), ("Pending", True))
        await again.confirm()
        again = await get_model("ListSubscription").filter(id=again.id).first()
        self.assertEqual((again.opt_in_state, again.opt_out), ("Confirmed", False))


class TestABTesting(TestCase):
    async def _mk_ab_campaign(self, n=10):
        Contact = get_model("Contact")
        AudienceList = get_model("AudienceList")
        Campaign = get_model("Campaign")
        CampaignVariant = get_model("CampaignVariant")

        lst = (await AudienceList.create(name="AB List"))[0]
        for i in range(n):
            c = (await Contact.create(name=f"C{i}", email=f"c{i}@example.com"))[0]
            await lst.subscribe(c)

        camp = (await Campaign.create(
            name="AB Campaign",
            from_email="news@acme.com",
            audience_mode="Audience Lists",
            audience_lists=[["link", lst.id]],
            ab_testing=True,
            ab_sample_percentage=50.0,
            ab_winner_metric="Open Rate",
            ab_winner_selection="Automatic",
            ab_test_after_hours=0,
            body_arch=[{"template_identifier": "email_block_text", "settings_data": {"body": "Hi"}}],
        ))[0]
        va = (await CampaignVariant.create(campaign=camp.id, name="A", subject="Subject A", percentage=50, sequence=1))[0]
        vb = (await CampaignVariant.create(campaign=camp.id, name="B", subject="Subject B", percentage=50, sequence=2))[0]
        return camp, va, vb

    async def test_ab_sends_sample_split_across_variants(self):
        CampaignRecipient = get_model("CampaignRecipient")
        camp, va, vb = await self._mk_ab_campaign(n=10)

        count = await camp.send()
        self.assertEqual(count, 5)  # 50% of 10

        camp = await get_model("Campaign").filter(id=camp.id).first()
        self.assertEqual(camp.state, "Testing")
        recs = await CampaignRecipient.filter(campaign=camp.id).all()
        self.assertEqual(len(recs), 5)
        # Every sampled recipient is tagged with a variant, split across both arms.
        by_variant = {}
        for r in recs:
            by_variant.setdefault(r.variant_id, 0)
            by_variant[r.variant_id] += 1
        self.assertEqual(set(by_variant.keys()), {va.id, vb.id})
        self.assertEqual(sum(by_variant.values()), 5)

    async def test_ab_auto_winner_and_remainder_send(self):
        from datetime import timedelta  # noqa: F401  (utc_now covers the timestamps below)
        CampaignRecipient = get_model("CampaignRecipient")
        Campaign = get_model("Campaign")
        camp, va, vb = await self._mk_ab_campaign(n=10)
        await camp.send()

        # Deliver all sample rows; make variant A outperform B on opens.
        recs = await CampaignRecipient.filter(campaign=camp.id).prefetch_related("message").all()
        for r in recs:
            await r.message.update(send_state="Sent", sent_at=utc_now())
            if r.variant_id == va.id:
                await r.message.update(opened_at=utc_now(), open_count=1)

        await Campaign.cron_rollup_stats()

        camp = await Campaign.filter(id=camp.id).first()
        self.assertEqual(camp.ab_winner_variant_id, va.id)  # A won on open rate
        self.assertEqual(camp.state, "Sending")
        # Remainder (the other 5) enqueued with the winner.
        all_recs = await CampaignRecipient.filter(campaign=camp.id).all()
        self.assertEqual(len(all_recs), 10)
        remainder = [r for r in all_recs if r.variant_id == va.id and r.id not in {x.id for x in recs}]
        self.assertEqual(len(remainder), 5)

    async def test_ab_manual_winner(self):
        Campaign = get_model("Campaign")
        camp, va, vb = await self._mk_ab_campaign(n=10)
        await camp.update(ab_winner_selection="Manual")
        await camp.send()
        await camp.update(ab_winner_variant=vb.id)

        camp = await Campaign.filter(id=camp.id).first()
        sent = await camp.action_send_winner()
        self.assertEqual(sent, 5)
        camp = await Campaign.filter(id=camp.id).first()
        self.assertEqual(camp.state, "Sending")
        self.assertEqual(camp.ab_winner_variant_id, vb.id)


class TestStaggeredSend(TestCase):
    async def test_stagger_spreads_scheduled_at(self):
        Contact = get_model("Contact")
        AudienceList = get_model("AudienceList")
        Campaign = get_model("Campaign")
        CampaignRecipient = get_model("CampaignRecipient")

        lst = (await AudienceList.create(name="Stagger List"))[0]
        for i in range(4):
            c = (await Contact.create(name=f"S{i}", email=f"s{i}@example.com"))[0]
            await lst.subscribe(c)
        camp = (await Campaign.create(
            name="Staggered",
            from_email="news@acme.com",
            audience_mode="Audience Lists",
            audience_lists=[["link", lst.id]],
            stagger_per_hour=2,  # one send every 30 min
            body_arch=[{"template_identifier": "email_block_text", "settings_data": {"body": "Hi"}}],
        ))[0]
        await camp.send()

        recs = await CampaignRecipient.filter(campaign=camp.id).prefetch_related("message").all()
        times = sorted(r.message.scheduled_at for r in recs if r.message)
        self.assertEqual(len(times), 4)
        # 2/hour → 30 min between the first and second scheduled send.
        gap = (times[1] - times[0]).total_seconds()
        self.assertTrue(1740 <= gap <= 1860, f"gap was {gap}s")


class TestScheduledSend(TestCase):
    async def test_cron_fires_due_scheduled_campaign(self):
        from datetime import timedelta
        Contact = get_model("Contact")
        AudienceList = get_model("AudienceList")
        Campaign = get_model("Campaign")
        CampaignRecipient = get_model("CampaignRecipient")

        lst = (await AudienceList.create(name="Sched List"))[0]
        c = (await Contact.create(name="Zed", email="zed@example.com"))[0]
        await lst.subscribe(c)
        camp = (await Campaign.create(
            name="Scheduled",
            from_email="news@acme.com",
            audience_mode="Audience Lists",
            audience_lists=[["link", lst.id]],
            body_arch=[{"template_identifier": "email_block_text", "settings_data": {"body": "Hi"}}],
        ))[0]
        # utc_now(), not the local clock: `cron_send_scheduled` compares against stored
        # naive UTC, so "a minute ago" on a machine east of UTC is still hours in the
        # FUTURE to the cron and the campaign never came due. Green on a UTC runner,
        # red on the author's laptop.
        await camp.action_schedule(utc_now() - timedelta(minutes=1))  # already due
        camp = await Campaign.filter(id=camp.id).first()
        self.assertEqual(camp.state, "Scheduled")

        fired = await Campaign.cron_send_scheduled()
        self.assertEqual(fired, 1)
        await self.run_jobs()
        camp = await Campaign.filter(id=camp.id).first()
        self.assertEqual(camp.state, "Sending")
        self.assertEqual(len(await CampaignRecipient.filter(campaign=camp.id).all()), 1)


class TestBuilderApi(TestCase):
    async def test_palette_and_preview_and_save(self):
        Campaign = get_model("Campaign")
        EmailBlock = get_model("EmailBlock")

        palette = await EmailBlock.palette()
        idents = {b["identifier"] for b in palette}
        self.assertIn("email_block_text", idents)
        self.assertTrue(all("schema" in b for b in palette))

        camp = (await Campaign.create(name="Builder", subject="Hi {{ contact.name }}", from_email="n@a.com"))[0]
        arch = [{"template_identifier": "email_block_text", "settings_data": {"body": "Hello {{ contact.name }}"}}]

        preview = await camp.render_builder_preview(arch, "Subject", "Preheader")
        self.assertIn("Hello Sample Name", preview["html"])   # sample merge context applied
        self.assertIn("<!DOCTYPE", preview["html"])

        await camp.save_body(arch, subject="New Subject", preview_text="New Preheader")
        camp = await Campaign.filter(id=camp.id).first()
        self.assertEqual(camp.subject, "New Subject")
        self.assertEqual(camp.body_arch, arch)
        self.assertIn("Hello", camp.body_html or "")

    async def test_editor_preview_and_single_block(self):
        Campaign = get_model("Campaign")
        camp = (await Campaign.create(name="B", subject="Hi", from_email="n@a.com"))[0]
        arch = [{"template_identifier": "email_block_text", "settings_data": {"body": "Hello {{ contact.name }}"}}]

        # Editor mode wraps blocks for selection + embeds the in-place update bridge.
        editor = await camp.render_builder_preview(arch, editor=True)
        self.assertIn('data-block-index="0"', editor["html"])
        self.assertIn("block-update", editor["html"])  # the message bridge script
        self.assertIn("ff:'in-view'", editor["html"])  # scroll sync: the list follows the preview

        # A single block renders to its final HTML for postMessage patching (no reload).
        one = await camp.render_block_preview("email_block_text", {"body": "Hi {{ contact.name }}"})
        self.assertIn("Hi Sample Name", one["html"])
        self.assertNotIn("data-block-index", one["html"])  # inner only

    async def test_open_builder_action_url(self):
        Campaign = get_model("Campaign")
        camp = (await Campaign.create(name="Open", from_email="n@a.com"))[0]
        res = await camp.action_open_email_builder()
        self.assertEqual(res["type"], "url")
        self.assertIn(f"/app/campaign/email-builder/{camp.id}", res["url"])


class TestConsentTokens(TestCase):
    async def test_token_roundtrip(self):
        tok = make_token("unsub", 42, 7)
        self.assertEqual(read_token("unsub", tok), (42, 7))
        # Wrong purpose or tampered token → None.
        self.assertIsNone(read_token("confirm", tok))
        self.assertIsNone(read_token("unsub", tok + "x"))

    async def test_double_opt_in_flow(self):
        Contact = get_model("Contact")
        AudienceList = get_model("AudienceList")
        ListSubscription = get_model("ListSubscription")

        c = (await Contact.create(name="Eve", email="eve@example.com"))[0]
        lst = (await AudienceList.create(name="Updates", is_public=True))[0]
        sub = await lst.subscribe(c, double_opt_in=True)
        self.assertEqual(sub.opt_in_state, "Pending")

        await sub.confirm()
        sub = await ListSubscription.filter(id=sub.id).first()
        self.assertEqual(sub.opt_in_state, "Confirmed")


class TestDashboardData(TestCase):
    async def test_dashboard_data_shape(self):
        Campaign = get_model("Campaign")
        d = await Campaign.dashboard_data()
        self.assertIn("totals", d)
        self.assertIn("campaigns", d)
        self.assertIn("open_rate", d["totals"])


class TestBlockThumbnail(TestCase):
    async def test_render_preview_thumbnail(self):
        EmailBlock = get_model("EmailBlock")
        hero = await EmailBlock.filter(identifier="email_block_hero").first()
        res = await hero.render_preview()
        self.assertIn("<!DOCTYPE", res["html"])
        self.assertNotIn("var(--brand", res["html"])   # tokens resolved
        self.assertNotIn("Unsubscribe", res["html"])   # no footer in a block thumbnail
