# SPDX-License-Identifier: Apache-2.0
import base64

from fullfinity.engine.base import *
from fullfinity.engine.middleware import get_base_url, get_registry
from fullfinity.engine.jinja_filters import (
    install_display_filters,
    text_environment,
    untrusted_environment,
    create_date_filter,
    create_translate_function,
    load_translations_for_language,
    get_contact_language_settings,
    get_number_locale,
)
from fullfinity.engine.template_compiler import (
    currency_display_dict,
    format_monetary,
    format_number,
)

from jinja2 import Environment


async def email_globals(serialized_instance, extra_context=None):
    """Universal globals every record-bound render gets, on top of the serialized record — the
    single render-side source for EMAIL_GLOBALS (reference_jinja.py; kept in lockstep by
    test_email_globals_lockstep). `base_url` = the install's public URL for links back to the
    app/portal (a caller may override it, e.g. a store's own domain, via extra_context);
    `company` = the sending company (already on the record when it has one, surfaced here so a
    company-less record still resolves `{{ company }}` chains to nothing rather than erroring).

    The company global carries `brand_color` on TOP of the serialized record, because the brand
    colour is a company-scoped Configuration setting, not a Company column — a template writing
    `{{ company.brand_color }}` validated clean against EMAIL_GLOBALS and then rendered empty,
    since the serialized record has no such key. The report renderer builds its company context
    by hand and injects it the same way."""
    from ._branding import resolve_brand_color

    company = serialized_instance.get("company")
    if isinstance(company, dict):
        company = {**company, "brand_color": await resolve_brand_color(company.get("id"))}
    globals_ctx = {
        "base_url": await get_base_url(),
        "company": company,
    }
    if extra_context:
        globals_ctx.update(extra_context)
    return globals_ctx


async def language_settings_for(instance, recipient=None):
    """(date_format, language_id) for a record, preferring the recipient's language:
    contact's parent → contact → current user → default.

    `recipient` (a Contact) names the reader when the record keeps them under another name
    than `contact` — an event registration's `attendee` — so the email is still written in
    their language rather than the sender's."""
    env = env_ctx.get()

    contact = recipient if recipient is not None else (
        instance.contact if hasattr(instance, "contact") else None
    )
    if contact:
        contact_id = contact.id if hasattr(contact, "id") else contact
        if contact_id:
            date_format, language_id = await get_contact_language_settings(env, contact_id)
            if date_format:
                return (date_format, language_id)

    if env.user:
        user = await get_model("User").filter(id=env.user.id).prefetch_related("language").first()
        if user and user.language:
            return (user.language.date_format or "MM/DD/YYYY", user.language.id)

    return ("MM/DD/YYYY", None)


