import Foundation
import Observation
import os

/// The part of ``VoiceSessionViewModel`` the CarPlay coordinator drives.
/// Injected so coordinator state transitions can be tested without live audio
/// or a Gemini socket.
@MainActor
protocol CarPlayVoiceSession: AnyObject {
    var phase: VoiceSessionViewModel.Phase { get }
    var isAssistantSpeaking: Bool { get }
    var isWorking: Bool { get }
    var isMuted: Bool { get set }
    /// The backend's id for the call, once its token has arrived.
    var voiceSessionID: String? { get }
    func start() async
    func end()
}

extension VoiceSessionViewModel: CarPlayVoiceSession {}

/// Owns the CarPlay voice-based conversation lifecycle at process scope.
///
/// Follows Apple's CarPlay Voice-Based Conversational App guidelines:
/// - Launches directly into a live Gemini Live voice session on
///   `CPVoiceControlTemplate` when the user opens the app on CarPlay.
/// - Holds `AVAudioSession` only while a voice session is active; ending,
///   disconnecting, signing out, or yielding to a CallKit call tears down the
///   audio engine immediately (which deactivates the session with
///   `.notifyOthersOnDeactivation`) and switches to a `CPInformationTemplate`.
/// - Coordinates exclusivity with both the in-app Voice tab and CallKit calls so
///   two voice sessions never compete for the single process-wide audio session.
@MainActor
@Observable
final class CarPlayVoiceCoordinator {
    /// True while CarPlay owns an active (connecting or live) voice session.
    /// Observed by ``VoiceView`` so the iPhone Voice tab defers to CarPlay.
    private(set) var isSessionActive = false

    /// True while a CarPlay template scene is connected.
    private(set) var isSceneConnected = false

    /// Exposed for tests inspecting the current session or status screen.
    private(set) var currentStatusScreen: CarPlayStatusScreen?
    private(set) var currentVoiceStage: CarPlayVoiceControlStage?

    /// Optional test hook invoked after an observed session change is handled.
    var onSessionStateHandled: (@MainActor () -> Void)?

    private let isAuthenticated: @MainActor () -> Bool
    private let isCallActive: @MainActor () -> Bool
    private let endCall: @MainActor () async -> Void
    private let makeSession: @MainActor () -> any CarPlayVoiceSession
    private let telemetry: VoiceCallTelemetryRecording
    private let stageRateLimitInterval: Duration
    private let now: @MainActor () -> ContinuousClock.Instant
    private let logger = Logger(subsystem: "com.familyassistant.app", category: "carplay-voice")

    private weak var surface: (any CarPlayVoiceSurface)?
    private var session: (any CarPlayVoiceSession)?
    private var sessionToken: UUID?
    private var startupTask: Task<Void, Never>?
    private var deferredStageTask: Task<Void, Never>?
    private var stageRateLimiter: CarPlayVoiceStateRateLimiter?
    /// Synchronously stops an active in-app Voice tab session before CarPlay
    /// activates `AVAudioSession`.
    private var tabSessionYieldHandler: (@MainActor () -> Void)?

    init(
        isAuthenticated: @escaping @MainActor () -> Bool,
        isCallActive: @escaping @MainActor () -> Bool,
        endCall: @escaping @MainActor () async -> Void,
        telemetry: VoiceCallTelemetryRecording = VoiceCallTelemetry.shared,
        stageRateLimitInterval: Duration = .milliseconds(300),
        now: @escaping @MainActor () -> ContinuousClock.Instant = { .now },
        makeSession: @escaping @MainActor () -> any CarPlayVoiceSession
    ) {
        self.isAuthenticated = isAuthenticated
        self.isCallActive = isCallActive
        self.endCall = endCall
        self.telemetry = telemetry
        self.stageRateLimitInterval = stageRateLimitInterval
        self.now = now
        self.makeSession = makeSession
    }

    static func system(
        authManager: AuthManager,
        voiceCallStarter: VoiceCallStarter
    ) -> CarPlayVoiceCoordinator {
        CarPlayVoiceCoordinator(
            isAuthenticated: { authManager.isAuthenticated && !authManager.authRequired },
            isCallActive: { voiceCallStarter.isCallActive },
            endCall: { await voiceCallStarter.endCallIfActive() },
            makeSession: {
                let api = ChatAPIClient(authManager: authManager)
                return VoiceSessionViewModel(
                    tokenProvider: api,
                    toolExecutor: api,
                    transcriptStore: api,
                    audio: VoiceAudioEngine(),
                    profileID: VoiceProfile.id,
                    preferCarAudioVAD: true
                )
            }
        )
    }

    /// Registers a synchronous yield callback from an active in-app Voice tab
    /// so CarPlay never races it for `AVAudioSession`.
    func setTabSessionYieldHandler(_ handler: (@MainActor () -> Void)?) {
        tabSessionYieldHandler = handler
    }

    // MARK: - Scene lifecycle

