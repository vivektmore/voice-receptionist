"""The call page: a browser calls the agent through ACS, and follows the live transcript.

The page is for the owner only, like the front desk page (`front_desk`), which shares the
helpers here. `GET /?key=<ACCESS_KEY>` checks the key in constant time, sets a session
cookie (HttpOnly, Secure, SameSite=Strict, a signed token that expires, never the key
itself) and redirects to `/`, so the key leaves the address bar. Every other route here
needs that cookie.

The live transcript is a Server-Sent Events stream, `GET /api/transcript?caller=<id>`,
keyed by the caller identity `POST /api/token` handed out; it ends with the call.
"""

import base64
import functools
import hashlib
import hmac
import json
import logging
from collections.abc import AsyncIterator
from datetime import timedelta
from importlib import resources
from typing import Literal

import anyio
from fastapi import APIRouter, Query, Request, WebSocket
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)

from receptionist import tokens
from receptionist.calling import Calling

logger = logging.getLogger(__name__)

SESSION_COOKIE = "receptionist_session"
SESSION_LIFETIME = timedelta(hours=12)
KEEPALIVE_SECONDS = 15.0
PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}

# Where the call page may load from and connect to:
# - scripts: this app (call.js) and jsDelivr, which serves the pinned ACS Calling SDK;
# - styles: this app and the page's one inline <style> block, by its hash;
# - connections: this app (the token and the live transcript) and the domains Microsoft
#   lists for the ACS Calling SDK's signaling, registration and telemetry (Azure
#   Communication Services network requirements); call media itself goes over WebRTC;
# - workers and media from blob: URLs, which the SDK may create for its audio.
CALL_SDK_HOSTS = ("*.skype.com", "*.microsoft.com", "*.azure.net", "*.azure.com", "*.office.com")


type Asset = Literal["call.html", "call.js", "front-desk.html", "front-desk.js", "calls.html"]


@functools.cache
def style_hash(page: Asset) -> str:
    """The CSP source for the page's one inline <style> block, which is allowed by its hash."""
    style = asset(page).split("<style>", 1)[1].split("</style>", 1)[0]
    return f"'sha256-{base64.b64encode(hashlib.sha256(style.encode()).digest()).decode()}'"


@functools.cache
def content_security_policy(page: Asset, own_socket: str | None = None) -> str:
    """The policy for one of the owner's calling pages; `own_socket` is the origin of this
    app's own WebSocket, if the page opens one."""
    connect = " ".join(
        f"{scheme}://{host}" for host in CALL_SDK_HOSTS for scheme in ("https", "wss")
    )
    own = "'self'" if own_socket is None else f"'self' {own_socket}"
    return "; ".join(
        [
            "default-src 'self'",
            "script-src 'self' https://cdn.jsdelivr.net",
            f"style-src 'self' {style_hash(page)}",
            f"connect-src {own} {connect}",
            "img-src 'self' data:",
            "media-src 'self' blob:",
            "worker-src 'self' blob:",
            "object-src 'none'",
            "base-uri 'none'",
            "form-action 'none'",
            "frame-ancestors 'none'",
        ]
    )


router = APIRouter()


@functools.cache
def asset(name: Asset) -> str:
    return resources.files("receptionist").joinpath("web", name).read_text(encoding="utf-8")


def _calling(request: Request | WebSocket) -> Calling:
    calling: Calling = request.app.state.calling
    return calling


def _is_access_key(calling: Calling, candidate: str) -> bool:
    expected = calling.settings.access_key.get_secret_value()
    if not expected.strip():
        return False  # fail closed: a blank key never opens the page
    return hmac.compare_digest(candidate.encode(), expected.encode())


def is_owner(request: Request | WebSocket) -> bool:
    """Whether the request carries the owner's session cookie."""
    calling = _calling(request)
    key = calling.settings.access_key
    session = request.cookies.get(SESSION_COOKIE)
    if not key.get_secret_value().strip() or not session:
        return False
    return tokens.is_valid(key, session, "page", "owner", None, calling.clock.now())


def unauthorized() -> Response:
    return Response(
        "This page needs the access key.",
        status_code=401,
        media_type="text/plain",
        headers=PAGE_HEADERS,
    )


def enter_with_key(request: Request, key: str, location: str) -> Response:
    """`?key=<ACCESS_KEY>` on one of the owner's pages: set the session cookie and redirect
    to `location`, so the key leaves the address bar."""
    calling = _calling(request)
    if not _is_access_key(calling, key):
        logger.warning("Refused an owner's page: wrong access key")
        return unauthorized()
    session = tokens.issue(
        calling.settings.access_key,
        "page",
        "owner",
        None,
        SESSION_LIFETIME,
        calling.clock.now(),
    )
    response = RedirectResponse(location, status_code=303, headers=PAGE_HEADERS)
    response.set_cookie(
        SESSION_COOKIE,
        session,
        max_age=int(SESSION_LIFETIME.total_seconds()),
        httponly=True,
        secure=True,
        samesite="strict",
    )
    return response


@router.get("/", include_in_schema=False)
async def call_page(request: Request, key: str | None = Query(default=None)) -> Response:
    if key is not None:
        return enter_with_key(request, key, "/")
    if not is_owner(request):
        return unauthorized()
    return HTMLResponse(
        asset("call.html"),
        headers={**PAGE_HEADERS, "Content-Security-Policy": content_security_policy("call.html")},
    )


@router.get("/call.js", include_in_schema=False)
async def call_script(request: Request) -> Response:
    if not is_owner(request):
        return unauthorized()
    return Response(asset("call.js"), media_type="text/javascript", headers=PAGE_HEADERS)


@router.post("/api/token", include_in_schema=False)
async def caller_token(request: Request) -> Response:
    """A new ACS identity and VoIP token for this page, and the identity it should call."""
    if not is_owner(request):
        return unauthorized()
    calling = _calling(request)
    if calling.settings.automation_paused:
        # Kill switch: no token, so the page cannot place a call the receptionist would refuse.
        return JSONResponse(
            {"error": "the receptionist is paused"}, status_code=503, headers=PAGE_HEADERS
        )
    credentials = await calling.identities.caller()
    target = await calling.agent_id()
    return JSONResponse(
        {
            "token": credentials.token,
            "userId": credentials.user_id,
            "targetId": target,
            "expiresOn": credentials.expires_on.isoformat().replace("+00:00", "Z"),
        },
        headers=PAGE_HEADERS,
    )


@router.get("/api/transcript", include_in_schema=False)
async def transcript(request: Request, caller: str = Query()) -> Response:
    if not is_owner(request):
        return unauthorized()
    calling = _calling(request)
    return StreamingResponse(
        _transcript_events(calling, caller),
        media_type="text/event-stream",
        headers=PAGE_HEADERS,
    )


async def _transcript_events(calling: Calling, caller: str) -> AsyncIterator[str]:
    async with calling.feeds.subscribe(caller) as lines:
        yield ": listening\n\n"
        while True:
            line = None
            ended = False
            with anyio.move_on_after(KEEPALIVE_SECONDS):
                try:
                    line = await lines.receive()
                except anyio.EndOfStream:
                    ended = True
            if ended:
                yield "event: end\ndata: {}\n\n"
                return
            if line is None:
                yield ": keepalive\n\n"
            else:
                yield f"data: {json.dumps({'speaker': line.speaker, 'text': line.text})}\n\n"
