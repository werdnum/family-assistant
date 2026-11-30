import CarPlay
@testable import FamilyAssistant
import Foundation
import Observation
import UIKit
import XCTest

private final class RecordingCarPlayTelemetry: CarPlayTelemetryRecording, @unchecked Sendable {
    private let lock = NSLock()
    private var records: [(event: String, component: String, extraData: [String: String])] = []

    func record(_ event: String, component: String, extraData: [String: String]) {
        lock.withLock { records.append((event, component, extraData)) }
    }

    func components() -> [String] {
        lock.withLock { records.map(\.component) }
    }

    func extraData(for component: String) -> [[String: String]] {
        lock.withLock { records.filter { $0.component == component }.map(\.extraData) }
    }
}

@MainActor
private final class FakeCarPlaySurface: CarPlayVoiceSurface {
    enum Event: Equatable {
        case showVoiceControl(CarPlayVoiceControlStage, animated: Bool)
        case activateStage(CarPlayVoiceControlStage)
        case showStatus(CarPlayStatusScreen, animated: Bool)
    }

    var onAction: ((CarPlayVoiceAction) -> Void)?
    var onVoicePresentationFailed: ((String) -> Void)?
    private(set) var events: [Event] = []
    private(set) var lastStatus: CarPlayStatusScreen?
    private(set) var activeStage: CarPlayVoiceControlStage?

    func showVoiceControl(initialStage: CarPlayVoiceControlStage, animated: Bool) {
        lastStatus = nil
        activeStage = initialStage
        events.append(.showVoiceControl(initialStage, animated: animated))
    }

    func activateVoiceControlStage(_ stage: CarPlayVoiceControlStage) {
        activeStage = stage
        events.append(.activateStage(stage))
    }

    func showStatus(_ status: CarPlayStatusScreen, animated: Bool) {
        lastStatus = status
        activeStage = nil
        events.append(.showStatus(status, animated: animated))
    }

    func trigger(_ action: CarPlayVoiceAction) {
        onAction?(action)
    }

    func failVoicePresentation(_ message: String) {
        activeStage = nil
        onVoicePresentationFailed?(message)
    }
}

@MainActor
@Observable
private final class FakeCarPlayVoiceSession: CarPlayVoiceSession {
    var phase: VoiceSessionViewModel.Phase = .idle
    var isAssistantSpeaking = false
    var isWorking = false
    var isMuted = false
    var voiceSessionID: String?
    private(set) var startCount = 0
    private(set) var endCount = 0

    func start() async {
        startCount += 1
        if phase == .idle {
            phase = .connecting
        }
    }

    func end() {
        endCount += 1
    }
}

@MainActor
@Observable
private final class ObservableCallState {
    var isCallActive = false
}

@MainActor
final class CarPlayVoiceCoordinatorTests: XCTestCase {

    // MARK: - Bundle & CarPlay constraints

    /// `Info.plist` must declare multi-scene support and the CarPlay template
    /// scene configuration so CarPlay launches `CarPlaySceneDelegate`.
    func testInfoPlistDeclaresCarPlayTemplateApplicationScene() throws {
        let manifest = try XCTUnwrap(
            Bundle.main.object(forInfoDictionaryKey: "UIApplicationSceneManifest") as? [String: Any]
        )
        XCTAssertEqual(manifest["UIApplicationSupportsMultipleScenes"] as? Bool, true)

        let configs = try XCTUnwrap(manifest["UISceneConfigurations"] as? [String: Any])
        let carPlayConfigs = try XCTUnwrap(
            configs["CPTemplateApplicationSceneSessionRoleApplication"] as? [[String: Any]]
        )
        let first = try XCTUnwrap(carPlayConfigs.first)
        XCTAssertEqual(first["UISceneClassName"] as? String, "CPTemplateApplicationScene")
        let delegateName = try XCTUnwrap(first["UISceneDelegateClassName"] as? String)
        XCTAssertTrue(delegateName.hasSuffix(".CarPlaySceneDelegate"))
    }

    /// `CPVoiceControlTemplate` drops any states beyond 5 and always starts on
    /// the first state in the array.
    func testVoiceControlStagesRespectCarPlayLimits() {
        XCTAssertLessThanOrEqual(CarPlayVoiceControlStage.allCases.count, 5)
        XCTAssertEqual(CarPlayVoiceControlStage.allCases.first, .connecting)
    }

