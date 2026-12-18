"""Owner login: one password from ``DASHBOARD_PASSWORD``, kept in a signed session cookie."""

import secrets
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse, Response

router = APIRouter()


class LoginRequired(Exception):
    """Raised by ``require_login``; the app turns it into a redirect to ``/login``."""


def require_login(request: Request) -> None:
    if not request.session.get("logged_in"):
        raise LoginRequired


def _password_matches(request: Request, given: str) -> bool:
    expected = request.app.state.deps.settings.dashboard_password.get_secret_value()
    # An empty DASHBOARD_PASSWORD must never let anyone in.
    if not expected:
        return False
    return secrets.compare_digest(given.encode(), expected.encode())


@router.get("/login")
def login_page(request: Request) -> Response:
    return request.app.state.templates.TemplateResponse(request, "login.html", {"error": None})


@router.post("/login")
def login(request: Request, password: Annotated[str, Form()] = "") -> Response:
    if not _password_matches(request, password):
        return request.app.state.templates.TemplateResponse(
            request, "login.html", {"error": "Wrong password."}, status_code=401
        )
    # Start from an empty session so nothing set before login carries over.
    request.session.clear()
    request.session["logged_in"] = True
    return RedirectResponse("/", status_code=303)


@router.post("/logout")
def logout(request: Request) -> Response:
    request.session.clear()
    return RedirectResponse("/login", status_code=303)
