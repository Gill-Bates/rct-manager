#!/usr/bin/env python3
#
# app/admin/ui.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Server-rendered administration pages."""

import logging
import re
import sys
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from ipaddress import ip_address
from pathlib import Path

import markdown as _markdown
import nh3
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app import __build__, __version__
from app.admin.api import _public_scheme, admin_session
from app.core.limits import MAX_POWER_W, MAX_USABLE_CAPACITY_WH

_log = logging.getLogger(__name__)
_ROOT = Path(__file__).resolve().parent
_TEMPLATES = Jinja2Templates(directory=str(_ROOT / "templates"))
NAV_ITEMS = (
    ("dashboard", "Overview", "dashboard"),
    ("inverters", "Inverters", "solar_power"),
    ("energy", "Energy Manager", "bolt"),
    ("tsdb", "TSDB", "storage"),
    ("prometheus", "Prometheus", "monitoring"),
    ("tokens", "API tokens", "key"),
    ("settings", "Settings", "settings"),
    ("about", "About", "info"),
)
_PAGES = {slug for slug, _, _ in NAV_ITEMS}
_CHANGELOG = _ROOT.parent.parent / "CHANGELOG.md"
_DEPENDENCIES = ("argon2-cffi", "cryptography", "fastapi", "jinja2", "pydantic", "pydantic-settings", "starlette", "uvicorn")
# Allowed HTML tags/attrs for sanitizing the Markdown-rendered changelog.
_CHANGELOG_ALLOWED_TAGS = {
    "h1", "h2", "h3", "h4", "h5", "h6", "p", "br", "hr", "ul", "ol", "li", "a", "strong", "em", "b",
    "i", "code", "pre", "blockquote", "table", "thead", "tbody", "tr", "th", "td", "dl", "dt", "dd",
    "abbr", "sup", "sub", "details", "summary",
}
_CHANGELOG_ALLOWED_ATTRS = {"a": {"href", "title"}, "abbr": {"title"}, "details": {"open"}}
_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


_HOST = re.compile(r"[A-Za-z0-9.-]{1,253}")


def _page_headers(request: Request) -> dict[str, str]:
    """Pages may probe their own host on any port, so a listener port change can be followed.

    The reconnect monitor checks /health on the new port; 'self' alone would block that request.
    """
    host = request.url.hostname or ""
    if ":" in host:
        try:
            ip_address(host)
        except ValueError:
            return _HEADERS
        host = f"[{host}]"
    elif not _HOST.fullmatch(host):
        return _HEADERS
    policy = _HEADERS["Content-Security-Policy"].replace(
        "connect-src 'self';", f"connect-src 'self' {_public_scheme(request)}://{host}:*;"
    )
    return {**_HEADERS, "Content-Security-Policy": policy}


class _AdminStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        # Dotfiles (e.g. local tool state such as .omc/) are never public.
        if any(part.startswith(".") for part in path.replace("\\", "/").split("/")):
            raise HTTPException(404)
        response = await super().get_response(path, scope)
        response.headers.update(_HEADERS)
        return response


def _redirect(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303, headers={**_HEADERS, "Cache-Control": "no-store"})


def _render(request: Request, template: str, context: dict):
    context = {
        "app_version": __version__,
        "build_hash": __build__,
        "copyright_year": datetime.now(UTC).year,
        "nav": NAV_ITEMS,
        "max_power_kw": MAX_POWER_W / 1000,
        "max_capacity_kwh": MAX_USABLE_CAPACITY_WH / 1000,
        **context,
    }
    return _TEMPLATES.TemplateResponse(
        request, template, context, headers={**_page_headers(request), "Cache-Control": "no-store"}
    )


def _destination(session: dict | None) -> str:
    if session is None:
        return "/login"
    if session.get("must_change_password"):
        return "/change-password"
    return "/ui/dashboard"


def _render_changelog() -> str:
    """Render CHANGELOG.md to sanitized HTML.

    nh3 enforces the tag/attribute allowlists above, so the result is safe to insert with |safe.
    """
    try:
        raw = _CHANGELOG.read_text(encoding="utf-8")
        rendered = _markdown.markdown(raw, extensions=["extra", "sane_lists"])
        return nh3.clean(
            rendered,
            tags=_CHANGELOG_ALLOWED_TAGS,
            attributes=_CHANGELOG_ALLOWED_ATTRS,
            url_schemes={"http", "https", "mailto"},
            strip_comments=True,
        )
    except (OSError, UnicodeDecodeError) as exc:
        _log.warning("Failed to read changelog: %s", exc)
        return "<p>Failed to read changelog.</p>"
    except RecursionError:
        _log.warning("Changelog markdown is too deeply nested to render safely")
        return "<p>Changelog could not be rendered.</p>"
    except (ValueError, TypeError) as exc:
        _log.warning("Failed to render changelog: %s", exc)
        return "<p>Failed to render changelog.</p>"


def _about_context() -> dict:
    dependencies = []
    for package in _DEPENDENCIES:
        try:
            installed = version(package)
        except PackageNotFoundError:
            installed = "Not installed"
        dependencies.append((package, installed))
    return {
        "app_version": __version__,
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "dependencies": dependencies,
        "changelog_html": _render_changelog(),
    }


def install_ui(app: FastAPI) -> None:
    """Register administration pages and local static assets."""
    app.mount("/admin/static", _AdminStaticFiles(directory=str(_ROOT / "static")), name="admin-static")

    @app.get("/", include_in_schema=False)
    def index(request: Request) -> RedirectResponse:
        return _redirect(_destination(admin_session(request)))

    @app.get("/login", include_in_schema=False)
    def login(request: Request):
        session = admin_session(request)
        if session is not None:
            return _redirect(_destination(session))
        return _render(request, "login.html", {"page": "login"})

    @app.get("/change-password", include_in_schema=False)
    def change_password(request: Request):
        session = admin_session(request)
        if session is None:
            return _redirect("/login")
        return _render(request, "change_password.html", {"page": "change-password", "must_change_password": session["must_change_password"]})

    @app.get("/ui/{page}", include_in_schema=False)
    def page(request: Request, page: str):
        if page not in _PAGES:
            return _redirect("/")
        session = admin_session(request)
        destination = _destination(session)
        if destination != "/ui/dashboard":
            return _redirect(destination)
        # While the mandatory disclaimer is unaccepted the dashboard is the only reachable page; it
        # hosts the non-dismissable modal, so a direct /ui/<page> cannot bypass it.
        if page != "dashboard" and session is not None and session.get("disclaimer_required"):
            return _redirect("/ui/dashboard")
        context = {"page": page}
        if page == "about":
            context.update(_about_context())
        return _render(request, f"{page}.html", context)
