import Foundation

@MainActor
final class LiveInteractionsWebSocketClient: LiveInteractionsClient {
    init(session: LiveInteractionSession, diagnostics: VoiceConnectionDiagnostics? = nil,
         socketFactory: GeminiLiveClient.SocketFactory? = nil) {
        let socket = InteractionSocket(factory: socketFactory ?? {
            URLSessionGeminiLiveSocket(url: $0, diagnostics: diagnostics)
        })
        super.init(session: session, transport: socket, ownsAudio: false, diagnostics: diagnostics)
    }
}

@MainActor
private final class InteractionSocket: LiveInteractionTransport {
    let factory: GeminiLiveClient.SocketFactory
    private var socket: GeminiLiveSocket?

    init(factory: @escaping GeminiLiveClient.SocketFactory) { self.factory = factory }

    func open(_ session: LiveInteractionSession) async throws {
        socket = try factory(session.endpoint(for: .websocket))
        try await send(LiveInteractionsCodec.encode(.connect(session.interactionID)))
    }

    func receive() async throws -> Data? { try await socket?.receive() }

    func send(_ message: String) async throws {
        guard let socket else { throw GeminiLiveError.notConnected }
        try await socket.send(message)
    }

    func setMuted(_: Bool) {}
    func stopAudio() {}

    func detach() {
        socket?.close()
        socket = nil
    }
}
