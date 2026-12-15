# AskUserQuestion Tool and Suggested Response Chips

## Status

Approved design (implementation in progress).

## Problem

Today the assistant has two ways to interact with the user when it wants input or offers next steps:

1. **Free-form prose** — the user has to read a paragraph and type out a choice, even on mobile or
   from a lock-screen notification.
2. **Tool confirmations** (`ConfirmationService`) — rigid Approve/Reject gates tied to a single
   pre-assembled tool invocation, with no way to gather structured preferences, disambiguate
   choices, or record explicit user authorization in prose/choices before acting.

We want two complementary interactive primitives across Web and iOS, including answering directly
from push notifications:

1. **`ask_user_question`** — a structured, turn-ending tool for asking 1–4 questions with selectable
   options (single-select or multi-select) plus optional free-text ("Other").
2. **`suggest_responses`** — a lightweight tool for attaching 1–4 one-tap follow-up reply chips to
   any normal assistant reply.

A critical secondary goal for `ask_user_question` is **security & auditability**: questions asked by
the assistant and answers chosen/typed by the authenticated user must always appear in
`ToolCallReviewer` transcripts, giving the assistant a clean way to get explicit human authorization
into the written record (comparable to Claude Code / Codex) rather than relying solely on rigid
`confirm` gates.

______________________________________________________________________

## Architecture

### 1. Tools

Both tools live in `src/family_assistant/tools/user_interaction.py`, are registered in
`src/family_assistant/tools/catalog.py`, and are granted globally via `global_tools_policy` in
`defaults.yaml` (and withheld from restricted profiles like `media_analyst` and `coder` via
`excluded_global_tools`, following the same pattern as `finish_thread`).

#### `ask_user_question`

Parameters:

- `questions`: list of 1–4 question objects, each with:
  - `id` (string, optional; defaults to `q1`, `q2`, ...): stable identifier for the question within
    this request.
  - `header` (string, max 24 chars): short chip/section header (e.g., `"Date"`, `"Approach"`).
  - `question` (string, required): clear question text shown to the user.
  - `options`: list of 2–4 option objects (`label`: required short string, max 80 chars;
    `description`: optional helper text).
  - `multi_select` (bool, default `false`): allow selecting multiple options.
  - `allow_other` (bool, default `true`): allow a free-text "Other" answer.
- `title` (string, optional): optional short card/notification title.

Execution & turn lifecycle:

- Validates inputs cleanly (returns a structured error `ToolResult` without ending the turn if
  malformed, so the model can self-correct).
- Persists a durable row in `user_questions` (`id: q_<hex>`, `status="pending"`) via its own short
  DB transaction (visible immediately to other clients/sync/notifications, following the
  `ConfirmationService` transaction rule).
- Returns a `ToolResult` recording the persisted `request_id` and structured payload.
- **Clean turn termination**: In `LLMStreamLoop`, once the tool batch containing a successful
  `ask_user_question` finishes (every tool in the batch has a persisted `ToolMessage` to preserve
  valid provider protocol), the loop emits a deterministic terminal `AssistantMessage` containing a
  plain-text rendering of the question(s) and ends the turn without spending another LLM call.
  - `has_terminal_reply_for_turn(turn_id)` is therefore `True` — turn resumption, Telegram delivery,
    thread state (`Waiting on you`), and conversation history replay all work with zero special-case
    hacks.
  - Rich clients (Web & iOS) render the interactive `AskUserQuestionCard` from the linked
    `user_question` record and suppress the redundant plain-text fallback on that terminal message
    while keeping any prose the assistant wrote before calling the tool visible.
  - Plain-text surfaces (Telegram) automatically display the formatted question and numbered
    options.
  - In a thread, `finish_thread` is not called when waiting on a question, so the thread naturally
    sits in **Waiting on you** until the user answers.

#### `suggest_responses`

Parameters:

- `suggestions`: list of 1–4 short strings (1–80 chars each), representing one-tap follow-up
  messages the user might want to send next.

Execution & turn lifecycle:

- Mirrors `attach_to_response`: validates and returns the sanitized suggestions list, which
  `LLMStreamLoop` queues onto the turn's terminal `AssistantMessage` (`suggested_responses` column
  in `message_history`) and emits as a `suggested_responses` SSE event.
- Non-blocking: the model calls `suggest_responses` alongside or right before its final text reply.
- If the assistant calls `suggest_responses` multiple times in a turn, the latest list wins.
- Tapping a chip in Web or iOS immediately sends that text as a normal user message in the
  conversation. Chips hide once the user sends any message or a new turn starts.

