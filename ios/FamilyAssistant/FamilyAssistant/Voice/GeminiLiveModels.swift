import Foundation

/// Decoded response from `POST /api/gemini/ephemeral-token`.
///
/// The backend mints a single-use Gemini ephemeral auth token (its `name`, which
/// begins with `auth_tokens/`) and returns it alongside the model id, the
/// context-injected system instruction, the confirmation-filtered tool
/// declarations (already in Gemini `functionDeclarations` shape), and the live
/// session config. The app connects directly to Gemini with this token.
struct EphemeralToken: Equatable {
    let token: String
    let expiresAt: Date?
    let model: String
    let systemInstruction: String
    /// Tool declarations exactly as the backend formatted them for Gemini. Each
    /// element is typically `{"functionDeclarations": [...]}`; forwarded verbatim
    /// in the setup message.
    let tools: [JSONValue]
    let config: VoiceLiveConfig
    /// Gemini Live API version the ephemeral token was minted against (e.g.
    /// `"v1beta"`). Nil against an older server, which always minted `"v1alpha"`
    /// tokens.
    let apiVersion: String?
    /// The profile the backend resolved this session onto: the requested profile
    /// when it names a real one, the default profile otherwise — so the token
    /// reports the profile whose prompt and tools it actually carries, not the one
    /// that was asked for. Sent back when the transcript is persisted so the saved
    /// conversation is filed under the profile that produced it.
    ///
    /// Nil against a server that predates the field. The caller then falls back to
    /// the profile it requested, which is what such a server resolves too, and a
    /// nil all the way down means the default profile at both ends.
    let profileID: String?
    /// The system instruction tells the model not to guess when another spoken
    /// update is due and to wait until a field of this name appears beside a
    /// tool result. Timing that silence is the client's job, so the backend
    /// serves the key it named and how long the assistant may stay quiet before
    /// it is used. Nil against a server that predates the fields, which serves
    /// an instruction that does not mention the key either.
    let voiceReminderKey: String?
    let voiceReminderAfterSeconds: Int?
    /// The id the backend recorded this call's setup under. Attached to every
    /// voice breadcrumb, tool call and the saved transcript so one id finds the
    /// whole call. Nil against a server that predates the field.
    let voiceSessionID: String?

    init(
        token: String,
        expiresAt: Date?,
        model: String,
        systemInstruction: String,
        tools: [JSONValue],
        config: VoiceLiveConfig,
        apiVersion: String? = nil,
        profileID: String? = nil,
        voiceReminderKey: String? = nil,
        voiceReminderAfterSeconds: Int? = nil,
        voiceSessionID: String? = nil
    ) {
        self.token = token
        self.expiresAt = expiresAt
        self.model = model
        self.systemInstruction = systemInstruction
        self.tools = tools
        self.config = config
        self.apiVersion = apiVersion
        self.profileID = profileID
        self.voiceReminderKey = voiceReminderKey
        self.voiceReminderAfterSeconds = voiceReminderAfterSeconds
        self.voiceSessionID = voiceSessionID
    }
}

extension EphemeralToken: Decodable {
    enum CodingKeys: String, CodingKey {
        case token
        case expiresAt = "expires_at"
        case model
        case systemInstruction = "system_instruction"
        case tools
        case config
        case apiVersion = "api_version"
        case profileID = "profile_id"
        case voiceReminderKey = "voice_reminder_key"
        case voiceReminderAfterSeconds = "voice_reminder_after_seconds"
        case voiceSessionID = "voice_session_id"
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        token = try container.decode(String.self, forKey: .token)
        model = try container.decode(String.self, forKey: .model)
        systemInstruction = try container.decode(String.self, forKey: .systemInstruction)
        tools = try container.decodeIfPresent([JSONValue].self, forKey: .tools) ?? []
        config = try container.decode(VoiceLiveConfig.self, forKey: .config)
        apiVersion = try container.decodeIfPresent(String.self, forKey: .apiVersion)
        profileID = try container.decodeIfPresent(String.self, forKey: .profileID)
        voiceReminderKey = try container.decodeIfPresent(String.self, forKey: .voiceReminderKey)
        voiceReminderAfterSeconds = try container.decodeIfPresent(
            Int.self, forKey: .voiceReminderAfterSeconds
        )
        voiceSessionID = try container.decodeIfPresent(String.self, forKey: .voiceSessionID)
        let expiresRaw = try container.decodeIfPresent(String.self, forKey: .expiresAt)
        expiresAt = expiresRaw.flatMap(VoiceLiveDateParser.date(from:))
    }
}

