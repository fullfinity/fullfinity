# SPDX-License-Identifier: Apache-2.0
"""Per-DB OpenAPI 3.1 spec generator for the shareable API reference (served at /api-docs).

This introspects the *current database's* composed model registry at request time and emits a
standard OpenAPI document grouped by model — so two customers, with different installed modules,
get different specs from the same engine. It is deliberately NOT FastAPI's stock schema (which is a
flat dump of every internal/engine route); instead it expands the generic data endpoints
(`/api/query|fetch|create|update|delete/<Model>`, `/api/execute/<Model>/<method>`,
`/api/generate_report`) into concrete, per-model operations with field-derived request/response
schemas AND worked examples.

Leading-underscore filename → not auto-imported as a route/model; it's a pure helper the
ApiDocsController calls.
"""

import inspect

from fullfinity.engine.base import get_model
from fullfinity.engine.client_callable import client_callable_names
from fullfinity.engine.functions import is_function

# Field-type name (registry `type`) → JSON Schema fragment. Anything unmapped falls back to string.
_SCALAR_SCHEMA = {
    "Char": {"type": "string"},
    "Text": {"type": "string"},
    "Html": {"type": "string"},
    "Email": {"type": "string", "format": "email"},
    "Phone": {"type": "string"},
    "Url": {"type": "string", "format": "uri"},
    "Password": {"type": "string", "format": "password"},
    "Selection": {"type": "string"},
    "Integer": {"type": "integer"},
    "Float": {"type": "number"},
    "Decimal": {"type": "number"},
    "Monetary": {"type": "number"},
    "Boolean": {"type": "boolean"},
    "Date": {"type": "string", "format": "date"},
    "Datetime": {"type": "string", "format": "date-time"},
    "Time": {"type": "string"},
    "JSON": {"type": "object", "additionalProperties": True},
}

# Field types excluded from the writable (create/update) body — they need command syntax or are
# server-managed. M2O/O2O ARE writable (as a plain id), so they're not here.
_NON_WRITABLE_TYPES = {"OneToMany", "ManyToMany"}

# Server-managed fields never accepted in a create/update body (id is assigned/URL-provided; the
# audit + display fields are computed by the framework).
_SERVER_MANAGED = {"id", "display_name", "created_date", "updated_date", "created_by", "updated_by"}

_FILE_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "integer"},
        "url": {"type": "string"},
        "name": {"type": "string"},
    },
    "description": "Attachment reference (write: send the attachment id as an integer).",
}


def _relation_ref_schema(rel: str) -> dict:
    """The nested reference object serialize() emits for a hydrated relation: {id, display_name}."""
    return {
        "type": "object",
        "properties": {"id": {"type": "integer"}, "display_name": {"type": "string"}},
        "description": f"Related {rel}.",
    }


def _field_schema(fmeta: dict, *, for_write: bool) -> dict:
    """JSON Schema for one field from its registry metadata dict.

    Relations differ by direction: on **write** you send a plain id (or a list of ids); on **read**
    serialize() hydrates a ManyToOne/OneToOne to a nested `{id, display_name}` object and a
    OneToMany/ManyToMany to a list of them."""
    ftype = fmeta.get("type")
    if ftype in ("ManyToOne", "OneToOne"):
        rel = fmeta.get("related_model") or "record"
        schema = {"type": "integer", "description": f"ID of the related {rel}."} if for_write else _relation_ref_schema(rel)
    elif ftype in ("OneToMany", "ManyToMany"):
        rel = fmeta.get("related_model") or "record"
        schema = (
            {"type": "array", "items": {"type": "integer"}, "description": f"IDs of related {rel} records."}
            if for_write
            else {"type": "array", "items": _relation_ref_schema(rel), "description": f"Related {rel} records."}
        )
    elif ftype in ("File", "Image", "Binary"):
        schema = {"type": "integer", "description": "Attachment id."} if for_write else dict(_FILE_SCHEMA)
    else:
        schema = dict(_SCALAR_SCHEMA.get(ftype, {"type": "string"}))
        if ftype == "Selection" and fmeta.get("choices"):
            schema["enum"] = list(fmeta["choices"])
        if ftype in ("Char", "Text") and fmeta.get("max_length"):
            schema["maxLength"] = fmeta["max_length"]

    desc_parts = []
    if fmeta.get("description"):
        desc_parts.append(str(fmeta["description"]))
    if fmeta.get("hint"):
        desc_parts.append(str(fmeta["hint"]))
    if desc_parts:
        joined = " — ".join(desc_parts)
        schema["description"] = f"{schema['description']} ({joined})" if "description" in schema else joined
    return schema


