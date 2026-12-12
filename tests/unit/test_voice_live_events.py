"""Mapping Voice Live server events to `VoiceEvent`s, and building client events.

The raw events are shaped like the examples in the Voice Live API reference (2026-04-10).
"""

import base64
import json
from typing import Any

import pytest

from receptionist.voice_session import (
    AgentTranscript,
    AudioOut,
    FunctionCall,
    ResponseDone,
    ResponseStarted,
    ServerEventParser,
    SessionError,
    SpeechStarted,
    SpeechStopped,
    TurnLatency,
    Usage,
    UserTranscript,
    audio_append_event,
    build_session_update,
    function_output_event,
    response_cancel_event,
    response_create_event,
    say_event,
    session_tools,
)


def _audio_delta(pcm16: bytes) -> dict[str, Any]:
    return {
        "type": "response.audio.delta",
        "response_id": "resp_1",
        "item_id": "item_1",
        "output_index": 0,
        "content_index": 0,
        "delta": base64.b64encode(pcm16).decode("ascii"),
    }


def _function_call_item(call_id: str, name: str, arguments: str, status: str) -> dict[str, Any]:
    return {
        "id": f"item_{call_id}",
        "object": "realtime.item",
        "type": "function_call",
        "status": status,
        "name": name,
        "call_id": call_id,
        "arguments": arguments,
    }


def _response_done(
    output: list[dict[str, Any]], status: str = "completed", **extra: Any
) -> dict[str, Any]:
    return {
        "type": "response.done",
        "response": {
            "id": "resp_1",
            "object": "realtime.response",
            "status": status,
            "status_details": None,
            "output": output,
            "usage": {
                "total_tokens": 87,
                "input_tokens": 52,
                "output_tokens": 35,
                "input_token_details": {"cached_tokens": 0, "text_tokens": 45, "audio_tokens": 7},
                "output_token_details": {"text_tokens": 15, "audio_tokens": 20},
            },
            **extra,
        },
    }


@pytest.fixture
def parser() -> ServerEventParser:
    return ServerEventParser()


def test_session_update_configures_audio_turns_voice_and_tools() -> None:
    event = build_session_update(
        instructions="Be helpful.", voice="en-US-AvaNeural", tools=session_tools()
    )

    assert event["type"] == "session.update"
    session = event["session"]
    assert session["instructions"] == "Be helpful."
    assert session["modalities"] == ["text", "audio"]
    assert session["voice"] == {"name": "en-US-AvaNeural", "type": "azure-standard"}
    assert session["input_audio_format"] == "pcm16"
    assert session["input_audio_sampling_rate"] == 24000
    assert session["output_audio_format"] == "pcm16"
    assert session["turn_detection"]["type"] == "azure_semantic_vad"
    assert session["turn_detection"]["interrupt_response"] is True
    assert session["turn_detection"]["create_response"] is True
    assert session["input_audio_transcription"] == {"model": "azure-speech", "language": "en"}
    assert session["tool_choice"] == "auto"
    assert [tool["name"] for tool in session["tools"]] == [t["name"] for t in session_tools()]
    json.dumps(event)  # must be plain JSON


def test_client_events_have_the_documented_shapes() -> None:
    assert audio_append_event(b"\x01\x02") == {
        "type": "input_audio_buffer.append",
        "audio": base64.b64encode(b"\x01\x02").decode("ascii"),
    }
    assert function_output_event("call_123", {"slots": []}) == {
        "type": "conversation.item.create",
        "item": {"type": "function_call_output", "call_id": "call_123", "output": '{"slots": []}'},
    }
    assert response_create_event() == {"type": "response.create"}
    assert response_cancel_event() == {"type": "response.cancel"}
    assert say_event("Hello there.") == {
        "type": "response.create",
        "response": {
            "pre_generated_assistant_message": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "Hello there."}],
            }
        },
    }


def test_audio_delta_becomes_audio_out(parser: ServerEventParser) -> None:
    assert parser.feed(_audio_delta(b"\x10\x20"), now=1.0) == [AudioOut(b"\x10\x20")]


