import Foundation

/// Shared media, tool, and lifecycle interface for both Gemini protocols.
@MainActor
protocol VoiceLiveSession: AnyObject {
    var events: AsyncStream<GeminiLiveServerEvent> { get }
    var lastError: Error? { get }
    func setMuted(_ value: Bool)
    func setAudioActive(_ active: Bool)
    func sendAudio(_ pcm16: Data) async throws
    func endAudioStream() async throws
    func sendToolResponses(_ responses: [GeminiFunctionResponse]) async throws
    func close()
}

protocol BidiVoiceSession: VoiceLiveSession {
    func connect(token: EphemeralToken, activityDetection: VoiceActivityDetectionConfig) async throws
}

extension BidiVoiceSession {
    func setMuted(_: Bool) {}
    func setAudioActive(_: Bool) {}
}

extension GeminiLiveClient: BidiVoiceSession {}

/// Fetches voice mode and the matching credentials from Family Assistant.
@MainActor
protocol VoiceTokenProviding {
    func fetchVoiceConfig() async throws -> VoiceLiveConfig?
    func fetchLiveInteraction(profileID: String?, model: String?, vadProfile: String) async throws -> LiveInteractionSession
    func fetchEphemeralToken(profileID: String?) async throws -> EphemeralToken
}

extension ChatAPIClient: VoiceTokenProviding {}

private protocol VoiceSessionMetadata {
    var profileID: String? { get }
    var voiceSessionID: String? { get }
    var voiceReminderKey: String? { get }
    var voiceReminderAfterSeconds: Int? { get }
    var config: VoiceLiveConfig { get }
}

extension EphemeralToken: VoiceSessionMetadata {}
extension LiveInteractionSession: VoiceSessionMetadata {}

/// Persists a finished voice session as its own conversation. Abstracts
/// ``ChatAPIClient``.
@MainActor
protocol VoiceTranscriptStoring {
    @discardableResult
    func saveVoiceSession(
        turns: [VoiceTranscriptEntry],
        conversationID: String?,
        profileID: String?,
        voiceSessionID: String?,
        outcome: VoiceSessionOutcome
    ) async throws -> String
}

extension ChatAPIClient: VoiceTranscriptStoring {}

/// Orchestrates a native voice conversation: permission → token → connect →
/// stream audio both ways → tools → teardown. Owns the conversation state the
/// ``VoiceView`` renders.
@MainActor
@Observable
final class VoiceSessionViewModel {
    /// High-level lifecycle the UI renders.
    enum Phase: Equatable {
        case idle
        case requestingPermission
        case permissionDenied
        case connecting
        case active
        case finished
        case failed(String)
    }

    private(set) var phase: Phase = .idle
    private(set) var transcript = VoiceTranscript()
    private(set) var isAssistantSpeaking = false
    /// Tool results have gone back and Gemini has not yet ended its turn, so it
    /// is still producing an answer rather than waiting for the user.
    private(set) var isAwaitingModelTurn = false
    private(set) var inputLevel = 0.0
    private(set) var lastInputLevelAt: Date?
    var isMuted = false {
        didSet {
            audio.setMuted(isMuted)
            session?.setMuted(isMuted)
        }
    }

    private let tokenProvider: VoiceTokenProviding
    private let toolRunner: VoiceToolRunner
    private let transcriptStore: VoiceTranscriptStoring?
    private let audio: VoiceAudioIO
    private let permission: VoiceMicrophonePermission
    private var usesRTC = false
    private var duplex = false
    private let interactionFactory: @MainActor (LiveInteractionSession) -> LiveInteractionsClient
    private let sessionFactory: @MainActor () -> BidiVoiceSession
    /// The profile the session asks for. Nil means "whatever the backend calls
    /// default", which is only resolved to a name once the token comes back.
    private let requestedProfileID: String?
    /// The profile the session actually runs under, known from the token. The
    /// transcript is filed under it so reopening the conversation in text lands on
    /// the profile that holds its history.
    private var resolvedProfileID: String?
    /// The backend's id for this call, from the token. Nil until the token
    /// arrives, or against a server that predates it.
    private(set) var voiceSessionID: String?
    /// Filled in as the call goes and saved with the transcript.
    private var outcome = VoiceSessionOutcome()
    /// Whether the assistant has said anything in the current turn, so an
    /// interruption marks its line and not the previous turn's.
    private var turnHasAssistantTranscript = false
    private let reportError: @MainActor (Error) -> Void
    private let sessionTimeoutOverride: Duration?
    private let diagnostics: VoiceConnectionDiagnostics
    private var startupStage = "permission"
    private let connectionTimeout: Duration
    private(set) var connectionTimeoutTask: Task<Void, Never>?

