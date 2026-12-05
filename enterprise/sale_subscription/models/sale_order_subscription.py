# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from itertools import groupby

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.template_compiler import format_number
from fullfinity.engine.logging import setup_logger

logger = setup_logger()


class SaleOrderSubscriptionConfirm(Model):
    """When a quotation with subscription products is confirmed, spin up one
    Subscription per distinct billing plan and start it."""

    __inherit__ = "SaleOrder"

    async def _on_order_confirmed(self):
        await super()._on_order_confirmed()
        # The subscription is a consequence of a confirmation the user may make — a
        # salesperson reads subscriptions but cannot create one or read the plans that
        # define it — so it is spun up on the system's authority.
        with elevate():
            await self._spin_up_subscriptions()

    async def _spin_up_subscriptions(self):
        await self.fetch_related(
            "lines",
            "lines__product_variant",
            "lines__product_variant__product",
            "lines__product_variant__product__recurring_plan",
            "contact",
            "company",
            "currency",
            "payment_terms",
            "subscriptions",
        )

        # Don't double-create if this order already produced subscriptions.
        if self.subscriptions:
            return

        sub_lines = [
            line
            for line in (self.lines or [])
            if line.display_type == "Product"
            and line.product_variant
            and line.product_variant.product
            and line.product_variant.product.is_subscription
        ]
        if not sub_lines:
            return

        # Group lines by their product's default plan — one subscription per plan.
        def plan_of(line):
            return line.product_variant.product.recurring_plan

        # A subscription product with no plan cannot start a subscription — there is nothing
        # saying how often to bill it. It used to be skipped in silence: the order confirmed, the
        # customer was sold a subscription, and none was ever created or billed.
        planless = [l for l in sub_lines if not plan_of(l)]
        if planless:
            raise UserError(t(
                "{product} is sold as a subscription but has no Default Plan. Set one on the "
                "product, then confirm the order again.",
                product=summarize_list(sorted({l.product_variant.product.name for l in planless}))))
        keyed = [l for l in sub_lines if plan_of(l)]
        keyed.sort(key=lambda l: plan_of(l).id)

        Subscription = get_model("Subscription")
        Configuration = get_model("Configuration")
        journal_id = await Configuration.get_config(
            "subscription_journal", self.company.id if self.company else None
        )

        for plan_id, group in groupby(keyed, key=lambda l: plan_of(l).id):
            group_lines = list(group)
            plan = plan_of(group_lines[0])
            total_qty = sum(l.quantity for l in group_lines) or 1.0

            # Instantiate from the plan — Subscription.create snapshots the plan's
            # lines when none are supplied. The order tells us WHICH plan and HOW
            # MANY; the plan defines what's billed.
            sub = await Subscription.create(
                contact=self.contact.id,
                company=self.company.id if self.company else None,
                currency=self.currency.id if self.currency else None,
                user=self.user.id if self.user else None,
                recurring_plan=plan.id,
                payment_terms=self.payment_terms.id if self.payment_terms else None,
                journal=journal_id,
                sale_order=self.id,
                name=self.name if self.name else None,
                state="Draft",
            )

            await sub.fetch_related("lines")
            unplaced = None
            if sub.lines:
                # The quantity ordered is the subscription's quantity: its lines priced per unit
                # take it, and fixed fees keep the plan's. A plan with no such line has nowhere
                # to put more than one — billing one would quietly drop the rest of the order.
                per_unit = sub.per_unit_lines()
                if per_unit:
                    await get_model("SubscriptionLine").update(per_unit, quantity=total_qty)
                elif total_qty != 1:
                    unplaced = t(
                        "The {plan} plan has no line priced per unit, so the quantity ordered "
                        "({quantity}) could not be put on its subscription. It is left in Draft "
                        "for you to set its lines.",
                        plan=plan.name, quantity=format_number(
                            total_qty, locale=await ambient_number_locale()))
            else:
                # Plan has no lines configured — fall back to the ordered lines.
                await sub.update(
                    lines=[
                        [
                            "create",
                            {
                                "product": line.product_variant.id,
                                "description": line.description or line.product_variant.display_name,
                                "quantity": line.quantity,
                                "unit_price": line.unit_price,
                                "discount": line.discount,
                            },
                        ]
                        for line in group_lines
                    ]
                )
            # Leave the subscription in Draft for staff to complete (e.g. a missing payment
            # method) rather than failing order confirmation. The savepoint is what makes that
            # true: action_confirm saves the subscription Active and logs its MRR BEFORE it
            # invoices, so without it a failed first invoice left an Active subscription with no
            # invoice — and only a log line said so. The order's thread says so now.
            if unplaced:
                env = env_ctx.get()
                await get_model("Message").create(
                    content=unplaced, model="SaleOrder", document=self.id, message_type="Note",
                    author=env.user.contact if env.user else None)
                continue
            try:
                async with savepoint():
                    await sub.action_confirm()
            except Exception as exc:
                logger.exception("Auto-confirm of subscription for order %s failed", self.name)
                env = env_ctx.get()
                await get_model("Message").create(
                    content=t(
                        "The subscription for this order was created but could not be started, "
                        "and is left in Draft for you to complete: {error}",
                        error=(str(exc) or t("an unexpected error"))[:300],
                    ),
                    model="SaleOrder",
                    document=self.id,
                    message_type="Note",
                    author=env.user.contact if env.user else None,
                )
