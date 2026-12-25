# Changelog

All notable changes to this project are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [1.1.0] - 2026-12-25

### Added

- Let an automated caller test the receptionist: a fixed identity to call, test patients, and an address that says what a call saved, off by default
- Kill switch, rate limit, CodeQL, SBOM and security policy (#28)
- Email the owner when calls fail (#26)

### Fixed

- Tell the caller the result of a booking, move or cancellation before hanging up, even when the agent leaves it out
- Give the 911 line before the front desk rings, and speak to callers on hold
- Find patients whose name is heard in another spelling, with their date of birth and phone number
- Refuse a date that is not the weekday the caller asked for
- Keep the idempotency key away from the voice agent
- Write server errors as JSON so the failure alert sees them (#27)
- Check the database in /health and add /live (#23)

### Documentation

- Add jump links under the README video
- Order README sections by build lifecycle (#30)
- Merge the two production sections into one (#29)
- Add Upwork link to the hire section (#25)
- Add production readiness table and operations guide (#24)
- Compress the README GIF so the page loads faster (#22)

## [1.0.1] - 2026-12-20

### Fixed

- End calls cleanly, confirm changes once and refuse past dates (#20)

### Maintenance

- Prepare release 1.0.1 (#21)

## [1.0.0] - 2026-12-20

### Added

- Add PII/secret log redaction, .gitattributes, and prepare workflow hardening parity (#14)
- Annotate all MCP tools with behaviour hints (#7)
- Greet the caller and re-prompt a silent caller
- Call recordings, transcripts and calls page
- Front desk handoff with summary and missed-call fallback
- Browser and phone entry points via ACS Call Automation
- Call orchestrator with forced handoff, barge-in and metrics
- Voice Live session adapter and system prompt
- MCP server exposing clinic tools
- Appointment and patient tools with confirmation, idempotency and audit log
- Clinic hours and scheduling rules
- Database schema, migrations and seed data

### Changed

- Let the tool dispatch run a tool at a given time

### Fixed

- Problems found on the first live deploy (#6)
- Count the call's time cap from answering in the conversation too
- Hand a change less than 24 hours ahead to the front desk
- Treat every name for this machine as the same database server
- Say the call may be recorded, not that it is
- Mark a line as running before it is sent
- End the caller's speech only when the service hears it stop
- Count a caller turn heard only by its transcript as an answer
- Keep stored recordings through redelivered events and copy them in the background
- Renew the front desk page's ACS token and show when it is disconnected
- Let Call Automation decide a missed ring and keep missed handoffs out of the app hook
- Shield the hang-up, recheck a call after its media token, and hang up unbridged calls on shutdown
- Hang up calls that never bridge, keep silence flowing and record every call
- Start the time-limit handoff when the clock wakes and ignore a rejected duplicate response
- Speak the transfer line safely, keep the call open through the front desk ring, and pace audio for barge-in
- Hold the next Voice Live response until every tool result is in and report dropped connections
- Audit every MCP call and fail closed on an empty access key
- Bind appointment changes to a verified caller identity
- Reject off-grid and past-closing starts in scheduling rules

### Documentation

- Add Production & Engineering Standards and team customization sections (#16)
- Say which numbers are not measured (#10)
- Say what the product does in the README title (#9)
- Link the walkthrough video in the README (#8)
- Say when the greeting mentions recording
- Refresh the README's test and coverage figures
- Tighten the README's overview and quick start
- Migrate and seed before the first local call
- Say the media bridge passes silent frames on
- Bring the agent guide up to date
- The scripted conversations' greeting, silent caller and stricter checks
- Scripted conversations in the README
- README and ADRs
- How to run and place a call locally
- Record how call cost is priced in ADR 0002
- Ground the turn detector choice and note uncounted cached tokens in ADR 0002
- ADR 0002 on the Voice Live model, voice and client

### Build and CI

- Pin actions, gate deploys on CI, add pip-audit, Trivy and banned-word checks (#17)
- Bump uv to 0.14.0 via ghcr.io/astral-sh/uv stage (#15)
- Bump fastapi from 0.167.0 to 0.168.1 (#12)
- Bump pyyaml from 6.0.4 to 6.0.5 (#13)
- Run the scripted conversations offline and type-check evals
- Deploy workflow and Azure infrastructure
- Update actions, run push CI on main only, keep Python on 3.12
- Uv project with lint, type-check and test tooling

### Maintenance

- Prepare release 1.0.0 (#19)
- Standardize copyright holder name to Vivek More (#18)
- Let Dependabot watch the Terraform providers
- Hold the scripted conversations to what the caller asked and accepted
- Scripted conversation scenarios
- Split the clinic tool tests into one file per tool
- Project skeleton, settings, health endpoint and CI
