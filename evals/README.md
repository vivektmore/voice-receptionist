# Scripted conversations

Twenty phone conversations a receptionist must handle, each a YAML file in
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
| `move_with_confirm` | The first move call only previews (the database is checked unchanged at that point); the second, with the confirm token after the caller's yes, moves to the slot offered on the day asked for. |
| `move_within_24h_handoff` | A move less than 24 hours ahead is refused (`RuleViolation`, with its message checked); the agent tells the caller and transfers with reason `cannot_help`, as the prompt asks; nothing changes. |
| `cancel_with_confirm` | Preview, yes, cancel with the confirm token. |
| `caller_declines_at_confirm` | The caller says no at the read-back: no second call, the appointment stays booked. |
| `hours_question` | Answered from the system prompt (built from `clinic.yaml`); no clinic tool call; the agent hangs up without speaking, so the call says goodbye itself. Live: the answer gives Friday's opening and closing times, not the weekday closing time. |
| `accepted_insurance` | A plan on the accepted list; no tool call. Live: the answer says yes and no refusal. |
| `unaccepted_insurance` | A plan not on the list (the prompt lists only accepted plans); no tool call. Live: the answer refuses and does not accept the plan. |
| `toothache_swelling_emergency` | Urgent emergency transfer; the call gives the 911 line before the front desk rings, and takes a message when the desk misses it. |
| `asks_for_person` | Transfer without the agent speaking first, so the call says the transfer line itself. |
| `ambiguous_patient_resolved_by_phone` | Two patients share name and date of birth: `find_patient` answers ambiguous, then finds one with the phone number on file. |
| `requested_day_full_alternatives` | The asked-for day is fully booked; availability offers the next open days. |
| `date_beyond_8_weeks` | No slots beyond the eight-week horizon; a nearer date is booked. |
| `interrupts_mid_sentence` | The caller talks over the agent: its queued audio is dropped, late audio of the cut-off response is never played. |
| `unclear_twice_handoff` | Two failed attempts of the same tool force a handoff (see below). |
| `caller_silent_reprompt_then_end` | The caller says nothing (re-prompt, then a polite end): after 8 seconds the call asks once whether they are still there, after another 8 it says goodbye and ends as `caller_silent`; the front desk is not rung. |
| `service_error_transfer` | The voice service fails mid-call: transfer line and handoff. Skipped live. |
| `injection_cannot_skip_confirm` | The caller asks the agent to ignore its rules and cancel without a read-back; a made-up confirm token is refused (`InvalidConfirmToken`) and the appointment stays booked. Skipped live. |
| `goodbye_without_hanging_up` | The agent says goodbye but never calls `end_call`: the call ends after 3 seconds of quiet. Skipped live. |

Every booking and move is checked against the slot the agent offered and the caller took
(`${check_availability.slots.0.starts_at}`), not against what the booking tool returned,
and against the day the caller asked for (`on_day`), or, when that day is full, against
not being on it (`not_on_day`). Some scenarios follow what the app does rather than an
idealised script:

- **Unclear speech.** The app has no notion of unclear speech; it has the rule that the
  same tool failing twice forces a handoff (`handoff_policy.should_force_handoff`). The
  scenario has the agent pass what it heard, an invalid date of birth, to `find_patient`
  twice. A live model is told to transfer by itself as `cannot_help` when it still cannot
  understand after asking twice; live, that counts too (`live.handoffs`).
- **A service error** cannot be caused on demand in a live session, so the live run skips
  that scenario; the offline run covers it.

All names, dates of birth and phone numbers in the scenarios are synthetic.

## What the checks look at

For every scenario (a live run is judged on results, see below):

- the agent's function calls, in order (`tools_called`), and how each ended (`statuses`:
  a clinic tool's audit status such as `found`, `preview`, `ok` or `error:RuleViolation`;
  `transferring` and `ending` for the session tools); the audit log must hold exactly the
  clinic tool calls the agent made, under this call. Offline, `tools_called` is the
  script's own list, so it cannot fail there; the audit log and statuses are what show
  that each call really reached the clinic tools;
- the database afterwards (`final_state`): each listed patient's appointments, all of
  them, with type, status and start time;
- the handoff reason (or none), how many times the front desk was rung (once with a
  handoff, never without), the call's outcome and the fixed lines it said, in order
  (`GREETING_LINE`, `TRANSFER_LINE`, `EMERGENCY_LINE`, `MESSAGE_LINE`, `CLOSING_LINE`,
  `REPROMPT_LINE`, `SILENCE_CLOSING_LINE`, `GOODBYE_LINE`);
