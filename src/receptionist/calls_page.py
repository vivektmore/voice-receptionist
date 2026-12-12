"""The calls page: every call with its outcome and metrics, each call's transcript, and its
recording, streamed through the app.

`GET /calls` lists the latest calls (time, channel, outcome, duration, p50/p95 latency,
cost, handoff status); `GET /calls/{id}` shows one call with its transcript and an audio
player; `GET /calls/{id}/recording` streams the stored recording, so the browser never sees
where it is kept. Like the other owner's pages (see `call_page`), each needs the session
cookie, which `?key=<ACCESS_KEY>` sets.

Pages are rendered on the server with every value escaped, and run no script: the policy
allows the page's own style and the app's own audio, nothing else.
"""

import functools
import html
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from pydantic import ValidationError

from receptionist import call_page
from receptionist.call import TranscriptTurn
from receptionist.calls_log import CallsLog
from receptionist.clinic import CLINIC_TZ
from receptionist.db import Call
from receptionist.front_desk import REASONS
from receptionist.recordings import RECORDING_CONTENT_TYPE

CONTENT_PLACEHOLDER = "<!-- content -->"
NOTHING = "\N{EM DASH}"

OUTCOMES = {
    "completed": "Completed",
    "handed_off": "Handed off",
    "missed_handoff": "Missed handoff",
    "time_limit": "Time limit",
    "caller_silent": "Caller silent",
    "error": "Error",
}
OUTCOME_DETAILS = {
    "never_connected": "never connected",
    "voice_unavailable": "voice service unavailable",
    "failed": "the call failed",
}
CHANNELS = {"browser": "Browser", "phone": "Phone"}
HANDOFFS = {"answered": "Answered", "missed": "Missed"}
RECORDINGS = {
    "off": "Not recorded.",
    "failed": "Not recorded: the recording did not start.",
    "started": "The recording is on its way.",
    "not_stored": "Recorded, but the recording could not be kept.",
}
SPEAKERS = {"caller": "Caller", "agent": "Receptionist"}


@functools.cache
def content_security_policy() -> str:
    return "; ".join(
        [
            "default-src 'none'",
            f"style-src {call_page.style_hash('calls.html')}",
            "media-src 'self'",
            "base-uri 'none'",
            "form-action 'none'",
            "frame-ancestors 'none'",
        ]
    )


# --- Rendering ----------------------------------------------------------------------------


def _e(value: object) -> str:
    return html.escape(str(value))


def local_time(at: datetime) -> str:
    local = at.astimezone(CLINIC_TZ)
    return f"{local:%a, %b} {local.day} {local.year}, {int(local.strftime('%I'))}:{local:%M %p}"


def outcome_text(row: Call) -> str:
    if row.outcome is None:
        return "In progress"
    text = OUTCOMES.get(row.outcome, row.outcome)
    if row.outcome_detail:
        text += f": {OUTCOME_DETAILS.get(row.outcome_detail, row.outcome_detail)}"
    return text


def clock_text(seconds: float | Decimal | None) -> str:
    """Minutes and seconds, as `1:05`."""
    if seconds is None:
        return NOTHING
    minutes, rest = divmod(round(float(seconds)), 60)
    return f"{minutes}:{rest:02d}"


def latency_text(row: Call) -> str:
    if row.latency_ms_p50 is None or row.latency_ms_p95 is None:
        return NOTHING
    return f"{row.latency_ms_p50} / {row.latency_ms_p95} ms"


def cost_text(cost: Decimal | None) -> str:
    return NOTHING if cost is None else f"${cost:.4f}"


def handoff_text(row: Call) -> str:
    return HANDOFFS.get(row.handoff_status or "", NOTHING)


def _table_row(row: Call) -> str:
    cells = [
        f'<a href="/calls/{_e(row.id)}">{_e(local_time(row.started_at))}</a>',
        _e(CHANNELS.get(row.channel, row.channel)),
        _e(outcome_text(row)),
        f'<span class="number">{_e(clock_text(row.duration_seconds))}</span>',
        f'<span class="number">{_e(latency_text(row))}</span>',
        f'<span class="number">{_e(cost_text(row.cost_usd))}</span>',
        _e(handoff_text(row)),
    ]
    return "<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>"


