import Foundation
import XCTest

@testable import FamilyAssistant

@MainActor
final class EphemeralTokenTests: XCTestCase {
    private let serverURL = "https://assistant.example.test"
    private let apiToken = "voice-api-token"

    override func setUp() {
        super.setUp()
        resetStoredAuth()
        KeychainHelper.save(key: "fa_api_token", string: apiToken)
        UserDefaults.standard.set(
            ISO8601DateFormatter().string(from: Date().addingTimeInterval(7200)),
            forKey: "fa_token_expiry"
        )
        URLProtocol.registerClass(ChatMockBackendURLProtocol.self)
        ChatMockBackendURLProtocol.reset()
    }

    override func tearDown() {
        ChatMockBackendURLProtocol.reset()
        URLProtocol.unregisterClass(ChatMockBackendURLProtocol.self)
        resetStoredAuth()
        super.tearDown()
    }

    private static let sampleResponse = """
    {
      "token": "auth_tokens/xyz",
      "expires_at": "2026-06-20T12:30:00Z",
      "model": "gemini-live-1",
      "system_instruction": "You are a helpful voice assistant.",
      "tools": [
        {"functionDeclarations": [{"name": "get_weather", "description": "Weather"}]}
      ],
      "config": {
        "model": "gemini-live-1",
        "voice": {"name": "Charon", "language_code": "en-AU"},
        "session": {"max_duration_minutes": 10},
        "transcription": {"input_enabled": true, "output_enabled": false, "language_codes": ["en-AU"], "custom_vocabulary": ["Teija", "Parramatta"]},
        "vad": {"automatic": true, "start_of_speech_sensitivity": "DEFAULT", "silence_duration_ms": 700},
        "car_audio_vad": {"start_of_speech_sensitivity": "START_SENSITIVITY_LOW", "prefix_padding_ms": 300},
        "affective_dialog": {"enabled": true},
        "proactivity": {"enabled": true, "proactive_audio": true},
        "thinking": {"include_thoughts": true, "thinking_level": "LOW"}
      },
      "api_version": "v1beta",
      "profile_id": "default_assistant",
      "voice_reminder_key": "voice_mode_reminder",
      "voice_reminder_after_seconds": 20,
      "voice_session_id": "3f2b1c4e-0000-4000-8000-000000000001"
    }
    """

    func testDecodeEphemeralTokenResponse() throws {
        let token = try JSONDecoder().decode(
            EphemeralToken.self,
            from: Data(Self.sampleResponse.utf8)
        )
        XCTAssertEqual(token.token, "auth_tokens/xyz")
        XCTAssertEqual(token.model, "gemini-live-1")
        XCTAssertEqual(token.systemInstruction, "You are a helpful voice assistant.")
        XCTAssertEqual(token.tools.count, 1)
        XCTAssertEqual(token.config.voiceName, "Charon")
        XCTAssertEqual(token.config.voiceLanguageCode, "en-AU")
        XCTAssertEqual(token.config.maxSessionMinutes, 10)
        XCTAssertTrue(token.config.inputTranscriptionEnabled)
        XCTAssertFalse(token.config.outputTranscriptionEnabled)
        XCTAssertEqual(token.config.inputTranscriptionLanguageCodes, ["en-AU"])
        XCTAssertEqual(token.config.inputTranscriptionCustomVocabulary, ["Teija", "Parramatta"])
        XCTAssertEqual(token.apiVersion, "v1beta")
        XCTAssertEqual(token.config.activityDetection, VoiceActivityDetectionConfig(silenceDurationMs: 700))
        XCTAssertEqual(
            token.config.carAudioActivityDetection,
            VoiceActivityDetectionConfig(startOfSpeechSensitivity: "START_SENSITIVITY_LOW", prefixPaddingMs: 300)
        )
        XCTAssertTrue(token.config.affectiveDialogEnabled)
        XCTAssertEqual(token.config.proactiveAudio, true)
        XCTAssertTrue(token.config.includeThoughts)
        XCTAssertEqual(token.config.thinkingLevel, "LOW")
        XCTAssertNotNil(token.expiresAt)
        XCTAssertEqual(token.profileID, "default_assistant")
        XCTAssertEqual(token.voiceReminderKey, "voice_mode_reminder")
        XCTAssertEqual(token.voiceReminderAfterSeconds, 20)
        XCTAssertEqual(token.voiceSessionID, "3f2b1c4e-0000-4000-8000-000000000001")
    }

