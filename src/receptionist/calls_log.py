"""Each call's record: saved to its row when the call ends, told as one JSON log line, and
its recording copied into the app's recording storage once Call Automation has it.

`CallsLog` plugs into the calling service's hooks:
- `save_call` (`on_call_finished`): the record's outcome, duration, transcript, latency
  percentiles, token counts, cost and patient id go on the call's row;
- `call_abandoned` (`on_call_abandoned`): a call that never reached the end of a
  conversation (its media never connected, for one) is closed as outcome `error`, with why
  in `outcome_detail` and its duration counted from answering;
- `recording_ready` (`on_recording_ready`, run in the background once Event Grid has been
  answered): the recording is downloaded from Call Automation through its SDK, written to
  the `RecordingStore` under a key (never a URL), and then deleted from Call Automation's
  storage. Without a store it is marked not stored.

Event Grid delivers at least once, so a recording event may come again after its file was
copied and deleted: a recording already stored under its key is left as it is, and a copy
that fails or runs past `COPY_TIMEOUT_SECONDS` marks the recording not stored only if no
recording is stored for the call (a stored one is never undone).

Latency: `latency_ms_p50` and `latency_ms_p95` are the record's own, worked out from its
per-turn latencies (nearest rank, `call.percentile`): null when no turn was timed, and with
one timed turn both are that turn's latency. `turns_timed` says how many turns they cover.

The log line for a call (one JSON object, through `log_setup`) carries the calls page's
fields (time, channel, outcome, duration, latency, cost, handoff status) and counts, and the
patient id: never a name, phone number, transcript text or anything else from the handoff
summary but its reason.
"""

import logging
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import anyio
from sqlalchemy import Engine, select, update

from receptionist.acs import RecordingReady
from receptionist.call import CallRecord
from receptionist.calling import AbandonedCall, CallContext, Calling, RecordingStatus
from receptionist.db import Call, RecordingState, session_scope
from receptionist.recordings import RecordingStore, StoredRecording, recording_key

logger = logging.getLogger(__name__)

CALLS_SHOWN = 100
# The most copying one recording may take: a 5-minute MP3 is a few megabytes, so this is
# room for a slow link, not a slow file. A copy that takes longer is given up on.
COPY_TIMEOUT_SECONDS = 120.0
DURATION_QUANTUM = Decimal("0.001")  # the precision of `calls.duration_seconds`

# What a call's recording status at its end means for its row.
RECORDING_STATES: dict[RecordingStatus, RecordingState] = {
    "off": "off",
    "pending": "failed",  # the call ended before its recording could start
    "started": "started",
    "failed": "failed",
}


def _seconds(value: float) -> Decimal:
    return Decimal(str(value)).quantize(DURATION_QUANTUM)


def log_fields(row: Call) -> dict[str, Any]:
    """What the log tells of a finished call: ids, the page's fields and counts."""
    summary = row.handoff_summary or {}
    return {
        "event": "call_finished",
        "call_id": row.id,
        "channel": row.channel,
        "started_at": row.started_at.isoformat(),
        "ended_at": row.ended_at.isoformat() if row.ended_at else None,
        "outcome": row.outcome,
        "outcome_detail": row.outcome_detail,
        "duration_seconds": (
            float(row.duration_seconds) if row.duration_seconds is not None else None
        ),
        "latency_ms_p50": row.latency_ms_p50,
        "latency_ms_p95": row.latency_ms_p95,
        "turns_timed": row.turns_timed,
        "input_audio_tokens": row.input_audio_tokens,
        "output_audio_tokens": row.output_audio_tokens,
        "text_tokens": row.text_tokens,
        "cost_usd": str(row.cost_usd) if row.cost_usd is not None else None,
        "handoff_status": row.handoff_status,
        "handoff_reason": summary.get("reason"),
        "recording": row.recording_status,
        "patient_id": row.patient_id,
    }


def log_call(row: Call) -> None:
    """The call's one log line: with `log_setup`'s JSON formatter, its fields are the
    line's own."""
    logger.info("Call %s finished", row.id, extra={"fields": log_fields(row)})