    /// State images must stay within CarPlay's 150×150 pt cap (preserving
    /// animation frames for repeating states), and action button images must
    /// remain native SF Symbols (`isSymbolImage == true`) through `CPButton` so
    /// CarPlay renders them with native pill padding instead of `.fill` cropping.
    func testArtworkSizesRespectCarPlayLimits() {
        let traits = UITraitCollection(displayScale: 2.0)
        for stage in CarPlayVoiceControlStage.allCases {
            let (image, repeats) = CarPlayVoiceArtwork.stateImage(for: stage, traitCollection: traits)
            XCTAssertLessThanOrEqual(image.size.width, 150)
            XCTAssertLessThanOrEqual(image.size.height, 150)
            XCTAssertGreaterThan(image.size.width, 0)
            if repeats {
                XCTAssertGreaterThan(image.images?.count ?? 0, 1)
                XCTAssertGreaterThanOrEqual(image.duration, 0.3)
                XCTAssertLessThanOrEqual(image.duration, 5.0)
            }
        }

        for icon in CarPlayVoiceArtwork.ButtonIcon.allCases {
            let image = CarPlayVoiceArtwork.buttonImage(icon, traitCollection: traits)
            XCTAssertTrue(image.isSymbolImage)
            XCTAssertLessThanOrEqual(image.size.width, CPButtonMaximumImageSize.width)
            XCTAssertLessThanOrEqual(image.size.height, CPButtonMaximumImageSize.height)
            XCTAssertGreaterThan(image.size.width, 0)

            let button = CPButton(image: image, handler: nil)
            XCTAssertEqual(button.image?.isSymbolImage, true)
        }
    }

    // MARK: - Stage mapping & rate limiter

    func testStageMappingCoversAllSessionStates() {
        XCTAssertEqual(
            CarPlayVoiceControlStage.from(phase: .idle, isAssistantSpeaking: false, isWorking: false, isMuted: false),
            .connecting
        )
        XCTAssertEqual(
            CarPlayVoiceControlStage.from(phase: .requestingPermission, isAssistantSpeaking: false, isWorking: false, isMuted: false),
            .connecting
        )
        XCTAssertEqual(
            CarPlayVoiceControlStage.from(phase: .connecting, isAssistantSpeaking: false, isWorking: false, isMuted: false),
            .connecting
        )
        XCTAssertEqual(
            CarPlayVoiceControlStage.from(phase: .active, isAssistantSpeaking: false, isWorking: false, isMuted: false),
            .listening
        )
        XCTAssertEqual(
            CarPlayVoiceControlStage.from(phase: .active, isAssistantSpeaking: false, isWorking: true, isMuted: false),
            .working
        )
        XCTAssertEqual(
            CarPlayVoiceControlStage.from(phase: .active, isAssistantSpeaking: true, isWorking: true, isMuted: false),
            .speaking
        )
        XCTAssertEqual(
            CarPlayVoiceControlStage.from(phase: .active, isAssistantSpeaking: true, isWorking: true, isMuted: true),
            .muted
        )
        XCTAssertNil(
            CarPlayVoiceControlStage.from(phase: .finished, isAssistantSpeaking: false, isWorking: false, isMuted: false)
        )
        XCTAssertNil(
            CarPlayVoiceControlStage.from(phase: .failed("offline"), isAssistantSpeaking: false, isWorking: false, isMuted: false)
        )
        XCTAssertNil(
            CarPlayVoiceControlStage.from(phase: .permissionDenied, isAssistantSpeaking: false, isWorking: false, isMuted: false)
        )
    }

    func testStageRateLimiterCoalescesRapidTransitionsAndAllowsUrgentOverrides() {
        let t0 = ContinuousClock.now
        var limiter = CarPlayVoiceStateRateLimiter(initialStage: .connecting, minimumInterval: .milliseconds(300))

        XCTAssertEqual(limiter.request(.connecting, at: t0), .ignore)
        XCTAssertEqual(limiter.request(.listening, at: t0), .applyNow)
        XCTAssertEqual(limiter.request(.speaking, at: t0.advanced(by: .milliseconds(100))), .deferBy(.milliseconds(200)))
        XCTAssertEqual(limiter.request(.muted, at: t0.advanced(by: .milliseconds(120)), urgent: true), .applyNow)
        XCTAssertEqual(limiter.request(.listening, at: t0.advanced(by: .milliseconds(450))), .applyNow)
    }

