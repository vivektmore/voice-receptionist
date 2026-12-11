# 0002. Voice Live model, voice and client
- Status: Accepted
- Date: 2026-12-11

## Context
Each call is one Azure Voice Live session: caller audio in, agent audio out, with turn
detection, barge-in and tool calls handled by the service. Voice Live bills by the model
chosen: every model falls into one of three pricing categories (Voice Live Pro, Standard and
Lite), and there is no tier to pick separately. The agent must follow multi-step tool flows
reliably (identify by name and date of birth, read back a preview, act only on a spoken yes),
keep turn latency low on a phone line, and cost as little as possible. Model availability
differs by resource region.

## Decision
- **Model:** `gpt-realtime-mini` (Voice Live Standard): a speech-to-speech realtime model
  with native function calling, one step below the Pro realtime models. It is config
  (`VOICE_LIVE_MODEL`), so it can change without code changes.
- **Voice:** `en-US-AvaNeural`, an Azure standard neural voice (`type: azure-standard`), set
  by `VOICE_LIVE_VOICE`. Not an HD or custom voice: custom voices are billed separately for
  training and hosting.
- **Caller transcription:** `azure-speech`, language `en`.
- **Turns:** `azure_semantic_vad` with `interrupt_response: true` and `create_response: true`
  (server-side turn detection with barge-in), plus `azure_deep_noise_suppression` and
  `server_echo_cancellation`. The semantic detector judges the end of a turn by what the
  caller said, not by volume alone, so a caller who pauses while reading out a date of birth
  or a member ID is less likely to be cut off. It also offers `remove_filler_words` (not set
  yet), which stops fillers such as "uh" and "mm" from interrupting the agent. The how-to guide's turn detection table
  also lists `interrupt_response` as "Only available with type `azure_semantic_vad` and
  `azure_semantic_vad_multilingual`".
- **Audio:** `pcm16` at 24 kHz mono in both directions.
- **API:** version `2026-04-10`, pinned in code.
- **Client:** the official `azure-ai-voicelive` SDK (typed, `py.typed`), used only to open the
  WebSocket: it builds the URL, adds the `api-key` header and rejects redirects. Events are
  sent and parsed as plain JSON by our own pure functions, so they are unit-tested without a
  network. The SDK's DEBUG logging, which prints every received message, is turned off.
- **Region:** the resource goes in a US region that offers `gpt-realtime-mini`. On the region
  page read for this record those are `centralus`, `eastus2` and `westus2` (LLM processing
  scope: Global). It is not offered in `eastus`, `westus` or `westus3`. Infrastructure picks
  one of the three; if none is allowed for the subscription, stop and revisit this record.

## Alternatives considered
- `gpt-realtime` or `gpt-realtime-2.1` (Pro): stronger, but the Pro category costs more; try
  them only if `gpt-realtime-mini` fails the scripted-call evaluation.
- `gpt-4.1-mini` (Standard, text model with Azure speech in and out): offered in more US
  regions, including `eastus` and `westus`; the fallback if the realtime model is unavailable.
- Lite models (`gpt-4.1-nano`, `gpt-5-nano`, `phi4-mm-realtime`, `microsoft-realtime-flash-1`):
  cheapest, but too risky for the identity and confirmation steps.
- `server_vad`: the default detector, which "detects start and end of speech based on audio
  volume". The SDK's `ServerVad` model has an `interrupt_response` field too, so barge-in may
  work with it, but the guide does not document that, and a volume-only end of turn suits
  callers reading out numbers less well.
- A bare `websockets` client: works, but would re-implement the SDK's URL building and
  authentication for no gain.

## Consequences
- Cost per call is measured from the token usage in each `response.done` and published, not
  estimated here; the prices it is multiplied by are settings (see Pricing below).
- Cached input tokens are not counted separately: `Usage` reports audio and text tokens only,
  so a cost estimate that prices cached tokens at a lower rate may drift from the bill.
- With Global processing scope, speech and model inference may run outside the resource's
  region. All data in this project is synthetic.
- Revisit when the evaluation shows quality problems, when measured cost or latency is too
  high, or when the model list or regions change.

## Pricing
Each call's cost is its token usage times three settings, in US dollars per million tokens:
`VOICE_LIVE_AUDIO_INPUT_USD_PER_1M`, `VOICE_LIVE_AUDIO_OUTPUT_USD_PER_1M` and
`VOICE_LIVE_TEXT_USD_PER_1M`. The sum is computed in exact decimal arithmetic and rounded half
up to $0.0001 (the precision of `calls.cost_usd`).

**The defaults are 0, and with all three at 0 a call records no cost (not $0) until the owner
sets them; the service logs this once.** On
2026-12-11 the Azure pricing page for Speech (Voice Live section) showed the Voice Live rows
with no amounts in the copy that could be read ("$-" in every cell, the units given as "per m
token billing"), so no current rate was confirmed and none is used as a default.

For reference only, the Voice Live announcement on Microsoft Tech Community (dated 2025-06-30,
read 2026-12-11) listed these USD prices per million tokens for the tier then called Basic,
which held the mini realtime model. The tier names differ from today's (Pro, Standard,
Lite), so check the pricing page before using them:

| Tokens | Input | Cached input | Output |
| --- | --- | --- | --- |
| Native audio (GPT-4o Mini-Realtime) | 11 | 0.33 | 22 |
| Text | 0.66 | 0.33 | 2.64 |

`gpt-realtime-mini` is a speech-to-speech model, so its audio tokens take the native audio
rates. `Usage` reports input and output text tokens as one count, so a single text rate
applies to both; setting it to the output rate gives an upper bound. Cached tokens are not
counted (see Consequences).

## Sources (read 2026-12-11)
- Voice Live overview, pricing categories and models:
  https://learn.microsoft.com/en-us/azure/ai-services/speech-service/voice-live
- How to use the Voice Live API (connection, authentication, session settings, voices,
  transcription models): https://learn.microsoft.com/en-us/azure/ai-services/speech-service/voice-live-how-to
- API reference 2026-04-10 (client and server events, audio formats, usage):
  https://learn.microsoft.com/en-us/azure/ai-services/speech-service/voice-live-api-reference-2026-04-10
- Function calling in a Voice Live session:
  https://learn.microsoft.com/en-us/azure/ai-services/speech-service/how-to-voice-live-function-calling
- Proactive (pre-generated) messages:
  https://learn.microsoft.com/en-us/azure/ai-services/speech-service/how-to-voice-live-proactive-messages
- Region support, Voice Live tab:
  https://learn.microsoft.com/en-us/azure/ai-services/speech-service/regions?tabs=voice-live
- Prices (Voice Live rows showed no amounts when read):
  https://azure.microsoft.com/en-us/pricing/details/speech/
- Voice Live pricing announcement, 2025-06-30:
  https://techcommunity.microsoft.com/blog/azure-ai-services-blog/-/4428687