    func connect(surface: any CarPlayVoiceSurface) {
        self.surface = surface
        surface.onAction = { [weak self] action in
            self?.handleAction(action)
        }
        surface.onVoicePresentationFailed = { [weak self] message in
            self?.handleVoicePresentationFailed(message)
        }
        isSceneConnected = true
        telemetry.record(
            "CarPlay scene connected",
            component: CarPlayTelemetryComponent.connected,
            extraData: [
                "is_authenticated": String(isAuthenticated()),
                "is_call_active": String(isCallActive()),
            ]
        )
        observeCallState()
        startOrShowStatus(reason: "connect", animated: false)
    }

    func sceneWillEnterForeground() {
        guard isSceneConnected else { return }
        telemetry.record(
            "CarPlay scene entered foreground",
            component: CarPlayTelemetryComponent.foreground,
            extraData: ["is_session_active": String(isSessionActive)]
        )
        if !isAuthenticated() {
            endSession(reason: "signed_out")
            presentStatus(.signedOut, animated: true)
            return
        }
        if isCallActive() {
            endSession(reason: "call_active")
            presentStatus(.callInProgress, animated: true)
            return
        }
        if isSessionActive {
            // Keep an ongoing hands-free conversation alive across CarPlay app
            // switches (e.g. glancing at Maps and returning to Family Assistant).
            if let stage = currentVoiceStage {
                surface?.activateVoiceControlStage(stage)
            }
            return
        }
        startSession(reason: "foreground", animated: true)
    }

    func sceneDidEnterBackground() {
        guard isSceneConnected else { return }
        telemetry.record(
            "CarPlay scene entered background",
            component: CarPlayTelemetryComponent.background,
            extraData: ["is_session_active": String(isSessionActive)]
        )
    }

    func disconnect() {
        guard isSceneConnected || isSessionActive else { return }
        telemetry.record(
            "CarPlay scene disconnected",
            component: CarPlayTelemetryComponent.disconnected,
            extraData: ["was_session_active": String(isSessionActive)]
        )
        endSession(reason: "disconnect")
        surface?.onAction = nil
        surface?.onVoicePresentationFailed = nil
        surface = nil
        isSceneConnected = false
        currentStatusScreen = nil
        currentVoiceStage = nil
    }

    // MARK: - Process-scope coordination

    /// Called when auth state changes on iPhone (sign-in or sign-out).
    func signedInStateChanged(to isSignedIn: Bool) {
        if !isSignedIn {
            endSession(reason: "sign_out")
            if isSceneConnected {
                presentStatus(.signedOut, animated: true)
            }
        } else if isSceneConnected, currentStatusScreen == .signedOut {
            startOrShowStatus(reason: "sign_in", animated: true)
        }
    }

    /// Called synchronously before a CallKit Siri call starts so CarPlay
    /// releases `AVAudioSession` before CallKit claims it.
    func yieldToCall() {
        guard isSessionActive || isSceneConnected else { return }
        if isSessionActive {
            endSession(reason: "call_started")
        }
        if isSceneConnected {
            presentStatus(.callInProgress, animated: true)
        }
    }

    // MARK: - User actions

    func handleAction(_ action: CarPlayVoiceAction) {
        switch action {
        case .toggleMute:
            guard let session else { return }
            session.isMuted.toggle()
            applyStage(for: session, urgent: true)
        case .endSession:
            endSession(reason: "user")
            presentStatus(.ended, animated: true)
        case .startSession:
            startOrShowStatus(reason: "user", animated: true)
        case .endCall:
            Task { [weak self] in
                await self?.endCall()
            }
        }
    }

    /// Tears down the live session and releases audio whenever CarPlay cannot
    /// present `CPVoiceControlTemplate`, so the microphone is never left active
    /// without on-screen Mute/End controls.
    private func handleVoicePresentationFailed(_ message: String) {
        guard isSceneConnected, isSessionActive else { return }
        endSession(reason: "template_failed")
        presentStatus(.failed(message), animated: false)
    }

    // MARK: - Session management

    private func startOrShowStatus(reason: String, animated: Bool) {
        guard isSceneConnected else { return }
        guard isAuthenticated() else {
            telemetry.record(
                "CarPlay voice deferred: signed out",
                component: CarPlayTelemetryComponent.deferred,
                extraData: ["reason": "signed_out", "trigger": reason]
            )
            presentStatus(.signedOut, animated: animated)
            return
        }
        guard !isCallActive() else {
            telemetry.record(
                "CarPlay voice deferred: call active",
                component: CarPlayTelemetryComponent.deferred,
                extraData: ["reason": "call_active", "trigger": reason]
            )
            presentStatus(.callInProgress, animated: animated)
            return
        }
        startSession(reason: reason, animated: animated)
    }

    private func startSession(reason: String, animated: Bool) {
        guard isSceneConnected else { return }
        endSession(reason: "restart")

        // Synchronously yield any open iPhone Voice tab before CarPlay touches
        // the shared AVAudioSession.
        tabSessionYieldHandler?()

        let token = UUID()
        let newSession = makeSession()
        session = newSession
        sessionToken = token
        isSessionActive = true
        currentStatusScreen = nil
        currentVoiceStage = .connecting
        stageRateLimiter = CarPlayVoiceStateRateLimiter(
            initialStage: .connecting,
            minimumInterval: stageRateLimitInterval
        )

        telemetry.record(
            "CarPlay started a voice session",
            component: CarPlayTelemetryComponent.sessionStarted,
            extraData: ["trigger": reason]
        )

        surface?.showVoiceControl(initialStage: .connecting, animated: animated)
        observeSession(newSession, token: token)
        startupTask = Task {
            await newSession.start()
        }
    }

