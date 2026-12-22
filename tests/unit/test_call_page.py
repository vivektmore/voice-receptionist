"""The call page's session, assets and live transcript (no database, ACS faked)."""

import base64
import hashlib
from collections.abc import AsyncIterator
from datetime import timedelta

import anyio
import httpx2
import pytest
from fastapi import FastAPI

from fakes.fake_acs import CALLER_ID, FakeCallControl, FakeIdentities
from fakes.fake_clock import FakeClock
from receptionist.call_page import SESSION_COOKIE, SESSION_LIFETIME
from receptionist.calling import Calling
from receptionist.config import Settings
from receptionist.media_bridge import TranscriptLine
from receptionist.server import create_app

pytestmark = pytest.mark.anyio

WAIT = 5


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    app = create_app(settings)
    calling: Calling = app.state.calling
    calling.control = FakeCallControl()
    calling.identities = FakeIdentities()
    calling.clock = FakeClock()
    return app


@pytest.fixture
async def owner(app: FastAPI, settings: Settings) -> AsyncIterator[httpx2.AsyncClient]:
    """A client holding the page's session cookie."""
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="https://testserver"
    ) as client:
        response = await client.get(
            f"/?key={settings.access_key.get_secret_value()}", follow_redirects=True
        )
        assert response.status_code == 200  # the page, after the redirect
        yield client


async def test_the_page_and_its_script_carry_no_store_and_no_framing(
    owner: httpx2.AsyncClient,
) -> None:
    page = await owner.get("/")
    script = await owner.get("/call.js")

    assert page.headers["cache-control"] == "no-store"
    assert page.headers["x-frame-options"] == "DENY"
    assert page.headers["referrer-policy"] == "no-referrer"
    assert script.headers["content-type"].startswith("text/javascript")
    policy = dict(
        directive.strip().split(" ", 1)
        for directive in page.headers["content-security-policy"].split(";")
    )
    assert policy["script-src"] == "'self' https://cdn.jsdelivr.net"
    assert policy["default-src"] == "'self'"
    assert policy["frame-ancestors"] == "'none'"
    assert policy["object-src"] == "'none'"
    assert "'unsafe-inline'" not in page.headers["content-security-policy"]
    style = page.text.split("<style>", 1)[1].split("</style>", 1)[0]
    digest = base64.b64encode(hashlib.sha256(style.encode()).digest()).decode()
    assert policy["style-src"] == f"'self' 'sha256-{digest}'"
    assert policy["connect-src"].startswith("'self' ")
    assert "communication-calling@1.46.1" in script.text


async def test_the_session_expires(app: FastAPI, owner: httpx2.AsyncClient) -> None:
    clock: FakeClock = app.state.calling.clock
    clock.jump((SESSION_LIFETIME + timedelta(seconds=1)).total_seconds())

    assert (await owner.get("/")).status_code == 401
    assert (await owner.get("/call.js")).status_code == 401
    assert (await owner.post("/api/token")).status_code == 401


async def test_a_forged_session_is_refused(app: FastAPI) -> None:
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="https://testserver",
        cookies={SESSION_COOKIE: "99999999999.forged"},
    ) as client:
        assert (await client.get("/")).status_code == 401
        assert (await client.get(f"/api/transcript?caller={CALLER_ID}")).status_code == 401


async def test_the_transcript_streams_the_callers_lines_until_the_call_ends(
    app: FastAPI, owner: httpx2.AsyncClient
) -> None:
    calling: Calling = app.state.calling
    bodies: list[str] = []

    async def follow() -> None:
        response = await owner.get("/api/transcript", params={"caller": CALLER_ID})
        assert response.headers["content-type"].startswith("text/event-stream")
        bodies.append(response.text)

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(follow)
            while not calling.feeds.listening(CALLER_ID):
                await anyio.sleep(0.01)
            calling.feeds.publish(CALLER_ID, TranscriptLine("agent", "Thanks for calling."))
            calling.feeds.publish(CALLER_ID, TranscriptLine("caller", 'I said "hi" <b>'))
            calling.feeds.end(CALLER_ID)

    assert bodies == [
        ": listening\n\n"
        'data: {"speaker": "agent", "text": "Thanks for calling."}\n\n'
        'data: {"speaker": "caller", "text": "I said \\"hi\\" <b>"}\n\n'
        "event: end\ndata: {}\n\n"
    ]


async def test_a_quiet_transcript_keeps_its_connection_alive(
    app: FastAPI, owner: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("receptionist.call_page.KEEPALIVE_SECONDS", 0.01)
    calling: Calling = app.state.calling
    bodies: list[str] = []

    async def follow() -> None:
        bodies.append((await owner.get("/api/transcript", params={"caller": CALLER_ID})).text)

    with anyio.fail_after(WAIT):
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(follow)
            while not calling.feeds.listening(CALLER_ID):
                await anyio.sleep(0.01)
            await anyio.sleep(0.05)
            calling.feeds.end(CALLER_ID)

    assert ": keepalive\n\n" in bodies[0]


async def test_no_call_token_while_the_receptionist_is_paused(settings: Settings) -> None:
    paused = create_app(settings.model_copy(update={"automation_paused": True}))
    calling: Calling = paused.state.calling
    calling.identities = FakeIdentities()
    calling.clock = FakeClock()
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=paused), base_url="https://testserver"
    ) as client:
        await client.get(f"/?key={settings.access_key.get_secret_value()}", follow_redirects=True)
        response = await client.post("/api/token")

    assert response.status_code == 503
    assert response.json() == {"error": "the receptionist is paused"}
