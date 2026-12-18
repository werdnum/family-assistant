#if !os(watchOS)
import AVFoundation
import Foundation
import WebRTC

@MainActor
final class LiveInteractionsWebRTCClient: LiveInteractionsClient {
    init(session: LiveInteractionSession, diagnostics: VoiceConnectionDiagnostics? = nil,
         peer: LiveInteractionTransport? = nil) {
        super.init(session: session, transport: peer ?? InteractionPeer(diagnostics: diagnostics),
                   ownsAudio: true, diagnostics: diagnostics)
    }
}

@MainActor
private final class InteractionPeer: LiveInteractionTransport {
    private let diagnostics: VoiceConnectionDiagnostics?
    private lazy var factory = RTCPeerConnectionFactory()
    private let constraints = RTCMediaConstraints(mandatoryConstraints: nil, optionalConstraints: nil)
    private lazy var microphone = factory.audioTrack(with: factory.audioSource(with: constraints), trackId: "mic")
    private var connection: RTCPeerConnection?
    private var channel: RTCDataChannel?
    private var delegate: PeerEvents?
    private var iterator: AsyncThrowingStream<Data, Error>.Iterator?
    private var audioActive = false
    private var muted = false

    init(diagnostics: VoiceConnectionDiagnostics?) {
        self.diagnostics = diagnostics
    }

    private var audioAllowed = true

    func setAudioActive(_ active: Bool) {
        audioAllowed = active
        guard connection != nil else { return }
        if active { startAudio() } else { stopAudio() }
    }

    private func startAudio() {
        if !audioActive {
            let audio = RTCAudioSession.sharedInstance()
            let av = AVAudioSession.sharedInstance()
            let config = RTCAudioSessionConfiguration.webRTC()
            config.categoryOptions = av.categoryOptions
            RTCAudioSessionConfiguration.setWebRTC(config)
            audio.audioSessionDidActivate(av)
            audio.isAudioEnabled = true
            audioActive = true
        }
        microphone.isEnabled = !muted
    }

    func open(_ session: LiveInteractionSession) async throws {
        RTCAudioSession.sharedInstance().useManualAudio = true
        if audioAllowed { startAudio() }
        else { microphone.isEnabled = false }
        let config = RTCConfiguration()
        config.sdpSemantics = .unifiedPlan
        let delegate = PeerEvents(diagnostics: diagnostics)
        self.delegate = delegate
        iterator = delegate.messages.makeAsyncIterator()
        guard let peer = factory.peerConnection(with: config, constraints: constraints, delegate: delegate) else {
            throw GeminiLiveError.notConnected
        }
        connection = peer
        let audio = RTCRtpTransceiverInit()
        audio.direction = .sendRecv
        let options = RTCDataChannelConfiguration()
        options.isOrdered = true
        guard peer.addTransceiver(with: microphone, init: audio) != nil,
              let events = peer.dataChannel(forLabel: "events", configuration: options) else {
            throw GeminiLiveError.notConnected
        }
        channel = events
        events.delegate = delegate
        let offer = try await peer.offer(for: constraints)
        try Task.checkCancellation()
        try await peer.setLocalDescription(offer)
        let deadline = ContinuousClock.now + .seconds(4)
        while peer.iceGatheringState != .complete && ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(25))
        }
        try Task.checkCancellation()
        guard let local = peer.localDescription else { throw GeminiLiveError.notConnected }
        diagnostics?.record("webrtc_offer", fields: ["ice_complete": String(peer.iceGatheringState == .complete)])
        var request = try URLRequest(url: session.endpoint(for: .webrtc), timeoutInterval: 15)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(["offer_sdp": local.sdp])
        let (data, response) = try await URLSession.shared.dataExpectingJSON(
            for: request, authWallError: LiveInteractionError.rejected
        )
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        guard (200..<300).contains(status) else {
            diagnostics?.record("webrtc_rejected", fields: ["http_status": String(status)])
            throw LiveInteractionError.signaling(status)
        }
        struct Answer: Decodable { let answer_sdp: String }
        let answer = try JSONDecoder().decode(Answer.self, from: data)
        try Task.checkCancellation()
        try await peer.setRemoteDescription(RTCSessionDescription(type: .answer, sdp: answer.answer_sdp))
        diagnostics?.record("webrtc_answer_applied")
    }

    func receive() async throws -> Data? {
        var current = iterator
        let message = try await current?.next()
        iterator = current
        return message
    }

    func send(_ message: String) async throws {
        guard let channel, channel.readyState == .open,
              channel.sendData(RTCDataBuffer(data: Data(message.utf8), isBinary: false)) else {
            throw GeminiLiveError.notConnected
        }
    }

    func setMuted(_ muted: Bool) {
        self.muted = muted
        if audioActive { microphone.isEnabled = !muted }
    }

    func stopAudio() {
        guard audioActive else { return }
        audioActive = false
        microphone.isEnabled = false
        let audio = RTCAudioSession.sharedInstance()
        audio.isAudioEnabled = false
        audio.audioSessionDidDeactivate(AVAudioSession.sharedInstance())
    }

    func detach() {
        delegate?.finish()
        channel?.delegate = nil
        channel?.close()
        connection?.delegate = nil
        connection?.close()
        channel = nil
        connection = nil
        delegate = nil
    }
}

/// WebRTC calls its delegates on the signaling thread. A separate stream per
/// peer prevents a late close callback from ending a replacement connection.
private final class PeerEvents: NSObject, RTCPeerConnectionDelegate, RTCDataChannelDelegate {
    let messages: AsyncThrowingStream<Data, Error>
    private let continuation: AsyncThrowingStream<Data, Error>.Continuation
    private let diagnostics: VoiceConnectionDiagnostics?

    init(diagnostics: VoiceConnectionDiagnostics?) {
        self.diagnostics = diagnostics
        (messages, continuation) = AsyncThrowingStream.makeStream()
    }

    func finish() { continuation.finish() }

    func dataChannelDidChangeState(_ channel: RTCDataChannel) {
        switch channel.readyState {
        case .open: diagnostics?.record("webrtc_channel_open")
        case .closed: finish()
        default: break
        }
    }

    func dataChannel(_: RTCDataChannel, didReceiveMessageWith buffer: RTCDataBuffer) {
        continuation.yield(buffer.data)
    }

    func peerConnection(_: RTCPeerConnection, didChange state: RTCIceConnectionState) {
        diagnostics?.record("webrtc_ice", fields: ["state": String(state.rawValue)])
        if state == .failed || state == .closed { finish() }
    }

    func peerConnection(_: RTCPeerConnection, didChange _: RTCSignalingState) {}
    func peerConnection(_: RTCPeerConnection, didAdd _: RTCMediaStream) {}
    func peerConnection(_: RTCPeerConnection, didRemove _: RTCMediaStream) {}
    func peerConnectionShouldNegotiate(_: RTCPeerConnection) {}
    func peerConnection(_: RTCPeerConnection, didChange _: RTCIceGatheringState) {}
    func peerConnection(_: RTCPeerConnection, didGenerate _: RTCIceCandidate) {}
    func peerConnection(_: RTCPeerConnection, didRemove _: [RTCIceCandidate]) {}
    // Google may deliver inbound events on its own channel with the same label.
    // Retain it for the lifetime of this peer, alongside the outbound channel.
    private var remoteChannel: RTCDataChannel?

    func peerConnection(_: RTCPeerConnection, didOpen channel: RTCDataChannel) {
        guard channel.label == "events" else { return }
        diagnostics?.record("webrtc_remote_channel")
        remoteChannel = channel
        channel.delegate = self
    }
}
#endif