    private func endSession(reason: String) {
        let hadSession = session != nil
        sessionToken = nil
        startupTask?.cancel()
        startupTask = nil
        deferredStageTask?.cancel()
        deferredStageTask = nil
        stageRateLimiter = nil

        let previous = session
        session = nil
        isSessionActive = false
        currentVoiceStage = nil
        previous?.end()

        if hadSession {
            var extraData = ["reason": reason]
            extraData["voice_session_id"] = previous?.voiceSessionID
            telemetry.record(
                "CarPlay ended a voice session",
                component: CarPlayTelemetryComponent.sessionEnded,
                extraData: extraData
            )
        }
    }

    private func presentStatus(_ status: CarPlayStatusScreen, animated: Bool) {
        currentStatusScreen = status
        currentVoiceStage = nil
        surface?.showStatus(status, animated: animated)
    }

    // MARK: - Observation

    private func observeSession(_ session: any CarPlayVoiceSession, token: UUID) {
        withObservationTracking {
            _ = session.phase
            _ = session.isAssistantSpeaking
            _ = session.isWorking
            _ = session.isMuted
        } onChange: { [weak self] in
            Task { @MainActor [weak self] in
                self?.handleSessionChange(session, token: token)
            }
        }
    }

    private func handleSessionChange(_ session: any CarPlayVoiceSession, token: UUID) {
        defer { onSessionStateHandled?() }
        guard token == sessionToken, self.session === session else { return }

        switch session.phase {
        case .finished:
            endSession(reason: "finished")
            presentStatus(.ended, animated: true)
        case .failed(let message):
            logger.error("CarPlay voice session failed: \(message, privacy: .public)")
            endSession(reason: "failed")
            presentStatus(.failed(message), animated: true)
        case .permissionDenied:
            endSession(reason: "permission_denied")
            presentStatus(.permissionDenied, animated: true)
        case .idle, .requestingPermission, .connecting, .active:
            applyStage(for: session, urgent: false)
            observeSession(session, token: token)
        }
    }

    private func applyStage(for session: any CarPlayVoiceSession, urgent: Bool) {
        guard let stage = CarPlayVoiceControlStage.from(
            phase: session.phase,
            isAssistantSpeaking: session.isAssistantSpeaking,
            isWorking: session.isWorking,
            isMuted: session.isMuted
        ) else {
            return
        }

        let currentTime = now()
        if stageRateLimiter == nil {
            stageRateLimiter = CarPlayVoiceStateRateLimiter(
                initialStage: stage,
                minimumInterval: stageRateLimitInterval
            )
        }
        guard var limiter = stageRateLimiter else { return }

        switch limiter.request(stage, at: currentTime, urgent: urgent) {
        case .ignore:
            return
        case .applyNow:
            stageRateLimiter = limiter
            deferredStageTask?.cancel()
            deferredStageTask = nil
            currentVoiceStage = stage
            surface?.activateVoiceControlStage(stage)
        case .deferBy(let delay):
            stageRateLimiter = limiter
            deferredStageTask?.cancel()
            let token = sessionToken
            deferredStageTask = Task { [weak self] in
                try? await Task.sleep(for: delay)
                guard !Task.isCancelled, let self,
                      token == self.sessionToken,
                      let activeSession = self.session
                else {
                    return
                }
                guard let latestStage = CarPlayVoiceControlStage.from(
                    phase: activeSession.phase,
                    isAssistantSpeaking: activeSession.isAssistantSpeaking,
                    isWorking: activeSession.isWorking,
                    isMuted: activeSession.isMuted
                ) else {
                    return
                }
                self.stageRateLimiter?.markApplied(latestStage, at: self.now())
                self.currentVoiceStage = latestStage
                self.surface?.activateVoiceControlStage(latestStage)
            }
        }
    }

    /// Re-armed whenever `isCallActive` changes while CarPlay is connected, so
    /// an incoming Siri CallKit call causes CarPlay to yield immediately and
    /// ending that call transitions the CarPlay screen back to ready.
    private func observeCallState() {
        guard isSceneConnected else { return }
        withObservationTracking {
            _ = isCallActive()
        } onChange: { [weak self] in
            Task { @MainActor [weak self] in
                self?.handleCallStateChange()
            }
        }
    }

    private func handleCallStateChange() {
        guard isSceneConnected else { return }
        if isCallActive() {
            if isSessionActive {
                endSession(reason: "call_started")
            }
            if currentStatusScreen != .callInProgress {
                presentStatus(.callInProgress, animated: true)
            }
        } else if currentStatusScreen == .callInProgress {
            presentStatus(.ended, animated: true)
        }
        observeCallState()
    }
}
