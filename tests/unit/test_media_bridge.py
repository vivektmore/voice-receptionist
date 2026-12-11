"""The pieces of the media bridge: live transcript feeds, the transcript tap and playback
timing."""

import logging
from typing import Any

import anyio
import pytest
from starlette.websockets import WebSocketState

from fakes.fake_clock import FakeClock
from fakes.fake_voice_session import FakeVoiceSession
from receptionist.media_bridge import (
    TRANSCRIPT_BUFFER,
    CallLine,
    PlaybackTracker,
    TranscriptFeeds,
    TranscriptLine,
    TranscriptTap,
)
from receptionist.voice_session import AgentTranscript, AudioOut, UserTranscript

pytestmark = pytest.mark.anyio

WAIT = 5
ONE_SECOND = 48_000


async def test_a_feed_gets_the_lines_of_its_caller_until_the_call_ends() -> None:
    feeds = TranscriptFeeds()
    received: list[TranscriptLine] = []

    with anyio.fail_after(WAIT):
        async with feeds.subscribe("caller-1") as lines:
            feeds.publish("caller-1", TranscriptLine("agent", "Hello."))
            feeds.publish("caller-2", TranscriptLine("agent", "Not for this page."))
            feeds.publish("caller-1", TranscriptLine("caller", "Hi."))
            feeds.end("caller-1")
            async for line in lines:
                received.append(line)

    assert received == [TranscriptLine("agent", "Hello."), TranscriptLine("caller", "Hi.")]
    assert not feeds.listening("caller-1")


async def test_lines_nobody_listens_to_are_dropped() -> None:
    feeds = TranscriptFeeds()

    feeds.publish("caller-1", TranscriptLine("agent", "Hello."))
    feeds.end("caller-1")  # nothing to end

    assert not feeds.listening("caller-1")


async def test_a_newer_page_replaces_the_older_one() -> None:
    feeds = TranscriptFeeds()

    with anyio.fail_after(WAIT):
        async with feeds.subscribe("caller-1") as older:
            async with feeds.subscribe("caller-1") as newer:
                feeds.publish("caller-1", TranscriptLine("agent", "Hello."))
                assert [line async for line in older] == []
                assert newer.receive_nowait() == TranscriptLine("agent", "Hello.")
            assert not feeds.listening("caller-1")


async def test_a_page_that_falls_behind_loses_lines_rather_than_stalling_the_call() -> None:
    feeds = TranscriptFeeds()

    async with feeds.subscribe("caller-1") as lines:
        for number in range(TRANSCRIPT_BUFFER + 5):
            feeds.publish("caller-1", TranscriptLine("agent", str(number)))
        assert lines.statistics().current_buffer_used == TRANSCRIPT_BUFFER


async def test_the_tap_publishes_finished_lines_and_passes_everything_on() -> None:
    events = [
        UserTranscript("I'd like a", final=False),
        UserTranscript("I'd like a checkup.", final=True),
        AudioOut(b"\x01\x00"),
        AgentTranscript("Sure, what day suits you?"),
    ]
    session = FakeVoiceSession(events)
    published: list[TranscriptLine] = []
    tap = TranscriptTap(session, published.append)

    seen = [event async for event in tap.events()]
    await tap.send_audio(b"\x02\x00")
    await tap.say("One moment.")
    await tap.send_function_result("c1", {"ok": True}, respond=False)
    await tap.close()

    assert seen == events
    assert published == [
        TranscriptLine("caller", "I'd like a checkup."),
        TranscriptLine("agent", "Sure, what day suits you?"),
    ]
    assert session.audio_sent == [b"\x02\x00"]
    assert session.said == ["One moment."]
    assert session.function_results == [("c1", {"ok": True})]
    assert session.responded == [False]
    assert session.closed


def test_playback_runs_in_real_time_from_when_audio_was_sent() -> None:
    playback = PlaybackTracker()
    assert playback.remaining(10.0) == 0.0

    playback.sent(ONE_SECOND, now=10.0)
    playback.sent(ONE_SECOND // 2, now=10.2)  # queued behind the first second

    assert playback.remaining(10.0) == pytest.approx(1.5)
    assert playback.remaining(11.0) == pytest.approx(0.5)
    assert playback.remaining(12.0) == 0.0

    playback.sent(ONE_SECOND, now=20.0)  # after a pause, it plays from when it was sent
    assert playback.remaining(20.5) == pytest.approx(0.5)

    playback.stopped(now=20.6)  # StopAudio dropped the rest
    assert playback.remaining(20.6) == 0.0


class BrokenSocket:
    """A media socket whose caller has gone: every send and close fails."""

    client_state = WebSocketState.CONNECTED

    def __init__(self) -> None:
        self.sends = 0

    async def send_text(self, message: str) -> None:
        self.sends += 1
        raise RuntimeError("socket gone")

    async def close(self) -> None:
        raise RuntimeError("socket gone")


async def test_a_line_whose_caller_has_gone_stops_sending(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="receptionist.media_bridge")
    socket = BrokenSocket()
    line = CallLine(socket, FakeClock(), anyio.Event())  # type: ignore[arg-type]

    await line.play(b"\x00\x00" * 480)
    await line.stop_audio()
    await line.close()

    assert socket.sends == 1
    assert "The media socket took no more audio: RuntimeError" in caplog.text


async def test_closing_a_line_that_fails_to_close_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="receptionist.media_bridge")
    socket: Any = BrokenSocket()
    line = CallLine(socket, FakeClock(), anyio.Event())

    await line.close()
    await line.close()

    assert caplog.text.count("Closing the media socket failed: RuntimeError") == 1