    private var session: VoiceLiveSession?
    private var eventTask: Task<Void, Never>?
    private var audioPumpTask: Task<Void, Never>?
    private var timeoutTask: Task<Void, Never>?
    private var toolTasks: [String: Task<Void, Never>] = [:]
    private var toolExecutionTail: Task<Void, Never>?
    private var audioOut: AsyncStream<Data>.Continuation?
    private var didStart = false
    private var didPersist = false
    /// When the assistant's current reply started playing, so an interruption
    /// can be told apart as a real barge-in or the model hearing itself.
    private var assistantSpeechStartedAt: ContinuousClock.Instant?
    /// When the session's first reply started playing, which is when the echo
    /// canceller first had anything to converge on.
    private var firstPlaybackAt: ContinuousClock.Instant?
    /// When tool results last went back to Gemini, until it next speaks or asks
    /// for another tool. The gap is the model's own silence, which is invisible
    /// to the backend and indistinguishable from a dropped call on the user's end.
    private var toolResultsSentAt: ContinuousClock.Instant?
    private var toolTranscriptEntries: [VoiceTranscriptEntry] = []
    /// When the silence the user hears was last broken -- by assistant speech,
    /// by the user speaking, or by a reminder already sent. The model has no
    /// clock, so this is what decides whether its next tool result should carry
    /// one; see ``voiceReminder``.
    private var silenceBrokenAt = ContinuousClock.now
    /// The key and threshold the backend served with the token, or nil when it
    /// served neither and its instruction therefore asks for no reminder.
    private var voiceReminder: (key: String, afterSeconds: Int)?
    private var interruptionCount = 0
    /// Whether any assistant audio arrived since the last turnComplete.
    private var turnProducedAudio = false
    private var activityDetectionProfile = "default"
    private let preferCarAudioVAD: Bool
    private let playConnectChime: Bool

    var pendingToolCallIDs: Set<String> {
        Set(toolTasks.keys)
    }

    /// The model is busy on something other than the user: a tool call is
    /// running, or it has the results and has not ended its turn. Only Gemini's
    /// turnComplete says it is waiting for the user again.
    var isWorking: Bool {
        !toolTasks.isEmpty || isAwaitingModelTurn
    }

    init(
        tokenProvider: VoiceTokenProviding,
        toolExecutor: VoiceToolExecuting,
        transcriptStore: VoiceTranscriptStoring? = nil,
        audio: VoiceAudioIO = VoiceAudioEngine(),
        permission: VoiceMicrophonePermission = SystemMicrophonePermission(),
        profileID: String? = nil,
        preferCarAudioVAD: Bool = false,
        playConnectChime: Bool = true,
        interactionFactory: (@MainActor (LiveInteractionSession) -> LiveInteractionsClient)? = nil,
        sessionFactory: (@MainActor () -> BidiVoiceSession)? = nil,
        sessionTimeoutOverride: Duration? = nil,
        connectionTimeout: Duration = .seconds(30),
        diagnostics: VoiceConnectionDiagnostics = VoiceConnectionDiagnostics(),
        reportError: @escaping @MainActor (Error) -> Void = { _ in }
    ) {
        self.tokenProvider = tokenProvider
        toolRunner = VoiceToolRunner(executor: toolExecutor, profileID: profileID)
        self.transcriptStore = transcriptStore
        self.audio = audio
        self.permission = permission
        requestedProfileID = profileID
        resolvedProfileID = profileID
        self.preferCarAudioVAD = preferCarAudioVAD
        self.playConnectChime = playConnectChime
        self.diagnostics = diagnostics
        self.connectionTimeout = connectionTimeout
        self.interactionFactory = interactionFactory ?? { interaction in
            #if !os(watchOS)
            if interaction.effectiveTransport == .webrtc {
                return LiveInteractionsWebRTCClient(session: interaction, diagnostics: diagnostics)
            }
            #endif
            return LiveInteractionsWebSocketClient(session: interaction, diagnostics: diagnostics)
        }
        self.sessionFactory = sessionFactory ?? { GeminiLiveClient(diagnostics: diagnostics) }
        self.sessionTimeoutOverride = sessionTimeoutOverride
        self.reportError = reportError
        audio.onInputLevel = { [weak self] level in
            Task { @MainActor in
                guard let self else { return }
                self.inputLevel = level
                self.lastInputLevelAt = Date()
            }
        }
        audio.onEngineFailure = { [weak self] error in
            Task { @MainActor in
                self?.fail(error)
            }
        }
        audio.onPlaybackFinished = { [weak self] in
            Task { @MainActor in
                // A reply that began after this was posted is still playing.
                guard let self, !self.duplex, !self.audio.isDucked else { return }
                self.isAssistantSpeaking = false
            }
        }
        audio.onDiagnostic = { [diagnostics] event, fields, error in
            diagnostics.record(event, fields: fields, error: error)
        }
    }