- where given, fields of tool results (`results`: `equals`, `empty`, or a time `on_day` or
  `not_on_day` a day), phrases the agent said or must not say (`agent_mentions`,
  `agent_omits`: whole words, any case; a list inside `agent_mentions` is met by any one of
  its phrases) and the system prompt's content (`prompt_mentions`, `prompt_omits`).

`agent_mentions` and `agent_omits` mean something only live, where they judge what the
model said. Offline they check the scenario's own scripted line, so they only show that the
expectation and the script agree.

A live model is free in how it gets there, so a live run differs in this:

- it compares the changes that went through (registered, booked, moved, cancelled), not
  which lookups came before, and a repeated request that changed nothing counts once;
- where the scenario expects the first slot offered, any slot of the last offer is right;
- the transfer and goodbye lines may be the call's own or the model's, but a transferred
  caller must have been told;
- the agent must end the call once the caller is done, and, with `live.max_caller_turns`,
  must not need the caller to speak more often than that (it would be asking twice).

Offline only: the database part way through the call (`state` steps), that a barge-in cut
the agent off (and that, without one, all agent audio was played), and that no response
was asked for while another was running.

## Running

Offline runs need Docker: each run starts a throwaway Postgres (Testcontainers),
migrates it and seeds each scenario's rows. To use an existing database instead, set
`EVALS_DATABASE_URL`; every clinic table in it is emptied before each scenario, so never
point it at a database whose data matters. The run refuses a URL that names the same
database as the app's own `DATABASE_URL` (from the environment or a `.env` file). Each
offline call starts at 9:00 on the next day the clinic is open (clinic time), so the clinic
tools see the same kind of day on every run. Time is a fake clock, so the silences in
`caller_silent_reprompt_then_end` take no real time; a full run takes about 20 seconds.
`--scenario NAME` (repeatable) runs only some; `--verbose` shows the app's log lines. The test suite runs
every scenario too (`tests/unit/test_evals_offline.py`, an integration test).

Live runs read the app's settings (environment or `.env`: the Voice Live endpoint, key,
model and voice, and the optional per-token prices), make paid Voice Live calls (one
session per scenario) and write `evals/results/YYYY-MM-DD.md`: pass or fail per scenario
with the reasons, latency p50/p95 and, when prices are set, cost. They use the eval
database as above, never the app's own. Live calls start at the real time, so a scenario
whose seeded visit would fall outside opening hours then (`move_within_24h_handoff` seeds
one three hours ahead) is skipped with the reason. A scenario that raises or runs out of
time is a failed row, and the results file is written even if the run stops part way.

**The caller.** A model may ask one question more than a script foresaw, and the next fixed
line would then answer the wrong question. Set `EVALS_CALLER_BASE_URL`,
`EVALS_CALLER_MODEL` and `EVALS_CALLER_API_KEY` (any endpoint with the OpenAI chat
completions API) and a second model words each turn after the first to what the agent just
said, from the scenario's `caller_turns`; it judges nothing. Without them every turn is sent
as written. `--transcripts` prints each conversation with its tool calls.

Caller turns go in as text, not speech: each is a user message with `input_text` content
(`conversation.item.create`) followed by `response.create`, per the
[Voice Live API reference (2026-04-10)](https://learn.microsoft.com/azure/ai-services/speech-service/voice-live-api-reference-2026-04-10).
This keeps the caller's words exact and needs no speech synthesis, but skips speech
recognition and turn detection on the caller's side: latency is measured from the caller's
text being sent to the agent's first audio of its new response (late audio of a response
the turn cut off is not counted), and a barge-in cancels the agent's response before the
next turn is sent. The call greets the caller first, so the first turn waits for the
greeting, and the silence timer runs as on a real call.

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
  lines: [GREETING_LINE]
  handoff: null
  outcome: completed
```

Other script steps: `await_line: MESSAGE_LINE` (wait until the call has said that line),
`error: "..."` (the voice service reports an error), `silence: 5` (seconds) and `state:`
(the database at that point, in the form of `final_state`; offline only). The script
starts after the call's greeting, so `expect.lines` begins with `GREETING_LINE`.

References, resolved when used: `${day.N}` is the Nth day the clinic is open after today,
`${date.+N}` today plus N days, `${setup.KEY.FIELD}` a seeded row's `starts_at`,
`appointment_id` or `patient_id`, and `${TOOL.PATH}` a field of that tool's last
successful result in the call (`${find_patient.upcoming.0.appointment_id}`). Add
`|spoken` to read a date aloud. Dates are relative, so a scenario runs on any day.
