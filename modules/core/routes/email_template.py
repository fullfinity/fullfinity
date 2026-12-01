# SPDX-License-Identifier: Apache-2.0
from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict
from fullfinity.engine.base import *

from fullfinity.modules.core.models.email_template import EmailTemplate


# Pydantic model for incoming request data
class RenderRequest(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    template_id: int
    model_name: str
    instance_id: int


class EmailTemplateController(Controller):
    _name = "email_template"

    @route("/api/render-template", methods=["POST"], auth="internal")
    async def render_template(self, request: Request, payload: RenderRequest):
        # Get the EmailTemplate by template_id, including report relation
        email_template = await EmailTemplate.filter(id=payload.template_id).prefetch_related("report").get()

        # Dynamically get the model class from its name
        model_class = get_model(payload.model_name)

        if not model_class:
            raise HTTPException(status_code=404, detail=f"Model {payload.model_name} not found")

        # Render the template content with the given instance_id
        rendered_content = await email_template.render_template(
            email_template=email_template, class_name=payload.model_name, instance_id=payload.instance_id
        )

        # rendered_content already has {subject, content} - add report_id if configured
        response = rendered_content
        if email_template.report:
            response["report_id"] = email_template.report.id

        return response
