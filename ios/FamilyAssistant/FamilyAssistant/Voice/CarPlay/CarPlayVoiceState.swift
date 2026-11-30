import Foundation

/// The five states rendered by `CPVoiceControlTemplate` while a CarPlay voice
/// conversation is connecting or active.
///
/// `CPVoiceControlTemplate` enforces a hard maximum of five states; keep this
/// enum at or below five cases, with `.connecting` first so the template opens
/// on it automatically when set as the root template.
enum CarPlayVoiceControlStage: String, CaseIterable, Equatable, Sendable {
    case connecting
    case listening
    case working
    case speaking
    case muted

    var titleVariants: [String] {
        switch self {
        case .connecting:
            ["Connecting…", "Connecting"]
        case .listening:
            ["Listening…", "Listening"]
        case .working:
            ["Working…", "Working"]
        case .speaking:
            ["Speaking…", "Speaking"]
        case .muted:
            ["Muted"]
        }
    }

    var supportsMuteToggle: Bool {
        self != .connecting
    }

    /// Maps the live voice session's observable state onto one of the five
    /// CarPlay voice-control states, or `nil` once the session has reached a
    /// terminal phase and should leave `CPVoiceControlTemplate`.
    static func from(
        phase: VoiceSessionViewModel.Phase,
        isAssistantSpeaking: Bool,
        isWorking: Bool,
        isMuted: Bool
    ) -> CarPlayVoiceControlStage? {
        switch phase {
        case .idle, .requestingPermission, .connecting:
            return .connecting
        case .active:
            if isMuted {
                return .muted
            }
            if isAssistantSpeaking {
                return .speaking
            }
            if isWorking {
                return .working
            }
            return .listening
        case .finished, .failed, .permissionDenied:
            return nil
        }
    }
}

/// Non-voice screens rendered with `CPInformationTemplate` when no CarPlay
/// voice session is running (so the audio session is inactive and in-car audio
/// is not held).
enum CarPlayStatusScreen: Equatable, Sendable {
    case signedOut
    case permissionDenied
    case callInProgress
    case ended
    case failed(String)

    var title: String {
        "Family Assistant"
    }

    var headline: String {
        switch self {
        case .signedOut:
            "Sign in on iPhone"
        case .permissionDenied:
            "Microphone access needed"
        case .callInProgress:
            "Voice call active"
        case .ended:
            "Conversation ended"
        case .failed:
            "Couldn't connect"
        }
    }

    var detail: String {
        switch self {
        case .signedOut:
            return "Open Family Assistant on your iPhone to sign in."
        case .permissionDenied:
            return "Allow microphone access for Family Assistant in iPhone Settings."
        case .callInProgress:
            return "You are already talking to the assistant on a call."
        case .ended:
            return "Tap Talk Again to start a new voice conversation."
        case .failed(let message):
            let trimmed = message.trimmingCharacters(in: .whitespacesAndNewlines)
            return trimmed.isEmpty ? "Please try again." : trimmed
        }
    }

    var primaryActionTitle: String {
        switch self {
        case .signedOut:
            "Check Again"
        case .permissionDenied, .failed:
            "Try Again"
        case .callInProgress:
            "End Call"
        case .ended:
            "Talk Again"
        }
    }

    var primaryAction: CarPlayVoiceAction {
        switch self {
        case .callInProgress:
            .endCall
        case .signedOut, .permissionDenied, .ended, .failed:
            .startSession
        }
    }
}

/// User actions triggered from CarPlay templates.
enum CarPlayVoiceAction: Equatable, Sendable {
    case toggleMute
    case endSession
    case startSession
    case endCall
}

/// Guards `CPVoiceControlTemplate.activateVoiceControlState(withIdentifier:)`
/// against CarPlay's built-in state-change rate limiter.
///
/// Rapidly flickering between states (for example brief playback gaps or rapid
/// tool turns) causes CarPlay to drop updates and leave stale status text on
/// screen. Immediate transitions are permitted once `minimumInterval` has
/// elapsed; transitions inside the window defer until the remainder passes,
/// collapsing intermediate states so only the settled stage is applied.
struct CarPlayVoiceStateRateLimiter: Equatable {
    enum Decision: Equatable {
        case ignore
        case applyNow
        case deferBy(Duration)
    }

    let minimumInterval: Duration
    private(set) var appliedStage: CarPlayVoiceControlStage
    private(set) var lastAppliedAt: ContinuousClock.Instant?

    init(
        initialStage: CarPlayVoiceControlStage,
        minimumInterval: Duration = .milliseconds(300)
    ) {
        self.minimumInterval = minimumInterval
        appliedStage = initialStage
    }

    mutating func request(
        _ stage: CarPlayVoiceControlStage,
        at now: ContinuousClock.Instant,
        urgent: Bool = false
    ) -> Decision {
        guard stage != appliedStage else { return .ignore }
        guard !urgent, let lastAppliedAt else {
            appliedStage = stage
            self.lastAppliedAt = now
            return .applyNow
        }
        let elapsed = now - lastAppliedAt
        if elapsed >= minimumInterval {
            appliedStage = stage
            self.lastAppliedAt = now
            return .applyNow
        }
        return .deferBy(minimumInterval - elapsed)
    }

    mutating func markApplied(
        _ stage: CarPlayVoiceControlStage,
        at now: ContinuousClock.Instant
    ) {
        appliedStage = stage
        lastAppliedAt = now
    }
}
