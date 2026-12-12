"""Where call recordings are kept: the `RecordingStore` boundary and its Blob Storage
implementation.

A recording is kept under a key (`calls/<call id>/<digest of the recording id>.mp3`), never
a URL: the calls page streams it through the app, behind the access key, so storage is never
reached from a browser and no SAS is ever made. The Blob Storage store signs in with the
app's managed identity (`DefaultAzureCredential`); it holds no key or connection string.
"""

import hashlib
import logging
from collections.abc import AsyncIterable, AsyncIterator
from dataclasses import dataclass
from typing import Any, Protocol

from azure.core.credentials_async import AsyncTokenCredential
from azure.core.exceptions import ResourceNotFoundError
from azure.identity.aio import DefaultAzureCredential
from azure.storage.blob import ContentSettings
from azure.storage.blob.aio import ContainerClient

from receptionist.acs import Transport
from receptionist.config import Settings

logger = logging.getLogger(__name__)

RECORDING_CONTENT_TYPE = "audio/mpeg"  # calls are recorded as MP3 (`acs.SdkCallControl`)


def recording_key(call_id: int, recording_id: str) -> str:
    """The same recording always gets the same key, so a repeated event overwrites it."""
    digest = hashlib.sha256(recording_id.encode()).hexdigest()[:16]
    return f"calls/{call_id}/{digest}.mp3"


@dataclass(frozen=True, slots=True)
class StoredRecording:
    """A stored recording, opened: its size in bytes (the response's Content-Length) and its
    bytes, in order."""

    size: int
    chunks: AsyncIterator[bytes]


class RecordingStore(Protocol):
    async def put(self, key: str, chunks: AsyncIterable[bytes]) -> None:
        """Store a recording under `key`, replacing any recording there."""
        ...

    async def open(self, key: str) -> StoredRecording | None:
        """The recording, or None when nothing is stored under `key`."""
        ...

    async def aclose(self) -> None: ...


class BlobRecordingStore:
    """`RecordingStore` over one Blob Storage container, signed in with the app's managed
    identity. The client is made on first use."""

    def __init__(
        self,
        account_url: str,
        container: str,
        *,
        credential: AsyncTokenCredential | None = None,
        transport: Transport | None = None,
    ) -> None:
        self._account_url = account_url
        self._container_name = container
        self._credential = credential
        self._owns_credential = credential is None
        self._transport = transport
        self._client: ContainerClient | None = None

    def _container(self) -> ContainerClient:
        if self._client is None:
            if self._credential is None:
                self._credential = DefaultAzureCredential()
            options: dict[str, Any] = (
                {} if self._transport is None else {"transport": self._transport}
            )
            self._client = ContainerClient(
                self._account_url, self._container_name, credential=self._credential, **options
            )
        return self._client

    async def put(self, key: str, chunks: AsyncIterable[bytes]) -> None:
        await self._container().upload_blob(
            key,
            chunks,
            overwrite=True,
            content_settings=ContentSettings(content_type=RECORDING_CONTENT_TYPE),
        )

    async def open(self, key: str) -> StoredRecording | None:
        try:
            download = await self._container().download_blob(key)
        except ResourceNotFoundError:
            return None
        chunks: AsyncIterator[bytes] = download.chunks()
        return StoredRecording(size=download.size, chunks=chunks)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()
        if self._owns_credential and self._credential is not None:
            await self._credential.close()


def recording_store(settings: Settings) -> RecordingStore | None:
    """The store the settings name, or None when recording is off."""
    if settings.recording_storage_account_url is None:
        return None
    return BlobRecordingStore(settings.recording_storage_account_url, settings.recording_container)