    // MARK: - Coordinator lifecycle

    func testConnectWhileSignedInStartsVoiceSessionImmediatelyAndYieldsVoiceTab() async {
        let surface = FakeCarPlaySurface()
        let telemetry = RecordingCarPlayTelemetry()
        var builtSessions: [FakeCarPlayVoiceSession] = []
        var tabYieldCount = 0

        let coordinator = CarPlayVoiceCoordinator(
            isAuthenticated: { true },
            isCallActive: { false },
            endCall: {},
            telemetry: telemetry,
            stageRateLimitInterval: .zero,
            makeSession: {
                let session = FakeCarPlayVoiceSession()
                builtSessions.append(session)
                return session
            }
        )
        coordinator.setTabSessionYieldHandler { tabYieldCount += 1 }

        coordinator.connect(surface: surface)
        await settleMainActor()

        XCTAssertTrue(coordinator.isSceneConnected)
        XCTAssertTrue(coordinator.isSessionActive)
        XCTAssertEqual(tabYieldCount, 1)
        XCTAssertEqual(builtSessions.count, 1)
        XCTAssertEqual(builtSessions[0].startCount, 1)
        XCTAssertEqual(surface.events, [.showVoiceControl(.connecting, animated: false)])
        XCTAssertTrue(telemetry.components().contains(CarPlayTelemetryComponent.connected))
        XCTAssertTrue(telemetry.components().contains(CarPlayTelemetryComponent.sessionStarted))
    }

    func testConnectWhileSignedOutShowsSignedOutScreenWithoutStartingSession() async {
        let surface = FakeCarPlaySurface()
        var buildCount = 0

        let coordinator = CarPlayVoiceCoordinator(
            isAuthenticated: { false },
            isCallActive: { false },
            endCall: {},
            makeSession: {
                buildCount += 1
                return FakeCarPlayVoiceSession()
            }
        )

        coordinator.connect(surface: surface)
        await settleMainActor()

        XCTAssertEqual(buildCount, 0)
        XCTAssertFalse(coordinator.isSessionActive)
        XCTAssertEqual(surface.lastStatus, .signedOut)
    }

    func testConnectWhileCallIsActiveDefersToCallAndSupportsEndCall() async {
        let surface = FakeCarPlaySurface()
        let callState = ObservableCallState()
        callState.isCallActive = true
        var buildCount = 0
        var endCallCount = 0

        let coordinator = CarPlayVoiceCoordinator(
            isAuthenticated: { true },
            isCallActive: { callState.isCallActive },
            endCall: {
                endCallCount += 1
                callState.isCallActive = false
            },
            makeSession: {
                buildCount += 1
                return FakeCarPlayVoiceSession()
            }
        )

        coordinator.connect(surface: surface)
        await settleMainActor()

        XCTAssertEqual(buildCount, 0)
        XCTAssertFalse(coordinator.isSessionActive)
        XCTAssertEqual(surface.lastStatus, .callInProgress)

        surface.trigger(.endCall)
        await settleMainActor()

        XCTAssertEqual(endCallCount, 1)
        XCTAssertEqual(surface.lastStatus, .ended)
    }

    func testSessionLifecycleDrivesVoiceControlStatesAndMuteToggle() async {
        let surface = FakeCarPlaySurface()
        let session = FakeCarPlayVoiceSession()
        let coordinator = CarPlayVoiceCoordinator(
            isAuthenticated: { true },
            isCallActive: { false },
            endCall: {},
            stageRateLimitInterval: .zero,
            makeSession: { session }
        )

        coordinator.connect(surface: surface)
        await settleMainActor()

        await applySessionMutation(on: coordinator) {
            session.phase = .active
        }
        XCTAssertEqual(surface.activeStage, .listening)

        await applySessionMutation(on: coordinator) {
            session.isWorking = true
        }
        XCTAssertEqual(surface.activeStage, .working)

        await applySessionMutation(on: coordinator) {
            session.isAssistantSpeaking = true
        }
        XCTAssertEqual(surface.activeStage, .speaking)

        surface.trigger(.toggleMute)
        XCTAssertTrue(session.isMuted)
        XCTAssertEqual(surface.activeStage, .muted)

        surface.trigger(.toggleMute)
        XCTAssertFalse(session.isMuted)
        XCTAssertEqual(surface.activeStage, .speaking)
    }