def _example_value(fname: str, fmeta: dict, *, for_write: bool):
    """A plausible example value for a field, so requests/responses render filled-in."""
    ftype = fmeta.get("type")
    if fname == "id":
        return 42
    if ftype in ("ManyToOne", "OneToOne"):
        rel = fmeta.get("related_model") or "record"
        return 1 if for_write else {"id": 1, "display_name": f"Example {rel}"}
    if ftype == "Integer":
        return 1
    if ftype in ("OneToMany", "ManyToMany"):
        rel = fmeta.get("related_model") or "record"
        return [1, 2] if for_write else [{"id": 1, "display_name": f"Example {rel}"}]
    if ftype in ("File", "Image", "Binary"):
        return 7 if for_write else {"id": 7, "url": "/filestore/view/7", "name": "document.pdf"}
    if ftype == "Selection":
        choices = fmeta.get("choices") or []
        return choices[0] if choices else "Draft"
    if ftype == "Boolean":
        return True
    if ftype in ("Float", "Decimal", "Monetary"):
        return 19.99
    if ftype == "Date":
        return "2025-01-15"
    if ftype == "Datetime":
        return "2025-01-15T09:30:00Z"
    if ftype == "JSON":
        return {}
    if fname in ("name", "display_name"):
        return "Example " + (fmeta.get("related_model") or "record")
    return str(fmeta.get("description") or "example").split(" — ")[0][:40] or "example"


def _read_schema(model_name: str, fields_meta: dict) -> dict:
    """Full response schema for a record (what serialize() returns), with a worked example."""
    props = {
        "id": {"type": "integer"},
        "display_name": {"type": "string"},
        "created_date": {"type": "string", "format": "date-time"},
        "updated_date": {"type": "string", "format": "date-time"},
    }
    example = {"id": 42, "display_name": f"Example {model_name}",
               "created_date": "2025-01-15T09:30:00Z", "updated_date": "2025-01-15T09:30:00Z"}
    for fname, fmeta in fields_meta.items():
        if fmeta.get("write_only"):
            continue
        props[fname] = _field_schema(fmeta, for_write=False)
        example[fname] = _example_value(fname, fmeta, for_write=False)
    return {"type": "object", "title": model_name, "properties": props, "example": example}


def _write_schema(model_name: str, fields_meta: dict) -> dict:
    """Request body schema for create/update — writable fields only, with an example."""
    props = {}
    required = []
    example = {}
    for fname, fmeta in fields_meta.items():
        if fname in _SERVER_MANAGED or fmeta.get("type") in _NON_WRITABLE_TYPES:
            continue
        if fmeta.get("readonly") or fmeta.get("calculate") or fmeta.get("write_only"):
            continue
        props[fname] = _field_schema(fmeta, for_write=True)
        example[fname] = _example_value(fname, fmeta, for_write=True)
        if fmeta.get("required") and not fmeta.get("has_default"):
            required.append(fname)
    schema = {"type": "object", "title": f"{model_name}Write", "properties": props, "example": example}
    if required:
        schema["required"] = required
    return schema