async def build_render_context(class_name: str, instance_id: int, extra_context: dict = None, recipient=None):
    """The Jinja environment + render context for a record-bound body.

    Shared by EmailTemplate (whole emails) and CannedResponse (fragments an agent inserts), so
    `{{ contact.display_name }}` means the same thing and formats the same way in both. Returns
    (jinja_env, render_ctx, instance)."""
    model_class = get_model(class_name)
    model_registry = get_registry(class_name)

    relation_fields = [
        field_name
        for field_name, field_info in model_registry.items()
        if isinstance(field_info, dict)
        and field_info.get("type") in ["ManyToOne", "OneToOne", "OneToMany", "ManyToMany"]
    ]

    # A CHILD ROW's own single-valued relations, one level deeper — `lines__uom`,
    # `lines__product`. Without them a body can print a line's scalars and nothing else, so
    # `{{ line.quantity }}` renders a bare float with no unit and no idea what precision to
    # round it to, while the same line on the PDF prints "2.50 kg".
    #
    # Both halves below are required and neither works alone. Prefetching hydrates the
    # relation, but `serialize()` with no field list deliberately DROPS a hydrated relation
    # at depth >= 1 (it refuses to pay an N+1 for a path nobody asked for), so the value
    # never reaches the template. Naming the path makes the serializer emit it — but on its
    # own that is what triggers the per-row fetch the drop exists to prevent. Prefetched AND
    # named, the row is already in memory and serializing it costs nothing.
    #
    # One level only, and only ManyToOne/OneToOne: single-valued, already joined, bounded.
    # Recursing further, or pulling a child's own collections, is how this becomes a fan-out
    # over an order's whole object graph for the sake of an email.
    child_paths = []
    for field_name in relation_fields:
        field_info = model_registry.get(field_name) or {}
        if field_info.get("type") not in ("OneToMany", "ManyToMany"):
            continue
        child_model = field_info.get("related_model")
        if not child_model:
            continue
        try:
            child_registry = get_registry(child_model)
        except Exception:
            continue
        for child_field, child_info in child_registry.items():
            if not isinstance(child_info, dict):
                continue
            if child_info.get("type") not in ("ManyToOne", "OneToOne"):
                continue
            # Skip the back-reference to the record we are already rendering (a line's
            # `order`), which would re-serialize the parent inside each of its own children.
            if child_info.get("related_model") == class_name:
                continue
            child_paths.append(f"{field_name}__{child_field}")

    instance = (
        await model_class.filter(id=instance_id)
        .prefetch_related(*relation_fields, *child_paths)
        .first()
    )
    if not instance:
        raise UserError(
            t("{class_name} with id {instance_id} not found", class_name=class_name, instance_id=instance_id)
        )

    date_format, language_id = await language_settings_for(instance, recipient)

    env = env_ctx.get()
    translations = await load_translations_for_language(env, language_id)
    # Punctuation from the same language as the words — the recipient's, for a customer-facing
    # body. Without it a translated email printed American numbers.
    number_format = await get_number_locale(env, language_id=language_id)

    # The top-level half of the field list is every field the model declares. Passing a list
    # at all is what switches the serializer into path-aware mode (which is what lets the
    # child paths through), and the same list is applied as a filter at depth 0 — so it has
    # to name everything, or a template silently loses a field it used to print. The registry
    # is the full declared set, and id/display_name/created_* are always included regardless.
    top_level_fields = [name for name, info in model_registry.items() if isinstance(info, dict)]
    serialized_instance = await serialize(instance, fields=top_level_fields + child_paths)
    if not isinstance(serialized_instance, dict):
        serialized_instance = serialized_instance.dict()

    # Autoescaped: an email body is HTML, and the values printed into it are record data — a
    # contact's name, a line description, a lead typed into the website's form. Unescaped, any
    # of them could put a link or a form into an email that goes out under the company's name.
    # The template's own markup is the template SOURCE, which escaping never touches; rich text
    # on purpose is `|sanitize_html`. A SUBJECT is plain text, so it renders through
    # `text_environment(...)` instead — escaped, "Tom & Jerry" would arrive as "Tom &amp; Jerry".
    jinja_env = untrusted_environment(autoescape=True)
    jinja_env.filters["date"] = create_date_filter(date_format)
    jinja_env.filters["number"] = lambda value, decimals=None, rounding=None: format_number(
        value, decimals, rounding, locale=number_format
    )
    jinja_env.globals["t"] = create_translate_function(translations)

    # The fallback currency for a bare `{{ amount | money }}` — the sending company's. A
    # record that carries its own currency (an order billed in the customer's) should name it
    # explicitly, `{{ total | money(currency) }}`, or a foreign-currency total renders with the
    # company's symbol and decimals.
    currency_ctx = None
    company_data = serialized_instance.get("company")
    if isinstance(company_data, dict):
        curr = company_data.get("currency")
        if isinstance(curr, dict):
            currency_ctx = currency_display_dict(curr)
    jinja_env.filters["money"] = lambda value, currency=None, show_symbol=True: format_monetary(
        value, currency if currency else currency_ctx, show_symbol, locale=number_format
    )
    # The rest of the shared display filters (`sanitize_html`, `nl2br`, `image`, …) — the ones
    # bound above are language-specific and are kept, since this never overwrites a binding.
    install_display_filters(jinja_env)

    return (
        jinja_env,
        {**serialized_instance, **await email_globals(serialized_instance, extra_context)},
        instance,
    )


#: Stands in for each value a template reads from the record, in a subject preview.
_PREVIEW_GAP = "…"


def subject_preview(source):
    """A template subject as a person reads it in a list: the words, with every value the
    record supplies shown as "…".

    The stored subject is Jinja — `{{ t('Payment request {document}', document=document_number) }}`
    — which is meaningful to whoever writes the template and noise to everyone scanning the
    list. Rendering it with no record answers both: `t()` yields its (translated) sentence,
    conditionals take their record-less branch, and each record value becomes a gap. A subject
    this cannot render (a syntax error mid-edit) is shown as written — the form's own check
    reports what is wrong with it.
    """
    if not source or ("{{" not in source and "{%" not in source):
        return source or ""
    from jinja2 import ChainableUndefined

    from fullfinity.engine.i18n import t as translate

    class _Gap(ChainableUndefined):
        def __str__(self):
            return _PREVIEW_GAP

    jinja_env = untrusted_environment(undefined=_Gap)
    # The template author's sentence is the catalogue key, exactly as when the email renders.
    jinja_env.globals["t"] = lambda text, **params: translate(text, **params)  # i18n: diagnostic
    for name in ("date", "number", "money"):
        jinja_env.filters[name] = lambda *args, **kwargs: _PREVIEW_GAP
    try:
        rendered = jinja_env.from_string(source).render()
    except Exception:
        return source
    return " ".join(rendered.split())


