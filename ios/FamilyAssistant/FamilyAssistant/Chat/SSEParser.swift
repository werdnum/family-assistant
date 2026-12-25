import Foundation

struct ServerSentEvent: Equatable {
    let event: String
    let data: String
}

struct ChatStreamEvent: Equatable {
    let type: ChatStreamEventType
    let turnID: String?
    let seq: Int?
    let text: String?
    let toolCall: ChatBackendToolCall?
    let toolCallID: String?
    let toolResult: String?
    let attachments: [ChatAttachment]
    // Origin of an `attachment` event: "response" (assistant reply) or "trigger"
    // (the user's own upload republished onto the stream). Only response
    // attachments belong in the assistant bubble. Absent → treat as "response".
    let attachmentSource: ChatAttachmentSource
    let confirmation: ChatPendingConfirmation?
    let confirmationResult: ChatConfirmationResult?
    let errorMessage: String?
    let status: String?
    /// A `tool_result` event's outcome, as the backend classified it.
    var toolOutcome: ChatToolStatus? = nil
    /// Ephemeral live browser preview frame metadata (`browser_frame` event).
    var browserFrame: ChatBrowserViewFrame? = nil
    /// Structured AskUserQuestion payload (`user_question_request` / `user_question_answered`).
    var userQuestion: ChatUserQuestion? = nil
    /// One-tap suggested response chips (`suggested_responses`).
    var suggestedResponses: [String]? = nil
    /// Client-supplied submission id for `steer_queued` and `user_input` events.
    var inputID: String? = nil
}

enum ChatAttachmentSource: String, Equatable {
    case response
    case trigger
}

enum ChatStreamEventType: String, Equatable {
    case text
    case toolCall
    case toolResult
    case attachment
    case toolConfirmationRequest
    case toolConfirmationResult
    case error
    case turnStarted
    case turnEnded
    case steerQueued
    case userInput
    case connected
    case message
    case heartbeat
    case streamDropped
    case browserFrame
    case userQuestionRequest
    case userQuestionAnswered
    case suggestedResponses
}

struct ChatConfirmationResult: Equatable {
    let requestID: String
    let approved: Bool
}

final class SSEParser {
    private static let lf: UInt8 = 0x0A
    private static let cr: UInt8 = 0x0D
    private static let maxRetainedBufferCapacity = 65_536

    private var buffer: [UInt8] = []
    private var pendingCR = false
    private var previousByteWasLF = false
    // turn_id of the event currently being decoded, threaded into baseEvent so
    // every event carries its owning turn for client-side filtering.
    private var currentTurnID: String?
    // seq of the event currently being decoded, so the client can acknowledge
    // the highest received seq after processing turn_ended.
    private var currentSeq: Int?

    nonisolated func append(_ data: Data) -> [ServerSentEvent] {
        data.withUnsafeBytes { rawBuffer in
            consumeBytes(rawBuffer.bindMemory(to: UInt8.self))
        }
    }

    nonisolated func append(_ chunk: String) -> [ServerSentEvent] {
        var copy = chunk
        return copy.withUTF8 { bytes in
            consumeBytes(bytes)
        }
    }