    func testEndActionReleasesAudioSessionAndTalkAgainStartsFreshSession() async {
        let surface = FakeCarPlaySurface()
        var sessions: [FakeCarPlayVoiceSession] = []
        let coordinator = CarPlayVoiceCoordinator(
            isAuthenticated: { true },
            isCallActive: { false },
            endCall: {},
            stageRateLimitInterval: .zero,
            makeSession: {
                let session = FakeCarPlayVoiceSession()
                sessions.append(session)
                return session
            }
        )

        coordinator.connect(surface: surface)
        await settleMainActor()

        surface.trigger(.endSession)
        XCTAssertFalse(coordinator.isSessionActive)
        XCTAssertEqual(sessions[0].endCount, 1)
        XCTAssertEqual(surface.lastStatus, .ended)

        surface.trigger(.startSession)
        await settleMainActor()

        XCTAssertTrue(coordinator.isSessionActive)
        XCTAssertEqual(sessions.count, 2)
        XCTAssertEqual(sessions[1].startCount, 1)
        XCTAssertEqual(surface.activeStage, .connecting)
    }

    func testTerminalSessionPhasesShowMatchingStatusScreens() async {
        let cases: [(VoiceSessionViewModel.Phase, CarPlayStatusScreen)] = [
            (.finished, .ended),
            (.failed("Network offline"), .failed("Network offline")),
            (.permissionDenied, .permissionDenied),
        ]

        for (terminalPhase, expectedScreen) in cases {
            let surface = FakeCarPlaySurface()
            let session = FakeCarPlayVoiceSession()
            let coordinator = CarPlayVoiceCoordinator(
                isAuthenticated: { true },
                isCallActive: { false },
                endCall: {},
                stageRateLimitInterval: .zero,
                makeSession: { session }
            )

            coordinator.connect(surface: surface)
            await settleMainActor()

            await applySessionMutation(on: coordinator) {
                session.phase = terminalPhase
            }

            XCTAssertFalse(coordinator.isSessionActive)
            XCTAssertEqual(session.endCount, 1)
            XCTAssertEqual(surface.lastStatus, expectedScreen)
        }
    }

    func testBackgroundingKeepsActiveConversationAliveAndForegroundingEndedRestarts() async {
        let surface = FakeCarPlaySurface()
        var sessions: [FakeCarPlayVoiceSession] = []
        let coordinator = CarPlayVoiceCoordinator(
            isAuthenticated: { true },
            isCallActive: { false },
            endCall: {},
            stageRateLimitInterval: .zero,
            makeSession: {
                let session = FakeCarPlayVoiceSession()
                sessions.append(session)
                return session
            }
        )

        coordinator.connect(surface: surface)
        await settleMainActor()
        await applySessionMutation(on: coordinator) {
            sessions[0].phase = .active
        }

        // Switching to Maps while talking must not cut off the conversation.
        coordinator.sceneDidEnterBackground()
        XCTAssertTrue(coordinator.isSessionActive)
        XCTAssertEqual(sessions[0].endCount, 0)

        // Returning to Family Assistant keeps the live session instead of starting a second.
        coordinator.sceneWillEnterForeground()
        await settleMainActor()
        XCTAssertEqual(sessions.count, 1)
        XCTAssertEqual(surface.activeStage, .listening)

        // After ending, returning from the CarPlay Home Screen starts fresh automatically.
        surface.trigger(.endSession)
        XCTAssertFalse(coordinator.isSessionActive)
        coordinator.sceneDidEnterBackground()
        coordinator.sceneWillEnterForeground()
        await settleMainActor()

        XCTAssertEqual(sessions.count, 2)
        XCTAssertTrue(coordinator.isSessionActive)
    }

    func testDisconnectEndsActiveSessionImmediately() async {
        let surface = FakeCarPlaySurface()
        let session = FakeCarPlayVoiceSession()
        let coordinator = CarPlayVoiceCoordinator(
            isAuthenticated: { true },
            isCallActive: { false },
            endCall: {},
            makeSession: { session }
        )

        coordinator.connect(surface: surface)
        await settleMainActor()

        coordinator.disconnect()

        XCTAssertFalse(coordinator.isSceneConnected)
        XCTAssertFalse(coordinator.isSessionActive)
        XCTAssertEqual(session.endCount, 1)
    }

