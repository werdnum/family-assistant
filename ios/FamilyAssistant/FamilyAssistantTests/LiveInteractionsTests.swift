@testable import FamilyAssistant
import Foundation
import XCTest

func interactionFixture(_ transport: VoiceTransport, duplex: Bool = false) throws -> LiveInteractionSession {
    let data = Data("""
    {
      "interaction_id":"v1_test","auth_token":"auth_tokens/test","api_version":"v1beta",
      "transport":"\(transport.rawValue)","is_duplex":\(duplex),
      "model":"\(duplex ? "gemini-live-duplex-1" : "gemini-live-1")",
      "config":{"api_mode":"interactions","transport":"\(transport.rawValue)"},
      "voice_session_id":"session","profile_id":"resolved"
    }
    """.utf8)
    return try JSONDecoder().decode(LiveInteractionSession.self, from: data)
}

@MainActor
final class FakeInteractionPeer: LiveInteractionTransport {
    private var stream = AsyncStream<Data>.makeStream()
    private var iterator: AsyncStream<Data>.Iterator?
    var opens: [String] = []
    var sent: [String] = []
    var muted = false
    var stopped = false
    var detachCount = 0

    func open(_ session: LiveInteractionSession) async throws {
        opens.append(session.interactionID)
        stream = AsyncStream.makeStream()
        iterator = stream.stream.makeAsyncIterator()
        push(#"{"event_type":"interaction.connected"}"#)
    }

    func push(_ frame: String) { stream.continuation.yield(Data(frame.utf8)) }

    func receive() async throws -> Data? {
        var current = iterator
        let frame = await current?.next()
        iterator = current
        return frame
    }

    func send(_ message: String) async throws {
        let frame = try JSONDecoder().decode(JSONValue.self, from: Data(message.utf8))
        let type = try XCTUnwrap(frame["event_type"]?.stringValue)
        sent.append(type)
        if type == "interaction.complete" { push(#"{"event_type":"interaction.completed"}"#) }
        if type == "interaction.cancel" { push(#"{"event_type":"interaction.cancelled"}"#) }
    }

    func setMuted(_ muted: Bool) { self.muted = muted }
    func stopAudio() { stopped = true }
    func detach() {
        detachCount += 1
        stream.continuation.finish()
    }
}

@MainActor
final class LiveInteractionsTests: XCTestCase {
    private func frame(_ text: String) throws -> JSONValue {
        try JSONDecoder().decode(JSONValue.self, from: Data(text.utf8))
    }

    func testControlFramesAndFunctionResults() throws {
        let commands: [(LiveInteractionsCodec.Command, String)] = [
            (.connect("id"), #"{"event_type":"interaction.connect","id":"id"}"#),
            (.audio(Data([1, 2])), #"{"event_type":"input.audio.append","data":"AQI="}"#),
            (.stop, #"{"event_type":"input.audio.stop"}"#),
            (.complete, #"{"event_type":"interaction.complete"}"#),
            (.disconnect, #"{"event_type":"interaction.disconnect"}"#),
            (.cancel, #"{"event_type":"interaction.cancel"}"#)
        ]
        for (command, json) in commands {
            XCTAssertEqual(try frame(LiveInteractionsCodec.encode(command)), try frame(json))
        }
        for error in [true, false] {
            let payload = JSONValue.object([error ? "error" : "result": .string("value")])
            let response = GeminiFunctionResponse(id: "123", name: "tool", response: payload)
            let result = try frame(LiveInteractionsCodec.encode(.result(response)))
            XCTAssertEqual(result, .object([
                "event_type": .string("function_result"), "name": .string("tool"),
                "call_id": .string("123"), "is_error": .bool(error), "result": payload
            ]))
        }
    }

    func testBatchSkipsWrappersAndDecodesUsageAndErrors() throws {
        let data = Data("""
        {"events":[{},{"event_type":"step.start"},{"event_type":"step.delta","text":"ignore"},
        {"event_type":"step.stop"},{"event_type":"future.event"},
        {"event_type":"interaction.status_update","status":"requires_action","usage":{"seconds":7}},
        {"event_type":"usage_update","usage":{"tokens":1}},
        {"event_type":"output.audio.start"},{"event_type":"output.audio.append","data":"AQI="},
        {"event_type":"output.audio.stop"},{"event_type":"output.interrupted"},
        {"event_type":"error","error":{"code":400,"message":"invalid"}}]}
        """.utf8)
        XCTAssertEqual(try LiveInteractionsCodec.decode(data), [
            .status("requires_action", .object(["seconds": .number(7)])),
            .usage(.object(["tokens": .number(1)])), .audioStart, .audio(Data([1, 2])),
            .audioStop, .interrupted, .error(code: .number(400), message: "invalid")
        ])
        XCTAssertEqual(try LiveInteractionsCodec.decode(Data()), [])
        XCTAssertThrowsError(try LiveInteractionsCodec.decode(Data(#"{"event_type":"function_call","name":"missing_id"}"#.utf8)))
    }

    func testRollingCaptionsKeepStartOrderAndIgnoreInterim() throws {
        let frames = Data("""
        {"events":[
        {"event_type":"output.transcript.start","source":"model","transcript_id":"a"},
        {"event_type":"output.transcript.delta","transcript_id":"a","transcription_type":"interim","text":"guess"},
        {"event_type":"output.transcript.start","source":"user","transcript_id":"b"},
        {"event_type":"output.transcript.delta","transcript_id":"b","text":"yes"},
        {"event_type":"output.transcript.delta","transcript_id":"a","text":"hi"},
        {"event_type":"output.transcript.delta","transcript_id":"b","text":"!"},
        {"event_type":"output.transcript.stop","transcript_id":"b"},
        {"event_type":"output.transcript.delta","transcript_id":"a","transcription_type":"final","text":" there"},
        {"event_type":"output.transcript.stop","transcript_id":"a"}]}
        """.utf8)
        var transcript = VoiceTranscript()
        for case let .transcript(caption) in try LiveInteractionsCodec.decode(frames) {
            transcript.apply(caption)
        }
        XCTAssertEqual(transcript.entries.map(\.text), ["hi there", "yes!"])
        XCTAssertEqual(transcript.entries.map(\.speaker), [.assistant, .user])
        XCTAssertFalse(transcript.modelCaptionActive)
    }

    func testDuplexBufferKeepsNewestQuarterSecondAndPadsUnderrun() {
        var playback = DuplexPlayback()
        var pcm = [Int16](repeating: 100, count: 12000)
        pcm[6000] = 16384
        playback.append(pcm.withUnsafeBytes { Data($0) })
        XCTAssertEqual(playback.count, 6000)
        var output = [Float](repeating: -1, count: 6001)
        output.withUnsafeMutableBufferPointer { playback.render(into: $0) }
        XCTAssertEqual(output.first, 0.5)
        XCTAssertEqual(output.last, 0)
        XCTAssertEqual(playback.count, 0)
    }

    func testWebSocketReconnectResumesPCMWithoutStart() async throws {
        let session = try interactionFixture(.websocket)
        let first = FakeGeminiLiveSocket()
        let next = FakeGeminiLiveSocket()
        let client = LiveInteractionsWebSocketClient(session: session) { url in
            XCTAssertEqual(url.path, "/v1beta/interactions/live")
            XCTAssertEqual(url.scheme, "wss")
            XCTAssertEqual(URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems?.first?.name, "auth_token")
            return first.didClose ? next : first
        }
        var events = client.events.makeAsyncIterator()
        try await client.sendAudio(Data([0, 0]))
        first.push(#"{"event_type":"interaction.connected"}"#)
        client.connect()
        let ready = await events.next()
        XCTAssertEqual(ready, .setupComplete)
        try await client.sendAudio(Data([0, 0]))
        try await client.endAudioStream()
        XCTAssertEqual(try first.sentFrames.map { try frame($0)["event_type"]?.stringValue },
                       ["interaction.connect", "input.audio.append", "input.audio.stop"])
        first.push(#"{"event_type":"interaction.requires_reconnection"}"#)
        next.push(#"{"event_type":"interaction.connected"}"#)
        next.push(#"{"event_type":"output.audio.append","data":"AQI="}"#)
        let reattached = await events.next()
        let audio = await events.next()
        XCTAssertEqual(reattached, .setupComplete)
        XCTAssertEqual(audio, .audio(Data([1, 2])))
        XCTAssertTrue(first.didClose)
        XCTAssertEqual(try frame(XCTUnwrap(next.sentFrames.first))["id"], .string("v1_test"))
        client.close()
        client.close()
        while next.sentFrames.count < 2 && !next.didClose { await Task.yield() }
        XCTAssertFalse(next.didClose)
        XCTAssertEqual(try frame(XCTUnwrap(next.sentFrames.last))["event_type"], .string("interaction.complete"))
        next.push(#"{"event_type":"interaction.completed"}"#)
        let done = await events.next()
        XCTAssertEqual(done, .interactionCompleted)
        XCTAssertTrue(next.didClose)
    }

    func testHangupWhileAttachingCompletesWithoutStartingMedia() async throws {
        let socket = FakeGeminiLiveSocket()
        let client = try LiveInteractionsWebSocketClient(session: interactionFixture(.websocket, duplex: true)) { _ in socket }
        var events = client.events.makeAsyncIterator()
        client.connect()
        let deadline = ContinuousClock.now + .seconds(2)
        while socket.sentFrames.isEmpty && ContinuousClock.now < deadline { await Task.yield() }
        client.close()
        socket.push(#"{"event_type":"interaction.connected"}"#)
        while socket.sentFrames.count < 2 && ContinuousClock.now < deadline { await Task.yield() }
        XCTAssertEqual(try socket.sentFrames.map { try frame($0)["event_type"]?.stringValue },
                       ["interaction.connect", "interaction.complete"])
        socket.push(#"{"event_type":"interaction.completed"}"#)
        let event = await events.next()
        XCTAssertEqual(event, .interactionCompleted)
        XCTAssertTrue(socket.didClose)
    }

    func testMutedDuplexKeepsSendingSilenceAndNeverStopsAudio() async throws {
        let socket = FakeGeminiLiveSocket()
        let client = try LiveInteractionsWebSocketClient(session: interactionFixture(.websocket, duplex: true)) { _ in socket }
        client.setMuted(true)
        socket.push(#"{"event_type":"interaction.connected"}"#)
        client.connect()
        var events = client.events.makeAsyncIterator()
        _ = await events.next()
        try await client.endAudioStream()
        try await client.sendAudio(Data([1, 2]))
        let deadline = ContinuousClock.now + .seconds(2)
        while socket.sentFrames.count < 3 && ContinuousClock.now < deadline { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertGreaterThanOrEqual(socket.sentFrames.count, 3)
        for message in socket.sentFrames.dropFirst() {
            let value = try frame(message)
            XCTAssertEqual(value["event_type"], .string("input.audio.append"))
            XCTAssertEqual(value["data"], .string(Data(count: 3200).base64EncodedString()))
        }
        client.disconnect()
        _ = await events.next()
        XCTAssertTrue(socket.didClose)
    }

    func testWebRTCReconnectPreservesMuteAndNeverSendsPCM() async throws {
        let peer = FakeInteractionPeer()
        let client = try LiveInteractionsWebRTCClient(session: interactionFixture(.webrtc), peer: peer)
        client.connect()
        var events = client.events.makeAsyncIterator()
        _ = await events.next()
        client.setMuted(true)
        try await client.endAudioStream()
        try await client.sendAudio(Data([1, 2]))
        peer.push(#"{"event_type":"interaction.requires_reconnection"}"#)
        _ = await events.next()
        XCTAssertEqual(peer.opens, ["v1_test", "v1_test"])
        XCTAssertEqual(peer.detachCount, 1)
        XCTAssertTrue(peer.muted)
        XCTAssertFalse(peer.stopped)
        peer.push(#"{"event_type":"function_call","call_id":"c","name":"lookup","arguments":{"x":1}}"#)
        let call = await events.next()
        XCTAssertEqual(call, .toolCall([GeminiFunctionCall(id: "c", name: "lookup", args: .object(["x": .number(1)]))]))
        try await client.sendToolResponses([GeminiFunctionResponse(id: "c", name: "lookup", response: .object([:]))])
        client.cancel()
        let cancelled = await events.next()
        XCTAssertEqual(cancelled, .interactionCancelled)
        XCTAssertEqual(peer.sent, ["function_result", "interaction.cancel"])
        XCTAssertTrue(peer.stopped)
        XCTAssertEqual(peer.detachCount, 2)
    }

    func testProtocolErrorDoesNotLeakServerMessage() async throws {
        let recorder = VoiceDiagnosticRecorder()
        let peer = FakeInteractionPeer()
        let client = try LiveInteractionsWebRTCClient(session: interactionFixture(.webrtc), diagnostics: recorder.diagnostics, peer: peer)
        client.connect()
        var events = client.events.makeAsyncIterator()
        _ = await events.next()
        peer.push(#"{"event_type":"error","error":{"code":400,"message":"secret server text"}}"#)
        _ = await events.next()
        XCTAssertNotNil(client.lastError)
        XCTAssertFalse(String(describing: recorder.records).contains("secret"))
        XCTAssertFalse(String(describing: client.lastError).contains("secret"))
    }
}