enum VoiceTransport: String, Decodable {
    case webrtc, websocket
}

struct LiveInteractionSession: Decodable {
    let interactionID: String
    let authToken: String
    let expiresAt: String?
    let model: String
    let apiVersion: String
    let transport: VoiceTransport
    let isDuplex: Bool
    let config: VoiceLiveConfig
    let voiceReminderKey: String?
    let voiceReminderAfterSeconds: Int?
    let voiceSessionID: String?
    let profileID: String?

    enum CodingKeys: String, CodingKey {
        case interactionID = "interaction_id"
        case authToken = "auth_token"
        case expiresAt = "expires_at"
        case model, transport, config
        case apiVersion = "api_version"
        case isDuplex = "is_duplex"
        case voiceReminderKey = "voice_reminder_key"
        case voiceReminderAfterSeconds = "voice_reminder_after_seconds"
        case voiceSessionID = "voice_session_id"
        case profileID = "profile_id"
    }

    var effectiveTransport: VoiceTransport {
        #if os(watchOS)
        .websocket
        #else
        transport
        #endif
    }

    func endpoint(for transport: VoiceTransport) throws -> URL {
        var components = URLComponents()
        components.scheme = transport == .websocket ? "wss" : "https"
        components.host = GeminiLiveClient.defaultHost
        components.path = "/v1beta/interactions/" + (transport == .websocket ? "live" : "\(interactionID):webrtc")
        components.queryItems = [URLQueryItem(name: "auth_token", value: authToken)]
        guard let url = components.url else { throw GeminiLiveError.invalidEndpoint }
        return url
    }
}

/// The subset of the backend's `GeminiLiveConfig` the native client consumes.
struct VoiceLiveConfig: Equatable, Decodable {
    enum APIMode: String, Decodable { case bidi, interactions }
    let apiMode: APIMode
    let transport: VoiceTransport
    let voiceName: String
    /// BCP-47 code for the language and accent the assistant speaks in. Nil
    /// leaves it to Gemini.
    let voiceLanguageCode: String?
    let maxSessionMinutes: Int
    let inputTranscriptionEnabled: Bool
    let outputTranscriptionEnabled: Bool
    /// BCP-47 codes for the user's speech. Empty lets Gemini auto-detect, which
    /// misreads short or noisy phrases as another language.
    let inputTranscriptionLanguageCodes: [String]
    /// Domain-specific phrases (family names, suburbs, Home Assistant devices)
    /// that bias input speech recognition.
    let inputTranscriptionCustomVocabulary: [String]
    let activityDetection: VoiceActivityDetectionConfig
    /// Replaces ``activityDetection`` when the audio runs through a car, whose
    /// microphone hears the assistant from the cabin speakers.
    let carAudioActivityDetection: VoiceActivityDetectionConfig
    /// Lets the model adapt its tone to the user's.
    let affectiveDialogEnabled: Bool
    /// Nil leaves proactivity unconfigured; otherwise whether the model may
    /// decide not to answer audio that was not meant for it.
    let proactiveAudio: Bool?
    /// Asks for thought summaries. They arrive as text parts marked `thought`,
    /// which the codec ignores along with every other non-audio part.
    let includeThoughts: Bool
    /// Background reasoning level for Gemini 4 Live (`"LOW"`, `"MEDIUM"`, or
    /// `"HIGH"`). Nil keeps fast default mode.
    let thinkingLevel: String?

