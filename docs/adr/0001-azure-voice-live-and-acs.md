# 0001. Azure Voice Live and Communication Services as the voice stack
- Status: Accepted
- Date: 2026-12-12

## Context
The receptionist takes calls from a browser and, when configured, from a phone number. It
needs speech in, a model with tool calls, speech out, turn detection and barge-in, a way to
bring a human into the call, and recordings. Many buyers of this kind of agent already run
on Azure. Constraints: a small monthly Azure budget, one builder, and tests that run
without Azure keys.

## Decision
Build entirely on Azure: Azure Communication Services (ACS) Call Automation answers every
call (browser VoIP or phone) and streams its audio to the app, which bridges it to an Azure
AI Voice Live session; Voice Live does speech, model, voice, turn detection and barge-in.
The app hosts the clinic tools, the handoff and the call records, on Container Apps.

## Alternatives considered
- Pipecat on Azure Speech and Azure OpenAI: cheaper per call and portable across
  providers, but more pipeline code to own (turn detection, interruption, audio plumbing)
  and less Microsoft-native.
- A hosted voice platform (Vapi, Retell): fastest to build, but the platform does the
  engineering this project exists to show.
- A local model as a fallback: adds latency per turn and still needs speech services; a
  failed model hands the call to a person instead (ADR 0004).

## Consequences
- One managed service owns the hard real-time parts; the app's code is the bridge, the
  tools and the policy around them, which are tested against fakes without Azure.
- Audio costs more per call than a pipeline of separate services; cost is measured per call.
- Tied to Azure: Voice Live's model list and regions decide where it runs (ADR 0002).
- ACS is being retired as a standalone offering. Microsoft's retirement guide (read
  2026-12-12) says the announcement was made on September 23, 2026, effective September 30,
  2028; that "Call Automation remains supported under the existing support terms through
  September 30, 2028", after which support continues only for documented Teams scenarios;
  that the Calling SDK, Call Recording and Audio Streaming are classed as breaking changes;
  that customers without an ACS resource created before October 23, 2026 "will not be able
  to acquire phone numbers"; and that for new ACS resources "phone number capabilities are
  intentionally disabled". So the browser path works today, a phone number may not be
  obtainable without an ACS resource created before that date, and the telephony layer must
  be revisited before September 2028 (Teams Phone extensibility or another carrier in front
  of Voice Live).

## Sources
- ACS retirement and breaking changes guide:
  https://learn.microsoft.com/en-us/azure/communication-services/acs-retirement-and-breaking-changes-guide
- Voice Live overview: https://learn.microsoft.com/en-us/azure/ai-services/speech-service/voice-live