class CallsLog:
    """Saves call records and recordings, and reads them back for the calls page."""

    def __init__(self, calling: Calling, engine: Engine, store: RecordingStore | None) -> None:
        self._calling = calling
        self._engine = engine
        self.store = store
        self.copy_timeout_seconds = COPY_TIMEOUT_SECONDS

    # --- Hooks for the calling service ---

    async def save_call(self, record: CallRecord, context: CallContext) -> None:
        """The app's `on_call_finished`: the record goes on the call's row."""

        def write() -> Call | None:
            with session_scope(self._engine) as session:
                # Locked, so a recording stored meanwhile is not marked as still on its way.
                row = session.get(Call, record.call_id, with_for_update=True)
                if row is None:
                    return None
                row.ended_at = record.ended_at
                row.outcome = record.outcome
                row.outcome_detail = None
                row.duration_seconds = _seconds(record.duration_seconds)
                row.transcript = [turn.model_dump(mode="json") for turn in record.transcript]
                row.latency_ms_p50 = record.latency_ms_p50
                row.latency_ms_p95 = record.latency_ms_p95
                row.turns_timed = len(record.turn_latencies_ms)
                row.input_audio_tokens = record.usage.input_audio_tokens
                row.output_audio_tokens = record.usage.output_audio_tokens
                row.text_tokens = record.usage.text_tokens
                row.cost_usd = record.cost_usd
                row.patient_id = record.patient_id
                if row.recording_status is None:
                    row.recording_status = RECORDING_STATES[context.recording]
                return row

        row = await anyio.to_thread.run_sync(write)
        if row is None:
            logger.error("Call %s: no row to save the call's record to", record.call_id)
            return
        log_call(row)

    async def call_abandoned(self, abandoned: AbandonedCall) -> None:
        """The app's `on_call_abandoned`: the call's row is closed as an error, unless it
        was closed already."""
        context = abandoned.context

        def write() -> Call | None:
            with session_scope(self._engine) as session:
                row = session.get(Call, context.call_id, with_for_update=True)
                if row is None or row.outcome is not None:
                    return None
                row.ended_at = abandoned.ended_at
                row.outcome = "error"
                row.outcome_detail = abandoned.reason
                seconds = (abandoned.ended_at - row.started_at).total_seconds()
                row.duration_seconds = _seconds(max(seconds, 0.0))
                if row.recording_status is None:
                    row.recording_status = RECORDING_STATES[context.recording]
                return row

        row = await anyio.to_thread.run_sync(write)
        if row is None:
            logger.warning("Call %s: no open row to close", context.call_id)
            return
        log_call(row)

    async def recording_ready(self, recording: RecordingReady) -> None:
        """The app's `on_recording_ready`: copy the recording into the store, once."""
        call_id = recording.call_id
        if call_id is None:
            logger.warning("Recording %s is of no call of ours; not stored", recording.recording_id)
            return
        if self.store is None:
            logger.warning("Call %s: recording not stored: no recording storage is set", call_id)
            await self._not_stored(call_id)
            return
        if not recording.content_locations:
            logger.warning("Call %s: recording not stored: it has no audio file", call_id)
            await self._not_stored(call_id)
            return
        key = recording_key(call_id, recording.recording_id)
        if await self._stored_under(call_id) == key:
            # A delivery again: Call Automation's file may be gone, and the copy is kept.
            logger.info("Call %s: recording %s is already stored", call_id, recording.recording_id)
            return
        try:
            with anyio.move_on_after(self.copy_timeout_seconds) as copying:
                await self.store.put(key, self._download(recording.content_locations))
        except Exception as exc:
            logger.error(
                "Call %s: recording not stored: copying it failed: %s", call_id, type(exc).__name__
            )
            await self._not_stored(call_id)
            return
        if copying.cancelled_caught:
            logger.error(
                "Call %s: recording not stored: copying it timed out after %.0f s",
                call_id,
                self.copy_timeout_seconds,
            )
            await self._not_stored(call_id)
            return
        await self._stored(call_id, key)
        logger.info("Call %s: recording %s stored", call_id, recording.recording_id)
        await self._delete_from_call_automation(call_id, recording)

    async def _download(self, locations: list[str]) -> AsyncIterator[bytes]:
        """The recording's files, one after another (MP3 files join end to end)."""
        for location in locations:
            async for chunk in self._calling.control.download_recording(location):
                yield chunk

    async def _delete_from_call_automation(self, call_id: int, recording: RecordingReady) -> None:
        """The copy is the one kept: Call Automation's own is deleted at once."""
        for location in recording.delete_locations:
            try:
                await self._calling.control.delete_recording(location)
            except Exception as exc:
                logger.warning(
                    "Call %s: deleting the recording from Call Automation failed: %s",
                    call_id,
                    type(exc).__name__,
                )

    async def _stored_under(self, call_id: int) -> str | None:
        """The key of the call's stored recording, if one is stored."""

        def read() -> str | None:
            with session_scope(self._engine) as session:
                return session.scalar(
                    select(Call.recording_key).where(
                        Call.id == call_id, Call.recording_status == "stored"
                    )
                )

        return await anyio.to_thread.run_sync(read)

    async def _stored(self, call_id: int, key: str) -> None:
        await self._mark(call_id, "stored", key)

    async def _not_stored(self, call_id: int) -> None:
        """Never over a stored recording: a failed copy of a delivery that came again must
        not lose the copy already made."""
        await self._mark(call_id, "not_stored", None, keep_stored=True)

    async def _mark(
        self, call_id: int, state: RecordingState, key: str | None, *, keep_stored: bool = False
    ) -> None:
        def write() -> None:
            statement = update(Call).where(Call.id == call_id)
            if keep_stored:
                statement = statement.where(Call.recording_status.is_distinct_from("stored"))
            with session_scope(self._engine) as session:
                session.execute(statement.values(recording_status=state, recording_key=key))

        await anyio.to_thread.run_sync(write)

    # --- Reading back ---

    async def latest(self, limit: int = CALLS_SHOWN) -> list[Call]:
        """The latest calls, newest first."""

        def read() -> list[Call]:
            with session_scope(self._engine) as session:
                return list(
                    session.scalars(
                        select(Call).order_by(Call.started_at.desc(), Call.id.desc()).limit(limit)
                    )
                )

        return await anyio.to_thread.run_sync(read)

    async def get(self, call_id: int) -> Call | None:
        def read() -> Call | None:
            with session_scope(self._engine) as session:
                return session.get(Call, call_id)

        return await anyio.to_thread.run_sync(read)

    async def open_recording(self, call_id: int) -> StoredRecording | None:
        """The stored recording of a call, or None when it has none."""
        if self.store is None:
            return None
        row = await self.get(call_id)
        if row is None or row.recording_status != "stored" or row.recording_key is None:
            return None
        return await self.store.open(row.recording_key)

    async def aclose(self) -> None:
        if self.store is not None:
            await self.store.aclose()
