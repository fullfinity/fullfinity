"""
Contact Form Controller - Handles website contact form submissions.

Sends email to configured recipient using the email infrastructure.
"""

from fastapi import Request
from pydantic import BaseModel
import html

import logging

from fullfinity.engine.base import env_ctx, get_model
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.models import elevate

logger = logging.getLogger(__name__)


class ContactFormSubmission(BaseModel):
    """Contact form submission data."""

    section_id: int  # WebsitePageSection ID to get config
    fields: dict  # Dynamic fields from the form


class ContactController(Controller):
    """Controller for handling contact form submissions."""

    _name = "contact"

    @route("/website/contact/submit", methods=["POST"], auth="public")
    async def submit_contact_form(self, request: Request):
        """
        Handle contact form submission.

        Looks up the section config to get send_to_email and field definitions,
        then sends an email with the form data.
        """
        # Parse request body
        body = await request.json()
        data = ContactFormSubmission(**body)

        with elevate():
            env = env_ctx.get()
            WebsitePageSection = get_model("WebsitePageSection")
            OutgoingMailServer = get_model("OutgoingMailServer")

            # Get the section to retrieve its settings
            section = await WebsitePageSection.filter(id__eq=data.section_id).first()
            if not section:
                return {"success": False, "message": "Contact form section not found"}

            settings = section.settings_data or {}

            # Get configured recipient email
            send_to_email = settings.get("send_to_email")
            if not send_to_email:
                return {"success": False, "message": "Contact form not configured - missing recipient email"}

            # Get field definitions to build a nice email
            field_defs = settings.get("fields", [])
            field_map = {f["id"]: f for f in field_defs}

            # Build email content
            subject_parts = []
            if data.fields.get("subject"):
                subject_parts.append(data.fields["subject"])
            if data.fields.get("name"):
                subject_parts.append(f"from {data.fields['name']}")

            subject = f"Contact Form: {' '.join(subject_parts)}" if subject_parts else "New Contact Form Submission"

            # Build HTML body
            body_lines = [
                "<h2>New Contact Form Submission</h2>",
                "<table style='border-collapse: collapse; width: 100%;'>",
            ]

            for field_id, value in data.fields.items():
                if not value:
                    continue

                # Get field label from definition, or format the ID
                field_def = field_map.get(field_id, {})
                label = field_def.get("label", field_id.replace("_", " ").title())

                # Escape HTML and convert newlines
                escaped_value = html.escape(str(value)).replace("\n", "<br>")

                body_lines.append(
                    f"<tr style='border-bottom: 1px solid #eee;'>"
                    f"<td style='padding: 10px; font-weight: bold; vertical-align: top; width: 150px;'>{html.escape(label)}</td>"
                    f"<td style='padding: 10px;'>{escaped_value}</td>"
                    f"</tr>"
                )

            body_lines.append("</table>")
            email_body = "\n".join(body_lines)

            # Send email using OutgoingMailServer
            try:
                await OutgoingMailServer.send_email(
                    author=None,  # No author contact for public form
                    contact_emails=[send_to_email],
                    subject=subject,
                    body=email_body,
                    attachments=[],
                    tracking_identifier=None,
                    use_company_branding=True,
                    include_signature=False,
                    send_immediately=True,  # Send immediately for contact forms
                )
            except Exception as e:
                return {"success": False, "message": "Failed to send message. Please try again later."}

            # Optional CRM lead capture — no-op unless the website_crm bridge is
            # installed. Never let lead capture break the visitor's submission.
            try:
                await get_model("Website").capture_contact_lead(data.fields, settings)
            except Exception:
                logger.exception("Contact form lead capture failed")

            return {
                "success": True,
                "message": settings.get("success_message", "Thank you for your message. We'll get back to you soon!"),
            }