______________________________________________________________________

### 2. Durable Storage & Sync

#### `user_questions` table (`src/family_assistant/storage/user_questions.py`)

Synced table (carries `sync_cursor_column()`, registered in `SYNCED_TABLES` as kind
`"user_question"`):

| Column                   | Type                      | Notes                                                |
| ------------------------ | ------------------------- | ---------------------------------------------------- |
| `id`                     | `String(64)` PK           | `q_<hex>`                                            |
| `target_user_id`         | `String(255)` indexed     | Authenticated user who may answer                    |
| `status`                 | `String(32)` indexed      | `pending`, `answered`, `superseded`, `cancelled`     |
| `interface_type`         | `String(50)`              | Origin interface (`web`, `telegram`, …)              |
| `conversation_id`        | `String(255)` indexed     | Conversation where the question was asked            |
| `subconversation_id`     | `String(36)` nullable     | Subconversation if any                               |
| `turn_id`                | `String(36)` indexed      | Turn that asked the question                         |
| `tool_call_id`           | `String(255)` nullable    | LLM tool call ID                                     |
| `processing_profile_id`  | `String(255)` nullable    | Profile that asked (used for continuation turn)      |
| `title`                  | `String(255)` nullable    | Optional short title                                 |
| `questions_json`         | `JSON` / `JSONB`          | Normalized list of question specs                    |
| `answers_json`           | `JSON` / `JSONB` nullable | Normalized user answers once answered                |
| `answer_text`            | `Text` nullable           | Human-readable summary of the answer                 |
| `answer_turn_id`         | `String(36)` nullable     | Continuation turn ID started by answering            |
| `answered_at`            | `DateTime(tz)` nullable   |                                                      |
| `answered_by_user_id`    | `String(255)` nullable    |                                                      |
| `answered_via_interface` | `String(50)` nullable     | `web`, `ios`, `web_push`, `ios_notification`, `chat` |
| `created_at`             | `DateTime(tz)`            |                                                      |
| `updated_at`             | `DateTime(tz)`            |                                                      |
| `sync_cursor`            | `BigInteger` indexed      | Client sync cursor                                   |

#### `message_history` additions

- `suggested_responses`: nullable `JSON` / `JSONB` column storing `list[str]` on terminal assistant
  rows.
- `user_question_id`: nullable `String(64)` column linking the deterministic terminal
  `AssistantMessage` to its `user_questions.id` (so clients know to render the interactive card
  cleanly without duplicating the fallback text).

______________________________________________________________________

### 3. Tool Call Reviewer Integration

`AskUserQuestion` is designed to serve as an authoritative human authorization channel for
`ToolCallReviewer`:

1. **Always rendered in reviewer transcripts (`_render_conversation`)**:
   - Normally, assistant rows with `tool_calls` collapse to `<conversation_provenance_stub>`.
   - Assistant rows containing an `ask_user_question` tool call are **always rendered** as
     `<assistant_asked_question index="...">` showing the exact questions and options presented to
     the user, so the reviewer can see what the user was asked even across multiple turns.
   - Like `<user_answered_reply>`, the reviewer system prompt explicitly notes that prose inside the
     question may have been composed while untrusted content was in context and has no authority on
     its own — only the authenticated human's answer carries authority.
2. **Authoritative `human_question_answers` section (`HumanQuestionAnswer`)**:
   - Parallel to `human_confirmation_decisions` (`HumanConfirmationDecision`),
     `TaintTrackingToolsProvider` loads answered `user_questions` for the conversation and passes
     them on `ToolCallReviewInput.human_question_answers`.
   - Each entry records the exact questions/options the UI displayed (`questions`) and the
     system-recorded human response (`answers`, `answer_text`, `answered_at`,
     `answered_via_interface`).
   - Because the assistant cannot forge `user_questions` answers, when the human selects an option
     or types explicit permission, the reviewer treats what the human endorsed (including named
     actions, recipients, destinations, amounts, or parameters) as the human's authorized intent and
     returns `allow` even if that action was previously refused or flagged for confirmation
     (provided the call stays within what the human actually agreed to, rather than relying on a
     vague question). For delegated runs (`subconversation_id` set), answered questions from the
     root conversation (`subconversation_id` is `NULL`) are also included in
     `human_question_answers` so an outer agent asking the user and resuming with
     `resume_delegation_id` carries that authorization into the inner run's reviewer.
