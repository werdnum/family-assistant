import Foundation

/// Encodes outgoing Gemini Live `BidiGenerateContent` frames and decodes incoming
/// server messages. Pure and stateless so it can be unit-tested without a socket.
///
/// The wire shapes mirror what the `@google/genai` SDK (used by the web client)
/// sends and receives: JSON text frames with camelCase keys.
enum GeminiLiveCodec {
    /// 16 kHz mono signed-16 PCM is the only input format the Live API accepts.
    static let inputAudioMIMEType = "audio/pcm;rate=16000"

    private static let encoder: JSONEncoder = {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return encoder
    }()

    // MARK: - Outgoing frames

    /// The first frame on a new connection: model, audio response config, system
    /// instruction, tools, and transcription toggles.
    static func setupMessage(
        for token: EphemeralToken,
        activityDetection: VoiceActivityDetectionConfig
    ) throws -> String {
        var speechConfig: [String: JSONValue] = [
            "voiceConfig": .object([
                "prebuiltVoiceConfig": .object([
                    "voiceName": .string(token.config.voiceName)
                ])
            ])
        ]
        if let languageCode = token.config.voiceLanguageCode {
            speechConfig["languageCode"] = .string(languageCode)
        }
        var generationConfig: [String: JSONValue] = [
            "responseModalities": .array([.string("AUDIO")]),
            "speechConfig": .object(speechConfig),
        ]
        if token.config.affectiveDialogEnabled {
            generationConfig["enableAffectiveDialog"] = .bool(true)
        }
        var thinkingConfig: [String: JSONValue] = [:]
        if token.config.includeThoughts {
            thinkingConfig["includeThoughts"] = .bool(true)
        }
        if let thinkingLevel = token.config.thinkingLevel?.trimmingCharacters(in: .whitespacesAndNewlines),
           !thinkingLevel.isEmpty {
            thinkingConfig["thinkingLevel"] = .string(thinkingLevel.uppercased())
        }
        if !thinkingConfig.isEmpty {
            generationConfig["thinkingConfig"] = .object(thinkingConfig)
        }
        var setup: [String: JSONValue] = [
            "model": .string(qualifiedModelName(token.model)),
            "generationConfig": .object(generationConfig),
            "systemInstruction": .object([
                "parts": .array([.object(["text": .string(token.systemInstruction)])])
            ]),
        ]
        if !token.tools.isEmpty {
            setup["tools"] = .array(token.tools)
        }
        if token.config.inputTranscriptionEnabled {
            var inputTranscription: [String: JSONValue] = [:]
            if !token.config.inputTranscriptionLanguageCodes.isEmpty {
                inputTranscription["languageCodes"] = .array(
                    token.config.inputTranscriptionLanguageCodes.map(JSONValue.string)
                )
            }
            if !token.config.inputTranscriptionCustomVocabulary.isEmpty {
                inputTranscription["customVocabulary"] = .array(
                    token.config.inputTranscriptionCustomVocabulary.map(JSONValue.string)
                )
            }
            setup["inputAudioTranscription"] = .object(inputTranscription)
        }
        if token.config.outputTranscriptionEnabled {
            setup["outputAudioTranscription"] = .object([:])
        }
        if let proactiveAudio = token.config.proactiveAudio {
            setup["proactivity"] = .object(["proactiveAudio": .bool(proactiveAudio)])
        }
        let detection = automaticActivityDetection(for: activityDetection).wire
        if !detection.isEmpty {
            setup["realtimeInputConfig"] = .object(["automaticActivityDetection": .object(detection)])
        }
        return try encode(.object(["setup": .object(setup)]))
    }

    /// The `automaticActivityDetection` fields for a VAD block, omitting every
    /// setting left at Gemini's default, plus whatever could not be honoured.
    static func automaticActivityDetection(
        for config: VoiceActivityDetectionConfig
    ) -> (wire: [String: JSONValue], issues: [VoiceActivityDetectionIssue]) {
        var wire: [String: JSONValue] = [:]
        var issues: [VoiceActivityDetectionIssue] = []
        if !config.automatic {
            issues.append(.manualDetectionUnsupported)
        }
        switch sensitivity(config.startOfSpeechSensitivity, prefix: "START_SENSITIVITY") {
        case .default:
            break
        case .value(let value):
            wire["startOfSpeechSensitivity"] = .string(value)
        case .unknown:
            issues.append(.unknownStartSensitivity(config.startOfSpeechSensitivity))
        }
        switch sensitivity(config.endOfSpeechSensitivity, prefix: "END_SENSITIVITY") {
        case .default:
            break
        case .value(let value):
            wire["endOfSpeechSensitivity"] = .string(value)
        case .unknown:
            issues.append(.unknownEndSensitivity(config.endOfSpeechSensitivity))
        }
        if let prefixPaddingMs = config.prefixPaddingMs {
            wire["prefixPaddingMs"] = .number(Double(prefixPaddingMs))
        }
        if let silenceDurationMs = config.silenceDurationMs {
            wire["silenceDurationMs"] = .number(Double(silenceDurationMs))
        }
        return (wire, issues)
    }

    private enum Sensitivity {
        case `default`
        case value(String)
        case unknown
    }

    /// Accepts the API's enum names and the bare `LOW`/`HIGH` shorthand.
    private static func sensitivity(_ raw: String, prefix: String) -> Sensitivity {
        switch raw.uppercased() {
        case "", "DEFAULT", "\(prefix)_UNSPECIFIED":
            .default
        case "LOW", "\(prefix)_LOW":
            .value("\(prefix)_LOW")
        case "HIGH", "\(prefix)_HIGH":
            .value("\(prefix)_HIGH")
        default:
            .unknown
        }
    }