    init(
        voiceName: String,
        voiceLanguageCode: String? = nil,
        maxSessionMinutes: Int,
        inputTranscriptionEnabled: Bool,
        outputTranscriptionEnabled: Bool,
        inputTranscriptionLanguageCodes: [String] = [],
        inputTranscriptionCustomVocabulary: [String] = [],
        activityDetection: VoiceActivityDetectionConfig = VoiceActivityDetectionConfig(),
        carAudioActivityDetection: VoiceActivityDetectionConfig = VoiceActivityDetectionConfig(),
        affectiveDialogEnabled: Bool = false,
        proactiveAudio: Bool? = nil,
        includeThoughts: Bool = false,
        thinkingLevel: String? = nil
    ) {
        apiMode = .bidi
        transport = .webrtc
        self.voiceName = voiceName
        self.voiceLanguageCode = voiceLanguageCode
        self.maxSessionMinutes = maxSessionMinutes
        self.inputTranscriptionEnabled = inputTranscriptionEnabled
        self.outputTranscriptionEnabled = outputTranscriptionEnabled
        self.inputTranscriptionLanguageCodes = inputTranscriptionLanguageCodes
        self.inputTranscriptionCustomVocabulary = inputTranscriptionCustomVocabulary
        self.activityDetection = activityDetection
        self.carAudioActivityDetection = carAudioActivityDetection
        self.affectiveDialogEnabled = affectiveDialogEnabled
        self.proactiveAudio = proactiveAudio
        self.includeThoughts = includeThoughts
        self.thinkingLevel = thinkingLevel
    }

    private enum CodingKeys: String, CodingKey {
        case model
        case apiMode = "api_mode"
        case voice, session, transcription, transport
        case vad
        case carAudioVAD = "car_audio_vad"
        case affectiveDialog = "affective_dialog"
        case proactivity, thinking
    }

    private enum EnabledKeys: String, CodingKey { case enabled }
    private enum ProactivityKeys: String, CodingKey {
        case enabled
        case proactiveAudio = "proactive_audio"
    }
    private enum ThinkingKeys: String, CodingKey {
        case includeThoughts = "include_thoughts"
        case thinkingLevel = "thinking_level"
    }

    private enum VoiceKeys: String, CodingKey {
        case name
        case languageCode = "language_code"
    }
    private enum SessionKeys: String, CodingKey { case maxDurationMinutes = "max_duration_minutes" }
    private enum TranscriptionKeys: String, CodingKey {
        case inputEnabled = "input_enabled"
        case outputEnabled = "output_enabled"
        case languageCodes = "language_codes"
        case customVocabulary = "custom_vocabulary"
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)

        let rawAPIMode = try container.decodeIfPresent(String.self, forKey: .apiMode)
        let modelName = try container.decodeIfPresent(String.self, forKey: .model)
        switch rawAPIMode {
        case "interactions":
            apiMode = .interactions
        case "auto":
            apiMode = modelName == "gemini-live-duplex-1" ? .interactions : .bidi
        default:
            apiMode = .bidi
        }
        transport = (try? container.decodeIfPresent(VoiceTransport.self, forKey: .transport)) ?? .webrtc
        if let voice = try? container.nestedContainer(keyedBy: VoiceKeys.self, forKey: .voice) {
            voiceName = try voice.decodeIfPresent(String.self, forKey: .name) ?? Self.defaultVoiceName
            voiceLanguageCode = try voice.decodeIfPresent(String.self, forKey: .languageCode)
        } else {
            voiceName = Self.defaultVoiceName
            voiceLanguageCode = nil
        }

        if let session = try? container.nestedContainer(keyedBy: SessionKeys.self, forKey: .session) {
            maxSessionMinutes = try session.decodeIfPresent(Int.self, forKey: .maxDurationMinutes)
                ?? Self.defaultMaxSessionMinutes
        } else {
            maxSessionMinutes = Self.defaultMaxSessionMinutes
        }