    /// Whether the session has reached a terminal phase.
    var isTerminal: Bool {
        switch phase {
        case .finished, .failed, .permissionDenied:
            true
        default:
            false
        }
    }

    var hasRecentInputLevel: Bool {
        guard let lastInputLevelAt else { return false }
        return Date().timeIntervalSince(lastInputLevelAt) < 2
    }

    /// Begin the session. Safe to call once; subsequent calls are ignored.
    ///
    /// Each `await` is followed by an `isTerminal` check: the user can dismiss the
    /// screen (calling ``end()``) while we are suspended — most likely while the
    /// system microphone-permission prompt is up — and a closed screen must not go
    /// on to open a network session or the microphone in the background.
    func start() async {
        guard !didStart, !isTerminal else { return }
        didStart = true
        diagnostics.record("permission_start")
        Task { await ErrorReporter.shared.flushPersisted() }

        phase = .requestingPermission
        let granted = await permission.requestAccess()
        guard !isTerminal else { return }
        guard granted else {
            diagnostics.record("permission_denied")
            phase = .permissionDenied
            return
        }

        phase = .connecting
        startupStage = "token"
        diagnostics.record("token_start")
        connectionTimeoutTask = Task { [weak self, connectionTimeout] in
            try? await Task.sleep(for: connectionTimeout)
            guard !Task.isCancelled else { return }
            self?.fail(VoiceConnectionTimeout())
        }
        do {
            let config = try await tokenProvider.fetchVoiceConfig()
            guard !isTerminal else { return }
            if config?.apiMode == .interactions {
                let vad = preferCarAudioVAD || audio.routeSnapshot.isCarAudio ? "car" : "default"
                let interaction: LiveInteractionSession?
                do {
                    interaction = try await tokenProvider.fetchLiveInteraction(
                        profileID: requestedProfileID, model: nil, vadProfile: vad
                    )
                } catch ChatAPIError.server(404, _, _) {
                    // A rolling deployment may serve status and creation from different versions.
                    diagnostics.record("interaction_unavailable")
                    interaction = nil
                }
                if let interaction {
                    guard !isTerminal else { return }
                    activityDetectionProfile = vad
                    duplex = interaction.isDuplex
                    usesRTC = interaction.effectiveTransport == .webrtc
                    diagnostics.setVoiceSessionID(interaction.voiceSessionID)
                    diagnostics.record("interaction_received", fields: [
                        "transport": interaction.effectiveTransport.rawValue,
                        "duplex": String(duplex), "vad_profile": vad
                    ])
                    let client = interactionFactory(interaction)
                    try await prepare(client, metadata: interaction)
                    guard !isTerminal else { return }
                    client.connect()
                    return
                }
            }
            guard !isTerminal else { return }
            let token = try await tokenProvider.fetchEphemeralToken(profileID: requestedProfileID)
            guard !isTerminal else { return }
            diagnostics.setVoiceSessionID(token.voiceSessionID)
            diagnostics.record("token_received", fields: ["function_count": String(token.tools.reduce(0) {
                $0 + ($1["functionDeclarations"]?.arrayValue?.count ?? 0)
            })])
            let client = sessionFactory()
            try await prepare(client, metadata: token)
            guard !isTerminal else { return }
            let detection = selectActivityDetection(config: token.config, route: audio.routeSnapshot)
            try await client.connect(token: token, activityDetection: detection)
            if isTerminal { client.close() }
        } catch {
            fail(error)
        }
    }

