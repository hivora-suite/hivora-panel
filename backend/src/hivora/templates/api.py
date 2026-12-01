"""Catalog routes (/api/v1/templates)."""

import re
from typing import Any, Literal

from fastapi import APIRouter
from fastapi.responses import FileResponse
from pydantic import BaseModel

from hivora.core.errors import NotFoundError
from hivora.runtime import Runtime
from hivora.templates.catalog import CatalogEntry
from hivora.templates.compiler import AppContext, build_context
from hivora.templates.expressions import render
from hivora.templates.forms import FormValues
from hivora.templates.icons import MEDIA_TYPES
from hivora.templates.schema import Localized, Template
from hivora.web.deps import RuntimeDep, Viewer

router = APIRouter(tags=["templates"])


class TemplateSummary(BaseModel):
    slug: str
    name: str
    version: str
    category: str
    tags: list[str]
    icon_url: str | None  # served by Hivora from its cache
    description: Localized
    compatible: bool  # supports this host's CPU architecture
    arch: list[str]  # architectures the template runs on
    verified: bool  # adapted and tested for Hivora
    lab: dict[str, Any] | None  # "security-lab" only: kill-chain phase, CVEs, solution…


class TemplateDetail(TemplateSummary):
    links: dict[str, str]
    requirements: dict[str, Any]
    form: dict[str, Any]
    services: list[str]
    manifest: str  # raw YAML, for the advanced mode
    default_zone: str | None  # zone slug the template suggests (pre-selected if it exists)
    # Where its ports are published by default: "public" (one on the Internet), "lan", or
    # None (nothing published, or a VPN server: its own port, nothing to choose).
    default_access: Literal["public", "lan"] | None
    # Files the form takes before the first start (game.uploads): the first one whose
    # ``when`` matches the form is offered.
    uploads: list[dict[str, Any]] = []


def icon_url(rt: Runtime, slug: str) -> str | None:
    return f"/api/v1/templates/{slug}/icon" if rt.icons.path(slug) else None


def summary(rt: Runtime, entry: CatalogEntry, *, solution: bool = True) -> TemplateSummary:
    m = entry.template.metadata
    # The list leaves the labs' solutions out (long guides, over 1 MB in all): one lab's
    # detail carries it.
    exclude = None if solution else {"solution"}
    return TemplateSummary(
        slug=m.slug,
        name=m.name,
        version=m.version,
        category=m.category,
        tags=m.tags,
        icon_url=icon_url(rt, m.slug),
        description=m.description,
        compatible=entry.supports(rt.catalog.host_arch()),
        arch=list(entry.template.requirements.arch),
        verified=m.verified,
        lab=m.lab.model_dump(mode="json", exclude=exclude) if m.lab else None,
    )


@router.get("")
async def list_templates(_: Viewer, rt: RuntimeDep) -> list[TemplateSummary]:
    # off at install (install.env): games and security labs are hidden from the catalog.
    games, labs = rt.settings.games, rt.settings.labs
    hidden = {c for c, on in (("games", games), ("security-lab", labs)) if not on}
    return [summary(rt, e, solution=False) for e in rt.catalog.entries()
            if e.template.metadata.category not in hidden]  # fmt: skip


@router.get("/{slug}")
async def get_template(slug: str, _: Viewer, rt: RuntimeDep) -> TemplateDetail:
    entry = rt.catalog.get(slug)
    t = entry.template
    form = t.form.model_dump(by_alias=True, exclude_none=True)
    context = build_context(AppContext("", "", 0), rt.apps.planner.host, FormValues(), [])
    host = {"host": context["host"]}
    for f in (f for part in form.values() if isinstance(part, list) for f in part):
        d = f.get("default")
        # Host facts are known now: show them in the form (app.* stays for the backend).
        if isinstance(d, str) and set(re.findall(r"\{\{\s*(\w+)", d)) == {"host"}:
            f["default"] = render(d, host) or d
    return TemplateDetail(
        **summary(rt, entry).model_dump(), links=t.metadata.links,
        requirements=t.requirements.model_dump(exclude_none=True),
        form=form,
        services=list(t.services), manifest=entry.manifest, default_zone=t.defaults.zone,
        default_access=default_access(t),
        uploads=[u.model_dump(mode="json") for u in t.game.uploads] if t.game else [],
    )  # fmt: skip


def default_access(t: Template) -> Literal["public", "lan"] | None:
    exposures = {p.exposure for svc in t.services.values() for p in svc.ports
                 if not p.exposure_field}  # fmt: skip
    if t.vpn is not None:
        return None
    return "public" if "public" in exposures else "lan" if "lan" in exposures else None


@router.get("/{slug}/icon")
async def get_icon(slug: str, _: Viewer, rt: RuntimeDep) -> FileResponse:
    path = rt.icons.path(slug)
    if path is None:
        raise NotFoundError("no icon")
    return FileResponse(
        path,
        media_type=MEDIA_TYPES[path.suffix.lstrip(".")],
        headers={
            "Cache-Control": "private, max-age=86400",
            "X-Content-Type-Options": "nosniff",
            # Third-party SVG: never executable, even if opened directly.
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
        },
    )
