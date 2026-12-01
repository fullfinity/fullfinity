# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from datetime import datetime


class ApprovalRequest(Model):
    """Tracks approval state for a specific record."""

    _verbose_name = "Approval Request"
    _name_field = "record_name"
    _collaborate = True
    _order_by = ["created_date DESC"]

    # Once a decision is recorded the request is an audit record and is frozen. The only
    # non-elevated write on an already-frozen request is action_reset (admin-only), which
    # writes state/current_level/current_level_sequence on a Rejected/Cancelled request, so
    # those three are excluded. The decision writes (action_approve/reject/cancel) run while
    # the persisted state is still Pending — the condition evaluates against DB state — so
    # they are not frozen and need no exclusion.
    _controlled_edits = [{
        "rows": True,
        "exclusions": ["state", "current_level", "current_level_sequence"],
        "condition": "Q(state__in=['Approved', 'Rejected', 'Cancelled'])",
    }]

    # Polymorphic reference to the target record
    model = Char(
        max_length=255,
        required=True,
        index=True,
        description="Model",
        hint="The model name of the record being approved",
    )
    record_id = Integer(
        nullable=True,
        required=True,
        index=True,
        description="Record ID",
    )
    record_name = Char(
        max_length=255,
        description="Record",
        calculate="compute_record_name",
        store=False,
    )

    rule = ManyToOne(
        "ApprovalRule",
        related_name="requests",
        on_delete="SET NULL",
        description="Approval Rule",
    )
    state = Selection(
        choices=["Pending", "Approved", "Rejected", "Cancelled"],
        default="Pending",
        required=True,
        max_length=20,
        index=True,
        description="State",
    )
    current_level = ManyToOne(
        "ApprovalLevel",
        related_name="current_requests",
        on_delete="SET NULL",
        description="Current Level",
    )
    current_level_sequence = Integer(
        default=1,
        description="Current Level Number",
    )
    requestor = ManyToOne(
        "User",
        related_name="approval_requests",
        on_delete="SET NULL",
        description="Requestor",
        hint="The user who triggered the approval request",
        filter="Q(groups__identifier='core_internal')",
        searchable=True,
    )
    # What was approved: the rule's material field values when the last level signed off.
    # A later save compares against this, so only a change to one of those fields needs
    # approving again (ApprovalRule.approval_still_stands).
    approved_values = JSON(description="Approved Values")
    company = ManyToOne(
        "Company",
        related_name="approval_requests",
        description="Company",
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
    )

    # Computed fields
    rule_name = Char(
        max_length=255,
        calculate="compute_rule_name",
        store=False,
        description="Rule",
    )
    current_level_name = Char(
        max_length=255,
        calculate="compute_current_level_name",
        store=False,
        description="Current Level",
    )
    approvers_display = Char(
        max_length=500,
        calculate="compute_approvers_display",
        store=False,
        description="Awaiting",
    )
    can_current_user_approve = Boolean(
        calculate="compute_can_approve",
        store=False,
        description="Can Approve",
    )
    can_current_user_cancel = Boolean(
        calculate="compute_can_cancel",
        store=False,
        description="Can Cancel",
    )

    @Model.calculate("model", "record_id")
    async def compute_record_name(self):
        for record in self:
            record.record_name = await self._record_name_for(record.model, record.record_id)

    @staticmethod
    async def _record_name_for(model, record_id):
        """Human label for the record under approval — its display name, with graceful
        fallbacks. Shared by the calculated field and the notification builder so both
        get the same value without depending on the calculated field being hydrated."""
        if not (model and record_id):
            return ""
        try:
            TargetModel = get_model(model)
            target = await TargetModel.filter(id=record_id).first()
            if not target:
                return f"{model} #{record_id} (deleted)"
            return (await target.get_display_name()) or f"{model} #{record_id}"
        except Exception:
            return f"{model} #{record_id}"

    @Model.calculate("rule")
    async def compute_rule_name(self):
        for record in self:
            if record.rule:
                record.rule_name = record.rule.name
            else:
                record.rule_name = ""

    @Model.calculate("current_level")
    async def compute_current_level_name(self):
        for record in self:
            if record.current_level:
                record.current_level_name = record.current_level.name
            else:
                record.current_level_name = ""

    @Model.calculate("current_level")
    async def compute_approvers_display(self):
        for record in self:
            if record.state != "Pending" or not record.current_level:
                record.approvers_display = ""
                continue

            approvers = await record.current_level.get_eligible_approvers()
            if approvers:
                names = [a.name for a in approvers[:3]]
                if len(approvers) > 3:
                    names.append(f"+{len(approvers) - 3} more")
                record.approvers_display = ", ".join(names)
            else:
                record.approvers_display = "No approvers configured"

    async def compute_can_approve(self):
        env = env_ctx.get()
        current_user = env.user

        # No acting user (system/cron/install-time hydration) → nobody can approve.
        is_admin = False
        if current_user:
            admin_group = await get_model("Group").filter(identifier="approvals_admin").first()
            if admin_group:
                await current_user.fetch_related("groups")
                is_admin = admin_group in (current_user.groups or [])

        await self.fetch_related("current_level")
        for record in self:
            if not current_user or record.state != "Pending":
                record.can_current_user_approve = False
                continue

            if is_admin:
                record.can_current_user_approve = True
                continue

            # Check if user is eligible approver at current level
            if record.current_level:
                approvers = await record.current_level.get_eligible_approvers()
                record.can_current_user_approve = current_user.id in [a.id for a in approvers]
            else:
                record.can_current_user_approve = False

    async def compute_can_cancel(self):
        env = env_ctx.get()
        current_user = env.user

        # No acting user (system/cron/install-time hydration) → nobody can cancel.
        is_admin = False
        if current_user:
            admin_group = await get_model("Group").filter(identifier="approvals_admin").first()
            if admin_group:
                await current_user.fetch_related("groups")
                is_admin = admin_group in (current_user.groups or [])

        await self.fetch_related("rule", "requestor")
        for record in self:
            if not current_user or record.state != "Pending":
                record.can_current_user_cancel = False
                continue

            if is_admin:
                record.can_current_user_cancel = True
                continue

            # Check if requestor can cancel
            if record.rule and record.requestor:
                if record.rule.allow_requestor_cancel and record.requestor.id == current_user.id:
                    record.can_current_user_cancel = True
                    continue

            record.can_current_user_cancel = False

    async def create_for_record(cls, record, rule):
        """
        Create an approval request for a record based on a rule.
        Returns the created request, or None if one already exists.
        """
        # create() returns a RecordList, so a caller passing its result lands here
        # with a RecordList rather than a single instance. .id delegates fine, but
        # .__class__ would resolve to RecordList — normalize to the underlying record.
        if isinstance(record, RecordList):
            if not record:
                raise UserError("Cannot create an approval request for an empty record set.")
            record = record[0]

        model_name = record.__class__.__name__

        # Check if pending request already exists
        existing = await cls.filter(model=model_name, record_id=record.id, state="Pending").first()

        if existing:
            return None

        env = env_ctx.get()
        first_level = await rule.get_first_level()

        if not first_level:
            raise UserError(t("Approval rule '{rule_name}' has no approval levels configured.", rule_name=rule.name))

        request = await cls.create(
            model=model_name,
            record_id=record.id,
            rule=rule,
            state="Pending",
            current_level=first_level,
            current_level_sequence=first_level.sequence,
            requestor=env.user,
        )

        # Log to collaboration if model supports it
        await request._log_to_collaboration(f"Approval requested: {rule.name}. Awaiting {first_level.name} approval.", record)

        # Send email notification to approvers
        await request._notify_approvers()

        return request

    @Model.client_callable
    async def action_approve(self, comments: str = None):
        """Approve at the current level."""
        if self.state != "Pending":
            raise UserError("This request is not pending approval.")

        env = env_ctx.get()
        current_user = env.user

        # Verify user can approve
        await self.compute_can_approve()
        if not self.can_current_user_approve:
            raise UserError("You are not authorized to approve this request.")

        # Create approval entry
        ApprovalEntry = get_model("ApprovalEntry")
        await self.fetch_related("current_level", "entries")

        # One approver counts once per level: block a second approval from the same
        # user at the current level so they can't single-handedly satisfy a quorum.
        already_approved = any(
            e.level_sequence == self.current_level_sequence
            and e.action == "Approved"
            and e.approver_id == current_user.id
            for e in (self.entries or [])
        )
        if already_approved:
            raise UserError("You have already approved this request at the current level.")

        await ApprovalEntry.create(
            request=self,
            level_sequence=self.current_level_sequence,
            level_name=self.current_level.name if self.current_level else "",
            approver=current_user,
            action="Approved",
            comments=comments,
            action_date=utc_now(),
        )

        # Check if level is complete
        level_complete = await self._check_level_completion()

        # Store level name before potential advancement
        approved_level_name = self.current_level.name if self.current_level else ""

        if level_complete:
            # Try to advance to next level
            advanced = await self._advance_to_next_level()

            if not advanced:
                # All levels complete - fully approved
                record = await self._get_target_record()
                await self.fetch_related("rule")
                self.state = "Approved"
                if self.rule and record:
                    self.approved_values = await self.rule.material_snapshot(record)
                await self.save()

                await self._log_to_collaboration(f"Fully approved. All approval levels completed.", record)

                # Notify requestor of full approval
                await self._notify_requestor_approved(
                    approver_name=current_user.name,
                    level_name=approved_level_name,
                    comments=comments,
                    is_fully_approved=True,
                )
            else:
                # Log advancement
                await self.fetch_related("current_level")
                record = await self._get_target_record()
                approvers = await self.current_level.get_eligible_approvers()
                approver_names = ", ".join([a.name for a in approvers[:3]])
                await self._log_to_collaboration(
                    f"Level approved. Now awaiting {self.current_level.name} approval from {approver_names}.", record
                )

                # Notify requestor of level approval
                await self._notify_requestor_approved(
                    approver_name=current_user.name,
                    level_name=approved_level_name,
                    comments=comments,
                    is_fully_approved=False,
                )

                # Notify next level approvers
                await self._notify_approvers()
        else:
            # Log individual approval
            record = await self._get_target_record()
            comment_text = f" Comment: {comments}" if comments else ""
            await self._log_to_collaboration(
                f"Approved by {current_user.name}: {self.current_level.name}.{comment_text}", record
            )

        return self

    @Model.client_callable
    async def action_reject(self, comments: str = None):
        """Reject the approval request."""
        if self.state != "Pending":
            raise UserError("This request is not pending approval.")

        env = env_ctx.get()
        current_user = env.user

        # Verify user can approve (same permissions as approve)
        await self.compute_can_approve()
        if not self.can_current_user_approve:
            raise UserError("You are not authorized to reject this request.")

        # Create rejection entry
        ApprovalEntry = get_model("ApprovalEntry")
        await self.fetch_related("current_level")

        await ApprovalEntry.create(
            request=self,
            level_sequence=self.current_level_sequence,
            level_name=self.current_level.name if self.current_level else "",
            approver=current_user,
            action="Rejected",
            comments=comments,
            action_date=utc_now(),
        )

        # Store level name before state change
        rejected_level_name = self.current_level.name if self.current_level else ""

        self.state = "Rejected"
        await self.save()

        # Log to collaboration
        record = await self._get_target_record()
        reason_text = f" Reason: {comments}" if comments else ""
        await self._log_to_collaboration(f"Rejected by {current_user.name}: {rejected_level_name}.{reason_text}", record)

        # Notify requestor of rejection
        await self._notify_requestor_rejected(
            approver_name=current_user.name, level_name=rejected_level_name, comments=comments
        )

        return self

    @Model.client_callable
    async def action_cancel(self):
        """Cancel the approval request."""
        if self.state != "Pending":
            raise UserError("This request is not pending approval.")

        env = env_ctx.get()
        current_user = env.user

        # Verify user can cancel
        await self.compute_can_cancel()
        if not self.can_current_user_cancel:
            raise UserError("You are not authorized to cancel this request.")

        self.state = "Cancelled"
        await self.save()

        # Log to collaboration
        record = await self._get_target_record()
        await self._log_to_collaboration(f"Approval request cancelled by {current_user.name}.", record)

        return self

    async def action_reset(self):
        """Reset a rejected request back to pending (admin only)."""
        env = env_ctx.get()
        current_user = env.user

        # Only admins can reset
        admin_group = await get_model("Group").filter(identifier="approvals_admin").first()

        can_reset = False
        if admin_group:
            await current_user.fetch_related("groups")
            can_reset = admin_group in (current_user.groups or [])

        if not can_reset:
            raise UserError("Only approval administrators can reset rejected requests.")

        if self.state not in ("Rejected", "Cancelled"):
            raise UserError("Only rejected or cancelled requests can be reset.")

        # Reset to first level
        await self.fetch_related("rule")
        first_level = await self.rule.get_first_level()

        self.state = "Pending"
        self.current_level = first_level
        self.current_level_sequence = first_level.sequence if first_level else 1
        await self.save()

        # Log to collaboration
        record = await self._get_target_record()
        await self._log_to_collaboration(f"Approval request reset to pending by {current_user.name}.", record)

        return self

    async def action_view_record(self):
        """Open the target record in a form view."""
        from fullfinity.engine.action_builder import get_action

        if not self.model or not self.record_id:
            raise UserError("No record associated with this approval request.")

        # The record in its model's own form. Searching WindowAction by the model's NAME raised
        # on every press (`model` is a relation to ModelRegistry, not text) — and would have
        # opened whichever action matched first, not the form the record belongs in.
        return await get_action(model=self.model, record_id=self.record_id)

    async def _check_level_completion(self) -> bool:
        """
        Check if the current level has enough approvals to be complete.
        Returns True if the level is complete.
        """
        if not self.current_level:
            return True

        await self.fetch_related("current_level", "entries")

        # Count DISTINCT approvers at this level — the quorum is people, not clicks.
        approver_ids = {
            e.approver_id
            for e in (self.entries or [])
            if e.level_sequence == self.current_level_sequence and e.action == "Approved"
        }

        if self.current_level.require_all:
            # Need all eligible approvers
            approvers = await self.current_level.get_eligible_approvers()
            return len(approver_ids) >= len(approvers)
        else:
            # Need minimum number
            return len(approver_ids) >= self.current_level.min_approvals

    async def _advance_to_next_level(self) -> bool:
        """
        Advance to the next approval level.
        Returns True if advanced, False if no more levels.
        """
        await self.fetch_related("rule")
        await self.rule.fetch_related("levels")

        if not self.rule.levels:
            return False

        # Sort levels by sequence
        sorted_levels = sorted(self.rule.levels, key=lambda x: x.sequence)

        # Find next level
        next_level = None
        for level in sorted_levels:
            if level.sequence > self.current_level_sequence:
                next_level = level
                break

        if next_level:
            self.current_level = next_level
            self.current_level_sequence = next_level.sequence
            await self.save()
            return True

        return False

    async def _get_target_record(self):
        """Get the target record this approval is for."""
        if not self.model or not self.record_id:
            return None
        try:
            TargetModel = get_model(self.model)
            return await TargetModel.filter(id=self.record_id).first()
        except:
            return None

    async def _log_to_collaboration(self, content: str, record=None):
        """Log a message to the target record's collaboration."""
        if not record:
            record = await self._get_target_record()

        if not record:
            return

        # Check if model has collaborate enabled or has approval rules
        model_cls = record.__class__
        has_collaborate = model_cls._collaborate

        if not has_collaborate:
            # Check if this model has approval rules (which forces collaborate)
            ApprovalRule = get_model("ApprovalRule")
            has_rules = await ApprovalRule.filter(model__model=self.model, active=True).exists()
            if not has_rules:
                return

        try:
            Message = get_model("Message")
            env = env_ctx.get()

            await Message.create(
                content=content,
                model=self.model,
                document=self.record_id,
                message_type="Note",
                author=env.user.contact if env.user else None,
            )
        except Exception as e:
            # Don't fail the approval if collaboration logging fails
            import logging

            logging.warning(f"Failed to log approval message to collaboration: {e}")

    async def _send_approval_notification(self, template_identifier: str, recipients: list, extra_context: dict = None):
        """
        Send email notification to recipients using an email template.

        Args:
            template_identifier: The identifier of the EmailTemplate to use
            recipients: List of User instances to notify
            extra_context: Additional context variables for the template
        """
        import logging

        try:
            env = env_ctx.get()
            EmailTemplate = get_model("EmailTemplate")
            OutgoingMailServer = get_model("OutgoingMailServer")

            # Get the template
            template = await EmailTemplate.filter(identifier=template_identifier).first()

            if not template:
                logging.warning(f"Email template '{template_identifier}' not found")
                return

            # Build base context from approval request
            await self.fetch_related("rule", "current_level", "requestor")

            base_context = {
                "record_name": await self._record_name_for(self.model, self.record_id),
                "model": self.model,
                "rule_name": self.rule.name if self.rule else "",
                "current_level_name": self.current_level.name if self.current_level else "",
                "requestor_name": self.requestor.name if self.requestor else "",
                "state": self.state,
            }

            # Merge with extra context
            if extra_context:
                base_context.update(extra_context)

            # Render through the email template's own renderer. A bare jinja2 Template has no
            # `t()` — and every shipped approval template translates its words with it — so
            # each notification failed to render ("'t' is undefined"), was caught below and
            # logged as a warning: approvers were never emailed.
            rendered = await template.render_template(
                template, "ApprovalRequest", self.id, extra_context=base_context
            )
            rendered_subject = rendered["subject"]
            rendered_content = rendered["content"]

            # Collect recipient emails
            recipient_emails = []
            for user in recipients:
                if user.email:
                    recipient_emails.append(user.email)
                else:
                    await user.fetch_related("contact")
                    if user.contact and user.contact.email:
                        recipient_emails.append(user.contact.email)

            if not recipient_emails:
                return

            # Remove duplicates
            recipient_emails = list(set(recipient_emails))

            # Get author contact for the email
            author_contact = None
            if env.user:
                await env.user.fetch_related("contact")
                author_contact = env.user.contact

            # Send the email
            await OutgoingMailServer.send_email(
                author=author_contact,
                contact_emails=recipient_emails,
                subject=rendered_subject,
                body=rendered_content,
                attachments=[],
                tracking_identifier=f"approval_{self.id}_{template_identifier}",
                layout="Branded",
                send_immediately=False,  # Queue for async sending
            )

        except Exception as e:
            # Don't fail the approval action if email fails
            import logging

            logging.warning(f"Failed to send approval notification email: {e}")

    async def _notify_approvers(self):
        """Notify eligible approvers that their approval is needed."""
        if not self.current_level:
            return

        await self.fetch_related("current_level")
        approvers = await self.current_level.get_eligible_approvers()

        if approvers:
            await self._send_approval_notification(
                template_identifier="approval_request_notification",
                recipients=approvers,
            )

    async def _notify_requestor_approved(
        self, approver_name: str, level_name: str, comments: str = None, is_fully_approved: bool = False
    ):
        """Notify the requestor that their request was approved."""
        if not self.requestor:
            return

        await self.fetch_related("requestor")
        await self._send_approval_notification(
            template_identifier="approval_approved_notification",
            recipients=[self.requestor],
            extra_context={
                "approver_name": approver_name,
                "level_name": level_name,
                "comments": comments or "",
                "is_fully_approved": is_fully_approved,
            },
        )

    async def _notify_requestor_rejected(self, approver_name: str, level_name: str, comments: str = None):
        """Notify the requestor that their request was rejected."""
        if not self.requestor:
            return

        await self.fetch_related("requestor")
        await self._send_approval_notification(
            template_identifier="approval_rejected_notification",
            recipients=[self.requestor],
            extra_context={
                "approver_name": approver_name,
                "level_name": level_name,
                "comments": comments or "",
            },
        )