def test_caller_transcripts_are_partial_then_final(parser: ServerEventParser) -> None:
    delta = {
        "type": "conversation.item.input_audio_transcription.delta",
        "item_id": "item_1",
        "content_index": 0,
        "delta": "I'd like to",
    }
    completed = {
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item_1",
        "content_index": 0,
        "transcript": "I'd like to book a cleaning.",
    }

    assert parser.feed(delta, now=1.0) == [UserTranscript("I'd like to", final=False)]
    assert parser.feed(completed, now=1.1) == [
        UserTranscript("I'd like to book a cleaning.", final=True)
    ]


def test_agent_transcript_is_reported_when_done(parser: ServerEventParser) -> None:
    delta = {"type": "response.audio_transcript.delta", "response_id": "r", "delta": "Sure"}
    done = {
        "type": "response.audio_transcript.done",
        "response_id": "resp_1",
        "item_id": "item_1",
        "output_index": 0,
        "content_index": 0,
        "transcript": "Sure, what day works for you?",
    }

    assert parser.feed(delta, now=1.0) == []
    assert parser.feed(done, now=1.1) == [AgentTranscript("Sure, what day works for you?")]


def test_turn_latency_runs_from_end_of_speech_to_first_audio(parser: ServerEventParser) -> None:
    started = {"type": "input_audio_buffer.speech_started", "audio_start_ms": 0, "item_id": "i"}
    stopped = {"type": "input_audio_buffer.speech_stopped", "audio_end_ms": 900, "item_id": "i"}

    assert parser.feed(started, now=10.0) == [SpeechStarted()]
    assert parser.feed(stopped, now=11.0) == [SpeechStopped()]
    assert parser.feed(_audio_delta(b"\x00"), now=11.6421) == [
        TurnLatency(ms=642),
        AudioOut(b"\x00"),
    ]
    # Only the first audio of the turn counts.
    assert parser.feed(_audio_delta(b"\x01"), now=11.9) == [AudioOut(b"\x01")]


def test_speech_resuming_restarts_the_latency_clock(parser: ServerEventParser) -> None:
    parser.feed({"type": "input_audio_buffer.speech_stopped"}, now=1.0)
    parser.feed({"type": "input_audio_buffer.speech_started"}, now=1.2)
    assert parser.feed(_audio_delta(b"\x00"), now=1.5) == [AudioOut(b"\x00")]

    parser.feed({"type": "input_audio_buffer.speech_stopped"}, now=2.0)
    assert parser.feed(_audio_delta(b"\x00"), now=2.5)[0] == TurnLatency(ms=500)


def test_response_done_yields_its_end_then_completed_function_calls_then_usage(
    parser: ServerEventParser,
) -> None:
    event = _response_done(
        [
            _function_call_item(
                "call_1", "find_patient", '{"full_name": "Ann Lee"}', status="completed"
            ),
            _function_call_item("call_2", "check_availability", '{"type_code": "cle', "incomplete"),
            {"id": "item_m", "type": "message", "role": "assistant", "content": []},
        ]
    )

    assert parser.feed(event, now=1.0) == [
        ResponseDone(),
        FunctionCall(call_id="call_1", name="find_patient", arguments={"full_name": "Ann Lee"}),
        Usage(input_audio_tokens=7, output_audio_tokens=20, text_tokens=60),
    ]


def test_cancelled_response_runs_no_function_calls(parser: ServerEventParser) -> None:
    event = _response_done(
        [_function_call_item("call_1", "find_patient", "{}", status="completed")],
        status="cancelled",
    )

    assert parser.feed(event, now=1.0) == [
        ResponseDone(),
        Usage(input_audio_tokens=7, output_audio_tokens=20, text_tokens=60),
    ]