def _query_schema(model_name: str, fields_meta: dict) -> dict:
    """Per-model search body — `fields`/`order_by` enumerate the model's real field names so a
    reader can see exactly what's queryable without leaving the request body."""
    field_names = list(dict.fromkeys(
        ["id", "display_name", "created_date", "updated_date"]
        + [f for f in fields_meta if not fields_meta[f].get("write_only")]
    ))
    sample = [f for f in field_names if f not in ("created_date", "updated_date")][:3]
    return {
        "type": "object",
        "title": f"{model_name}Query",
        "properties": {
            "filter_str": {
                "type": "string",
                "description": "Q-expression filter, e.g. \"Q(active=True) & Q(state='Posted')\". Omit for all records.",
            },
            "fields": {
                "type": "array",
                "items": {"type": "string", "enum": field_names},
                "description": "Field names to return (dotted paths allowed for relations). Omit for the default set.",
            },
            "order_by": {"type": "array", "items": {"type": "string"}, "description": "e.g. [\"created_date DESC\"]."},
            "page": {"type": "integer", "default": 1},
            "limit": {"type": "integer", "nullable": True, "description": "Page size; null for the default."},
        },
        "example": {"filter_str": "", "fields": sample, "order_by": ["id DESC"], "page": 1, "limit": 50},
    }


def _compute_method_names(fields_meta: dict) -> set:
    names = set()
    for fmeta in fields_meta.values():
        if isinstance(fmeta.get("calculate"), str):
            names.add(fmeta["calculate"])
        if isinstance(fmeta.get("setter"), str):
            names.add(fmeta["setter"])
    return names


def _method_params_schema(method) -> dict:
    """Build the `request_body` object schema from a method signature."""
    props = {}
    try:
        sig = inspect.signature(method)
    except (ValueError, TypeError):
        return {"type": "object", "additionalProperties": True}
    for pname, param in sig.parameters.items():
        if pname in ("self", "cls"):
            continue
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            return {"type": "object", "additionalProperties": True, "properties": props}
        props[pname] = {"description": "" if param.default is inspect.Parameter.empty else f"default: {param.default!r}"}
    return {"type": "object", "properties": props, "additionalProperties": True}


def _method_ops(model_class, model_name: str, tag: str, fields_meta: dict, callable_names: set) -> dict:
    """One `POST /api/execute/<Model>/<method>` operation per method a client may call —
    the same set the endpoint admits (`engine/client_callable.py`), never every public name."""
    skip = _compute_method_names(fields_meta)
    paths = {}
    for name in sorted(callable_names):
        if name in skip:
            continue
        try:
            member = getattr(model_class, name)
        except Exception:
            continue
        if not callable(member) or not (is_function(member) or inspect.ismethod(member)):
            continue
        doc = inspect.getdoc(member) or f"Invoke the `{name}` action on {model_name}."
        paths[f"/api/execute/{model_name}/{name}"] = {
            "post": {
                "tags": [tag],
                "summary": f"{name}()",
                "description": doc,
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "ids": {
                                        "type": "array",
                                        "items": {"type": "integer"},
                                        "description": "Record ids to run the method against (instance methods).",
                                    },
                                    "request_body": _method_params_schema(member),
                                },
                                "example": {"ids": [42], "request_body": {}},
                            }
                        }
                    }
                },
                "responses": {
                    "200": {
                        "description": "Method result.",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"message": {"type": "string"}, "result": {"description": "Return value (shape depends on the method)."}},
                                },
                                "example": {"message": "Method executed successfully", "result": None},
                            }
                        },
                    }
                },
            }
        }
    return paths


async def _report_ops(model_name: str, tag: str) -> dict:
    """One `POST /api/generate_report` operation per ReportAction bound to the model (print/PDF)."""
    paths = {}
    try:
        reports = await get_model("ReportAction").filter(model__name__eq=model_name).all()
    except Exception:
        return paths
    for rep in reports:
        paths[f"/api/generate_report#{rep.id}"] = {  # fragment keeps path keys unique per report
            "post": {
                "tags": [tag],
                "summary": f"Print: {rep.name}",
                "description": f"Generate the '{rep.name}' {rep.report_type} report. POST to `/api/generate_report`.",
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["report_id", "instance_ids"],
                                "properties": {
                                    "report_id": {"type": "integer", "default": rep.id, "description": "ReportAction id."},
                                    "model": {"type": "string", "default": model_name},
                                    "instance_ids": {"type": "array", "items": {"type": "integer"}},
                                },
                                "example": {"report_id": rep.id, "model": model_name, "instance_ids": [42]},
                            }
                        }
                    }
                },
                "responses": {"200": {"description": f"The rendered {rep.report_type} file (bytes)."}},
            }
        }
    return paths


