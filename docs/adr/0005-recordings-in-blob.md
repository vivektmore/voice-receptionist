# 0005. Recordings copied to Blob Storage with the app's managed identity
- Status: Accepted
- Date: 2026-12-12

## Context
Every call is recorded and the recording is played from the calls page, behind the access
key. Call Automation keeps a recording in its own storage for a limited time (24 hours
according to Microsoft's ACS retirement guide, read 2026-12-12) and announces it with a
Recording File Status Updated event, which Event Grid may deliver more than once. The repo
is public, so no storage key, connection string or SAS may be needed to run it.

## Decision
On the event, the app downloads the recording from Call Automation through its SDK, writes
it to a private Blob Storage container under a key of its own
(`calls/<call id>/<digest of the recording id>.mp3`), records the key on the call's row and
then deletes Call Automation's copy. Blob Storage is reached with `DefaultAzureCredential`:
the container app's system-assigned managed identity, which has Storage Blob Data
Contributor on the container; the storage account allows no shared keys. The copy runs in
the background after Event Grid is answered, and is idempotent: a recording already stored
under its key is left alone, and a failed copy never undoes a stored one.

## Alternatives considered
- Bring your own storage (Call Automation writes into our container itself): one copy fewer,
  but it gives the ACS resource's identity write access to the container and its own file
  naming; the app would still need the event to tie the file to the call.
- Keep recordings in Call Automation's storage: they expire, and playing them would mean
  handing the browser a download URL.
- A SAS link per recording: a bearer secret in the browser; streaming through the app keeps
  storage unreachable from outside.

## Consequences
- No secret for storage exists anywhere; local runs use the developer's `az login`.
- Recordings stream through the app, which costs app bandwidth but needs no public storage.
- Event Grid's at-least-once delivery is safe; the call's server call id is kept on its row,
  so a recording that is ready after a restart still finds its call.
- Without `RECORDING_STORAGE_ACCOUNT_URL` calls are not recorded at all.