def render_calls(rows: Iterable[Call]) -> str:
    body = "".join(_table_row(row) for row in rows) or (
        '<tr><td colspan="7" class="empty">No calls yet.</td></tr>'
    )
    return (
        "<h1>Calls</h1>"
        "<table><thead><tr>"
        "<th>Time</th><th>Channel</th><th>Outcome</th><th>Duration</th>"
        "<th>Latency p50 / p95</th><th>Cost</th><th>Handoff</th>"
        f"</tr></thead><tbody>{body}</tbody></table>"
    )


def _turns(row: Call) -> list[TranscriptTurn]:
    turns = []
    for turn in row.transcript:
        try:
            turns.append(TranscriptTurn.model_validate(turn))
        except ValidationError:
            continue
    return turns


def render_call(row: Call) -> str:
    facts = [
        ("Time", local_time(row.started_at)),
        ("Channel", CHANNELS.get(row.channel, row.channel)),
        ("Outcome", outcome_text(row)),
        ("Duration", clock_text(row.duration_seconds)),
        ("Latency p50 / p95", latency_text(row)),
        ("Cost", cost_text(row.cost_usd)),
        ("Handoff", handoff_text(row)),
    ]
    reason = (row.handoff_summary or {}).get("reason")
    if isinstance(reason, str):
        facts.append(("Handoff reason", REASONS.get(reason, reason)))
    if row.patient_id is not None:
        facts.append(("Patient", f"#{row.patient_id}"))
    rows = "".join(f"<dt>{_e(term)}</dt><dd>{_e(value)}</dd>" for term, value in facts)

    if row.recording_status == "stored":
        recording = (
            f'<audio controls preload="none" src="/calls/{_e(row.id)}/recording">'
            "Your browser cannot play the recording.</audio>"
        )
    else:
        status = RECORDINGS.get(row.recording_status or "off", RECORDINGS["off"])
        recording = f'<p class="empty">{_e(status)}</p>'

    turns = "".join(
        f'<li class="{_e(turn.speaker)}"><span class="who">{_e(SPEAKERS[turn.speaker])}</span> '
        f'<span class="at">{_e(clock_text(turn.at_seconds))}</span><p>{_e(turn.text)}</p></li>'
        for turn in _turns(row)
    )
    transcript = (
        f'<ol class="transcript">{turns}</ol>' if turns else '<p class="empty">No transcript.</p>'
    )
    return (
        '<p><a href="/calls">All calls</a></p>'
        f"<h1>Call #{_e(row.id)}</h1>"
        f"<dl>{rows}</dl>"
        f"<h2>Recording</h2>{recording}"
        f"<h2>Transcript</h2>{transcript}"
    )


def page(content: str, status_code: int = 200) -> Response:
    return HTMLResponse(
        call_page.asset("calls.html").replace(CONTENT_PLACEHOLDER, content, 1),
        status_code=status_code,
        headers={**call_page.PAGE_HEADERS, "Content-Security-Policy": content_security_policy()},
    )


# --- Routes -------------------------------------------------------------------------------

router = APIRouter()


def _calls_log(request: Request) -> CallsLog:
    log: CallsLog = request.app.state.calls_log
    return log


def not_found() -> Response:
    return page('<p><a href="/calls">All calls</a></p><h1>No such call</h1>', 404)


@router.get("/calls", include_in_schema=False)
async def calls_page(request: Request, key: str | None = None) -> Response:
    if key is not None:
        return call_page.enter_with_key(request, key, "/calls")
    if not call_page.is_owner(request):
        return call_page.unauthorized()
    return page(render_calls(await _calls_log(request).latest()))


@router.get("/calls/{call_id}", include_in_schema=False)
async def call_detail(request: Request, call_id: int, key: str | None = None) -> Response:
    if key is not None:
        return call_page.enter_with_key(request, key, f"/calls/{call_id}")
    if not call_page.is_owner(request):
        return call_page.unauthorized()
    row = await _calls_log(request).get(call_id)
    if row is None:
        return not_found()
    return page(render_call(row))


@router.get("/calls/{call_id}/recording", include_in_schema=False)
async def call_recording(request: Request, call_id: int) -> Response:
    if not call_page.is_owner(request):
        return call_page.unauthorized()
    recording = await _calls_log(request).open_recording(call_id)
    if recording is None:
        return Response(
            "This call has no recording.",
            status_code=404,
            media_type="text/plain",
            headers=call_page.PAGE_HEADERS,
        )
    return StreamingResponse(
        recording.chunks,
        media_type=RECORDING_CONTENT_TYPE,
        headers={
            **call_page.PAGE_HEADERS,
            "Content-Disposition": "inline",
            "Content-Length": str(recording.size),
        },
    )
