# Running locally and placing a call

How to run the receptionist on your own machine, reach it from Azure Communication
Services (ACS) over a public tunnel, and call it from a browser or a phone. Every value
below is a placeholder: use your own, and keep them in `.env`, which is never committed.

## 1. Settings

Copy `.env.example` to `.env` and fill in:

| Variable | What to put |
|---|---|
| `ACCESS_KEY` | At least 32 characters. Generate one with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. |
| `ACS_CONNECTION_STRING` | The connection string from your ACS resource's **Keys** page, `endpoint=https://<your-resource>.communication.azure.com/;accesskey=<key>`. |
| `ACS_RESOURCE_ID` | The audience of Call Automation's tokens; see step 4. |
| `VOICE_LIVE_ENDPOINT`, `VOICE_LIVE_API_KEY` | Your Azure AI Voice Live endpoint and key. |
| `PUBLIC_BASE_URL` | The tunnel's https address, from step 2, such as `https://<tunnel-id>.devtunnels.ms`. |
| `RECORDING_STORAGE_ACCOUNT_URL`, `RECORDING_CONTAINER` | Optional. A Blob Storage account, `https://<account>.blob.core.windows.net`, and a container in it (`recordings` by default). The app copies each recording there from Call Automation and signs in with `DefaultAzureCredential`: when deployed its managed identity, locally your `az login`, which only an app run on your machine can use (see [Recordings](#recordings-when-running-locally)). That identity needs the Storage Blob Data Contributor role on the container. Leave the account empty to record nothing. |
| `ACS_PHONE_NUMBER`, `ALLOWED_CALLER_NUMBERS` | Optional, for phone calls: the clinic number and the callers allowed to reach it, in E.164 form (`+12125550100`). An empty allow list lets no phone call through. |

## 2. Start the app and a public tunnel

Start the database, create its tables, fill it with the synthetic clinic data, then start
the app (after `uv sync --locked`, as in the README's quick start):

```sh
docker compose up -d --wait db
uv run --env-file .env alembic upgrade head
uv run --env-file .env python scripts/seed.py
docker compose up --build
```

The migration and the seed run on your machine and reach the database at
`localhost:5432`, the `DATABASE_URL` in `.env`; the app's container reaches the same
database as `db`. Without them the first call fails, because the tables don't exist yet.
The seed replaces every provider, patient and appointment, so run it once, and again only
to start over.

ACS must reach the app over HTTPS (Event Grid and the callbacks) and WSS (the media
socket). A dev tunnel gives the local port a public address:

```sh
devtunnel host -p 8000 --allow-anonymous
```

Put the tunnel's https address in `PUBLIC_BASE_URL` and restart the app. Any tunnel that
forwards both HTTPS and WebSocket traffic works the same way.

## 3. Subscribe to incoming calls and recordings

Print the address Event Grid should post to. It holds a secret derived from
`ACCESS_KEY`, so don't share or commit it:

```sh
uv run python -m receptionist.calling event-grid-url
```

In the Azure portal, open the ACS resource, then **Events** and **+ Event Subscription**:

- **Event Schema**: Event Grid Schema.
- **Event types**: Incoming Call and Recording File Status Updated.
- **Endpoint type**: Web Hook, with the printed address as the endpoint.
- Under **Additional features**, set the maximum delivery attempts to 2 and the event time
  to live to 1 minute: an unanswered call stops ringing after about 30 seconds, so later
  retries are of no use.

The app must be running and reachable while you create the subscription: Event Grid
checks the endpoint with a validation handshake, which the app answers.

The same subscription with the Azure CLI:

```sh
az eventgrid event-subscription create \
  --name receptionist-calls \
  --source-resource-id "<your ACS resource's ID>" \
  --endpoint "<the printed address>" \
  --event-delivery-schema eventgridschema \
  --included-event-types Microsoft.Communication.IncomingCall Microsoft.Communication.RecordingFileStatusUpdated \
  --max-delivery-attempts 2 \
  --event-ttl 1
```

## 4. Set `ACS_RESOURCE_ID`

Call Automation signs its callbacks and media connections with a token whose audience
(`aud`) names your ACS resource. Microsoft documents it as the resource ID, and the value
must match the `aud` claim exactly as it appears in a token. To read it:

1. Set `ACS_RESOURCE_ID` to any value, for example `change-me`, and restart the app. With
   no value at all, no call is answered.
2. Place a browser call (step 5). The call is answered, but its callbacks are refused, and
   the app hangs up after 15 seconds because the media connection never opens.
3. The app's log shows a line like
   `Refused a Call Automation token: received audience '<value>', but ACS_RESOURCE_ID is 'change-me'`.
4. Copy `<value>` into `ACS_RESOURCE_ID` as it is, and restart the app.

## 5. Place a browser call

1. Open `<PUBLIC_BASE_URL>/?key=<ACCESS_KEY>`. The app sets a session cookie and redirects
   to `/`, so the key leaves the address bar.
2. Press **Call Swanvik Dental Studio** and allow the microphone.
3. The receptionist greets you, and both sides of the conversation appear in the live
   transcript.
4. Speak over the receptionist mid-sentence: it stops talking and listens.

Every call ends after `MAX_CALL_SECONDS` (at most 300) from when it was answered.

## 6. Take a handoff at the front desk

1. In a second browser window, open `<PUBLIC_BASE_URL>/front-desk?key=<ACCESS_KEY>` and
   keep it open: it can take calls only while it is open. The first visit makes the front
   desk's own ACS identity and stores it in the database. The page renews its ACS token
   on its own; while it has lost its connection to ACS its status reads **Disconnected**.
2. Place a browser call (step 5) and ask for a person. The front desk page shows the
   caller's summary card and rings for `HANDOFF_RING_SECONDS` (20 by default).
3. Press **Answer**: you talk to the caller, and the receptionist leaves the call. The
   summary card stays on screen, under **On the call**, until the call ends.
4. If nobody answers in time, the receptionist takes a message, and the handoff is listed
   under missed handoffs on the front desk page, with its summary, for a callback.

## 7. Look over the calls

Open `<PUBLIC_BASE_URL>/calls?key=<ACCESS_KEY>`. The page lists every call, newest first,
with its time, channel, outcome, duration, p50/p95 response latency, cost (a dash until the
Voice Live prices are set) and handoff status. Open a call for its transcript and, once
Call Automation has delivered it, its recording, which plays through the app: the browser
never sees where it is stored. A call whose media never connected shows as an error,
"never connected".

## 8. Place a phone call

With `ACS_PHONE_NUMBER` and `ALLOWED_CALLER_NUMBERS` set, call the clinic number from an
allowed phone: the receptionist answers. A call from any other number is rejected without
being answered.

## Recordings when running locally

The app's container has no Azure CLI and no access to your `az login`, so with
`RECORDING_STORAGE_ACCOUNT_URL` set, every copy fails there and the calls page shows the
recording as "not stored". To keep recordings locally, sign in with `az login` and run the
app on your machine instead of its container, with the database still in compose:

```sh
docker compose up -d --wait db
uv run --env-file .env uvicorn receptionist.server:build_app --factory --port 8000
```

Otherwise leave `RECORDING_STORAGE_ACCOUNT_URL` empty locally: calls are then not
recorded, and everything else works the same.

## One replica only

Calls in progress and live transcripts are kept in the app's memory, so a call's
callbacks and media connection must reach the same process that answered it. Run a single
instance; when deployed, the container app's maximum replicas is 1 (`infra/main.tf`; see
[deploying.md](deploying.md)).

## 9. Test it with an automated caller

A test tool can place the calls instead of a person, through Call Automation in the same ACS
resource: ACS doesn't connect calls between two resources. It needs two settings and the
patients it plays:

1. `ACS_AGENT_IDENTITY`: the identity to call, `8:acs:...`, made once with
   `az communication user-identity user create`. Without it the receptionist makes a new
   identity at every start.
2. `RECORDS_TOKEN`: a random value of at least 32 characters, not the access key. It opens
   `GET <PUBLIC_BASE_URL>/api/calls/<correlation id>/record` to a caller that sends it as a
   bearer token; without it that address doesn't exist. The correlation id is the one Azure
   gives the call. The answer says what the call left behind, with no names, dates or times:

   ```json
   {"appointments": [{"type": "checkup", "day": "Tuesday", "status": "booked"}], "transfer": null, "outcome": "completed"}
   ```

   Visits the call changed come first, then the other coming visits of the patient it
   identified. `transfer` is why the call was passed on, such as `emergency`.
3. `uv run --env-file .env python scripts/seed.py --test-callers`: the usual synthetic data
   and five more invented patients, each with one visit on a fixed weekday
   (`TEST_CALLERS` in the script). Calls change these visits, so seed again before each run.

Turn both settings off when the test is over.