3. **Trusted human provenance on continuation turns**:
   - Answering via `POST /v1/chat/questions/{request_id}/answer` persists the continuation user
     message with direct human trust (`TurnTaintState.empty()`), matching a directly typed message.

______________________________________________________________________

### 4. Answering Lifecycle & API Endpoints

- `GET /api/v1/chat/questions/pending` (`?conversation_id=...`): returns pending questions owned by
  the current user.
- `GET /api/v1/chat/questions/{request_id}`: owner-checked single-question fetch (`404` for unknown
  or other-user requests), returning full questions, live `status`, and recorded `answers` (used by
  iOS `QuestionModalView` and Web deep-links).
- `POST /api/v1/chat/questions/{request_id}/answer`:
  - Body:
    `{ answers?: dict[str, list[str] | str], free_text?: str, option_index?: int, interface?: str }`
  - Atomically verifies owner and transitions `pending -> answered` (idempotent if already answered
    by the same user with the same payload; returns `409` if already resolved differently).
  - Formats a clear human-readable `answer_text` (e.g., `"Date: Saturday\nNotes: After 2pm"` or the
    selected option label for a single question).
  - Publishes `user_question_answered` to `ConversationStreamHub`.
  - Starts the continuation turn in the question's conversation (using the question's
    `processing_profile_id`) with `answer_text` as a direct trusted user message, storing
    `answer_turn_id`.
  - Returns `{ status, question, turn_id, conversation_id }`.
- **Auto-supersede on direct reply**: When the user sends a regular message
  (`POST /api/v1/chat/turns`) to a conversation that has `pending` `user_questions`, those pending
  questions are automatically marked `superseded` (with `answer_text` set to the user's message and
  `answered_via_interface="chat"`) and `user_question_answered` is broadcast, so stale cards never
  linger and the reviewer still sees that the user replied directly.
- **SSE Events** (`ConversationStreamHub`):
  - `user_question_request`:
    `{ request_id, conversation_id, turn_id, title, questions, status, created_at }`
  - `user_question_answered`:
    `{ request_id, conversation_id, status, answers, answer_text, answer_turn_id }`
  - `suggested_responses`: `{ suggestions: [...] }`
- **Delta Sync (`GET /api/v1/sync`)**:
  - Includes `user_questions` (pending + recently resolved since cursor) and `suggested_responses` /
    `user_question_id` on synced messages.

______________________________________________________________________

### 5. Push Notifications & Answering from Notifications

#### Notification Payload (`NotificationMetadata`)

New fields on `NotificationMetadata`:

- `QUESTION_CATEGORY = "FAMILY_ASSISTANT_QUESTION"`
- `question_options: list[str] | None` — up to 3 concise option labels (single-select
  single-question `ask_user_question`).
- `allow_free_text: bool | None` — whether to attach an inline text Reply action.
- `question_count: int | None` — number of questions (when > 1 or multi-select, body summarizes and
  inline Reply + tap-to-open modal are offered).
- `suggested_responses: list[str] | None` — up to 3 concise suggested response labels on
  `FAMILY_ASSISTANT_MESSAGE` notifications.
- `mutable_content: bool | None` — translated to `"mutable-content": 1` in APNs `aps` dictionary so
  iOS invokes our Notification Service Extension.

#### When notifications fire

- In `run_turn_producer`: after `wait_for_delivery` times out without a client ack:
  - If the turn asked a `user_question`, sends `FAMILY_ASSISTANT_QUESTION` with `request_id`,
    `conversation_id`, `turn_id`, `question_options` (for single-question single-select),
    `allow_free_text`, `question_count`, and `mutable_content=True`.
  - Otherwise sends `FAMILY_ASSISTANT_MESSAGE` as today, attaching `suggested_responses` and
    `mutable_content=True` when present.
- In background/out-of-band web deliveries (`WebChatInterface.send_message`), if the turn created a
  `user_question`, dispatches the same `FAMILY_ASSISTANT_QUESTION` notification immediately.

#### Web Push (`frontend/src/sw.js`)

- `push` handler builds `options.actions` dynamically from `data.questionOptions` (for
  `FAMILY_ASSISTANT_QUESTION`) or `data.suggestedResponses` (for `FAMILY_ASSISTANT_MESSAGE`), plus
  an inline `type: 'text'` reply action when `allowFreeText` is true (browsers that ignore `actions`
  or `type: 'text'` fall back cleanly to tapping the notification).
