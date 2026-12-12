"""Stand-ins for Azure Communication Services: call control, identities and the signing key
of Call Automation's tokens. Nothing here touches the network."""

import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from receptionist.acs import ISSUER, AnsweredCall, CallerCredentials

# Placeholders only: never a real resource.
RESOURCE_ID = (
    "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/example"
    "/providers/Microsoft.Communication/communicationServices/example"
)
AGENT_ID = "8:acs:example-resource_agent"
DESK_ID = "8:acs:example-resource_desk"
CALLER_ID = "8:acs:example-resource_caller"
KEY_ID = "test-key"


@dataclass
class FakeCallControl:
    """Records every request; each answered call gets connection `connection-<n>` and
    server call `server-call-<n>`. Recording files are served from `recording_files`, by
    location, in chunks."""

    answers: list[dict[str, str]] = field(default_factory=list)
    rejects: list[str] = field(default_factory=list)
    hang_ups: list[str] = field(default_factory=list)
    leaves: list[str] = field(default_factory=list)
    rings: list[dict[str, Any]] = field(default_factory=list)
    cancelled_rings: list[tuple[str, str]] = field(default_factory=list)
    removed: list[tuple[str, str]] = field(default_factory=list)
    recordings: list[dict[str, str]] = field(default_factory=list)
    recording_files: dict[str, list[bytes]] = field(default_factory=dict)
    downloaded: list[str] = field(default_factory=list)
    deleted_recordings: list[str] = field(default_factory=list)
    closed: bool = False

    async def answer(
        self,
        incoming_call_context: str,
        *,
        callback_url: str,
        media_url: str,
        operation_context: str,
    ) -> AnsweredCall:
        self.answers.append(
            {
                "incoming_call_context": incoming_call_context,
                "callback_url": callback_url,
                "media_url": media_url,
                "operation_context": operation_context,
            }
        )
        number = len(self.answers)
        return AnsweredCall(
            call_connection_id=f"connection-{number}", server_call_id=f"server-call-{number}"
        )

    async def reject(self, incoming_call_context: str) -> None:
        self.rejects.append(incoming_call_context)

    async def hang_up(self, call_connection_id: str) -> None:
        self.hang_ups.append(call_connection_id)

    async def leave(self, call_connection_id: str) -> None:
        self.leaves.append(call_connection_id)

    async def add_participant(
        self,
        call_connection_id: str,
        target_raw_id: str,
        *,
        invitation_timeout: int,
        operation_context: str,
    ) -> str:
        self.rings.append(
            {
                "call_connection_id": call_connection_id,
                "target": target_raw_id,
                "invitation_timeout": invitation_timeout,
                "operation_context": operation_context,
            }
        )
        return f"invitation-{len(self.rings)}"

    async def cancel_add_participant(
        self, call_connection_id: str, invitation_id: str, *, operation_context: str
    ) -> None:
        self.cancelled_rings.append((call_connection_id, invitation_id))

    async def remove_participant(
        self, call_connection_id: str, target_raw_id: str, *, operation_context: str
    ) -> None:
        self.removed.append((call_connection_id, target_raw_id))

    async def start_recording(self, server_call_id: str, *, callback_url: str) -> str:
        self.recordings.append({"server_call_id": server_call_id, "callback_url": callback_url})
        return f"recording-{len(self.recordings)}"

    async def download_recording(self, location: str) -> AsyncIterator[bytes]:
        self.downloaded.append(location)
        for chunk in self.recording_files[location]:
            yield chunk

    async def delete_recording(self, location: str) -> None:
        self.deleted_recordings.append(location)

    async def aclose(self) -> None:
        self.closed = True


@dataclass
class FakeIdentities:
    agents_created: int = 0
    callers_created: int = 0
    identities_created: int = 0
    tokens_issued: list[str] = field(default_factory=list)
    closed: bool = False

    async def caller(self) -> CallerCredentials:
        self.callers_created += 1
        return CallerCredentials(
            user_id=CALLER_ID,
            token="caller-voip-token",  # noqa: S106 (a placeholder)
            expires_on=datetime(2027, 1, 4, 15, 0, tzinfo=UTC),
        )

    async def agent(self) -> str:
        self.agents_created += 1
        return AGENT_ID

    async def create_identity(self) -> str:
        self.identities_created += 1
        return DESK_ID

    async def token_for(self, user_id: str) -> CallerCredentials:
        self.tokens_issued.append(user_id)
        return CallerCredentials(
            user_id=user_id,
            token="desk-voip-token",  # noqa: S106 (a placeholder)
            expires_on=datetime(2027, 1, 4, 15, 0, tzinfo=UTC),
        )

    async def aclose(self) -> None:
        self.closed = True


class CallAutomationKeys:
    """A locally made RSA key pair standing in for Call Automation's published keys."""

    def __init__(self) -> None:
        self._private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.public_jwk: dict[str, Any] = RSAAlgorithm.to_jwk(
            self._private.public_key(), as_dict=True
        )
        self.public_jwk.update({"kid": KEY_ID, "alg": "RS256", "use": "sig"})

    def find(self, token: str) -> jwt.PyJWK:
        """The signing key for `token`, as the published key set would give it."""
        return jwt.PyJWK(self.public_jwk)

    def token(
        self,
        *,
        audience: str = RESOURCE_ID,
        issuer: str = ISSUER,
        expires_in: timedelta = timedelta(minutes=5),
    ) -> str:
        now = int(time.time())
        claims = {
            "aud": audience,
            "iss": issuer,
            "iat": now,
            "nbf": now,
            "exp": now + int(expires_in.total_seconds()),
        }
        return jwt.encode(claims, self._private, algorithm="RS256", headers={"kid": KEY_ID})

    def header(self, **claims: Any) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token(**claims)}"}