class EmailTemplate(Model):
    _verbose_name = "Email Template"
    # A template we reword reaches every database where nobody edited it (shipped_revisions.json).
    _shipped_text_fields = ("name", "subject", "content")
    name = Char(description="Name", max_length=255, required=True, translate=True)
    subject = Char(description="Subject", max_length=255, required=True)
    subject_preview = Char(
        calculate="calc_subject_preview",
        store=False,  # derived from `subject` on every read
        description="Subject Preview",
        hint="The subject as it reads in a sent email, with each value from the record shown as …",
    )
    content = Text(
        description="Content",
    )
    module = Char(
        description="Module",
        max_length=255,
    )
    # System templates are fired programmatically (e.g. approval notifications rendered
    # against a synthetic context, not a picked record). They are NOT user-composable, so
    # they're excluded from the compose/message Template picker. This is the explicit
    # distinction between "no model because generic" and "no model because code-only".
    system = Boolean(
        default=False,
        description="System Template",
        hint="Sent programmatically by a feature; hidden from the manual message composer",
    )
    model = ManyToOne(
        "ModelRegistry",
        description="Model",
        related_name="emailtemplates",
        on_delete="CASCADE",
        # A template renders against a record the user can hold. A junction table has no
        # records of its own to render, so it is never the answer here.
        filter="Q(is_through_table=False)",
    )
    # Email templates are NOT an extension surface — unlike reports (visual builder + overlays),
    # an email body is a simple single-owner document, edited directly. There is no
    # `inherited_template`/`{% add/replace %}` mechanism for emails.
    attachments = ManyToMany(
        "Attachment",
        related_name="emailtemplates",
        through="FkEmailTemplateAttachment",
        description="Attachments",
    )
    report = ManyToOne(
        "ReportAction",
        description="Report to Attach",
        related_name="emailtemplates",
        on_delete="SET NULL",
        hint="Auto-generate and attach this report as PDF",
    )
    from_email = Char(description="From", max_length=255)
    to_email = Char(description="To", max_length=255)
    cc_email = Char(description="CC", max_length=255)
    reply_email = Char(description="Reply To", max_length=255)

    @Model.calculate("subject")
    async def calc_subject_preview(self):
        for record in self:
            record.subject_preview = subject_preview(record.subject)

    async def create(cls, records):
        result = await super().create(records)
        from fullfinity.engine.reference_surfaces import check_email_body_on_save

        await check_email_body_on_save(result)   # content + subject Jinja over the bound model
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        from fullfinity.engine.reference_surfaces import check_email_body_on_save

        await check_email_body_on_save(records)
        return result

    async def _compiled_content(self, email_template):
        """Render the email body directly — emails are NOT an extension surface.

        Email bodies are simple single-owner documents; unlike reports (which have a visual
        builder + overlays), nothing customizes a base email via `{% add/replace %}` directives.
        The extension-compile path was mirrored from reports but is unused and was breaking every
        render on the `extensions` reverse relation. Return the base content as-is."""
        return email_template.content

    async def _get_language_settings(self, instance):
        """
        Get language settings with priority:
        1. Contact's parent contact's language
        2. Contact's language
        3. Current user's language
        4. Default

        Returns:
            tuple: (date_format, language_id)
        """
        return await language_settings_for(instance)
    async def _email_globals(self, serialized_instance, extra_context):
        """See `email_globals` — kept as a method because tests reach it here.

        `core/tests/test_upgrade_report.py` calls it to pin that the globals a template
        renders with stay in lockstep with the ones the upgrade report documents. It has
        no in-repo caller besides that, which is exactly why it looked deletable.
        """
        return await email_globals(serialized_instance, extra_context)

    async def render_template(
        self, email_template: any, class_name: str, instance_id: int, extra_context: dict = None, recipient=None,
    ):
        try:
            # Env + context (record fields, language-bound filters, universal globals) are built
            # by the shared helper — CannedResponse renders fragments through the same one, so a
            # placeholder behaves identically in a whole email and in an inserted snippet.
            jinja_env, render_ctx, instance = await build_render_context(
                class_name, instance_id, extra_context, recipient=recipient,
            )

            template_content = await self._compiled_content(email_template)

            content_template = jinja_env.from_string(template_content)
            subject_template = text_environment(jinja_env).from_string(email_template.subject)
            # Templates translate explicitly via the {{ t('…') }} global (bound to the
            # recipient-language dict in the email Jinja env) — no post-render substitution.
            rendered_content = content_template.render(**render_ctx)
            rendered_subject = subject_template.render(**render_ctx)

            return {"subject": rendered_subject, "content": rendered_content}

        except AttributeError as e:
            raise UserError(t("Failed to fetch related data: {error}", error=e))
        except Exception as e:
            raise UserError(t("An error occurred during template rendering: {error}", error=e))

    async def build_report_attachment(self, class_name: str, instance_id: int, contact=None):
        """Render this template's configured `report` for one record, as an Attachment.

        Returns None when the template has no report configured. The attachment is filed
        against the record itself, so the PDF the customer received is retrievable from
        the document afterwards rather than existing only inside a sent email.

        The PDF renders in the CONTACT's language, not the acting user's — an order
        confirmation is read by the customer, and the send is usually triggered by a
        background job (a payment callback, a cron) whose "current user" is an accident
        of how the request arrived.
        """
        await self.fetch_related("report")
        if not self.report:
            return None
        return await self.render_report_attachment(self.report.id, class_name, instance_id, contact=contact)

    async def render_report_attachment(cls, report_id: int, class_name: str, instance_id: int, contact=None):
        """Render report `report_id` for one record as an Attachment filed on that record.

        The one renderer for a document emailed with its PDF — the template builds through it,
        and so does delivery (`EmailMessage._deliver_email`), which renders a queued email's
        report only when the email leaves: by then the transaction that raised the document
        has committed, and its number is the real one, never a placeholder."""
        from fullfinity.engine.reports import generate_pdf_bytes

        content, filename, _media_type = await generate_pdf_bytes(
            report_id=report_id,
            model=class_name,
            instance_ids=[instance_id],
            contact_id=contact.id if contact else None,
        )

        Attachment = get_model("Attachment")
        # create_from_file takes base64 (it decodes internally). `field` is deliberately
        # omitted: passing model+record+field makes it DELETE the record's existing
        # attachment first, which is right for a single-slot file field and wrong here.
        attachment_id = await Attachment.create_from_file(
            base64.b64encode(content).decode(),
            filename,
            model=class_name,
            record=instance_id,
        )
        return await Attachment.filter(id=attachment_id).first()

    async def send_document(
        self,
        class_name: str,
        instance_id: int,
        *,
        to_emails: list,
        company=None,
        contact=None,
        tracking_identifier: str = None,
        extra_context: dict = None,
        author=None,
        send_immediately: bool = False,
        attach_report: bool = True,
    ):
        """Render this template for one record and queue it — report attached.

        The one server-side way to send a template. `report` ("Auto-generate and attach
        this report as PDF") used to be honoured ONLY by the interactive Send-by-email
        dialog, which reads it off the render endpoint and attaches the PDF in the
        browser. Every automated send — an order confirmation, a cron, a webhook — went
        through `render_template` + `send_email` directly and silently dropped it, so a
        template that plainly says it attaches a PDF sent none.

        Returns the queued mail entry from `send_email`.
        """
        rendered = await self.render_template(self, class_name, instance_id, extra_context)

        # The PDF is NOT rendered here. A document emailed in the transaction that raised it
        # (a shop checkout confirms the order and emails it at once) does not have its number
        # yet — numbers are taken at commit — and a rendered PDF cannot be corrected the way
        # the subject and body text are. So the email carries WHICH report to attach, and
        # delivery renders it when the email leaves, after the commit.
        await self.fetch_related("report")
        report_id = self.report.id if attach_report and self.report else None

        return await get_model("OutgoingMailServer").send_email(
            author=author,
            contact_emails=to_emails,
            subject=rendered["subject"],
            body=rendered["content"],
            attachments=[],
            attach_report=report_id,
            tracking_identifier=tracking_identifier,
            layout="Branded",
            company=company,
            model=class_name,
            document=instance_id,
            contacts=[contact] if contact else None,
            send_immediately=send_immediately,
        )


class FkEmailTemplateAttachment(Model):
    email_template = ManyToOne("EmailTemplate", related_name="emailtemplate_attachments", on_delete="CASCADE")
    attachment = ManyToOne("Attachment", related_name="attachment_emailtemplates", on_delete="CASCADE")