    nonisolated func flush() -> [ServerSentEvent] {
        if pendingCR {
            buffer.append(Self.cr)
            pendingCR = false
            previousByteWasLF = false
        }
        guard !buffer.isEmpty else {
            previousByteWasLF = false
            return []
        }
        let rawEvent = String(decoding: buffer, as: UTF8.self)
        resetBuffer()
        guard !rawEvent.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return []
        }
        return parse(rawEvent).map { [$0] } ?? []
    }

    private func consumeBytes(_ bytes: UnsafeBufferPointer<UInt8>) -> [ServerSentEvent] {
        var events: [ServerSentEvent] = []
        var index = 0
        let count = bytes.count

        while index < count {
            let byte = bytes[index]
            if pendingCR {
                pendingCR = false
                if byte == Self.lf {
                    emitOrAppendLF(into: &events)
                    index += 1
                    continue
                }
                buffer.append(Self.cr)
                previousByteWasLF = false
            }

            if byte == Self.cr {
                pendingCR = true
                index += 1
                continue
            }

            if byte == Self.lf {
                emitOrAppendLF(into: &events)
                index += 1
                continue
            }

            let runStart = index
            index += 1
            while index < count && bytes[index] != Self.cr && bytes[index] != Self.lf {
                index += 1
            }
            buffer.append(contentsOf: bytes[runStart..<index])
            previousByteWasLF = false
        }

        return events
    }

    private func emitOrAppendLF(into events: inout [ServerSentEvent]) {
        if previousByteWasLF {
            if buffer.last == Self.lf {
                buffer.removeLast()
            }
            let rawEvent = String(decoding: buffer, as: UTF8.self)
            resetBuffer()
            if let event = parse(rawEvent) {
                events.append(event)
            }
        } else {
            buffer.append(Self.lf)
            previousByteWasLF = true
        }
    }

    private func resetBuffer() {
        let keepCapacity = buffer.capacity <= Self.maxRetainedBufferCapacity
        buffer.removeAll(keepingCapacity: keepCapacity)
        previousByteWasLF = false
    }

    func decode(_ event: ServerSentEvent) -> ChatStreamEvent {
        currentTurnID = nil
        currentSeq = nil
        let isNamedEvent = event.event != "message"
        let eventType = ChatStreamEventType(rawValue: camelCase(event.event)) ?? .message
        guard !event.data.isEmpty, event.data != "[DONE]" else {
            return ChatStreamEvent(
                type: eventType,
                turnID: nil,
                seq: nil,
                text: nil,
                toolCall: nil,
                toolCallID: nil,
                toolResult: nil,
                attachments: [],
                attachmentSource: .response,
                confirmation: nil,
                confirmationResult: nil,
                errorMessage: nil,
                status: nil
            )
        }

        guard let data = event.data.data(using: .utf8),
              let payload = try? JSONDecoder.chatDecoder.decode([String: JSONValue].self, from: data)
        else {
            return ChatStreamEvent(
                type: .error,
                turnID: nil,
                seq: nil,
                text: nil,
                toolCall: nil,
                toolCallID: nil,
                toolResult: nil,
                attachments: [],
                attachmentSource: .response,
                confirmation: nil,
                confirmationResult: nil,
                errorMessage: "Malformed stream event: \(event.data)",
                status: nil
            )
        }

        currentTurnID = payload["turn_id"]?.stringValue
        currentSeq = payload["seq"]?.doubleValue.flatMap { Int(exactly: $0) }

        // Dispatch on the SSE event-name first. A named lifecycle/control frame
        // (e.g. `turn_ended`) is authoritative even when its payload carries a
        // shape that the heuristics below would otherwise sniff differently — a
        // FAILED turn_ended whose payload has an `error` string must still
        // decode as `.turnEnded`, not `.error`, so the live-events path reloads
        // history. Payload-shape sniffing is the fallback for unnamed/legacy
        // frames only.
        if isNamedEvent {
            switch eventType {
            case .turnEnded, .turnStarted, .heartbeat, .streamDropped, .connected:
                let errorMessage = payload["error"]?.stringValue
                return baseEvent(type: eventType, errorMessage: errorMessage, status: payload["status"]?.stringValue)
            case .steerQueued:
                var decoded = baseEvent(type: .steerQueued, text: payload["prompt"]?.stringValue)
                decoded.inputID = payload["input_id"]?.stringValue
                return decoded
            case .userInput:
                var decoded = baseEvent(type: .userInput, text: payload["content"]?.stringValue)
                decoded.inputID = payload["input_id"]?.stringValue
                return decoded
            case .browserFrame:
                let frame = try? JSONDecoder.chatDecoder.decode(ChatBrowserViewFrame.self, from: data)
                var decoded = baseEvent(type: .browserFrame)
                decoded.browserFrame = frame
                return decoded
            case .userQuestionRequest, .userQuestionAnswered:
                let question = try? JSONDecoder.chatDecoder.decode(ChatUserQuestion.self, from: data)
                var decoded = baseEvent(type: eventType)
                decoded.userQuestion = question
                return decoded
            case .suggestedResponses:
                let suggestions: [String]? = if case .array(let items) = payload["suggestions"] {
                    items.compactMap(\.stringValue)
                } else {
                    nil
                }
                var decoded = baseEvent(type: .suggestedResponses)
                decoded.suggestedResponses = suggestions
                return decoded
            default:
                break
            }
        }

        if payload["type"]?.stringValue == "browser_frame" {
            let frame = try? JSONDecoder.chatDecoder.decode(ChatBrowserViewFrame.self, from: data)
            var decoded = baseEvent(type: .browserFrame)
            decoded.browserFrame = frame
            return decoded
        }

        if eventType == .text, case .string(let content) = payload["content"] {
            return baseEvent(type: .text, text: content)
        }

        if let toolCall = decodeToolCall(from: payload["tool_call"]) {
            return baseEvent(type: .toolCall, toolCall: toolCall)
        }

        if case .string(let toolCallID) = payload["tool_call_id"],
           let result = payload["result"]
        {
            let attachments = decodeAttachments(payload["attachments"])
            var event = baseEvent(
                type: .toolResult,
                toolCallID: toolCallID,
                toolResult: result.displayString,
                attachments: attachments
            )
            event.toolOutcome = ChatToolStatus(backendOutcome: payload["outcome"]?.stringValue)
            return event
        }

        if case .string(let requestID) = payload["request_id"],
           case .string(let toolName) = payload["tool_name"]
        {
            let confirmation = ChatPendingConfirmation(
                requestID: requestID,
                toolName: toolName,
                toolCallID: payload["tool_call_id"]?.stringValue,
                confirmationPrompt: payload["confirmation_prompt"]?.stringValue
                    ?? "Do you want to execute this tool?",
                args: payload["args"]?.objectValue ?? [:],
                createdAt: Date(),
                expiresAt: nil,
                timeoutSeconds: payload["timeout_seconds"]?.doubleValue ?? 0,
                timeRemainingSeconds: payload["timeout_seconds"]?.doubleValue,
                receivedAt: Date()
            )
            return baseEvent(type: .toolConfirmationRequest, confirmation: confirmation)
        }

        if case .string(let requestID) = payload["request_id"],
           case .bool(let approved) = payload["approved"]
        {
            return baseEvent(
                type: .toolConfirmationResult,
                confirmationResult: ChatConfirmationResult(requestID: requestID, approved: approved)
            )
        }

        if payload["attachment_id"] != nil || payload["content_url"] != nil || payload["url"] != nil {
            // Absent `source` defaults to `.response` (backend always sets it now;
            // legacy frames are response attachments).
            let source = payload["source"]?.stringValue
                .flatMap(ChatAttachmentSource.init(rawValue:)) ?? .response
            return baseEvent(
                type: .attachment,
                attachments: decodeAttachments(.object(payload)),
                attachmentSource: source
            )
        }

        if case .string(let error) = payload["error"] {
            return baseEvent(type: .error, errorMessage: error)
        }

        return baseEvent(type: eventType)
    }

    private func parse(_ rawEvent: String) -> ServerSentEvent? {
        var explicitEvent: String?
        var dataLines: [String] = []

        for rawLine in rawEvent.split(separator: "\n", omittingEmptySubsequences: false) {
            let line = rawLine.trimmingCharacters(in: .whitespaces)
            if line.hasPrefix(":") {
                continue
            }
            if line.hasPrefix("event:") {
                explicitEvent = String(line.dropFirst("event:".count)).trimmingCharacters(in: .whitespaces)
            } else if line.hasPrefix("data:") {
                dataLines.append(String(line.dropFirst("data:".count)).trimmingCharacters(in: .whitespaces))
            }
        }

        let eventName = explicitEvent.flatMap { $0.isEmpty ? nil : $0 }
        let data = dataLines.joined(separator: "\n")
        guard eventName != nil || !data.isEmpty else {
            return nil
        }
        return ServerSentEvent(event: eventName ?? "message", data: data)
    }

    private func decodeToolCall(from value: JSONValue?) -> ChatBackendToolCall? {
        guard let value,
              let data = value.jsonString.data(using: .utf8)
        else {
            return nil
        }
        return try? JSONDecoder.chatDecoder.decode(ChatBackendToolCall.self, from: data)
    }

    private func decodeAttachments(_ value: JSONValue?) -> [ChatAttachment] {
        guard let value else {
            return []
        }

        let attachmentValues: [JSONValue]
        if case .array(let values) = value {
            attachmentValues = values
        } else {
            attachmentValues = [value]
        }

        return attachmentValues.compactMap { item in
            guard let data = item.jsonString.data(using: .utf8),
                  let backend = try? JSONDecoder.chatDecoder.decode(ChatBackendAttachment.self, from: data)
            else {
                return nil
            }
            return backend.chatAttachment
        }
    }

    private func baseEvent(
        type: ChatStreamEventType,
        text: String? = nil,
        toolCall: ChatBackendToolCall? = nil,
        toolCallID: String? = nil,
        toolResult: String? = nil,
        attachments: [ChatAttachment] = [],
        attachmentSource: ChatAttachmentSource = .response,
        confirmation: ChatPendingConfirmation? = nil,
        confirmationResult: ChatConfirmationResult? = nil,
        errorMessage: String? = nil,
        status: String? = nil
    ) -> ChatStreamEvent {
        ChatStreamEvent(
            type: type,
            turnID: currentTurnID,
            seq: currentSeq,
            text: text,
            toolCall: toolCall,
            toolCallID: toolCallID,
            toolResult: toolResult,
            attachments: attachments,
            attachmentSource: attachmentSource,
            confirmation: confirmation,
            confirmationResult: confirmationResult,
            errorMessage: errorMessage,
            status: status
        )
    }

    private func camelCase(_ value: String) -> String {
        switch value {
        case "tool_call":
            "toolCall"
        case "tool_result":
            "toolResult"
        case "tool_confirmation_request":
            "toolConfirmationRequest"
        case "tool_confirmation_result":
            "toolConfirmationResult"
        case "turn_started":
            "turnStarted"
        case "turn_ended":
            "turnEnded"
        case "steer_queued":
            "steerQueued"
        case "user_input":
            "userInput"
        case "stream_dropped":
            "streamDropped"
        case "browser_frame":
            "browserFrame"
        case "user_question_request":
            "userQuestionRequest"
        case "user_question_answered":
            "userQuestionAnswered"
        case "suggested_responses":
            "suggestedResponses"
        default:
            value
        }
    }
}

extension JSONValue {
    var stringValue: String? {
        if case .string(let value) = self {
            return value
        }
        return nil
    }

    var doubleValue: Double? {
        if case .number(let value) = self {
            return value
        }
        return nil
    }

    var objectValue: [String: JSONValue]? {
        if case .object(let value) = self {
            return value
        }
        return nil
    }
}
