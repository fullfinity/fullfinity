from fullfinity.engine.base import *
from datetime import datetime


class ApprovalRequest(Model):
    """Tracks approval state for a specific record."""

    _verbose_name = "Approval Request"
    _collaborate = True
    _order_by = ["created_date DESC"]

    # Polymorphic reference to the target record
    model = Char(
        max_length=255,
        required=True,
        index=True,
        description="Model",
        hint="The model name of the record being approved",
    )
    record_id = Integer(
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
        if self.model and self.record_id:
            try:
                TargetModel = get_model(self.model)
                record = await TargetModel.filter(id=self.record_id).first()
                if record:
                    # dynamic: TargetModel is resolved at runtime from self.model;
                    # `name` is not guaranteed on every model — fall back if absent.
                    self.record_name = (
                        record.display_name or getattr(record, "name", None) or f"{self.model} #{self.record_id}"
                    )
                else:
                    self.record_name = f"{self.model} #{self.record_id} (deleted)"
            except:
                self.record_name = f"{self.model} #{self.record_id}"
        else:
            self.record_name = ""

    @Model.calculate("rule")
    async def compute_rule_name(self):
        if self.rule:
            await self.fetch_related("rule")
            self.rule_name = self.rule.name
        else:
            self.rule_name = ""

    @Model.calculate("current_level")
    async def compute_current_level_name(self):
        if self.current_level:
            await self.fetch_related("current_level")
            self.current_level_name = self.current_level.name
        else:
            self.current_level_name = ""

    @Model.calculate("current_level")
    async def compute_approvers_display(self):
        if self.state != "Pending" or not self.current_level:
            self.approvers_display = ""
            return

        await self.fetch_related("current_level")
        approvers = await self.current_level.get_eligible_approvers()
        if approvers:
            names = [a.name for a in approvers[:3]]
            if len(approvers) > 3:
                names.append(f"+{len(approvers) - 3} more")
            self.approvers_display = ", ".join(names)
        else:
            self.approvers_display = "No approvers configured"

    async def compute_can_approve(self):
        if self.state != "Pending":
            self.can_current_user_approve = False
            return

        env = env_ctx.get()
        current_user = env.user

        # Check if user is approvals admin
        admin_group = await get_model("Group").filter(identifier="approvals_admin").first()
        if admin_group:
            await current_user.fetch_related("groups")
            if admin_group in (current_user.groups or []):
                self.can_current_user_approve = True
                return

        # Check if user is eligible approver at current level
        if self.current_level:
            await self.fetch_related("current_level")
            approvers = await self.current_level.get_eligible_approvers()
            self.can_current_user_approve = current_user.id in [a.id for a in approvers]
        else:
            self.can_current_user_approve = False

    async def compute_can_cancel(self):
        if self.state != "Pending":
            self.can_current_user_cancel = False
            return

        env = env_ctx.get()
        current_user = env.user

        # Approvals admin can always cancel
        admin_group = await get_model("Group").filter(identifier="approvals_admin").first()
        if admin_group:
            await current_user.fetch_related("groups")
            if admin_group in (current_user.groups or []):
                self.can_current_user_cancel = True
                return

        # Check if requestor can cancel
        if self.rule and self.requestor:
            await self.fetch_related("rule", "requestor")
            if self.rule.allow_requestor_cancel and self.requestor.id == current_user.id:
                self.can_current_user_cancel = True
                return

        self.can_current_user_cancel = False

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
            raise UserError(f"Approval rule '{rule.name}' has no approval levels configured.")

        request = await cls.create(
            model=model_name,
            record_id=record.id,
            rule=rule,
            state="Pending",
            current_level=first_level,
            current_level_sequence=first_level.sequence,
            requestor=env.user,
        )

        # Log to chatter if model supports it
        await request._log_to_chatter(f"Approval requested: {rule.name}. Awaiting {first_level.name} approval.", record)

        # Send email notification to approvers
        await request._notify_approvers()

        return request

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
        await self.fetch_related("current_level")

        await ApprovalEntry.create(
            request=self,
            level_sequence=self.current_level_sequence,
            level_name=self.current_level.name if self.current_level else "",
            approver=current_user,
            action="Approved",
            comments=comments,
            action_date=datetime.now(),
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
                self.state = "Approved"
                await self.save()

                # Get target record for chatter
                record = await self._get_target_record()
                await self._log_to_chatter(f"Fully approved. All approval levels completed.", record)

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
                await self._log_to_chatter(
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
            await self._log_to_chatter(
                f"Approved by {current_user.name}: {self.current_level.name}.{comment_text}", record
            )

        return self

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
            action_date=datetime.now(),
        )

        # Store level name before state change
        rejected_level_name = self.current_level.name if self.current_level else ""

        self.state = "Rejected"
        await self.save()

        # Log to chatter
        record = await self._get_target_record()
        reason_text = f" Reason: {comments}" if comments else ""
        await self._log_to_chatter(f"Rejected by {current_user.name}: {rejected_level_name}.{reason_text}", record)

        # Notify requestor of rejection
        await self._notify_requestor_rejected(
            approver_name=current_user.name, level_name=rejected_level_name, comments=comments
        )

        return self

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

        # Log to chatter
        record = await self._get_target_record()
        await self._log_to_chatter(f"Approval request cancelled by {current_user.name}.", record)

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

        # Log to chatter
        record = await self._get_target_record()
        await self._log_to_chatter(f"Approval request reset to pending by {current_user.name}.", record)

        return self

    async def action_view_record(self):
        """Open the target record in a form view."""
        from fullfinity.engine.core.models.action_builder import get_action

        if not self.model or not self.record_id:
            raise UserError("No record associated with this approval request.")

        # Find a window action for this model
        WindowAction = get_model("WindowAction")
        action = await WindowAction.filter(model=self.model).first()

        if action:
            return await get_action(action.id, global_filter=f"Q(id={self.record_id})", ctx={"form_view_mode": True})

        raise UserError(f"No action found for model {self.model}")

    async def _check_level_completion(self) -> bool:
        """
        Check if the current level has enough approvals to be complete.
        Returns True if the level is complete.
        """
        if not self.current_level:
            return True

        await self.fetch_related("current_level", "entries")

        # Count approvals at this level
        level_approvals = [
            e
            for e in (self.entries or [])
            if e.level_sequence == self.current_level_sequence and e.action == "Approved"
        ]

        if self.current_level.require_all:
            # Need all eligible approvers
            approvers = await self.current_level.get_eligible_approvers()
            return len(level_approvals) >= len(approvers)
        else:
            # Need minimum number
            return len(level_approvals) >= self.current_level.min_approvals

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

    async def _log_to_chatter(self, content: str, record=None):
        """Log a message to the target record's chatter."""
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
                type="System Notification",
                author=env.user.contact if env.user else None,
            )
        except Exception as e:
            # Don't fail the approval if chatter logging fails
            import logging

            logging.warning(f"Failed to log approval message to chatter: {e}")

    async def _send_approval_notification(self, template_identifier: str, recipients: list, extra_context: dict = None):
        """
        Send email notification to recipients using an email template.

        Args:
            template_identifier: The identifier of the EmailTemplate to use
            recipients: List of User instances to notify
            extra_context: Additional context variables for the template
        """
        import logging
        from jinja2 import Template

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
                "record_name": self.record_name or f"{self.model} #{self.record_id}",
                "model": self.model,
                "rule_name": self.rule.name if self.rule else "",
                "current_level_name": self.current_level.name if self.current_level else "",
                "requestor_name": self.requestor.name if self.requestor else "",
                "state": self.state,
            }

            # Merge with extra context
            if extra_context:
                base_context.update(extra_context)

            # Render template
            subject_template = Template(template.subject)
            content_template = Template(template.content)

            rendered_subject = subject_template.render(**base_context)
            rendered_content = content_template.render(**base_context)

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
