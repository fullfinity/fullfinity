"""
Builder API routes for report template editing.
"""

from fastapi import HTTPException, Depends
from typing import Dict, Any, List, Optional
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.template_compiler import compile_template, parse_extension_directives
from jinja2 import Environment, DictLoader, TemplateSyntaxError
import re
import logging

logger = logging.getLogger(__name__)

ROUTER_PREFIX = "/api/builder"


@router.get("/api/builder/templates", dependencies=[Depends(requires_internal)])
async def get_templates():
    """
    Get all report templates with inheritance info.
    """
    env = env_ctx.get()
    ReportTemplate = get_model("ReportTemplate")

    templates = await ReportTemplate.filter().prefetch_related("inherited_template").all()

    result = []
    for template in templates:
        result.append(
            {
                "id": template.id,
                "identifier": template.identifier,
                "name": template.name,
                "template_type": template.template_type,
                "inherited_template": template.inherited_template.identifier if template.inherited_template else None,
                "module": template.module,
            }
        )

    return {"templates": result}


@router.get("/api/builder/template/{template_id}", dependencies=[Depends(requires_internal)])
async def get_template_details(template_id: int):
    """
    Get template content and metadata.
    """
    env = env_ctx.get()
    ReportTemplate = get_model("ReportTemplate")

    template = await ReportTemplate.filter(id=template_id).prefetch_related("inherited_template").first()

    if not template:
        raise HTTPException(status_code=404, detail=f"Template with id {template_id} not found")

    # Get inheritance chain
    inheritance_chain = []
    if template.inherited_template:
        current = template.inherited_template
        while current:
            await current.fetch_related("inherited_template")
            inheritance_chain.append(
                {
                    "id": current.id,
                    "identifier": current.identifier,
                    "name": current.name,
                }
            )
            current = current.inherited_template
        inheritance_chain.reverse()  # Root first

    # Parse extension directives if this is an extension template
    directives = parse_extension_directives(template.content or "")

    return {
        "id": template.id,
        "identifier": template.identifier,
        "name": template.name,
        "content": template.content,
        "template_type": template.template_type,
        "inherited_template": template.inherited_template.identifier if template.inherited_template else None,
        "module": template.module,
        "inheritance_chain": inheritance_chain,
        "directives": directives,
    }


@router.post("/api/builder/template", dependencies=[Depends(requires_internal)])
async def create_template(request_body: Dict[str, Any]):
    """
    Create a new report template.
    """
    env = env_ctx.get()
    ReportTemplate = get_model("ReportTemplate")
    BuilderTemplate = get_model("BuilderTemplate")

    name = request_body.get("name")
    identifier = request_body.get("identifier")
    content = request_body.get("content", "")
    template_type = request_body.get("template_type", "Report")
    inherited_template_identifier = request_body.get("inherited_template")

    if not name or not identifier:
        raise HTTPException(status_code=400, detail="name and identifier are required")

    # Check if identifier already exists
    existing = await ReportTemplate.filter(identifier=identifier).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"Template with identifier '{identifier}' already exists")

    # Validate Jinja syntax
    try:
        jinja_env = Environment(loader=DictLoader({"test": content}))
        jinja_env.get_template("test")
    except TemplateSyntaxError as e:
        raise HTTPException(status_code=400, detail=f"Invalid Jinja syntax: {str(e)}")

    # Handle inherited template
    inherited_template = None
    if inherited_template_identifier:
        inherited_template = await ReportTemplate.filter(identifier=inherited_template_identifier).first()
        if not inherited_template:
            raise HTTPException(status_code=404, detail=f"Template '{inherited_template_identifier}' not found")

    # Create the template
    template_data = {
        "name": name,
        "identifier": identifier,
        "content": content,
        "template_type": template_type,
        "module": "builder",  # Mark as builder-created
    }

    if inherited_template:
        template_data["inherited_template"] = inherited_template.id

    report_template = await ReportTemplate.create(**template_data)

    # Create BuilderTemplate tracking record
    user = env.user
    await BuilderTemplate.create(
        report_template=report_template.id,
        created_by=user.id if user else None,
    )

    logger.info(f"Created builder template: {identifier}")

    return {
        "id": report_template.id,
        "identifier": report_template.identifier,
        "message": "Template created successfully",
    }


@router.put("/api/builder/template/{template_id}", dependencies=[Depends(requires_internal)])
async def update_template(template_id: int, request_body: Dict[str, Any]):
    """
    Update template content.
    """
    env = env_ctx.get()
    ReportTemplate = get_model("ReportTemplate")

    template = await ReportTemplate.filter(id=template_id).first()

    if not template:
        raise HTTPException(status_code=404, detail=f"Template with id {template_id} not found")

    if "content" in request_body:
        content = request_body["content"]

        # Validate Jinja syntax
        try:
            jinja_env = Environment(loader=DictLoader({"test": content}))
            jinja_env.get_template("test")
        except TemplateSyntaxError as e:
            raise HTTPException(status_code=400, detail=f"Invalid Jinja syntax: {str(e)}")

        template.content = content

    if "name" in request_body:
        template.name = request_body["name"]

    if "template_type" in request_body:
        template.template_type = request_body["template_type"]

    await template.save()

    logger.info(f"Updated builder template: {template.identifier}")

    return {
        "id": template.id,
        "identifier": template.identifier,
        "message": "Template updated successfully",
    }


