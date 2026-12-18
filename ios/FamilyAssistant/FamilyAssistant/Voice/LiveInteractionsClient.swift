import Foundation

/// One attachment at a time. Reopening keeps the interaction and credentials,
/// but allocates a new socket or peer and a new receive stream.
@MainActor
protocol LiveInteractionTransport: AnyObject {
    func open(_ session: LiveInteractionSession) async throws
    func receive() async throws -> Data?
    func send(_ message: String) async throws
    func setMuted(_ muted: Bool)
    func setAudioActive(_ active: Bool)
    func stopAudio()
    func detach()
}

extension LiveInteractionTransport {
    func setAudioActive(_: Bool) {}
}

@MainActor
class LiveInteractionsClient: VoiceLiveSession {
    let events: AsyncStream<GeminiLiveServerEvent>
    private let continuation: AsyncStream<GeminiLiveServerEvent>.Continuation
    private(set) var lastError: Error?
    private(set) var usage: JSONValue?
    private let session: LiveInteractionSession
    private let transport: LiveInteractionTransport
    private let diagnostics: VoiceConnectionDiagnostics?
    let ownsAudio: Bool
    private var receiveTask: Task<Void, Never>?
    private var deadline: Task<Void, Never>?
    private var keepalive: Task<Void, Never>?
    private var lastInput = ContinuousClock.now
    private var muted = false
    private var endOnConnect: LiveInteractionsCodec.Command?
    private var pendingResults: [GeminiFunctionResponse] = []
    private enum State { case initial, attaching, connected, ending, closed }
    private var state = State.initial

    init(session: LiveInteractionSession, transport: LiveInteractionTransport,
         ownsAudio: Bool, diagnostics: VoiceConnectionDiagnostics?) {
        self.session = session
        self.transport = transport
        self.ownsAudio = ownsAudio
        self.diagnostics = diagnostics
        (events, continuation) = AsyncStream.makeStream()
    }

    /// As with Bidi setup, consumers wait for setupComplete before sending input.
    func connect() {
        guard state == .initial else { return }
        state = .attaching
        receiveTask = Task { await run() }
    }

    private func run() async {
        do {
            attach: while state == .attaching {
                armDeadline(.seconds(30))
                try await transport.open(session)
                guard state == .attaching else { return }
                while let frame = try await transport.receive() {
                    for event in try LiveInteractionsCodec.decode(frame) {
                        guard state != .closed else { return }
                        if case .reconnect = event, state == .connected {
                            state = .attaching
                            keepalive?.cancel()
                            diagnostics?.record("interaction_reconnect")
                            transport.detach()
                            continue attach
                        }
                        try await handle(event)
                        if state == .closed { return }
                    }
                }
                throw LiveInteractionError.disconnected
            }
        } catch {
            fail(error)
        }
    }

    private func handle(_ event: LiveInteractionsCodec.Event) async throws {
        switch event {
        case .connected:
            guard state == .attaching else { return }
            deadline?.cancel()
            deadline = nil
            state = .connected
            if let endOnConnect {
                end(endOnConnect)
                return
            }
            diagnostics?.record("interaction_connected")
            if session.isDuplex && !ownsAudio { startKeepalive() }
            continuation.yield(.setupComplete)
            let results = pendingResults
            pendingResults.removeAll()
            try await sendToolResponses(results)
        case let .completed(stats):
            usage = stats ?? usage
            continuation.yield(.interactionCompleted)
            diagnostics?.record("interaction_completed")
            finish()
        case let .cancelled(stats):
            usage = stats ?? usage
            continuation.yield(.interactionCancelled)
            finish()
        case .error:
            // Never forward provider text or a URLSession error with its token-bearing URL.
            throw LiveInteractionError.rejected
        case let .status(status, stats):
            usage = stats ?? usage
            if status == "failed" { throw LiveInteractionError.rejected }
            if ["idle", "requires_action", "in_progress"].contains(status) {
                continuation.yield(.interactionStatus(status.uppercased()))
            }
        case let .usage(stats): usage = stats
        case let .audio(pcm):
            if !ownsAudio { continuation.yield(.audio(pcm)) }
        case let .transcript(caption): continuation.yield(.caption(caption))
        case .interrupted: continuation.yield(.interrupted)
        case let .function(call):
            if state == .connected { continuation.yield(.toolCall([call])) }
        case .audioStart, .audioStop, .reconnect: break
        }
    }