    private func prepare(_ session: VoiceLiveSession, metadata token: VoiceSessionMetadata) async throws {
        // A server that predates `profile_id` reports none; it resolves the
        // requested profile the same way we asked for it, so keep that.
        resolvedProfileID = token.profileID ?? requestedProfileID
        toolRunner.profileID = resolvedProfileID
        voiceSessionID = token.voiceSessionID
        toolRunner.voiceSessionID = token.voiceSessionID
        if let key = token.voiceReminderKey, let afterSeconds = token.voiceReminderAfterSeconds {
            voiceReminder = (key: key, afterSeconds: afterSeconds)
        } else {
            voiceReminder = nil
        }
        silenceBrokenAt = .now

        self.session = session
        session.setMuted(isMuted)
        startEventLoop(session: session)
        startTimeout(config: token.config)
        startupStage = "audio"
        diagnostics.record("audio_start")
        if usesRTC {
            try await audio.activateForWebRTC()
        } else {
            audio.setDuplex(duplex)
            try await audio.start()
        }
        guard !isTerminal else {
            audio.stop()
            session.close()
            return
        }
        diagnostics.record("audio_ready", fields: audio.routeSnapshot.telemetryFields)
        startupStage = "setup"
    }

    /// A car's microphone hears the assistant through the cabin speakers, which
    /// default sensitivity takes for the user interrupting, so car audio gets
    /// its own block. The choice and anything in it that cannot be honoured are
    /// recorded, the latter as failures.
    private func selectActivityDetection(
        config: VoiceLiveConfig,
        route: VoiceAudioRouteSnapshot
    ) -> VoiceActivityDetectionConfig {
        let useCarAudioVAD = preferCarAudioVAD || route.isCarAudio
        let selected = useCarAudioVAD ? config.carAudioActivityDetection : config.activityDetection
        activityDetectionProfile = useCarAudioVAD ? "car_audio" : "default"
        let (wire, issues) = GeminiLiveCodec.automaticActivityDetection(for: selected)
        var fields = ["vad_profile": activityDetectionProfile]
        for (key, value) in wire {
            switch value {
            case .string(let text): fields["vad_\(key)"] = text
            case .number(let number): fields["vad_\(key)"] = String(Int(number))
            default: break
            }
        }
        diagnostics.record("vad_selected", fields: fields)
        for issue in issues {
            diagnostics.record("vad_config_invalid", fields: [
                "vad_profile": activityDetectionProfile,
                "issue": issue.telemetryName,
            ], error: issue)
        }
        return selected
    }

    /// Fields every terminal breadcrumb carries, so one record summarises how
    /// often the session was cut off.
    private var sessionSummaryFields: [String: String] {
        ["stage": startupStage, "interruption_count": String(interruptionCount), "vad_profile": activityDetectionProfile]
    }

    func callAudioActive(_ active: Bool) {
        session?.setAudioActive(active)
    }

    /// End the session at the user's request.
    func end() {
        guard !isTerminal else { return }
        outcome.endReason = outcome.endReason ?? "client_ended"
        diagnostics.record("ended", fields: sessionSummaryFields)
        phase = .finished
        teardown()
    }

    // MARK: - Event handling

    private func startEventLoop(session: VoiceLiveSession) {
        eventTask = Task { [weak self] in
            for await event in session.events {
                self?.handle(event, session: session)
            }
            self?.handleDisconnect(session: session)
        }
    }