@pytest.mark.parametrize("arguments", ["not json", "[1, 2]", ""])
def test_unreadable_function_arguments_become_empty(
    parser: ServerEventParser, arguments: str
) -> None:
    event = _response_done([_function_call_item("call_1", "find_patient", arguments, "completed")])

    assert parser.feed(event, now=1.0)[1] == FunctionCall(
        call_id="call_1", name="find_patient", arguments={}
    )


def test_function_call_without_a_status_counts_as_completed(parser: ServerEventParser) -> None:
    item = _function_call_item("call_1", "find_patient", "{}", "completed")
    del item["status"]

    assert parser.feed(_response_done([item]), now=1.0)[1] == FunctionCall(
        call_id="call_1", name="find_patient", arguments={}
    )


@pytest.mark.parametrize("missing", ["call_id", "name"])
def test_function_call_without_an_id_or_name_is_a_session_error(
    parser: ServerEventParser, missing: str
) -> None:
    broken = _function_call_item("call_1", "find_patient", "{}", "completed")
    del broken[missing]
    valid = _function_call_item("call_2", "find_patient", "{}", "completed")

    events = parser.feed(_response_done([broken, valid]), now=1.0)

    assert events[:3] == [
        ResponseDone(),
        SessionError("Voice Live sent a function call without a call_id or name."),
        FunctionCall(call_id="call_2", name="find_patient", arguments={}),
    ]
    assert len([event for event in events if isinstance(event, FunctionCall)]) == 1


def test_response_without_usage_reports_none(parser: ServerEventParser) -> None:
    event = {"type": "response.done", "response": {"status": "completed", "output": []}}

    assert parser.feed(event, now=1.0) == [ResponseDone()]


def test_failed_response_is_a_session_error(parser: ServerEventParser) -> None:
    event = _response_done(
        [],
        status="failed",
        status_details={"type": "failed", "error": {"code": "x", "message": "Model overloaded"}},
    )

    assert parser.feed(event, now=1.0)[:2] == [ResponseDone(), SessionError("Model overloaded")]


def test_failed_response_without_details_still_errors(parser: ServerEventParser) -> None:
    event = {"type": "response.done", "response": {"status": "failed"}}

    assert parser.feed(event, now=1.0) == [ResponseDone(), SessionError("The response failed.")]


def test_error_event_is_a_session_error(parser: ServerEventParser) -> None:
    event = {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "code": "invalid_value",
            "message": "Invalid value for 'voice'.",
            "param": "session.voice",
            "event_id": "evt_1",
        },
    }

    assert parser.feed(event, now=1.0) == [SessionError("Invalid value for 'voice'.")]
    assert parser.feed({"type": "error"}, now=1.0) == [SessionError("Unknown Voice Live error.")]


def test_a_new_response_is_reported(parser: ServerEventParser) -> None:
    event = {"type": "response.created", "response": {"id": "resp_2", "status": "in_progress"}}

    assert parser.feed(event, now=1.0) == [ResponseStarted()]


def test_cancelling_when_no_response_is_running_is_not_an_error(
    parser: ServerEventParser,
) -> None:
    event = {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "code": "response_cancel_not_active",
            "message": "Cancellation failed: no active response found",
        },
    }

    assert parser.feed(event, now=1.0) == []


def test_asking_for_a_response_while_one_is_running_is_not_an_error(
    parser: ServerEventParser,
) -> None:
    # A narrow race (our cancel crossing the service's own `response.created`) can make
    # the service reject our request for a response. The running response still talks, so
    # this must not end the call as a service error.
    event = {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "code": "conversation_already_has_active_response",
            "message": "Conversation already has an active response in progress.",
        },
    }

    assert parser.feed(event, now=1.0) == []


@pytest.mark.parametrize(
    "event",
    [
        {"type": "session.created", "session": {"id": "sess_1"}},
        {"type": "session.updated", "session": {}},
        {"type": "conversation.item.input_audio_transcription.failed", "item_id": "i"},
        {"no_type": True},
    ],
)
def test_other_events_are_ignored(parser: ServerEventParser, event: dict[str, Any]) -> None:
    assert parser.feed(event, now=1.0) == []
