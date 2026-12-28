import Foundation
import XCTest

@testable import FamilyAssistant

@MainActor
final class ChatAPIClientTests: XCTestCase {
    private let serverURL = "https://assistant.example.test"
    private let apiToken = "chat-api-token"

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

    func testVoiceStatusDefaultsAndInteractionRequest() async throws {
        ChatMockBackendURLProtocol.respond { request in
            XCTAssertEqual(request.httpMethod, "GET")
            XCTAssertEqual(request.url?.path, "/api/gemini/status")
            return .json(#"{"config":{}}"#)
        }
        let client = makeClient()
        let config = try await client.fetchVoiceConfig()
        XCTAssertEqual(config?.apiMode, .bidi)
        XCTAssertEqual(config?.transport, .webrtc)
        ChatMockBackendURLProtocol.respond { request in
            XCTAssertEqual(request.httpMethod, "POST")
            XCTAssertEqual(request.url?.path, "/api/gemini/live-interaction")
            XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer \(self.apiToken)")
            XCTAssertEqual(try Self.jsonObject(from: request) as? [String: String], [
                "vad_profile": "car", "profile_id": "test"
            ])
            return .json("""
                {"interaction_id":"id","auth_token":"auth_tokens/test","api_version":"v1beta",
                 "model":"gemini-live-1","transport":"websocket","is_duplex":false,
                 "config":{"api_mode":"interactions","transport":"websocket"}}
                """)
        }
        let interaction = try await client.fetchLiveInteraction(profileID: "test", vadProfile: "car")
        XCTAssertEqual(interaction.effectiveTransport, .websocket)
        XCTAssertEqual(interaction.config.apiMode, .interactions)
    }

    func testListConversationsUsesWebInterfaceFilterAndAuthorization() async throws {
        ChatMockBackendURLProtocol.respond { request in
            XCTAssertEqual(request.httpMethod, "GET")
            XCTAssertEqual(request.url?.path, "/api/v1/chat/conversations")
            let queryItems = Self.queryItems(from: request)
            XCTAssertEqual(queryItems["interface_type"], "web")
            XCTAssertEqual(queryItems["limit"], "100")
            XCTAssertEqual(queryItems["offset"], "0")
            XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer \(self.apiToken)")
            return .json(
                """
                {
                  "conversations": [
                    {
                      "conversation_id": "web_conv_1",
                      "last_message": "Hello",
                      "last_timestamp": "2026-06-08T12:00:00Z",
                      "message_count": 2
                    }
                  ],
                  "count": 1
                }
                """
            )
        }

        let conversations = try await makeClient().listConversations()

        XCTAssertEqual(conversations.map(\.conversationID), ["web_conv_1"])
        XCTAssertEqual(conversations.first?.messageCount, 2)
        XCTAssertNil(conversations.first?.summary)
        XCTAssertEqual(conversations.first?.displayTitle, "Hello")
    }

    func testListConversationsLabelsASummarizedConversationWithItsSummary() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .json(
                """
                {
                  "conversations": [
                    {
                      "conversation_id": "web_conv_1",
                      "last_message": "Thanks!",
                      "summary": "Dentist moved to Thursday 3pm",
                      "last_timestamp": "2026-06-08T12:00:00Z",
                      "message_count": 4
                    }
                  ],
                  "count": 1
                }
                """
            )
        }

        let conversations = try await makeClient().listConversations()

