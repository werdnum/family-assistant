@testable import FamilyAssistant
import Foundation
import XCTest

// MARK: - Fakes

@MainActor
private final class FakeVoiceLiveSession: BidiVoiceSession {
    let events: AsyncStream<GeminiLiveServerEvent>
    private let continuation: AsyncStream<GeminiLiveServerEvent>.Continuation
    var lastError: Error?
    var connectError: Error?
    var onConnect: (() -> Void)?
    private(set) var connected = false
    private(set) var connectedActivityDetection: VoiceActivityDetectionConfig?
    private(set) var closed = false
    private(set) var sentAudio: [Data] = []
    private(set) var sentToolResponses: [[GeminiFunctionResponse]] = []
    var sendToolResponsesError: Error?
    var beforeSendToolResponses: (() -> Void)?
    /// Runs while the send is suspended, as a real socket send can be.
    var duringSendToolResponses: (() async -> Void)?
    private(set) var sendToolResponsesAttemptCount = 0

    init() {
        (events, continuation) = AsyncStream.makeStream(of: GeminiLiveServerEvent.self)
    }

    func connect(token _: EphemeralToken, activityDetection: VoiceActivityDetectionConfig) async throws {
        onConnect?()
        if let connectError { throw connectError }
        connected = true
        connectedActivityDetection = activityDetection
    }

    func sendAudio(_ pcm16: Data) async throws {
        sentAudio.append(pcm16)
    }

    func endAudioStream() async throws {}
    func sendToolResponses(_ responses: [GeminiFunctionResponse]) async throws {
        defer { sendToolResponsesAttemptCount += 1 }
        beforeSendToolResponses?()
        await duringSendToolResponses?()
        if let sendToolResponsesError { throw sendToolResponsesError }
        sentToolResponses.append(responses)
    }

    func clearCallbacks() {
        onConnect = nil
        beforeSendToolResponses = nil
        duringSendToolResponses = nil
    }

    func close() {
        closed = true
        clearCallbacks()
        continuation.finish()
    }

    func emit(_ event: GeminiLiveServerEvent) {
        continuation.yield(event)
    }

    func finish(withError error: Error?) {
        lastError = error
        clearCallbacks()
        continuation.finish()
    }
}

private final class FakeAudioIO: VoiceAudioIO {
    var onCapturedAudio: (@Sendable (Data) -> Void)?
    var onInputLevel: (@Sendable (Double) -> Void)?
    var onEngineFailure: ((Error) -> Void)?
    var onPlaybackFinished: (() -> Void)?
    var onDiagnostic: ((String, [String: String], Error?) -> Void)?
    var routeSnapshot = VoiceAudioRouteSnapshot.unavailable
    var startError: Error?
    var beforeStart: (() async -> Void)?
    private(set) var rtcActivated = false
    func activateForWebRTC() async throws { rtcActivated = true }
    private(set) var started = false
    private(set) var stopped = false
    private(set) var enqueued: [Data] = []
    private(set) var playedCues: [Data] = []
    private(set) var flushCount = 0
    private(set) var muted = false

    func configureAudioSession() throws {}

    func start() async throws {
        await beforeStart?()
        if let startError { throw startError }
        started = true
    }

    func stop() {
        stopped = true
        clearCallbacks()
    }

    func clearCallbacks() {
        onCapturedAudio = nil
        onInputLevel = nil
        onEngineFailure = nil
        onPlaybackFinished = nil
        onDiagnostic = nil
        beforeStart = nil
    }

    func enqueue(_ pcm24k: Data) {
        enqueued.append(pcm24k)
        isDucked = !pcm24k.isEmpty
    }

    func playCue(_ pcm24k: Data) {
        playedCues.append(pcm24k)
    }

    func finishPlayback() {
        isDucked = false
        onPlaybackFinished?()
    }

    func flushPlayback() {
        flushCount += 1
    }

    func setMuted(_ muted: Bool) {
        self.muted = muted
    }

    var isDucked = false
}

private struct FakePermission: VoiceMicrophonePermission {
    let granted: Bool
    func requestAccess() async -> Bool {
        granted
    }
}

/// A permission whose `requestAccess()` suspends until the test resumes it,
/// modeling the system prompt being on screen while the user dismisses.
private final class ControllablePermission: VoiceMicrophonePermission, @unchecked Sendable {
    private enum State {
        case idle
        case waiting(CheckedContinuation<Bool, Never>)
        case resumed(Bool)
    }

    private let lock = NSLock()
    private var state: State = .idle

    var isWaiting: Bool {
        lock.withLock {
            if case .waiting = state { return true }
            return false
        }
    }

    func requestAccess() async -> Bool {
        await withCheckedContinuation { continuation in
            let immediateResult: Bool? = lock.withLock {
                if case .resumed(let granted) = state {
                    return granted
                }
                state = .waiting(continuation)
                return nil
            }
            if let immediateResult {
                continuation.resume(returning: immediateResult)
            }
        }
    }

    func resume(granted: Bool) {
        let continuation: CheckedContinuation<Bool, Never>? = lock.withLock {
            switch state {
            case .idle:
                state = .resumed(granted)
                return nil
            case .waiting(let continuation):
                state = .resumed(granted)
                return continuation
            case .resumed:
                return nil
            }
        }
        continuation?.resume(returning: granted)
    }
}

@MainActor
private final class FakeTokenProvider: VoiceTokenProviding {
    var error: Error?
    var beforeFetch: (() async -> Void)?
    var maxSessionMinutes = 15
    var activityDetection = VoiceActivityDetectionConfig()
    var carAudioActivityDetection = VoiceActivityDetectionConfig()
    /// What the backend reports the session resolved onto. Nil models a server
    /// that predates the field.
    var resolvedProfileID: String?
    /// How long the assistant may stay silent before a tool result carries a
    /// reminder. Nil models a server that serves neither field.
    var voiceReminderAfterSeconds: Int?
    var voiceSessionID: String?
    private(set) var requestedProfileIDs: [String?] = []

    var config: VoiceLiveConfig?
    var interaction: LiveInteractionSession?
    var requestedVAD: String?

    func fetchVoiceConfig() async throws -> VoiceLiveConfig? { config }

    func fetchLiveInteraction(profileID: String?, model: String?, vadProfile: String) async throws -> LiveInteractionSession {
        requestedVAD = vadProfile
        guard let interaction else { throw ChatAPIError.server(statusCode: 404, detail: nil, retryAfter: nil) }
        return interaction
    }

    func fetchEphemeralToken(profileID: String?) async throws -> EphemeralToken {
        requestedProfileIDs.append(profileID)
        await beforeFetch?()
        if let error { throw error }
        return EphemeralToken(
            token: "auth_tokens/test",
            expiresAt: nil,
            model: "gemini-test",
            systemInstruction: "sys",
            tools: [],
            config: VoiceLiveConfig(
                voiceName: "Puck",
                maxSessionMinutes: maxSessionMinutes,
                inputTranscriptionEnabled: true,
                outputTranscriptionEnabled: true,
                activityDetection: activityDetection,
                carAudioActivityDetection: carAudioActivityDetection
            ),
            profileID: resolvedProfileID,
            voiceReminderKey: voiceReminderAfterSeconds == nil ? nil : "voice_mode_reminder",
            voiceReminderAfterSeconds: voiceReminderAfterSeconds,
            voiceSessionID: voiceSessionID
        )
    }
}

@MainActor
private final class FakeToolExecutor: VoiceToolExecuting {
    var handler: (String, JSONValue) async throws -> JSONValue = { _, _ in .null }
    private(set) var profileIDs: [String?] = []
    private(set) var conversationIDs: [String?] = []
    private(set) var voiceSessionIDs: [String?] = []
    func executeTool(
        name: String,
        arguments: JSONValue,
        profileID: String?,
        voiceConversationID: String?,
        voiceSessionID: String?,
        taintMetadata: JSONValue
    ) async throws -> JSONValue {
        profileIDs.append(profileID)
        voiceSessionIDs.append(voiceSessionID)
        conversationIDs.append(voiceConversationID)
        _ = taintMetadata
        return try await handler(name, arguments)
    }
}