    private func handle(_ event: GeminiLiveServerEvent, session: VoiceLiveSession) {
        switch event {
        case .interactionCompleted, .interactionCancelled:
            break // The client finishes the stream after the acknowledgement.
        case let .caption(caption):
            if let speaker = transcript.apply(caption) {
                silenceBrokenAt = .now
                if speaker == .assistant {
                    turnHasAssistantTranscript = true
                    turnProducedAudio = true
                    if duplex { isAwaitingModelTurn = false }
                    toolResultsSentAt = nil
                }
            }
            if usesRTC || duplex { isAssistantSpeaking = transcript.modelCaptionActive }
        case .setupComplete:
            if phase == .connecting {
                phase = .active
                connectionTimeoutTask?.cancel()
                connectionTimeoutTask = nil
                startupStage = "active"
                diagnostics.record("setup_complete")
                if playConnectChime {
                    audio.playCue(VoiceAudioCue.connectedChimePCM24k)
                }
                // The Live API is ready; begin forwarding captured microphone audio.
                if !usesRTC { startAudioPump(session: session) }
            }
        case let .sessionInfo(geminiSessionID, modelVersion):
            outcome.geminiSessionID = geminiSessionID
            outcome.reportedModelVersion = modelVersion
            var fields: [String: String] = [:]
            fields["gemini_session_id"] = geminiSessionID
            fields["model_version"] = modelVersion
            diagnostics.record("session_info", fields: fields)
        case let .audio(data):
            // Duplex also emits PCM during silence. Only final captions
            // represent speech for the reminder and CarPlay indicators.
            if duplex {
                audio.enqueue(data)
                return
            }
            if let toolResultsSentAt {
                diagnostics.record("audio_after_tool_results", fields: [
                    "silence_ms": Self.milliseconds(since: toolResultsSentAt)
                ])
                self.toolResultsSentAt = nil
            }
            silenceBrokenAt = .now
            turnProducedAudio = true
            audio.enqueue(data)
            let isPlaying = audio.isDucked
            if isPlaying, !isAssistantSpeaking {
                assistantSpeechStartedAt = .now
                firstPlaybackAt = firstPlaybackAt ?? .now
            }
            isAssistantSpeaking = isPlaying
        case let .outputTranscription(text):
            turnHasAssistantTranscript = true
            transcript.appendAssistant(text)
        case let .inputTranscription(text):
            // While the user is talking there is no dead air to apologise for.
            silenceBrokenAt = .now
            transcript.appendUser(text)
        case let .turnComplete(reason, waitingForInput, interactionStatus):
            // Gemini generates faster than it plays, so this arrives while the
            // reply is still coming out of the speaker. Playback ending clears
            // isAssistantSpeaking.
            recordTurnEnd(
                "turn_complete",
                reason: reason,
                waitingForInput: waitingForInput,
                interactionStatus: interactionStatus
            )
        case let .interactionStatus(status):
            if duplex && status == "IN_PROGRESS" { return }
            if Self.isActiveInteractionStatus(status) {
                isAwaitingModelTurn = true
                diagnostics.record("interaction_status", fields: ["interaction_status": status])
            } else if status == "IDLE" {
                recordTurnEnd("interaction_idle", reason: nil, waitingForInput: false, interactionStatus: status)
            }
        case .waitingForInput:
            recordTurnEnd("waiting_for_input", reason: nil, waitingForInput: true, interactionStatus: nil)
        case .generationComplete:
            break
        case .interrupted:
            recordInterruption()
            isAssistantSpeaking = false
            audio.flushPlayback()
        case let .toolCall(calls):
            handleToolCalls(calls, session: session)
        case let .toolCallCancellation(ids):
            cancelToolCalls(ids)
        case let .goAway(timeLeft):
            // goAway warns that the server will close soon; it is not the close
            // itself. Let the in-flight turn finish — the subsequent socket close
            // drives teardown via handleDisconnect — rather than cutting it short.
            outcome.goAwayTimeLeft = timeLeft.map { String($0.prefix(64)) }
            var fields = sessionSummaryFields
            fields["time_left"] = outcome.goAwayTimeLeft
            diagnostics.record("go_away", fields: fields)
        }
    }

    private func recordInterruption() {
        interruptionCount += 1
        // The partial line itself goes to the saved transcript, not telemetry,
        // which never carries spoken words.
        let partialChars = turnHasAssistantTranscript ? transcript.markLatestAssistantInterrupted() : nil
        turnHasAssistantTranscript = false
        var fields = [
            "interruption_index": String(interruptionCount),
            "vad_profile": activityDetectionProfile,
            "assistant_was_speaking": String(isAssistantSpeaking),
            "mic_ducked": String(audio.isDucked),
        ]
        if isAssistantSpeaking, let assistantSpeechStartedAt {
            let elapsed = ContinuousClock.now - assistantSpeechStartedAt
            fields["assistant_speech_ms"] = String(Int(elapsed / .milliseconds(1)))
        }
        if let firstPlaybackAt {
            fields["since_first_playback_ms"] = Self.milliseconds(since: firstPlaybackAt)
        }
        fields["partial_transcript_chars"] = partialChars.map { String($0) } ?? "0"
        diagnostics.record("interrupted", fields: fields.merging(audio.routeSnapshot.telemetryFields) { current, _ in current })
    }

