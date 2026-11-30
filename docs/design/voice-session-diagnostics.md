# Voice session diagnostics

**Status:** implemented. Builds on
[voice-connection-diagnostics.md](voice-connection-diagnostics.md), which covers the
`Voice.connection` breadcrumbs themselves.

## Problem

A native voice call (iOS app, CarPlay) runs directly between the phone and Gemini Live. The server
mints the ephemeral token and builds the system instruction, then sees only the tool calls the
client relays and the transcript it saves afterwards. When a call goes wrong, for example Gemini
giving the previous day's date, nothing records what instruction that call was given, and the
phone's telemetry can only be matched to the saved transcript by guessing from timestamps.

## Approach

**One id per call, issued by the server.** `POST /api/gemini/ephemeral-token` generates a
`voice_session_id`, writes a `voice_sessions` row for it once the token is minted, and returns the
id. The row holds what the server handed out: user, profile, model, the full `GeminiLiveConfig`
(generation, VAD, transcription settings), the declared tool names, the exact `Session started at`
value and the profile's timezone, a SHA-256 of the system instruction, and the instruction text.

**The client carries the id everywhere the call leaves a trace.**

- Every `Voice.connection` breadcrumb carries `voice_session_id` once the token has arrived, and
  `CarPlay.voice.sessionEnded` carries it too. Breadcrumbs are also written to the backend log as
  `frontend.telemetry` lines, so they outlast the in-memory ring buffer.
- Every relayed tool call sends it to `POST /api/tools/execute/{name}`. The first one links the
  call's conversation onto the row, so a call whose transcript was never saved is still findable,
  and each one logs a `voice_session tool_call` line.
- The transcript save (`POST /api/v1/chat/voice-sessions`) sends it with an `outcome`: Gemini's own
  session id from `setupComplete`, the model version if Gemini reports one, why the call ended, and
  the `goAway` warning's `timeLeft`. Assistant lines the user talked over are flagged `interrupted`;
  their text is what had been transcribed at that moment. The server records the outcome and the
  interrupted lines on the row and links the conversation.

So one row answers "what was this call given, and how did it go", and its `id` and `conversation_id`
find the telemetry, tool-call log lines and transcript.

**Retention.** The instruction text embeds the household context, so a daily `voice_session_cleanup`
task clears it after 7 days; the hash and settings stay. Rows are deleted after 90 days.

## Deliberate simplifications

- **The transcript stays `interface_type = "web"`.** A text follow-up continues the voice
  conversation through the web chat path, history reads filter on interface type, and the voice tool
  route requires an existing voice conversation to be `web`. Changing the interface would split the
  conversation. The `voice_sessions` row with that `conversation_id` is what marks it as a voice
  call.
- **No model version from Gemini today.** The pinned `google-genai` SDK's `LiveServerSetupComplete`
  carries `session_id` but no model version, so the record keeps the configured model name (which
  may be an alias) and Gemini's session id. The client reads a `modelVersion` from `setupComplete`
  if Gemini starts sending one.
- **Telemetry stays where it is.** Spoken words never go to telemetry; partial transcripts of
  interrupted turns are only in the saved transcript and the row. Persisting voice breadcrumbs to
  the database, and an engineer tool to read a call back, are separate work.
- **A call that never saves a transcript** has its setup record and, if it made a tool call, its
  conversation link, but no outcome. Its breadcrumbs (which include the end reason and `goAway`) are
  the record of how it ended.
- **The web voice client** does not send the id yet; the fields are optional on every endpoint.
