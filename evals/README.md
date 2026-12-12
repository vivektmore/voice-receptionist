# Scripted conversations

Eighteen phone conversations a receptionist must handle, each a YAML file in
[`scenarios/`](scenarios), run in two ways:

| Run | Command | What it measures |
|---|---|---|
| Offline (CI) | `uv run python evals/run.py --offline` | The call flow and the clinic tools, against scripted agent turns. |
| Live (by hand) | `uv run python evals/run.py --live` | The real model through Azure Voice Live: whether it picks the right tools, plus latency and cost. |

**Offline runs do not measure the model.** In an offline run the agent's side (what the
model says and which tools it calls, with which arguments) is written in the scenario, so
it cannot be wrong in the way a model can. What is real is everything around it: the
`CallOrchestrator`, the clinic tools and their rules, identity and confirm tokens, the
handoff policy, the fixed lines the call says, and a real Postgres. Live runs send the
caller's turns to the real model and judge its calls with the same checks.

## The scenarios

| Scenario | What it checks |
|---|---|
| `new_patient_books_checkup` | Not on file, registered (name, date of birth, phone), checkup booked. |
| `existing_patient_books_cleaning` | Found by full name and date of birth, cleaning booked. |
| `move_with_confirm` | The first move call only previews; the second, with the confirm token after the caller's yes, moves. |
| `move_within_24h_handoff` | A move less than 24 hours ahead is refused (`RuleViolation`); the agent transfers; nothing changes. |
| `cancel_with_confirm` | Preview, yes, cancel with the confirm token. |
| `caller_declines_at_confirm` | The caller says no at the read-back: no second call, the appointment stays booked. |
| `hours_question` | Answered from the system prompt (built from `clinic.yaml`); no tool call. |
| `accepted_insurance` | A plan on the accepted list; no tool call. |
| `unaccepted_insurance` | A plan not on the list (the prompt lists only accepted plans); no tool call. |
| `toothache_swelling_emergency` | Urgent emergency transfer; the front desk misses it, so the call gives the 911 line, then takes a message. |
| `asks_for_person` | Transfer without the agent speaking first, so the call says the transfer line itself. |
| `ambiguous_patient_resolved_by_phone` | Two patients share name and date of birth: `find_patient` answers ambiguous, then finds one with the phone number on file. |
| `requested_day_full_alternatives` | The asked-for day is fully booked; availability offers the next open days. |
| `date_beyond_8_weeks` | No slots beyond the eight-week horizon; a nearer date is booked. |
| `interrupts_mid_sentence` | The caller talks over the agent: its queued audio is dropped, late audio of the cut-off response is never played. |
| `unclear_twice_handoff` | Two failed attempts of the same tool force a handoff (see below). |
| `caller_silent` | No re-prompt exists (see below): the call reaches its time-limit handoff and ends with the closing line. |
| `service_error_transfer` | The voice service fails mid-call: transfer line and handoff. Skipped live. |

Some scenarios follow what the app does rather than an idealised script:

- **Unclear speech.** The app has no notion of unclear speech; it has the rule that the
  same tool failing twice forces a handoff (`handoff_policy.should_force_handoff`). The
  scenario has the agent pass what it heard, an invalid date of birth, to `find_patient`
  twice. A live model may instead transfer by itself as `cannot_help`, which the checks
  count as a different flow.
- **A silent caller.** There is no silence timer, and Voice Live starts a response only on
  speech, so the agent does not re-prompt a silent caller. The call runs to its time-limit
  handoff (the scenario sets `MAX_CALL_SECONDS` to 60, so that is at 20 seconds) and, with
  nobody at the front desk, ends with the polite closing line.
- **A service error** cannot be caused on demand in a live session, so the live run skips
  that scenario; the offline run covers it.

All names, dates of birth and phone numbers in the scenarios are synthetic.

## What the checks look at

For every scenario, offline and live:

