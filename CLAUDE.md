# voice-receptionist

AI phone receptionist for a dental clinic, built on Azure (Voice Live, Communication Services) with FastAPI and Postgres.

Swanvik Dental Studio is a fictional dental clinic used as the reference business; all data is synthetic.

## Commands

- Setup: `uv sync`
- Test: `uv run pytest`
- Lint: `uv run ruff check .`
- Type-check: `uv run mypy src tests/unit/test_voice_session_protocol.py` (the test file holds the check that the fake voice session matches its protocol)
- Run locally: `docker compose up` (copy `.env.example` to `.env` first)
- Migrate: `uv run alembic upgrade head` (start the database first with `docker compose up -d db`)
- Seed synthetic data: `uv run python scripts/seed.py` (replaces providers, patients and appointments)
- Both read `DATABASE_URL` from the environment; to take it from `.env`, add `--env-file .env` after `uv run`
- Integration tests need Docker (Testcontainers Postgres); skip them with `uv run pytest -m "not integration"`

## Conventions

- Clinic hours, accepted insurance plans and holidays live in `src/receptionist/clinic.yaml`; the agent states only these.
- Booking rules are pure functions in `src/receptionist/scheduling.py` (no I/O); callers load bookings from the database and pass them in. All datetimes are timezone-aware, judged in `America/New_York`.
- Clinic tools live in `src/receptionist/tools.py` with the shape `(session, settings, call_id, req)`; run each call through `tools.run_tool` so a failed call still commits its one `audit_log` row. Move and cancel return a preview with a confirm token first and act only when called again with that token.
- Book, move and cancel need the `identity_token` that `find_patient` (one match on full name and date of birth) or `register_patient` returned for that `patient_id` in the same call; another patient's appointment reads as not found.
- Tool errors are the `DomainError` subclasses in `src/receptionist/errors.py`; their `message` is safe to show the agent.
- The voice agent's system prompt is `src/receptionist/prompts/system.md`, filled only from `clinic.yaml` and today's date; never put caller text in it.
- Talk to Voice Live through `VoiceSession` (`src/receptionist/voice_session.py`); tests use `tests/fakes/fake_voice_session.py` and never call Azure. Manual check with real keys: `uv run python -m receptionist.voice_session --smoke`.
- One call is one `CallOrchestrator` (`src/receptionist/call.py`): it answers every `FunctionCall` with a result (also on errors and handoffs, or the session stalls), runs clinic tools through `mcp_server.invoke_tool` with the call's own id, and never logs caller text or argument values. When to force a handoff is the pure `should_force_handoff` in `src/receptionist/handoff_policy.py`. Tests drive time with `tests/fakes/fake_clock.py`, never by sleeping.
- Calls come in through ACS Call Automation in `src/receptionist/calling.py`: Event Grid posts to `/api/events/incoming` with a webhook secret derived from `ACCESS_KEY` (print the address with `uv run python -m receptionist.calling event-grid-url`); callbacks and the media socket need Call Automation's signed token and a per-call token. `ACCESS_KEY` itself never goes in an address handed to Azure. Other parts plug in through `CallingHooks` (`on_handoff`, `on_call_finished`, `on_recording_ready`, `on_call_event`, `voice_session_factory`); `on_call_finished` is the app's own hook and may be replaced, while parts that must hear of every finished call (the front desk) append to `finish_listeners`; tests swap in `tests/fakes/fake_acs.py`. Phone numbers are compared in E.164 (`phone_numbers.to_e164`); an empty `ALLOWED_CALLER_NUMBERS` rejects every phone call.
- The front desk is `src/receptionist/front_desk.py`: a handoff rings the front desk page's ACS identity (kept in the `acs_identities` table, never in config) into the call with Add Participant for `HANDOFF_RING_SECONDS` (Call Automation's invitation timeout decides a miss; the app's clock gives up `HANDOFF_RING_GRACE_SECONDS` later only if that word never comes); an answered call is left with `CallControl.leave`, and a handoff nobody answered is stored as `handoff_status='missed'` with its summary. The agent ends a call itself with the `end_call` session tool, not an MCP tool.
- Call records live in `src/receptionist/calls_log.py`: it is the app's `on_call_finished` (record and metrics on the `calls` row, one JSON log line with ids and metrics only, never names, numbers or transcript text), `on_call_abandoned` (a call that never reached a record is closed as `error` with an `outcome_detail`) and `on_recording_ready` (the recording is downloaded from Call Automation and written to a `RecordingStore` under a key, never a URL). `src/receptionist/recordings.py` holds the store; Blob Storage is reached with `DefaultAzureCredential`, never a key or SAS, and tests use `tests/fakes/fake_recordings.py`. The calls page (`/calls`, `src/receptionist/calls_page.py`) is rendered on the server with every value escaped, runs no script and streams recordings through the app.