    private static func isActiveInteractionStatus(_ status: String?) -> Bool {
        status == "IN_PROGRESS" || status == "REQUIRES_ACTION"
    }

    /// The model ended a turn. When Gemini 4 Live reports an active
    /// `interactionStatus` (`IN_PROGRESS` or `REQUIRES_ACTION`, e.g. after
    /// speaking a filler while background thinking or NON_BLOCKING tools run),
    /// the interaction stays active (`isAwaitingModelTurn = true`) and
    /// `toolResultsSentAt` is kept until `IDLE` arrives. Otherwise the turn's
    /// state is retired and recorded; `silent_after_tool_results` marks a turn
    /// that took tool results and ended without a word or another tool call.
    private func recordTurnEnd(
        _ event: String,
        reason: String?,
        waitingForInput: Bool,
        interactionStatus: String?
    ) {
        let stillInProgress = Self.isActiveInteractionStatus(interactionStatus)
        var fields = [
            "produced_audio": String(turnProducedAudio),
            "after_tool_results": String(isAwaitingModelTurn),
            "waiting_for_input": String(waitingForInput),
        ]
        if let reason {
            fields["turn_complete_reason"] = reason
        }
        if let interactionStatus {
            fields["interaction_status"] = interactionStatus
        }
        if !stillInProgress, let toolResultsSentAt {
            fields["silent_after_tool_results"] = "true"
            fields["since_tool_results_ms"] = Self.milliseconds(since: toolResultsSentAt)
        }
        diagnostics.record(event, fields: fields)
        turnProducedAudio = false
        turnHasAssistantTranscript = false
        if stillInProgress {
            isAwaitingModelTurn = true
        } else {
            toolResultsSentAt = nil
            isAwaitingModelTurn = false
        }
    }

    private static func milliseconds(since instant: ContinuousClock.Instant) -> String {
        String(Int((ContinuousClock.now - instant) / .milliseconds(1)))
    }

    /// Tool names only. `call_tool`'s target is named in its `name` argument;
    /// any other tool's `name` argument is user content, and nothing else from
    /// the arguments is recorded.
    private static func toolNames(_ calls: [GeminiFunctionCall]) -> String {
        calls.map { call in
            if call.name == "call_tool", case .string(let inner) = call.args["name"], inner.count <= 64 {
                return "\(call.name):\(inner)"
            }
            return call.name
        }.joined(separator: ",")
    }

    private func recordToolEvent(_ event: String, call: GeminiFunctionCall, callID: String, fields: [String: String] = [:]) {
        var details = fields
        details["call_id"] = String(callID.prefix(100))
        details["tool_name"] = String(call.name.prefix(64))
        if call.name == "call_tool", case .string(let target) = call.args["name"], target.count <= 64 {
            details["target_tool"] = target
        }
        diagnostics.record(event, fields: details)
    }

    /// Tells the model, on its way back from a tool, that its silence has run
    /// long enough to owe the user another word.
    ///
    /// A tool result is the one channel that reaches a model already waiting on
    /// one, so this is where the verdict is delivered. The reminder rides on the
    /// first result only, so a batch of calls does not repeat it once per call,
    /// and it is added beside the payload rather than replacing it.
    private func applyingSilenceReminder(
        to responses: [GeminiFunctionResponse]
    ) -> [GeminiFunctionResponse] {
        guard let voiceReminder, let first = responses.first,
              case .object(var payload) = first.response
        else {
            return responses
        }
        let silentFor = Int((ContinuousClock.now - silenceBrokenAt) / .seconds(1))
        guard silentFor >= voiceReminder.afterSeconds else { return responses }
        // Re-arm from here rather than from the assistant's next word: if it
        // ignores the reminder, the user is owed another one an interval later.
        silenceBrokenAt = .now
        payload[voiceReminder.key] = .string(
            "You have been silent for about \(silentFor) seconds. Say a few words "
                + "to the user so they know you are still working, then carry on."
        )
        var updated = responses
        updated[0] = GeminiFunctionResponse(id: first.id, name: first.name, response: .object(payload))
        return updated
    }