        XCTAssertEqual(conversations.first?.displayTitle, "Dentist moved to Thursday 3pm")
    }

    func testListConversationsPaginatesUntilAllHistoryIsLoaded() async throws {
        var offsets: [String] = []
        ChatMockBackendURLProtocol.respond { request in
            XCTAssertEqual(request.httpMethod, "GET")
            XCTAssertEqual(request.url?.path, "/api/v1/chat/conversations")
            let queryItems = Self.queryItems(from: request)
            offsets.append(queryItems["offset"] ?? "")
            XCTAssertEqual(queryItems["interface_type"], "web")
            XCTAssertEqual(queryItems["limit"], "100")

            if queryItems["offset"] == "0" {
                return .json(
                    """
                    {
                      "conversations": [
                        {
                          "conversation_id": "web_conv_1",
                          "last_message": "First",
                          "last_timestamp": "2026-06-08T12:00:00Z",
                          "message_count": 2
                        }
                      ],
                      "count": 2
                    }
                    """
                )
            }

            XCTAssertEqual(queryItems["offset"], "1")
            return .json(
                """
                {
                  "conversations": [
                    {
                      "conversation_id": "web_conv_2",
                      "last_message": "Second",
                      "last_timestamp": "2026-06-08T12:01:00Z",
                      "message_count": 4
                    }
                  ],
                  "count": 2
                }
                """
            )
        }

        let conversations = try await makeClient().listConversations()

        XCTAssertEqual(offsets, ["0", "1"])
        XCTAssertEqual(conversations.map(\.conversationID), ["web_conv_1", "web_conv_2"])
    }

    func testSearchConversationsFetchesOnePageWithoutCounting() async throws {
        var requests: [[String: String]] = []
        ChatMockBackendURLProtocol.respond { request in
            XCTAssertEqual(request.url?.path, "/api/v1/chat/conversations")
            requests.append(Self.queryItems(from: request))
            return .json(
                """
                {
                  "conversations": [
                    {
                      "conversation_id": "web_conv_old_passport",
                      "last_message": "Thanks!",
                      "last_timestamp": "2026-06-08T12:00:00Z",
                      "message_count": 6,
                      "match_excerpt": "…book the passport renewal appointment…"
                    }
                  ],
                  "count": null
                }
                """
            )
        }

        let page = try await makeClient().searchConversations(query: "passport renewal", offset: 50)

        XCTAssertEqual(requests.count, 1)
        XCTAssertEqual(requests.first?["q"], "passport renewal")
        XCTAssertEqual(requests.first?["interface_type"], "web")
        XCTAssertEqual(requests.first?["offset"], "50")
        XCTAssertEqual(requests.first?["limit"], String(ChatAPIClient.conversationSearchPageSize))
        XCTAssertEqual(requests.first?["include_count"], "false")
        XCTAssertEqual(page.conversations.map(\.conversationID), ["web_conv_old_passport"])
        XCTAssertEqual(page.conversations.first?.matchExcerpt, "…book the passport renewal appointment…")
        XCTAssertFalse(page.hasMore)
    }

    func testSearchConversationsReportsMoreAfterAFullPage() async throws {
        let pageSize = ChatAPIClient.conversationSearchPageSize
        ChatMockBackendURLProtocol.respond { _ in
            let rows = (0..<pageSize).map { index in
                """
                {"conversation_id": "web_conv_\(index)", "last_message": "x",
                 "last_timestamp": "2026-06-08T12:00:00Z", "message_count": 1}
                """
            }
            return .json("{\"conversations\": [\(rows.joined(separator: ","))], \"count\": null}")
        }

        let page = try await makeClient().searchConversations(query: "the")

        XCTAssertEqual(page.conversations.count, pageSize)
        XCTAssertTrue(page.hasMore)
    }

    func testSearchResultsAppendKeepsEachConversationOnce() {
        func summary(_ id: String) -> ChatConversationSummary {
            ChatConversationSummary(
                conversationID: id, lastMessage: "x", lastTimestamp: Date(timeIntervalSince1970: 0), messageCount: 1
            )
        }
        var results = ChatConversationSearchResults(
            query: "passport",
            firstPage: ChatConversationSearchPage(conversations: [summary("a"), summary("b")], hasMore: true)
        )

        results.append(ChatConversationSearchPage(conversations: [summary("b"), summary("c")], hasMore: false))

        XCTAssertEqual(results.conversations.map(\.conversationID), ["a", "b", "c"])
        XCTAssertEqual(results.nextOffset, 4)
        XCTAssertFalse(results.hasMore)
    }

    func testGetSharedConversationUsesScopedAuthenticatedEndpoint() async throws {
        ChatMockBackendURLProtocol.respond { request in
            XCTAssertEqual(request.httpMethod, "GET")
            XCTAssertEqual(
                request.url?.path,
                "/api/v1/shared-conversations/share-token_123/messages"
            )
            XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer \(self.apiToken)")
            return .json(
                """
                {
                  "conversation_id": "web_conv_shared",
                  "messages": [
                    {
                      "internal_id": "shared-1",
                      "role": "assistant",
                      "content": "Shared answer",
                      "timestamp": "2026-08-13T12:00:00Z",
                      "attachments": [
                        {
                          "attachment_id": "attachment-1",
                          "name": "photo.png",
                          "mime_type": "image/png",
                          "content_url": "/api/v1/shared-conversations/share-token_123/attachments/attachment-1"
                        }
                      ]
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

        let response = try await makeClient().getSharedConversationMessages(token: "share-token_123")

        XCTAssertEqual(response.conversationID, "web_conv_shared")
        XCTAssertEqual(response.messages.map(\.text), ["Shared answer"])
        XCTAssertEqual(
            response.messages.first?.attachments.first?.contentURL,
            "/api/v1/shared-conversations/share-token_123/attachments/attachment-1"
        )
    }

    func testGetSharedConversationPreservesUnavailableStatus() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .json(#"{"detail":"Shared conversation not found"}"#, statusCode: 404)
        }

        do {
            _ = try await makeClient().getSharedConversationMessages(token: "revoked-token")
            XCTFail("Expected a revoked share to throw")
        } catch let ChatAPIError.server(statusCode, _, _) {
            XCTAssertEqual(statusCode, 404)
        }
    }

    func testSharedConversationTransientAuthFailureOffersRetry() async {
        seedRefreshToken()
        ChatMockBackendURLProtocol.respond { request in
            if request.url?.path == "/api/auth/refresh" {
                throw URLError(.notConnectedToInternet)
            }
            return .json(#"{"detail":"expired"}"#, statusCode: 401)
        }
        let authManager = makeAuthManager()
        let viewModel = SharedConversationViewModel(
            authManager: authManager,
            apiClient: ChatAPIClient(authManager: authManager)
        )

        await viewModel.load(token: "share-token")

        guard case .failed = viewModel.loadState else {
            return XCTFail("A transient refresh failure should remain retryable")
        }
    }

    func testSharedConversationAttachmentScopeValidationFileCacheAndErrorReporting() async throws {
        AttachmentFileCache.clear()
        defer { AttachmentFileCache.clear() }

        let authManager = AuthManager(websiteDataCleaner: {})
        authManager.serverURL = "not a valid url"
        let reporter = ErrorReporter(session: .shared, spoolDirectory: nil)
        reporter.configure(baseURLProvider: { URL(string: self.serverURL) })
        let viewModel = SharedConversationViewModel(
            authManager: authManager,
            apiClient: ChatAPIClient(authManager: authManager),
            errorReporter: reporter
        )

        XCTAssertEqual(viewModel.attachmentCacheScope, "")
        authManager.serverURL = "\(serverURL)/"
        let initialScope = viewModel.attachmentCacheScope
        XCTAssertEqual(initialScope, "\(serverURL)#\(authManager.authEpoch)")

        let missingURLAttachment = ChatAttachment(
            id: "shared-att-missing",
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
            _ = try await viewModel.authenticatedImageData(for: missingURLAttachment)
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
            if path == "/api/v1/shared-conversations/share-token/attachments/img-1" {
                lock.withLock { imageRequests += 1 }
                XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer \(self.apiToken)")
                return .json("shared-image-bytes", headers: ["Content-Type": "image/png"])
            }
            if path == "/api/v1/shared-conversations/share-token/attachments/doc-1" {
                let shouldFail = lock.withLock {
                    fileRequests += 1
                    return failFileDownload
                }
                if shouldFail {
                    return .json(#"{"detail":"forbidden"}"#, statusCode: 403)
                }
                return .json("shared-pdf-bytes", headers: ["Content-Type": "application/pdf"])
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
            id: "shared-att-img",
            attachmentID: "img-1",
            type: .image,
            name: "photo.png",
            contentURL: "/api/v1/shared-conversations/share-token/attachments/img-1",
            mimeType: "image/png",
            size: nil,
            localFileURL: nil,
            uploadState: .uploaded,
            errorMessage: nil
        )
        let imageData = try await viewModel.authenticatedImageData(for: imageAttachment)
        XCTAssertEqual(String(decoding: imageData, as: UTF8.self), "shared-image-bytes")
        XCTAssertEqual(lock.withLock { imageRequests }, 1)

        let docAttachment = ChatAttachment(
            id: "shared-att-doc",
            attachmentID: "doc-1",
            type: .document,
            name: "notes.pdf",
            contentURL: "/api/v1/shared-conversations/share-token/attachments/doc-1",
            mimeType: "application/pdf",
            size: nil,
            localFileURL: nil,
            uploadState: .uploaded,
            errorMessage: nil
        )
        let firstURL = await viewModel.downloadAttachmentForSharing(docAttachment)
        let secondURL = await viewModel.downloadAttachmentForSharing(docAttachment)
        XCTAssertNotNil(firstURL)
        XCTAssertEqual(firstURL, secondURL)
        XCTAssertNil(viewModel.attachmentErrorMessage)
        XCTAssertEqual(lock.withLock { fileRequests }, 1)

        authManager.markAuthRequired()
        let rotatedScope = viewModel.attachmentCacheScope
        XCTAssertNotEqual(rotatedScope, initialScope)

        await authManager.logout()
        XCTAssertNotEqual(viewModel.attachmentCacheScope, rotatedScope)

        KeychainHelper.save(key: "fa_api_token", string: apiToken)
        UserDefaults.standard.set(
            ISO8601DateFormatter().string(from: Date().addingTimeInterval(7200)),
            forKey: "fa_token_expiry"
        )
        lock.withLock { failFileDownload = true }

        let failedURL = await viewModel.downloadAttachmentForSharing(docAttachment)
        XCTAssertNil(failedURL)
        XCTAssertEqual(lock.withLock { fileRequests }, 2)
        XCTAssertTrue(viewModel.attachmentErrorMessage?.contains("Could not download attachment.") == true)

        let deadline = Date().addingTimeInterval(5.0)
        while !lock.withLock({ reportedComponents.contains("SharedConversation.downloadAttachment") }) {
            if Date() > deadline {
                XCTFail("Timed out waiting for SharedConversation.downloadAttachment error report")
                break
            }
            try await Task.sleep(for: .milliseconds(20))
        }
    }

    func testConversationShareControlsLoadRotateAndRevoke() async throws {
        var methods: [String] = []
        ChatMockBackendURLProtocol.respond { request in
            XCTAssertEqual(
                request.url?.path,
                "/api/v1/chat/conversations/web_conv_share/encoded/share"
            )
            XCTAssertTrue(request.url?.absoluteString.contains("web_conv_share%2Fencoded") == true)
            XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer \(self.apiToken)")
            let method = request.httpMethod ?? ""
            methods.append(method)
            switch method {
            case "GET":
                return .json(#"{"active":false}"#)
            case "POST":
                return .json(#"{"share_url":"/shared/conversations/new-token"}"#)
            case "DELETE":
                return .json("", statusCode: 204)
            default:
                return .json(#"{"detail":"unexpected"}"#, statusCode: 404)
            }
        }
        let viewModel = ConversationShareViewModel(
            apiClient: makeClient(),
            errorReporter: ErrorReporter(spoolDirectory: nil)
        )

        await viewModel.loadStatus(target: .conversation("web_conv_share/encoded"))
        XCTAssertEqual(viewModel.status, .inactive)

        let url = await viewModel.createShare(target: .conversation("web_conv_share/encoded"))
        XCTAssertEqual(url?.absoluteString, "https://assistant.example.test/shared/conversations/new-token")
        XCTAssertEqual(viewModel.status, .active)

        await viewModel.revokeShare(target: .conversation("web_conv_share/encoded"))
        XCTAssertEqual(viewModel.status, .inactive)
        XCTAssertEqual(methods, ["GET", "POST", "DELETE"])
    }

    func testAMessageIsSharedThroughItsOwnResource() async throws {
        var requests: [String] = []
        ChatMockBackendURLProtocol.respond { request in
            requests.append("\(request.httpMethod ?? "") \(request.url?.path ?? "")")
            switch request.httpMethod {
            case "GET":
                return .json(#"{"active":false}"#)
            case "POST":
                return .json(#"{"share_url":"/shared/conversations/message-token"}"#)
            default:
                return .json("", statusCode: 204)
            }
        }
        let viewModel = ConversationShareViewModel(
            apiClient: makeClient(),
            errorReporter: ErrorReporter(spoolDirectory: nil)
        )
        let target = ConversationShareTarget.message(conversationID: "web_conv_home", messageID: 42)
        let resource = "/api/v1/chat/conversations/web_conv_home/messages/42/share"

        await viewModel.loadStatus(target: target)
        let url = await viewModel.createShare(target: target)
        await viewModel.revokeShare(target: target)

        XCTAssertEqual(url?.absoluteString, "https://assistant.example.test/shared/conversations/message-token")
        XCTAssertEqual(requests, ["GET \(resource)", "POST \(resource)", "DELETE \(resource)"])
    }

    func testAThreadIsSharedThroughItsConversationsResource() {
        XCTAssertEqual(
            ConversationShareTarget.thread("web_conv_thread").path { $0 },
            "/api/v1/chat/conversations/web_conv_thread/share"
        )
    }

    func testConversationShareStatusFailureCanRetry() async {
        var requestCount = 0
        ChatMockBackendURLProtocol.respond { _ in
            requestCount += 1
            if requestCount == 1 {
                return .json(#"{"detail":"temporarily unavailable"}"#, statusCode: 503)
            }
            return .json(#"{"active":true}"#)
        }
        let viewModel = ConversationShareViewModel(
            apiClient: makeClient(),
            errorReporter: ErrorReporter(spoolDirectory: nil)
        )

        await viewModel.loadStatus(target: .conversation("web_conv_share"))
        XCTAssertEqual(viewModel.status, .failed)

        await viewModel.loadStatus(target: .conversation("web_conv_share"))
        XCTAssertEqual(viewModel.status, .active)
    }

    func testConversationShareMutationsLatchAuthRequiredWithoutRetry() async throws {
        for method in ["POST", "DELETE"] {
            resetStoredAuth()
            KeychainHelper.save(key: "fa_api_token", string: apiToken)
            UserDefaults.standard.set(
                ISO8601DateFormatter().string(from: Date().addingTimeInterval(7200)),
                forKey: "fa_token_expiry"
            )
            let requestCount = AtomicCounter()
            ChatMockBackendURLProtocol.respond { request in
                XCTAssertEqual(request.httpMethod, method)
                _ = requestCount.increment()
                return .json(#"{"detail":"expired token"}"#, statusCode: 401)
            }
            let authManager = makeAuthManager()
            let viewModel = ConversationShareViewModel(
                apiClient: ChatAPIClient(authManager: authManager),
                errorReporter: ErrorReporter(spoolDirectory: nil)
            )

            if method == "POST" {
                let url = await viewModel.createShare(target: .conversation("web_conv_share"))
                XCTAssertNil(url)
            } else {
                await viewModel.revokeShare(target: .conversation("web_conv_share"))
            }
            XCTAssertEqual(requestCount.value, 1, "\(method) must not be replayed")
            XCTAssertTrue(authManager.authRequired)
            XCTAssertNil(KeychainHelper.readString(key: "fa_api_token"))
            XCTAssertNil(viewModel.actionErrorMessage, "the dedicated re-auth flow replaces a sharing alert")
        }
    }

    func testConversationShareMutation401WithHonouredRefreshIsTransientWithoutRetry() async throws {
        seedRefreshToken()
        let mutationRequests = AtomicCounter()
        let refreshRequests = AtomicCounter()
        ChatMockBackendURLProtocol.respond { request in
            if request.url?.path == "/api/auth/refresh" {
                _ = refreshRequests.increment()
                return .json(#"{"api_token":"rotated","refresh_token":"rotated-refresh","expires_in":7200}"#)
            }
            _ = mutationRequests.increment()
            return .json("Jwks remote fetch is failed", statusCode: 401, headers: ["Content-Type": "text/plain"])
        }
        let authManager = makeAuthManager()

        do {
            _ = try await ChatAPIClient(authManager: authManager)
                .createShare(target: .conversation("web_conv_share"))
            XCTFail("Expected the rejected mutation to fail")
        } catch AuthError.transient {
            XCTAssertEqual(mutationRequests.value, 1, "a mutation must not be replayed")
            XCTAssertEqual(refreshRequests.value, 1)
            XCTAssertFalse(authManager.authRequired)
            XCTAssertEqual(KeychainHelper.readString(key: "fa_api_token"), "rotated")
        }
    }

    func testConversationShareAuthWallDoesNotClearCredentials() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .json(
                "<html><body>Sign in</body></html>",
                statusCode: 403,
                headers: ["Content-Type": "text/html; charset=utf-8"]
            )
        }
        let authManager = makeAuthManager()

        do {
            _ = try await ChatAPIClient(authManager: authManager)
                .createShare(target: .conversation("web_conv_share"))
            XCTFail("Expected the edge auth wall to fail the mutation")
        } catch ChatAPIError.authWall {
            XCTAssertFalse(authManager.authRequired)
            XCTAssertEqual(KeychainHelper.readString(key: "fa_api_token"), apiToken)
        }
    }

    func testConversationShareMutationPreservesConcurrentlyRotatedCredentials() async throws {
        let requestCount = AtomicCounter()
        ChatMockBackendURLProtocol.respond { request in
            XCTAssertEqual(request.httpMethod, "POST")
            XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer \(self.apiToken)")
            _ = requestCount.increment()
            KeychainHelper.save(key: "fa_api_token", string: "concurrently-rotated-token")
            return .json(#"{"detail":"expired token"}"#, statusCode: 401)
        }
        let authManager = makeAuthManager()

        do {
            _ = try await ChatAPIClient(authManager: authManager)
                .createShare(target: .conversation("web_conv_share"))
            XCTFail("Expected the stale mutation to fail")
        } catch AuthError.transient {
            XCTAssertEqual(requestCount.value, 1)
            XCTAssertFalse(authManager.authRequired)
            XCTAssertEqual(
                KeychainHelper.readString(key: "fa_api_token"),
                "concurrently-rotated-token"
            )
        }
    }

    func testProfilesDecodeDirectChatProfiles() async throws {
        ChatMockBackendURLProtocol.respond { request in
            XCTAssertEqual(request.httpMethod, "GET")
            XCTAssertEqual(request.url?.path, "/api/v1/profiles")
            XCTAssertEqual(Self.queryItems(from: request)["include_tools"], "false")
            return .json(
                """
                {
                  "profiles": [
                    {
                      "id": "default_assistant",
                      "description": "Default",
                      "llm_model": "gpt-test",
                      "available_tools": ["notes"],
                      "enabled_mcp_servers": [],
                      "delegation_only": false
                    }
                  ],
                  "default_profile_id": "default_assistant"
                }
                """
            )
        }

        let response = try await makeClient().listProfiles()

        XCTAssertEqual(response.defaultProfileID, "default_assistant")
        XCTAssertEqual(response.profiles.first?.availableTools, ["notes"])
        XCTAssertEqual(
            response.profiles.first?.modelTiers,
            [],
            "A server that predates tier selection reports none, which reads as a pinned profile."
        )
        XCTAssertNil(response.profiles.first?.defaultModelTier)
        XCTAssertEqual(response.profiles.first?.offersModelTierChoice, false)
    }

    func testProfilesDecodeSelectableModelTiers() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .json(
                """
                {
                  "profiles": [
                    {
                      "id": "default_assistant",
                      "description": "Default",
                      "llm_model": null,
                      "available_tools": [],
                      "enabled_mcp_servers": [],
                      "delegation_only": false,
                      "model_tiers": [
                        {"id": "standard", "label": "Standard", "description": "Everyday requests"},
                        {"id": "deep", "label": "Deep", "description": null},
                        {"id": "frontier", "label": "Max"}
                      ],
                      "model_presets": [
                        {"id": "kimi_k3", "label": "Kimi K3", "description": null}
                      ],
                      "default_model_tier": "standard"
                    },
                    {
                      "id": "media_analyst",
                      "description": "Pinned",
                      "llm_model": "gemini-test",
                      "available_tools": [],
                      "enabled_mcp_servers": [],
                      "delegation_only": true,
                      "model_tiers": [],
                      "default_model_tier": null
                    }
                  ],
                  "default_profile_id": "default_assistant"
                }
                """
            )
        }

        let profiles = try await makeClient().listProfiles().profiles

        XCTAssertEqual(
            profiles.first?.modelTiers.map(\.id),
            ["standard", "deep", "frontier"],
            "Tiers keep configuration order, which is the order the menu offers them in."
        )
        XCTAssertEqual(profiles.first?.modelTiers.map(\.label), ["Standard", "Deep", "Max"])
        XCTAssertEqual(profiles.first?.modelTiers.first?.tierDescription, "Everyday requests")
        XCTAssertNil(profiles.first?.modelTiers[1].tierDescription)
        XCTAssertEqual(profiles.first?.defaultModelTier, "standard")
        XCTAssertEqual(profiles.first?.modelPresets.map(\.label), ["Kimi K3"])
        XCTAssertEqual(profiles.last?.modelPresets, [], "Absent presets decode as none.")
        XCTAssertEqual(profiles.first?.offersModelTierChoice, true)
        XCTAssertEqual(
            profiles.last?.offersModelTierChoice,
            false,
            "A profile pinned to one model offers no intelligence control."
        )
        XCTAssertEqual(profiles.first?.userSelectable, true)
        XCTAssertEqual(
            profiles.last?.userSelectable,
            false,
            "Without user_selectable, a delegation-only profile is not offered."
        )
    }

    func testStartTurnOmitsModelTierWhenTheUserChoseNone() async throws {
        var payloadKeys: Set<String> = []
        ChatMockBackendURLProtocol.respond { request in
            let payload = try XCTUnwrap(Self.jsonObject(from: request) as? [String: Any])
            payloadKeys = Set(payload.keys)
            return .json(
                #"{"turn_id":"turn-default","conversation_id":"web_conv_tier","first_seq":0}"#
            )
        }

        _ = try await makeClient().startTurn(
            turnID: "turn-default",
            prompt: "Hi",
            conversationID: "web_conv_tier",
            profileID: "default_assistant",
            attachments: []
        )

        XCTAssertFalse(
            payloadKeys.contains("model_tier"),
            "No selection must leave the key off entirely so the backend applies its own default."
        )
    }

    func testStartTurnSendsSelectedModelTier() async throws {
        var sentTier: String?
        ChatMockBackendURLProtocol.respond { request in
            let payload = try XCTUnwrap(Self.jsonObject(from: request) as? [String: Any])
            sentTier = payload["model_tier"] as? String
            return .json(
                #"{"turn_id":"turn-deep","conversation_id":"web_conv_tier","first_seq":0}"#
            )
        }

        _ = try await makeClient().startTurn(
            turnID: "turn-deep",
            prompt: "Think hard",
            conversationID: "web_conv_tier",
            profileID: "default_assistant",
            attachments: [],
            modelTier: "deep"
        )

        XCTAssertEqual(sentTier, "deep")
    }

    func testStartTurnSendsWebPayloadAndSubscribeDecodesSSE() async throws {
        var sawStartRequest = false
        var streamQueryItems: [String: String] = [:]
        ChatMockBackendURLProtocol.respond { request in
            let path = request.url?.path ?? ""
            if request.httpMethod == "POST", path == "/api/v1/chat/turns" {
                XCTAssertEqual(request.value(forHTTPHeaderField: "Content-Type"), "application/json")
                let payload = try XCTUnwrap(Self.jsonObject(from: request) as? [String: Any])
                XCTAssertEqual(payload["turn_id"] as? String, "turn-1")
                XCTAssertEqual(payload["prompt"] as? String, "Hi")
                XCTAssertEqual(payload["conversation_id"] as? String, "web_conv_stream")
                XCTAssertEqual(payload["profile_id"] as? String, "default_assistant")
                XCTAssertEqual(payload["interface_type"] as? String, "web")
                sawStartRequest = true
                return .json(
                    #"{"turn_id":"turn-1","conversation_id":"web_conv_stream","first_seq":3}"#
                )
            }
            XCTAssertEqual(request.httpMethod, "GET")
            XCTAssertEqual(path, "/api/v1/chat/conversations/web_conv_stream/stream")
            streamQueryItems = Self.queryItems(from: request)
            return .text(
                """
                event: turn_started
                data: {"turn_id":"turn-1","seq":3}

                event: text
                data: {"content":"Hello"}

                event: turn_ended
                data: {"turn_id":"turn-1","status":"complete"}

                """
            )
        }

        let client = makeClient()
        let start = try await client.startTurn(
            turnID: "turn-1",
            prompt: "Hi",
            conversationID: "web_conv_stream",
            profileID: "default_assistant",
            attachments: []
        )

        XCTAssertFalse(start.alreadyComplete)
        XCTAssertFalse(start.incomplete)
        XCTAssertEqual(start.firstSeq, 3)
        XCTAssertEqual(start.conversationID, "web_conv_stream")
        XCTAssertTrue(sawStartRequest)

        let stream = try await client.subscribeToTurn(
            conversationID: start.conversationID,
            fromSeq: start.firstSeq,
            ackSeq: nil
        )
        var events: [ChatStreamEvent] = []
        for try await event in stream {
            events.append(event)
        }

        XCTAssertEqual(events.map(\.type), [.turnStarted, .text, .turnEnded])
        XCTAssertEqual(events.first { $0.type == .text }?.text, "Hello")
        // The send-and-watch subscribe uses follow=false and starts at first_seq.
        XCTAssertEqual(streamQueryItems["follow"], "false")
        XCTAssertEqual(streamQueryItems["from_seq"], "3")
    }

    func testSubscribeToTurnResumesFromSeqWithAck() async throws {
        var streamQueryItems: [String: String] = [:]
        ChatMockBackendURLProtocol.respond { request in
            streamQueryItems = Self.queryItems(from: request)
            return .text("event: turn_ended\ndata: {\"turn_id\":\"turn-resume\",\"seq\":9}\n\n")
        }

        let stream = try await makeClient().subscribeToTurn(
            conversationID: "web_conv_resume",
            fromSeq: 7,
            ackSeq: 6
        )
        for try await _ in stream {}

        // A resume after a drop re-subscribes from the last applied seq and acks
        // everything already seen so the server suppresses the disconnect push.
        XCTAssertEqual(streamQueryItems["follow"], "false")
        XCTAssertEqual(streamQueryItems["from_seq"], "7")
        XCTAssertEqual(streamQueryItems["ack_seq"], "6")
    }

    func testConversationStreamDetectsMarkupWithJSONContentType() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .json("\n <html><body>Sign in</body></html>")
        }

        do {
            _ = try await makeClient().subscribeToTurn(
                conversationID: "web_conv_auth_wall",
                fromSeq: 0,
                ackSeq: nil
            )
            XCTFail("Expected streamed markup to fail before returning a stream")
        } catch let error as ChatAPIError {
            XCTAssertEqual(error, .authWall)
        }
    }

    func testActivityStreamDetectsMarkupWithJSONContentType() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .json("\n <html><body>Sign in</body></html>")
        }

        do {
            _ = try await makeClient().connectActivityStream()
            XCTFail("Expected streamed markup to fail before returning a stream")
        } catch let error as ChatAPIError {
            XCTAssertEqual(error, .authWall)
        }
    }

    func testConversationStreamDetectsMarkupWithSSEContentTypeDuringIteration() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .text("\n <html><body>Sign in</body></html>")
        }

        let stream = try await makeClient().subscribeToTurn(
            conversationID: "web_conv_auth_wall",
            fromSeq: 0,
            ackSeq: nil
        )
        do {
            for try await _ in stream {}
            XCTFail("Expected SSE-labelled markup to fail during iteration")
        } catch let error as ChatAPIError {
            XCTAssertEqual(error, .authWall)
        }
    }

    func testActivityStreamDetectsMarkupWithSSEContentTypeDuringIteration() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .text("\n <html><body>Sign in</body></html>")
        }

        let stream = try await makeClient().connectActivityStream()
        do {
            for try await _ in stream {}
            XCTFail("Expected SSE-labelled markup to fail during iteration")
        } catch let error as ChatAPIError {
            XCTAssertEqual(error, .authWall)
        }
    }

    func testActivityStreamSurfacesHeartbeatAsControlEvent() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .text("event: heartbeat\ndata: {}\n\n")
        }

        let stream = try await makeClient().connectActivityStream()
        var events: [ChatActivityStreamEvent] = []
        for try await event in stream {
            events.append(event)
        }

        XCTAssertEqual(events, [.control])
    }

    func testActivityStreamDistinguishesConversationActivity() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .text(
                "event: conversation_activity\n"
                    + "data: {\"conversation_id\":\"conv-1\",\"reason\":\"turn_started\"}\n\n"
            )
        }

        let stream = try await makeClient().connectActivityStream()
        var events: [ChatActivityStreamEvent] = []
        for try await event in stream {
            events.append(event)
        }

        XCTAssertEqual(
            events,
            [.activity(ChatConversationActivity(conversationID: "conv-1", reason: "turn_started"))]
        )
    }

    func testConversationStreamDetectsNonSuccessMarkupBeforeStatusHandling() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .json("<html><body>Access denied</body></html>", statusCode: 403)
        }

        do {
            _ = try await makeClient().connectEvents(conversationID: "web_conv_auth_wall")
            XCTFail("Expected non-success streamed markup to be detected as an auth wall")
        } catch let error as ChatAPIError {
            XCTAssertEqual(error, .authWall)
        }
    }

    func testActivityStreamDetectsNonSuccessMarkupBeforeStatusHandling() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .json("<html><body>Access denied</body></html>", statusCode: 401)
        }

        do {
            _ = try await makeClient().connectActivityStream()
            XCTFail("Expected non-success streamed markup to be detected as an auth wall")
        } catch let error as ChatAPIError {
            XCTAssertEqual(error, .authWall)
        }
    }

    func testStartTurnAlreadyCompleteReportsFlag() async throws {
        var sawStreamRequest = false
        ChatMockBackendURLProtocol.respond { request in
            let path = request.url?.path ?? ""
            if request.httpMethod == "POST", path == "/api/v1/chat/turns" {
                return .json(
                    #"{"turn_id":"turn-dup","conversation_id":"web_conv_dup","first_seq":0,"already_complete":true,"incomplete":true}"#
                )
            }
            sawStreamRequest = true
            return .text("event: turn_ended\ndata: {\"turn_id\":\"turn-dup\"}\n\n")
        }

        let start = try await makeClient().startTurn(
            turnID: "turn-dup",
            prompt: "Hi again",
            conversationID: "web_conv_dup",
            profileID: "default_assistant",
            attachments: []
        )

        XCTAssertTrue(start.alreadyComplete)
        XCTAssertTrue(start.incomplete)
        // The caller reloads history instead of subscribing, so no stream opens.
        XCTAssertFalse(sawStreamRequest)
    }

    func testStartTurnConflictCarriesRunningTurnID() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .json(
                """
                {
                  "detail": {
                    "message": "This conversation already has a running turn.",
                    "active_turn_id": "turn-already-running"
                  }
                }
                """,
                statusCode: 409
            )
        }

        do {
            _ = try await makeClient().startTurn(
                turnID: "turn-rival",
                prompt: "Change direction",
                conversationID: "web_conv_conflict",
                profileID: "default_assistant",
                attachments: []
            )
            XCTFail("startTurn should expose the running turn from a 409 response")
        } catch ChatAPIError.turnAlreadyRunning(let activeTurnID, let steerable) {
            XCTAssertEqual(activeTurnID, "turn-already-running")
            XCTAssertTrue(steerable, "Missing steerable field should default to true for older backends")
        }
    }

    func testStartTurnConflictDecodesSteerableFalse() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .json(
                """
                {
                  "detail": {
                    "message": "This conversation already has a running turn that cannot be steered.",
                    "active_turn_id": "turn-non-steerable",
                    "active_turn_first_seq": 4,
                    "steerable": false
                  }
                }
                """,
                statusCode: 409
            )
        }

        do {
            _ = try await makeClient().startTurn(
                turnID: "turn-rival",
                prompt: "Change direction",
                conversationID: "web_conv_conflict",
                profileID: "default_assistant",
                attachments: []
            )
            XCTFail("startTurn should throw turnAlreadyRunning on 409")
        } catch ChatAPIError.turnAlreadyRunning(let activeTurnID, let steerable) {
            XCTAssertEqual(activeTurnID, "turn-non-steerable")
            XCTAssertFalse(steerable)
        }
    }

    func testCancelTurnPostsConversationID() async throws {
        var payload: [String: Any]?
        ChatMockBackendURLProtocol.respond { request in
            XCTAssertEqual(request.httpMethod, "POST")
            XCTAssertTrue(request.url?.absoluteString.contains("/api/v1/chat/turns/turn%20one/cancel") == true)
            payload = try Self.jsonObject(from: request) as? [String: Any]
            return .json(
                #"{"turn_id":"turn one","conversation_id":"web_conv_cancel","status":"cancelling","already_complete":false}"#
            )
        }

        let result = try await makeClient().cancelTurn(
            turnID: "turn one",
            conversationID: "web_conv_cancel"
        )

        XCTAssertEqual(payload?["conversation_id"] as? String, "web_conv_cancel")
        XCTAssertEqual(result.status, "cancelling")
        XCTAssertFalse(result.alreadyComplete)
    }

    func testSteerTurnPostsPrompt() async throws {
        var payload: [String: Any]?
        ChatMockBackendURLProtocol.respond { request in
            XCTAssertEqual(request.httpMethod, "POST")
            XCTAssertEqual(request.url?.path, "/api/v1/chat/turns/turn-steer/steer")
            payload = try Self.jsonObject(from: request) as? [String: Any]
            return .json(
                #"{"turn_id":"turn-steer","conversation_id":"web_conv_steer","accepted":true}"#
            )
        }

        let result = try await makeClient().steerTurn(
            turnID: "turn-steer",
            conversationID: "web_conv_steer",
            prompt: "focus on tomorrow"
        )

        XCTAssertEqual(payload?["conversation_id"] as? String, "web_conv_steer")
        XCTAssertEqual(payload?["prompt"] as? String, "focus on tomorrow")
        XCTAssertTrue(result.accepted)
    }

    func testSteerTurnSendsInputIDAndDistinguishes409HeaderCodes() async throws {
        var payload: [String: Any]?
        ChatMockBackendURLProtocol.respond { request in
            payload = try Self.jsonObject(from: request) as? [String: Any]
            return .json(
                #"{"turn_id":"turn-steer","conversation_id":"web_conv_steer","accepted":true}"#
            )
        }
        _ = try await makeClient().steerTurn(
            turnID: "turn-steer",
            conversationID: "web_conv_steer",
            prompt: "focus on tomorrow",
            inputID: "input-uuid-1"
        )
        XCTAssertEqual(payload?["input_id"] as? String, "input-uuid-1")

        ChatMockBackendURLProtocol.respond { _ in
            .json(
                #"{"detail":"Turn is running but cannot be steered."}"#,
                statusCode: 409,
                headers: ["X-Steer-Error-Code": "turn_not_steerable"]
            )
        }
        do {
            _ = try await makeClient().steerTurn(
                turnID: "turn-steer",
                conversationID: "web_conv_steer",
                prompt: "focus on tomorrow",
                inputID: "input-uuid-2"
            )
            XCTFail("Expected turnNotSteerable")
        } catch ChatAPIError.turnNotSteerable(let detail) {
            XCTAssertEqual(detail, "Turn is running but cannot be steered.")
        }

        ChatMockBackendURLProtocol.respond { _ in
            .json(
                #"{"detail":"Turn is not running."}"#,
                statusCode: 409,
                headers: ["X-Steer-Error-Code": "turn_not_running"]
            )
        }
        do {
            _ = try await makeClient().steerTurn(
                turnID: "turn-steer",
                conversationID: "web_conv_steer",
                prompt: "focus on tomorrow",
                inputID: "input-uuid-3"
            )
            XCTFail("Expected turnNotRunning")
        } catch ChatAPIError.turnNotRunning(let detail) {
            XCTAssertEqual(detail, "Turn is not running.")
        }

        ChatMockBackendURLProtocol.respond { _ in
            .json(#"{"detail":"Legacy conflict"}"#, statusCode: 409)
        }
        do {
            _ = try await makeClient().steerTurn(
                turnID: "turn-steer",
                conversationID: "web_conv_steer",
                prompt: "focus on tomorrow"
            )
            XCTFail("Expected generic 409 server error when header is absent")
        } catch ChatAPIError.server(let statusCode, let detail, _) {
            XCTAssertEqual(statusCode, 409)
            XCTAssertEqual(detail, "Legacy conflict")
        }
    }

    func testConnectEventsSendsAckSeqAndEventTypeFilter() async throws {
        var queryItems: [String: String] = [:]
        ChatMockBackendURLProtocol.respond { request in
            queryItems = Self.queryItems(from: request)
            return .text("event: heartbeat\ndata: {}\n\n")
        }

        let stream = try await makeClient().connectEvents(
            conversationID: "web_conv_follow",
            ackSeq: 12,
            eventTypes: ["message", "turn_ended"]
        )
        for try await _ in stream {}

        XCTAssertEqual(queryItems["follow"], "true")
        XCTAssertEqual(queryItems["from_seq"], "-1")
        XCTAssertEqual(queryItems["ack_seq"], "12")
        XCTAssertEqual(queryItems["event_types"], "message,turn_ended")
    }

    func testConnectEventsDecodesUserInputFrames() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .text(
                """
                event: text
                data: {"turn_id":"turn-live-steer","content":"Working","seq":1}

                event: user_input
                data: {"turn_id":"turn-live-steer","content":"focus on tomorrow","seq":2}

                """
            )
        }

        let stream = try await makeClient().connectEvents(conversationID: "web_conv_follow")
        var events: [ChatStreamEvent] = []
        for try await event in stream {
            events.append(event)
        }

        XCTAssertEqual(events.map(\.type), [.text, .userInput])
        XCTAssertEqual(events.map(\.text), ["Working", "focus on tomorrow"])
        XCTAssertEqual(events.map(\.turnID), ["turn-live-steer", "turn-live-steer"])
        XCTAssertEqual(events.map(\.seq), [1, 2])
    }

    func testConnectEventsThrowsWhileConnectingOnHTTPError() async throws {
        var streamRequests = 0
        ChatMockBackendURLProtocol.respond { _ in
            streamRequests += 1
            return .json(#"{"detail":"boom"}"#, statusCode: 500)
        }

        // The error must surface from the connect call itself, not lazily once
        // the caller starts iterating. The live-updates reconnect loop relies on
        // this so a down/erroring endpoint keeps growing the backoff instead of
        // resetting it after merely constructing a stream object.
        do {
            _ = try await makeClient().connectEvents(conversationID: "web_conv_down")
            XCTFail("connectEvents should throw when the stream endpoint errors")
        } catch ChatAPIError.server(let statusCode, _, _) {
            XCTAssertEqual(statusCode, 500)
        }
        XCTAssertEqual(streamRequests, 1)
    }

    func testAcknowledgePostsConversationAndSeq() async throws {
        var payload: [String: Any]?
        var path: String?
        ChatMockBackendURLProtocol.respond { request in
            path = request.url?.path
            payload = try Self.jsonObject(from: request) as? [String: Any]
            return .json("{}")
        }

        try await makeClient().acknowledge(conversationID: "web_conv_ack", ackSeq: 5)

        XCTAssertEqual(path, "/api/v1/chat/ack")
        XCTAssertEqual(payload?["conversation_id"] as? String, "web_conv_ack")
        XCTAssertEqual(payload?["ack_seq"] as? Int, 5)
    }

    func testGetMessagesPageSendsAfterTimestamp() async throws {
        var queryItems: [String: String] = [:]
        ChatMockBackendURLProtocol.respond { request in
            queryItems = Self.queryItems(from: request)
            return .json(
                """
                {
                  "conversation_id":"web_conv_after",
                  "messages":[],
                  "count":0,
                  "total_messages":0,
                  "has_more_before":false,
                  "has_more_after":false
                }
                """
            )
        }

        let after = Date(timeIntervalSince1970: 1_700_000_000)
        _ = try await makeClient().getMessagesPage(conversationID: "web_conv_after", after: after, limit: 100)

        XCTAssertEqual(queryItems["limit"], "100")
        XCTAssertNotNil(queryItems["after"])
        XCTAssertTrue(queryItems["after"]?.hasPrefix("2023-11-14T") == true)
    }

    func testGetMessagesPageSendsAfterIDAlongsideAfter() async throws {
        var queryItems: [String: String] = [:]
        ChatMockBackendURLProtocol.respond { request in
            queryItems = Self.queryItems(from: request)
            return .json(
                #"{"conversation_id":"web_conv_after_id","messages":[],"count":0,"total_messages":0,"has_more_before":false,"has_more_after":false}"#
            )
        }

        let after = Date(timeIntervalSince1970: 1_700_000_000)
        _ = try await makeClient().getMessagesPage(
            conversationID: "web_conv_after_id",
            afterID: 42,
            after: after,
            limit: 100
        )

        XCTAssertEqual(queryItems["after_id"], "42")
        XCTAssertEqual(queryItems["limit"], "100")
        XCTAssertNotNil(queryItems["after"])
    }

    func testFetchMessagesAdvancesAfterIDAndBreaksOnRepeatedAnchorOrDuplicatePage() async throws {
        var requests: [[String: String]] = []
        ChatMockBackendURLProtocol.respond { request in
            let items = Self.queryItems(from: request)
            requests.append(items)
            switch requests.count {
            case 1:
                // Same timestamp across messages, advancing by internal_id.
                return .json(
                    """
                    {
                      "conversation_id":"web_conv_page",
                      "messages":[
                        {"internal_id":11,"role":"user","content":"A","timestamp":"2026-06-08T12:00:00Z"},
                        {"internal_id":12,"role":"assistant","content":"B","timestamp":"2026-06-08T12:00:00Z"}
                      ],
                      "count":2,"total_messages":4,"has_more_before":false,"has_more_after":true
                    }
                    """
                )
            case 2:
                return .json(
                    """
                    {
                      "conversation_id":"web_conv_page",
                      "messages":[
                        {"internal_id":13,"role":"user","content":"C","timestamp":"2026-06-08T12:00:00Z"}
                      ],
                      "count":1,"total_messages":4,"has_more_before":false,"has_more_after":true
                    }
                    """
                )
            default:
                // Simulated legacy/buggy server returning already-seen rows with has_more_after=true.
                return .json(
                    """
                    {
                      "conversation_id":"web_conv_page",
                      "messages":[
                        {"internal_id":13,"role":"user","content":"C","timestamp":"2026-06-08T12:00:00Z"}
                      ],
                      "count":1,"total_messages":4,"has_more_before":false,"has_more_after":true
                    }
                    """
                )
            }
        }

        let after = Date(timeIntervalSince1970: 1_780_920_000)
        let page = try await makeClient().fetchMessages(
            conversationID: "web_conv_page",
            afterID: 10,
            after: after,
            pageSize: 2
        )

        XCTAssertEqual(page.messages.map(\.internalID), ["11", "12", "13"])
        XCTAssertFalse(page.reachedEnd, "Breaking early while has_more_after=true must report stalled pagination.")
        XCTAssertEqual(requests.count, 3)
        XCTAssertEqual(requests[0]["after_id"], "10")
        XCTAssertEqual(requests[1]["after_id"], "12")
        XCTAssertEqual(requests[2]["after_id"], "13")
        XCTAssertNotNil(requests[0]["after"])
        XCTAssertNotNil(requests[1]["after"])
    }

    func testFetchMessagesReportsReachedEndWhenHasMoreAfterIsFalse() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .json(
                """
                {
                  "conversation_id":"web_conv_done",
                  "messages":[
                    {"internal_id":14,"role":"assistant","content":"Done","timestamp":"2026-06-08T12:00:05Z"}
                  ],
                  "count":1,"total_messages":14,"has_more_before":false,"has_more_after":false
                }
                """
            )
        }

        let page = try await makeClient().fetchMessages(
            conversationID: "web_conv_done",
            afterID: 13,
            after: nil,
            pageSize: 10
        )

        XCTAssertEqual(page.messages.map(\.internalID), ["14"])
        XCTAssertTrue(page.reachedEnd)
    }

    func testGetMessagesDecodesActiveTurnSteerableFalseAndDefaultsTrue() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .json(
                """
                {
                  "conversation_id":"web_conv_steerable",
                  "messages":[],
                  "count":0,
                  "total_messages":0,
                  "has_more_before":false,
                  "has_more_after":false,
                  "active_turns":[
                    {
                      "turn_id":"turn-steerable-default",
                      "started_at":"2026-06-08T12:00:00Z",
                      "latest_seq":1,
                      "status":"running"
                    },
                    {
                      "turn_id":"turn-not-steerable",
                      "started_at":"2026-06-08T12:00:01Z",
                      "latest_seq":2,
                      "status":"running",
                      "steerable":false
                    }
                  ]
                }
                """
            )
        }

        let response = try await makeClient().getMessagesPage(
            conversationID: "web_conv_steerable",
            after: nil,
            limit: 100
        )

        XCTAssertEqual(response.activeTurns.count, 2)
        XCTAssertTrue(response.activeTurns[0].steerable)
        XCTAssertFalse(response.activeTurns[1].steerable)
    }

    func testGetMessagesDecodesActiveTurns() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .json(
                """
                {
                  "conversation_id":"web_conv_turns",
                  "messages":[],
                  "count":0,
                  "total_messages":0,
                  "has_more_before":false,
                  "has_more_after":false,
                  "active_turns":[
                    {
                      "turn_id":"turn-1",
                      "started_at":"2026-06-08T12:00:00Z",
                      "latest_seq":7,
                      "status":"running",
                      "pending_steers":[
                        {"content":"focus on tomorrow","input_id":"steer-1"}
                      ]
                    }
                  ]
                }
                """
            )
        }

        let response = try await makeClient().getMessagesPage(conversationID: "web_conv_turns", after: nil, limit: 100)

        XCTAssertEqual(response.activeTurns.count, 1)
        let turn = try XCTUnwrap(response.activeTurns.first)
        XCTAssertEqual(turn.turnID, "turn-1")
        XCTAssertEqual(turn.latestSeq, 7)
        XCTAssertEqual(turn.status, "running")
        XCTAssertEqual(turn.startedAt, Date(timeIntervalSince1970: 1_780_920_000))
        XCTAssertEqual(
            turn.pendingSteers,
            [ChatPendingSteerInfo(content: "focus on tomorrow", inputID: "steer-1")]
        )
    }

    func testGetMessagesWithoutActiveTurnsDecodesEmpty() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .json(
                """
                {
                  "conversation_id":"web_conv_no_turns",
                  "messages":[],
                  "count":0,
                  "total_messages":0,
                  "has_more_before":false,
                  "has_more_after":false
                }
                """
            )
        }

        let response = try await makeClient().getMessagesPage(conversationID: "web_conv_no_turns", after: nil, limit: 100)

        XCTAssertTrue(response.activeTurns.isEmpty)
    }

    func testConfirmToolIncludesApprovingInterfaceIOS() async throws {
        var sawConfirmRequest = false
        ChatMockBackendURLProtocol.respond { request in
            guard request.url?.path == "/api/v1/chat/confirm_tool" else {
                return .json(#"{"confirmations":[]}"#)
            }
            sawConfirmRequest = true
            XCTAssertEqual(request.httpMethod, "POST")
            let payload = try XCTUnwrap(Self.jsonObject(from: request) as? [String: Any])
            XCTAssertEqual(payload["request_id"] as? String, "confirm-1")
            XCTAssertEqual(payload["approved"] as? Bool, true)
            XCTAssertEqual(payload["conversation_id"] as? String, "web_conv_1")
            XCTAssertEqual(payload["approving_interface"] as? String, "ios")
            return .json(#"{"success":true,"message":"approved"}"#)
        }

        try await makeClient().confirmTool(
            requestID: "confirm-1",
            conversationID: "web_conv_1",
            approved: true
        )
        XCTAssertTrue(sawConfirmRequest)
    }

    func testUploadAndDeleteAttachmentUseAuthenticatedEndpoints() async throws {
        let fileURL = FileManager.default.temporaryDirectory.appendingPathComponent("chat-test.txt")
        try Data("hello".utf8).write(to: fileURL)

        var sawUpload = false
        ChatMockBackendURLProtocol.respond { request in
            if request.url?.path == "/api/attachments/upload" {
                sawUpload = true
                XCTAssertEqual(request.httpMethod, "POST")
                XCTAssertTrue(request.value(forHTTPHeaderField: "Content-Type")?.hasPrefix("multipart/form-data") == true)
                XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer \(self.apiToken)")
                XCTAssertTrue(String(data: request.bodyData, encoding: .utf8)?.contains("hello") == true)
                return .json(
                    """
                    {
                      "attachment_id": "11111111-1111-1111-1111-111111111111",
                      "filename": "chat-test.txt",
                      "content_type": "text/plain",
                      "size": 5,
                      "url": "/api/attachments/11111111-1111-1111-1111-111111111111"
                    }
                    """
                )
            }
            XCTAssertTrue(sawUpload)
            XCTAssertEqual(request.httpMethod, "DELETE")
            XCTAssertEqual(request.url?.path, "/api/attachments/11111111-1111-1111-1111-111111111111")
            return .json(#"{"message":"deleted"}"#)
        }

        let upload = try await makeClient().uploadAttachment(fileURL: fileURL, mimeType: "text/plain")
        XCTAssertEqual(upload.url, "/api/attachments/11111111-1111-1111-1111-111111111111")
        try await makeClient().deleteAttachment(attachmentID: upload.attachmentID)
    }

    func testResponse401OnIdempotentGETRefreshesAndRetriesOnce() async throws {
        seedRefreshToken()
        let getRequests = AtomicCounter()
        let refreshRequests = AtomicCounter()
        ChatMockBackendURLProtocol.respond { request in
            switch request.url?.path {
            case "/api/auth/refresh":
                _ = refreshRequests.increment()
                return .json(#"{"api_token":"rotated","refresh_token":"rotated-refresh","expires_in":7200}"#)
            case "/api/v1/profiles":
                // First attempt is rejected; the retry (with the rotated token)
                // succeeds. The client must replay exactly once.
                if getRequests.increment() <= 1 {
                    return .json(#"{"detail":"expired token"}"#, statusCode: 401)
                }
                return .json(#"{"profiles":[],"default_profile_id":"default_assistant"}"#)
            default:
                return .json(#"{"detail":"unexpected"}"#, statusCode: 404)
            }
        }

        let response = try await makeClient().listProfiles()

        XCTAssertEqual(response.defaultProfileID, "default_assistant")
        XCTAssertEqual(getRequests.value, 2, "the GET is retried exactly once after refresh")
        XCTAssertEqual(refreshRequests.value, 1, "exactly one coalesced refresh")
    }

    func testConcurrentResponse401sShareOneForcedRefresh() async throws {
        seedRefreshToken()
        let getRequests = AtomicCounter()
        let refreshRequests = AtomicCounter()
        let authManager = makeAuthManager()
        let client = ChatAPIClient(authManager: authManager)
        ChatMockBackendURLProtocol.respond { request in
            switch request.url?.path {
            case "/api/auth/refresh":
                _ = refreshRequests.increment()
                return .json(#"{"api_token":"rotated","refresh_token":"rotated-refresh","expires_in":7200}"#)
            case "/api/v1/profiles":
                _ = getRequests.increment()
                if request.value(forHTTPHeaderField: "Authorization") == "Bearer \(self.apiToken)" {
                    return .json(#"{"detail":"expired token"}"#, statusCode: 401)
                }
                return .json(#"{"profiles":[],"default_profile_id":"default_assistant"}"#)
            default:
                return .json(#"{"detail":"unexpected"}"#, statusCode: 404)
            }
        }

        async let first = client.listProfiles()
        async let second = client.listProfiles()
        let responses = try await (first, second)

        XCTAssertEqual(responses.0.defaultProfileID, "default_assistant")
        XCTAssertEqual(responses.1.defaultProfileID, "default_assistant")
        XCTAssertTrue(
            (3 ... 4).contains(getRequests.value),
            "each GET runs once and only requests that used the rejected token retry"
        )
        XCTAssertEqual(refreshRequests.value, 1, "concurrent 401 recovery is single-flight")
        XCTAssertFalse(authManager.authRequired)
    }

    func testResponse401AfterHonouredRefreshIsTransientAndKeepsCredentials() async throws {
        // The edge gateway answers 401 while it cannot fetch the backend's JWKS (a
        // backend restart). The refresh endpoint is not gated, so it still honours
        // the credentials: the session is fine and must not be thrown away.
        seedRefreshToken()
        let getRequests = AtomicCounter()
        let refreshRequests = AtomicCounter()
        let authManager = makeAuthManager()
        ChatMockBackendURLProtocol.respond { request in
            switch request.url?.path {
            case "/api/auth/refresh":
                _ = refreshRequests.increment()
                return .json(#"{"api_token":"rotated","refresh_token":"rotated-refresh","expires_in":7200}"#)
            case "/api/v1/profiles":
                _ = getRequests.increment()
                return .json("Jwks remote fetch is failed", statusCode: 401, headers: ["Content-Type": "text/plain"])
            default:
                return .json(#"{"detail":"unexpected"}"#, statusCode: 404)
            }
        }

        do {
            _ = try await ChatAPIClient(authManager: authManager).listProfiles()
            XCTFail("Expected a persistent 401 to throw")
        } catch AuthError.transient {
            XCTAssertEqual(getRequests.value, 2, "the GET is retried exactly once, not repeatedly")
            XCTAssertEqual(refreshRequests.value, 1)
            XCTAssertFalse(authManager.authRequired, "an honoured refresh means the session is still good")
            XCTAssertEqual(KeychainHelper.readString(key: "fa_api_token"), "rotated")
        }
    }

    func testResponse401WithNoRefreshTokenLatchesAuthRequired() async throws {
        // No refresh token is seeded (only the base setUp's api token). A
        // response-time 401 forces a refresh that immediately hits
        // `performRefresh`'s no-credentials branch — the terminal auth state must
        // still latch so the user gets the re-auth affordance, not silence.
        let getRequests = AtomicCounter()
        let authManager = makeAuthManager()
        ChatMockBackendURLProtocol.respond { request in
            switch request.url?.path {
            case "/api/v1/profiles":
                _ = getRequests.increment()
                return .json(#"{"detail":"expired token"}"#, statusCode: 401)
            default:
                return .json(#"{"detail":"unexpected"}"#, statusCode: 404)
            }
        }

        do {
            _ = try await ChatAPIClient(authManager: authManager).listProfiles()
            XCTFail("Expected a 401 with no refresh token to throw")
        } catch AuthError.noCredentials {
            XCTAssertEqual(getRequests.value, 1, "no retry is possible without a refresh token")
            XCTAssertTrue(
                authManager.authRequired,
                "a 401 with no stored refresh token must latch the terminal auth state"
            )
        }
    }

    func testResponse401OnNonIdempotentPOSTIsNotRetried() async throws {
        seedRefreshToken()
        let postRequests = AtomicCounter()
        let refreshRequests = AtomicCounter()
        ChatMockBackendURLProtocol.respond { request in
            if request.url?.path == "/api/auth/refresh" {
                _ = refreshRequests.increment()
                return .json(#"{"api_token":"rotated","refresh_token":"rotated-refresh","expires_in":7200}"#)
            }
            if request.httpMethod == "POST", request.url?.path == "/api/v1/chat/turns" {
                _ = postRequests.increment()
                return .json(#"{"detail":"expired token"}"#, statusCode: 401)
            }
            return .json(#"{"detail":"unexpected"}"#, statusCode: 404)
        }

        do {
            _ = try await makeClient().startTurn(
                turnID: "turn-401",
                prompt: "Hi",
                conversationID: "web_conv_401",
                profileID: "default_assistant",
                attachments: []
            )
            XCTFail("Expected the non-idempotent turn start to throw on 401")
        } catch ChatAPIError.server(let statusCode, _, _) {
            XCTAssertEqual(statusCode, 401)
            XCTAssertEqual(postRequests.value, 1, "a turn start must never be refreshed-and-replayed")
            XCTAssertEqual(refreshRequests.value, 0)
        }
    }

    func test429RetryAfterHeaderIsCarriedOnServerError() async throws {
        // Finding F5: a 429's `Retry-After` header must be parsed onto
        // `ChatAPIError.server` so the classifier can honor the server's backoff
        // instead of the hard-coded default.
        ChatMockBackendURLProtocol.respond { _ in
            .json(#"{"detail":"slow down"}"#, statusCode: 429, headers: ["Retry-After": "30"])
        }

        do {
            _ = try await makeClient().listConversations()
            XCTFail("Expected a 429 to throw")
        } catch let ChatAPIError.server(statusCode, _, retryAfter) {
            XCTAssertEqual(statusCode, 429)
            XCTAssertEqual(retryAfter, 30)
            XCTAssertEqual(
                ChatViewModel.retryAfterSeconds(from: ChatAPIError.server(
                    statusCode: statusCode, detail: nil, retryAfter: retryAfter
                )),
                30,
                "the parser reads the header value"
            )
        }
    }

    func test429WithoutHeaderFallsBackToNumericDetail() async throws {
        // Finding F5: with no `Retry-After` header, a numeric JSON detail (e.g. "45")
        // is still honored as the backoff.
        ChatMockBackendURLProtocol.respond { _ in
            .json(#"{"detail":"45"}"#, statusCode: 429)
        }

        do {
            _ = try await makeClient().listConversations()
            XCTFail("Expected a 429 to throw")
        } catch let ChatAPIError.server(statusCode, _, retryAfter) {
            XCTAssertEqual(statusCode, 429)
            XCTAssertNil(retryAfter, "no header ⇒ no parsed header value")
            XCTAssertEqual(
                ChatViewModel.retryAfterSeconds(from: ChatAPIError.server(
                    statusCode: statusCode, detail: "45", retryAfter: nil
                )),
                45,
                "the numeric-detail fallback still applies"
            )
        }
    }

    func testHTMLResponseSurfacesAuthWallInsteadOfDecodeError() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .json(
                "<html><head><title>Just a moment...</title></head><body></body></html>",
                headers: ["Content-Type": "text/html; charset=utf-8"]
            )
        }

        do {
            _ = try await makeClient().listProfiles()
            XCTFail("Expected an HTML login page to throw authWall")
        } catch let error as ChatAPIError {
            XCTAssertEqual(error, .authWall)
            XCTAssertEqual(error.errorDescription?.contains("authentication wall"), true)
        }
    }

    func testHTMLServerErrorRemainsADegradedServerFailure() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .json(
                "<html><body>Service unavailable</body></html>",
                statusCode: 503,
                headers: ["Content-Type": "text/html; charset=utf-8"]
            )
        }

        do {
            _ = try await makeClient().listProfiles()
            XCTFail("Expected a server error")
        } catch let ChatAPIError.server(statusCode, _, _) {
            XCTAssertEqual(statusCode, 503)
        }
    }

    func testHTMLStreamServerErrorRemainsADegradedServerFailure() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .json(
                "<html><body>Gateway unavailable</body></html>",
                statusCode: 503,
                headers: ["Content-Type": "text/html; charset=utf-8"]
            )
        }

        do {
            _ = try await makeClient().connectActivityStream()
            XCTFail("Expected a server error")
        } catch let ChatAPIError.server(statusCode, _, _) {
            XCTAssertEqual(statusCode, 503)
        }
    }

    func testMarkupBodyWithJSONContentTypeSurfacesAuthWall() async throws {
        // A followed redirect can deliver the wall's markup under any content
        // type; a body starting with "<" is still detected.
        ChatMockBackendURLProtocol.respond { _ in
            .json(
                "\n  <html><body>Sign in</body></html>",
                headers: ["Content-Type": "application/json"]
            )
        }

        do {
            _ = try await makeClient().listConversations()
            XCTFail("Expected HTML markup in the body to throw authWall")
        } catch ChatAPIError.authWall {}
    }

    func testAttachmentDownloadAcceptsNonJSONBodies() async throws {
        // An attachment body is the payload: an HTML/XML/SVG download must not
        // be mistaken for an auth wall, so downloads keep status-only checking.
        ChatMockBackendURLProtocol.respond { _ in
            .json(
                "<svg xmlns=\"http://www.w3.org/2000/svg\"><rect/></svg>",
                headers: ["Content-Type": "image/svg+xml"]
            )
        }

        let (data, contentType) = try await makeClient().downloadAttachment(path: "/api/attachments/att-1")

        XCTAssertEqual(String(decoding: data, as: UTF8.self), "<svg xmlns=\"http://www.w3.org/2000/svg\"><rect/></svg>")
        XCTAssertEqual(contentType, "image/svg+xml")
    }

    func testHTTPResponseReadsUseAuthWallChokepointsOrExplicitExemptions() throws {
        let projectDirectory = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
        let productionDirectory = projectDirectory.appendingPathComponent("FamilyAssistant")
        let enumerator = try XCTUnwrap(
            FileManager.default.enumerator(
                at: productionDirectory,
                includingPropertiesForKeys: nil
            )
        )
        var rawResponseReadCount = 0

        for case let fileURL as URL in enumerator where fileURL.pathExtension == "swift" {
            let lines = try String(contentsOf: fileURL, encoding: .utf8)
                .components(separatedBy: .newlines)
            for (index, line) in lines.enumerated()
                where line.contains(".data(for:") || line.contains(".bytes(for:")
            {
                rawResponseReadCount += 1
                let marker = lines[..<index]
                    .reversed()
                    .first { !$0.trimmingCharacters(in: .whitespaces).isEmpty }
                XCTAssertTrue(
                    marker?.contains("auth-wall-") == true,
                    "Raw response read must use a reviewed auth-wall marker: \(fileURL.lastPathComponent):\(index + 1)"
                )
            }
        }

        XCTAssertEqual(
            rawResponseReadCount,
            5,
            "New raw response reads must route through dataExpectingJSON or receive explicit review."
        )
    }

    /// Every SSE chunk the mock delivers is terminated with a blank line, even
    /// when the fixture that produced it stops after its `data:` line.
    ///
    /// `SSEParser` dispatches an event on `\n\n` and otherwise only at the
    /// end-of-stream `flush()`, which runs on a clean EOF and not on cancellation
    /// or failure. An unframed fixture therefore made delivery depend on whether
    /// the stream happened to close cleanly before anything cancelled it — and
    /// the follow loop cancels and restarts streams constantly, so the same event
    /// survived on a fast machine and vanished on a loaded CI runner. Framing at
    /// the mock's byte boundary means no fixture can reintroduce that race by
    /// being written a line short.
    func testMockFramesUnterminatedSSEBodies() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .text(
                """
                event: turn_started
                data: {"turn_id":"turn-unframed","seq":7}
                """
            )
        }

        let request = try await makeAuthManager().authorizedRequest(
            url: URL(string: "\(serverURL)/api/v1/chat/conversations/web_conv_unframed/stream")!,
            method: "GET"
        )
        let (data, _) = try await URLSession.shared.data(for: request)

        XCTAssertEqual(
            String(decoding: data, as: UTF8.self),
            """
            event: turn_started
            data: {"turn_id":"turn-unframed","seq":7}


            """
        )
    }

    /// An empty SSE body stays empty: framing must not invent a stray blank line
    /// for a response that carries no event at all (a held stream's opening
    /// chunk, or one finished without a tail).
    func testMockLeavesEmptySSEBodiesEmpty() async throws {
        ChatMockBackendURLProtocol.respond { _ in .text("") }

        let request = try await makeAuthManager().authorizedRequest(
            url: URL(string: "\(serverURL)/api/v1/chat/conversations/web_conv_empty/stream")!,
            method: "GET"
        )
        let (data, _) = try await URLSession.shared.data(for: request)

        XCTAssertTrue(data.isEmpty)
    }

    func testGetMessagesUsesBoundedDefaultLimit() async throws {
        var queryItems: [String: String] = [:]
        ChatMockBackendURLProtocol.respond { request in
            queryItems = Self.queryItems(from: request)
            return .json(
                """
                {
                  "conversation_id":"web_conv_bounded",
                  "messages":[],
                  "count":0,
                  "total_messages":0,
                  "has_more_before":true,
                  "has_more_after":false
                }
                """
            )
        }

        let response = try await makeClient().getMessages(
            conversationID: "web_conv_bounded",
            includeConversationProfile: true
        )

        let expectedLimit = String(ChatAPIClient.initialMessagePageSize)
        XCTAssertEqual(queryItems["limit"], expectedLimit)
        XCTAssertEqual(queryItems["include_conversation_profile"], "true")
        XCTAssertTrue(response.hasMoreBefore)
    }

    func testGetMessagesPageSendsBeforeIDAndDecodesConversationModelTier() async throws {
        var queryItems: [String: String] = [:]
        ChatMockBackendURLProtocol.respond { request in
            queryItems = Self.queryItems(from: request)
            return .json(
                """
                {
                  "conversation_id":"web_conv_before",
                  "messages":[],
                  "count":0,
                  "total_messages":0,
                  "has_more_before":false,
                  "has_more_after":true,
                  "conversation_model_tier":"deep"
                }
                """
            )
        }

        let response = try await makeClient().getMessagesPage(
            conversationID: "web_conv_before",
            beforeID: 42,
            after: nil,
            limit: 50
        )

        XCTAssertEqual(queryItems["before_id"], "42")
        XCTAssertEqual(queryItems["limit"], "50")
        XCTAssertEqual(response.conversationModelTier, "deep")
    }

    func testListConversationsFetchesRemainingPagesConcurrentlyInOrder() async throws {
        let requestedOffsets = AtomicCounter()
        ChatMockBackendURLProtocol.respond { request in
            let queryItems = Self.queryItems(from: request)
            let offset = Int(queryItems["offset"] ?? "0") ?? 0
            requestedOffsets.increment()
            switch offset {
            case 0:
                return .json(
                    """
                    {
                      "conversations":[
                        {"conversation_id":"c1","last_message":"1","last_timestamp":"2026-06-08T12:03:00Z","message_count":1},
                        {"conversation_id":"c2","last_message":"2","last_timestamp":"2026-06-08T12:02:00Z","message_count":1}
                      ],
                      "count":6
                    }
                    """
                )
            case 2:
                return .json(
                    """
                    {
                      "conversations":[
                        {"conversation_id":"c3","last_message":"3","last_timestamp":"2026-06-08T12:01:00Z","message_count":1},
                        {"conversation_id":"c4","last_message":"4","last_timestamp":"2026-06-08T12:00:00Z","message_count":1}
                      ],
                      "count":6
                    }
                    """
                )
            case 4:
                return .json(
                    """
                    {
                      "conversations":[
                        {"conversation_id":"c5","last_message":"5","last_timestamp":"2026-06-08T11:59:00Z","message_count":1},
                        {"conversation_id":"c6","last_message":"6","last_timestamp":"2026-06-08T11:58:00Z","message_count":1}
                      ],
                      "count":6
                    }
                    """
                )
            default:
                return .json(#"{"conversations":[],"count":6}"#)
            }
        }

        let conversations = try await makeClient().listConversations()

        XCTAssertEqual(requestedOffsets.value, 3)
        XCTAssertEqual(conversations.map(\.conversationID), ["c1", "c2", "c3", "c4", "c5", "c6"])
    }

    func testAuthorizedGET401RetryPreservesTimeoutAndTimingDelegate() async throws {
        final class TimingRecorder: @unchecked Sendable {
            private let lock = NSLock()
            private var items: [ChatRequestTiming] = []

            func append(_ timing: ChatRequestTiming) -> Int {
                lock.withLock {
                    items.append(timing)
                    return items.count
                }
            }

            var values: [ChatRequestTiming] {
                lock.withLock { items }
            }
        }

        seedRefreshToken()
        let recordedTimeoutsLock = NSLock()
        var recordedTimeouts: [TimeInterval] = []
        let recordedTimings = TimingRecorder()
        let messagesRequests = AtomicCounter()
        let refreshRequests = AtomicCounter()

        ChatMockBackendURLProtocol.respond { request in
            switch request.url?.path {
            case "/api/auth/refresh":
                _ = refreshRequests.increment()
                return .json(#"{"api_token":"rotated-token","refresh_token":"rotated-refresh","expires_in":7200}"#)
            case "/api/v1/chat/conversations/web_conv_retry_timeout/messages":
                recordedTimeoutsLock.withLock {
                    recordedTimeouts.append(request.timeoutInterval)
                }
                if messagesRequests.increment() == 1 {
                    return .json(#"{"detail":"expired"}"#, statusCode: 401)
                }
                return .json(
                    """
                    {
                      "conversation_id":"web_conv_retry_timeout",
                      "messages":[],
                      "count":0,
                      "total_messages":0,
                      "has_more_before":false,
                      "has_more_after":false
                    }
                    """
                )
            default:
                return .json(#"{"detail":"unexpected"}"#, statusCode: 404)
            }
        }

        let twoTimingsRecorded = expectation(description: "timing delegate invoked for initial and retry GET")
        var client = makeClient()
        client.requestTimingObserver = { timing in
            if recordedTimings.append(timing) == 2 {
                twoTimingsRecorded.fulfill()
            }
        }

        let response = try await client.getMessagesPage(
            conversationID: "web_conv_retry_timeout",
            after: nil,
            limit: 50,
            timeout: 5,
            timedOperation: "messages_poll"
        )

        await fulfillment(of: [twoTimingsRecorded], timeout: 2)

        XCTAssertEqual(response.conversationID, "web_conv_retry_timeout")
        XCTAssertEqual(refreshRequests.value, 1)
        XCTAssertEqual(messagesRequests.value, 2)
        XCTAssertEqual(
            recordedTimeoutsLock.withLock { recordedTimeouts },
            [5, 5],
            "both the initial request and the 401 retry must keep the 5s timeout"
        )
        XCTAssertEqual(recordedTimings.values.map(\.operation), ["messages_poll", "messages_poll"])
    }

    func testEventStream401And403CaptureRejectedAccessToken() async throws {
        ChatMockBackendURLProtocol.respond { _ in
            .json(#"{"detail":"expired"}"#, statusCode: 401)
        }

        do {
            _ = try await makeClient().connectEvents(conversationID: "web_conv_401")
            XCTFail("Expected connectEvents 401 to throw")
        } catch let error as ChatAPIError {
            XCTAssertEqual(error.httpStatusCode, 401)
            XCTAssertEqual(error.rejectedAccessToken, apiToken)
            XCTAssertEqual(error.errorDescription, "expired")
        }

        ChatMockBackendURLProtocol.respond { _ in
            .json(#"{"detail":"forbidden"}"#, statusCode: 403)
        }

        do {
            _ = try await makeClient().connectActivityStream()
            XCTFail("Expected connectActivityStream 403 to throw")
        } catch let error as ChatAPIError {
            XCTAssertEqual(error.httpStatusCode, 403)
            XCTAssertEqual(error.rejectedAccessToken, apiToken)
            XCTAssertEqual(error.errorDescription, "forbidden")
        }
    }

    func testEventStreamDecodesLargeSingleLineToolResultAndMultiByteUTF8() async throws {
        let largeResult = String(repeating: "x", count: 36_000) + "🎉世界"
        ChatMockBackendURLProtocol.respond { _ in
            .text(
                """
                event: tool_result
                data: {"turn_id":"turn-big","tool_call_id":"call-big","result":"\(largeResult)","seq":1}

                event: turn_ended
                data: {"turn_id":"turn-big","status":"complete","seq":2}

                """
            )
        }

        let stream = try await makeClient().subscribeToTurn(conversationID: "web_conv_big", fromSeq: 0)
        var events: [ChatStreamEvent] = []
        for try await event in stream {
            events.append(event)
        }

        XCTAssertEqual(events.map(\.type), [.toolResult, .turnEnded])
        XCTAssertEqual(events.first?.toolResult, largeResult)
    }

    func testChatDecoderParsesWholeSecondFractionalAndOffsetISO8601DatesConcurrently() async throws {
        struct TimestampEnvelope: Decodable, Sendable {
            let timestamp: Date
        }

        let cases: [(String, TimeInterval)] = [
            ("2026-06-08T12:00:00Z", 1_780_920_000.0),
            ("2026-06-08T12:00:00.25Z", 1_780_920_000.25),
            ("2026-06-08T12:00:00.125000Z", 1_780_920_000.125),
            ("2026-06-08T14:00:00+02:00", 1_780_920_000.0),
            ("2026-06-08T07:00:00.500000-05:00", 1_780_920_000.5),
        ]

        try await withThrowingTaskGroup(of: Void.self) { group in
            for _ in 0..<8 {
                group.addTask {
                    for (raw, expectedEpoch) in cases {
                        let data = Data(#"{"timestamp":"\#(raw)"}"#.utf8)
                        let decoded = try JSONDecoder.chatDecoder.decode(TimestampEnvelope.self, from: data)
                        XCTAssertEqual(
                            decoded.timestamp.timeIntervalSince1970,
                            expectedEpoch,
                            accuracy: 0.0005,
                            "failed to parse ISO-8601 timestamp: \(raw)"
                        )
                    }
                }
            }
            try await group.waitForAll()
        }
    }

    private func makeClient() -> ChatAPIClient {
        ChatAPIClient(authManager: makeAuthManager())
    }

    private func makeAuthManager() -> AuthManager {
        let authManager = AuthManager()
        authManager.serverURL = serverURL
        return authManager
    }

    /// The base setUp seeds an api token + fresh expiry but no refresh token; the
    /// forced-refresh retry path needs one.
    private func seedRefreshToken() {
        KeychainHelper.save(key: "fa_refresh_token", string: "chat-refresh-token")
    }

    private func resetStoredAuth() {
        KeychainHelper.delete(key: "fa_api_token")
        KeychainHelper.delete(key: "fa_refresh_token")
        UserDefaults.standard.removeObject(forKey: "fa_token_expiry")
        UserDefaults.standard.removeObject(forKey: "fa_server_url")
    }

    private static func jsonObject(from request: URLRequest) throws -> Any {
        try JSONSerialization.jsonObject(with: request.bodyData)
    }

    private static func queryItems(from request: URLRequest) -> [String: String] {
        let items = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?.queryItems ?? []
        return Dictionary(uniqueKeysWithValues: items.compactMap { item in
            item.value.map { (item.name, $0) }
        })
    }
}

final class ChatNetworkSessionsTests: XCTestCase {
    func testStreamsHaveRoomForEveryStreamTheAppCanOpen() {
        // Two streams per chat model plus overlapping reconnects. The shared
        // session's per-host limit is the stall this split exists to prevent.
        XCTAssertGreaterThan(
            ChatNetworkSessions.streamConfiguration().httpMaximumConnectionsPerHost,
            URLSessionConfiguration.default.httpMaximumConnectionsPerHost
        )
    }

    func testTelemetryStaysOutOfTheStreamPool() {
        XCTAssertLessThan(
            ChatNetworkSessions.telemetryConfiguration().httpMaximumConnectionsPerHost,
            ChatNetworkSessions.streamConfiguration().httpMaximumConnectionsPerHost
        )
    }
}

final class HangingStreamTests: XCTestCase {
    func testFinishNotifiesEveryActiveObserverWithoutAWorkerWait() {
        let stream = HangingStream()
        let cancelledObserver = expectation(description: "cancelled observer")
        cancelledObserver.isInverted = true
        let firstActiveObserver = expectation(description: "first active observer")
        let secondActiveObserver = expectation(description: "second active observer")

        let cancelledID = stream.observeCompletion { _ in
            cancelledObserver.fulfill()
        }
        _ = stream.observeCompletion { result in
            XCTAssertTrue(result.finished)
            XCTAssertEqual(String(decoding: result.data, as: UTF8.self), "tail")
            firstActiveObserver.fulfill()
        }
        _ = stream.observeCompletion { result in
            XCTAssertTrue(result.finished)
            XCTAssertEqual(String(decoding: result.data, as: UTF8.self), "tail")
            secondActiveObserver.fulfill()
        }

        stream.cancelObservation(cancelledID)
        stream.finish(appending: "tail")

        wait(
            for: [cancelledObserver, firstActiveObserver, secondActiveObserver],
            timeout: 0.1
        )
    }
}

/// Lock-guarded counter for tallying requests off the URLProtocol loading thread.
private final class AtomicCounter: @unchecked Sendable {
    private let lock = NSLock()
    private var count = 0

    @discardableResult
    func increment() -> Int {
        lock.withLock {
            count += 1
            return count
        }
    }

    var value: Int {
        lock.withLock { count }
    }
}

final class ChatMockBackendURLProtocol: URLProtocol {
    typealias Handler = (URLRequest) throws -> ChatMockResponse

    private static let lock = NSLock()
    private static var handler: Handler?
    private static var pendingDelegationsHandler: Handler?

    static func respond(with handler: @escaping Handler) {
        lock.withLock {
            self.handler = handler
        }
    }

    /// The chat view model refreshes a conversation's pending delegations on
    /// every live-stream event, so that route is answered here — with an empty
    /// list unless a test installs its own — rather than in every test's handler.
    static func respondToPendingDelegations(with handler: @escaping Handler) {
        lock.withLock {
            pendingDelegationsHandler = handler
        }
    }

    static func reset() {
        lock.withLock {
            handler = nil
            pendingDelegationsHandler = nil
        }
    }

    override class func canInit(with request: URLRequest) -> Bool {
        request.url?.host == "assistant.example.test"
    }

    override class func canonicalRequest(for request: URLRequest) -> URLRequest {
        request
    }

    private struct HangingStreamObservation {
        let controller: HangingStream
        let id: UUID
    }

    private let stopLock = NSLock()
    private var stopped = false
    private var activeHangingStream: HangingStreamObservation?

    /// Frame an SSE chunk the way a real server does: terminate its last event
    /// with a blank line.
    ///
    /// `SSEParser` dispatches an event only when it sees `\n\n`. A chunk that
    /// ends after its final `data:` line therefore sits in the parser's buffer
    /// and reaches the client only through the end-of-stream `flush()` — which
    /// runs on a *clean* EOF and not when the stream is cancelled or fails. The
    /// follow loop cancels and restarts streams routinely, so an unframed mock
    /// event is delivered or silently dropped depending on scheduling: fast
    /// machines win the race, loaded CI runners lose it.
    ///
    /// Framing every SSE chunk here, at the one place mock bytes reach the URL
    /// loading system, means a mock event is dispatched when it arrives. No test
    /// can depend on the EOF-flush race by writing its fixture a line short.
    private func framedSSE(_ data: Data, for response: ChatMockResponse) -> Data {
        guard response.headers["Content-Type"] == "text/event-stream",
              var body = String(data: data, encoding: .utf8),
              !body.isEmpty
        else {
            return data
        }
        while body.hasSuffix("\n") {
            body.removeLast()
        }
        guard !body.isEmpty else {
            return Data()
        }
        return Data((body + "\n\n").utf8)
    }

    override func startLoading() {
        if request.url?.path.hasSuffix("/pending-delegations") == true {
            let installed = Self.lock.withLock { Self.pendingDelegationsHandler }
            let handler: Handler = installed ?? { _ in
                .json(#"{"conversation_id":"","delegations":[]}"#)
            }
            do {
                let response = try handler(request)
                client?.urlProtocol(self, didReceive: response.urlResponse(for: request), cacheStoragePolicy: .notAllowed)
                client?.urlProtocol(self, didLoad: response.data)
                client?.urlProtocolDidFinishLoading(self)
            } catch {
                client?.urlProtocol(self, didFailWithError: error)
            }
            return
        }
        guard let handler = Self.lock.withLock({ Self.handler }) else {
            client?.urlProtocol(self, didFailWithError: URLError(.badServerResponse))
            return
        }

        do {
            let response = try handler(request)
            guard let deferred = response.deferred else {
                send(response)
                return
            }
            // CFNetwork starts every custom protocol on one thread, so a response
            // held there would hold up every other request in flight.
            DispatchQueue.global().async { [self] in
                let held = Result { try deferred() }
                guard !stopLock.withLock({ stopped }) else { return }
                switch held {
                case let .success(response):
                    send(response)
                case let .failure(error):
                    client?.urlProtocol(self, didFailWithError: error)
                }
            }
        } catch {
            client?.urlProtocol(self, didFailWithError: error)
        }
    }

    private func send(_ response: ChatMockResponse) {
        client?.urlProtocol(self, didReceive: response.urlResponse(for: request), cacheStoragePolicy: .notAllowed)
        if let controller = response.hangingStream {
            // Hold the request open after the initial chunk so a turn can be
            // observed mid-flight. Completion is callback-driven so held SSE
            // requests do not occupy worker threads while they are idle.
            let initial = framedSSE(response.data, for: response)
            if !initial.isEmpty {
                client?.urlProtocol(self, didLoad: initial)
            }
            let observationID = controller.observeCompletion { [weak self] result in
                guard let self else { return }
                if self.stopLock.withLock({ self.stopped }) {
                    return
                }
                if result.finished {
                    let tail = self.framedSSE(result.data, for: response)
                    if !tail.isEmpty {
                        self.client?.urlProtocol(self, didLoad: tail)
                    }
                    self.client?.urlProtocolDidFinishLoading(self)
                } else {
                    self.client?.urlProtocol(self, didFailWithError: URLError(.networkConnectionLost))
                }
            }
            let wasAlreadyStopped = stopLock.withLock {
                if stopped {
                    return true
                }
                activeHangingStream = HangingStreamObservation(
                    controller: controller,
                    id: observationID
                )
                return false
            }
            if wasAlreadyStopped {
                controller.cancelObservation(observationID)
            }
            return
        }
        client?.urlProtocol(self, didLoad: framedSSE(response.data, for: response))
        if response.dropsConnectionAfterData {
            // Simulate a connection that streamed some bytes and then dropped
            // mid-turn (backgrounding, network change, proxy idle timeout).
            // URLSession.bytes yields the delivered bytes, then throws.
            client?.urlProtocol(self, didFailWithError: URLError(.networkConnectionLost))
        } else {
            client?.urlProtocolDidFinishLoading(self)
        }
    }

    override func stopLoading() {
        let observation = stopLock.withLock {
            stopped = true
            let observation = activeHangingStream
            activeHangingStream = nil
            return observation
        }
        if let observation {
            observation.controller.cancelObservation(observation.id)
        }
    }
}

/// Test handle for a stream the mock holds open until the test finishes it (or
/// the request is cancelled), so a turn can be driven and observed mid-flight.
final class HangingStream: @unchecked Sendable {
    typealias CompletionResult = (finished: Bool, data: Data)

    private let lock = NSLock()
    private var result: CompletionResult?
    private var observers: [UUID: (CompletionResult) -> Void] = [:]

    /// Finish the held stream, optionally appending a final SSE chunk.
    func finish(appending text: String = "") {
        resolve((finished: true, data: Data(text.utf8)))
    }

    fileprivate func observeCompletion(
        _ completion: @escaping (CompletionResult) -> Void
    ) -> UUID {
        let id = UUID()
        let completedResult = lock.withLock { () -> CompletionResult? in
            if let result {
                return result
            }
            observers[id] = completion
            return nil
        }
        if let completedResult {
            completion(completedResult)
        }
        return id
    }

    fileprivate func cancelObservation(_ id: UUID) {
        _ = lock.withLock {
            observers.removeValue(forKey: id)
        }
    }

    private func resolve(_ completedResult: CompletionResult) {
        let completions = lock.withLock { () -> [(CompletionResult) -> Void] in
            guard result == nil else {
                return []
            }
            result = completedResult
            let completions = Array(observers.values)
            observers.removeAll()
            return completions
        }
        for completion in completions {
            completion(completedResult)
        }
    }
}

struct ChatMockResponse {
    let statusCode: Int
    let data: Data
    let headers: [String: String]
    /// When true, the loader delivers `data` and then fails the request with a
    /// network error instead of finishing cleanly — modelling a stream that
    /// dropped mid-turn rather than one that closed normally.
    var dropsConnectionAfterData = false
    /// When set, the loader delivers `data` and then holds the request open until
    /// the controller is finished (or the request is cancelled) — letting a test
    /// observe and drive a turn while it is still in flight.
    var hangingStream: HangingStream?
    /// When set, the loader answers with what this returns instead, calling it
    /// on another thread, so a test can hold the response back (say, until it
    /// signals a semaphore) while the loader answers other requests.
    var deferred: (() throws -> ChatMockResponse)?

    static func json(
        _ json: String,
        statusCode: Int = 200,
        headers extraHeaders: [String: String] = [:]
    ) -> ChatMockResponse {
        var headers = ["Content-Type": "application/json"]
        headers.merge(extraHeaders) { _, new in new }
        return ChatMockResponse(statusCode: statusCode, data: Data(json.utf8), headers: headers)
    }

    static func text(_ text: String, statusCode: Int = 200) -> ChatMockResponse {
        ChatMockResponse(statusCode: statusCode, data: Data(text.utf8), headers: ["Content-Type": "text/event-stream"])
    }

    /// An SSE response that delivers `text` and then drops the connection
    /// without a `turn_ended` frame, modelling a mid-turn disconnect.
    static func droppedStream(_ text: String) -> ChatMockResponse {
        ChatMockResponse(
            statusCode: 200,
            data: Data(text.utf8),
            headers: ["Content-Type": "text/event-stream"],
            dropsConnectionAfterData: true
        )
    }

    /// An SSE response that delivers `initial` and then stays open until
    /// `controller` is finished or the request is cancelled, so a turn can be
    /// held in flight while the test drives other interactions.
    static func hangingStream(
        _ initial: String,
        statusCode: Int = 200,
        controller: HangingStream
    ) -> ChatMockResponse {
        ChatMockResponse(
            statusCode: statusCode,
            data: Data(initial.utf8),
            headers: ["Content-Type": "text/event-stream"],
            hangingStream: controller
        )
    }

    /// The response `make` returns, sent once it returns. `make` runs off the
    /// thread the loader answers requests on, so it can wait for the test
    /// without holding up other requests.
    static func deferred(_ make: @escaping () throws -> ChatMockResponse) -> ChatMockResponse {
        ChatMockResponse(statusCode: 200, data: Data(), headers: [:], deferred: make)
    }

    func urlResponse(for request: URLRequest) -> HTTPURLResponse {
        HTTPURLResponse(
            url: request.url!,
            statusCode: statusCode,
            httpVersion: "HTTP/1.1",
            headerFields: headers
        )!
    }
}

extension URLRequest {
    var bodyData: Data {
        if let httpBody {
            return httpBody
        }
        guard let stream = httpBodyStream else {
            return Data()
        }
        var data = Data()
        stream.open()
        defer { stream.close() }

        let bufferSize = 1024
        let buffer = UnsafeMutablePointer<UInt8>.allocate(capacity: bufferSize)
        defer { buffer.deallocate() }

        while stream.hasBytesAvailable {
            let bytesRead = stream.read(buffer, maxLength: bufferSize)
            if bytesRead <= 0 {
                break
            }
            data.append(buffer, count: bytesRead)
        }
        return data
    }
}