        if let transcription = try? container.nestedContainer(
            keyedBy: TranscriptionKeys.self,
            forKey: .transcription
        ) {
            inputTranscriptionEnabled = try transcription.decodeIfPresent(Bool.self, forKey: .inputEnabled) ?? true
            outputTranscriptionEnabled = try transcription.decodeIfPresent(Bool.self, forKey: .outputEnabled) ?? true
            inputTranscriptionLanguageCodes = try transcription.decodeIfPresent(
                [String].self,
                forKey: .languageCodes
            ) ?? []
            inputTranscriptionCustomVocabulary = try transcription.decodeIfPresent(
                [String].self,
                forKey: .customVocabulary
            ) ?? []
        } else {
            inputTranscriptionEnabled = true
            outputTranscriptionEnabled = true
            inputTranscriptionLanguageCodes = []
            inputTranscriptionCustomVocabulary = []
        }

        activityDetection = try container.decodeIfPresent(VoiceActivityDetectionConfig.self, forKey: .vad)
            ?? VoiceActivityDetectionConfig()
        carAudioActivityDetection = try container.decodeIfPresent(
            VoiceActivityDetectionConfig.self,
            forKey: .carAudioVAD
        ) ?? activityDetection

        if let affective = try? container.nestedContainer(keyedBy: EnabledKeys.self, forKey: .affectiveDialog) {
            affectiveDialogEnabled = try affective.decodeIfPresent(Bool.self, forKey: .enabled) ?? false
        } else {
            affectiveDialogEnabled = false
        }
        if let proactivity = try? container.nestedContainer(keyedBy: ProactivityKeys.self, forKey: .proactivity),
           try proactivity.decodeIfPresent(Bool.self, forKey: .enabled) == true {
            proactiveAudio = try proactivity.decodeIfPresent(Bool.self, forKey: .proactiveAudio) ?? false
        } else {
            proactiveAudio = nil
        }
        if let thinking = try? container.nestedContainer(keyedBy: ThinkingKeys.self, forKey: .thinking) {
            includeThoughts = try thinking.decodeIfPresent(Bool.self, forKey: .includeThoughts) ?? false
            thinkingLevel = try thinking.decodeIfPresent(String.self, forKey: .thinkingLevel)
        } else {
            includeThoughts = false
            thinkingLevel = nil
        }
    }

    static let defaultVoiceName = "Puck"
    static let defaultMaxSessionMinutes = 15
}

/// The backend's voice activity detection block, which decides when the user
/// has started talking (interrupting the assistant) and when they have finished.
/// Sensitivities are the backend's strings, validated when they are put on the
/// wire so a value this client does not know is reported rather than dropped.
struct VoiceActivityDetectionConfig: Equatable, Decodable {
    var automatic = true
    var startOfSpeechSensitivity = "DEFAULT"
    var endOfSpeechSensitivity = "DEFAULT"
    var prefixPaddingMs: Int?
    var silenceDurationMs: Int?

    init(
        automatic: Bool = true,
        startOfSpeechSensitivity: String = "DEFAULT",
        endOfSpeechSensitivity: String = "DEFAULT",
        prefixPaddingMs: Int? = nil,
        silenceDurationMs: Int? = nil
    ) {
        self.automatic = automatic
        self.startOfSpeechSensitivity = startOfSpeechSensitivity
        self.endOfSpeechSensitivity = endOfSpeechSensitivity
        self.prefixPaddingMs = prefixPaddingMs
        self.silenceDurationMs = silenceDurationMs
    }

    private enum CodingKeys: String, CodingKey {
        case automatic
        case startOfSpeechSensitivity = "start_of_speech_sensitivity"
        case endOfSpeechSensitivity = "end_of_speech_sensitivity"
        case prefixPaddingMs = "prefix_padding_ms"
        case silenceDurationMs = "silence_duration_ms"
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        automatic = try container.decodeIfPresent(Bool.self, forKey: .automatic) ?? true
        startOfSpeechSensitivity = try container.decodeIfPresent(String.self, forKey: .startOfSpeechSensitivity)
            ?? "DEFAULT"
        endOfSpeechSensitivity = try container.decodeIfPresent(String.self, forKey: .endOfSpeechSensitivity)
            ?? "DEFAULT"
        prefixPaddingMs = try container.decodeIfPresent(Int.self, forKey: .prefixPaddingMs)
        silenceDurationMs = try container.decodeIfPresent(Int.self, forKey: .silenceDurationMs)
    }
}