def _crud_ops(model_name: str, tag: str) -> dict:
    ref = {"$ref": f"#/components/schemas/{model_name}"}
    return {
        f"/api/query/{model_name}": {
            "post": {
                "tags": [tag],
                "summary": f"List / search {model_name}",
                "description": "Search records with an optional Q-expression filter, field selection, ordering and paging.",
                "requestBody": {"content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{model_name}Query"}}}},
                "responses": {
                    "200": {
                        "description": "Matching records with a total count.",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "count": {"type": "integer", "description": "Total matching rows (ignores paging)."},
                                        "data": {"type": "array", "items": ref},
                                        "stats": {"type": "object", "nullable": True, "description": "Aggregates, when requested."},
                                    },
                                }
                            }
                        },
                    }
                },
            }
        },
        f"/api/fetch/{model_name}/{{id}}": {
            "post": {
                "tags": [tag],
                "summary": f"Read one {model_name}",
                "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                "requestBody": {"required": False, "content": {"application/json": {"schema": {"type": "object", "properties": {"fields": {"type": "array", "items": {"type": "string"}}}}}}},
                "responses": {"200": {"description": "The record.", "content": {"application/json": {"schema": ref}}}, "404": {"description": "Not found."}},
            }
        },
        f"/api/create/{model_name}": {
            "post": {
                "tags": [tag],
                "summary": f"Create {model_name}",
                "requestBody": {"required": True, "content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{model_name}Write"}}}},
                "responses": {"200": {"description": "The created record.", "content": {"application/json": {"schema": ref}}}},
            }
        },
        f"/api/update/{model_name}/{{id}}": {
            "put": {
                "tags": [tag],
                "summary": f"Update {model_name}",
                "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                "requestBody": {"required": True, "content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{model_name}Write"}}}},
                "responses": {"200": {"description": "The updated record.", "content": {"application/json": {"schema": ref}}}, "404": {"description": "Not found."}},
            }
        },
        f"/api/delete/{model_name}/{{id}}": {
            "delete": {
                "tags": [tag],
                "summary": f"Delete {model_name}",
                "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                "responses": {
                    "200": {
                        "description": "Deleted.",
                        "content": {"application/json": {"schema": {"type": "object", "properties": {"message": {"type": "string"}}}, "example": {"message": "Deleted record successfully."}}},
                    },
                    "403": {"description": "Blocked (e.g. pending approval)."},
                },
            }
        },
    }


def _controller_api_ops(spec_paths: dict, tags_seen: dict) -> None:
    """Document module-owned JSON API routes (paths like `/<module>/api/...`). Web/HTML page routes
    are intentionally excluded — this is an API reference, not a sitemap."""
    try:
        from fullfinity.main import app
        from fullfinity.engine.module_registry import get_module_for_route
    except Exception:
        return
    for route in app.routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        if not path or not methods:
            continue
        if path.startswith("/api/") or path.startswith("/static") or path.startswith("/assets") or "/static/" in path:
            continue
        if "/api/" not in path:
            continue
        module = get_module_for_route(path) or "endpoints"
        tag = f"{module} · endpoints"
        tags_seen.setdefault(tag, f"Custom API endpoints contributed by the {module} module.")
        entry = spec_paths.setdefault(path, {})
        for m in sorted(methods):
            if m in ("HEAD", "OPTIONS"):
                continue
            entry[m.lower()] = {
                "tags": [tag],
                "summary": f"{m} {path}",
                "description": f"Module endpoint (`{module}`). Request/response shape is defined by the module.",
                "responses": {"200": {"description": "OK"}},
            }


def _documented(env, model_name: str):
    """Return the model class if it belongs in the API reference, else None."""
    try:
        model_class = get_model(model_name)
    except Exception:
        return None
    # Structural flags off the composed class carry runtime-resolved values the registry snapshot
    # may miss (e.g. M2M through-tables flagged during cache build).
    if not model_class._api_doc or model_class._is_through_table:
        return None
    return model_class


