import Foundation

enum LiveInteractionError: LocalizedError {
    case invalidFrame, disconnected, rejected, timeout, signaling(Int)

    var errorDescription: String? {
        switch self {
        case .invalidFrame: "Invalid voice service response."
        case .disconnected: "The voice connection was lost."
        case .rejected: "The voice service rejected the request."
        case .timeout: "The voice service did not respond in time."
        case let .signaling(status): "Voice signaling failed (HTTP \(status))."
        }
    }
}

struct LiveCaption: Equatable {
    enum Phase: String { case start, delta, stop }
    enum Source: String { case user, model }
    let phase: Phase
    let id: String
    let source: Source?
    let text: String?
    let interim: Bool
}

enum LiveInteractionsCodec {
    enum Command {
        case connect(String), audio(Data), stop, text(String)
        case result(GeminiFunctionResponse)
        case complete, cancel, disconnect
    }

    enum Event: Equatable {
        case connected, reconnect, completed(JSONValue?), cancelled(JSONValue?)
        case status(String, JSONValue?), usage(JSONValue)
        case audioStart, audio(Data), audioStop, interrupted
        case transcript(LiveCaption), function(GeminiFunctionCall)
        case error(code: JSONValue?, message: String?)
    }

    static func encode(_ command: Command) throws -> String {
        var fields: [String: JSONValue] = [:]
        let type: String
        switch command {
        case let .connect(id):
            type = "interaction.connect"
            fields["id"] = .string(id)
        case let .audio(data):
            type = "input.audio.append"
            fields["data"] = .string(data.base64EncodedString())
        case .stop: type = "input.audio.stop"
        case let .text(text):
            type = "input"
            fields["content"] = .array([.object(["type": .string("text"), "text": .string(text)])])
        case let .result(response):
            guard let id = response.id else { throw LiveInteractionError.invalidFrame }
            type = "function_result"
            fields["call_id"] = .string(id)
            fields["name"] = .string(response.name)
            fields["is_error"] = .bool(response.response["error"] != nil)
            fields["result"] = response.response
        case .complete: type = "interaction.complete"
        case .cancel: type = "interaction.cancel"
        case .disconnect: type = "interaction.disconnect"
        }
        fields["event_type"] = .string(type)
        return String(decoding: try JSONEncoder().encode(fields), as: UTF8.self)
    }

    static func decode(_ data: Data) throws -> [Event] {
        guard !data.isEmpty else { return [] }
        let root = try JSONDecoder().decode(JSONValue.self, from: data)
        return try (root["events"]?.arrayValue ?? [root]).compactMap(decodeEvent)
    }

    private static func decodeEvent(_ root: JSONValue) throws -> Event? {
        guard let type = root["event_type"]?.stringValue else { return nil }
        func required(_ key: String) throws -> String {
            guard let value = root[key]?.stringValue, !value.isEmpty else {
                throw LiveInteractionError.invalidFrame
            }
            return value
        }
        switch type {
        case "interaction.connected": return .connected
        case "interaction.requires_reconnection": return .reconnect
        case "interaction.completed": return .completed(root["usage"])
        case "interaction.cancelled": return .cancelled(root["usage"])
        case "interaction.status_update": return try .status(required("status"), root["usage"])
        case "usage_update": return .usage(root["usage"] ?? root)
        case "output.audio.start": return .audioStart
        case "output.audio.stop": return .audioStop
        case "output.audio.append":
            guard let pcm = Data(base64Encoded: try required("data")), pcm.count.isMultiple(of: 2) else {
                throw LiveInteractionError.invalidFrame
            }
            return .audio(pcm)
        case "output.transcript.start", "output.transcript.delta", "output.transcript.stop":
            guard let phase = LiveCaption.Phase(rawValue: String(type.dropFirst("output.transcript.".count))) else { return nil }
            return try .transcript(LiveCaption(
                phase: phase, id: required("transcript_id"),
                source: root["source"]?.stringValue.flatMap(LiveCaption.Source.init),
                text: root["text"]?.stringValue, interim: root["transcription_type"]?.stringValue == "interim"
            ))
        case "output.interrupted": return .interrupted
        case "function_call":
            return try .function(GeminiFunctionCall(
                id: required("call_id"), name: required("name"), args: root["arguments"] ?? .object([:])
            ))
        case "error": return .error(code: root["error"]?["code"], message: root["error"]?["message"]?.stringValue)
        default: return nil
        }
    }
}