    private func handleToolCalls(_ calls: [GeminiFunctionCall], session: VoiceLiveSession) {
        guard !calls.isEmpty else { return }
        transcript.breakCoalescing()
        let keys = calls.map { $0.id ?? UUID().uuidString }
        for (call, key) in zip(calls, keys) {
            recordToolEvent("tool_call_proposed", call: call, callID: key)
            toolTranscriptEntries.append(VoiceTranscriptEntry(
                speaker: .toolCall, text: "", toolCallID: key,
                toolName: call.name, toolArguments: call.args
            ))
        }
        let previousTask = toolExecutionTail
        let receivedAt = ContinuousClock.now
        var receivedFields = [
            "call_count": String(calls.count),
            "tools": Self.toolNames(calls),
            // A finished batch leaves `toolExecutionTail` set; only a batch still
            // holding entries in `toolTasks` actually delays this one.
            "queued_behind_batch": String(!toolTasks.isEmpty),
        ]
        if let toolResultsSentAt {
            receivedFields["since_tool_results_ms"] = Self.milliseconds(since: toolResultsSentAt)
            self.toolResultsSentAt = nil
        }
        diagnostics.record("tool_call_received", fields: receivedFields)
        let task = Task { [weak self] in
            guard let self else { return }
            defer {
                for key in keys {
                    self.toolTasks[key] = nil
                }
            }
            await previousTask?.value
            guard !Task.isCancelled else { return }
            let startedAt = ContinuousClock.now
            var responses: [GeminiFunctionResponse] = []
            for (call, key) in zip(calls, keys) {
                guard !Task.isCancelled else { return }
                self.recordToolEvent("tool_call_execution_started", call: call, callID: key)
                let callStartedAt = ContinuousClock.now
                let response = await self.toolRunner.run([call])[0]
                responses.append(response)
                self.toolTranscriptEntries.append(VoiceTranscriptEntry(
                    speaker: .tool, text: response.response.jsonString,
                    toolCallID: key, toolName: call.name
                ))
                self.recordToolEvent(
                    response.response["error"] == nil ? "tool_call_succeeded" : "tool_call_failed",
                    call: call,
                    callID: key,
                    fields: ["execution_ms": Self.milliseconds(since: callStartedAt)]
                )
            }
            guard !Task.isCancelled else { return }
            var fields = [
                "call_count": String(responses.count),
                "error_count": String(responses.filter { $0.response["error"] != nil }.count),
                "queue_ms": String(Int((startedAt - receivedAt) / .milliseconds(1))),
                "execution_ms": Self.milliseconds(since: startedAt),
            ]
            let outgoing = self.applyingSilenceReminder(to: responses)
            // Before the send, not after: Gemini can answer and end its turn
            // while the send is still suspended, and that end must not be
            // overwritten when the send resumes.
            self.toolResultsSentAt = .now
            self.isAwaitingModelTurn = true
            do {
                try await session.sendToolResponses(outgoing)
            } catch {
                // Hanging up cancels this task and closes the socket under it;
                // that is an ordinary end, not a failure to report.
                guard !Task.isCancelled, !self.isTerminal else { return }
                // Gemini waits on these results; without them the conversation
                // goes silent for good, so end it visibly instead.
                fields["stage"] = "tool_response"
                self.diagnostics.record("tool_results_send_failed", fields: fields, error: error)
                self.fail(error)
                return
            }
            self.diagnostics.record("tool_results_sent", fields: fields)
        }
        // A Gemini tool-call event is one ordered batch. Map every call ID to
        // the shared task so cancelling any member suppresses the whole batch
        // before a response can leak stale session taint.
        for key in keys {
            toolTasks[key] = task
        }
        toolExecutionTail = task
    }

    private func cancelToolCalls(_ ids: [String]) {
        diagnostics.record("tool_call_cancelled", fields: [
            "call_count": String(ids.count),
            "pending_count": String(ids.filter { toolTasks[$0] != nil }.count),
        ])
        for id in ids {
            toolTasks[id]?.cancel()
            toolTasks[id] = nil
        }
    }