@MainActor
private final class FakeTranscriptStore: VoiceTranscriptStoring {
    var error: Error?
    private(set) var saved: [[VoiceTranscriptEntry]] = []
    private(set) var savedProfileIDs: [String?] = []
    private(set) var savedConversationIDs: [String?] = []
    private(set) var savedVoiceSessionIDs: [String?] = []
    private(set) var savedOutcomes: [VoiceSessionOutcome] = []
    func saveVoiceSession(
        turns: [VoiceTranscriptEntry],
        conversationID: String?,
        profileID: String?,
        voiceSessionID: String?,
        outcome: VoiceSessionOutcome
    ) async throws -> String {
        if let error { throw error }
        saved.append(turns)
        savedVoiceSessionIDs.append(voiceSessionID)
        savedOutcomes.append(outcome)
        savedProfileIDs.append(profileID)
        savedConversationIDs.append(conversationID)
        return "web_conv_test"
    }
}

private struct SampleError: LocalizedError {
    var errorDescription: String? {
        "boom"
    }
}

// MARK: - Tests

@MainActor
final class VoiceSessionViewModelTests: XCTestCase {
    private var session: FakeVoiceLiveSession!
    private var audio: FakeAudioIO!
    private var tokenProvider: FakeTokenProvider!
    private var toolExecutor: FakeToolExecutor!
    private var store: FakeTranscriptStore!
    private var reportedErrors: [Error] = []

    override func setUp() {
        super.setUp()
        session = FakeVoiceLiveSession()
        audio = FakeAudioIO()
        tokenProvider = FakeTokenProvider()
        toolExecutor = FakeToolExecutor()
        store = FakeTranscriptStore()
        reportedErrors = []
    }

    override func tearDown() {
        session?.clearCallbacks()
        audio?.clearCallbacks()
        tokenProvider?.beforeFetch = nil
        toolExecutor?.handler = { _, _ in .null }
        session = nil
        audio = nil
        tokenProvider = nil
        toolExecutor = nil
        store = nil
        reportedErrors = []
        super.tearDown()
    }

    private func makeModel(
        permissionGranted: Bool = true,
        timeout: Duration? = nil,
        connectionTimeout: Duration = .seconds(30),
        profileID: String? = nil,
        preferCarAudioVAD: Bool = false,
        playConnectChime: Bool = true,
        diagnostics: VoiceConnectionDiagnostics = VoiceConnectionDiagnostics(sink: { _, _, _ in })
    ) -> VoiceSessionViewModel {
        VoiceSessionViewModel(
            tokenProvider: tokenProvider,
            toolExecutor: toolExecutor,
            transcriptStore: store,
            audio: audio,
            permission: FakePermission(granted: permissionGranted),
            profileID: profileID,
            preferCarAudioVAD: preferCarAudioVAD,
            playConnectChime: playConnectChime,
            sessionFactory: { [session] in session! },
            sessionTimeoutOverride: timeout,
            connectionTimeout: connectionTimeout,
            diagnostics: diagnostics,
            reportError: { [weak self] error in self?.reportedErrors.append(error) }
        )
    }

    private func waitUntil(
        timeout: TimeInterval = 2,
        _ condition: @MainActor () -> Bool
    ) async throws {
        let deadline = Date().addingTimeInterval(timeout)
        while !condition() {
            if Date() > deadline {
                XCTFail("Condition not met before timeout.")
                return
            }
            try await Task.sleep(nanoseconds: 1_000_000)
        }
    }

    private func drainPendingTasks() async {
        for _ in 0 ..< 5 {
            await Task.yield()
        }
    }

    private func assertSingleNonemptyAttemptID(
        in recorder: VoiceDiagnosticRecorder,
        file: StaticString = #filePath,
        line: UInt = #line
    ) throws {
        let records = recorder.records
        XCTAssertFalse(records.isEmpty, "Expected at least one diagnostic record.", file: file, line: line)
        let attemptIDs = try records.map { record in
            let attemptID = try XCTUnwrap(
                record.1["attempt_id"],
                "Diagnostic \(record.0) is missing attempt_id.",
                file: file,
                line: line
            )
            XCTAssertFalse(attemptID.isEmpty, "Diagnostic \(record.0) has empty attempt_id.", file: file, line: line)
            return attemptID
        }
        XCTAssertEqual(Set(attemptIDs).count, 1, "Diagnostics carried multiple attempt IDs: \(attemptIDs)", file: file, line: line)
    }

    func testInteractions404FallsBackToBidi() async throws {
        tokenProvider.config = try interactionFixture(.webrtc).config
        let model = makeModel(profileID: "profile")
        await model.start()
        XCTAssertTrue(session.connected)
        XCTAssertTrue(audio.started)
        XCTAssertEqual(tokenProvider.requestedVAD, "default")
        XCTAssertEqual(tokenProvider.requestedProfileIDs, ["profile"])
        model.end()
    }