/// A setting in ``VoiceActivityDetectionConfig`` that could not be honoured.
/// The session still starts, on Gemini's default for that setting.
enum VoiceActivityDetectionIssue: LocalizedError, Equatable {
    case unknownStartSensitivity(String)
    case unknownEndSensitivity(String)
    /// Push-to-talk needs the client to mark speech itself, which this client
    /// has no control for.
    case manualDetectionUnsupported

    var telemetryName: String {
        switch self {
        case .unknownStartSensitivity: "unknown_start_sensitivity"
        case .unknownEndSensitivity: "unknown_end_sensitivity"
        case .manualDetectionUnsupported: "manual_detection_unsupported"
        }
    }

    var errorDescription: String? {
        switch self {
        case .unknownStartSensitivity(let value):
            "Unknown start_of_speech_sensitivity '\(value)'; using Gemini's default."
        case .unknownEndSensitivity(let value):
            "Unknown end_of_speech_sensitivity '\(value)'; using Gemini's default."
        case .manualDetectionUnsupported:
            "vad.automatic is false, which the native app does not support; keeping automatic detection."
        }
    }
}

/// A function call requested by Gemini during a live turn.
struct GeminiFunctionCall: Equatable {
    /// Correlates the response back to the request. Absent for some legacy frames.
    let id: String?
    let name: String
    /// Call arguments as an object (or `.null` when the model sends no args).
    let args: JSONValue
}

/// A tool result sent back to Gemini after executing a `GeminiFunctionCall`.
struct GeminiFunctionResponse: Equatable {
    let id: String?
    let name: String
    /// The response payload object, e.g. `{"result": ...}` or `{"error": ...}`.
    let response: JSONValue
}

/// A parsed message from the Gemini Live server. A single wire frame may yield
/// several events (e.g. an audio chunk plus an output transcription plus
/// `turnComplete`), so the codec returns an ordered array.
enum GeminiLiveServerEvent: Equatable {
    /// The session is established; safe to start streaming microphone audio.
    case setupComplete
    case caption(LiveCaption)
    case interactionCompleted
    case interactionCancelled
    /// What `setupComplete` said about the session, emitted right after it when
    /// it said anything: Gemini's own session id, and the model version if it
    /// ever reports one (the configured model name can be an alias).
    case sessionInfo(geminiSessionID: String?, modelVersion: String?)
    /// A chunk of assistant speech: 24 kHz, mono, signed 16-bit little-endian PCM.
    case audio(Data)
    /// Incremental transcript of the user's speech.
    case inputTranscription(String)
    /// Incremental transcript of the assistant's speech.
    case outputTranscription(String)
    /// The model finished a turn. `reason` is Gemini's `turnCompleteReason`
    /// when it gives one, such as `NEED_MORE_INPUT` or `MALFORMED_FUNCTION_CALL`;
    /// `waitingForInput` is whether the same message also carried that flag;
    /// `interactionStatus` is Gemini 4 Live's session activity status
    /// (`IN_PROGRESS`, `REQUIRES_ACTION`, or `IDLE`) when present.
    case turnComplete(reason: String?, waitingForInput: Bool, interactionStatus: String?)
    /// A standalone `interactionStatus` update without `turnComplete`.
    case interactionStatus(String)
    /// The model is not generating because it expects the user to say more,
    /// sent without a turnComplete.
    case waitingForInput
    /// The model finished generating (may precede audio fully draining).
    case generationComplete
    /// The user barged in; any buffered assistant audio should be discarded.
    case interrupted
    /// The model wants to invoke one or more tools.
    case toolCall([GeminiFunctionCall])
    /// Previously issued tool calls were cancelled by these ids.
    case toolCallCancellation([String])
    /// The server is about to drop the connection (session limit, maintenance).
    case goAway(timeLeft: String?)
}

/// Shared ISO-8601 parsing for voice payloads, tolerant of fractional seconds.
enum VoiceLiveDateParser {
    private static let withFractional: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter
    }()

    private static let plain: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        return formatter
    }()

    static func date(from string: String) -> Date? {
        withFractional.date(from: string) ?? plain.date(from: string)
    }
}