    private func startKeepalive() {
        lastInput = .now
        keepalive = Task { [weak self] in
            let silence = Data(count: 3200)
            while !Task.isCancelled {
                do { try await Task.sleep(for: .milliseconds(100)) } catch { return }
                guard let self, state == .connected else { return }
                if muted || ContinuousClock.now - lastInput >= .milliseconds(200) {
                    do { try await send(.audio(silence)) } catch { return }
                }
            }
        }
    }

    func sendAudio(_ pcm16: Data) async throws {
        guard !ownsAudio, !muted, state == .connected, !pcm16.isEmpty else { return }
        lastInput = .now
        try await send(.audio(pcm16))
    }

    func endAudioStream() async throws {
        guard !ownsAudio, !session.isDuplex, state == .connected else { return }
        try await send(.stop)
    }

    func setAudioActive(_ active: Bool) {
        guard state != .ending, state != .closed else { return }
        transport.setAudioActive(active)
    }

    func setMuted(_ value: Bool) {
        guard value != muted, state != .closed, state != .ending else { return }
        muted = value
        transport.setMuted(value)
        if value && !ownsAudio && !session.isDuplex {
            Task { if muted { try? await endAudioStream() } }
        }
    }

    func sendText(_ text: String) async throws {
        guard state == .connected, !session.isDuplex else { throw LiveInteractionError.rejected }
        try await send(.text(text))
    }

    func sendToolResponses(_ responses: [GeminiFunctionResponse]) async throws {
        for response in responses {
            if state == .attaching {
                pendingResults.append(response)
            } else {
                guard state == .connected else { throw GeminiLiveError.notConnected }
                try await send(.result(response))
            }
        }
    }

    private func send(_ command: LiveInteractionsCodec.Command) async throws {
        do {
            try await transport.send(LiveInteractionsCodec.encode(command))
        } catch {
            if !Task.isCancelled && state != .attaching { fail(error) }
            throw LiveInteractionError.disconnected
        }
    }

    func close() { end(.complete) }
    func cancel() { end(.cancel) }
    func disconnect() { end(.disconnect) }

    private func end(_ command: LiveInteractionsCodec.Command) {
        guard state != .ending, state != .closed else { return }
        // A hangup can race the response to an already-sent connect or SDP
        // offer. Leave only signaling alive to complete that attachment.
        if state == .attaching, deadline != nil {
            guard endOnConnect == nil else { return }
            endOnConnect = command
            transport.stopAudio()
            armDeadline(.seconds(5))
            return
        }
        guard state == .connected else {
            finish()
            return
        }
        state = .ending
        keepalive?.cancel()
        transport.stopAudio()
        // The UI may disappear immediately. Retain the receive loop for the
        // terminal acknowledgement, but bound the wait on a broken network.
        armDeadline(.seconds(5))
        Task {
            try? await send(command)
            if case .disconnect = command { finish() }
        }
    }

    private func armDeadline(_ duration: Duration) {
        deadline?.cancel()
        deadline = Task { [weak self] in
            do { try await Task.sleep(for: duration) } catch { return }
            self?.fail(LiveInteractionError.timeout)
        }
    }

    private func fail(_ error: Error) {
        guard state != .closed else { return }
        diagnostics?.record("interaction_failure", error: error)
        lastError = error as? LiveInteractionError ?? LiveInteractionError.disconnected
        finish()
    }

    private func finish() {
        guard state != .closed else { return }
        state = .closed
        keepalive?.cancel()
        deadline?.cancel()
        receiveTask?.cancel()
        receiveTask = nil
        transport.stopAudio()
        transport.detach()
        continuation.finish()
    }
}