    func testDecodeUsesConfigDefaultsWhenSectionsMissing() throws {
        let json = """
        {
          "token": "auth_tokens/abc",
          "expires_at": "2026-06-20T12:30:00Z",
          "model": "m",
          "system_instruction": "s",
          "tools": [],
          "config": {"model": "m"}
        }
        """
        let token = try JSONDecoder().decode(EphemeralToken.self, from: Data(json.utf8))
        XCTAssertEqual(token.config.voiceName, VoiceLiveConfig.defaultVoiceName)
        XCTAssertNil(token.config.voiceLanguageCode)
        XCTAssertEqual(token.config.maxSessionMinutes, VoiceLiveConfig.defaultMaxSessionMinutes)
        XCTAssertTrue(token.config.inputTranscriptionEnabled)
        XCTAssertTrue(token.config.outputTranscriptionEnabled)
        XCTAssertTrue(token.config.inputTranscriptionLanguageCodes.isEmpty)
        XCTAssertTrue(token.config.inputTranscriptionCustomVocabulary.isEmpty)
        XCTAssertNil(token.apiVersion)
        XCTAssertEqual(token.config.activityDetection, VoiceActivityDetectionConfig())
        XCTAssertEqual(token.config.carAudioActivityDetection, VoiceActivityDetectionConfig())
        XCTAssertFalse(token.config.affectiveDialogEnabled)
        XCTAssertNil(token.config.proactiveAudio)
        XCTAssertFalse(token.config.includeThoughts)
        XCTAssertNil(token.config.thinkingLevel)
        XCTAssertTrue(token.tools.isEmpty)
        // A server that predates the fields sends an instruction that never
        // mentions the reminder either, so the client must not invent one.
        XCTAssertNil(token.voiceReminderKey)
        XCTAssertNil(token.voiceReminderAfterSeconds)
    }

    func testDecodeVoiceLiveConfigPreservesCarVADFallbackAndProactivityGating() throws {
        let fallbackJSON = """
        {
          "vad": {"silence_duration_ms": 650},
          "proactivity": {"enabled": false, "proactive_audio": true}
        }
        """
        let fallback = try JSONDecoder().decode(VoiceLiveConfig.self, from: Data(fallbackJSON.utf8))
        XCTAssertEqual(fallback.activityDetection, VoiceActivityDetectionConfig(silenceDurationMs: 650))
        XCTAssertEqual(fallback.carAudioActivityDetection, fallback.activityDetection)
        XCTAssertNil(fallback.proactiveAudio)

        let enabledJSON = """
        {
          "proactivity": {"enabled": true}
        }
        """
        let enabled = try JSONDecoder().decode(VoiceLiveConfig.self, from: Data(enabledJSON.utf8))
        XCTAssertEqual(enabled.proactiveAudio, false)
    }

    func testDecodeVoiceLiveConfigThrowsOnMalformedFields() {
        let malformedPayloads = [
            #"{"voice":{"name":123}}"#,
            #"{"session":{"max_duration_minutes":"ten"}}"#,
            #"{"transcription":{"input_enabled":"yes"}}"#,
            #"{"vad":{"automatic":"yes"}}"#,
            #"{"affective_dialog":{"enabled":1}}"#,
            #"{"proactivity":{"enabled":"yes"}}"#,
            #"{"proactivity":{"enabled":true,"proactive_audio":"yes"}}"#,
            #"{"thinking":{"include_thoughts":1}}"#
        ]
        for json in malformedPayloads {
            XCTAssertThrowsError(
                try JSONDecoder().decode(VoiceLiveConfig.self, from: Data(json.utf8)),
                "Expected DecodingError for \(json)"
            )
        }
    }