    func testSigningOutEndsCarPlaySessionAndSigningBackInResumes() async {
        let surface = FakeCarPlaySurface()
        var signedIn = true
        var sessions: [FakeCarPlayVoiceSession] = []
        let coordinator = CarPlayVoiceCoordinator(
            isAuthenticated: { signedIn },
            isCallActive: { false },
            endCall: {},
            makeSession: {
                let session = FakeCarPlayVoiceSession()
                sessions.append(session)
                return session
            }
        )

        coordinator.connect(surface: surface)
        await settleMainActor()

        signedIn = false
        coordinator.signedInStateChanged(to: false)
        XCTAssertFalse(coordinator.isSessionActive)
        XCTAssertEqual(sessions[0].endCount, 1)
        XCTAssertEqual(surface.lastStatus, .signedOut)

        signedIn = true
        coordinator.signedInStateChanged(to: true)
        await settleMainActor()
        XCTAssertTrue(coordinator.isSessionActive)
        XCTAssertEqual(sessions.count, 2)
    }

    func testYieldToCallEndsCarPlaySessionAndShowsCallInProgress() async {
        let surface = FakeCarPlaySurface()
        let session = FakeCarPlayVoiceSession()
        let coordinator = CarPlayVoiceCoordinator(
            isAuthenticated: { true },
            isCallActive: { false },
            endCall: {},
            makeSession: { session }
        )

        coordinator.connect(surface: surface)
        await settleMainActor()

        coordinator.yieldToCall()

        XCTAssertFalse(coordinator.isSessionActive)
        XCTAssertEqual(session.endCount, 1)
        XCTAssertEqual(surface.lastStatus, .callInProgress)
    }

    /// If CarPlay cannot present `CPVoiceControlTemplate`, the audio session
    /// must be torn down immediately so the microphone is not left running
    /// without CarPlay Mute/End controls.
    func testVoiceTemplatePresentationFailureTearsDownSessionAndShowsError() async {
        let surface = FakeCarPlaySurface()
        let telemetry = RecordingCarPlayTelemetry()
        let session = FakeCarPlayVoiceSession()
        let coordinator = CarPlayVoiceCoordinator(
            isAuthenticated: { true },
            isCallActive: { false },
            endCall: {},
            telemetry: telemetry,
            makeSession: { session }
        )

        coordinator.connect(surface: surface)
        await settleMainActor()
        XCTAssertTrue(coordinator.isSessionActive)

        surface.failVoicePresentation("Voice control template rejected")

        XCTAssertFalse(coordinator.isSessionActive)
        XCTAssertEqual(session.endCount, 1)
        XCTAssertEqual(surface.lastStatus, .failed("Voice control template rejected"))
        XCTAssertEqual(
            telemetry.extraData(for: CarPlayTelemetryComponent.sessionEnded).last?["reason"],
            "template_failed"
        )
    }

    func testVoiceTabDefersToCarPlayAndCallKitTakesPrecedence() {
        XCTAssertEqual(
            VoiceTabState.decide(isCallInProgress: false, isCarPlayActive: true, hasSession: false),
            .deferringToCarPlay
        )
        XCTAssertEqual(
            VoiceTabState.decide(isCallInProgress: false, isCarPlayActive: true, hasSession: true),
            .deferringToCarPlay
        )
        XCTAssertEqual(
            VoiceTabState.decide(isCallInProgress: true, isCarPlayActive: true, hasSession: false),
            .deferringToCall
        )
    }

    // MARK: - Helpers

    private func applySessionMutation(
        on coordinator: CarPlayVoiceCoordinator,
        mutation: () -> Void
    ) async {
        let handled = expectation(description: "CarPlay coordinator handled observed session state")
        coordinator.onSessionStateHandled = {
            coordinator.onSessionStateHandled = nil
            handled.fulfill()
        }
        mutation()
        await fulfillment(of: [handled], timeout: 1.0)
    }

    private func settleMainActor() async {
        for _ in 0 ..< 5 {
            await Task.yield()
        }
    }
}
