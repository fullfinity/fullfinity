from fullfinity.engine.base import *


class WebsiteCrmBridge(Model):
    """Capture website contact-form submissions as CRM leads.

    Overrides the base Website.capture_contact_lead no-op hook (called by the
    contact controller after the notification email). Maps the common contact
    fields onto a new CrmLead so website enquiries land in the pipeline.
    """

    __inherit__ = "Website"

    async def capture_contact_lead(cls, fields, settings):
        fields = fields or {}

        def val(*keys):
            for k in keys:
                v = fields.get(k)
                if v and str(v).strip():
                    return str(v).strip()
            return None

        name = val("name", "full_name")
        email = val("email")
        phone = val("phone", "mobile")
        subject = val("subject")
        message = val("message", "comments", "comment", "enquiry")

        # No usable contact handle → nothing to capture.
        if not (email or name or phone):
            return None

        title = subject or (f"Website enquiry from {name}" if name else "Website enquiry")

        CrmLead = get_model("CrmLead")
        return await CrmLead.create(
            name=title,
            contact_name=name,
            email_from=email,
            phone=phone,
            description=message,
        )
