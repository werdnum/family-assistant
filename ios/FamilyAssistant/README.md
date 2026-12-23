# Family Assistant iOS App

A native iOS app that uses secure PKCE-based authentication, native APNs notification registration,
native Chat, Voice, and Notes screens, and a WKWebView fallback for the rest of the Family Assistant
web UI.

## Requirements

- Xcode 15.4+ (free from Mac App Store)
- iOS 17.0+ device or simulator
- Any Apple ID for signing (free personal team works for sideloading)

## Setup

1. Open `FamilyAssistant.xcodeproj` in Xcode
2. Select your development team under **Signing & Capabilities**
3. Change the bundle identifier to something unique (e.g., `com.yourname.familyassistant`)
4. Make sure **Push Notifications** is enabled for the bundle ID in Apple Developer
5. Build & Run on your device or simulator

## How It Works

### Apple Watch targets

`FamilyAssistantWatch` is a watchOS 10+ app embedded in the iOS app; its
`FamilyAssistantWatchComplications` extension provides the voice launcher. Select the shared
`FamilyAssistantWatch` scheme to run it on a watch simulator or device. Install the watchOS platform
in Xcode first (`xcodebuild -downloadPlatform watchOS`).

Both targets use automatic signing. When changing the iOS bundle identifier, also update the watch
and complication bundle identifiers and `WKCompanionAppBundleIdentifier` in the watch Info.plist.
The shipped identifiers are `dev.andrewgarrett.assistant.watchkitapp` and
`dev.andrewgarrett.assistant.watchkitapp.complications`.

