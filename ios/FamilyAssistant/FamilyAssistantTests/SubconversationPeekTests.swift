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

        ChatMockBackendURLProtocol.respond { request in
            let path = request.url?.path ?? ""
            if path == "/api/v1/chat/conversations/conv-peek/subconversations/sub-1/messages" {
                messagesFetches += 1
                if messagesFetches == 1 {
                    return .json(
                        """
                        {
                          "conversation_id": "conv-peek",
                          "subconversation_id": "sub-1",
                          "delegation": {
                            "delegation_id": "deleg-1",
                            "target_profile_id": "engineer",
                            "status": "running",
                            "request_preview": "Diagnose schedule",
                            "created_at": "2026-11-20T09:00:00Z",
                            "started_at": "2026-11-20T09:00:02Z",
                            "completed_at": null,
                            "cancel_requested": false,
                            "children_total": 0,
                            "children_finished": 0,
                            "subconversation_id": "sub-1"
                          },
                          "delegation_error": null,
                          "request_text": "Diagnose schedule",
                          "child_delegations": [],
                          "messages": [
                            {
                              "internal_id": 10,
                              "role": "user",
                              "content": "Diagnose schedule",
                              "timestamp": "2026-11-20T09:00:02Z",
                              "turn_id": "sub-turn-1"
                            }
                          ],
                          "count": 1,
                          "total_messages": 1,
                          "has_more_before": false,
                          "has_more_after": false,
                          "active_turns": [
                            {
                              "turn_id": "sub-turn-1",
                              "started_at": "2026-11-20T09:00:02Z",
                              "first_seq": 0,
                              "latest_seq": 1,
                              "status": "running"
                            }
                          ]
                        }
                        """
                    )
                }
                return .json(
                    """
                    {
                      "conversation_id": "conv-peek",
                      "subconversation_id": "sub-1",
                      "delegation": {
                        "delegation_id": "deleg-1",
                        "target_profile_id": "engineer",
                        "status": "completed",
                        "request_preview": "Diagnose schedule",
                        "created_at": "2026-11-20T09:00:00Z",
                        "started_at": "2026-11-20T09:00:02Z",
                        "completed_at": "2026-11-20T09:00:20Z",
                        "cancel_requested": false,
                        "children_total": 0,
                        "children_finished": 0,
                        "subconversation_id": "sub-1"
                      },
                      "delegation_error": null,
                      "request_text": "Diagnose schedule",
                      "child_delegations": [],
                      "messages": [
                        {
                          "internal_id": 10,
                          "role": "user",
                          "content": "Diagnose schedule",
                          "timestamp": "2026-11-20T09:00:02Z",
                          "turn_id": "sub-turn-1"
                        },
                        {
                          "internal_id": 11,
                          "role": "assistant",
                          "content": "The cron job was paused.",
                          "timestamp": "2026-11-20T09:00:20Z",
                          "turn_id": "sub-turn-1",
                          "processing_profile_id": "engineer"
                        }
                      ],
                      "count": 2,
                      "total_messages": 2,
                      "has_more_before": false,
                      "has_more_after": false,
                      "active_turns": []
                    }
                    """
                )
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

        let auth = makeAuthManager()
        let client = ChatAPIClient(authManager: auth)
        let seed = ChatPendingDelegation(
            delegationID: "deleg-1",
            targetProfileID: "engineer",
            status: "running",
            requestPreview: "Diagnose schedule",
            createdAt: Date(),
            subconversationID: "sub-1"
        )
        let vm = SubconversationPeekViewModel(
            conversationID: "conv-peek",
            subconversationID: "sub-1",
            seedDelegation: seed,
            authManager: auth,
            apiClient: client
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

        ChatMockBackendURLProtocol.respond { request in
            let path = request.url?.path ?? ""
            if path == "/api/v1/chat/conversations/conv-retry/subconversations/sub-retry/messages" {
                messagesFetches += 1
                if messagesFetches == 1 {
                    return .json(
                        """
                        {
                          "conversation_id": "conv-retry",
                          "subconversation_id": "sub-retry",
                          "delegation": {
                            "delegation_id": "deleg-retry",
                            "target_profile_id": "engineer",
                            "status": "running",
                            "request_preview": "Check retry",
                            "created_at": "2026-11-20T09:00:00Z",
                            "started_at": "2026-11-20T09:00:02Z",
                            "completed_at": null,
                            "cancel_requested": false,
                            "children_total": 0,
                            "children_finished": 0,
                            "subconversation_id": "sub-retry"
                          },
                          "delegation_error": null,
                          "request_text": "Check retry",
                          "child_delegations": [],
                          "messages": [],
                          "count": 0,
                          "total_messages": 0,
                          "has_more_before": false,
                          "has_more_after": false,
                          "active_turns": [
                            {
                              "turn_id": "sub-turn-retry",
                              "started_at": "2026-11-20T09:00:02Z",
                              "first_seq": 0,
                              "latest_seq": 1,
                              "status": "running"
                            }
                          ]
                        }
                        """
                    )
                }
                if messagesFetches == 2 {
                    return .json(#"{"detail":"temporary error"}"#, statusCode: 503)
                }
                return .json(
                    """
                    {
                      "conversation_id": "conv-retry",
                      "subconversation_id": "sub-retry",
                      "delegation": {
                        "delegation_id": "deleg-retry",
                        "target_profile_id": "engineer",
                        "status": "completed",
                        "request_preview": "Check retry",
                        "created_at": "2026-11-20T09:00:00Z",
                        "started_at": "2026-11-20T09:00:02Z",
                        "completed_at": "2026-11-20T09:00:20Z",
                        "cancel_requested": false,
                        "children_total": 0,
                        "children_finished": 0,
                        "subconversation_id": "sub-retry"
                      },
                      "delegation_error": null,
                      "request_text": "Check retry",
                      "child_delegations": [],
                      "messages": [
                        {
                          "internal_id": 21,
                          "role": "assistant",
                          "content": "Recovered after transient failure.",
                          "timestamp": "2026-11-20T09:00:20Z",
                          "turn_id": "sub-turn-retry",
                          "processing_profile_id": "engineer"
                        }
                      ],
                      "count": 1,
                      "total_messages": 1,
                      "has_more_before": false,
                      "has_more_after": false,
                      "active_turns": []
                    }
                    """
                )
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

        let auth = makeAuthManager()
        let client = ChatAPIClient(authManager: auth)
        let seed = ChatPendingDelegation(
            delegationID: "deleg-retry",
            targetProfileID: "engineer",
            status: "running",
            requestPreview: "Check retry",
            createdAt: Date(),
            subconversationID: "sub-retry"
        )
        let vm = SubconversationPeekViewModel(
            conversationID: "conv-retry",
            subconversationID: "sub-retry",
            seedDelegation: seed,
            authManager: auth,
            apiClient: client,
            reconnectBaseDelaySeconds: 0.01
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
                return .json(
                    """
                    {
                      "conversation_id": "conv-auth",
                      "subconversation_id": "sub-auth",
                      "delegation": {
                        "delegation_id": "deleg-auth",
                        "target_profile_id": "engineer",
                        "status": "\(status)",
                        "request_preview": "Check auth",
                        "created_at": "2026-11-20T09:00:00Z",
                        "started_at": "2026-11-20T09:00:02Z",
                        "completed_at": null,
                        "cancel_requested": false,
                        "children_total": 0,
                        "children_finished": 0,
                        "subconversation_id": "sub-auth"
                      },
                      "delegation_error": null,
                      "request_text": "Check auth",
                      "child_delegations": [],
                      "messages": [
                        {
                          "internal_id": 30,
                          "role": "assistant",
                          "content": "Done after token refresh.",
                          "timestamp": "2026-11-20T09:00:10Z",
                          "turn_id": "sub-turn-auth",
                          "processing_profile_id": "engineer"
                        }
                      ],
                      "count": 1,
                      "total_messages": 1,
                      "has_more_before": false,
                      "has_more_after": false,
                      "active_turns": \(activeTurns)
                    }
                    """
                )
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
        let client = ChatAPIClient(authManager: auth)
        let seed = ChatPendingDelegation(
            delegationID: "deleg-auth",
            targetProfileID: "engineer",
            status: "running",
            requestPreview: "Check auth",
            createdAt: Date(),
            subconversationID: "sub-auth"
        )
        let vm = SubconversationPeekViewModel(
            conversationID: "conv-auth",
            subconversationID: "sub-auth",
            seedDelegation: seed,
            authManager: auth,
            apiClient: client,
            reconnectBaseDelaySeconds: 0.01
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
                return .json(
                    """
                    {
                      "conversation_id": "conv-revoked",
                      "subconversation_id": "sub-revoked",
                      "delegation": {
                        "delegation_id": "deleg-revoked",
                        "target_profile_id": "engineer",
                        "status": "running",
                        "request_preview": "Check revoked",
                        "created_at": "2026-11-20T09:00:00Z",
                        "started_at": "2026-11-20T09:00:02Z",
                        "completed_at": null,
                        "cancel_requested": false,
                        "children_total": 0,
                        "children_finished": 0,
                        "subconversation_id": "sub-revoked"
                      },
                      "delegation_error": null,
                      "request_text": "Check revoked",
                      "child_delegations": [],
                      "messages": [],
                      "count": 0,
                      "total_messages": 0,
                      "has_more_before": false,
                      "has_more_after": false,
                      "active_turns": [
                        {
                          "turn_id": "sub-turn-revoked",
                          "status": "running",
                          "started_at": "2026-11-20T09:00:02Z",
                          "first_seq": 1,
                          "latest_seq": 1
                        }
                      ]
                    }
                    """
                )
            }
            if path == "/api/v1/chat/conversations/conv-revoked/subconversations/sub-revoked/stream" {
                lock.withLock { streamAttempts += 1 }
                return .json(#"{"detail":"expired"}"#, statusCode: 401)
            }
            return .json("{}", statusCode: 404)
        }

        let auth = makeAuthManager()
        let client = ChatAPIClient(authManager: auth)
        let seed = ChatPendingDelegation(
            delegationID: "deleg-revoked",
            targetProfileID: "engineer",
            status: "running",
            requestPreview: "Check revoked",
            createdAt: Date(),
            subconversationID: "sub-revoked"
        )
        let vm = SubconversationPeekViewModel(
            conversationID: "conv-revoked",
            subconversationID: "sub-revoked",
            seedDelegation: seed,
            authManager: auth,
            apiClient: client,
            reconnectBaseDelaySeconds: 10
        )

        vm.start()
        defer { vm.stop() }

        try await waitUntil { auth.authRequired && !vm.isListening }
        XCTAssertEqual(lock.withLock { streamAttempts }, 1)
        XCTAssertEqual(lock.withLock { refreshRequests }, 1)
    }

    func testPeekBackgroundStopClearsLiveBubbleAndTerminalReturnShowsFinalMessageOnce() async throws {
        let fake = FakeSubconversationPeekClient()
        let stream1 = fake.enqueueStream()
        let userRow = #"{"internal_id":10,"role":"user","content":"Diagnose schedule","timestamp":"2026-11-20T09:00:02Z","turn_id":"sub-turn-bg"}"#
        let finalRow = #"{"internal_id":11,"role":"assistant","content":"The cron job is fixed.","timestamp":"2026-11-20T09:00:20Z","turn_id":"sub-turn-bg","processing_profile_id":"engineer"}"#

        fake.enqueueSnapshotResult(.success(try makeSnapshot(
            conversationID: "conv-bg",
            subconversationID: "sub-bg",
            delegationStatus: "running",
            activeTurnsJSON: #"[{"turn_id":"sub-turn-bg","started_at":"2026-11-20T09:00:02Z","first_seq":0,"latest_seq":0,"status":"running"}]"#,
            messagesJSON: "[\(userRow)]"
        )))
        fake.enqueueSnapshotResult(.success(try makeSnapshot(
            conversationID: "conv-bg",
            subconversationID: "sub-bg",
            delegationStatus: "completed",
            activeTurnsJSON: "[]",
            messagesJSON: "[\(userRow),\(finalRow)]"
        )))

        let vm = makePeekViewModel(conversationID: "conv-bg", subconversationID: "sub-bg", client: fake)
        vm.start()
        defer {
            vm.stop()
            stream1.finish()
        }

        try await waitUntil { vm.isListening && vm.isStreaming }
        stream1.yield(makeFakeEvent(type: .heartbeat))
        try await waitUntil { vm.messages.count == 2 && vm.messages.last?.isLoading == true }

        // Backgrounding stops listening and must clear the stale live/loading bubble.
        vm.stop()
        XCTAssertFalse(vm.isListening)
        XCTAssertFalse(vm.isStreaming)
        XCTAssertEqual(vm.messages.map(\.text), ["Diagnose schedule"])
        XCTAssertTrue(vm.messages.allSatisfy { !$0.isLoading })

        // Returning to foreground receives a terminal snapshot completed in the background.
        vm.start()
        try await waitUntil { vm.isTerminal && !vm.isListening }
        XCTAssertEqual(vm.statusLabel, "Completed")
        XCTAssertFalse(vm.isStreaming)
        XCTAssertEqual(vm.messages.filter { $0.role == .assistant }.map(\.text), ["The cron job is fixed."])
        XCTAssertTrue(vm.messages.allSatisfy { !$0.isLoading && $0.status == .complete })
        XCTAssertEqual(fake.snapshotFetchCount, 2)
    }

    func testPeekBackgroundStopAndForegroundResumeContinuesRunningTurn() async throws {
        let fake = FakeSubconversationPeekClient()
        let stream1 = fake.enqueueStream()
        let stream2 = fake.enqueueStream()
        let userRow = #"{"internal_id":10,"role":"user","content":"Resume check","timestamp":"2026-11-20T09:00:02Z","turn_id":"sub-turn-resume"}"#
        let finalRow = #"{"internal_id":11,"role":"assistant","content":"Final resumed text.","timestamp":"2026-11-20T09:00:20Z","turn_id":"sub-turn-resume","processing_profile_id":"engineer"}"#
        let runningSnapshot = try makeSnapshot(
            conversationID: "conv-resume",
            subconversationID: "sub-resume",
            delegationStatus: "running",
            activeTurnsJSON: #"[{"turn_id":"sub-turn-resume","started_at":"2026-11-20T09:00:02Z","first_seq":0,"latest_seq":1,"status":"running"}]"#,
            messagesJSON: "[\(userRow)]"
        )

        fake.enqueueSnapshotResult(.success(runningSnapshot))
        fake.enqueueSnapshotResult(.success(runningSnapshot))
        fake.enqueueSnapshotResult(.success(try makeSnapshot(
            conversationID: "conv-resume",
            subconversationID: "sub-resume",
            delegationStatus: "completed",
            activeTurnsJSON: "[]",
            messagesJSON: "[\(userRow),\(finalRow)]"
        )))

        let vm = makePeekViewModel(conversationID: "conv-resume", subconversationID: "sub-resume", client: fake)
        vm.start()
        defer {
            vm.stop()
            stream1.finish()
            stream2.finish()
        }

        try await waitUntil { vm.isListening && vm.isStreaming }
        stream1.yield(makeFakeEvent(type: .text, turnID: "sub-turn-resume", seq: 1, text: "Partial "))
        try await waitUntil { vm.messages.last?.text == "Partial " }

        vm.stop()
        XCTAssertFalse(vm.isListening)
        XCTAssertFalse(vm.isStreaming)
        XCTAssertEqual(vm.messages.map(\.text), ["Resume check"])

        vm.start()
        try await waitUntil { vm.isListening && vm.isStreaming }
        stream2.yield(makeFakeEvent(type: .text, turnID: "sub-turn-resume", seq: 1, text: "Final resumed text."))
        try await waitUntil { vm.messages.last?.text == "Final resumed text." }
        stream2.yield(makeFakeEvent(type: .turnEnded, turnID: "sub-turn-resume", seq: 2, status: "complete"))

        try await waitUntil { vm.isTerminal && !vm.isListening }
        XCTAssertEqual(vm.messages.filter { $0.role == .assistant }.map(\.text), ["Final resumed text."])
        XCTAssertTrue(vm.messages.allSatisfy { !$0.isLoading && $0.status == .complete })
        XCTAssertEqual(fake.snapshotFetchCount, 3)
    }

    func testPeekLateFailedTurnEndRefreshCannotMutateNextGenerationLiveTurn() async throws {
        try await assertLateTurnEndRefreshFailureDoesNotMutateNextGeneration(
            errorToRelease: ChatAPIError.server(statusCode: 503, detail: "late turn_ended failure", retryAfter: nil)
        )
    }

    func testPeekLateCancelledTurnEndRefreshCannotMutateNextGenerationLiveTurn() async throws {
        try await assertLateTurnEndRefreshFailureDoesNotMutateNextGeneration(
            errorToRelease: CancellationError()
        )
    }

    func testPeekLateFailedMessageRefreshCannotTriggerReconcileOnNextGeneration() async throws {
        let fake = FakeSubconversationPeekClient()
        let stream1 = fake.enqueueStream()
        let stream2 = fake.enqueueStream()
        let parkedRefresh = fake.enqueueParkedSnapshot()
        let userRow = #"{"internal_id":10,"role":"user","content":"Check message catch","timestamp":"2026-11-20T09:00:02Z","turn_id":"sub-turn-1"}"#
        let finalRow = #"{"internal_id":11,"role":"assistant","content":"Gen 2 active.","timestamp":"2026-11-20T09:00:20Z","turn_id":"sub-turn-2","processing_profile_id":"engineer"}"#

        fake.enqueueSnapshotResult(.success(try makeSnapshot(
            conversationID: "conv-msg-race",
            subconversationID: "sub-msg-race",
            delegationStatus: "running",
            activeTurnsJSON: #"[{"turn_id":"sub-turn-1","started_at":"2026-11-20T09:00:02Z","first_seq":0,"latest_seq":1,"status":"running"}]"#,
            messagesJSON: "[\(userRow)]"
        )))
        fake.enqueueSnapshotHandler {
            try await parkedRefresh.wait()
        }
        fake.enqueueSnapshotResult(.success(try makeSnapshot(
            conversationID: "conv-msg-race",
            subconversationID: "sub-msg-race",
            delegationStatus: "running",
            activeTurnsJSON: #"[{"turn_id":"sub-turn-2","started_at":"2026-11-20T09:00:10Z","first_seq":0,"latest_seq":1,"status":"running"}]"#,
            messagesJSON: "[\(userRow)]"
        )))
        fake.enqueueSnapshotResult(.success(try makeSnapshot(
            conversationID: "conv-msg-race",
            subconversationID: "sub-msg-race",
            delegationStatus: "completed",
            activeTurnsJSON: "[]",
            messagesJSON: "[\(userRow),\(finalRow)]"
        )))

        let vm = makePeekViewModel(conversationID: "conv-msg-race", subconversationID: "sub-msg-race", client: fake)
        vm.start()
        defer {
            vm.stop()
            stream1.finish()
            stream2.finish()
            parkedRefresh.resume(throwing: CancellationError())
        }

        try await waitUntil { vm.isListening && vm.isStreaming }
        stream1.yield(makeFakeEvent(type: .message, turnID: "sub-turn-1", seq: 1))
        try await waitUntil { parkedRefresh.isWaiting }

        // Restart into generation 2 while gen 1's .message refresh is still suspended.
        vm.stop()
        vm.start()
        try await waitUntil { vm.isListening && vm.isStreaming && vm.messages.last?.turnID == "sub-turn-2" }
        stream2.yield(makeFakeEvent(type: .text, turnID: "sub-turn-2", seq: 1, text: "Gen 2 active."))
        try await waitUntil { vm.messages.last?.text == "Gen 2 active." }

        // Release gen 1's failed .message refresh while gen 2 streams.
        parkedRefresh.resume(throwing: ChatAPIError.server(statusCode: 503, detail: "late message failure", retryAfter: nil))
        try await Task.sleep(for: .milliseconds(30))

        XCTAssertTrue(vm.isStreaming)
        XCTAssertTrue(vm.isListening)
        XCTAssertEqual(vm.messages.last?.status, .running)

        stream2.yield(makeFakeEvent(type: .turnEnded, turnID: "sub-turn-2", seq: 2, status: "complete"))
        try await waitUntil { vm.isTerminal && !vm.isListening }
        // If gen 1's .message catch had set needsSnapshotReconcile = true, gen 2 would have made a 5th fetch.
        XCTAssertEqual(fake.snapshotFetchCount, 4)
        XCTAssertEqual(vm.messages.filter { $0.role == .assistant }.map(\.text), ["Gen 2 active."])
    }

    private func assertLateTurnEndRefreshFailureDoesNotMutateNextGeneration(
        errorToRelease: Error
    ) async throws {
        let fake = FakeSubconversationPeekClient()
        let stream1 = fake.enqueueStream()
        let stream2 = fake.enqueueStream()
        let parkedRefresh = fake.enqueueParkedSnapshot()
        let userRow = #"{"internal_id":10,"role":"user","content":"Check turn_ended catch","timestamp":"2026-11-20T09:00:02Z","turn_id":"sub-turn-1"}"#
        let finalRow = #"{"internal_id":11,"role":"assistant","content":"New turn completed.","timestamp":"2026-11-20T09:00:25Z","turn_id":"sub-turn-2","processing_profile_id":"engineer"}"#

        fake.enqueueSnapshotResult(.success(try makeSnapshot(
            conversationID: "conv-turn-race",
            subconversationID: "sub-turn-race",
            delegationStatus: "running",
            activeTurnsJSON: #"[{"turn_id":"sub-turn-1","started_at":"2026-11-20T09:00:02Z","first_seq":0,"latest_seq":1,"status":"running"}]"#,
            messagesJSON: "[\(userRow)]"
        )))
        fake.enqueueSnapshotHandler {
            try await parkedRefresh.wait()
        }
        fake.enqueueSnapshotResult(.success(try makeSnapshot(
            conversationID: "conv-turn-race",
            subconversationID: "sub-turn-race",
            delegationStatus: "running",
            activeTurnsJSON: #"[{"turn_id":"sub-turn-2","started_at":"2026-11-20T09:00:10Z","first_seq":0,"latest_seq":1,"status":"running"}]"#,
            messagesJSON: "[\(userRow)]"
        )))
        fake.enqueueSnapshotResult(.success(try makeSnapshot(
            conversationID: "conv-turn-race",
            subconversationID: "sub-turn-race",
            delegationStatus: "completed",
            activeTurnsJSON: "[]",
            messagesJSON: "[\(userRow),\(finalRow)]"
        )))

        let vm = makePeekViewModel(conversationID: "conv-turn-race", subconversationID: "sub-turn-race", client: fake)
        vm.start()
        defer {
            vm.stop()
            stream1.finish()
            stream2.finish()
            parkedRefresh.resume(throwing: CancellationError())
        }

        try await waitUntil { vm.isListening && vm.isStreaming }
        stream1.yield(makeFakeEvent(type: .text, turnID: "sub-turn-1", seq: 1, text: "Old turn"))
        try await waitUntil { vm.messages.last?.text == "Old turn" }
        stream1.yield(makeFakeEvent(type: .turnEnded, turnID: "sub-turn-1", seq: 2, status: "complete"))
        try await waitUntil { parkedRefresh.isWaiting }

        // Background and foreground while gen 1's turn_ended refresh is still suspended.
        vm.stop()
        vm.start()
        try await waitUntil { vm.isListening && vm.isStreaming && vm.messages.last?.turnID == "sub-turn-2" }
        stream2.yield(makeFakeEvent(type: .heartbeat))
        try await waitUntil { vm.messages.last?.isLoading == true && vm.messages.last?.turnID == "sub-turn-2" }

        // Release gen 1's failed turn_ended refresh while gen 2 is actively streaming.
        parkedRefresh.resume(throwing: errorToRelease)
        try await Task.sleep(for: .milliseconds(30))

        XCTAssertTrue(vm.isStreaming)
        XCTAssertTrue(vm.isListening)
        XCTAssertEqual(vm.messages.last?.turnID, "sub-turn-2")
        XCTAssertEqual(vm.messages.last?.isLoading, true)
        XCTAssertEqual(vm.messages.last?.status, .running)

        stream2.yield(makeFakeEvent(type: .text, turnID: "sub-turn-2", seq: 1, text: "New turn completed."))
        try await waitUntil { vm.messages.last?.text == "New turn completed." }
        stream2.yield(makeFakeEvent(type: .turnEnded, turnID: "sub-turn-2", seq: 2, status: "complete"))

        try await waitUntil { vm.isTerminal && !vm.isListening }
        XCTAssertEqual(fake.snapshotFetchCount, 4)
        XCTAssertEqual(vm.messages.filter { $0.role == .assistant }.map(\.text), ["New turn completed."])
        XCTAssertTrue(vm.messages.allSatisfy { !$0.isLoading && $0.status == .complete })
    }

    private func makePeekViewModel(
        conversationID: String,
        subconversationID: String,
        client: any SubconversationPeekClient
    ) -> SubconversationPeekViewModel {
        let auth = makeAuthManager()
        let seed = ChatPendingDelegation(
            delegationID: "deleg-\(subconversationID)",
            targetProfileID: "engineer",
            status: "running",
            requestPreview: "Diagnose",
            createdAt: Date(),
            subconversationID: subconversationID
        )
        return SubconversationPeekViewModel(
            conversationID: conversationID,
            subconversationID: subconversationID,
            seedDelegation: seed,
            authManager: auth,
            apiClient: client,
            reconnectBaseDelaySeconds: 0.01
        )
    }

    private func makeSnapshot(
        conversationID: String,
        subconversationID: String,
        delegationStatus: String,
        activeTurnsJSON: String,
        messagesJSON: String
    ) throws -> ChatSubconversationMessagesResponse {
        let completedAt = delegationStatus == "completed" || delegationStatus == "failed"
            ? #""2026-11-20T09:00:20Z""#
            : "null"
        let json = """
        {
          "conversation_id": "\(conversationID)",
          "subconversation_id": "\(subconversationID)",
          "delegation": {
            "delegation_id": "deleg-\(subconversationID)",
            "target_profile_id": "engineer",
            "status": "\(delegationStatus)",
            "request_preview": "Diagnose",
            "created_at": "2026-11-20T09:00:00Z",
            "started_at": "2026-11-20T09:00:02Z",
            "completed_at": \(completedAt),
            "cancel_requested": false,
            "children_total": 0,
            "children_finished": 0,
            "subconversation_id": "\(subconversationID)"
          },
          "delegation_error": null,
          "request_text": "Diagnose",
          "child_delegations": [],
          "messages": \(messagesJSON),
          "count": 1,
          "total_messages": 1,
          "has_more_before": false,
          "has_more_after": false,
          "active_turns": \(activeTurnsJSON)
        }
        """
        return try JSONDecoder.chatDecoder.decode(
            ChatSubconversationMessagesResponse.self,
            from: Data(json.utf8)
        )
    }

    private func makeFakeEvent(
        type: ChatStreamEventType,
        turnID: String? = nil,
        seq: Int? = nil,
        text: String? = nil,
        status: String? = nil
    ) -> ChatStreamEvent {
        ChatStreamEvent(
            type: type,
            turnID: turnID,
            seq: seq,
            text: text,
            toolCall: nil,
            toolCallID: nil,
            toolResult: nil,
            attachments: [],
            attachmentSource: .response,
            confirmation: nil,
            confirmationResult: nil,
            errorMessage: nil,
            status: status
        )
    }
}

@MainActor
private final class ParkedSnapshotRequest {
    private var continuation: CheckedContinuation<ChatSubconversationMessagesResponse, Error>?
    private var pendingResult: Result<ChatSubconversationMessagesResponse, Error>?

    var isWaiting: Bool {
        continuation != nil
    }

    func wait() async throws -> ChatSubconversationMessagesResponse {
        if let pendingResult {
            self.pendingResult = nil
            return try pendingResult.get()
        }
        return try await withCheckedThrowingContinuation { continuation in
            self.continuation = continuation
        }
    }

    func resume(throwing error: Error) {
        if let continuation {
            self.continuation = nil
            continuation.resume(throwing: error)
        } else if pendingResult == nil {
            pendingResult = .failure(error)
        }
    }
}

@MainActor
private final class FakeSubconversationPeekClient: SubconversationPeekClient {
    private var snapshotHandlers: [() async throws -> ChatSubconversationMessagesResponse] = []
    private var streamQueue: [AsyncThrowingStream<ChatStreamEvent, Error>] = []
    private(set) var snapshotFetchCount = 0

    func enqueueSnapshotResult(_ result: Result<ChatSubconversationMessagesResponse, Error>) {
        snapshotHandlers.append {
            try result.get()
        }
    }

    func enqueueSnapshotHandler(_ handler: @escaping () async throws -> ChatSubconversationMessagesResponse) {
        snapshotHandlers.append(handler)
    }

    func enqueueParkedSnapshot() -> ParkedSnapshotRequest {
        ParkedSnapshotRequest()
    }

    func enqueueStream() -> AsyncThrowingStream<ChatStreamEvent, Error>.Continuation {
        let (stream, continuation) = AsyncThrowingStream.makeStream(of: ChatStreamEvent.self)
        streamQueue.append(stream)
        return continuation
    }

    func getSubconversationMessages(
        conversationID: String,
        subconversationID: String,
        beforeID: Int?,
        limit: Int
    ) async throws -> ChatSubconversationMessagesResponse {
        snapshotFetchCount += 1
        guard !snapshotHandlers.isEmpty else {
            throw ChatAPIError.server(statusCode: 500, detail: "No queued fake snapshot", retryAfter: nil)
        }
        let handler = snapshotHandlers.removeFirst()
        return try await handler()
    }

    func streamSubconversation(
        conversationID: String,
        subconversationID: String,
        fromSeq: Int,
        follow: Bool
    ) async throws -> AsyncThrowingStream<ChatStreamEvent, Error> {
        guard !streamQueue.isEmpty else {
            throw ChatAPIError.server(statusCode: 500, detail: "No queued fake stream", retryAfter: nil)
        }
        return streamQueue.removeFirst()
    }

    func downloadAttachment(path: String) async throws -> (Data, String?) {
        (Data(), nil)
    }
}
