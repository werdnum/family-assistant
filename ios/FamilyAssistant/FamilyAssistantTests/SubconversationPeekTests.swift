import Foundation
import XCTest

@testable import FamilyAssistant

@MainActor
final class SubconversationPeekTests: XCTestCase {
    private let serverURL = "https://assistant.example.test"
    private let apiToken = "peek-test-token"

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

    private func makeAuthManager() -> AuthManager {
        let auth = AuthManager()
        auth.serverURL = serverURL
        return auth
    }

    private func resetStoredAuth() {
        KeychainHelper.delete(key: "fa_api_token")
        KeychainHelper.delete(key: "fa_refresh_token")
        UserDefaults.standard.removeObject(forKey: "fa_token_expiry")
        UserDefaults.standard.removeObject(forKey: "fa_server_url")
    }

    private func waitUntil(
        timeout: TimeInterval = 5.0,
        _ condition: @escaping @MainActor () -> Bool
    ) async throws {
        let deadline = Date().addingTimeInterval(timeout)
        while !condition() {
            if Date() > deadline {
                XCTFail("Timed out waiting for condition")
                return
            }
            try await Task.sleep(for: .milliseconds(20))
        }
    }

    func testPendingDelegationDecodesSubconversationID() throws {
        let json = """
        {
          "conversation_id": "conv-1",
          "delegations": [
            {
              "delegation_id": "deleg-1",
              "target_profile_id": "engineer",
              "status": "running",
              "request_preview": "Check logs",
              "created_at": "2026-11-20T09:00:00Z",
              "started_at": "2026-11-20T09:00:02Z",
              "completed_at": null,
              "cancel_requested": false,
              "children_total": 0,
              "children_finished": 0,
              "subconversation_id": "sub-abc"
            }
          ]
        }
        """
        let decoded = try JSONDecoder.chatDecoder.decode(
            ChatPendingDelegationsResponse.self,
            from: Data(json.utf8)
        )
        XCTAssertEqual(decoded.delegations.count, 1)
        XCTAssertEqual(decoded.delegations[0].subconversationID, "sub-abc")
    }

    func testPeekStreamsLiveTokensToolCallsAndReloadsOnCompletion() async throws {
        let streamController = HangingStream()
        var messagesFetches = 0
        var capturedFromSeq: String?
        let userRow = #"{"internal_id":10,"role":"user","content":"Diagnose schedule","timestamp":"2026-11-20T09:00:02Z","turn_id":"sub-turn-1"}"#
        let assistantRow = #"{"internal_id":11,"role":"assistant","content":"The cron job was paused.","timestamp":"2026-11-20T09:00:20Z","turn_id":"sub-turn-1","processing_profile_id":"engineer"}"#

        ChatMockBackendURLProtocol.respond { request in
            let path = request.url?.path ?? ""
            if path == "/api/v1/chat/conversations/conv-peek/subconversations/sub-1/messages" {
                messagesFetches += 1
                if messagesFetches == 1 {
                    return .json(self.snapshotJSON(
                        conversationID: "conv-peek",
                        subconversationID: "sub-1",
                        delegationID: "deleg-1",
                        delegationStatus: "running",
                        requestText: "Diagnose schedule",
                        activeTurnsJSON: #"[{"turn_id":"sub-turn-1","started_at":"2026-11-20T09:00:02Z","first_seq":0,"latest_seq":1,"status":"running"}]"#,
                        messages: [userRow]
                    ))
                }
                return .json(self.snapshotJSON(
                    conversationID: "conv-peek",
                    subconversationID: "sub-1",
                    delegationID: "deleg-1",
                    delegationStatus: "completed",
                    requestText: "Diagnose schedule",
                    activeTurnsJSON: "[]",
                    messages: [userRow, assistantRow]
                ))
            }

            if path == "/api/v1/chat/conversations/conv-peek/subconversations/sub-1/stream" {
                let items = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?.queryItems ?? []
                capturedFromSeq = items.first { $0.name == "from_seq" }?.value
                return .hangingStream(
                    """
                    event: heartbeat
                    data: {}

                    event: text
                    data: {"seq":1,"turn_id":"sub-turn-1","content":"Checking logs… "}

                    event: tool_call
                    data: {"seq":2,"turn_id":"sub-turn-1","tool_call":{"id":"tc-1","type":"function","function":{"name":"read_error_logs","arguments":"{}"}}}

                    event: tool_result
                    data: {"seq":3,"turn_id":"sub-turn-1","tool_call_id":"tc-1","result":"No errors","outcome":"succeeded"}

                    event: text
                    data: {"seq":4,"turn_id":"sub-turn-1","content":"All clear."}

                    """,
                    controller: streamController
                )
            }

            return .json("{}", statusCode: 404)
        }

        let vm = makePeekViewModel(
            conversationID: "conv-peek",
            subconversationID: "sub-1",
            delegationID: "deleg-1",
            requestPreview: "Diagnose schedule",
            reconnectBaseDelaySeconds: 1.0
        )

        vm.start()
        defer {
            vm.stop()
            streamController.finish()
        }

        try await waitUntil {
            vm.messages.last?.text.contains("All clear.") == true
        }
        XCTAssertEqual(capturedFromSeq, "0")
        XCTAssertTrue(vm.isStreaming)
        let liveBubble = try XCTUnwrap(vm.messages.last)
        XCTAssertEqual(liveBubble.toolCalls.count, 1)
        XCTAssertEqual(liveBubble.toolCalls.first?.status, .succeeded)

        streamController.finish(
            appending: """
            event: turn_ended
            data: {"seq":5,"turn_id":"sub-turn-1","status":"complete"}

            """
        )

        try await waitUntil { vm.isTerminal && !vm.isStreaming }
        XCTAssertEqual(vm.statusLabel, "Completed")
        XCTAssertEqual(vm.messages.last?.text, "The cron job was paused.")
        XCTAssertGreaterThanOrEqual(messagesFetches, 2)
    }

