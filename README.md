# Voice Receptionist: AI phone agent that books appointments

An AI phone receptionist for a dental clinic: it answers calls, books, moves and cancels
appointments, answers hours and insurance questions, and hands the caller to a person with
a written summary when it should not carry on alone. Built on Azure.

[![A live call: the receptionist registers a new patient, books a checkup and answers two questions; the caller asks for a person and the front desk page rings with a summary](docs/media/call-and-handoff.gif)](https://youtu.be/uwOzZGRUCAo)

*A live call to the deployed service, with a synthetic caller voice: the agent books a
checkup, then hands the caller to the front desk with a written summary. The wait for the
front desk to ring is shown at 3× speed.*

▶ **[Watch the 4-minute walkthrough](https://youtu.be/uwOzZGRUCAo)**: the full live call, then how it works, what breaks and how it is handled, and the numbers. The hosted service is private, so the recording stands in for a live link.

## What it does

- **Books, moves and cancels appointments in one spoken conversation.** It checks the
  caller's full name and date of birth first, reads a move or cancellation back, and acts
  only on a spoken yes.
- **Answers only from the clinic's own facts.** Opening hours, accepted insurance plans and
  closures come from the clinic's configuration, never from the model's general knowledge.
- **Hands over to the front desk with a summary** for a dental emergency, a request for a
  person, a move or cancellation less than 24 hours ahead, a task that keeps failing, a
  service error, or a call near its 5-minute cap. If nobody answers, it takes a message and
  the front desk sees the missed call with its summary.
- **Talks like a receptionist on the phone.** It greets every caller with the clinic's name,
  says it is a virtual assistant and, when the call is being recorded, that it may be
  recorded. When the caller interrupts mid-sentence, it stops talking and listens.
- **Records every call** with its transcript and response latency (and its cost, when
  prices are set), on a calls page behind the owner's access key.

Calls come in from a browser. The phone path (a clinic number that only allowed callers can
reach) is built and tested against simulated call events.

## Production readiness

| Quality | What's in place | Where to look |
|---|---|---|
| **Security** | Moving or cancelling an appointment takes a second, confirming step, enforced in code; every webhook and media connection is verified; recordings need no storage key; CI scans for secrets, known vulnerabilities and code issues (CodeQL) and lists every dependency (SBOM); a [security policy](SECURITY.md) explains how to report a problem | [`confirm.py`](src/receptionist/confirm.py), [`tokens.py`](src/receptionist/tokens.py), [`ci.yml`](.github/workflows/ci.yml) |
| **Resilience** | Retries and time limits on the voice service; a person takes over when it fails; a database outage doesn't restart the app mid-call; each client is rate-limited | [What breaks](#what-breaks-and-how-its-handled), [`test_health.py`](tests/unit/test_health.py) |
| **Observability** | Each call's outcome, latency and transcript on a calls page; an email when a call fails; JSON logs without personal data; an audit row for every clinic tool call | [`calls_log.py`](src/receptionist/calls_log.py), [`log_setup.py`](src/receptionist/log_setup.py) |
| **Scalability** | Scales to zero when idle and up to **one replica**, by design: calls live in that process's memory. Growing past it needs shared call state and a managed database | [One replica only](docs/running-locally.md#one-replica-only), [Next steps](#possible-next-steps) |
| **Maintainability** | Strict types, over 700 tests, scripted conversations on every pull request, and a record of each major decision | [Numbers](#numbers), [Design decisions](#design-decisions) |
| **Operational ownership** | A kill switch pauses the automation without a redeploy; a guide for health checks, logs, common faults, rollback and key changes; releases wait for CI; failure and budget alerts | [Operating the service](docs/operations.md), [`deploy.yml`](.github/workflows/deploy.yml) |

## Architecture

```mermaid
flowchart LR
    caller["Caller<br/>(browser, or phone)"] --> acs["Azure Communication Services<br/>Call Automation"]
    acs -- "incoming call and recording events<br/>(Event Grid)" --> app
    acs <-- "call audio, PCM 24 kHz<br/>(WebSocket)" --> app["FastAPI app<br/>(Azure Container Apps)"]
    app <-- "audio, transcripts, tool calls" --> vl["Azure AI Voice Live<br/>(speech, model, voice)"]
    app --> tools["Clinic tools<br/>(also an MCP server)"] --> db[("Postgres")]
    app -- "Add Participant + summary" --> desk["Front desk page"]
    app -- "managed identity" --> blob[("Blob Storage<br/>recordings")]
```

Call Automation answers each call and streams its audio to the app, which bridges it to a
Voice Live session that does speech recognition, the model, the voice and turn detection.
The model's tool calls run the clinic tools (identity check, availability, booking with
preview and confirmation) against Postgres, and every tool call leaves an audit row. A
handoff rings the front desk page into the call; recordings are copied to Blob Storage.

## Quick start

```sh
git clone https://github.com/vivektmore/voice-receptionist.git && cd voice-receptionist && uv sync --locked
uv run pytest
uv run python evals/run.py --offline
```

The tests and the offline scripted conversations need no Azure account (both use Docker for
a throwaway Postgres; skip the integration tests with `-m "not integration"`). The
conversations are described in [evals/README.md](evals/README.md). To place a real call, see
[docs/running-locally.md](docs/running-locally.md); to deploy, [docs/deploying.md](docs/deploying.md);
to run it afterwards, [docs/operations.md](docs/operations.md).

## What breaks and how it's handled

| Failure | What happens |
|---|---|
| The voice service fails mid-call | The agent says the transfer line and hands the call to the front desk. |
| The voice service can't be reached when the call starts | The call is ended and recorded as an error, "voice service unavailable". |
| The same tool fails twice in a call | The call is handed to the front desk. A taken slot, a rule that forbids a change, or no matching patient is passed on to the caller instead and doesn't count. |
| The call nears its 5-minute cap | A handoff starts early enough to fit the front desk's ring; the call is cut at the cap in any case. |
| Nobody answers at the front desk within 20 seconds | The agent takes a message (name, callback number, reason), telling an urgent caller about 911 first; the handoff is listed as missed with its summary. |
| The caller hangs up while the front desk rings | The handoff is stored as missed with its summary. |
| The caller says nothing | After 8 seconds of silence the agent asks "Are you still there?"; after another 8 it says goodbye and ends the call, recorded as "caller silent". The front desk is not rung. |
| The agent says goodbye but forgets to hang up | The call ends after 3 seconds of quiet, instead of asking the caller whether they are still there. |
| The agent looks for times on a date that has passed (a date given without its year) | Refused, with a note to check the year; it is never answered with other days' times. |
| The caller says no, or is unsure, at a read-back | Nothing changes: a move or cancellation needs the confirm token from the read-back and a second call. |
| A move or cancellation less than 24 hours ahead | Refused by the booking rules; the agent tells the caller and hands the call to the front desk. |
| The call's audio connection never opens | The app hangs up after 15 seconds and records the call as "never connected". |
| A phone call from a number not on the allow list | Rejected without being answered. |
| A forged incoming-call event, callback or media connection | Refused: each needs a secret for its purpose (for callbacks and media, also for their call), and callbacks and media must carry Call Automation's signed token for this resource. |
| A tool hits an unexpected error | The agent gets a generic message and the error is audited; logs never hold what the caller said. |
| A recording event is delivered twice | The stored recording is kept; nothing is copied or overwritten again. |
| Copying a recording fails or times out | The call is marked "not stored"; the call itself is unaffected, and a stored recording is never undone. |

## Numbers

Measured on 2026-12-14 unless dated otherwise:

| Measure | Value |
|---|---|
| Tests (`uv run pytest --cov`) | 704 passed (2026-12-20) |
| Line and branch coverage | 99.59% (gate: 80%, 2026-12-20) |
| Scripted conversations, offline (`uv run python evals/run.py --offline`) | 20 of 20 pass (2026-12-20) |
| Response latency on live browser calls (7 calls, 1–2.5 minutes each) | p50 309–845 ms, p95 619–2,767 ms per call |

The offline conversations check the call flow and the tools (tool order and results, the
confirm step, the database afterwards, the handoff and the fixed lines) against scripted
agent turns; they do not measure the model. The live latencies are from calls to the
deployed service (Azure, East US 2), from the end of the caller's turn to the agent's first
audio, as shown on the calls page.

**Against the live model** (`uv run python evals/run.py --live`, paid, measured on 2026-12-20
with `gpt-realtime-mini` and a second model playing the caller): 13 of 16 conversations
passed in the first full run. One of the three failures was a real fault (a date read as
last February), one was the simulated caller giving up, and one was a check that counted a
harmless repeated request as a second booking. After the fixes, the conversations they
touched were run again and passed. That is one pass each, not a success rate, and the 16
have not been run again together. Four were not run: three cannot be staged live, and one
needs the clinic to be open. A conversation cost about $0.07 at list prices. Turns were
typed, so speech recognition was not tested.

## Tech stack

[![CI](https://github.com/vivektmore/voice-receptionist/actions/workflows/ci.yml/badge.svg)](https://github.com/vivektmore/voice-receptionist/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)](.python-version)

- **Voice:** Azure AI Voice Live (`gpt-realtime-mini`, an Azure neural voice), Azure
  Communication Services Call Automation and the ACS Calling SDK for the browser pages
- **App:** Python 3.12, FastAPI, SQLAlchemy and Alembic, Postgres 16, the MCP Python SDK
- **Quality:** uv, ruff, mypy (strict), pytest with Testcontainers, gitleaks, pre-commit
- **Delivery:** Docker, GitHub Actions, GHCR, Terraform, Azure Container Apps, Blob Storage

## Project structure

```text
src/receptionist/   the app: calls, voice session, tools, front desk, calls page
  prompts/          the agent's system prompt
  web/              the call, front desk and calls pages
migrations/         Alembic migrations
scripts/            synthetic data seeding
tests/              unit and integration tests, and fakes for every Azure service
evals/              scripted conversations: 20 scenarios, run offline in CI and live by hand
infra/              Terraform for Azure
docs/               running locally, deploying, operating, and the decision records
```

## Design decisions

- [0001. Azure Voice Live and Communication Services](docs/adr/0001-azure-voice-live-and-acs.md):
  one Azure stack for telephony, speech and model, and what ACS's announced retirement means.
- [0002. Voice Live model, voice and client](docs/adr/0002-model-and-voice-tier.md): the
  lowest-cost model that handles the tool flows, and how cost per call is computed.
- [0003. Clinic tools as an MCP server](docs/adr/0003-tools-as-mcp-server.md): one tool
  table for MCP and Voice Live, called in process during a call.
- [0004. Front desk handoff](docs/adr/0004-front-desk-handoff.md): Add Participant rather
  than transfer, so a missed ring falls back to taking a message.
- [0005. Recordings in Blob Storage](docs/adr/0005-recordings-in-blob.md): copied from Call
  Automation with the app's managed identity; no storage keys anywhere.

## Possible next steps

Left out on purpose, to keep the scope to one clinic's receptionist:

- Appointment reminders, outbound calls, payments and insurance claims.
- Languages other than English.
- Integration with a real practice-management system; Postgres is the system of record.
- More than one app replica: calls in progress live in one process's memory, so scaling
  out needs shared call state first.
- A managed database (Azure Database for PostgreSQL) instead of Postgres in a container, once
  the load or the data justifies its cost.
- Moving the telephony layer to a Teams-aligned path before ACS's standalone support ends in
  September 2028 (see ADR 0001).
- Serving the ACS Calling SDK bundle from the app itself, pinned with Subresource Integrity,
  instead of loading it from jsDelivr.
- **Data retention:** call records, transcripts, recordings, patient names and phone numbers
  stay until deleted. Before real use, agree a retention period with the clinic (for example
  90 days for recordings, in line with GDPR or India's DPDP Act and any health-record rules
  that apply) and add a scheduled purge, with a Blob Storage lifecycle rule for recordings.

## Production & engineering standards

- **Privacy-safe logging & secret hygiene:** Log filters ([`log_setup.py`](src/receptionist/log_setup.py)) strip query strings and tokens from HTTP/WebSocket access logs and redact emails, phone numbers, bearer tokens, and API keys before emission, verified by unit tests ([`test_log_setup.py`](tests/unit/test_log_setup.py)).
- **Deterministic call-flow & booking guardrails:** Two-step confirmation tokens for moves/cancellations, the 24-hour change policy, silence reprompting, call time caps, per-purpose signed callback/media verification, and front-desk handoff rules are enforced in code rather than relying on the voice model alone.
- **Automated quality gates & scripted evals:** Every pull request runs `ruff`, `mypy --strict`, `pytest --cov` (`>= 80%` gate with Testcontainers Postgres), 20 scripted offline conversations ([`evals/run.py`](evals/run.py)), `pip-audit`, `gitleaks` secret scanning, a Docker build with a Trivy image scan, and Terraform validation ([`ci.yml`](.github/workflows/ci.yml)).
- **Zero-secret Azure delivery & safe rollouts:** Recordings use the app's managed identity (no storage keys), [`infra/`](infra/) Terraform (with committed multi-platform `.terraform.lock.hcl`) provisions isolated migration/seed Container App jobs, and [`deploy.yml`](.github/workflows/deploy.yml) gates releases on CI using passwordless Azure OIDC and revision-verified `/health` checks.
- **Kill switch & rate limit:** `AUTOMATION_PAUSED=true` makes the receptionist answer no new calls within a minute, without a redeploy, and the pages, tokens and MCP endpoint are rate-limited per client ([operations guide](docs/operations.md#pause-automation-kill-switch)).

## Adapting this for your team

This service is structured for rapid clinic or call-center customization: update business facts, hours, and accepted plans in `clinic.yaml`, connect your practice-management system or CRM behind the clinic tool layer, swap telephony/voice settings for your Azure tenant, and provision directly into your Azure subscription via `infra/`.

---

Swanvik Dental Studio is a fictional dental clinic used as the reference business; all data is synthetic.

**Hire me / Contact:** [Hire me on Upwork](https://www.upwork.com/freelancers/~01415381fb8bfbf8bb), LinkedIn https://www.linkedin.com/in/vivektmore/ and vivektmore@gmail.com
