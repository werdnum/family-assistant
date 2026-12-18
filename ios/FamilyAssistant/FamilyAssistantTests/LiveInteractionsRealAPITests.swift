@testable import FamilyAssistant
import AVFoundation
import XCTest

@MainActor
final class LiveInteractionsRealAPITests: XCTestCase {
    func testWebSocketLive() async throws { try await exercise(.websocket, duplex: false) }
    func testWebSocketDuplex() async throws { try await exercise(.websocket, duplex: true) }
    func testWebRTCLive() async throws { try await exercise(.webrtc, duplex: false) }
    func testWebRTCDuplex() async throws { try await exercise(.webrtc, duplex: true) }

    private func exercise(_ transport: VoiceTransport, duplex: Bool) async throws {
        guard let key = ProcessInfo.processInfo.environment["GEMINI_API_KEY"], !key.isEmpty else {
            throw XCTSkip("GEMINI_API_KEY not set")
        }
        let model = duplex ? "gemini-live-duplex-1" : "gemini-live-1"
        let session = try await createSession(model: model, transport: transport, duplex: duplex, key: key)
        let recorder = VoiceDiagnosticRecorder()
        let client: LiveInteractionsClient
        let audio = AVAudioSession.sharedInstance()
        if transport == .webrtc {
            try audio.setCategory(.playAndRecord, mode: .voiceChat)
            try audio.setActive(true)
            client = LiveInteractionsWebRTCClient(session: session, diagnostics: recorder.diagnostics)
        } else {
            client = LiveInteractionsWebSocketClient(session: session, diagnostics: recorder.diagnostics)
        }
        defer {
            client.close()
            if transport == .webrtc { try? audio.setActive(false) }
        }
        client.setMuted(transport == .webrtc || duplex)
        let timeout = Task {
            try await Task.sleep(for: .seconds(40))
            XCTFail("Timed out waiting for Gemini media or events")
            client.close()
        }
        defer { timeout.cancel() }
        client.connect()
        var connected = false
        var completed = false
        var requestedEnd = false
        var audioBytes = 0
        var captions = 0
        var statuses = 0
        for await event in client.events {
            switch event {
            case .setupComplete:
                connected = true
                if !duplex {
                    if transport == .websocket {
                        try await client.sendAudio(Data(count: 3200))
                        try await client.endAudioStream()
                    }
                    try await client.sendText("Please say hello in English.")
                }
            case let .audio(pcm): audioBytes += pcm.count
            case let .caption(caption):
                if !caption.interim, caption.text?.isEmpty == false { captions += 1 }
            case .interactionStatus: statuses += 1
            case .interactionCompleted: completed = true
            default: break
            }
            let receivedOutput = transport == .webrtc
                ? (duplex ? statuses + captions > 0 : captions > 0)
                : audioBytes > 0 && captions > 0
            if connected && receivedOutput && !requestedEnd {
                requestedEnd = true
                client.close()
            }
        }
        let events = recorder.records.map { $0.0 }
        if transport == .webrtc {
            let gathered = recorder.records.first { $0.0 == "webrtc_offer" }?.1["ice_complete"] == "true"
            print("Live test ICE complete=\(gathered) answer=\(events.contains("webrtc_answer_applied")) channel=\(events.contains("webrtc_channel_open")) remoteChannel=\(events.contains("webrtc_remote_channel"))")
        }
        print("Live test \(model) \(transport.rawValue) connected=\(connected) pcmBytes=\(audioBytes) captions=\(captions) statuses=\(statuses) completed=\(completed)")
        if let error = client.lastError {
            XCTFail("\(error.localizedDescription) stages=\(events)")
        }
        if transport == .webrtc {
            XCTAssertTrue(events.contains("webrtc_channel_open"))
            XCTAssertTrue(events.contains("webrtc_answer_applied"))
        }
        XCTAssertTrue(connected)
        XCTAssertTrue(requestedEnd)
        XCTAssertTrue(completed)
    }

    private func createSession(model: String, transport: VoiceTransport, duplex: Bool, key: String) async throws -> LiveInteractionSession {
        func post(_ path: String, body: [String: Any]) async throws -> JSONValue {
            let url = URL(string: "https://generativelanguage.googleapis.com/v1beta/interactions" + path)!
            var request = URLRequest(url: url, timeoutInterval: 20)
            request.httpMethod = "POST"
            request.setValue(key, forHTTPHeaderField: "x-goog-api-key")
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try JSONSerialization.data(withJSONObject: body)
            let (data, response) = try await URLSession.shared.data(for: request)
            let status = (response as? HTTPURLResponse)?.statusCode ?? 0
            guard (200..<300).contains(status) else { throw LiveInteractionError.signaling(status) }
            return try JSONDecoder().decode(JSONValue.self, from: data)
        }
        let interaction = try await post("", body: [
            "model": model, "store": false,
            "system_instruction": "Greet the user first when the session begins. Immediately say hello in English.",
            "generation_config": ["thinking_level": "low", "speech_config": [["voice": "Fola", "language": "en-US"]]]
        ])
        let id = try XCTUnwrap(interaction["id"]?.stringValue)
        let token = try await post("/\(id)/auth_tokens", body: [:])
        return try LiveInteractionSession(
            interactionID: id, authToken: XCTUnwrap(token["auth_token"]?.stringValue),
            expiresAt: token["expires_at"]?.stringValue, model: model, apiVersion: "v1beta",
            transport: transport, isDuplex: duplex, config: JSONDecoder().decode(VoiceLiveConfig.self, from: Data("{}".utf8)),
            voiceReminderKey: nil, voiceReminderAfterSeconds: nil, voiceSessionID: nil, profileID: nil
        )
    }
}