    /// A chunk of microphone audio (base64 of 16 kHz mono PCM16).
    static func audioMessage(base64PCM16: String) throws -> String {
        try encode(.object([
            "realtimeInput": .object([
                "audio": .object([
                    "data": .string(base64PCM16),
                    "mimeType": .string(inputAudioMIMEType),
                ]),
            ])
        ]))
    }

    /// Signals that the client has stopped sending audio for now.
    static func audioStreamEndMessage() throws -> String {
        try encode(.object([
            "realtimeInput": .object(["audioStreamEnd": .bool(true)])
        ]))
    }

    /// Returns tool results to the model so it can continue the turn.
    static func toolResponseMessage(_ responses: [GeminiFunctionResponse]) throws -> String {
        let encoded = responses.map { response -> JSONValue in
            var object: [String: JSONValue] = [
                "name": .string(response.name),
                "response": response.response,
            ]
            if let id = response.id {
                object["id"] = .string(id)
            }
            return .object(object)
        }
        return try encode(.object([
            "toolResponse": .object(["functionResponses": .array(encoded)])
        ]))
    }

    // MARK: - Incoming frames

    /// Decodes one server frame into zero or more ordered events. A frame can carry
    /// an audio chunk, transcriptions, and turn-control signals at once.
    static func decodeServerMessage(_ data: Data) throws -> [GeminiLiveServerEvent] {
        let root = try JSONDecoder().decode(JSONValue.self, from: data)
        var events: [GeminiLiveServerEvent] = []

        if let setup = root["setupComplete"] {
            events.append(.setupComplete)
            let sessionID = boundedIdentifier(setup["sessionId"])
            let modelVersion = boundedIdentifier(setup["modelVersion"])
            if sessionID != nil || modelVersion != nil {
                events.append(.sessionInfo(geminiSessionID: sessionID, modelVersion: modelVersion))
            }
        }

        if let serverContent = root["serverContent"] {
            decodeServerContent(serverContent, into: &events)
        }

        if let functionCalls = root["toolCall"]?["functionCalls"]?.arrayValue {
            let calls = functionCalls.compactMap(decodeFunctionCall)
            if !calls.isEmpty {
                events.append(.toolCall(calls))
            }
        }

        if let ids = root["toolCallCancellation"]?["ids"]?.arrayValue {
            events.append(.toolCallCancellation(ids.compactMap(\.stringValue)))
        }

        if let goAway = root["goAway"] {
            events.append(.goAway(timeLeft: goAway["timeLeft"]?.stringValue))
        }

        return events
    }

    private static func decodeServerContent(
        _ serverContent: JSONValue,
        into events: inout [GeminiLiveServerEvent]
    ) {
        if let parts = serverContent["modelTurn"]?["parts"]?.arrayValue {
            for part in parts {
                guard let inlineData = part["inlineData"],
                      let base64 = inlineData["data"]?.stringValue,
                      let mimeType = inlineData["mimeType"]?.stringValue,
                      mimeType.hasPrefix("audio/"),
                      let pcm = Data(base64Encoded: base64)
                else {
                    continue
                }
                events.append(.audio(pcm))
            }
        }

        if let text = serverContent["inputTranscription"]?["text"]?.stringValue, !text.isEmpty {
            events.append(.inputTranscription(text))
        }
        if let text = serverContent["outputTranscription"]?["text"]?.stringValue, !text.isEmpty {
            events.append(.outputTranscription(text))
        }

        if serverContent["interrupted"]?.boolValue == true {
            events.append(.interrupted)
        }
        if serverContent["generationComplete"]?.boolValue == true {
            events.append(.generationComplete)
        }
        let waitingForInput = serverContent["waitingForInput"]?.boolValue == true
        let interactionStatus = enumName(serverContent["interactionStatus"])
        if serverContent["turnComplete"]?.boolValue == true {
            events.append(.turnComplete(
                reason: enumName(serverContent["turnCompleteReason"]),
                waitingForInput: waitingForInput,
                interactionStatus: interactionStatus
            ))
        } else {
            if waitingForInput {
                events.append(.waitingForInput)
            }
            if let interactionStatus {
                events.append(.interactionStatus(interactionStatus))
            }
        }
    }

    /// Enum-shaped server fields go into diagnostics, so only uppercase
    /// `A-Z`/`_` identifiers are kept; anything else is reported as `other`
    /// rather than as server text.
    private static func enumName(_ value: JSONValue?) -> String? {
        guard let reason = value?.stringValue else { return nil }
        let isEnumName = (1 ... 64).contains(reason.count)
            && reason.allSatisfy { ("A" ... "Z").contains($0) || $0 == "_" }
        return isEnumName ? reason : "other"
    }

    /// Identifiers go into diagnostics, so an implausibly long one is dropped
    /// rather than stored.
    private static func boundedIdentifier(_ value: JSONValue?) -> String? {
        guard let text = value?.stringValue, (1 ... 255).contains(text.count) else { return nil }
        return text
    }

    private static func decodeFunctionCall(_ value: JSONValue) -> GeminiFunctionCall? {
        guard let name = value["name"]?.stringValue else {
            return nil
        }
        return GeminiFunctionCall(
            id: value["id"]?.stringValue,
            name: name,
            args: value["args"] ?? .null
        )
    }

    // MARK: - Helpers

    /// Gemini Live expects a fully-qualified `models/<id>` model name.
    static func qualifiedModelName(_ model: String) -> String {
        model.hasPrefix("models/") ? model : "models/\(model)"
    }

    private static func encode(_ value: JSONValue) throws -> String {
        let data = try encoder.encode(value)
        return String(decoding: data, as: UTF8.self)
    }
}
