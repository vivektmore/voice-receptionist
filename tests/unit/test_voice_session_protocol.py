"""The voice session contract. This file is also type-checked (see CLAUDE.md), so the
assignment to `VoiceSession` below fails the type-check if the fake drifts from the protocol."""

import pytest

from fakes.fake_voice_session import FakeVoiceSession
from receptionist.mcp_server import tool_specs
from receptionist.voice_session import (
    AudioOut,
    FunctionCall,
    SpeechStarted,
    TransferRequest,
    VoiceEvent,
    VoiceSession,
    session_tools,
)

pytestmark = pytest.mark.anyio


async def test_fake_session_satisfies_protocol() -> None:
    script: list[VoiceEvent] = [
        AudioOut(b"\x00\x01"),
        SpeechStarted(),
        FunctionCall(call_id="call-1", name="find_patient", arguments={"full_name": "Ann Lee"}),
    ]
    fake = FakeVoiceSession(script)
    session: VoiceSession = fake  # checked by mypy

    await session.send_audio(b"\x00\x00")
    received = [event async for event in session.events()]
    await session.send_function_result("call-1", {"status": "not_found"})
    await session.say("One moment, please.")
    await session.close()

    assert received == script
    assert fake.audio_sent == [b"\x00\x00"]
    assert fake.function_results == [("call-1", {"status": "not_found"})]
    assert fake.said == ["One moment, please."]
    assert fake.closed


async def test_fake_session_stops_replaying_once_closed() -> None:
    fake = FakeVoiceSession([SpeechStarted(), SpeechStarted()])

    received = []
    async for event in fake.events():
        received.append(event)
        await fake.close()

    assert received == [SpeechStarted()]


def test_tool_specs_include_transfer() -> None:
    specs = session_tools()

    names = [spec["name"] for spec in specs]
    assert names == [spec["name"] for spec in tool_specs()] + ["transfer_to_front_desk"]
    # The handoff belongs to the call, not to the clinic's MCP tools.
    assert "transfer_to_front_desk" not in {spec["name"] for spec in tool_specs()}

    transfer = specs[-1]
    assert transfer["type"] == "function"
    params = transfer["parameters"]
    assert set(params["required"]) == {"reason", "summary", "urgency"}
    assert params["properties"]["reason"]["enum"] == [
        "emergency",
        "asked_for_person",
        "cannot_help",
    ]
    assert params["properties"]["urgency"]["enum"] == ["routine", "urgent"]
    assert "pain" in transfer["description"]


def test_transfer_arguments_validate_with_the_same_model() -> None:
    request = TransferRequest.model_validate(
        {"reason": "emergency", "summary": "Swollen jaw since this morning.", "urgency": "urgent"}
    )
    assert request.reason == "emergency"
    with pytest.raises(ValueError, match="reason"):
        TransferRequest.model_validate({"reason": "bored", "summary": "x", "urgency": "routine"})