    func testFetchEphemeralTokenPostsProfileAndAuthorizes() async throws {
        var capturedBody: [String: Any] = [:]
        ChatMockBackendURLProtocol.respond { request in
            XCTAssertEqual(request.httpMethod, "POST")
            XCTAssertEqual(request.url?.path, "/api/gemini/ephemeral-token")
            XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer \(self.apiToken)")
            capturedBody = (try? JSONSerialization.jsonObject(with: request.bodyData)) as? [String: Any] ?? [:]
            return .json(Self.sampleResponse)
        }

        let token = try await makeClient().fetchEphemeralToken(profileID: "complex_tasks")

        XCTAssertEqual(capturedBody["profile_id"] as? String, "complex_tasks")
        XCTAssertEqual(capturedBody["api_version"] as? String, "v1beta")
        XCTAssertEqual(capturedBody["supports_non_blocking_tools"] as? Bool, true)
        XCTAssertEqual(token.token, "auth_tokens/xyz")
        XCTAssertEqual(token.config.voiceName, "Charon")
    }

    func testFetchEphemeralTokenSurfacesServerError() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .json(#"{"detail":"Voice mode is not configured."}"#, statusCode: 500)
        }

        do {
            _ = try await makeClient().fetchEphemeralToken(profileID: nil)
            XCTFail("Expected a server error.")
        } catch let ChatAPIError.server(statusCode, detail, _) {
            XCTAssertEqual(statusCode, 500)
            XCTAssertEqual(detail, "Voice mode is not configured.")
        }
    }

    func testFetchEphemeralTokenLabelsBlankServerErrorAsVoiceFailure() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            ChatMockResponse(statusCode: 500, data: Data(), headers: [:])
        }

        do {
            _ = try await makeClient().fetchEphemeralToken(profileID: nil)
            XCTFail("Expected a voice session error.")
        } catch let ChatAPIError.validation(message) {
            XCTAssertEqual(message, "Voice session request failed with status 500.")
        }
    }

    func testSaveVoiceSessionPostsTurnsAndReturnsConversationID() async throws {
        var capturedBody: [String: Any] = [:]
        ChatMockBackendURLProtocol.respond { request in
            XCTAssertEqual(request.httpMethod, "POST")
            XCTAssertEqual(request.url?.path, "/api/v1/chat/voice-sessions")
            capturedBody = (try? JSONSerialization.jsonObject(with: request.bodyData)) as? [String: Any] ?? [:]
            return .json(#"{"conversation_id":"web_conv_42","message_count":2}"#)
        }

        let entries = [
            VoiceTranscriptEntry(speaker: .user, text: "hi"),
            VoiceTranscriptEntry(speaker: .assistant, text: "hello", interrupted: true),
        ]
        let conversationID = try await makeClient().saveVoiceSession(
            turns: entries,
            conversationID: nil,
            profileID: "complex_tasks",
            voiceSessionID: "voice-session-1",
            outcome: VoiceSessionOutcome(geminiSessionID: "gemini-1", endReason: "client_ended")
        )

        XCTAssertEqual(conversationID, "web_conv_42")
        let turns = try XCTUnwrap(capturedBody["turns"] as? [[String: Any]])
        XCTAssertEqual(turns.map { $0["role"] as? String }, ["user", "assistant"])
        XCTAssertEqual(turns.map { $0["text"] as? String }, ["hi", "hello"])
        XCTAssertTrue(turns.allSatisfy { ($0["timestamp"] as? String)?.contains("T") == true })
        XCTAssertTrue((capturedBody["client_saved_at"] as? String)?.contains("T") == true)
        XCTAssertEqual(capturedBody["profile_id"] as? String, "complex_tasks")
        XCTAssertEqual(capturedBody["voice_session_id"] as? String, "voice-session-1")
        XCTAssertEqual(turns.map { $0["interrupted"] as? Bool }, [nil, true])
        let outcome = try XCTUnwrap(capturedBody["outcome"] as? [String: Any])
        XCTAssertEqual(outcome["gemini_session_id"] as? String, "gemini-1")
        XCTAssertEqual(outcome["end_reason"] as? String, "client_ended")
    }

    private func makeClient() -> ChatAPIClient {
        let authManager = AuthManager()
        authManager.serverURL = serverURL
        return ChatAPIClient(authManager: authManager)
    }

    private func resetStoredAuth() {
        KeychainHelper.delete(key: "fa_api_token")
        KeychainHelper.delete(key: "fa_refresh_token")
        UserDefaults.standard.removeObject(forKey: "fa_token_expiry")
        UserDefaults.standard.removeObject(forKey: "fa_server_url")
    }
}