    private func handleDisconnect(session: VoiceLiveSession) {
        guard !isTerminal else { return }
        if let error = session.lastError {
            fail(error)
        } else {
            outcome.endReason = "server_closed"
            diagnostics.record("disconnected", fields: sessionSummaryFields)
            phase = .finished
            teardown()
        }
    }

    // MARK: - Audio plumbing

    private func startAudioPump(session: VoiceLiveSession) {
        let (stream, continuation) = AsyncStream.makeStream(of: Data.self)
        audioOut = continuation
        // Captured on an audio thread; the stream preserves ordering so chunks are
        // sent in capture order by the single consumer below.
        audio.onCapturedAudio = { data in
            continuation.yield(data)
        }
        audioPumpTask = Task {
            for await chunk in stream {
                try? await session.sendAudio(chunk)
            }
        }
    }

    private func startTimeout(config: VoiceLiveConfig) {
        let duration = sessionTimeoutOverride
            ?? .seconds(max(1, config.maxSessionMinutes) * 60)
        timeoutTask = Task { [weak self] in
            try? await Task.sleep(for: duration)
            guard !Task.isCancelled else { return }
            self?.diagnostics.record("session_timeout", fields: ["stage": self?.startupStage ?? "unknown"])
            self?.outcome.endReason = "session_timeout"
            self?.end()
        }
    }

    // MARK: - Teardown

    private func fail(_ error: Error) {
        guard !isTerminal else { return }
        var fields = sessionSummaryFields
        fields["failure_kind"] = error is VoiceConnectionTimeout ? "startup_timeout" : "operation"
        outcome.endReason = error is VoiceConnectionTimeout ? "startup_timeout" : "failed"
        diagnostics.record("failed", fields: fields, error: error)
        reportError(error)
        phase = .failed(error.localizedDescription)
        teardown()
    }

    /// Persist the conversation transcript as its own conversation, once, on the
    /// first terminal transition. The save runs after the screen is dismissed, so
    /// a failure can't be shown inline — it is reported so the only copy of the
    /// transcript isn't lost without a trace.
    private func persistTranscriptIfNeeded() {
        guard !didPersist, (!transcript.isEmpty || !toolTranscriptEntries.isEmpty), let transcriptStore else { return }
        didPersist = true
        let turns = (transcript.entries + toolTranscriptEntries)
            .sorted { $0.timestamp < $1.timestamp }
        let diagnostics = diagnostics
        let reportError = reportError
        let profileID = resolvedProfileID
        let conversationID = toolRunner.conversationID
        let voiceSessionID = voiceSessionID
        let outcome = outcome
        Task {
            do {
                _ = try await transcriptStore.saveVoiceSession(
                    turns: turns,
                    conversationID: conversationID,
                    profileID: profileID,
                    voiceSessionID: voiceSessionID,
                    outcome: outcome
                )
            } catch {
                diagnostics.record("transcript_save_failed", error: error)
                reportError(error)
            }
        }
    }

    private func teardown() {
        connectionTimeoutTask?.cancel()
        connectionTimeoutTask = nil
        persistTranscriptIfNeeded()
        isAssistantSpeaking = false
        isAwaitingModelTurn = false
        inputLevel = 0
        lastInputLevelAt = nil
        for task in toolTasks.values {
            task.cancel()
        }
        toolTasks.removeAll()
        toolExecutionTail?.cancel()
        toolExecutionTail = nil
        timeoutTask?.cancel()
        timeoutTask = nil
        audio.onCapturedAudio = nil
        audio.onInputLevel = nil
        audio.onEngineFailure = nil
        audio.onPlaybackFinished = nil
        audio.onDiagnostic = nil
        toolResultsSentAt = nil
        audioOut?.finish()
        audioOut = nil
        audioPumpTask?.cancel()
        audioPumpTask = nil
        session?.close()
        audio.stop()
        session = nil
        eventTask?.cancel()
        eventTask = nil
    }
}

private struct VoiceConnectionTimeout: LocalizedError {
    var errorDescription: String? {
        "Voice connection timed out. Please try again."
    }
}