- the agent's function calls, in order (`tools_called`), and how each ended (`statuses`:
  a clinic tool's audit status such as `found`, `preview`, `ok` or `error:RuleViolation`;
  `transferring` and `ending` for the session tools); the audit log must hold exactly the
  clinic tool calls the agent made, under this call;
- the database afterwards (`final_state`): each listed patient's appointments, all of
  them, with type, status and start time;
- the handoff reason (or none), the call's outcome and the fixed lines it said
  (`TRANSFER_LINE`, `EMERGENCY_LINE`, `MESSAGE_LINE`, `CLOSING_LINE`);
- where given, fields of tool results (`results`), words the agent said
  (`agent_mentions`) and the system prompt's content (`prompt_mentions`, `prompt_omits`).

Offline only: that a barge-in cut the agent off (and that, without one, all agent audio
was played), and that no response was asked for while another was running.

## Running

Offline runs need Docker: each run starts a throwaway Postgres (Testcontainers),
migrates it and seeds each scenario's rows. To use an existing database instead, set
`EVALS_DATABASE_URL`; every clinic table in it is emptied before each scenario, so never
point it at a database whose data matters. Time is a fake clock, so the 20-second wait in
`caller_silent` takes no real time; a full run takes about 20 seconds. `--scenario NAME`
(repeatable) runs only some; `--verbose` shows the app's log lines. The test suite runs
every scenario too (`tests/unit/test_evals_offline.py`, an integration test).

Live runs read the app's settings (environment or `.env`: the Voice Live endpoint, key,
model and voice, and the optional per-token prices), make paid Voice Live calls (one
session per scenario) and write `evals/results/YYYY-MM-DD.md`: pass or fail per scenario
with the reasons, latency p50/p95 and, when prices are set, cost. They use the eval
database as above, never the app's own.

Caller turns go in as text, not speech: each is a user message with `input_text` content
(`conversation.item.create`) followed by `response.create`, per the
[Voice Live API reference (2026-04-10)](https://learn.microsoft.com/azure/ai-services/speech-service/voice-live-api-reference-2026-04-10).
This keeps the caller's words exact and needs no speech synthesis, but skips speech
recognition and turn detection on the caller's side: latency is measured from the caller's
text being sent to the agent's first audio, and a barge-in cancels the agent's response
before the next turn is sent.

## Writing a scenario

```yaml
name: my_scenario
description: What the scenario is and how it maps to the app's behaviour.
caller_turns:                      # what the caller says, in order (sent by the live run)
  - "Maya Thornton, April 12th, 1988."
setup:                             # synthetic rows before the call
  patients:
    maya: {full_name: Maya Thornton, date_of_birth: "1988-04-12", phone: "+1-212-555-0131"}
  appointments:
    maya_checkup: {patient: maya, type_code: checkup, starts: "${day.6}T10:00"}
front_desk: answered               # or missed
script:                            # the agent side, for the offline run
  - caller                         # the next caller turn (caller_interrupts: over the agent)
  - call: find_patient
    args: {full_name: Maya Thornton, date_of_birth: "1988-04-12"}
  - agent: "Thank you, Maya."      # audio_seconds and cut_off are optional
  - call: end_call
expect:
  tools_called: [find_patient, end_call]
  statuses: [found, ending]
  final_state:
    patients:
      maya: [{type_code: checkup, status: booked, starts_at: "${setup.maya_checkup.starts_at}"}]
  handoff: null
  outcome: completed
```

Other script steps: `await_line: MESSAGE_LINE` (wait until the call has said that line),
`error: "..."` (the voice service reports an error) and `silence: 5` (seconds).

References, resolved when used: `${day.N}` is the Nth day the clinic is open after today,
`${date.+N}` today plus N days, `${setup.KEY.FIELD}` a seeded row's `starts_at`,
`appointment_id` or `patient_id`, and `${TOOL.PATH}` a field of that tool's last
successful result in the call (`${find_patient.upcoming.0.appointment_id}`). Add
`|spoken` to read a date aloud. Dates are relative, so a scenario runs on any day.