    func testPeekRetriesTerminalSnapshotAfterTransientFailure() async throws {
        let streamController = HangingStream()
        var messagesFetches = 0
        let assistantRow = #"{"internal_id":21,"role":"assistant","content":"Recovered after transient failure.","timestamp":"2026-11-20T09:00:20Z","turn_id":"sub-turn-retry","processing_profile_id":"engineer"}"#

        ChatMockBackendURLProtocol.respond { request in
            let path = request.url?.path ?? ""
            if path == "/api/v1/chat/conversations/conv-retry/subconversations/sub-retry/messages" {
                messagesFetches += 1
                if messagesFetches == 1 {
                    return .json(self.snapshotJSON(
                        conversationID: "conv-retry",
                        subconversationID: "sub-retry",
                        delegationID: "deleg-retry",
                        delegationStatus: "running",
                        requestText: "Check retry",
                        activeTurnsJSON: #"[{"turn_id":"sub-turn-retry","started_at":"2026-11-20T09:00:02Z","first_seq":0,"latest_seq":1,"status":"running"}]"#,
                        messages: []
                    ))
                }
                if messagesFetches == 2 {
                    return .json(#"{"detail":"temporary error"}"#, statusCode: 503)
                }
                return .json(self.snapshotJSON(
                    conversationID: "conv-retry",
                    subconversationID: "sub-retry",
                    delegationID: "deleg-retry",
                    delegationStatus: "completed",
                    requestText: "Check retry",
                    activeTurnsJSON: "[]",
                    messages: [assistantRow]
                ))
            }

            if path == "/api/v1/chat/conversations/conv-retry/subconversations/sub-retry/stream" {
                // Keep stream open after turn_ended to verify the client exits
                // the stream and retries the snapshot instead of waiting forever.
                return .hangingStream(
                    """
                    event: heartbeat
                    data: {}

                    event: text
                    data: {"seq":1,"turn_id":"sub-turn-retry","content":"Recovered after transient failure."}

                    event: turn_ended
                    data: {"seq":2,"turn_id":"sub-turn-retry","status":"complete"}

                    """,
                    controller: streamController
                )
            }

            return .json("{}", statusCode: 404)
        }

        let vm = makePeekViewModel(
            conversationID: "conv-retry",
            subconversationID: "sub-retry",
            delegationID: "deleg-retry",
            requestPreview: "Check retry"
        )

        vm.start()
        defer {
            vm.stop()
            streamController.finish()
        }

        try await waitUntil { vm.isTerminal && !vm.isListening }
        XCTAssertEqual(vm.statusLabel, "Completed")
        XCTAssertEqual(vm.messages.last?.text, "Recovered after transient failure.")
        XCTAssertEqual(messagesFetches, 3)
    }

    func testPeekStream401RefreshesTokenAndReconnects() async throws {
        KeychainHelper.save(key: "fa_refresh_token", string: "peek-refresh-token")
        let lock = NSLock()
        var streamAuthHeaders: [String] = []
        var refreshRequests = 0
        var messagesFetches = 0
        let assistantRow = #"{"internal_id":30,"role":"assistant","content":"Done after token refresh.","timestamp":"2026-11-20T09:00:10Z","turn_id":"sub-turn-auth","processing_profile_id":"engineer"}"#

        ChatMockBackendURLProtocol.respond { request in
            let path = request.url?.path ?? ""
            if path == "/api/auth/refresh" {
                lock.withLock { refreshRequests += 1 }
                return .json(#"{"api_token":"rotated-peek-token","refresh_token":"rotated-refresh","expires_in":7200}"#)
            }
            if path == "/api/v1/chat/conversations/conv-auth/subconversations/sub-auth/messages" {
                let fetch = lock.withLock { () -> Int in
                    messagesFetches += 1
                    return messagesFetches
                }
                let status = fetch == 1 ? "running" : "completed"
                let activeTurns = fetch == 1
                    ? #"[{"turn_id":"sub-turn-auth","status":"running","started_at":"2026-11-20T09:00:02Z","first_seq":1,"latest_seq":1}]"#
                    : "[]"
                return .json(self.snapshotJSON(
                    conversationID: "conv-auth",
                    subconversationID: "sub-auth",
                    delegationID: "deleg-auth",
                    delegationStatus: status,
                    requestText: "Check auth",
                    activeTurnsJSON: activeTurns,
                    messages: [assistantRow]
                ))
            }
            if path == "/api/v1/chat/conversations/conv-auth/subconversations/sub-auth/stream" {
                let authHeader = request.value(forHTTPHeaderField: "Authorization") ?? ""
                let attempt = lock.withLock { () -> Int in
                    streamAuthHeaders.append(authHeader)
                    return streamAuthHeaders.count
                }
                if attempt == 1 {
                    return .json(#"{"detail":"expired"}"#, statusCode: 401)
                }
                return .text(
                    """
                    event: text
                    data: {"seq":1,"turn_id":"sub-turn-auth","content":"Done after token refresh."}

                    event: turn_ended
                    data: {"seq":2,"turn_id":"sub-turn-auth","status":"complete"}

                    """
                )
            }
            return .json("{}", statusCode: 404)
        }

        let auth = makeAuthManager()
        let vm = makePeekViewModel(
            conversationID: "conv-auth",
            subconversationID: "sub-auth",
            delegationID: "deleg-auth",
            requestPreview: "Check auth",
            auth: auth
        )

        vm.start()
        defer { vm.stop() }

        try await waitUntil { vm.isTerminal && !vm.isListening }
        XCTAssertEqual(lock.withLock { refreshRequests }, 1)
        XCTAssertEqual(
            lock.withLock { streamAuthHeaders },
            ["Bearer \(apiToken)", "Bearer rotated-peek-token"],
            "peek stream must refresh and reconnect with the rotated bearer token"
        )
        XCTAssertFalse(auth.authRequired)
        XCTAssertEqual(vm.statusLabel, "Completed")
    }

    func testPeekStream401WithRejectedRefreshLatchesAuthRequiredAndStops() async throws {
        KeychainHelper.save(key: "fa_refresh_token", string: "revoked-refresh-token")
        let lock = NSLock()
        var streamAttempts = 0
        var refreshRequests = 0

        ChatMockBackendURLProtocol.respond { request in
            let path = request.url?.path ?? ""
            if path == "/api/auth/refresh" {
                lock.withLock { refreshRequests += 1 }
                return .json(#"{"detail":"revoked"}"#, statusCode: 401)
            }
            if path == "/api/v1/chat/conversations/conv-revoked/subconversations/sub-revoked/messages" {
                return .json(self.snapshotJSON(
                    conversationID: "conv-revoked",
                    subconversationID: "sub-revoked",
                    delegationID: "deleg-revoked",
                    delegationStatus: "running",
                    requestText: "Check revoked",
                    activeTurnsJSON: #"[{"turn_id":"sub-turn-revoked","status":"running","started_at":"2026-11-20T09:00:02Z","first_seq":1,"latest_seq":1}]"#,
                    messages: []
                ))
            }
            if path == "/api/v1/chat/conversations/conv-revoked/subconversations/sub-revoked/stream" {
                lock.withLock { streamAttempts += 1 }
                return .json(#"{"detail":"expired"}"#, statusCode: 401)
            }
            return .json("{}", statusCode: 404)
        }

        let auth = makeAuthManager()
        let vm = makePeekViewModel(
            conversationID: "conv-revoked",
            subconversationID: "sub-revoked",
            delegationID: "deleg-revoked",
            requestPreview: "Check revoked",
            auth: auth,
            reconnectBaseDelaySeconds: 10
        )

        vm.start()
        defer { vm.stop() }

        try await waitUntil { auth.authRequired && !vm.isListening }
        XCTAssertEqual(lock.withLock { streamAttempts }, 1)
        XCTAssertEqual(lock.withLock { refreshRequests }, 1)
    }

    func testPeekBackgroundStopClearsLiveBubbleAndTerminalReturnShowsFinalMessageOnce() async throws {
        let stream1 = HangingStream()
        let lock = NSLock()
        var messagesFetches = 0
        let userRow = #"{"internal_id":10,"role":"user","content":"Diagnose schedule","timestamp":"2026-11-20T09:00:02Z","turn_id":"sub-turn-bg"}"#
        let finalRow = #"{"internal_id":11,"role":"assistant","content":"The cron job is fixed.","timestamp":"2026-11-20T09:00:20Z","turn_id":"sub-turn-bg","processing_profile_id":"engineer"}"#

        ChatMockBackendURLProtocol.respond { request in
            let path = request.url?.path ?? ""
            if path == "/api/v1/chat/conversations/conv-bg/subconversations/sub-bg/messages" {
                let fetch = lock.withLock { () -> Int in
                    messagesFetches += 1
                    return messagesFetches
                }
                if fetch == 1 {
                    return .json(self.snapshotJSON(
                        conversationID: "conv-bg",
                        subconversationID: "sub-bg",
                        delegationStatus: "running",
                        activeTurnsJSON: #"[{"turn_id":"sub-turn-bg","started_at":"2026-11-20T09:00:02Z","first_seq":0,"latest_seq":0,"status":"running"}]"#,
                        messages: [userRow]
                    ))
                }
                return .json(self.snapshotJSON(
                    conversationID: "conv-bg",
                    subconversationID: "sub-bg",
                    delegationStatus: "completed",
                    activeTurnsJSON: "[]",
                    messages: [userRow, finalRow]
                ))
            }
            if path == "/api/v1/chat/conversations/conv-bg/subconversations/sub-bg/stream" {
                return .hangingStream("event: heartbeat\ndata: {}\n\n", controller: stream1)
            }
            return .json("{}", statusCode: 404)
        }

        let vm = makePeekViewModel(conversationID: "conv-bg", subconversationID: "sub-bg")
        vm.start()
        defer {
            vm.stop()
            stream1.finish()
        }

        try await waitUntil { vm.isListening && vm.isStreaming && vm.messages.count == 2 }
        XCTAssertEqual(vm.messages.last?.isLoading, true)

        vm.stop()
        XCTAssertFalse(vm.isListening)
        XCTAssertFalse(vm.isStreaming)
        XCTAssertEqual(vm.messages.map(\.text), ["Diagnose schedule"])
        XCTAssertTrue(vm.messages.allSatisfy { !$0.isLoading })

        vm.start()
        try await waitUntil { vm.isTerminal && !vm.isListening }
        XCTAssertEqual(vm.statusLabel, "Completed")
        XCTAssertFalse(vm.isStreaming)
        XCTAssertEqual(vm.messages.filter { $0.role == .assistant }.map(\.text), ["The cron job is fixed."])
        XCTAssertTrue(vm.messages.allSatisfy { !$0.isLoading && $0.status == .complete })
        XCTAssertEqual(lock.withLock { messagesFetches }, 2)
    }

    func testPeekBackgroundStopAndForegroundResumeContinuesRunningTurn() async throws {
        let stream1 = HangingStream()
        let stream2 = HangingStream()
        let lock = NSLock()
        var messagesFetches = 0
        var streamConnections = 0
        let userRow = #"{"internal_id":10,"role":"user","content":"Resume check","timestamp":"2026-11-20T09:00:02Z","turn_id":"sub-turn-resume"}"#
        let finalRow = #"{"internal_id":11,"role":"assistant","content":"Final resumed text.","timestamp":"2026-11-20T09:00:20Z","turn_id":"sub-turn-resume","processing_profile_id":"engineer"}"#
        let runningJSON = snapshotJSON(
            conversationID: "conv-resume",
            subconversationID: "sub-resume",
            delegationStatus: "running",
            activeTurnsJSON: #"[{"turn_id":"sub-turn-resume","started_at":"2026-11-20T09:00:02Z","first_seq":0,"latest_seq":1,"status":"running"}]"#,
            messages: [userRow]
        )

        ChatMockBackendURLProtocol.respond { request in
            let path = request.url?.path ?? ""
            if path == "/api/v1/chat/conversations/conv-resume/subconversations/sub-resume/messages" {
                let fetch = lock.withLock { () -> Int in
                    messagesFetches += 1
                    return messagesFetches
                }
                if fetch <= 2 {
                    return .json(runningJSON)
                }
                return .json(self.snapshotJSON(
                    conversationID: "conv-resume",
                    subconversationID: "sub-resume",
                    delegationStatus: "completed",
                    activeTurnsJSON: "[]",
                    messages: [userRow, finalRow]
                ))
            }
            if path == "/api/v1/chat/conversations/conv-resume/subconversations/sub-resume/stream" {
                let connection = lock.withLock { () -> Int in
                    streamConnections += 1
                    return streamConnections
                }
                if connection == 1 {
                    return .hangingStream(
                        """
                        event: text
                        data: {"seq":1,"turn_id":"sub-turn-resume","content":"Partial "}

                        """,
                        controller: stream1
                    )
                }
                return .hangingStream(
                    """
                    event: text
                    data: {"seq":1,"turn_id":"sub-turn-resume","content":"Final resumed text."}

                    """,
                    controller: stream2
                )
            }
            return .json("{}", statusCode: 404)
        }

        let vm = makePeekViewModel(conversationID: "conv-resume", subconversationID: "sub-resume")
        vm.start()
        defer {
            vm.stop()
            stream1.finish()
            stream2.finish()
        }

        try await waitUntil { vm.messages.last?.text == "Partial " }
        vm.stop()
        XCTAssertFalse(vm.isListening)
        XCTAssertFalse(vm.isStreaming)
        XCTAssertEqual(vm.messages.map(\.text), ["Resume check"])

        vm.start()
        try await waitUntil { vm.messages.last?.text == "Final resumed text." }
        stream2.finish(
            appending: """
            event: turn_ended
            data: {"seq":2,"turn_id":"sub-turn-resume","status":"complete"}

            """
        )

        try await waitUntil { vm.isTerminal && !vm.isListening }
        XCTAssertEqual(vm.messages.filter { $0.role == .assistant }.map(\.text), ["Final resumed text."])
        XCTAssertTrue(vm.messages.allSatisfy { !$0.isLoading && $0.status == .complete })
        XCTAssertEqual(lock.withLock { messagesFetches }, 3)
    }

    func testPeekLateFailedTurnEndRefreshCannotMutateNextGenerationLiveTurn() async throws {
        try await assertLateRefreshFailureDoesNotMutateNextGeneration(
            triggerSSE: """
            event: text
            data: {"seq":1,"turn_id":"sub-turn-1","content":"Old turn"}

            event: turn_ended
            data: {"seq":2,"turn_id":"sub-turn-1","status":"complete"}

            """,
            errorToRelease: ChatAPIError.server(statusCode: 503, detail: "late turn_ended failure", retryAfter: nil)
        )
    }

    func testPeekLateCancelledMessageRefreshCannotTriggerReconcileOnNextGeneration() async throws {
        try await assertLateRefreshFailureDoesNotMutateNextGeneration(
            triggerSSE: """
            event: message
            data: {"seq":1,"turn_id":"sub-turn-1"}

            """,
            errorToRelease: CancellationError()
        )
    }

    private func assertLateRefreshFailureDoesNotMutateNextGeneration(
        triggerSSE: String,
        errorToRelease: Error
    ) async throws {
        let stream1 = HangingStream()
        let stream2 = HangingStream()
        let lock = NSLock()
        var streamConnections = 0
        var snapshotFetches = 0
        var parkedContinuation: CheckedContinuation<ChatSubconversationMessagesResponse, Error>?
        let userRow = #"{"internal_id":10,"role":"user","content":"Check late failure","timestamp":"2026-11-20T09:00:02Z","turn_id":"sub-turn-1"}"#
        let finalRow = #"{"internal_id":11,"role":"assistant","content":"New turn completed.","timestamp":"2026-11-20T09:00:25Z","turn_id":"sub-turn-2","processing_profile_id":"engineer"}"#

        ChatMockBackendURLProtocol.respond { request in
            let path = request.url?.path ?? ""
            if path == "/api/v1/chat/conversations/conv-race/subconversations/sub-race/messages" {
                let fetch = lock.withLock { () -> Int in
                    snapshotFetches += 1
                    return snapshotFetches
                }
                if fetch == 1 {
                    return .json(self.snapshotJSON(
                        conversationID: "conv-race",
                        subconversationID: "sub-race",
                        delegationStatus: "running",
                        activeTurnsJSON: #"[{"turn_id":"sub-turn-1","started_at":"2026-11-20T09:00:02Z","first_seq":0,"latest_seq":1,"status":"running"}]"#,
                        messages: [userRow]
                    ))
                }
                if fetch == 3 {
                    return .json(self.snapshotJSON(
                        conversationID: "conv-race",
                        subconversationID: "sub-race",
                        delegationStatus: "running",
                        activeTurnsJSON: #"[{"turn_id":"sub-turn-2","started_at":"2026-11-20T09:00:10Z","first_seq":0,"latest_seq":1,"status":"running"}]"#,
                        messages: [userRow]
                    ))
                }
                return .json(self.snapshotJSON(
                    conversationID: "conv-race",
                    subconversationID: "sub-race",
                    delegationStatus: "completed",
                    activeTurnsJSON: "[]",
                    messages: [userRow, finalRow]
                ))
            }
            if path == "/api/v1/chat/conversations/conv-race/subconversations/sub-race/stream" {
                let connection = lock.withLock { () -> Int in
                    streamConnections += 1
                    return streamConnections
                }
                if connection == 1 {
                    return .hangingStream(triggerSSE, controller: stream1)
                }
                return .hangingStream("event: heartbeat\ndata: {}\n\n", controller: stream2)
            }
            return .json("{}", statusCode: 404)
        }

        let auth = makeAuthManager()
        let client = ChatAPIClient(authManager: auth)
        let vm = makePeekViewModel(
            conversationID: "conv-race",
            subconversationID: "sub-race",
            auth: auth,
            client: client,
            snapshotFetcher: {
                let nextFetch = lock.withLock { snapshotFetches + 1 }
                if nextFetch == 2 {
                    _ = lock.withLock { snapshotFetches += 1 }
                    return try await withCheckedThrowingContinuation { continuation in
                        parkedContinuation = continuation
                    }
                }
                return try await client.getSubconversationMessages(
                    conversationID: "conv-race",
                    subconversationID: "sub-race",
                    limit: 50
                )
            }
        )

        vm.start()
        defer {
            vm.stop()
            stream1.finish()
            stream2.finish()
            parkedContinuation?.resume(throwing: CancellationError())
            parkedContinuation = nil
        }

        try await waitUntil { parkedContinuation != nil }

        // Background and restart into generation 2 while generation 1's refresh is still parked.
        vm.stop()
        vm.start()
        try await waitUntil {
            vm.isListening
                && vm.isStreaming
                && vm.messages.last?.turnID == "sub-turn-2"
                && vm.messages.last?.isLoading == true
        }

        // Release generation 1's failed/cancelled refresh while generation 2 streams.
        let continuation = try XCTUnwrap(parkedContinuation)
        parkedContinuation = nil
        continuation.resume(throwing: errorToRelease)
        try await Task.sleep(for: .milliseconds(30))

        XCTAssertTrue(vm.isStreaming)
        XCTAssertTrue(vm.isListening)
        XCTAssertEqual(vm.messages.last?.turnID, "sub-turn-2")
        XCTAssertEqual(vm.messages.last?.isLoading, true)
        XCTAssertEqual(vm.messages.last?.status, .running)

        stream2.finish(
            appending: """
            event: text
            data: {"seq":1,"turn_id":"sub-turn-2","content":"New turn completed."}

            event: turn_ended
            data: {"seq":2,"turn_id":"sub-turn-2","status":"complete"}

            """
        )

        try await waitUntil { vm.isTerminal && !vm.isListening }
        XCTAssertEqual(lock.withLock { snapshotFetches }, 4)
        XCTAssertEqual(vm.messages.filter { $0.role == .assistant }.map(\.text), ["New turn completed."])
        XCTAssertTrue(vm.messages.allSatisfy { !$0.isLoading && $0.status == .complete })
    }

    func testAttachmentScopeValidationFileCacheAndErrorReporting() async throws {
        AttachmentFileCache.clear()
        defer { AttachmentFileCache.clear() }

        let auth = AuthManager(websiteDataCleaner: {})
        auth.serverURL = "not a valid url"
        let reporter = ErrorReporter(session: .shared, spoolDirectory: nil)
        reporter.configure(baseURLProvider: { URL(string: self.serverURL) })
        let vm = makePeekViewModel(
            conversationID: "conv-att",
            subconversationID: "sub-att",
            auth: auth,
            client: ChatAPIClient(authManager: auth),
            errorReporter: reporter
        )

        XCTAssertEqual(vm.attachmentCacheScope, "")
        auth.serverURL = "\(serverURL)/"
        let initialScope = vm.attachmentCacheScope
        XCTAssertEqual(initialScope, "\(serverURL)#\(auth.authEpoch)")

        let missingURLAttachment = ChatAttachment(
            id: "att-missing",
            attachmentID: nil,
            type: .image,
            name: "missing.png",
            contentURL: nil,
            mimeType: "image/png",
            size: nil,
            localFileURL: nil,
            uploadState: .uploaded,
            errorMessage: nil
        )
        do {
            _ = try await vm.authenticatedImageData(for: missingURLAttachment)
            XCTFail("Expected missing image URL to fail validation")
        } catch let ChatAPIError.validation(message) {
            XCTAssertEqual(message, "Attachment does not have an image URL.")
        }

        let lock = NSLock()
        var imageRequests = 0
        var fileRequests = 0
        var failFileDownload = false
        var reportedComponents: [String] = []

        ChatMockBackendURLProtocol.respond { request in
            let path = request.url?.path ?? ""
            if path == "/api/attachments/img-1" {
                lock.withLock { imageRequests += 1 }
                XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer \(self.apiToken)")
                return .json("image-bytes", headers: ["Content-Type": "image/png"])
            }
            if path == "/api/attachments/doc-1" {
                let shouldFail = lock.withLock {
                    fileRequests += 1
                    return failFileDownload
                }
                if shouldFail {
                    return .json(#"{"detail":"forbidden"}"#, statusCode: 403)
                }
                return .json("pdf-bytes", headers: ["Content-Type": "application/pdf"])
            }
            if path == "/api/errors" {
                if let payload = try? JSONDecoder().decode(ErrorReportPayload.self, from: request.bodyData),
                   let component = payload.componentName {
                    lock.withLock { reportedComponents.append(component) }
                }
                return .json(#"{"status":"reported"}"#, statusCode: 200)
            }
            if path == "/api/auth/logout" {
                return .json("{}")
            }
            return .json("{}", statusCode: 404)
        }

        let imageAttachment = ChatAttachment(
            id: "att-img",
            attachmentID: "img-1",
            type: .image,
            name: "photo.png",
            contentURL: "/api/attachments/img-1",
            mimeType: "image/png",
            size: nil,
            localFileURL: nil,
            uploadState: .uploaded,
            errorMessage: nil
        )
        let imageData = try await vm.authenticatedImageData(for: imageAttachment)
        XCTAssertEqual(String(decoding: imageData, as: UTF8.self), "image-bytes")
        XCTAssertEqual(lock.withLock { imageRequests }, 1)

        let docAttachment = ChatAttachment(
            id: "att-doc",
            attachmentID: "doc-1",
            type: .document,
            name: "notes.pdf",
            contentURL: "/api/attachments/doc-1",
            mimeType: "application/pdf",
            size: nil,
            localFileURL: nil,
            uploadState: .uploaded,
            errorMessage: nil
        )
        let firstURL = await vm.downloadAttachmentForSharing(docAttachment)
        let secondURL = await vm.downloadAttachmentForSharing(docAttachment)
        XCTAssertNotNil(firstURL)
        XCTAssertEqual(firstURL, secondURL)
        XCTAssertNil(vm.attachmentErrorMessage)
        XCTAssertEqual(lock.withLock { fileRequests }, 1)

        auth.markAuthRequired()
        let rotatedScope = vm.attachmentCacheScope
        XCTAssertNotEqual(rotatedScope, initialScope)

        await auth.logout()
        XCTAssertNotEqual(vm.attachmentCacheScope, rotatedScope)

        KeychainHelper.save(key: "fa_api_token", string: apiToken)
        UserDefaults.standard.set(
            ISO8601DateFormatter().string(from: Date().addingTimeInterval(7200)),
            forKey: "fa_token_expiry"
        )
        lock.withLock { failFileDownload = true }

        let failedURL = await vm.downloadAttachmentForSharing(docAttachment)
        XCTAssertNil(failedURL)
        XCTAssertEqual(lock.withLock { fileRequests }, 2)
        XCTAssertTrue(vm.attachmentErrorMessage?.contains("Could not download attachment.") == true)
        try await waitUntil {
            lock.withLock { reportedComponents.contains("SubconversationPeek.downloadAttachment") }
        }
    }

    private func makePeekViewModel(
        conversationID: String,
        subconversationID: String,
        delegationID: String? = nil,
        requestPreview: String = "Diagnose",
        auth: AuthManager? = nil,
        client: ChatAPIClient? = nil,
        reconnectBaseDelaySeconds: Double = 0.01,
        errorReporter: ErrorReporter = .shared,
        snapshotFetcher: SubconversationPeekViewModel.SnapshotFetcher? = nil
    ) -> SubconversationPeekViewModel {
        let resolvedAuth = auth ?? makeAuthManager()
        let seed = ChatPendingDelegation(
            delegationID: delegationID ?? "deleg-\(subconversationID)",
            targetProfileID: "engineer",
            status: "running",
            requestPreview: requestPreview,
            createdAt: Date(),
            subconversationID: subconversationID
        )
        return SubconversationPeekViewModel(
            conversationID: conversationID,
            subconversationID: subconversationID,
            seedDelegation: seed,
            authManager: resolvedAuth,
            apiClient: client ?? ChatAPIClient(authManager: resolvedAuth),
            errorReporter: errorReporter,
            reconnectBaseDelaySeconds: reconnectBaseDelaySeconds,
            snapshotFetcher: snapshotFetcher
        )
    }

    private func snapshotJSON(
        conversationID: String,
        subconversationID: String,
        delegationID: String? = nil,
        delegationStatus: String,
        requestText: String = "Diagnose",
        activeTurnsJSON: String,
        messages: [String]
    ) -> String {
        let resolvedDelegationID = delegationID ?? "deleg-\(subconversationID)"
        let completedAt = delegationStatus == "completed" || delegationStatus == "failed"
            ? #""2026-11-20T09:00:20Z""#
            : "null"
        let messagesJSON = "[\(messages.joined(separator: ","))]"
        return """
        {
          "conversation_id": "\(conversationID)",
          "subconversation_id": "\(subconversationID)",
          "delegation": {
            "delegation_id": "\(resolvedDelegationID)",
            "target_profile_id": "engineer",
            "status": "\(delegationStatus)",
            "request_preview": "\(requestText)",
            "created_at": "2026-11-20T09:00:00Z",
            "started_at": "2026-11-20T09:00:02Z",
            "completed_at": \(completedAt),
            "cancel_requested": false,
            "children_total": 0,
            "children_finished": 0,
            "subconversation_id": "\(subconversationID)"
          },
          "delegation_error": null,
          "request_text": "\(requestText)",
          "child_delegations": [],
          "messages": \(messagesJSON),
          "count": \(messages.count),
          "total_messages": \(messages.count),
          "has_more_before": false,
          "has_more_after": false,
          "active_turns": \(activeTurnsJSON)
        }
        """
    }
}
