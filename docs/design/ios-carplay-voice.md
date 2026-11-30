# CarPlay Voice-Based Conversation

**What's here:** how Family Assistant runs as a native CarPlay Voice-Based Conversational app using
Apple's `com.apple.developer.carplay-voice-based-conversation` entitlement (introduced in iOS 26.4),
reusing the existing Gemini Live voice stack while respecting CarPlay's driving-safety, template,
and audio-session constraints.

## Why a native CarPlay app alongside Siri calling

`docs/design/ios-callkit-siri-voice.md` gave drivers hands-free access via "Hey Siri, call Family
Assistant", rendered by CarPlay's system calling screen without requiring a CarPlay entitlement. Now
that Apple has granted `com.apple.developer.carplay-voice-based-conversation`, the app can also
appear directly on the CarPlay dashboard with a purpose-built voice-first interface:

- **One tap on the CarPlay screen** launches straight into a live Gemini Live voice session on
  `CPVoiceControlTemplate` instead of borrowing the phone-call UI.
- **No CallKit indirection when launched from the car display.** Audio runs on `VoiceAudioEngine`'s
  normal self-managed `AVAudioSession`, activating only while a conversation is live and
  deactivating with `.notifyOthersOnDeactivation` the moment it ends so car radio/music resumes.
- **Siri calling still works.** "Hey Siri, call Family Assistant" remains available for eyes-free
  initiation from the steering wheel; the two surfaces coordinate so only one owns `AVAudioSession`
  at a time.

## Platform requirements and configuration

1. **Entitlement (`FamilyAssistant.entitlements`)**: declares
   `com.apple.developer.carplay-voice-based-conversation = true`. The corresponding managed
   capability ("CarPlay Voice Based Conversation") must be enabled on the
   `dev.andrewgarrett.assistant` App ID in the Apple Developer portal so automatic signing and Xcode
   Cloud include it in provisioning profiles.
2. **Scene manifest (`Info.plist`)**: declares `UIApplicationSceneManifest` with
   `UIApplicationSupportsMultipleScenes = true` and
   `CPTemplateApplicationSceneSessionRoleApplication` mapped to `CPTemplateApplicationScene` and
   `$(PRODUCT_MODULE_NAME).CarPlaySceneDelegate`.
3. **Scene routing (`AppDelegate`)**: `application(_:configurationForConnecting:options:)` returns
   the CarPlay `UISceneConfiguration` when `connectingSceneSession.role == .carTemplateApplication`
   and preserves `HomeScreenShortcutSceneDelegate` for the iPhone window scene.
4. **Deployment target compatibility**: the app targets iOS 17.0+, so iOS 26.4-only APIs
   (`CPVoiceControlState.actionButtons`, `CPVoiceControlTemplate.trailingNavigationBarButtons`) are
   guarded with `if #available(iOS 26.4, *)`.

## Template hierarchy and states

Voice-based conversational apps are capped by CarPlay at a maximum navigation depth of 3 templates
and restricted from rendering distracting transcripts or dense visual output while driving. Family
Assistant uses a single-level root template (depth 1):

- **Active or connecting conversation → `CPVoiceControlTemplate`**: Initialized with five
  `CPVoiceControlState` entries (the CarPlay maximum), starting on `.connecting`:

  1. `connecting` — `"Connecting…"` (action: `End`)
  2. `listening` — `"Listening…"` (actions: `Mute`, `End`)
  3. `working` — `"Working…"` (actions: `Mute`, `End`)
  4. `speaking` — `"Speaking…"` (actions: `Mute`, `End`)
  5. `muted` — `"Muted"` (actions: `Unmute`, `End`)

  `CPVoiceControlTemplate.activateVoiceControlState(withIdentifier:)` is rate-limited by CarPlay and
  ignored before the template finishes presenting. `SystemCarPlayVoiceSurface` defers stage
  activations until `setRootTemplate`'s completion fires, and `CarPlayVoiceStateRateLimiter`
  coalesces rapid transitions (300 ms minimum interval) while letting explicit mute toggles apply
  immediately. State artwork is rendered at `interfaceController.carTraitCollection.displayScale`
  with light/dark `UIImageAsset` variants sized within CarPlay's 150×150 pt state-image limit and
  `CPButtonMaximumImageSize`.

- **Idle, ended, signed out, permission denied, failed, or CallKit call active →
  `CPInformationTemplate`**: Displays a concise two-line status and a single action (`Talk Again`,
  `Try Again`, `Check Again`, or `End Call`). While this template is showing, no
  `VoiceSessionViewModel` or `AVAudioSession` is held.

## Audio, VAD, and lifecycle

- **Car-audio VAD**: CarPlay launches `VoiceSessionViewModel` with `preferCarAudioVAD: true` so the
  backend's `car_audio_vad` block is always selected on CarPlay, even on wireless head units whose
  initial route briefly reports Bluetooth HFP during setup.
- **Launch and return**: connecting the CarPlay scene when signed in (with no CallKit call active)
  starts a voice session immediately. Switching away to another CarPlay app (such as Maps) while a
  conversation is live keeps the session alive via the `audio` background mode; returning to Family
  Assistant re-syncs the active state without restarting. Returning to Family Assistant after a
  previous session has ended starts a fresh conversation automatically.
- **Teardown**: tapping `End`, disconnecting CarPlay, signing out on iPhone, or starting a CallKit
  call immediately ends the session and deactivates `AVAudioSession` with
  `.notifyOthersOnDeactivation`.

## Exclusivity across the three voice surfaces

There is one process-wide `AVAudioSession` shared by:

1. **In-app iPhone Voice tab (`VoiceView`)**
2. **Siri / CallKit calling (`VoiceCallStarter` / `VoiceCallCoordinator`)**
3. **CarPlay (`CarPlayVoiceCoordinator`)**

`CarPlayVoiceCoordinator` is created in `FamilyAssistantApp.init()` (at process scope, so cold
CarPlay launches work even when the iPhone window scene has not connected), bridged to
`CarPlaySceneDelegate` through `CarPlayRuntime.shared`, and injected into SwiftUI's environment:

- When CarPlay starts a session, it synchronously invokes the Voice tab's yield handler before
  activating audio, and `VoiceView` observes `carPlayCoordinator.isSessionActive` to display a
  "Talking on CarPlay" notice until the CarPlay session ends.
- When a CallKit call is already active, CarPlay defers to it with a "Voice call active" screen and
  an "End Call" button. When a Siri call starts while CarPlay is active,
  `VoiceCallStarter.onBeforeStartCall` synchronously yields the CarPlay session before CallKit
  claims the audio session.

## Telemetry

CarPlay lifecycle milestones (`CarPlay.scene.*`, `CarPlay.voice.*`) record diagnostic breadcrumbs
through `ErrorReporter.shared` on the `.component` telemetry lane, carrying only states, triggers,
and template errors — never transcripts or spoken content.