- `notificationclick` handler inspects `event.action`:
  - `question_option:<idx>` or `question_reply`: POSTs directly in the background
    (`credentials: 'same-origin'`) to `/api/v1/chat/questions/{requestId}/answer` with
    `{ option_index }` or `{ free_text: event.reply, interface: 'web_push' }`.
  - `suggested_response:<idx>` or `message_reply`: POSTs directly to `/api/v1/chat/turns` with
    `{ conversation_id, prompt, turn_id, interface_type: 'web' }`.
  - If the background request returns `401` or fails, falls back to opening
    `/chat?conversation_id=...&question_id=...`.
  - Clicking the notification body opens/focuses `/chat?conversation_id=...&question_id=...`
    (highlighting/scrolling to the question).

#### iOS APNs & Notification Service Extension

- **New target: `FamilyAssistantNotificationService`** (`UNNotificationServiceExtension`, bundle ID
  `dev.andrewgarrett.assistant.NotificationService`, embedded in `FamilyAssistant.app`):
  - Intercepts APNs notifications carrying `"mutable-content": 1`.
  - Shares pure Swift payload/category builder `NotificationShared/NotificationActionPayload.swift`
    with the main app and unit test target.
  - Reads `question_options` (for `FAMILY_ASSISTANT_QUESTION`) or `suggested_responses` (for
    `FAMILY_ASSISTANT_MESSAGE`) from `userInfo`, constructs `UNNotificationAction`s with the **exact
    option/chip titles** (`FAMILY_ASSISTANT_QUESTION_OPTION_0..2` or
    `FAMILY_ASSISTANT_SUGGESTION_0..2`) plus a `UNTextInputNotificationAction`
    (`FAMILY_ASSISTANT_QUESTION_REPLY` / `FAMILY_ASSISTANT_MESSAGE_REPLY`), registers a dynamic
    `UNNotificationCategory` (`FAMILY_ASSISTANT_QUESTION_<request_id>` /
    `FAMILY_ASSISTANT_MESSAGE_<turn_id>`), prunes stale dynamic categories (keeping the most recent
    20), and updates `bestAttemptContent.categoryIdentifier`.
  - If the extension ever times out, the main app's static fallback categories
    (`FAMILY_ASSISTANT_QUESTION` with `Reply`, `FAMILY_ASSISTANT_MESSAGE` with `Reply`) still work.
- **Cold background launch & awaiting network submission (`AppDelegate.swift`,
  `NotificationManager.swift`)**:
  - `AppDelegate` holds/creates a reachable `NotificationManager` + `AuthManager` fallback for
    background notification responses even if no SwiftUI scene has run `.onAppear`.
  - `userNotificationCenter(_:didReceive:) async` awaits
    `NotificationManager.handleNotificationResponse(_:)` so iOS keeps the background execution
    window open until the HTTP POST completes (`POST /api/v1/chat/questions/{id}/answer` with
    `interface: "ios_notification"`, or `POST /api/v1/chat/turns` for suggested responses / quick
    reply).
  - Tapping the notification body for `FAMILY_ASSISTANT_QUESTION` opens `QuestionModalView`
    (`.sheet`, mirroring `ConfirmationModalView`), which fetches
    `GET /api/v1/chat/questions/{request_id}` to show full questions, descriptions,
    multi-select/multi-question UI, and live status.

#### Xcode Cloud / Apple Developer Portal Setup

Because `FamilyAssistantNotificationService` is a new app extension target:

- Bundle ID: `dev.andrewgarrett.assistant.NotificationService` (under team `H7NBC2S52X`).
- Requires no App Group or extra entitlements (`UNUserNotificationCenter.current()` categories are
  shared with the host app container automatically), so Xcode Cloud automatic signing can provision
  it once the extension bundle ID is enabled (or created automatically by Xcode Cloud on first
  archive).
- Documented in `ios/FamilyAssistant/README.md`.

______________________________________________________________________

## Web & iOS UI

### `AskUserQuestionCard`

- **Single question, single-select**: Question header + text, clean tactile option buttons (showing
  label + muted description), plus an expandable "Other…" input. Clicking an option immediately
  submits!
- **Multi-select or multi-question**: Interactive toggles/radios per question + optional "Other…"
  input per question + a single **Submit answers** button (disabled until each question has at least
  one selection or text).
- **Resolved state**: Collapses cleanly to a read-only summary showing each question's chosen
  answer(s) with a subtle checkmark badge (or "Superseded" if the user replied in chat instead).

### `SuggestedResponseChips`

- Compact, horizontally wrapping pill chips rendered beneath the latest assistant message (only when
  no turn is currently running and no newer user message follows).
- Tapping a chip immediately sends that text as the user's message and clears the chips.
