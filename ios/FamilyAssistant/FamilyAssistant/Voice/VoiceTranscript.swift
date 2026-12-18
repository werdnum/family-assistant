import Foundation

/// Who spoke a transcript line.
enum VoiceSpeaker: String, Equatable {
    case user
    case assistant
    case toolCall = "tool_call"
    case tool
}

/// One line of the live conversation transcript.
struct VoiceTranscriptEntry: Identifiable, Equatable {
    let id = UUID()
    let timestamp = Date()
    let speaker: VoiceSpeaker
    var text: String
    var toolCallID: String? = nil
    var toolName: String? = nil
    var toolArguments: JSONValue? = nil
    /// On an assistant line: the user talked over it, so `text` is only what
    /// had been transcribed when Gemini reported the interruption.
    var interrupted = false
}

/// Accumulates the streamed input/output transcription chunks Gemini emits into
/// readable lines. Consecutive chunks from the same speaker coalesce into one
/// entry; a speaker change starts a new entry. Used both for live captions and
/// for persisting the session as a conversation.
struct VoiceTranscript: Equatable {
    private(set) var entries: [VoiceTranscriptEntry] = []
    private var canCoalesce = true

    private struct StreamKey: Hashable {
        let id: String
        let source: LiveCaption.Source
    }

    // Reserve a timestamp on start, even when the first final delta arrives
    // after another speaker's entire interjection. Empty rows stay off screen.
    private var open: [StreamKey: VoiceTranscriptEntry] = [:]

    var isEmpty: Bool { entries.isEmpty }
    var modelCaptionActive: Bool { open.keys.contains { $0.source == .model } }

    @discardableResult
    mutating func apply(_ caption: LiveCaption) -> VoiceSpeaker? {
        let source = caption.source ?? open.keys.first { $0.id == caption.id }?.source ?? .model
        let key = StreamKey(id: caption.id, source: source)
        let speaker: VoiceSpeaker = source == .model ? .assistant : .user
        switch caption.phase {
        case .start:
            open[key] = VoiceTranscriptEntry(speaker: speaker, text: "")
        case .stop:
            open[key] = nil
        case .delta:
            guard !caption.interim, let text = caption.text, !text.isEmpty else { return nil }
            var row = open[key] ?? VoiceTranscriptEntry(speaker: speaker, text: "")
            if let index = entries.lastIndex(where: { $0.id == row.id }) {
                entries[index].text += text
            } else {
                open[key] = row
                row.text = text
                let index = entries.firstIndex { $0.timestamp > row.timestamp } ?? entries.endIndex
                entries.insert(row, at: index)
            }
            return speaker
        }
        return nil
    }

    mutating func appendUser(_ text: String) {
        append(.user, text)
    }

    mutating func appendAssistant(_ text: String) {
        append(.assistant, text)
    }

    mutating func breakCoalescing() {
        canCoalesce = false
    }

    /// Marks the latest assistant line as cut off and returns how much of it had
    /// been transcribed. Whatever the assistant says next starts a new line.
    @discardableResult
    mutating func markLatestAssistantInterrupted() -> Int? {
        guard let index = entries.lastIndex(where: { $0.speaker == .assistant }) else { return nil }
        entries[index].interrupted = true
        canCoalesce = false
        return entries[index].text.count
    }

    private mutating func append(_ speaker: VoiceSpeaker, _ text: String) {
        guard !text.isEmpty else { return }
        if canCoalesce, let index = entries.indices.last, entries[index].speaker == speaker {
            entries[index].text += text
        } else {
            entries.append(VoiceTranscriptEntry(speaker: speaker, text: text))
        }
        canCoalesce = true
    }
}

/// What the client saw of how a call went, beyond its transcript. Saved with the
/// transcript onto the call's setup record.
struct VoiceSessionOutcome: Equatable {
    /// The session id Gemini gave in `setupComplete`.
    var geminiSessionID: String?
    /// The model version Gemini reported, when it reports one.
    var reportedModelVersion: String?
    /// Why the call ended: `client_ended`, `server_closed`, `session_timeout`,
    /// `startup_timeout` or `failed`.
    var endReason: String?
    /// `timeLeft` from Gemini's goAway warning, when one arrived.
    var goAwayTimeLeft: String?
}
