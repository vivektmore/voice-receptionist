# voice-receptionist

AI phone receptionist for a dental clinic on Azure (Voice Live, Communication Services),
with FastAPI and Postgres. Read README.md for what it does and docs/adr/ for why.

Swanvik Dental Studio is a fictional dental clinic used as the reference business; all data is synthetic.

## Commands

- Setup: `uv sync`
- Test: `uv run pytest` (integration tests need Docker; skip with `-m "not integration"`)
- Lint and format: `uv run ruff check .` and `uv run ruff format --check .`
- Type-check: `uv run mypy src tests/unit/test_voice_session_protocol.py evals` (the test file checks the fake voice session against its protocol)
- Scripted conversations: `uv run python evals/run.py --offline` (Docker, or `EVALS_DATABASE_URL`, which it empties and which may not name the app's `DATABASE_URL`); `--live` is manual and paid, reads `.env`, writes `evals/results/YYYY-MM-DD.md`
- Run locally: `docker compose up` (copy `.env.example` to `.env` first; see docs/running-locally.md)
- Migrate: `uv run alembic upgrade head` (start the database first with `docker compose up -d db`)
- Seed synthetic data: `uv run python scripts/seed.py` (replaces providers, patients and appointments); deployed, the `receptionist-seed` job does the same
- Migrate and seed read `DATABASE_URL`; to take it from `.env`, add `--env-file .env` after `uv run`
- Infrastructure: `terraform -chdir=infra fmt -check -recursive`, `terraform -chdir=infra init -backend=false` and `terraform -chdir=infra validate`; plan, apply and releases are the owner's (docs/deploying.md)

## Layout

- `src/receptionist/`: the app (calls, voice session, tools, front desk, calls log and pages)
- `src/receptionist/prompts/`, `src/receptionist/web/`: the system prompt; the browser pages
- `migrations/`: Alembic history (shipped in the image for the migrations job)
- `scripts/`: synthetic data seeding
- `tests/`: unit and integration tests; `tests/fakes/` replaces every Azure service
- `evals/`: scripted conversations (`scenarios/*.yaml`, format in `evals/README.md`; harness in `evals/harness/`)
- `infra/`: Terraform for Azure (local state, git-ignored)
- `docs/`: running locally, deploying, operating, ADRs

## Conventions

- Clinic facts (hours, insurance plans, holidays) live only in `src/receptionist/clinic.yaml`. The system prompt (`prompts/system.md`) is filled only from it and today's date, never from caller text.
- Booking rules are pure functions in `scheduling.py`; datetimes are timezone-aware, judged in `America/New_York`.
- Clinic tools (`tools.py`) run through `mcp_server.invoke_tool` / `tools.run_tool`, so every call, failed or not, leaves one `audit_log` row. Move and cancel return a preview with a confirm token and act only when called again with it. Book, move and cancel need the `identity_token` from `find_patient` or `register_patient` in the same call.
- Tool errors are the `DomainError` subclasses in `errors.py`; their `message` is safe to show the agent.
- One call is one `CallOrchestrator` (`call.py`): every `FunctionCall` gets a result, even on errors and handoffs, or the session stalls. Forced handoffs are the pure `handoff_policy.should_force_handoff`. Tests drive time with `fakes/fake_clock.py`, never by sleeping.
- Every call opens with `call.greeting_line` (clinic name from `clinic.yaml`; says the call may be recorded while recording is on) via `say()`; the prompt tells the model not to greet again. After `SILENCE_REPROMPT_SECONDS` of quiet the caller hears `REPROMPT_LINE`, then `SILENCE_CLOSING_LINE` and outcome `caller_silent`. The caller is speaking only between the service's SpeechStarted and SpeechStopped.
- Calls come in through Call Automation in `calling.py`. Every address handed to Azure carries a token for its purpose (the Event Grid webhook secret is derived from `ACCESS_KEY`; print it with `uv run python -m receptionist.calling event-grid-url`); `ACCESS_KEY` itself never goes in one. Callbacks and the media socket also need Call Automation's signed token. Phone numbers are compared in E.164; an empty `ALLOWED_CALLER_NUMBERS` rejects every phone call.
- Parts plug in through `CallingHooks`; `on_call_finished` belongs to `calls_log` and may be replaced, while parts that must hear of every finished call (the front desk) append to `finish_listeners`.
- A call's server call id is stored on its `calls` row when it connects, so a recording event that arrives after a restart still finds its call.
- Recordings: Event Grid is answered at once and the copy runs in the background. It downloads from Call Automation, writes to the `RecordingStore` under a key (never a URL) and then deletes Call Automation's copy. It is idempotent: a stored recording is never undone by a later or failed copy. Blob Storage is reached with `DefaultAzureCredential` only.
- The front desk (`front_desk.py`) is rung in with Add Participant; Call Automation's invitation timeout decides a miss, the app's clock is only a backstop. The agent ends a call with the `end_call` session tool, called before speaking: the call says `GOODBYE_LINE` itself. A goodbye without `end_call` ends the call after `GOODBYE_SILENCE_SECONDS`.
- Scripted conversations check the call flow and tools against scripted agent turns, not the model. Expect the slot the caller accepted and the day they asked for, never the tested tool's own output. A new call behaviour gets a scenario.
- Logs carry ids, tool names, reasons, counts and timings: never caller text, names, numbers, argument values or transcript text.
- `/health` checks the database (startup probe, Docker, deploys); `/live` does not (liveness probe), because failing it restarts the app and drops the calls in progress.
- Calls in progress live in one process's memory: one replica only (`max_replicas = 1`).

## Don'ts

- No secrets, keys, connection strings, SAS, real Azure ids, resource names, endpoints or phone numbers in any committed file or commit message: the repo is public. Placeholders only; `.env`, `*.tfvars` and Terraform state stay git-ignored.
- No real people, clinics or numbers: Faker with seed 20261211, `@example.com`, 555-0100 to 555-0199.
- No live Azure calls in tests or CI; use `tests/fakes/`.
- No new dependency without a reason; don't edit existing files in `migrations/versions/` (add a new revision).
- Don't run `terraform apply`, deploy, run the live scripted conversations or push a release tag without the owner's yes.

## Definition of done

- ruff (check and format), mypy and pytest pass; coverage stays at or above 80%; the offline scripted conversations pass.
- Terraform changes pass `fmt -check` and `validate`.
- docs (README, docs/, an ADR) updated when behaviour or a decision changed.