    func testCarPlayWebRTCUsesActivationAndSharedToolsWithoutPCMPump() async throws {
        let peer = FakeInteractionPeer()
        let interaction = try interactionFixture(.webrtc, duplex: true)
        let recorder = VoiceDiagnosticRecorder()
        tokenProvider.config = interaction.config
        tokenProvider.interaction = interaction
        let model = VoiceSessionViewModel(
            tokenProvider: tokenProvider, toolExecutor: toolExecutor, transcriptStore: store,
            audio: audio, permission: FakePermission(granted: true), preferCarAudioVAD: true,
            interactionFactory: { LiveInteractionsWebRTCClient(session: $0, peer: peer) },
            diagnostics: recorder.diagnostics
        )
        await model.start()
        try await waitUntil { model.phase == .active }
        XCTAssertEqual(tokenProvider.requestedVAD, "car")
        XCTAssertTrue(tokenProvider.requestedProfileIDs.isEmpty)
        XCTAssertTrue(audio.rtcActivated)
        XCTAssertFalse(audio.started)
        XCTAssertNil(audio.onCapturedAudio)
        XCTAssertEqual(audio.playedCues.count, 1)
        model.isMuted = true
        XCTAssertTrue(peer.muted)
        peer.push(#"{"event_type":"output.transcript.start","source":"model","transcript_id":"m"}"#)
        peer.push(#"{"event_type":"output.transcript.delta","text":"hello","transcript_id":"m"}"#)
        peer.push(#"{"event_type":"function_call","call_id":"c","name":"lookup","arguments":{}}"#)
        try await waitUntil { peer.sent == ["function_result"] }
        XCTAssertTrue(model.isAssistantSpeaking)
        XCTAssertEqual(toolExecutor.profileIDs, ["resolved"])
        XCTAssertEqual(toolExecutor.voiceSessionIDs, ["session"])
        model.end()
        try await waitUntil { self.store.saved.count == 1 && peer.detachCount == 1 }
        XCTAssertEqual(store.saved.first?.map(\.speaker), [.assistant, .toolCall, .tool])
        XCTAssertEqual(store.savedVoiceSessionIDs, ["session"])
        XCTAssertEqual(peer.sent, ["function_result", "interaction.complete"])
        try assertSingleNonemptyAttemptID(in: recorder)
    }

    func testPermissionDeniedStopsBeforeConnecting() async {
        let model = makeModel(permissionGranted: false)
        await model.start()
        XCTAssertEqual(model.phase, .permissionDenied)
        XCTAssertFalse(session.connected)
        XCTAssertFalse(audio.started)
    }

    func testStartupDiagnosticsCarryOneAttemptThroughFailure() async throws {
        let recorder = VoiceDiagnosticRecorder()
        session.connectError = NSError(domain: NSPOSIXErrorDomain, code: 57)
        let model = makeModel(diagnostics: recorder.diagnostics)
        await model.start()
        XCTAssertEqual(recorder.records.map { $0.0 }, ["permission_start", "token_start", "token_received", "audio_start", "audio_ready", "vad_selected", "failed"])
        try assertSingleNonemptyAttemptID(in: recorder)
        let failure = try XCTUnwrap(recorder.records.last)
        XCTAssertTrue(failure.2)
        XCTAssertEqual(failure.1["stage"], "setup")
        XCTAssertEqual(failure.1["error_code"], "57")
    }

    func testMissingSetupAcknowledgementTimesOutAndReportsStage() async throws {
        let recorder = VoiceDiagnosticRecorder()
        let model = makeModel(connectionTimeout: .milliseconds(20), diagnostics: recorder.diagnostics)
        await model.start()
        try await waitUntil { model.isTerminal }
        XCTAssertEqual(model.phase, .failed("Voice connection timed out. Please try again."))
        XCTAssertTrue(session.closed)
        XCTAssertTrue(audio.stopped)
        XCTAssertEqual(recorder.records.last?.1["stage"], "setup")
        XCTAssertEqual(reportedErrors.count, 1)
        try assertSingleNonemptyAttemptID(in: recorder)
    }

    func testSetupCompleteCancelsConnectionDeadline() async throws {
        let model = makeModel()
        await model.start()
        let deadline = try XCTUnwrap(model.connectionTimeoutTask)
        session.emit(.setupComplete)
        try await waitUntil { model.phase == .active }
        XCTAssertTrue(deadline.isCancelled)
        XCTAssertNil(model.connectionTimeoutTask)
        model.end()
    }

    func testTokenWaitTimesOutWithoutStartingAudioAfterLateResponse() async throws {
        var continuation: CheckedContinuation<Void, Never>?
        tokenProvider.beforeFetch = {
            await withCheckedContinuation { continuation = $0 }
        }
        let recorder = VoiceDiagnosticRecorder()
        let model = makeModel(connectionTimeout: .milliseconds(20), diagnostics: recorder.diagnostics)
        let start = Task { await model.start() }
        try await waitUntil { model.isTerminal }
        XCTAssertEqual(recorder.records.last?.1["stage"], "token")
        XCTAssertEqual(recorder.records.last?.1["failure_kind"], "startup_timeout")
        continuation?.resume()
        await start.value
        XCTAssertFalse(audio.started)
        XCTAssertFalse(session.connected)
        try assertSingleNonemptyAttemptID(in: recorder)
    }

    func testLateAudioActivationDoesNotReportReadyAfterTimeout() async throws {
        var continuation: CheckedContinuation<Void, Never>?
        audio.beforeStart = {
            await withCheckedContinuation { continuation = $0 }
        }
        let recorder = VoiceDiagnosticRecorder()
        let model = makeModel(connectionTimeout: .milliseconds(20), diagnostics: recorder.diagnostics)
        let start = Task { await model.start() }
        try await waitUntil { model.isTerminal }
        XCTAssertEqual(recorder.records.last?.1["stage"], "audio")
        continuation?.resume()
        await start.value
        XCTAssertFalse(recorder.records.contains { $0.0 == "audio_ready" })
        XCTAssertTrue(audio.stopped)
        XCTAssertFalse(session.connected)
        try assertSingleNonemptyAttemptID(in: recorder)
    }

    func testTokenFetchFailureReportsAndFails() async {
        tokenProvider.error = SampleError()
        let model = makeModel()
        await model.start()
        XCTAssertEqual(model.phase, .failed("boom"))
        XCTAssertEqual(reportedErrors.count, 1)
        XCTAssertFalse(audio.started)
    }

    func testConnectFailureFails() async {
        session.connectError = SampleError()
        let model = makeModel()
        await model.start()
        XCTAssertEqual(model.phase, .failed("boom"))
        XCTAssertTrue(session.connected == false)
    }

    func testAudioStartFailureReportsAndFails() async {
        audio.startError = VoiceAudioError.simulatorLiveInputDisabled
        let model = makeModel()

        await model.start()

        XCTAssertEqual(
            model.phase,
            .failed("Live microphone input is disabled in the iOS Simulator. Set FA_ALLOW_SIMULATOR_MIC=1 to try the simulator microphone.")
        )
        XCTAssertEqual(reportedErrors.count, 1)
        XCTAssertFalse(session.connected)
    }

    func testAudioIsRunningBeforeOpeningStreamingConnection() async {
        var wasRunningAtConnect = false
        session.onConnect = { [weak audio] in wasRunningAtConnect = audio?.started ?? false }
        let model = makeModel()

        await model.start()

        XCTAssertTrue(wasRunningAtConnect)
        model.end()
    }

    func testEndBeforeScheduledStartDoesNotOpenMicrophoneOrConnection() async {
        let model = makeModel()
        model.end()

        await model.start()

        XCTAssertEqual(model.phase, .finished)
        XCTAssertFalse(audio.started)
        XCTAssertFalse(session.connected)
    }

    func testHappyPathConnectsThenActivatesOnSetupComplete() async throws {
        let model = makeModel()
        await model.start()
        XCTAssertTrue(session.connected)
        XCTAssertTrue(audio.started)
        XCTAssertEqual(model.phase, .connecting)

        session.emit(.setupComplete)
        try await waitUntil { model.phase == .active }
    }

    func testMicrophoneForwardingIsDeferredUntilSetupComplete() async throws {
        let model = makeModel()
        await model.start()
        // The engine runs so assistant playback is ready, but captured microphone
        // audio is not forwarded until the Live API acknowledges setup.
        XCTAssertTrue(audio.started)
        XCTAssertNil(audio.onCapturedAudio)

        session.emit(.setupComplete)
        try await waitUntil { self.audio.onCapturedAudio != nil }
        XCTAssertEqual(model.phase, .active)
    }

    func testDismissDuringPermissionPromptDoesNotStartSession() async throws {
        let permission = ControllablePermission()
        let model = VoiceSessionViewModel(
            tokenProvider: tokenProvider,
            toolExecutor: toolExecutor,
            transcriptStore: store,
            audio: audio,
            permission: permission,
            sessionFactory: { [session] in session! },
            reportError: { [weak self] error in self?.reportedErrors.append(error) }
        )
        let startTask = Task { await model.start() }
        try await waitUntil { permission.isWaiting }

        // User closes the screen while the system prompt is up, then grants.
        model.end()
        permission.resume(granted: true)
        await startTask.value

        XCTAssertEqual(model.phase, .finished)
        XCTAssertFalse(session.connected)
        XCTAssertFalse(audio.started)
    }

    func testAudioEventEnqueuesAndTracksSpeaking() async throws {
        let model = makeModel()
        await model.start()
        let chunk = Data([0x01, 0x02])
        session.emit(.audio(chunk))
        try await waitUntil { self.audio.enqueued == [chunk] }
        XCTAssertTrue(model.isAssistantSpeaking)

        audio.finishPlayback()
        try await waitUntil { model.isAssistantSpeaking == false }
    }

    func testAssistantStaysSpeakingUntilPlaybackFinishes() async throws {
        let model = makeModel()
        await model.start()
        session.emit(.audio(Data([0x01, 0x02])))
        session.emit(.generationComplete)
        session.emit(.turnComplete(reason: nil, waitingForInput: false, interactionStatus: nil))
        session.emit(.outputTranscription("done"))
        try await waitUntil { !model.transcript.entries.isEmpty }
        XCTAssertTrue(model.isAssistantSpeaking)

        audio.finishPlayback()
        try await waitUntil { model.isAssistantSpeaking == false }
    }

    func testPlaybackFinishedDoesNotEndAReplyThatHasStarted() async throws {
        let model = makeModel()
        await model.start()
        session.emit(.audio(Data([0x01, 0x02])))
        try await waitUntil { model.isAssistantSpeaking }

        // The finish was posted before the next reply reached the speaker.
        audio.onPlaybackFinished?()
        session.emit(.outputTranscription("marker"))
        try await waitUntil { !model.transcript.entries.isEmpty }
        XCTAssertTrue(model.isAssistantSpeaking)
    }

    func testAudioThatCannotPlayDoesNotCountAsSpeaking() async throws {
        let model = makeModel()
        await model.start()
        session.emit(.audio(Data()))
        try await waitUntil { self.audio.enqueued.count == 1 }
        XCTAssertFalse(model.isAssistantSpeaking)
    }

    func testInterruptedFlushesPlayback() async throws {
        let model = makeModel()
        await model.start()
        session.emit(.audio(Data([0x01])))
        try await waitUntil { model.isAssistantSpeaking }
        session.emit(.interrupted)
        try await waitUntil { self.audio.flushCount == 1 }
        XCTAssertFalse(model.isAssistantSpeaking)
    }

    func testCarAudioRouteConnectsWithCarAudioActivityDetection() async throws {
        let recorder = VoiceDiagnosticRecorder()
        tokenProvider.carAudioActivityDetection = VoiceActivityDetectionConfig(
            startOfSpeechSensitivity: "START_SENSITIVITY_LOW",
            prefixPaddingMs: 300
        )
        audio.routeSnapshot = VoiceAudioRouteSnapshot(
            inputs: ["CarAudio"],
            outputs: ["CarAudio"],
            isCarAudio: true,
            voiceProcessingEnabled: true
        )
        let model = makeModel(diagnostics: recorder.diagnostics)
        await model.start()

        XCTAssertEqual(session.connectedActivityDetection, tokenProvider.carAudioActivityDetection)
        let ready = try XCTUnwrap(recorder.records.first { $0.0 == "audio_ready" })
        XCTAssertEqual(ready.1["route_inputs"], "CarAudio")
        XCTAssertEqual(ready.1["voice_processing_enabled"], "true")
        let selected = try XCTUnwrap(recorder.records.first { $0.0 == "vad_selected" })
        XCTAssertEqual(selected.1["vad_profile"], "car_audio")
        XCTAssertEqual(selected.1["vad_startOfSpeechSensitivity"], "START_SENSITIVITY_LOW")
        XCTAssertEqual(selected.1["vad_prefixPaddingMs"], "300")
        XCTAssertFalse(selected.2)
        try assertSingleNonemptyAttemptID(in: recorder)
    }

    func testOtherRoutesConnectWithDefaultActivityDetection() async throws {
        tokenProvider.activityDetection = VoiceActivityDetectionConfig(silenceDurationMs: 800)
        tokenProvider.carAudioActivityDetection = VoiceActivityDetectionConfig(startOfSpeechSensitivity: "LOW")
        let model = makeModel()
        await model.start()
        XCTAssertEqual(session.connectedActivityDetection, tokenProvider.activityDetection)
    }

    func testPreferCarAudioVADConnectsWithCarAudioActivityDetectionOnNonCarRoute() async throws {
        let recorder = VoiceDiagnosticRecorder()
        tokenProvider.activityDetection = VoiceActivityDetectionConfig(silenceDurationMs: 800)
        tokenProvider.carAudioActivityDetection = VoiceActivityDetectionConfig(
            startOfSpeechSensitivity: "START_SENSITIVITY_LOW",
            prefixPaddingMs: 300
        )
        let model = makeModel(preferCarAudioVAD: true, diagnostics: recorder.diagnostics)
        await model.start()

        XCTAssertEqual(session.connectedActivityDetection, tokenProvider.carAudioActivityDetection)
        let selected = try XCTUnwrap(recorder.records.first { $0.0 == "vad_selected" })
        XCTAssertEqual(selected.1["vad_profile"], "car_audio")
        try assertSingleNonemptyAttemptID(in: recorder)
    }

    func testSetupCompletePlaysConnectChimeOnceWithoutMarkingAssistantSpeaking() async throws {
        let model = makeModel()
        await model.start()
        XCTAssertTrue(audio.playedCues.isEmpty)

        session.emit(.setupComplete)
        try await waitUntil { model.phase == .active }

        XCTAssertEqual(audio.playedCues, [VoiceAudioCue.connectedChimePCM24k])
        XCTAssertFalse(model.isAssistantSpeaking)

        // Duplicate setupComplete events must not replay the chime.
        session.emit(.setupComplete)
        session.emit(.inputTranscription("after-duplicate-setup"))
        try await waitUntil { model.transcript.entries.contains { $0.text == "after-duplicate-setup" } }
        XCTAssertEqual(audio.playedCues.count, 1)
    }

    func testConnectChimeCanBeDisabled() async throws {
        let model = makeModel(playConnectChime: false)
        await model.start()

        session.emit(.setupComplete)
        try await waitUntil { model.phase == .active }

        XCTAssertTrue(audio.playedCues.isEmpty)
    }

    func testConnectedChimeAudioIsBoundedAndClickFree() {
        let data = VoiceAudioCue.connectedChimePCM24k
        let sampleCount = data.count / MemoryLayout<Int16>.size
        XCTAssertEqual(data.count % MemoryLayout<Int16>.size, 0)
        XCTAssertEqual(sampleCount, Int((0.220 * VoiceAudioFormat.outputSampleRate).rounded()))

        let samples = data.withUnsafeBytes { Array($0.bindMemory(to: Int16.self)) }
        XCTAssertEqual(samples.first, 0)
        XCTAssertLessThanOrEqual(abs(Int(samples.last ?? 0)), 16)

        let peak = samples.map { abs(Int($0)) }.max() ?? 0
        XCTAssertGreaterThan(peak, 2000)
        XCTAssertLessThan(peak, Int(Int16.max))
    }

    func testVoiceCueGateSilencesUntilReleaseAndSupportsFallback() {
        var gate = VoiceCueGate()
        XCTAssertFalse(gate.isSilencingMic)

        let first = gate.cueScheduled()
        XCTAssertTrue(gate.isSilencingMic)
        let releaseToken = gate.cueFinished(generation: first.generation)
        XCTAssertEqual(releaseToken, first.token)
        XCTAssertTrue(gate.isSilencingMic)

        // Stale token is ignored.
        XCTAssertFalse(gate.release(token: first.token - 1))
        XCTAssertTrue(gate.isSilencingMic)

        XCTAssertTrue(gate.release(token: first.token))
        XCTAssertFalse(gate.isSilencingMic)

        // Safety fallback releases a cue whose playback callback never arrived,
        // without clobbering a newer cue.
        let second = gate.cueScheduled()
        let third = gate.cueScheduled()
        XCTAssertFalse(gate.forceRelease(token: second.token))
        XCTAssertTrue(gate.isSilencingMic)
        XCTAssertTrue(gate.forceRelease(token: third.token))
        XCTAssertFalse(gate.isSilencingMic)
    }

    func testUnusableActivityDetectionIsRecordedAsFailure() async throws {
        let recorder = VoiceDiagnosticRecorder()
        tokenProvider.activityDetection = VoiceActivityDetectionConfig(
            automatic: false,
            startOfSpeechSensitivity: "SOMETIMES"
        )
        let model = makeModel(diagnostics: recorder.diagnostics)
        await model.start()

        let invalid = recorder.records.filter { $0.0 == "vad_config_invalid" }
        XCTAssertEqual(invalid.map { $0.1["issue"] }, ["manual_detection_unsupported", "unknown_start_sensitivity"])
        XCTAssertTrue(invalid.allSatisfy { $0.2 })
        XCTAssertTrue(session.connected)
        try assertSingleNonemptyAttemptID(in: recorder)
    }

    func testInterruptionsAreRecordedAndSummarised() async throws {
        let recorder = VoiceDiagnosticRecorder()
        let model = makeModel(diagnostics: recorder.diagnostics)
        await model.start()
        session.emit(.audio(Data([0x01])))
        try await waitUntil { model.isAssistantSpeaking }
        session.emit(.interrupted)
        try await waitUntil { self.audio.flushCount == 1 }

        let interrupted = try XCTUnwrap(recorder.records.first { $0.0 == "interrupted" })
        XCTAssertEqual(interrupted.1["interruption_index"], "1")
        XCTAssertEqual(interrupted.1["assistant_was_speaking"], "true")
        XCTAssertNotNil(interrupted.1["assistant_speech_ms"])
        XCTAssertNotNil(interrupted.1["since_first_playback_ms"])

        model.end()
        XCTAssertEqual(recorder.records.last?.0, "ended")
        XCTAssertEqual(recorder.records.last?.1["interruption_count"], "1")
        try assertSingleNonemptyAttemptID(in: recorder)
    }

    func testAudioDiagnosticsReachTheConnectionLane() async throws {
        let recorder = VoiceDiagnosticRecorder()
        _ = makeModel(diagnostics: recorder.diagnostics)
        audio.onDiagnostic?("voice_processing_failed", ["route_inputs": "CarAudio"], SampleError())

        let record = try XCTUnwrap(recorder.records.last)
        XCTAssertEqual(record.0, "voice_processing_failed")
        XCTAssertEqual(record.1["route_inputs"], "CarAudio")
        XCTAssertTrue(record.2)
        try assertSingleNonemptyAttemptID(in: recorder)
    }

    func testTranscriptionAccumulates() async throws {
        let model = makeModel()
        await model.start()
        session.emit(.inputTranscription("hi"))
        session.emit(.outputTranscription("hello"))
        try await waitUntil { model.transcript.entries.count == 2 }
        XCTAssertEqual(model.transcript.entries.map(\.speaker), [.user, .assistant])
        XCTAssertEqual(model.transcript.entries.map(\.text), ["hi", "hello"])
    }

    func testToolCallExecutesAndRespondsToSession() async throws {
        toolExecutor.handler = { _, _ in
            .object(["result": .object(["ok": .bool(true)])])
        }
        let model = makeModel()
        await model.start()
        session.emit(.toolCall([GeminiFunctionCall(id: "c1", name: "noop", args: .object([:]))]))
        try await waitUntil { self.session.sentToolResponses.isEmpty == false }
        XCTAssertEqual(
            session.sentToolResponses.first?.first?.response,
            .object(["result": .object(["ok": .bool(true)])])
        )
    }

    func testWorkingLastsUntilTheModelEndsItsTurn() async throws {
        let recorder = VoiceDiagnosticRecorder()
        toolExecutor.handler = { _, _ in .object(["result": .string("ok")]) }
        let model = makeModel(diagnostics: recorder.diagnostics)
        await model.start()
        XCTAssertFalse(model.isWorking)

        session.emit(.toolCall([GeminiFunctionCall(id: "c1", name: "noop", args: .object([:]))]))
        try await waitUntil { self.session.sentToolResponses.isEmpty == false && model.pendingToolCallIDs.isEmpty }
        XCTAssertTrue(model.isWorking, "the model has the results and owes an answer")

        session.emit(.turnComplete(reason: "NEED_MORE_INPUT", waitingForInput: false, interactionStatus: nil))
        try await waitUntil { model.isWorking == false }
        let turn = try XCTUnwrap(recorder.records.last { $0.0 == "turn_complete" })
        XCTAssertEqual(turn.1["after_tool_results"], "true")
        XCTAssertEqual(turn.1["produced_audio"], "false")
        XCTAssertEqual(turn.1["silent_after_tool_results"], "true")
        XCTAssertEqual(turn.1["turn_complete_reason"], "NEED_MORE_INPUT")
        XCTAssertNotNil(turn.1["since_tool_results_ms"])

        session.emit(.turnComplete(reason: nil, waitingForInput: false, interactionStatus: nil))
        try await waitUntil { recorder.records.filter { $0.0 == "turn_complete" }.count == 2 }
        let next = try XCTUnwrap(recorder.records.last { $0.0 == "turn_complete" })
        XCTAssertNil(next.1["silent_after_tool_results"], "the results belonged to the earlier turn")
        try assertSingleNonemptyAttemptID(in: recorder)
    }

    func testSpokenAnswerAfterToolResultsIsNotSilent() async throws {
        let recorder = VoiceDiagnosticRecorder()
        toolExecutor.handler = { _, _ in .object(["result": .string("ok")]) }
        let model = makeModel(diagnostics: recorder.diagnostics)
        await model.start()
        session.emit(.toolCall([GeminiFunctionCall(id: "c1", name: "noop", args: .object([:]))]))
        try await waitUntil { model.isWorking && model.pendingToolCallIDs.isEmpty }

        session.emit(.audio(Data([0x01, 0x02])))
        session.emit(.turnComplete(reason: nil, waitingForInput: false, interactionStatus: nil))
        try await waitUntil { model.isWorking == false }
        let turn = try XCTUnwrap(recorder.records.last { $0.0 == "turn_complete" })
        XCTAssertEqual(turn.1["produced_audio"], "true")
        XCTAssertNil(turn.1["silent_after_tool_results"])
        XCTAssertNil(turn.1["turn_complete_reason"])
        try assertSingleNonemptyAttemptID(in: recorder)
    }

    func testInteractionStatusInProgressKeepsWorkingAcrossFillerTurnComplete() async throws {
        let recorder = VoiceDiagnosticRecorder()
        toolExecutor.handler = { _, _ in .object(["result": .string("ok")]) }
        let model = makeModel(diagnostics: recorder.diagnostics)
        await model.start()
        session.emit(.toolCall([GeminiFunctionCall(id: "c1", name: "noop", args: .object([:]))]))
        try await waitUntil { model.isWorking && model.pendingToolCallIDs.isEmpty }

        // Filler turn ends while the interaction is still IN_PROGRESS: model stays working
        // and does not misreport silent_after_tool_results.
        session.emit(.turnComplete(reason: nil, waitingForInput: false, interactionStatus: "IN_PROGRESS"))
        try await waitUntil { recorder.records.contains { $0.0 == "turn_complete" } }
        XCTAssertTrue(model.isWorking)
        let fillerTurn = try XCTUnwrap(recorder.records.last { $0.0 == "turn_complete" })
        XCTAssertEqual(fillerTurn.1["interaction_status"], "IN_PROGRESS")
        XCTAssertNil(fillerTurn.1["silent_after_tool_results"])

        // Final answer arrives and interactionStatus transitions to IDLE.
        session.emit(.audio(Data([0x01, 0x02])))
        session.emit(.turnComplete(reason: nil, waitingForInput: false, interactionStatus: "IDLE"))
        try await waitUntil { model.isWorking == false }
        let finalTurn = try XCTUnwrap(recorder.records.last { $0.0 == "turn_complete" })
        XCTAssertEqual(finalTurn.1["interaction_status"], "IDLE")
        XCTAssertEqual(finalTurn.1["produced_audio"], "true")
        XCTAssertNil(finalTurn.1["silent_after_tool_results"])
        try assertSingleNonemptyAttemptID(in: recorder)
    }

    func testWaitingForInputEndsWorking() async throws {
        toolExecutor.handler = { _, _ in .object(["result": .string("ok")]) }
        let model = makeModel()
        await model.start()
        session.emit(.toolCall([GeminiFunctionCall(id: "c1", name: "noop", args: .object([:]))]))
        try await waitUntil { model.isWorking && model.pendingToolCallIDs.isEmpty }

        session.emit(.waitingForInput)
        try await waitUntil { model.isWorking == false }
    }

    func testStandaloneWaitingForInputRetiresTheTurn() async throws {
        let recorder = VoiceDiagnosticRecorder()
        toolExecutor.handler = { _, _ in .object(["result": .string("ok")]) }
        let model = makeModel(diagnostics: recorder.diagnostics)
        await model.start()
        session.emit(.toolCall([GeminiFunctionCall(id: "c1", name: "noop", args: .object([:]))]))
        try await waitUntil { model.isWorking && model.pendingToolCallIDs.isEmpty }

        session.emit(.waitingForInput)
        session.emit(.turnComplete(reason: nil, waitingForInput: false, interactionStatus: nil))
        try await waitUntil { recorder.records.contains { $0.0 == "turn_complete" } }
        let waiting = try XCTUnwrap(recorder.records.last { $0.0 == "waiting_for_input" })
        XCTAssertEqual(waiting.1["silent_after_tool_results"], "true")
        let next = try XCTUnwrap(recorder.records.last { $0.0 == "turn_complete" })
        XCTAssertNil(next.1["silent_after_tool_results"], "the results belonged to the earlier turn")
        try assertSingleNonemptyAttemptID(in: recorder)
    }

    func testTurnEndingWhileToolResultsAreStillSendingIsNotUndone() async throws {
        let recorder = VoiceDiagnosticRecorder()
        toolExecutor.handler = { _, _ in .object(["result": .string("ok")]) }
        let model = makeModel(diagnostics: recorder.diagnostics)
        await model.start()
        session.duringSendToolResponses = { [weak self, weak session] in
            session?.emit(.turnComplete(reason: nil, waitingForInput: false, interactionStatus: nil))
            try? await self?.waitUntil { recorder.records.contains { $0.0 == "turn_complete" } }
        }

        session.emit(.toolCall([GeminiFunctionCall(id: "c1", name: "noop", args: .object([:]))]))
        try await waitUntil { self.session.sentToolResponses.isEmpty == false && model.pendingToolCallIDs.isEmpty }
        XCTAssertFalse(model.isWorking)
        try assertSingleNonemptyAttemptID(in: recorder)
    }

    func testLongSilenceIsReportedOnTheNextToolResult() async throws {
        // The model has no clock, so the client decides another spoken update is
        // due. At a zero threshold every lookup qualifies, which is what lets a
        // test see the reminder the assistant would otherwise wait for.
        tokenProvider.voiceReminderAfterSeconds = 0
        toolExecutor.handler = { _, _ in .object(["result": .string("27C")]) }
        let model = makeModel()
        await model.start()

        session.emit(.toolCall([GeminiFunctionCall(id: "c1", name: "noop", args: .object([:]))]))
        try await waitUntil { self.session.sentToolResponses.isEmpty == false }

        let payload = try XCTUnwrap(session.sentToolResponses.first?.first?.response)
        guard case .object(let fields) = payload else {
            return XCTFail("Expected an object payload, got \(payload)")
        }
        XCTAssertNotNil(fields["voice_mode_reminder"], "A long silence should be reported")
        XCTAssertEqual(fields["result"], JSONValue.string("27C"), "The reminder rides alongside the result")
    }

    func testShortSilenceLeavesTheToolResultAlone() async throws {
        tokenProvider.voiceReminderAfterSeconds = 60
        toolExecutor.handler = { _, _ in .object(["result": .string("27C")]) }
        let model = makeModel()
        await model.start()

        session.emit(.toolCall([GeminiFunctionCall(id: "c1", name: "noop", args: .object([:]))]))
        try await waitUntil { self.session.sentToolResponses.isEmpty == false }

        XCTAssertEqual(
            session.sentToolResponses.first?.first?.response,
            .object(["result": .string("27C")]),
            "A quick lookup should carry no reminder"
        )
    }

    func testToolCallsRecordTimingThroughToTheNextSpeech() async throws {
        let recorder = VoiceDiagnosticRecorder()
        toolExecutor.handler = { _, _ in .object(["result": .string("27C")]) }
        let model = makeModel(diagnostics: recorder.diagnostics)
        await model.start()

        session.emit(.toolCall([GeminiFunctionCall(
            id: "c1",
            name: "call_tool",
            args: .object(["name": .string("ha_call_read_tool"), "arguments_json": .string(#"{"entity": "pool"}"#)])
        )]))
        try await waitUntil { recorder.records.contains { $0.0 == "tool_results_sent" } }
        session.emit(.toolCall([GeminiFunctionCall(
            id: "c2",
            name: "create_automation",
            args: .object(["name": .string("Medication reminder")])
        )]))
        try await waitUntil { recorder.records.filter { $0.0 == "tool_results_sent" }.count == 2 }
        session.emit(.audio(Data([0x01])))
        try await waitUntil { recorder.records.contains { $0.0 == "audio_after_tool_results" } }

        let received = recorder.records.filter { $0.0 == "tool_call_received" }
        XCTAssertEqual(received.map { $0.1["queued_behind_batch"] }, ["false", "false"])
        XCTAssertEqual(received.first?.1["tools"], "call_tool:ha_call_read_tool")
        XCTAssertNil(received.first?.1["since_tool_results_ms"])
        XCTAssertEqual(received.last?.1["tools"], "create_automation")
        XCTAssertNotNil(received.last?.1["since_tool_results_ms"])
        let recorded = String(describing: recorder.records)
        XCTAssertFalse(recorded.contains("pool") || recorded.contains("Medication"), "arguments stay out of telemetry")
        XCTAssertEqual(
            recorder.records.filter { $0.0 == "tool_call_proposed" }.map { $0.1["call_id"] },
            ["c1", "c2"]
        )
        XCTAssertEqual(recorder.records.filter { $0.0 == "tool_call_execution_started" }.count, 2)
        XCTAssertEqual(recorder.records.filter { $0.0 == "tool_call_succeeded" }.count, 2)
        XCTAssertEqual(recorder.records.first { $0.0 == "tool_call_proposed" }?.1["target_tool"], "ha_call_read_tool")
        let sent = try XCTUnwrap(recorder.records.first { $0.0 == "tool_results_sent" })
        XCTAssertEqual(sent.1["error_count"], "0")
        XCTAssertNotNil(sent.1["execution_ms"])
        XCTAssertNotNil(recorder.records.last { $0.0 == "audio_after_tool_results" }?.1["silence_ms"])
        try assertSingleNonemptyAttemptID(in: recorder)
    }

    func testFailedToolResponseSendFailsTheSessionVisibly() async throws {
        let recorder = VoiceDiagnosticRecorder()
        session.sendToolResponsesError = NSError(domain: NSPOSIXErrorDomain, code: 57)
        let model = makeModel(diagnostics: recorder.diagnostics)
        await model.start()
        session.emit(.setupComplete)
        try await waitUntil { model.phase == .active }

        session.emit(.toolCall([GeminiFunctionCall(id: "c1", name: "noop", args: .object([:]))]))
        try await waitUntil { model.isTerminal }

        let failure = try XCTUnwrap(recorder.records.first { $0.0 == "tool_results_send_failed" })
        XCTAssertTrue(failure.2)
        XCTAssertEqual(failure.1["error_code"], "57")
        XCTAssertEqual(reportedErrors.count, 1)
        guard case .failed = model.phase else { return XCTFail("expected failed, got \(model.phase)") }
        try assertSingleNonemptyAttemptID(in: recorder)
    }

    func testFailedToolExecutionIsRecordedWithoutErrorText() async throws {
        let recorder = VoiceDiagnosticRecorder()
        toolExecutor.handler = { _, _ in throw SampleError() }
        let model = makeModel(diagnostics: recorder.diagnostics)
        await model.start()
        session.emit(.toolCall([GeminiFunctionCall(id: "failed-call", name: "noop", args: .object([:]))]))
        try await waitUntil { recorder.records.contains { $0.0 == "tool_call_failed" } }

        let failure = try XCTUnwrap(recorder.records.first { $0.0 == "tool_call_failed" })
        XCTAssertEqual(failure.1["call_id"], "failed-call")
        XCTAssertEqual(failure.1["tool_name"], "noop")
        XCTAssertFalse(String(describing: failure.1).contains("boom"))
        try assertSingleNonemptyAttemptID(in: recorder)
    }

    func testHangingUpDuringToolResponseSendIsNotAFailure() async throws {
        let recorder = VoiceDiagnosticRecorder()
        session.sendToolResponsesError = CancellationError()
        let model = makeModel(diagnostics: recorder.diagnostics)
        session.beforeSendToolResponses = { [weak model] in model?.end() }
        await model.start()
        session.emit(.setupComplete)
        try await waitUntil { model.phase == .active }

        session.emit(.toolCall([GeminiFunctionCall(id: "c1", name: "noop", args: .object([:]))]))
        try await waitUntil { model.isTerminal && self.session.sendToolResponsesAttemptCount == 1 }
        await drainPendingTasks()

        XCTAssertEqual(model.phase, .finished)
        XCTAssertFalse(recorder.records.contains { $0.0 == "tool_results_send_failed" })
        XCTAssertTrue(reportedErrors.isEmpty)
        try assertSingleNonemptyAttemptID(in: recorder)
    }

    func testCapturedAudioIsForwardedInOrder() async throws {
        let model = makeModel()
        await model.start()
        session.emit(.setupComplete)
        try await waitUntil { self.audio.onCapturedAudio != nil }

        let d1 = Data([0x01])
        let d2 = Data([0x02])
        audio.onCapturedAudio?(d1)
        audio.onCapturedAudio?(d2)
        try await waitUntil { self.session.sentAudio == [d1, d2] }
    }

    func testInputLevelUpdatesVisibleState() async throws {
        let model = makeModel()
        await model.start()
        session.emit(.setupComplete)
        try await waitUntil { model.phase == .active }

        audio.onInputLevel?(0.42)

        try await waitUntil { model.inputLevel == 0.42 }
        XCTAssertTrue(model.hasRecentInputLevel)
    }

    func testEndTearsDownResources() async {
        let model = makeModel()
        await model.start()
        model.end()
        XCTAssertEqual(model.phase, .finished)
        XCTAssertTrue(audio.stopped)
        XCTAssertTrue(session.closed)
    }

    func testDisconnectWithErrorFails() async throws {
        let model = makeModel()
        await model.start()
        session.finish(withError: SampleError())
        try await waitUntil { model.phase == .failed("boom") }
        XCTAssertEqual(reportedErrors.count, 1)
    }

    func testCleanDisconnectFinishes() async throws {
        let model = makeModel()
        await model.start()
        session.finish(withError: nil)
        try await waitUntil { model.phase == .finished }
        XCTAssertTrue(reportedErrors.isEmpty)
    }

    func testGoAwayDoesNotEndUntilSocketCloses() async throws {
        let recorder = VoiceDiagnosticRecorder()
        let model = makeModel(diagnostics: recorder.diagnostics)
        await model.start()
        session.emit(.setupComplete)
        try await waitUntil { model.phase == .active }

        // goAway is a warning, not the close: the in-flight turn keeps going.
        session.emit(.goAway(timeLeft: "1s"))
        session.emit(.inputTranscription("after-go-away"))
        try await waitUntil {
            recorder.records.contains { $0.0 == "go_away" && $0.1["time_left"] == "1s" }
                && model.transcript.entries.contains { $0.text == "after-go-away" }
        }
        XCTAssertEqual(model.phase, .active)
        XCTAssertFalse(session.closed)

        // The subsequent socket close drives a clean finish.
        session.finish(withError: nil)
        try await waitUntil { model.phase == .finished }
        XCTAssertTrue(session.closed)
        try assertSingleNonemptyAttemptID(in: recorder)
    }

    func testSessionTimeoutEndsSession() async throws {
        let model = makeModel(timeout: .milliseconds(20))
        await model.start()
        try await waitUntil { model.phase == .finished }
    }

    func testMuteForwardsToAudio() async {
        let model = makeModel()
        await model.start()
        model.isMuted = true
        XCTAssertTrue(audio.muted)
    }

    func testEndPersistsTranscriptOnce() async throws {
        let model = makeModel()
        await model.start()
        session.emit(.inputTranscription("hi"))
        session.emit(.outputTranscription("hello"))
        try await waitUntil { model.transcript.entries.count == 2 }
        session.emit(.toolCall([GeminiFunctionCall(id: "handoff", name: "noop", args: .object([:]))]))
        try await waitUntil { self.session.sentToolResponses.isEmpty == false }

        model.end()
        model.end()
        session.finish(withError: SampleError())
        try await waitUntil { self.store.saved.isEmpty == false }
        await drainPendingTasks()
        XCTAssertEqual(model.phase, .finished)
        XCTAssertEqual(store.saved.count, 1)
        XCTAssertEqual(store.saved.first?.map(\.speaker), [.user, .assistant, .toolCall, .tool])
        XCTAssertEqual(store.saved.first?[2].toolCallID, "handoff")
        XCTAssertEqual(store.saved.first?[3].toolCallID, "handoff")
        XCTAssertEqual(store.savedConversationIDs, toolExecutor.conversationIDs)
    }

    func testToolOnlyCallIsPersisted() async throws {
        let model = makeModel()
        await model.start()
        session.emit(.toolCall([GeminiFunctionCall(id: "tool-only", name: "noop", args: .object([:]))]))
        try await waitUntil { self.session.sentToolResponses.isEmpty == false }

        model.end()
        try await waitUntil { self.store.saved.isEmpty == false }
        XCTAssertEqual(store.saved.first?.map(\.speaker), [.toolCall, .tool])
        XCTAssertEqual(store.saved.first?.map(\.toolCallID), ["tool-only", "tool-only"])
    }

    func testAssistantAnswerAfterToolIsSavedAfterToolResult() async throws {
        let model = makeModel()
        await model.start()
        session.emit(.outputTranscription("Checking"))
        try await waitUntil { model.transcript.entries.count == 1 }
        session.emit(.toolCall([GeminiFunctionCall(id: "lookup", name: "noop", args: .object([:]))]))
        try await waitUntil { self.session.sentToolResponses.isEmpty == false }
        session.emit(.outputTranscription("Found it"))
        try await waitUntil { model.transcript.entries.count == 2 }

        model.end()
        try await waitUntil { self.store.saved.isEmpty == false }
        XCTAssertEqual(store.saved.first?.map(\.speaker), [.assistant, .toolCall, .tool, .assistant])
        XCTAssertEqual(store.saved.first?.map(\.text).first, "Checking")
        XCTAssertEqual(store.saved.first?.map(\.text).last, "Found it")
    }

    func testPendingToolCallIsNotRecordedAsFailure() async throws {
        toolExecutor.handler = { _, _ in
            try await Task.sleep(for: .seconds(10))
            return .null
        }
        let model = makeModel()
        await model.start()
        session.emit(.toolCall([GeminiFunctionCall(id: "pending", name: "noop", args: .object([:]))]))
        try await waitUntil { self.toolExecutor.profileIDs.isEmpty == false }

        model.end()
        try await waitUntil { self.store.saved.isEmpty == false }
        XCTAssertEqual(store.saved.first?.map(\.speaker), [.toolCall])
        XCTAssertEqual(store.saved.first?.map(\.toolCallID), ["pending"])
    }

    func testCompletedToolResultSurvivesPendingSecondCall() async throws {
        toolExecutor.handler = { name, _ in
            if name == "second" {
                try await Task.sleep(for: .seconds(10))
            }
            return .object(["result": .string(name)])
        }
        let model = makeModel()
        await model.start()
        session.emit(.toolCall([
            GeminiFunctionCall(id: "first", name: "first", args: .object([:])),
            GeminiFunctionCall(id: "second", name: "second", args: .object([:])),
        ]))
        try await waitUntil { self.toolExecutor.conversationIDs.count == 2 }

        model.end()
        try await waitUntil { self.store.saved.isEmpty == false }
        XCTAssertEqual(store.saved.first?.map(\.speaker), [.toolCall, .toolCall, .tool])
        XCTAssertEqual(store.saved.first?.last?.toolCallID, "first")
        XCTAssertEqual(store.saved.first?.last?.text, "{\"result\":\"first\"}")
    }

    /// The saved transcript is filed under the profile the backend resolved, not
    /// the one that was asked for. History is read back filtered by profile, so a
    /// transcript saved under the wrong one is a conversation the assistant cannot
    /// load when the user continues it in text.
    func testTranscriptIsPersistedUnderTheResolvedProfile() async throws {
        tokenProvider.resolvedProfileID = "default_assistant"
        let model = makeModel(profileID: "retired_profile")
        await model.start()
        XCTAssertEqual(tokenProvider.requestedProfileIDs, ["retired_profile"])
        session.emit(.inputTranscription("hi"))
        try await waitUntil { model.transcript.entries.isEmpty == false }

        model.end()
        try await waitUntil { self.store.saved.isEmpty == false }
        XCTAssertEqual(store.savedProfileIDs, ["default_assistant"])
    }

    /// A server that predates `profile_id` reports none. It resolves the requested
    /// profile the same way we asked for it, so that is what the save reports —
    /// and a nil throughout leaves the backend to record its own default.
    func testTranscriptFallsBackToRequestedProfileWhenServerReportsNone() async throws {
        tokenProvider.resolvedProfileID = nil
        let model = makeModel(profileID: "engineer")
        await model.start()
        session.emit(.inputTranscription("hi"))
        try await waitUntil { model.transcript.entries.isEmpty == false }

        model.end()
        try await waitUntil { self.store.saved.isEmpty == false }
        XCTAssertEqual(store.savedProfileIDs, ["engineer"])
    }

    /// Tool calls run against the resolved profile too, so a session's tools and
    /// its persisted history agree with the prompt the token carried.
    func testToolCallsUseTheResolvedProfile() async throws {
        tokenProvider.resolvedProfileID = "default_assistant"
        let model = makeModel(profileID: "retired_profile")
        await model.start()
        session.emit(.setupComplete)
        try await waitUntil { model.phase == .active }

        session.emit(.toolCall([GeminiFunctionCall(id: "1", name: "get_notes", args: .object([:]))]))
        try await waitUntil { self.toolExecutor.profileIDs.isEmpty == false }
        XCTAssertEqual(toolExecutor.profileIDs, ["default_assistant"])
    }

    /// One id from the token ties the call's breadcrumbs, tool calls and saved
    /// transcript to the setup record the backend kept for it.
    func testVoiceSessionIDReachesTelemetryToolCallsAndTranscript() async throws {
        tokenProvider.voiceSessionID = "voice-session-1"
        let recorder = VoiceDiagnosticRecorder()
        let model = makeModel(diagnostics: recorder.diagnostics)
        await model.start()
        session.emit(.setupComplete)
        try await waitUntil { model.phase == .active }
        session.emit(.toolCall([GeminiFunctionCall(id: "1", name: "get_notes", args: .object([:]))]))
        try await waitUntil { self.toolExecutor.voiceSessionIDs.isEmpty == false }

        model.end()
        try await waitUntil { self.store.saved.isEmpty == false }
        XCTAssertEqual(toolExecutor.voiceSessionIDs, ["voice-session-1"])
        XCTAssertEqual(store.savedVoiceSessionIDs, ["voice-session-1"])
        let setup = try XCTUnwrap(recorder.records.first { $0.0 == "setup_complete" })
        XCTAssertEqual(setup.1["voice_session_id"], "voice-session-1")
        try assertSingleNonemptyAttemptID(in: recorder)
    }

    func testInterruptedAssistantLineIsMarkedAndANewLineFollows() async throws {
        let model = makeModel()
        await model.start()
        session.emit(.outputTranscription("It's Sunday the"))
        session.emit(.interrupted)
        session.emit(.inputTranscription("today"))
        session.emit(.outputTranscription("It's Monday."))
        try await waitUntil { model.transcript.entries.count == 3 }

        XCTAssertEqual(model.transcript.entries.map(\.interrupted), [true, false, false])
        XCTAssertEqual(model.transcript.entries[0].text, "It's Sunday the")
    }

    /// An interruption after the assistant's turn already ended cuts off nothing
    /// it said, so the finished line is left alone.
    func testInterruptionAfterTheTurnEndedLeavesTheLastLineWhole() async throws {
        let model = makeModel()
        await model.start()
        session.emit(.outputTranscription("Done."))
        session.emit(.turnComplete(reason: nil, waitingForInput: false, interactionStatus: nil))
        session.emit(.interrupted)
        try await waitUntil { self.audio.flushCount == 1 }

        XCTAssertEqual(model.transcript.entries.map(\.interrupted), [false])
    }

    func testOutcomeIsSavedWithTheTranscript() async throws {
        let model = makeModel()
        await model.start()
        session.emit(.setupComplete)
        session.emit(.sessionInfo(geminiSessionID: "gemini-1", modelVersion: nil))
        session.emit(.inputTranscription("hi"))
        session.emit(.goAway(timeLeft: "10s"))
        try await waitUntil { model.transcript.entries.isEmpty == false }
        session.finish(withError: nil)

        try await waitUntil { self.store.saved.isEmpty == false }
        XCTAssertEqual(
            store.savedOutcomes,
            [VoiceSessionOutcome(
                geminiSessionID: "gemini-1",
                reportedModelVersion: nil,
                endReason: "server_closed",
                goAwayTimeLeft: "10s"
            )]
        )
    }

    func testEndingTheCallIsRecordedAsClientEnded() async throws {
        let model = makeModel()
        await model.start()
        session.emit(.inputTranscription("hi"))
        try await waitUntil { model.transcript.entries.isEmpty == false }

        model.end()
        try await waitUntil { self.store.saved.isEmpty == false }
        XCTAssertEqual(store.savedOutcomes.first?.endReason, "client_ended")
    }

    func testEmptyTranscriptIsNotPersisted() async {
        let model = makeModel()
        await model.start()
        model.end()
        await drainPendingTasks()
        XCTAssertTrue(store.saved.isEmpty)
    }

    func testFailedTranscriptSaveIsReported() async throws {
        store.error = SampleError()
        let model = makeModel()
        await model.start()
        session.emit(.inputTranscription("hi"))
        try await waitUntil { model.transcript.entries.isEmpty == false }

        model.end()
        try await waitUntil { self.reportedErrors.isEmpty == false }
    }

    func testEngineFailureFailsSessionAndReports() async throws {
        let model = makeModel()
        await model.start()
        session.emit(.setupComplete)
        try await waitUntil { model.phase == .active }

        audio.onEngineFailure?(VoiceAudioError.captureStalled)

        try await waitUntil { model.isTerminal }
        XCTAssertEqual(model.phase, .failed("The microphone stopped delivering audio."))
        XCTAssertEqual(reportedErrors.count, 1)
        XCTAssertTrue(audio.stopped)
        XCTAssertTrue(session.closed)
    }

    func testToolCallCancellationSuppressesResponse() async throws {
        var toolStarted = false
        var toolReturned = false
        var gate: CheckedContinuation<Void, Never>?
        toolExecutor.handler = { _, _ in
            toolStarted = true
            await withCheckedContinuation { gate = $0 }
            toolReturned = true
            return .object([:])
        }
        let model = makeModel()
        await model.start()

        session.emit(.toolCall([GeminiFunctionCall(id: "c1", name: "noop", args: .object([:]))]))
        try await waitUntil { toolStarted }

        // Cancel while the tool is in flight, then let it finish.
        session.emit(.toolCallCancellation(["c1"]))
        try await waitUntil { model.pendingToolCallIDs.contains("c1") == false }
        gate?.resume()
        try await waitUntil { toolReturned }
        session.emit(.inputTranscription("after-cancellation"))
        try await waitUntil { model.transcript.entries.contains { $0.text == "after-cancellation" } }
        await drainPendingTasks()

        XCTAssertTrue(session.sentToolResponses.isEmpty)
    }

    func testShutdownBreaksStoredSessionCallbackCycles() async throws {
        weak var weakModel: VoiceSessionViewModel?
        weak var weakSession: FakeVoiceLiveSession?
        do {
            let localSession = FakeVoiceLiveSession()
            weakSession = localSession
            let model = VoiceSessionViewModel(
                tokenProvider: tokenProvider,
                toolExecutor: toolExecutor,
                transcriptStore: store,
                audio: audio,
                permission: FakePermission(granted: true),
                sessionFactory: { localSession }
            )
            weakModel = model
            localSession.onConnect = { _ = model.phase }
            localSession.beforeSendToolResponses = { model.end() }
            await model.start()
            model.end()
        }
        try await waitUntil { weakModel == nil && weakSession == nil }
    }
}

/// The capture-liveness watchdog's escalation policy (pure logic; the engine
/// itself needs audio hardware and is exercised on-device).
final class CaptureStallActionTests: XCTestCase {
    func testHealthyCaptureDoesNothing() {
        XCTAssertEqual(
            CaptureStallAction.decide(
                sinceLastCapture: .seconds(1),
                stallThreshold: .seconds(10),
                isInterrupted: false,
                didAlreadyRestartForThisStall: false
            ),
            .wait
        )
    }

    func testStallTriggersRestartFirst() {
        XCTAssertEqual(
            CaptureStallAction.decide(
                sinceLastCapture: .seconds(11),
                stallThreshold: .seconds(10),
                isInterrupted: false,
                didAlreadyRestartForThisStall: false
            ),
            .restart
        )
    }

    func testStallAfterRestartFails() {
        XCTAssertEqual(
            CaptureStallAction.decide(
                sinceLastCapture: .seconds(11),
                stallThreshold: .seconds(10),
                isInterrupted: false,
                didAlreadyRestartForThisStall: true
            ),
            .fail
        )
    }

    func testInterruptionSuppressesTheWatchdog() {
        XCTAssertEqual(
            CaptureStallAction.decide(
                sinceLastCapture: .seconds(60),
                stallThreshold: .seconds(10),
                isInterrupted: true,
                didAlreadyRestartForThisStall: true
            ),
            .wait
        )
    }
}

final class StallEscalationTests: XCTestCase {
    private let threshold: Duration = .seconds(10)

    /// A restart that never revives capture must escalate to a failure on the
    /// next stall, not restart forever. `buildGraphAndStart()` seeds a fresh
    /// `lastCaptureAt` on the rebuild, so the tick right after the restart sees a
    /// small `sinceLastCapture` — but with no new capture, the escalation flag
    /// must survive so the following stall fails.
    func testRestartThatNeverRevivesFailsOnSecondStall() {
        var escalation = StallEscalation(captureCount: 0)
        // Grace window right after start: below threshold, capture never arrived.
        XCTAssertEqual(step(&escalation, since: .seconds(5), count: 0), .wait)
        // First real stall → restart.
        XCTAssertEqual(step(&escalation, since: .seconds(11), count: 0), .restart)
        // Rebuild seeded a fresh timestamp but capture still never fired.
        XCTAssertEqual(step(&escalation, since: .seconds(5), count: 0), .wait)
        // The next stall must fail, not restart again.
        XCTAssertEqual(step(&escalation, since: .seconds(11), count: 0), .fail)
    }

    /// A genuine capture after a restart clears the escalation, so a later,
    /// independent stall is treated as a fresh first stall (restart, not fail).
    func testRealCaptureAfterRestartResetsEscalation() {
        var escalation = StallEscalation(captureCount: 0)
        XCTAssertEqual(step(&escalation, since: .seconds(11), count: 0), .restart)
        // Capture resumes: counter advances while healthy → escalation clears.
        XCTAssertEqual(step(&escalation, since: .seconds(1), count: 5), .wait)
        // A new, unrelated stall later gets its own restart attempt.
        XCTAssertEqual(step(&escalation, since: .seconds(11), count: 5), .restart)
    }

    /// The seeded rebuild timestamp alone must not reset escalation — only a real
    /// capture (advancing counter) may. This is the precise regression guard.
    func testSeededTimestampWithoutCaptureDoesNotResetEscalation() {
        var escalation = StallEscalation(captureCount: 3)
        XCTAssertEqual(step(&escalation, since: .seconds(11), count: 3), .restart)
        // Below threshold but counter unchanged: escalation must NOT clear.
        XCTAssertEqual(step(&escalation, since: .seconds(2), count: 3), .wait)
        XCTAssertEqual(step(&escalation, since: .seconds(11), count: 3), .fail)
    }

    func testHealthyCaptureNeverEscalates() {
        var escalation = StallEscalation(captureCount: 0)
        for tick in 1 ... 5 {
            XCTAssertEqual(step(&escalation, since: .seconds(1), count: UInt64(tick)), .wait)
        }
    }

    func testInterruptionSuppressesEscalation() {
        var escalation = StallEscalation(captureCount: 0)
        XCTAssertEqual(
            escalation.step(
                sinceLastCapture: .seconds(30),
                stallThreshold: threshold,
                isInterrupted: true,
                captureCount: 0
            ),
            .wait
        )
    }

    private func step(_ escalation: inout StallEscalation, since: Duration, count: UInt64) -> CaptureStallAction {
        escalation.step(
            sinceLastCapture: since,
            stallThreshold: threshold,
            isInterrupted: false,
            captureCount: count
        )
    }
}
