"""The recording store: keys, and the Blob Storage store against a fake HTTP transport (no
network), signed in with a token credential and never a key."""

from typing import Any

import pytest
from azure.core.credentials import AccessToken
from azure.core.pipeline.transport import AsyncHttpTransport
from azure.core.rest import AsyncHttpResponse, HttpRequest
from azure.core.rest._http_response_impl_async import AsyncHttpResponseImpl
from azure.identity.aio import DefaultAzureCredential

from receptionist.config import Settings
from receptionist.recordings import BlobRecordingStore, recording_key, recording_store

pytestmark = pytest.mark.anyio

ACCOUNT = "https://storage.example.com"  # a placeholder: never a real account
STORED = {"ETag": '"0x1"', "Last-Modified": "Mon, 04 Jan 2027 14:00:00 GMT"}


class Body:
    """A downloaded body, as the SDK streams one."""

    def __init__(self, pipeline: Any, response: "Reply", **kwargs: Any) -> None:
        self.response = response
        self.content_length = len(response.content)
        self._parts = [response.content]

    def __aiter__(self) -> "Body":
        return self

    async def __anext__(self) -> bytes:
        if not self._parts:
            raise StopAsyncIteration
        return self._parts.pop()


class Reply(AsyncHttpResponseImpl):
    def __init__(self, request: HttpRequest, status: int, body: bytes, headers: dict[str, str]):
        super().__init__(
            request=request,
            internal_response=None,
            status_code=status,
            headers=headers,
            reason="",
            content_type=headers.get("Content-Type"),
            stream_download_generator=Body,
        )
        self._content = body
        self._is_closed = True

    async def read(self) -> bytes:
        return self._content or b""


class FakeBlobService(AsyncHttpTransport[HttpRequest, AsyncHttpResponse]):
    """Keeps blobs in memory, as Blob Storage would answer for them."""

    def __init__(self) -> None:
        self.requests: list[HttpRequest] = []
        self.blobs: dict[str, bytes] = {}
        self._blocks: list[bytes] = []

    async def __aenter__(self) -> "FakeBlobService":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        pass

    async def open(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def send(self, request: HttpRequest, **kwargs: Any) -> Reply:
        self.requests.append(request)
        path = request.url.split("?", 1)[0].removeprefix(ACCOUNT)
        if request.method == "PUT" and "comp=block&" in request.url:
            content = request.content
            assert isinstance(content, bytes)
            self._blocks.append(content)
            return Reply(request, 201, b"", STORED)
        if request.method == "PUT" and "comp=blocklist" in request.url:
            self.blobs[path] = b"".join(self._blocks)
            self._blocks = []
            return Reply(request, 201, b"", STORED)
        if request.method == "GET" and path in self.blobs:
            data = self.blobs[path]
            headers = {
                **STORED,
                "Content-Length": str(len(data)),
                "Content-Range": f"bytes 0-{len(data) - 1}/{len(data)}",
                "Content-Type": "audio/mpeg",
            }
            return Reply(request, 200, data, headers)
        return Reply(request, 404, b"", {"x-ms-error-code": "BlobNotFound"})


class FakeCredential:
    """A managed identity's token, as `DefaultAzureCredential` would give it."""

    def __init__(self) -> None:
        self.scopes: list[str] = []
        self.closed = False

    async def get_token(self, *scopes: str, **kwargs: Any) -> AccessToken:
        self.scopes.extend(scopes)
        return AccessToken("managed-identity-token", 4_102_444_800)

    async def close(self) -> None:
        self.closed = True

    async def __aenter__(self) -> "FakeCredential":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()


async def chunks(*parts: bytes) -> Any:
    for part in parts:
        yield part


def test_a_recording_has_one_key_that_is_not_a_url() -> None:
    key = recording_key(3, "recording/with+odd=chars")

    assert key == recording_key(3, "recording/with+odd=chars")
    assert key != recording_key(3, "another-recording")
    assert key.startswith("calls/3/")
    assert key.endswith(".mp3")
    assert key.count("/") == 2
    assert "://" not in key


async def test_a_recording_is_stored_and_read_back_with_the_managed_identity() -> None:
    service = FakeBlobService()
    credential = FakeCredential()
    store = BlobRecordingStore(ACCOUNT, "recordings", credential=credential, transport=service)

    await store.put("calls/1/a.mp3", chunks(b"ID3", b"frames"))
    opened = await store.open("calls/1/a.mp3")
    assert opened is not None
    audio = b"".join([chunk async for chunk in opened.chunks])
    await store.aclose()

    assert audio == b"ID3frames"
    assert opened.size == len(b"ID3frames")  # for the response's Content-Length
    assert service.blobs == {"/recordings/calls/1/a.mp3": b"ID3frames"}
    put_list = next(r for r in service.requests if "comp=blocklist" in r.url)
    assert put_list.headers["x-ms-blob-content-type"] == "audio/mpeg"
    for request in service.requests:
        assert request.headers["Authorization"] == "Bearer managed-identity-token"
        assert "sig=" not in request.url  # never a SAS
    assert credential.scopes == ["https://storage.azure.com/.default"]
    assert not credential.closed  # it was handed in, so it is not the store's to close


async def test_a_missing_recording_opens_as_none() -> None:
    store = BlobRecordingStore(
        ACCOUNT, "recordings", credential=FakeCredential(), transport=FakeBlobService()
    )

    assert await store.open("calls/1/missing.mp3") is None
    await store.aclose()


async def test_the_store_signs_in_with_the_default_credential_and_closes_it() -> None:
    store = BlobRecordingStore(ACCOUNT, "recordings")
    await store.aclose()  # nothing was made yet

    store._container()  # the client and its credential are made on first use
    assert isinstance(store._credential, DefaultAzureCredential)
    await store.aclose()


def test_recording_storage_comes_from_the_settings(settings: Settings) -> None:
    assert recording_store(settings) is None

    configured = settings.model_copy(
        update={"recording_storage_account_url": ACCOUNT, "recording_container": "calls"}
    )
    store = recording_store(configured)

    assert isinstance(store, BlobRecordingStore)
    assert (store._account_url, store._container_name) == (ACCOUNT, "calls")
