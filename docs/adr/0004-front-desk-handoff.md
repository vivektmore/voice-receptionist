# 0004. Front desk handoff by Add Participant, with a message when nobody answers
- Status: Accepted
- Date: 2026-12-12

## Context
The agent hands a call to a person for a dental emergency, when the caller asks for a
person, when a move or cancellation is refused because the appointment is less than 24 hours
away, when the same tool fails twice, when the voice service fails, and shortly before the
5-minute cap. The person is the clinic's front desk, played by a browser page with its own
ACS identity. If nobody answers within 20 seconds, the caller must not be left in silence:
the agent takes a message (name, callback number, reason), and the summary waits on the
front desk page as a missed handoff.

## Decision
Ring the front desk into the existing call with Call Automation's Add Participant, with an
invitation timeout of `HANDOFF_RING_SECONDS`, while the app stays on the call and the agent
keeps the caller company with a line every few seconds. An urgent caller hears about 911 before
the ring starts, not after it. Call Automation's answer decides the ring; the app's own clock is
only a backstop a few seconds later. When the desk answers, the voice session closes and the
app leaves the call, so the caller and the desk talk on their own. When nobody answers, the
agent takes the message and the handoff is stored as missed with its summary.

## Alternatives considered
- Transfer the call to the front desk: the simpler call, but it has no timeout or cancel
  and takes the app off the call, so a ring nobody answers could not fall back to the agent
  taking a message.
- A phone number for the front desk: costs a number and per-minute charges, and a browser
  page can show the summary card next to the call.

## Consequences
- The missed-call path is the agent's own, tested with simulated Call Automation events.
- The app holds the call during the ring, so the ring and its grace are counted into the
  time-limit handoff, which starts early enough to fit them.
- A desk that answers just after the app gave up is taken off the call again, once.
- The front desk can take calls only while its page is open.
