<!-- Mirrored from https://ai.google.dev/gemini-api/docs/models.md.txt on 2026-12-19.
     Fetch that URL directly if this looks out of date. -->

> ## AI Agent Context
> - Full documentation index: https://aistudio.google.com/llms.txt
> - Gemini Docs MCP server (consistent live info): https://gemini-api-docs-mcp.dev
> - Coding agent skills & setup guide: https://aistudio.google.com/docs/coding-agents.md
> - Step-by-step agent setup instructions: https://aistudio.google.com/docs/agent-setup-prompt.md

# Models

Not sure where to start? Read [Choosing a model](/docs/choosing-a-model) to
compare reasoning depth, speed, and cost across Gemini models, or see
[Latest Gemini models](/docs/latest-model).

## Gemini 4 {#gemini-4}

Gemini Carbon — Our strongest reasoning model for complex software engineering, multimodal knowledge work, science, and cybersecurity defense.

*   *Model code* `gemini-4-carbon`
*   *Context* **1M tokens**
*   *Max output* **64K / 1M tokens**
*   *Modalities* **Text, Image, Audio, Video, Documents (PDF, Office, OpenDocument)**

[Try in AI Studio](https://aistudio.google.com/prompts/new_chat?model=gemini-4-carbon) [/docs/models/gemini-4-carbon](/docs/models/gemini-4-carbon)

Gemini Neon — Frontier-level intelligence with fast task completion across complex software engineering, knowledge work, and science workflows.

*   *Model code* `gemini-4-neon`
*   *Context* **1M tokens**
*   *Max output* **64K / 1M tokens**
*   *Modalities* **Text, Image, Audio, Video, Documents (PDF, Office, OpenDocument)**

[Try in AI Studio](https://aistudio.google.com/prompts/new_chat?model=gemini-4-neon) [/docs/models/gemini-4-neon](/docs/models/gemini-4-neon)

Gemini Helium — Best-in-class intelligence with speed and efficiency for high-volume workloads, parallel subagents, and complex everyday tasks.

*   *Model code* `gemini-helium`
*   *Context* **1M tokens**
*   *Max output* **64K / 1M tokens**
*   *Modalities* **Text, Image, Audio, Video, Documents (PDF, Office, OpenDocument)**

[Try in AI Studio](https://aistudio.google.com/prompts/new_chat?model=gemini-helium) [/docs/models/gemini-helium](/docs/models/gemini-helium)

Gemini Live 1 — Real-time conversational audio and video across 70+ languages and 2,000+ expressive voices, with thinking and WebRTC support.

*   *Model code* `gemini-live-1`
*   *API* **Live Interactions (WebRTC/WS) & BidiGenerateContent**
*   *Context* **128K tokens**
*   *Max output* **64K tokens**
*   *Modalities* **Audio, Video, Image, Text**

[Try in AI Studio](https://aistudio.google.com/live?model=gemini-live-1) [/docs/models/gemini-live-1](/docs/models/gemini-live-1)

Gemini Live Duplex 1 — Full-duplex audio-visual peer on v1beta that listens, sees 1 FPS video, and speaks at once with backchannels and barge-in.

*   *Model code* `gemini-live-duplex-1`
*   *Release* **v1beta (Free & Paid tiers)**
*   *API* **Live Interactions (WebRTC & WebSocket) only**
*   *Modalities* **Streaming Audio & 1 FPS Video**

[Try in AI Studio](https://aistudio.google.com/live?model=gemini-live-duplex-1) [/docs/models/gemini-live-duplex-1](/docs/models/gemini-live-duplex-1)

Gemini 4 Live Translate — Real-time speech-to-speech translation across 70+ languages in under two seconds, with voice replication or 2,000+ voices.

*   *Model code* `gemini-4-live-translate`
*   *API* **Live API (WebSocket) only**
*   *Context* **16K tokens**
*   *Max output* **32K tokens**
*   *Modalities* **Audio input (speech); Audio & Text (transcript) output**

[Try in AI Studio](https://aistudio.google.com/live?model=gemini-4-live-translate) [/docs/models/gemini-4-live-translate](/docs/models/gemini-4-live-translate)

## All Gemini 4 models {#all-gemini-4-models}

> **Caution:**
> 
> `gemini-4-argon` is [deprecated](/docs/deprecations#gemini-4-models) and is no
> longer available to select in Google AI Studio. Effective December 15, 2026, API
> requests to `gemini-4-argon` from existing projects automatically route to
> [`gemini-4-carbon`](/docs/models/gemini-4-carbon) at
> [Gemini Carbon rates](/docs/pricing#gemini-4-carbon). New projects cannot
> call `gemini-4-argon`. Update your model string to `gemini-4-carbon`, or
> use [`gemini-4-neon`](/docs/models/gemini-4-neon) for faster responses. Review
> the
> [Gemini Carbon migration guide](/docs/whats-new-gemini-4-carbon#migrate-from-gemini-4-argon)
> or the
> [Gemini Neon migration guide](/docs/whats-new-gemini-4-neon#migrate-from-gemini-4).

<table>
<thead>
<tr>
<th>

Model

</th>
<th>

Endpoint

</th>
</tr>
</thead>
<tbody>
<tr>
<th>

[Gemini Carbon](/docs/models/gemini-4-carbon)

</th>
<th>

`gemini-4-carbon`

</th>
</tr>
<tr>
<td>

[Gemini Neon](/docs/models/gemini-4-neon)

</td>
<td>

`gemini-4-neon`

</td>
</tr>
<tr>
<td>

[Gemini Helium](/docs/models/gemini-helium)

</td>
<td>

`gemini-helium`

</td>
</tr>
<tr>
<td>

[Gemini Hydrogen](/docs/models/gemini-4-hydrogen)

</td>
<td>

`gemini-4-hydrogen`

</td>
</tr>
<tr>
<td>

[Gemini Live 1](/docs/models/gemini-live-1) (Live Interactions API and `BidiGenerateContent`)

</td>
<td>

`gemini-live-1`

</td>
</tr>
<tr>
<td>

[Gemini Live Duplex 1](/docs/models/gemini-live-duplex-1) (Live Interactions API, `v1beta`)

</td>
<td>

`gemini-live-duplex-1`

</td>
</tr>
<tr>
<td>

[Gemini 4 Live](/docs/models/gemini-4-live) (Live API / WebSocket only)

</td>
<td>

`gemini-4-live`

</td>
</tr>
<tr>
<td>

[Gemini 4 Live Translate](/docs/models/gemini-4-live-translate) (Live API / WebSocket only; audio input)

</td>
<td>

`gemini-4-live-translate`

</td>
</tr>
</tbody>
</table>

## Gemini 3 {#gemini-3}

[Gemini 3.8 Flash](/docs/models/gemini-3.8-flash) — Stable — Our previous-generation Flash model for software engineering, autonomous agents, and complex enterprise workflows.

[Gemini 3.8 Live](/docs/models/gemini-3.8-live) — Stable — Previous-generation Live API model for low-latency voice agent experiences.

[Gemini 3.8 Live Extended Thinking](/docs/models/gemini-3.8-live-extended-thinking) — Stable — Previous-generation Live API model with background reasoning for voice interactions.

[Gemini 3.8 Flash TTS](/docs/models/gemini-3.8-flash-tts) — New — Flagship creative text-to-speech model for studio-grade voice fidelity, expressive acting, Voice design, and Voice replication.

[Gemini 3.8 Flash-Lite TTS](/docs/models/gemini-3.8-flash-lite-tts) — New — Fast, cost-efficient text-to-speech model for high-volume production, real-time voice agent cascades, and Voice replication.

[Gemini 3.6 Flash](/docs/models/gemini-3.6-flash) — Stable — Our previous-generation Flash model, balancing speed and multimodal capabilities across general agentic and everyday tasks.

[Gemini 3.5 Flash-Lite](/docs/models/gemini-3.5-flash-lite) — Stable — Our fastest, most cost-effective 3.5 model for high-throughput execution.

[Gemini 3.1 Flash-Lite](/docs/models/gemini-3.1-flash-lite) — Stable — Frontier-class performance rivaling larger models at a fraction of the cost.

[Nano Banana 3](/docs/models/gemini-nano-banana-3) — New — Image generation and editing model with native alpha transparency, layer decomposition, and object segmentation across 1K, 2K, 4K, and 8K resolutions.

[Nano Banana 2.1](/docs/models/gemini-nano-banana-2.1) — Stable — High-efficiency image generation and editing model with improved visual quality, typography, and multi-turn consistency.

[Nano Banana 2](/docs/models/gemini-3.1-flash-image) — Stable — Powerful, high-efficiency image generation and editing, optimized for speed and high-volume use cases.

[Nano Banana 2 Lite](/docs/models/gemini-3.1-flash-lite-image) — Stable — Ultra-low latency and cost-effective image generation and editing, designed for high-volume interactive use cases.

[Nano Banana Pro](/docs/models/gemini-3-pro-image) — Stable — State-of-the-art image generation and editing models for highly contextual native image creation.

[Gemini Transcribe 1](/docs/models/gemini-transcribe-1) — New — Speech-to-text model for pre-recorded audio up to 8 hours with word-level timestamps, speaker diarization, 1,000-term custom vocabulary, and Smart transcription.

[Gemini Transcribe Live 1](/docs/models/gemini-transcribe-live-1) — New — Low-latency real-time streaming speech-to-text model on the Live API with 8 kHz telephony support, custom vocabulary, and Smart transcription.

[Gemini 3.5 Transcribe](/docs/models/gemini-3.5-transcribe) — Stable — Previous-generation speech-to-text model. We recommend updating to Gemini Transcribe 1 or Gemini Transcribe Live 1.

[Gemini Omni Flash](/docs/models/gemini-omni-flash) — New — Generate and edit up to 15 seconds of video with native audio, keyframe interpolation, video extension, and character consistency.

[Genie 4](/docs/models/genie-4) — New — Stream real-time, steerable 24 fps interactive worlds with synchronized 48 kHz stereo audio over WebRTC and WebSockets.

[Lyria 4](/docs/models/lyria-4) — New — Generate 48 kHz stereo songs up to 5 minutes from text or instrumental audio references, and iteratively edit tracks and single stems.

[Gemini 3 Flash](/docs/models/gemini-3-flash-preview) — Preview — Frontier-class performance rivaling larger models at a fraction of the cost.

[Gemini 3.5 Live Translate](/docs/models/gemini-3.5-live-translate-preview) — Preview — Previous-generation real-time speech-to-speech translation model. We recommend updating to Gemini 4 Live Translate.

[Gemini 3.1 Flash Live](/docs/models/gemini-3.1-flash-live-preview) — Preview — Legacy Live API preview model. We recommend updating to Gemini Live 1.

[Gemini 3.1 Flash TTS](/docs/models/gemini-3.1-flash-tts-preview) — Preview — Legacy TTS preview model. We recommend updating to Gemini 3.8 Flash TTS or Gemini 3.8 Flash-Lite TTS.

## All Gemini 3 models {#all-gemini-3-models}

<table>
<thead>
<tr>
<th>

Model

</th>
<th>

Endpoint

</th>
</tr>
</thead>
<tbody>
<tr>
<th>

[Gemini 3.8 Flash](/docs/models/gemini-3.8-flash)

</th>
<th>

`gemini-3.8-flash`

</th>
</tr>
<tr>
<td>

[Gemini 3.8 Live](/docs/models/gemini-3.8-live)

</td>
<td>

`gemini-3.8-live`

</td>
</tr>
<tr>
<td>

[Gemini 3.8 Live Extended Thinking](/docs/models/gemini-3.8-live-extended-thinking)

</td>
<td>

`gemini-3.8-live-extended-thinking`

</td>
</tr>
<tr>
<td>

[Gemini 3.8 Flash TTS](/docs/models/gemini-3.8-flash-tts)

</td>
<td>

`gemini-3.8-flash-tts`

</td>
</tr>
<tr>
<td>

[Gemini 3.8 Flash-Lite TTS](/docs/models/gemini-3.8-flash-lite-tts)

</td>
<td>

`gemini-3.8-flash-lite-tts`

</td>
</tr>
<tr>
<td>

[Gemini 3.6 Flash](/docs/models/gemini-3.6-flash)

</td>
<td>

`gemini-3.6-flash`

</td>
</tr>
<tr>
<td>

[Gemini 3.5 Flash-Lite](/docs/models/gemini-3.5-flash-lite)

</td>
<td>

`gemini-3.5-flash-lite`

</td>
</tr>
<tr>
<td>

[Gemini 3.1 Flash-Lite](/docs/models/gemini-3.1-flash-lite)

</td>
<td>

`gemini-3.1-flash-lite`

</td>
</tr>
<tr>
<td>

[Nano Banana 3](/docs/models/gemini-nano-banana-3)

</td>
<td>

`gemini-nano-banana-3`

</td>
</tr>
<tr>
<td>

[Nano Banana 2.1](/docs/models/gemini-nano-banana-2.1)

</td>
<td>

`gemini-nano-banana-2.1`

</td>
</tr>
<tr>
<td>

[Nano Banana 2](/docs/models/gemini-3.1-flash-image)

</td>
<td>

`gemini-3.1-flash-image`

</td>
</tr>
<tr>
<td>

[Nano Banana 2 Lite](/docs/models/gemini-3.1-flash-lite-image)

</td>
<td>

`gemini-3.1-flash-lite-image`

</td>
</tr>
<tr>
<td>

[Nano Banana Pro](/docs/models/gemini-3-pro-image)

</td>
<td>

`gemini-3-pro-image`

</td>
</tr>
<tr>
<td>

[Gemini 3.5 Transcribe](/docs/models/gemini-3.5-transcribe)

</td>
<td>

`gemini-3.5-transcribe`   
`gemini-3.5-transcribe-live`

</td>
</tr>
<tr>
<td>

[Gemini Omni Flash](/docs/models/gemini-omni-flash)

</td>
<td>

`gemini-omni-1.2-flash`

</td>
</tr>
<tr>
<td>

[Gemini 3.1 Pro](/docs/models/gemini-3.1-pro-preview)

</td>
<td>

`gemini-3.1-pro-preview`

</td>
</tr>
<tr>
<td>

[Gemini 3 Flash](/docs/models/gemini-3-flash-preview)

</td>
<td>

`gemini-3-flash-preview`

</td>
</tr>
<tr>
<td>

[Gemini 3.5 Live Translate](/docs/models/gemini-3.5-live-translate-preview)

</td>
<td>

`gemini-3.5-live-translate-preview`

</td>
</tr>
<tr>
<td>

[Gemini 3.1 Flash Live](/docs/models/gemini-3.1-flash-live-preview)

</td>
<td>

`gemini-3.1-flash-live-preview`

</td>
</tr>
<tr>
<td>

[Gemini 3.1 Flash TTS](/docs/models/gemini-3.1-flash-tts-preview)

</td>
<td>

`gemini-3.1-flash-tts-preview`

</td>
</tr>
</tbody>
</table>

## Gemini 2.5 Flash {#gemini-25-flash}

> **Caution:**
> 
>  `gemini-2.5-flash` is
> [deprecated](/docs/deprecations#gemini-2.5-flash-models) and no longer available
> to select in Google AI Studio. API requests to `gemini-2.5-flash` automatically
> route to its replacement,
> [`gemini-3.5-flash-lite`](/docs/models/gemini-3.5-flash-lite). Update your model
> string to `gemini-3.5-flash-lite` and review the
> [Gemini 3.5 Flash-Lite migration guide](/docs/whats-new-gemini-3.6#migrate-to-gemini-3-5-flash-lite).

<table>
<thead>
<tr>
<th>

Model

</th>
<th>

Description

</th>
<th>

Endpoint

</th>
</tr>
</thead>
<tbody>
<tr>
<th>

[Nano Banana](/docs/models/gemini-2.5-flash-image)

</th>
<th>

State-of-the-art native image generation and editing designed for fast,
creative workflows.

</th>
<th>

`gemini-2.5-flash-image`

</th>
</tr>
<tr>
<td>

[Gemini 2.5 Flash Live](/docs/models/gemini-2.5-flash-native-audio-preview-12-2025)

</td>
<td>

Optimized for real-time conversational agents with sub-second native audio
streaming.

</td>
<td>

`gemini-2.5-flash-native-audio-preview-12-2025`

</td>
</tr>
<tr>
<td>

[Gemini 2.5 Flash TTS](/docs/models/gemini-2.5-flash-preview-tts)

</td>
<td>

Controllable text-to-speech audio generation with fine control over style
and pacing.

</td>
<td>

`gemini-2.5-flash-preview-tts`

</td>
</tr>
</tbody>
</table>

## Gemini 2.5 Flash-Lite {#gemini-25-flash-lite}

> **Note:**
> 
>  To ensure reliable performance for everyone, we are
> limiting access to the 2.5 models to users who have actively used them in the
> past. `gemini-2.5-flash-lite` is not deprecated and will continue to be served
> until further notice through the API. For any new projects, use our latest
> models: Gemini Helium or 3.5 Flash-Lite. This helps us maintain sufficient
> capacity for both ongoing legacy workflows and new applications.

<table>
<thead>
<tr>
<th>

Model

</th>
<th>

Description

</th>
<th>

Endpoint

</th>
</tr>
</thead>
<tbody>
<tr>
<th>

[Gemini 2.5 Flash-Lite](/docs/models/gemini-2.5-flash-lite)

</th>
<th>

The fastest and most budget-friendly multimodal model in the 2.5 family.

</th>
<th>

`gemini-2.5-flash-lite`

</th>
</tr>
</tbody>
</table>

## Gemini 2.5 Pro {#gemini-25-pro}

> **Caution:**
> 
>  `gemini-2.5-pro` is
> [deprecated](/docs/deprecations#gemini-2.5-pro-models) and no longer available
> to select in Google AI Studio. API requests to `gemini-2.5-pro` automatically
> route to its replacement, [`gemini-3.8-flash`](/docs/models/gemini-3.8-flash).
> Update your model string to `gemini-3.8-flash` and review the
> [Gemini 3.8 Flash migration guide](/docs/whats-new-gemini-3.8#migrate-to-gemini-3-8-flash).

<table>
<thead>
<tr>
<th>

Model

</th>
<th>

Description

</th>
<th>

Endpoint

</th>
</tr>
</thead>
<tbody>
<tr>
<th>

[Gemini 2.5 Pro TTS](/docs/models/gemini-2.5-pro-preview-tts)

</th>
<th>

High-fidelity speech synthesis optimized for quality in structured workflows
like podcasts and audiobooks.

</th>
<th>

`gemini-2.5-pro-preview-tts`

</th>
</tr>
</tbody>
</table>

## Audio models {#audio-models}

*This section contains all audio models, including ones that may already be
listed in other sections*

<table>
<thead>
<tr>
<th>

Model

</th>
<th>

Description

</th>
<th>

Endpoint

</th>
</tr>
</thead>
<tbody>
<tr>
<th>

[Gemini Live 1](/docs/models/gemini-live-1)

</th>
<th>

Production real-time conversational audio and video model across 70+
languages and over 2,000 expressive voices with configurable thinking
levels. Supports the **Live Interactions API (WebRTC and WebSocket)** and
**`BidiGenerateContent` (WebSocket)**.

</th>
<th>

`gemini-live-1`

</th>
</tr>
<tr>
<td>

[Gemini Live Duplex 1](/docs/models/gemini-live-duplex-1)

</td>
<td>

Full-duplex audio-visual peer model released on `v1beta`, supporting overlapping speech,
backchannels, smooth barge-in, and continuous 1 FPS live vision (optimized
for English with preset voices; performance, consistency, and voice quality
in other languages may vary; not for always-on apps).
**Live Interactions API (WebRTC and WebSocket) only**.

</td>
<td>

`gemini-live-duplex-1`

</td>
</tr>
<tr>
<td>

[Gemini 4 Live](/docs/models/gemini-4-live)

</td>
<td>

Unified real-time multimodal audio model with fast default responses,
configurable thinking levels, over 2,000 expressive voices, and Proactive
Video. **Live API (WebSocket) only** (`BidiGenerateContent`;
does not support `generateContent` or the Interactions API).

</td>
<td>

`gemini-4-live`

</td>
</tr>
<tr>
<td>

[Gemini 4 Live Translate](/docs/models/gemini-4-live-translate)

</td>
<td>

Real-time speech-to-speech translation across 70+ languages, starting in
under two seconds with instant voice replication or over 2,000 preset
voices. **Live API (WebSocket) only** (`BidiGenerateContent`) with
**audio-only input**; does not support `generateContent` or the Interactions
API.

</td>
<td>

`gemini-4-live-translate`

</td>
</tr>
<tr>
<td>

[Gemini Transcribe 1](/docs/models/gemini-transcribe-1)

</td>
<td>

Speech-to-text model for pre-recorded audio up to 8 hours with word-level
timestamps, 8-speaker diarization, 1,000-term custom vocabulary, and Smart
transcription across up to 93 languages.

</td>
<td>

`gemini-transcribe-1`

</td>
</tr>
<tr>
<td>

[Gemini Transcribe Live 1](/docs/models/gemini-transcribe-live-1)

</td>
<td>

Low-latency streaming speech-to-text model on the Live API supporting 8 kHz
and 16 kHz PCM audio, 1,000-term custom vocabulary, and Smart transcription
across 88 languages.

</td>
<td>

`gemini-transcribe-live-1`

</td>
</tr>
<tr>
<td>

[Gemini 3.8 Live](/docs/models/gemini-3.8-live)

</td>
<td>

Previous-generation Live API model for low-latency voice agent experiences.
We recommend updating to Gemini Live 1.

</td>
<td>

`gemini-3.8-live`

</td>
</tr>
<tr>
<td>

[Gemini 3.8 Live Extended Thinking](/docs/models/gemini-3.8-live-extended-thinking)

</td>
<td>

Previous-generation Live API model with background reasoning for voice
interactions. We recommend updating to Gemini Live 1.

</td>
<td>

`gemini-3.8-live-extended-thinking`

</td>
</tr>
<tr>
<td>

[Gemini 3.8 Flash TTS](/docs/models/gemini-3.8-flash-tts)

</td>
<td>

Flagship creative text-to-speech model for studio-grade voice fidelity,
expressive acting, and regional dialects across 130 languages.

</td>
<td>

`gemini-3.8-flash-tts`

</td>
</tr>
<tr>
<td>

[Gemini 3.8 Flash-Lite TTS](/docs/models/gemini-3.8-flash-lite-tts)

</td>
<td>

Fast, cost-efficient text-to-speech model built for high-throughput
production workloads across 101 languages.

</td>
<td>

`gemini-3.8-flash-lite-tts`

</td>
</tr>
<tr>
<td>

[Gemini 3.1 Flash Live](/docs/models/gemini-3.1-flash-live-preview)

</td>
<td>

Legacy audio-to-audio preview model. We recommend updating to Gemini Live 1.

</td>
<td>

`gemini-3.1-flash-live-preview`

</td>
</tr>
<tr>
<td>

[Gemini 3.1 Flash TTS](/docs/models/gemini-3.1-flash-tts-preview)

</td>
<td>

Legacy text-to-speech preview model. We recommend updating to Gemini 3.8
Flash TTS or Gemini 3.8 Flash-Lite TTS.

</td>
<td>

`gemini-3.1-flash-tts-preview`

</td>
</tr>
<tr>
<td>

[Gemini 2.5 Flash Live](/docs/models/gemini-2.5-flash-native-audio-preview-12-2025)

</td>
<td>

Legacy Live API preview model for bidirectional voice and video agents
(scheduled shutdown March 31, 2027). We recommend updating to Gemini Live 1.

</td>
<td>

`gemini-2.5-flash-native-audio-preview-12-2025`

</td>
</tr>
<tr>
<td>

[Gemini 2.5 Flash TTS](/docs/models/gemini-2.5-flash-preview-tts)

</td>
<td>

Fast and controllable text-to-speech for low-latency, cost-efficient
applications and real-time assistants.

</td>
<td>

`gemini-2.5-flash-preview-tts`

</td>
</tr>
<tr>
<td>

[Gemini 2.5 Pro TTS](/docs/models/gemini-2.5-pro-preview-tts)

</td>
<td>

High-fidelity speech synthesis optimized for quality in structured workflows
like podcasts and audiobooks.

</td>
<td>

`gemini-2.5-pro-preview-tts`

</td>
</tr>
</tbody>
</table>

## Generative media models {#generative-media-models}

*This section contains all generative media models, including ones that may
already be listed in other sections*

<table>
<thead>
<tr>
<th>

Model

</th>
<th>

Description

</th>
<th>

Endpoint

</th>
</tr>
</thead>
<tbody>
<tr>
<th>

[Nano Banana 3](/docs/models/gemini-nano-banana-3)

</th>
<th>

Image generation and editing model with native alpha transparency, layer
decomposition, and object segmentation across 1K, 2K, 4K, and 8K
resolutions.

</th>
<th>

`gemini-nano-banana-3`

</th>
</tr>
<tr>
<td>

[Nano Banana 2.1](/docs/models/gemini-nano-banana-2.1)

</td>
<td>

High-efficiency image generation and editing model with improved visual
quality, typography, and multi-turn consistency.

</td>
<td>

`gemini-nano-banana-2.1`

</td>
</tr>
<tr>
<td>

[Nano Banana 2](/docs/models/gemini-3.1-flash-image)

</td>
<td>

High-efficiency production-scale visual creation, combining the intelligence
of the Gemini 3 series with lightning-fast generation speeds.

</td>
<td>

`gemini-3.1-flash-image`

</td>
</tr>
<tr>
<td>

[Nano Banana 2 Lite](/docs/models/gemini-3.1-flash-lite-image)

</td>
<td>

Our fastest and cheapest Gemini image model, engineered for velocity and
scale where speed and cost are the primary operational constraints. Not
optimized for multiple reference inputs or multi-turn sequential editing.

</td>
<td>

`gemini-3.1-flash-lite-image`

</td>
</tr>
<tr>
<td>

[Nano Banana Pro](/docs/models/gemini-3-pro-image)

</td>
<td>

A professional design engine with a reasoning core for studio-quality 4K
visuals, complex layouts, and precise text rendering.

</td>
<td>

`gemini-3-pro-image`

</td>
</tr>
<tr>
<td>

[Genie 4](/docs/models/genie-4)

</td>
<td>

Real-time interactive world generation streaming 24 fps 16:9 video with
synchronized 48 kHz stereo audio over WebRTC and WebSockets.

</td>
<td>

`genie-4`

</td>
</tr>
<tr>
<td>

[Gemini Omni Flash](/docs/models/gemini-omni-flash)

</td>
<td>

Fast video generation and editing up to 15 seconds with native audio,
keyframe interpolation, and video extension.

</td>
<td>

`gemini-omni-1.2-flash`

</td>
</tr>
<tr>
<td>

[Nano Banana](/docs/models/gemini-2.5-flash-image)

</td>
<td>

State-of-the-art native image generation and editing designed for fast,
creative workflows.

</td>
<td>

`gemini-2.5-flash-image`

</td>
</tr>
<tr>
<td>

Imagen 4 (Shut down)

</td>
<td>

Text-to-image model featuring fast and ultra-fast generation (shut down).

</td>
<td>

`imagen-4.0-generate`

</td>
</tr>
</tbody>
</table>

## Music generation models {#music-models}

*This section contains all music generation models, including ones that may
already be listed in other sections*

<table>
<thead>
<tr>
<th>

Model

</th>
<th>

Description

</th>
<th>

Endpoint

</th>
</tr>
</thead>
<tbody>
<tr>
<th>

[Lyria 4](/docs/models/lyria-4)

</th>
<th>

Generate 48 kHz stereo songs (roughly 45 seconds to 5 minutes) from text or
purely instrumental audio references, and iteratively edit songs and single
stems.

</th>
<th>

`lyria-4`

</th>
</tr>
<tr>
<td>

[Lyria 3.5](/docs/models/lyria-3.5)

</td>
<td>

Previous-generation music generation model supporting full-length songs from
text or image inputs.

</td>
<td>

`lyria-3.5`

</td>
</tr>
<tr>
<td>

[Lyria 3 Clip](/docs/models/lyria-3-clip-preview)

</td>
<td>

Optimized for generating short musical clips, loops, and previews up to 30
seconds.

</td>
<td>

`lyria-3-clip-preview`

</td>
</tr>
<tr>
<td>

[Lyria 3 Pro](/docs/models/lyria-3-pro-preview)

</td>
<td>

Previous generation music generation model for full-length songs.

</td>
<td>

`lyria-3-pro-preview`

</td>
</tr>
</tbody>
</table>

## Tool and agent models {#tool-and-agent-models}

<table>
<thead>
<tr>
<th>

Model

</th>
<th>

Description

</th>
<th>

Endpoint

</th>
</tr>
</thead>
<tbody>
<tr>
<th>

[Gemini Deep Research](/docs/models/deep-research-preview-04-2026)

</th>
<th>

An agentic model that autonomously plans and executes multi-step research
across hundreds of sources to produce cited, interactive reports.

</th>
<th>

`deep-research-preview-04-2026`

</th>
</tr>
<tr>
<td>

[Gemini Deep Research Max](/docs/models/deep-research-max-preview-04-2026)

</td>
<td>

Maximum comprehensiveness for automated context gathering and synthesis
across hundreds of sources.

</td>
<td>

`deep-research-max-preview-04-2026`

</td>
</tr>
<tr>
<td>

[Antigravity Agent](/docs/models/antigravity-preview-09-2026)

</td>
<td>

A general-purpose managed agent that autonomously plans, reasons, runs code,
manages files, and browses the web inside a secure, isolated Linux sandbox.

</td>
<td>

`antigravity-preview-09-2026`

</td>
</tr>
</tbody>
</table>

## Specialized task models {#specialized-task-models}

<table>
<thead>
<tr>
<th>

Model

</th>
<th>

Description

</th>
<th>

Endpoint

</th>
</tr>
</thead>
<tbody>
<tr>
<th>

[Gemini Decision 2](/docs/models/gemini-decision-2)

</th>
<th>

Latest multimodal decision model for calibrated yes/no, choice, and score
decisions with zero output tokens using the
[Decisions API](/docs/decisions-api).

</th>
<th>

`gemini-decision-2`

</th>
</tr>
<tr>
<td>

[Gemini Decision 1](/docs/models/gemini-decision-1)

</td>
<td>

Fast, calibrated multimodal yes/no, choice, and score decisions with zero
output tokens using the [Decisions API](/docs/decisions-api).

</td>
<td>

`gemini-decision-1`

</td>
</tr>
<tr>
<td>

[Gemini Embedding 2](/docs/models/gemini-embedding-2)

</td>
<td>

Our first multimodal embedding model, mapping text, images, video, audio,
and PDFs into a unified embedding space for advanced semantic search and RAG
systems.

</td>
<td>

`gemini-embedding-2`

</td>
</tr>
<tr>
<td>

[Gemini Embedding](/docs/models/gemini-embedding-001)

</td>
<td>

High-dimensional vector representations for advanced semantic search, text
classification, and RAG systems.

</td>
<td>

`gemini-embedding-001`

</td>
</tr>
<tr>
<td>

[Gemini Robotics ER 2](/docs/robotics-overview)

</td>
<td>

Embodied reasoning model delivering advanced video understanding, spatial
reasoning, multi-step tool orchestration, and multi-robot collaboration for
robotics tasks.

</td>
<td>

`gemini-robotics-er-2-preview`

</td>
</tr>
</tbody>
</table>

## Previous models {#previous-models}

> **Warning:**
> 
>  These models are [deprecated](/docs/deprecations)
> and have been shut down. Migrate to supported models or see the
> [deprecations page](/docs/deprecations) for recommended replacements.

<table>
<thead>
<tr>
<th>

Model

</th>
<th>

Description

</th>
<th>

Endpoint

</th>
</tr>
</thead>
<tbody>
<tr>
<th>

[Lyria RealTime](/docs/models/lyria-realtime-exp) (Shut down)

</th>
<th>

Experimental real-time streaming music generation model (shut down on
December 15, 2026, with no automatic rerouting).

</th>
<th>

`lyria-realtime-exp`

</th>
</tr>
<tr>
<td>

[Gemini Robotics ER 1.6](/docs/models/gemini-robotics-er-1.6-preview) (Shut down)

</td>
<td>

Advanced embodied reasoning model that understands physical spaces and plans
multi-step tasks for robotic agents with new capabilities like instrument
reading, improved spatial and physical reasoning.

</td>
<td>

`gemini-robotics-er-1.6-preview`

</td>
</tr>
<tr>
<td>

[Computer Use](/docs/models/gemini-2.5-computer-use-preview-10-2025) (Shut down)

</td>
<td>

A specialized model that can "see" a digital screen and perform UI actions
like clicking, typing, and navigating to automate complex browser tasks.

</td>
<td>

`gemini-2.5-computer-use-preview-10-2025`

</td>
</tr>
<tr>
<td>

[Gemini 2.0 Flash](/docs/models/gemini-2.0-flash) (Shut down)

</td>
<td>

Our second generation workhorse model, with next-gen features and improved
capabilities, including superior speed, native tool use, and a 1M token
context window.

</td>
<td>

`gemini-2.0-flash`

</td>
</tr>
<tr>
<td>

[Gemini 2.0 Flash-Lite](/docs/models/gemini-2.0-flash-lite) (Shut down)

</td>
<td>

Our fastest second generation model, optimized for cost efficiency and low
latency.

</td>
<td>

`gemini-2.0-flash-lite`

</td>
</tr>
<tr>
<td>

[Gemini 3.1 Flash-Lite Preview](/docs/models/gemini-3.1-flash-lite-preview)
(Shut down)

</td>
<td>

Our most cost-efficient multimodal model, offering the fastest performance
for high-frequency, lightweight tasks.

</td>
<td>

`gemini-3.1-flash-lite-preview`

</td>
</tr>
<tr>
<td>

[Gemini 3 Pro Preview](/docs/models/gemini-3-pro-preview) (Shut down)

</td>
<td>

Our state-of-the-art reasoning model, with advanced multimodal
understanding.

</td>
<td>

`gemini-3-pro-preview`

</td>
</tr>
</tbody>
</table>

## Model version name patterns {#model-versions}

Gemini models are available in either *stable*, *preview*, *latest*, or
*experimental* versions.

> Note: The following list refers to the model string
> naming convention as of September, 2025. Models released prior to that may have
> different naming conventions. Refer to the exact model string if you are using
> an older model.

### Stable {#stable .hide-from-toc}

Points to a specific stable model. Stable models usually don't change. Most
production apps should use a specific stable model.

For example: `gemini-3.6-flash`.

### Preview {#preview .hide-from-toc}

Points to a preview model which may be used for production. Preview models will
typically have billing enabled, might come with more restrictive rate limits and
will be deprecated with at least 2 weeks notice.

For example: `gemini-2.5-flash-preview-09-2025`.

### Latest {#latest .hide-from-toc}

Points to the latest release for a specific model variation. This can be a
stable, preview or experimental release. This alias will get hot-swapped with
every new release of a specific model variation. A **2-week notice** will be
provided through email before the version behind latest is changed.

For example: `gemini-flash-latest`.

### Experimental {#experimental .hide-from-toc}

Points to an experimental model which will typically not be suitable for
production use and come with more restrictive rate limits. We release
experimental models to gather feedback and get our latest updates into the hands
of developers quickly.

Experimental models are not stable and availability of model endpoints is
subject to change.

## Model deprecations {#model-deprecations}

For information about model deprecations, visit the
[Gemini deprecations](/docs/deprecations) page.