def build_api_index(env) -> dict:
    """A lightweight table of contents — every documented model grouped by owning module. Drives the
    /api-docs navigator so the browser never has to load the full (thousands-of-operations) spec at
    once; it loads one model's handful of operations on demand."""
    groups: dict = {}
    for model_name in env.model_registry.keys():
        if _documented(env, model_name) is None:
            continue
        info = env.model_registry.get(model_name, {})
        module = info.get("_module") or "other"
        label = info.get("_verbose_name") or model_name
        groups.setdefault(module, []).append({"name": model_name, "label": label})
    modules = [
        {"module": m, "models": sorted(groups[m], key=lambda x: x["label"])}
        for m in sorted(groups)
    ]
    return {"db": env.db_name, "modules": modules,
            "model_count": sum(len(g["models"]) for g in modules)}


async def build_openapi_spec(env, *, title: str | None = None, only_model: str | None = None) -> dict:
    """Build the OpenAPI 3.1 document for the models installed in `env`'s database.

    Pass ``only_model`` to scope the document to a single model (its CRUD + methods + reports). The
    navigator loads specs this way so Swagger UI only ever renders one model at a time — the full,
    unscoped spec (thousands of operations) is available for tooling/export but is too large for any
    browser doc UI to render in one page."""
    paths: dict = {}
    schemas: dict = {}
    tags_seen: dict = {}

    model_names = [only_model] if only_model else sorted(env.model_registry.keys())
    for model_name in model_names:
        model_class = _documented(env, model_name)
        if model_class is None:
            continue
        info = env.model_registry.get(model_name, {})
        fields_meta = info.get("fields", {})
        verbose = info.get("_verbose_name") or model_name
        transient = bool(model_class._transient)

        tag = verbose if verbose not in tags_seen else f"{verbose} ({model_name})"
        tags_seen[tag] = f"{verbose} — model `{model_name}`."

        schemas[model_name] = _read_schema(model_name, fields_meta)
        if not transient:
            schemas[f"{model_name}Write"] = _write_schema(model_name, fields_meta)
            schemas[f"{model_name}Query"] = _query_schema(model_name, fields_meta)
            paths.update(_crud_ops(model_name, tag))

        callable_names = await client_callable_names(model_class, model_name)
        paths.update(_method_ops(model_class, model_name, tag, fields_meta, callable_names))
        paths.update(await _report_ops(model_name, tag))

    if not only_model:
        _controller_api_ops(paths, tags_seen)

    return {
        "openapi": "3.0.3",
        "info": {
            "title": title or f"{env.db_name} API",
            "version": "1.0.0",
            "description": (
                "Auto-generated reference for this workspace's data API. Every model exposes CRUD "
                "(`query`/`fetch`/`create`/`update`/`delete`), its callable methods (`execute`), and "
                "any print/report actions. Each operation shows the exact fields and a worked example.\n\n"
                "**Authenticate with an API key** (Authorize ↑). Create one in "
                "**Settings → General → API Keys**; it is shown once, when you create it. The key "
                "acts as its own service account and carries exactly the access you grant that "
                "account, so a key can never do more than the account behind it.\n\n"
                "A person's sign-in token also works here, but it is not what you want for a "
                "program: it expires within hours and its login requires a human challenge."
            ),
        },
        "servers": [{"url": "/"}],
        "tags": [{"name": name, "description": desc} for name, desc in sorted(tags_seen.items())],
        "paths": paths,
        "components": {
            "schemas": schemas,
            # An API key travels on `Authorization: Bearer ff_…`, so the scheme is HTTP bearer —
            # but naming it `apiKey` is what the reader sees in the Authorize dialog, and a key is
            # what they should be pasting there. A session JWT is still accepted by the same
            # header; it is simply the wrong credential for anything automated.
            "securitySchemes": {
                "apiKey": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": (
                        "Paste an API key (`ff_…`) from Settings → General → API Keys. "
                        "Keys do not expire unless given an expiry date, and are refused "
                        "immediately once revoked."
                    ),
                }
            },
        },
        "security": [{"apiKey": []}],
    }