The watch shares native auth, backend API, Home/thread models, chat streaming, and voice-session
sources with iOS; it provides a native Chat screen (built-in Hex spatial-autocorrect QWERTY keyboard
alongside native dictation/Scribble, streaming replies, Home & thread switching, inline tool
confirmations, and optional `AVSpeechSynthesizer` reply playback) alongside the live voice mode
(`URLSessionGeminiLiveSocket`). The watch uses its own Keychain credentials and asynchronous audio
activation. Setup uses WatchConnectivity to request a separate credential pair through the signed-in
iPhone; deploy the backend with `POST /api/auth/watch-credentials` before distributing this client.
No shared Keychain, App Groups or additional portal capabilities are required. The phone's refresh
token is used only with the backend, never transferred to the watch. See
[watchOS design](../../docs/design/watchos-voice.md) and
[user setup](../../docs/user/interfaces.md#apple-watch). Check microphone capture, speaker or
Bluetooth playback, sign-in and calling without the phone on a physical watch before release.

### Notification Service Extension (`FamilyAssistantNotificationService`)

`FamilyAssistantNotificationService` (`dev.andrewgarrett.assistant.NotificationService`) is an
embedded `UNNotificationServiceExtension` target that intercepts APNs notifications carrying
`"mutable-content": 1`. Using the shared `NotificationShared/NotificationActionPayload.swift` logic,
it dynamically registers per-notification `UNNotificationCategory` actions carrying exact
`AskUserQuestion` option labels or `suggest_responses` chip labels plus an inline `Reply`
(`UNTextInputNotificationAction`), so users can answer questions or tap suggested replies straight
from the lock screen. No App Group or extra entitlements are required (`UNUserNotificationCenter`
categories are shared with the host app container automatically). When changing the iOS bundle
identifier, also update `PRODUCT_BUNDLE_IDENTIFIER` on `FamilyAssistantNotificationService`.

### Authentication Flow

The app uses a PKCE-based auth flow to securely obtain API credentials:

1. User enters their Family Assistant server URL
2. App opens an in-app browser (`ASWebAuthenticationSession`) to the server's `/app-auth` endpoint
   with a PKCE code challenge
3. User completes normal OIDC login
4. Server redirects back with an authorization code
5. App exchanges the code + PKCE verifier for API and refresh tokens
6. Tokens are stored securely in the iOS Keychain
7. App establishes application and short-lived JWT cookies for embedded pages and opens native Chat

Documents and More load React pages under `/app`, with bundled assets under `/app/assets`. These
paths have a dedicated gateway route sharing the API JWT policy; the normal website's Cloudflare
Access session is not needed in WebKit. Native token refresh updates the cookie while a web page is
visible and when the app resumes. An unavailable bridge offers Retry, and rejected credentials
require native sign-in. See [the design](../../docs/design/ios-embedded-web-auth.md).

### Token Lifecycle

- API tokens expire after 30 days
- Refresh tokens expire after 90 days
- On each launch, the app refreshes tokens if needed
- If the refresh token is expired, the user is prompted to re-authenticate

### Native Chat

The app renders `/chat`, `/chat?conversation_id=<id>`, and `/chat?q=<prompt>` as native SwiftUI
screens instead of loading the browser chat in a web view. Native Chat keeps parity with the web
chat behavior rather than matching every pixel:

- Shared browser/iOS history through `interface_type=web` and `web_conv_<UUID>` conversation IDs
- Streaming assistant replies via the resumable-streaming flow: `POST /api/v1/chat/turns` to start a
  turn, then `GET /api/v1/chat/conversations/{id}/stream` to consume its SSE events
- Searchable conversation list and persisted last conversation
- Profile picker with profile selection persisted locally
- New conversation on profile switch
- Markdown rendering via Swift Markdown plus native `AttributedString`
- Tool-call cards and grouped completed tools
- Pending approval banner and inline approve/reject actions
- Camera capture and image, PDF, plain text, and Markdown uploads up to 100 MB
- Authenticated attachment previews/downloads
- Live message update SSE connection and notification/deep-link routing
- Native read-only shared-conversation transcripts opened from
  `https://assistant.andrewgarrett.dev/shared/conversations/<token>` Universal Links
- Stop-generating and reload/error recovery paths

The native chat client calls these existing authenticated endpoints:

```http
GET /api/v1/chat/conversations?interface_type=web
GET /api/v1/chat/conversations/{conversation_id}/messages
GET /api/v1/shared-conversations/{token}/messages
GET /api/v1/shared-conversations/{token}/attachments/{attachment_id}
GET, POST, DELETE /api/v1/chat/conversations/{conversation_id}/share
GET, POST, DELETE /api/v1/chat/conversations/{conversation_id}/messages/{message_id}/share
GET /api/v1/profiles
POST /api/v1/chat/turns
GET /api/v1/chat/conversations/{conversation_id}/stream?from_seq=<n>&follow=<bool>
GET /api/v1/chat/confirmations/pending
POST /api/v1/chat/confirm_tool
POST /api/attachments/upload
DELETE /api/attachments/{attachment_id}
GET /api/attachments/{attachment_id}
```

The app target claims `applinks:assistant.andrewgarrett.dev`. The server's
`/.well-known/apple-app-site-association` response associates the production Team ID and bundle ID
with app-auth callbacks and shared-conversation links. Self-hosted builds must override
`APPLE_TEAM_ID` and `APPLE_BUNDLE_ID` and add their own hostname to the app entitlement.

Confirmation actions sent by the iOS app include `"approving_interface": "ios"` while the backend
continues to default older web/APNs callers to `"web"`.

### Native Notes

The app renders `/notes`, `/notes/add`, and `/notes/edit/<title>` as native SwiftUI screens instead
of loading those pages in the web view. Notes support:

- Searchable native list
- Detail view with selectable text
- Create, edit, and delete
- `include_in_prompt` editing
- Attachment and visibility metadata preservation when saving

The native Notes client calls the existing authenticated API endpoints:

```http
GET /api/notes/
GET /api/notes/{title}
POST /api/notes/
DELETE /api/notes/{title}
```

Attachment upload and preview still live in the web UI. The native editor preserves existing
`attachment_ids` and `visibility_labels` values when saving so notes are not stripped of metadata
that the native screen does not edit yet.

### Native Voice

The app renders `/voice` as a top-level native SwiftUI tab instead of loading the browser voice UI
in a web view. Native Voice requests microphone permission, streams microphone frames through the
Gemini Live session client, shows capture/playback state, and reports microphone startup failures as
visible errors instead of staying connected silently.

### CarPlay Voice-Based Conversation

The app implements Apple's CarPlay Voice-Based Conversational capability (iOS 26.4+) using the
`com.apple.developer.carplay-voice-based-conversation` entitlement in `FamilyAssistant.entitlements`
and a `CPTemplateApplicationScene` configuration in `Info.plist` routed to `CarPlaySceneDelegate`.

- Opening Family Assistant on CarPlay launches straight into a Gemini Live voice session on
  `CPVoiceControlTemplate` (with `connecting`, `listening`, `working`, `speaking`, and `muted`
  states, plus `Mute`/`Unmute` and `End` actions).
- Ending a session, disconnecting CarPlay, signing out, or deferring to an active CallKit call
  immediately tears down `VoiceAudioEngine` (deactivating `AVAudioSession` with
  `.notifyOthersOnDeactivation`) and switches to a single-screen `CPInformationTemplate`.
- CarPlay, CallKit (`VoiceCallStarter`), and the in-app `VoiceView` coordinate exclusivity so only
  one surface owns `AVAudioSession` at a time.
- Enable the **CarPlay Voice Based Conversation** managed capability on the App ID in the Apple
  Developer portal before signing device or TestFlight builds. See
  [docs/design/ios-carplay-voice.md](../../docs/design/ios-carplay-voice.md) for the full design.

### Native Notifications

The app can register with APNs and send the device token to the Family Assistant server. Users turn
notifications on or off from the gear menu in the web view toolbar.

Client behavior:

1. User taps **Enable Notifications** in the toolbar menu
2. App requests iOS notification permission
3. App registers with APNs and receives a device token
4. App stores the token locally and sends it to the server using the current API token
5. App re-registers the stored token after launch/auth bootstrap if notifications are still enabled
6. App unregisters the stored token and disables APNs registration on sign-out or explicit disable

Expected server endpoints:

```http
POST /api/ios/push-tokens
Authorization: Bearer <api token>
Content-Type: application/json

{
  "token": "<apns-device-token-hex>",
  "environment": "sandbox",
  "bundle_id": "dev.andrewgarrett.assistant",
  "installation_id": "<stable-app-installation-uuid>",
  "device_name": "Andrew's iPhone"
}
```

```http
DELETE /api/ios/push-tokens/{token}
Authorization: Bearer <api token>
```

Notification payload handling:

- `path`: Relative app path to open, such as `/chat` or `/tasks`
- `url`: Absolute or relative URL; the client strips external origins and navigates by path
- `conversation_id`: Opens native Chat at `/chat?conversation_id=<id>` when no explicit path is
  present
- `request_id`: Required for approval/denial actions on confirmation notifications

For notification action buttons, send APNs notifications with category
`FAMILY_ASSISTANT_CONFIRMATION` and include `request_id`. Optional `conversation_id` lets the app
return the user to the source conversation. The app posts action results to the existing
`POST /api/v1/chat/confirm_tool` endpoint with:

```json
{
  "request_id": "<confirmation-request-id>",
  "approved": true,
  "conversation_id": "<conversation-id-or-null>",
  "approving_interface": "ios"
}
```

Use category `FAMILY_ASSISTANT_MESSAGE` for normal message notifications.

### App Intents (Siri & Shortcuts)

The app exposes its core actions to Siri and the Shortcuts app via App Intents. They run in the
app's own process and reuse `AuthManager` and the existing API clients — no new target, entitlement,
or backend change is required. `FamilyAssistantAppShortcuts` registers Siri phrases automatically.

- **Ask Family Assistant** — non-streaming `POST /api/v1/chat/send_message`; presents the reply as a
  dialog + snippet with a "Continue in app" deep link.
- **Quick Capture** — sends text/links wrapped in a filing instruction (also reachable from the
  Share Sheet via a Shortcut).
- **Create Note** — `POST /api/notes/`.
- **Open Chat** — `openAppWhenRun`; foregrounds the Chat tab and can auto-send a message.

If the user is signed out, intents throw a "sign in" error rather than attempting interactive login.

### Intents extension (SiriKit calling)

`FamilyAssistantIntents` is an Intents app extension embedded in the app, bundle identifier
`dev.andrewgarrett.assistant.intents`. Its `Info.plist` declares `INStartCallIntent` in
`NSExtension` → `NSExtensionAttributes` → `IntentsSupported`, which is what makes Siri treat the app
as a call provider; the App Intents above cannot do that, because SiriKit's calling domain is
reached only through this extension point. `FamilyAssistantIntents.entitlements` carries
`com.apple.developer.siri`, so a device build needs the Siri capability on the extension's App ID as
well as the app's, and automatic signing needs a provisioning profile for both.

The extension declares and resolves only: it answers `.continueInApp`, and the app issues the
CallKit transaction. Do not move `CXCallController` or `CXProvider` into it — those calls fail
`unentitled` from an extension. `AssistantCallHandle` in `CallShared/` is compiled into both targets
so the resolution rule and the handle string have one definition.

**CallKit requires the VoIP background mode.** The app's `Info.plist` declares `UIBackgroundModes` =
`audio` **and** `voip`. There is no CallKit capability in the Developer portal and no CallKit
entitlement to add: the `voip` entry is the only thing that marks the process as a calling app, so
iOS gates the CallKit APIs on it. Apple states the requirement for calling apps in
[Preparing your app to be the default calling app](https://developer.apple.com/documentation/callkit/preparing-your-app-to-be-the-default-calling-app)
("The `Info.plist` file has the `UIBackgroundModes` property array and contains an entry with the
string `voip`"), and `CXErrorCodeMissingVoIPBackgroundMode` exists in `CXError.h` for the same
reason.

Drop `voip` and nothing fails at build or launch. `CXCallController.request` fails at runtime, on a
device, with `CXErrorDomainRequestTransaction` code 1 —
`CXErrorCodeRequestTransactionErrorUnentitled`, surfaced as "The operation couldn't be completed.
(com.apple.CallKit.error.requesttransaction error 1.)" — because that domain has no dedicated
missing-background-mode code. `VoiceCallRequestCenterTests` asserts both modes are in the built
bundle so this is caught in CI instead. Note that declaring `voip` brings the app within App Store
Review Guideline 2.5.4, which reserves background modes for their intended purposes.

Every SiriKit intent listed in `IntentsSupported` needs at least one registered example phrase in
every language the app ships, or App Store Connect answers the upload with
`ITMS-90626: Invalid Siri Support`. The phrases live in
`FamilyAssistant/en.lproj/AppIntentVocabulary.plist` — a resource of the **app** target, not the
extension's, and inside a language `.lproj` directory — as an `IntentPhrases` array whose entries
pair an `IntentName` with an `IntentExamples` array. Adding an intent to the extension, or a
language to the app, means adding a matching entry or a localized copy of the file. Siri also shows
these phrases in the Siri Guide, so they should be things that actually work: the assistant answers
to one name, so only `Call Family Assistant` and its variants belong here. See
[docs/design/ios-app-intents.md](../../docs/design/ios-app-intents.md) for the full design.

### Home Screen Quick Actions

`Info.plist` registers static long-press app-icon shortcuts:

- **New Chat** — queues `/chat?new=1` through `IntentNavigationCenter` and opens the native Chat tab
  on a blank composer: Home's when threads are on, otherwise a new conversation's.
- **Voice** — queues `/voice` through `IntentNavigationCenter` and opens the native Voice tab.

Manual APNs configuration:

- Enable Push Notifications for the App ID in Apple Developer
- Create/configure an APNs auth key on the server side
- Keep the Xcode bundle identifier, server `apns-topic`, and Apple App ID aligned
- Use a real iOS device for end-to-end APNs testing

## Architecture

```
FamilyAssistant/
├── FamilyAssistantApp.swift      # App entry point, URL scheme handling
├── ContentView.swift              # Root view: setup, native routes, or web fallback
├── AppRouting.swift               # Native/web route selection
├── AppSettingsMenu.swift          # Shared settings, notification, and sign-out menu
├── Chat/
│   ├── ChatModels.swift           # Chat/profile/message/tool/attachment models
│   ├── ChatAPIClient.swift        # Authenticated chat, SSE, approval, and attachment API calls
│   ├── SSEParser.swift            # Server-Sent Events parser
│   ├── SendOutbox.swift           # Messages waiting for a connection, saved to disk
│   ├── ChatViewModel.swift        # Single owner of native chat state
│   └── ChatViews.swift            # Native chat SwiftUI screens
├── Auth/
│   ├── KeychainHelper.swift       # iOS Keychain wrapper
│   ├── AuthManager.swift          # Auth state + PKCE flow
│   └── SetupView.swift            # Server URL entry + sign in
└── WebView/
    ├── WebViewContainer.swift     # WKWebView wrapper
    └── WebViewToolbar.swift       # Navigation controls
└── Notifications/
    ├── AppDelegate.swift          # APNs and notification response callbacks
    └── NotificationManager.swift  # Permission, token sync, notification routing
└── Notes/
│   ├── NotesAPIClient.swift       # Authenticated Notes API calls
│   ├── NotesRootView.swift        # Notes route container
│   ├── NotesListView.swift        # Searchable native notes list
│   ├── NoteDetailView.swift       # Native note reader
│   └── NoteEditorView.swift       # Native create/edit form
└── Intents/
    ├── IntentSupport.swift              # Auth helper, deep links, IntentNavigationCenter
    ├── AskAssistantIntent.swift         # "Ask Family Assistant"
    ├── QuickCaptureIntent.swift         # "Capture this in Family Assistant"
    ├── CreateNoteIntent.swift           # "Add a note to Family Assistant"
    ├── OpenConversationIntent.swift     # "Open Family Assistant chat"
    ├── AssistantReplySnippet.swift      # Inline reply + "Continue in app" snippet
    └── FamilyAssistantAppShortcuts.swift # Siri phrase registration
```

## Dependencies

- **SwiftUI** - UI
- **WebKit** - WKWebView
- **Security** - Keychain
- **AuthenticationServices** - ASWebAuthenticationSession
- **CryptoKit** - SHA-256 for PKCE
- **UserNotifications** - APNs permission, notification presentation, actions
- **PhotosUI** - Native image picker
- **UniformTypeIdentifiers** - Attachment MIME/type validation
- **Swift Markdown 0.8.0** - GitHub-flavored Markdown parsing support

## Privacy Manifest

`FamilyAssistant/PrivacyInfo.xcprivacy` ships in the app bundle as a resource of the
`FamilyAssistant` target. App Store submission requires it, and it feeds both the App Store privacy
"nutrition label" and the Xcode privacy report.

It declares no tracking and no tracking domains: the app carries no analytics, attribution or ad
SDKs, and Swift Markdown is the only third-party package.

Collected data types, all marked linked-to-identity (every request carries an account API token) and
all for App Functionality only:

| Declared type         | Source                                                      |
| --------------------- | ----------------------------------------------------------- |
| Photos or Videos      | Image attachments captured or picked in native Chat         |
| Audio Data            | Voice mode streams microphone frames to the Gemini Live API |
| Other User Content    | Chat messages, notes, PDF/text/Markdown attachments         |
| User ID               | The account behind the API token                            |
| Device ID             | APNs device token and the `fa_installation_id` UUID         |
| Crash Data            | Uncaught `NSException` reports, with stack symbols          |
| Other Diagnostic Data | The telemetry lane, plus app version, build and OS version  |

Audio is the one type that leaves the device for somewhere other than the Family Assistant server:
`Voice/GeminiLiveClient.swift` opens its `wss://` session straight to Google's Generative Language
endpoint using a backend-minted ephemeral token, so the frames do not transit the server.

Required-reason API declarations:

- `NSPrivacyAccessedAPICategoryUserDefaults` — `CA92.1`, for `UserDefaults` values only this app
  reads (notification toggle, stored device token, installation ID, persisted chat selections).
- `NSPrivacyAccessedAPICategoryFileTimestamp` — `C617.1`, the in-container reason, for the
  `.creationDateKey` sort that trims the error reporter's spool directory. Not `DDA9.1`, which
  covers displaying timestamps to the person using the device and forbids sending them off-device;
  the trim neither displays nor transmits them.

Two changes oblige an update here. Sending a new kind of data off-device means a new
`NSPrivacyCollectedDataTypes` entry and a matching answer in App Store Connect. Reaching for a
required-reason API — disk space, system boot time, active keyboards, or file timestamps outside the
app container — means a new `NSPrivacyAccessedAPITypes` entry, or the build is rejected at upload.

Note that `device_name` in the push-token payload is not a declared data type: with a deployment
target of iOS 17 and no user-assigned-device-name entitlement, `UIDevice.current.name` returns a
generic model string rather than a personal one. Adding that entitlement would make it personal data
and would require declaring Contact Info → Name.

## Building from Command Line

If you prefer to build from the command line:

```bash
# Build for iOS Simulator
xcodebuild -project FamilyAssistant.xcodeproj \
  -target FamilyAssistant \
  -sdk iphonesimulator \
  -configuration Debug \
  CODE_SIGN_IDENTITY="" \
  CODE_SIGNING_REQUIRED=NO \
  CODE_SIGNING_ALLOWED=NO

# Output will be in:
# build/Debug-iphonesimulator/FamilyAssistant.app
```

## Continuous Integration

The `iOS Tests` GitHub Actions workflow (`.github/workflows/ios-tests.yml`) runs the
`FamilyAssistantTests` unit tests on every push and pull request that touches `ios/**`. It builds
the `FamilyAssistant` scheme on a `macos-26` runner (Apple Silicon, Xcode 26.x) against an iOS
Simulator with code signing disabled. The workflow resolves an available iPhone simulator
dynamically (the device lineup changes between Xcode releases), so the effective command is roughly:

```bash
xcodebuild test \
  -project FamilyAssistant.xcodeproj \
  -scheme FamilyAssistant \
  -destination "platform=iOS Simulator,id=<resolved-iphone-simulator-udid>" \
  CODE_SIGNING_ALLOWED=NO
```

Changes outside `ios/**` do not trigger this workflow, and iOS-only changes are excluded from the
Linux devcontainer CI so the two suites stay independent.

Native chat UI tests retain XCTest screenshots with `.keepAlways` for the key states reviewers need
to inspect:

- `native-chat-history`
- `native-chat-streamed-tool-call`
- `native-chat-initial-prompt`

When opening a PR for native chat changes, include the iOS test result bundle or CI artifact that
contains these attachments, and link it from the PR body or a PR comment.

## Local Development

To test against a local server over HTTP, the app's Info.plist includes
`NSAllowsLocalNetworking = true`. For remote servers, HTTPS is required (iOS default).

APNs delivery requires a signed device build with the Push Notifications entitlement. The simulator
can exercise notification response handling with local test payloads, but it cannot validate real
APNs token delivery.