@router.post("/api/builder/template/preview", dependencies=[Depends(requires_internal)])
async def preview_template(request_body: Dict[str, Any]):
    """
    Render template with sample data for preview.
    """
    content = request_body.get("content")
    sample_data = request_body.get("data", {})
    inherited_template_id = request_body.get("inherited_template_id")

    if not content:
        raise HTTPException(status_code=400, detail="content is required")

    env = env_ctx.get()

    templates_dict = {"main": content}

    # If there's an inherited template, include it for preview
    if inherited_template_id:
        ReportTemplate = get_model("ReportTemplate")
        parent = await ReportTemplate.filter(id=inherited_template_id).first()
        if parent:
            templates_dict["parent"] = parent.content

    try:
        jinja_env = Environment(loader=DictLoader(templates_dict))
        template = jinja_env.get_template("main")
        rendered = template.render(**sample_data)

        return {
            "html": rendered,
            "success": True,
        }
    except Exception as e:
        return {
            "html": "",
            "success": False,
            "error": str(e),
        }


@router.get("/api/builder/template/{template_id}/anchors", dependencies=[Depends(requires_internal)])
async def get_template_anchors(template_id: int):
    """
    Extract available anchors (t-name attributes) from a template.
    """
    env = env_ctx.get()
    ReportTemplate = get_model("ReportTemplate")

    template = await ReportTemplate.filter(id=template_id).first()

    if not template:
        raise HTTPException(status_code=404, detail=f"Template with id {template_id} not found")

    content = template.content or ""

    # Find all t-name attributes
    anchor_pattern = r't-name=["\']([^"\']+)["\']'
    matches = re.findall(anchor_pattern, content)

    anchors = list(set(matches))  # Deduplicate
    anchors.sort()

    return {
        "template_id": template_id,
        "anchors": anchors,
    }


@router.get("/api/builder/template/{template_id}/blocks", dependencies=[Depends(requires_internal)])
async def get_template_blocks(template_id: int):
    """
    Extract available blocks from a template.
    Parses Jinja to find {% block %} definitions.
    """
    env = env_ctx.get()
    ReportTemplate = get_model("ReportTemplate")

    template = await ReportTemplate.filter(id=template_id).first()

    if not template:
        raise HTTPException(status_code=404, detail=f"Template with id {template_id} not found")

    content = template.content or ""

    # Find all block definitions using regex
    # Matches {% block name %} ... {% endblock %}
    block_pattern = r"\{%\s*block\s+(\w+)\s*%\}(.*?)\{%\s*endblock\s*%\}"
    matches = re.findall(block_pattern, content, re.DOTALL)

    blocks = []
    for match in matches:
        block_name = match[0]
        block_content = match[1].strip()
        blocks.append(
            {
                "name": block_name,
                "content": block_content,
                "has_content": bool(block_content),
            }
        )

    return {
        "template_id": template_id,
        "blocks": blocks,
    }


@router.post("/api/builder/report-action", dependencies=[Depends(requires_internal)])
async def create_report_action(request_body: Dict[str, Any]):
    """
    Create a report action linking template to model.
    """
    env = env_ctx.get()
    ReportAction = get_model("ReportAction")
    ReportTemplate = get_model("ReportTemplate")
    ModelRegistry = get_model("ModelRegistry")
    PaperFormat = get_model("PaperFormat")

    name = request_body.get("name")
    identifier = request_body.get("identifier")
    template_identifier = request_body.get("template")
    model_name = request_body.get("model")
    paper_format_identifier = request_body.get("paper_format", "paper_a4")
    report_type = request_body.get("report_type", "PDF")

    if not name or not identifier or not template_identifier or not model_name:
        raise HTTPException(status_code=400, detail="name, identifier, template, and model are required")

    # Validate template
    template = await ReportTemplate.filter(identifier=template_identifier).first()
    if not template:
        raise HTTPException(status_code=404, detail=f"Template '{template_identifier}' not found")

    # Validate model
    model = await ModelRegistry.filter(name=model_name).first()
    if not model:
        raise HTTPException(status_code=404, detail=f"Model '{model_name}' not found")

    # Get paper format
    paper_format = await PaperFormat.filter(identifier=paper_format_identifier).first()

    # Create report action
    action = await ReportAction.create(
        name=name,
        identifier=identifier,
        template=template.id,
        model=model.id,
        paper_format=paper_format.id if paper_format else None,
        report_type=report_type,
        module="builder",
    )

    logger.info(f"Created report action: {identifier} for model {model_name}")

    return {
        "id": action.id,
        "identifier": action.identifier,
        "message": "Report action created successfully",
    }
