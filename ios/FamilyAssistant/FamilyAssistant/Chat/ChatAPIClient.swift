import Foundation
import UniformTypeIdentifiers

/// The URLSessions the app's network traffic is split across.
///
/// On HTTP/1.1, which the production gateway serves, every open event stream
/// holds a connection for as long as it lives, and URLSession allows only a few
/// per host per session. With streams and ordinary requests in one session, a
/// few open screens fill the pool and every request queues behind them
/// indefinitely: sends, polls and telemetry alike. Each class of traffic
/// therefore gets its own pool. See docs/design/mobile-state-sync.md.
enum ChatNetworkSessions {
    /// Enough for every stream the app can hold open, with room for reconnects
    /// that overlap the connection they replace.
    static let maximumStreamConnections = 16
    /// Telemetry runs behind everything else and never needs to be parallel.
    static let maximumTelemetryConnections = 2

    static func streamConfiguration() -> URLSessionConfiguration {
        let configuration = URLSessionConfiguration.default
        configuration.httpMaximumConnectionsPerHost = maximumStreamConnections
        return configuration
    }

    static func telemetryConfiguration() -> URLSessionConfiguration {
        let configuration = URLSessionConfiguration.default
        configuration.httpMaximumConnectionsPerHost = maximumTelemetryConnections
        return configuration
    }

    static let streams = session(streamConfiguration())
    static let telemetry = session(telemetryConfiguration())

    /// Tests intercept traffic with `URLProtocol.registerClass`, which reaches
    /// only the shared session.
    private static func session(_ configuration: URLSessionConfiguration) -> URLSession {
        let isUnderTest = ProcessInfo.processInfo.environment["XCTestConfigurationFilePath"] != nil
            || ProcessInfo.processInfo.arguments.contains("--ui-testing")
        return isUnderTest ? .shared : URLSession(configuration: configuration)
    }
}

/// How one request spent its time, from `URLSessionTaskMetrics`. `queuedSeconds`
/// is the wait before URLSession gave the request a connection, which is the
/// direct measure of a full connection pool.
struct ChatRequestTiming: Equatable {
    let operation: String
    let queuedSeconds: Double
    let totalSeconds: Double
    let networkProtocol: String
    let reusedConnection: Bool
}

private final class ChatRequestTimingRecorder: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    private let operation: String
    private let report: @Sendable (ChatRequestTiming) -> Void

    init(operation: String, report: @escaping @Sendable (ChatRequestTiming) -> Void) {
        self.operation = operation
        self.report = report
    }

    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        didFinishCollecting metrics: URLSessionTaskMetrics
    ) {
        guard let transaction = metrics.transactionMetrics.last else {
            return
        }
        let start = metrics.taskInterval.start
        let assigned = transaction.connectStartDate ?? transaction.requestStartDate ?? metrics.taskInterval.end
        report(ChatRequestTiming(
            operation: operation,
            queuedSeconds: max(0, assigned.timeIntervalSince(start)),
            totalSeconds: metrics.taskInterval.duration,
            networkProtocol: transaction.networkProtocolName ?? "unknown",
            reusedConnection: transaction.isReusedConnection
        ))
    }
}

@MainActor
struct ChatAPIClient {
    let authManager: AuthManager
    var urlSession: URLSession = .shared
    /// Long-lived event streams only: see ``ChatNetworkSessions``.
    var streamSession: URLSession = ChatNetworkSessions.streams
    /// Receives the timing of the requests a send depends on.
    var requestTimingObserver: (@Sendable (ChatRequestTiming) -> Void)?
    private static let conversationPageSize = 100
    /// Bounded recent message page size for initial/fallback conversation loads
    /// (matches the web client and subconversation peek limit; older pages are
    /// loaded on demand via `before_id`).
    static let initialMessagePageSize = 50
    /// Smaller than a list page: search shows its first page while the rest
    /// waits for scrolling, so the first page is what the person waits for.
    static let conversationSearchPageSize = 50
    /// Chunk size for batching SSE bytes before feeding ``SSEParser`` when a
    /// line has no newline yet (e.g. a large single-line JSON tool result).
    /// Newlines still flush immediately so tokens and heartbeats incur no delay.
    private nonisolated static let streamReadChunkSize = 4096
    private static let iso8601Formatter: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter
    }()

    func listConversations() async throws -> [ChatConversationSummary] {
        try await listAllConversationPages(query: nil)
    }

    /// Every conversation that is neither a Home nor a thread, most recent first:
    /// what the thread switcher lists under "Earlier".
    func listOrdinaryConversations() async throws -> [ChatConversationSummary] {
        try await listAllConversationPages(query: nil, ordinaryOnly: true)
    }

    /// The caller's Home, designated by the server the first time it is asked
    /// for. A server that predates threads has no such route, which is the same
    /// as threads being off.
    func getHome() async throws -> ChatHomeResponse {
        let (data, response) = try await authorizedGETWithAuthRetry(url: apiURL("/api/v1/chat/home"))
        if let http = response as? HTTPURLResponse, http.statusCode == 404 {
            return ChatHomeResponse(enabled: false, conversationID: nil)
        }
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatHomeResponse.self, from: data)
    }

    /// The threads of the caller's Home, newest first.
    func listHomeThreads() async throws -> ChatHomeThreadsResponse {
        let (data, response) = try await authorizedGETWithAuthRetry(url: apiURL("/api/v1/chat/home/threads"))
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatHomeThreadsResponse.self, from: data)
    }

    /// Close one of the caller's threads as done. Nothing is echoed into Home.
    func markThreadDone(conversationID: String) async throws -> ChatThreadSummary {
        let encodedID = Self.encodedPathComponent(conversationID)
        let request = try await authManager.authorizedRequest(
            url: apiURL("/api/v1/chat/home/threads/\(encodedID)/done"),
            method: "POST"
        )
        let (data, response) = try await urlSession.dataExpectingJSON(for: request, authWallError: ChatAPIError.authWall)
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatThreadSummary.self, from: data)
    }

    /// Start a thread of the caller's Home: "New thread", send-as-thread, or
    /// "Continue in a thread" when `start` names an anchor. With an opening
    /// message its first turn runs at once; the thread's stream shows it.
    /// Idempotent on `start.turnID`, so a retry returns the thread already
    /// started. A refusal (409 for the context gate, 422 for a missing opening
    /// message, 400 for a bad profile or tier) carries the server's reason.
    func startHomeThread(_ start: HomeThreadStart) async throws -> ChatStartThreadResult {
        var request = try await authManager.authorizedRequest(
            url: apiURL("/api/v1/chat/home/threads"),
            method: "POST"
        )
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder.chatEncoder.encode(ChatStartThreadRequest(start: start))
        let (data, response) = try await urlSession.dataExpectingJSON(for: request, authWallError: ChatAPIError.authWall)
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatStartThreadResult.self, from: data)
    }

    /// Move the whole Home turn `messageID` belongs to into one of the caller's
    /// threads. Home keeps a marker in its place.
    func moveTurnToThread(conversationID: String, messageID: Int) async throws -> ChatMoveTurnResult {
        let encodedID = Self.encodedPathComponent(conversationID)
        var request = try await authManager.authorizedRequest(
            url: apiURL("/api/v1/chat/home/threads/\(encodedID)/moved-turns"),
            method: "POST"
        )
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder.chatEncoder.encode(ChatMoveTurnRequest(messageID: messageID))
        let (data, response) = try await urlSession.dataExpectingJSON(for: request, authWallError: ChatAPIError.authWall)
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatMoveTurnResult.self, from: data)
    }

    /// Record the caller's thumbs up or down on a turn of the conversation, or
    /// withdraw it with a nil `rating`. A turn with no assistant reply in the
    /// conversation is a 404. Both are idempotent, so a retry is harmless.
    func setTurnFeedback(
        conversationID: String,
        turnID: String,
        rating: ChatTurnRating?,
        comment: String? = nil
    ) async throws {
        let encodedID = Self.encodedPathComponent(conversationID)
        let encodedTurnID = Self.encodedPathComponent(turnID)
        var request = try await authManager.authorizedRequest(
            url: apiURL("/api/v1/chat/conversations/\(encodedID)/turns/\(encodedTurnID)/feedback"),
            method: rating == nil ? "DELETE" : "PUT"
        )
        if let rating {
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try JSONEncoder.chatEncoder.encode(
                ChatTurnFeedbackRequest(rating: rating, comment: comment)
            )
        }
        let (data, response) = try await urlSession.dataExpectingJSON(for: request, authWallError: ChatAPIError.authWall)
        try validate(response: response, data: data)
    }

    /// Move the caller's read marker in Home or a thread forward to
    /// `throughMessageID`, or with nil to the newest message. The server never
    /// moves it back.
    func markConversationRead(conversationID: String, throughMessageID: Int?) async throws -> ChatMarkReadResponse {
        let encodedID = Self.encodedPathComponent(conversationID)
        var request = try await authManager.authorizedRequest(
            url: apiURL("/api/v1/chat/conversations/\(encodedID)/read"),
            method: "POST"
        )
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder.chatEncoder.encode(ChatMarkReadRequest(throughMessageID: throughMessageID))
        let (data, response) = try await urlSession.dataExpectingJSON(for: request, authWallError: ChatAPIError.authWall)
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatMarkReadResponse.self, from: data)
    }

    private func listAllConversationPages(
        query: String?,
        ordinaryOnly: Bool = false
    ) async throws -> [ChatConversationSummary] {
        let firstPage = try await listConversationPage(
            limit: Self.conversationPageSize,
            offset: 0,
            query: query,
            ordinaryOnly: ordinaryOnly
        )
        let firstConversations = firstPage.conversations
        guard let total = firstPage.count,
              !firstConversations.isEmpty,
              firstConversations.count < total
        else {
            return firstConversations
        }

        let step = firstConversations.count
        let remainingOffsets = Array(stride(from: step, to: total, by: step))
        var pagesByOffset: [Int: [ChatConversationSummary]] = [:]
        // Cap concurrent page fetches so pagination does not saturate the
        // HTTP/1.1 connection pool shared with message loads and sends.
        let maxConcurrentPages = 3
        try await withThrowingTaskGroup(of: (Int, [ChatConversationSummary]).self) { group in
            var nextIndex = 0
            let initialBatch = min(maxConcurrentPages, remainingOffsets.count)
            for _ in 0..<initialBatch {
                let offset = remainingOffsets[nextIndex]
                nextIndex += 1
                group.addTask {
                    let page = try await listConversationPage(
                        limit: Self.conversationPageSize,
                        offset: offset,
                        query: query,
                        ordinaryOnly: ordinaryOnly
                    )
                    return (offset, page.conversations)
                }
            }
            while let (offset, rows) = try await group.next() {
                pagesByOffset[offset] = rows
                if nextIndex < remainingOffsets.count {
                    let nextOffset = remainingOffsets[nextIndex]
                    nextIndex += 1
                    group.addTask {
                        let page = try await listConversationPage(
                            limit: Self.conversationPageSize,
                            offset: nextOffset,
                            query: query,
                            ordinaryOnly: ordinaryOnly
                        )
                        return (nextOffset, page.conversations)
                    }
                }
            }
        }

        var conversations = firstConversations
        var seenIDs = Set(firstConversations.map(\.conversationID))
        for offset in remainingOffsets {
            for row in pagesByOffset[offset] ?? [] where seenIDs.insert(row.conversationID).inserted {
                conversations.append(row)
            }
        }
        return conversations
    }

    /// Fetch only the most recent page of conversation summaries.
    ///
    /// Used for incremental refreshes after a turn or live event: the list is
    /// ordered most-recent-first, so the conversation that just changed is on
    /// the first page. Paging the entire history on every event is wasteful.
    func listRecentConversations() async throws -> [ChatConversationSummary] {
        try await listConversationPage(limit: Self.conversationPageSize, offset: 0).conversations
    }

    /// Fetch only the most recent page of ordinary conversations (for the
    /// thread switcher's "Earlier" section on incremental activity refreshes).
    func listRecentOrdinaryConversations() async throws -> [ChatConversationSummary] {
        try await listConversationPage(limit: Self.conversationPageSize, offset: 0, ordinaryOnly: true).conversations
    }

    /// One page of the caller's conversations matching `query` anywhere in
    /// what was said, most recent first. The server is asked not to count
    /// every match, which costs more than the page for a common word; a full
    /// page means another may follow.
    func searchConversations(query: String, offset: Int = 0) async throws -> ChatConversationSearchPage {
        let pageSize = Self.conversationSearchPageSize
        let response = try await listConversationPage(
            limit: pageSize,
            offset: offset,
            query: query,
            includeCount: false
        )
        return ChatConversationSearchPage(
            conversations: response.conversations,
            hasMore: response.conversations.count >= pageSize
        )
    }

    private func listConversationPage(
        limit: Int,
        offset: Int,
        query: String? = nil,
        ordinaryOnly: Bool = false,
        includeCount: Bool = true
    ) async throws -> ChatConversationListResponse {
        let (data, response) = try await authorizedGETWithAuthRetry(
            url: conversationListURL(
                limit: limit,
                offset: offset,
                query: query,
                ordinaryOnly: ordinaryOnly,
                includeCount: includeCount
            )
        )
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatConversationListResponse.self, from: data)
    }

    /// Load a conversation's most recent persisted history page (oldest → newest)
    /// together with the server-reported `active_turns`, so the caller can
    /// tail-attach to a turn already running server-side (e.g. started on
    /// another device). Older pages are fetched on demand with `beforeID`.
    ///
    /// `includeConversationProfile` also asks which kind of conversation this is
    /// and which profile its history is under (for a thread, its own).
    func getMessages(
        conversationID: String,
        includeConversationProfile: Bool = false,
        limit: Int = initialMessagePageSize
    ) async throws -> ChatConversationMessagesResponse {
        try await getMessagesPage(
            conversationID: conversationID,
            beforeID: nil,
            after: nil,
            limit: limit,
            includeConversationProfile: includeConversationProfile
        )
    }

    /// Load the authenticated, read-only transcript addressed by a share token.
    /// This deliberately uses the share-scoped endpoint so the recipient never
    /// gains owner access to the conversation or its attachments.
    func getSharedConversationMessages(token: String) async throws -> ChatConversationMessagesResponse {
        let encodedToken = Self.encodedPathComponent(token)
        let url = try apiURL("/api/v1/shared-conversations/\(encodedToken)/messages")
        let (data, response) = try await authorizedGETWithAuthRetry(url: url)
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatConversationMessagesResponse.self, from: data)
    }

    func getShareStatus(target: ConversationShareTarget) async throws -> Bool {
        let url = try apiURL(target.path(encoding: Self.encodedPathComponent))
        let (data, response) = try await authorizedGETWithAuthRetry(url: url)
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatConversationShareStatusResponse.self, from: data).active
    }

    func listPendingDelegations(conversationID: String) async throws -> [ChatPendingDelegation] {
        let encodedID = Self.encodedPathComponent(conversationID)
        let url = try apiURL("/api/v1/chat/conversations/\(encodedID)/pending-delegations")
        let (data, response) = try await authorizedGETWithAuthRetry(url: url)
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatPendingDelegationsResponse.self, from: data).delegations
    }

    func getSubconversationMessages(
        conversationID: String,
        subconversationID: String,
        beforeID: Int? = nil,
        limit: Int = 50
    ) async throws -> ChatSubconversationMessagesResponse {
        let encodedConv = Self.encodedPathComponent(conversationID)
        let encodedSub = Self.encodedPathComponent(subconversationID)
        var components = URLComponents(
            url: try apiURL("/api/v1/chat/conversations/\(encodedConv)/subconversations/\(encodedSub)/messages"),
            resolvingAgainstBaseURL: false
        )
        var queryItems = [URLQueryItem(name: "limit", value: String(limit))]
        if let beforeID {
            queryItems.append(URLQueryItem(name: "before_id", value: String(beforeID)))
        }
        components?.queryItems = queryItems
        guard let url = components?.url else {
            throw ChatAPIError.invalidServerURL
        }
        let (data, response) = try await authorizedGETWithAuthRetry(url: url)
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatSubconversationMessagesResponse.self, from: data)
    }

    /// Connect to a read-only live SSE stream for peeking into a running
    /// delegated subconversation. Runs on `streamSession` (`ChatNetworkSessions.streams`)
    /// so it cannot contend with sends on `URLSession.shared`.
    func streamSubconversation(
        conversationID: String,
        subconversationID: String,
        fromSeq: Int = 0,
        follow: Bool = true
    ) async throws -> AsyncThrowingStream<ChatStreamEvent, Error> {
        let encodedConv = Self.encodedPathComponent(conversationID)
        let encodedSub = Self.encodedPathComponent(subconversationID)
        return try await openEventStream(
            path: "/api/v1/chat/conversations/\(encodedConv)/subconversations/\(encodedSub)/stream",
            fromSeq: fromSeq,
            follow: follow
        )
    }

    /// Rotate the target's active share and return its absolute URL.
    func createShare(target: ConversationShareTarget) async throws -> URL {
        let capturedAuthEpoch = authManager.authEpoch
        let request = try await authManager.authorizedRequest(
            url: apiURL(target.path(encoding: Self.encodedPathComponent)),
            method: "POST"
        )
        let (data, response) = try await urlSession.dataExpectingJSON(for: request, authWallError: ChatAPIError.authWall)
        try await validateNonIdempotentResponse(
            response: response,
            data: data,
            capturedAuthEpoch: capturedAuthEpoch,
            rejectedAccessToken: Self.bearerAccessToken(from: request)
        )
        let share = try JSONDecoder.chatDecoder.decode(ChatConversationShareResponse.self, from: data)
        return try apiURL(share.shareURL)
    }

    func revokeShare(target: ConversationShareTarget) async throws {
        let capturedAuthEpoch = authManager.authEpoch
        let request = try await authManager.authorizedRequest(
            url: apiURL(target.path(encoding: Self.encodedPathComponent)),
            method: "DELETE"
        )
        let (data, response) = try await urlSession.dataExpectingJSON(for: request, authWallError: ChatAPIError.authWall)
        try await validateNonIdempotentResponse(
            response: response,
            data: data,
            capturedAuthEpoch: capturedAuthEpoch,
            rejectedAccessToken: Self.bearerAccessToken(from: request)
        )
    }

    /// Load a bounded page of messages, optionally older than `beforeID` or newer
    /// than `afterID` / `after` (ISO-8601 timestamp).
    ///
    /// Incremental loads after a turn or live event pass both `afterID` (preferred
    /// by newer servers) and `after` (legacy fallback for older servers), so only
    /// the delta crosses the wire instead of the entire history. The server's
    /// paginated path honors `after_id`/`after`/`before_id` only with a non-zero
    /// limit (`after_id` with `limit=0` is rejected with 400), so a page size is
    /// required; the caller pages on `hasMoreAfter` / `hasMoreBefore`.
    func getMessagesPage(
        conversationID: String,
        beforeID: Int? = nil,
        afterID: Int? = nil,
        after: Date? = nil,
        limit: Int,
        includeConversationProfile: Bool = false,
        timeout: TimeInterval? = nil,
        timedOperation: String? = nil
    ) async throws -> ChatConversationMessagesResponse {
        let encodedID = Self.encodedPathComponent(conversationID)
        var components = URLComponents(
            url: try apiURL("/api/v1/chat/conversations/\(encodedID)/messages"),
            resolvingAgainstBaseURL: false
        )
        var queryItems = [URLQueryItem(name: "limit", value: String(limit))]
        if let beforeID {
            queryItems.append(URLQueryItem(name: "before_id", value: String(beforeID)))
        }
        if let afterID {
            queryItems.append(URLQueryItem(name: "after_id", value: String(afterID)))
        }
        if let after {
            queryItems.append(URLQueryItem(name: "after", value: Self.iso8601Formatter.string(from: after)))
        }
        if includeConversationProfile {
            queryItems.append(URLQueryItem(name: "include_conversation_profile", value: "true"))
        }
        components?.queryItems = queryItems
        guard let url = components?.url else {
            throw ChatAPIError.invalidServerURL
        }
        let (data, response) = try await authorizedGETWithAuthRetry(
            url: url,
            timeout: timeout,
            timedOperation: timedOperation
        )
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatConversationMessagesResponse.self, from: data)
    }

    /// Result of paging forward through delta messages.
    struct MessagesDeltaPage {
        let messages: [ChatBackendMessage]
        let activeTurns: [ChatActiveTurnInfo]
        /// `true` when pagination reached `has_more_after == false`; `false` when
        /// pagination exited early due to a stalled/repeated anchor or a page
        /// containing zero unseen message IDs while `has_more_after` remained `true`.
        let reachedEnd: Bool
    }

    /// Page forward through all persisted messages newer than `afterID` / `after`.
    /// Sends both `after_id` and `after` when both are provided so newer servers
    /// use exact ID pagination while older servers fall back to timestamp ordering.
    /// Guards against repeated anchors and zero-new-ID pages so non-advancing
    /// responses can never loop infinitely, and reports `reachedEnd == false`
    /// whenever pagination breaks out early while `has_more_after` is still true.
    func fetchMessages(
        conversationID id: String,
        afterID: Int? = nil,
        after: Date? = nil,
        pageSize: Int = 100
    ) async throws -> MessagesDeltaPage {
        struct Anchor: Hashable {
            let afterID: Int?
            let after: Date?
        }

        var collected: [ChatBackendMessage] = []
        var seenIDs: Set<String> = []
        var cursorAfterID = afterID
        var cursorAfterDate = after
        var visitedAnchors: Set<Anchor> = []

        while true {
            let currentAnchor = Anchor(afterID: cursorAfterID, after: cursorAfterDate)
            visitedAnchors.insert(currentAnchor)
            let page = try await getMessagesPage(
                conversationID: id,
                beforeID: nil,
                afterID: cursorAfterID,
                after: cursorAfterDate,
                limit: pageSize
            )
            var addedNewMessage = false
            for message in page.messages where seenIDs.insert(message.internalID).inserted {
                collected.append(message)
                addedNewMessage = true
            }
            if !page.hasMoreAfter {
                return MessagesDeltaPage(
                    messages: collected,
                    activeTurns: page.activeTurns,
                    reachedEnd: true
                )
            }
            guard let last = page.messages.last, addedNewMessage else {
                return MessagesDeltaPage(
                    messages: collected,
                    activeTurns: page.activeTurns,
                    reachedEnd: false
                )
            }
            let nextAfterID: Int?
            if let currentAfterID = cursorAfterID {
                if let maxID = page.messages.compactMap({ Int($0.internalID) }).max() {
                    nextAfterID = max(currentAfterID, maxID)
                } else {
                    nextAfterID = currentAfterID
                }
            } else {
                nextAfterID = nil
            }
            let nextAfterDate = cursorAfterDate != nil ? last.timestamp : nil
            let nextAnchor = Anchor(afterID: nextAfterID, after: nextAfterDate)
            guard !visitedAnchors.contains(nextAnchor) else {
                return MessagesDeltaPage(
                    messages: collected,
                    activeTurns: page.activeTurns,
                    reachedEnd: false
                )
            }
            cursorAfterID = nextAfterID
            cursorAfterDate = nextAfterDate
        }
    }

    func listProfiles() async throws -> ChatProfilesResponse {
        var components = URLComponents(url: try apiURL("/api/v1/profiles"), resolvingAgainstBaseURL: false)
        components?.queryItems = [URLQueryItem(name: "include_tools", value: "false")]
        guard let url = components?.url else {
            throw ChatAPIError.invalidServerURL
        }
        let (data, response) = try await authorizedGETWithAuthRetry(url: url)
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatProfilesResponse.self, from: data)
    }

    // CarPlay can log the localized failure. Never propagate a provider
    // response body from the status or interaction-creation endpoints.
    private func validateVoiceResponse(_ response: URLResponse, data: Data) throws {
        do {
            try validate(response: response, data: data)
        } catch let ChatAPIError.server(status, _, retryAfter) {
            throw ChatAPIError.server(statusCode: status, detail: nil, retryAfter: retryAfter)
        }
    }

    func fetchVoiceConfig() async throws -> VoiceLiveConfig? {
        struct Status: Decodable { let config: VoiceLiveConfig? }
        let (data, response) = try await authorizedGETWithAuthRetry(url: apiURL("/api/gemini/status"))
        if (response as? HTTPURLResponse)?.statusCode == 404 { return nil }
        try validateVoiceResponse(response, data: data)
        return try JSONDecoder.chatDecoder.decode(Status.self, from: data).config
    }

    func fetchLiveInteraction(
        profileID: String?, model: String? = nil, vadProfile: String = "default"
    ) async throws -> LiveInteractionSession {
        var request = try await authManager.authorizedRequest(
            url: apiURL("/api/gemini/live-interaction"), method: "POST"
        )
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        var body = ["vad_profile": vadProfile]
        body["profile_id"] = profileID
        body["model"] = model
        request.httpBody = try JSONEncoder().encode(body)
        let (data, response) = try await urlSession.dataExpectingJSON(for: request, authWallError: ChatAPIError.authWall)
        try validateVoiceResponse(response, data: data)
        return try JSONDecoder.chatDecoder.decode(LiveInteractionSession.self, from: data)
    }

    /// Mint a single-use Gemini Live ephemeral token for native voice mode.
    ///
    /// POSTs `/api/gemini/ephemeral-token`. The returned token authorizes a direct
    /// WebSocket to Gemini and carries the context-injected system instruction,
    /// confirmation-filtered tools, and live session config.
    func fetchEphemeralToken(profileID: String?) async throws -> EphemeralToken {
        var request = try await authManager.authorizedRequest(
            url: apiURL("/api/gemini/ephemeral-token"),
            method: "POST"
        )
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(
            EphemeralTokenRequestBody(
                profileID: profileID,
                apiVersion: GeminiLiveClient.apiVersion,
                supportsNonBlockingTools: true
            )
        )
        let (data, response) = try await urlSession.dataExpectingJSON(for: request, authWallError: ChatAPIError.authWall)
        do {
            try validate(response: response, data: data)
        } catch let ChatAPIError.server(statusCode, detail, _) where detail == nil {
            throw ChatAPIError.validation("Voice session request failed with status \(statusCode).")
        }
        return try JSONDecoder.chatDecoder.decode(EphemeralToken.self, from: data)
    }

    /// Persist a completed voice session as its own conversation.
    ///
    /// POSTs `/api/v1/chat/voice-sessions` with the accumulated transcript turns
    /// and the profile the session ran under, so the stored conversation is filed
    /// under that profile rather than under none (history is read back filtered by
    /// profile). A nil `profileID` records the session against the default profile.
    /// Returns the conversation id the backend stored them under.
    @discardableResult
    func saveVoiceSession(
        turns: [VoiceTranscriptEntry],
        conversationID: String?,
        profileID: String?,
        voiceSessionID: String?,
        outcome: VoiceSessionOutcome
    ) async throws -> String {
        let timestampFormatter = ISO8601DateFormatter()
        timestampFormatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        var request = try await authManager.authorizedRequest(
            url: apiURL("/api/v1/chat/voice-sessions"),
            method: "POST"
        )
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(
            VoiceSessionBody(
                conversationID: conversationID,
                clientSavedAt: timestampFormatter.string(from: Date()),
                turns: turns.map {
                    VoiceSessionTurnBody(
                        role: $0.speaker.rawValue,
                        text: $0.text,
                        timestamp: timestampFormatter.string(from: $0.timestamp),
                        toolCallID: $0.toolCallID,
                        toolName: $0.toolName,
                        toolArguments: $0.toolArguments,
                        interrupted: $0.interrupted ? true : nil
                    )
                },
                profileID: profileID,
                voiceSessionID: voiceSessionID,
                outcome: VoiceSessionOutcomeBody(outcome)
            )
        )
        let (data, response) = try await urlSession.dataExpectingJSON(for: request, authWallError: ChatAPIError.authWall)
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(VoiceSessionResponseBody.self, from: data).conversationID
    }

    /// Execute a tool by name on behalf of a Gemini voice function call.
    ///
    /// POSTs `/api/tools/execute/{name}` with the session's profile and taint state.
    /// The response body is returned for both successful and rejected calls so the
    /// voice runner can retain any taint accumulated before an error.
    func executeTool(
        name: String,
        arguments: JSONValue,
        profileID: String?,
        voiceConversationID: String?,
        voiceSessionID: String?,
        taintMetadata: JSONValue
    ) async throws -> JSONValue {
        var request = try await authManager.authorizedRequest(
            url: apiURL("/api/tools/execute/\(Self.encodedPathComponent(name))"),
            method: "POST"
        )
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let argumentsObject: JSONValue = {
            if case .object = arguments { return arguments }
            return .object([:])
        }()
        request.httpBody = try JSONEncoder().encode(
            ToolExecuteBody(
                arguments: argumentsObject,
                profileID: profileID,
                voiceConversationID: voiceConversationID,
                voiceSessionID: voiceSessionID,
                taintMetadata: taintMetadata
            )
        )
        let (data, response) = try await urlSession.dataExpectingJSON(for: request, authWallError: ChatAPIError.authWall)
        guard let httpResponse = response as? HTTPURLResponse else {
            throw ChatAPIError.invalidResponse
        }
        // JSON error bodies stay the runner's error channel (decoded below),
        // while an edge auth wall is HTML regardless of the status it uses.
        try rejectAuthWall(response: httpResponse, data: data)
        return try JSONDecoder.chatDecoder.decode(JSONValue.self, from: data)
    }

    /// Sends a prompt and waits for the assistant's full reply.
    ///
    /// Unlike the two-step ``startTurn(turnID:prompt:conversationID:profileID:attachments:)``
    /// plus ``subscribeToTurn(conversationID:fromSeq:ackSeq:)`` flow, this uses the
    /// non-streaming `/send_message` endpoint, which suits headless
    /// callers (App Intents / Siri) that present a single completed reply rather
    /// than a live token stream.
    func sendMessage(
        prompt: String,
        conversationID: String,
        profileID: String?
    ) async throws -> ChatSendResult {
        var request = try await authManager.authorizedRequest(
            url: apiURL("/api/v1/chat/send_message"),
            method: "POST"
        )
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder.chatEncoder.encode(
            ChatSendMessageRequest(
                prompt: prompt,
                conversationID: conversationID,
                profileID: profileID,
                interfaceType: ChatConstants.interfaceType
            )
        )

        let (data, response) = try await urlSession.dataExpectingJSON(for: request, authWallError: ChatAPIError.authWall)
        try validate(response: response, data: data)
        let decoded = try JSONDecoder.chatDecoder.decode(ChatSendMessageResponse.self, from: data)
        return ChatSendResult(reply: decoded.reply, conversationID: decoded.conversationID)
    }

    /// Start a chat turn. First step of the two-step resumable-streaming flow.
    ///
    /// `modelTier` carries the user's intelligence selection when they made one.
    /// Nil — the usual case — omits the key entirely, so the backend applies the
    /// profile's own default rather than being told what it already is. A tier
    /// the profile does not permit is a 400 whose detail names the eligible ones.
    ///
    /// POSTs `/api/v1/chat/turns` (idempotent on `turnID`: a retried POST returns
    /// the existing turn instead of starting a second producer, so a
    /// network-timed-out send is safe to retry). The returned ``ChatTurnStart``
    /// carries the seq to subscribe from and whether the turn was already durably
    /// complete — a retried turn found in the DB but no longer replayable from the
    /// hub, for which the caller reloads persisted history instead of subscribing.
    func startTurn(
        turnID: String,
        prompt: String,
        conversationID: String,
        profileID: String?,
        attachments: [ChatAttachment],
        modelTier: String? = nil
    ) async throws -> ChatTurnStart {
        var startRequest = try await authManager.authorizedRequest(
            url: apiURL("/api/v1/chat/turns"),
            method: "POST"
        )
        startRequest.setValue("application/json", forHTTPHeaderField: "Content-Type")
        startRequest.httpBody = try JSONEncoder.chatEncoder.encode(
            ChatStreamRequest(
                turnID: turnID,
                prompt: prompt,
                conversationID: conversationID,
                profileID: profileID,
                interfaceType: ChatConstants.interfaceType,
                attachments: attachments.map(ChatStreamAttachment.init(attachment:)),
                modelTier: modelTier
            )
        )
        let (startData, startResponse) = try await urlSession.dataExpectingJSON(
            for: startRequest,
            authWallError: ChatAPIError.authWall,
            delegate: timingDelegate(operation: "start_turn")
        )
        if (startResponse as? HTTPURLResponse)?.statusCode == 409,
           let conflict = try? JSONDecoder.chatDecoder.decode(ChatTurnConflictResponse.self, from: startData) {
            throw ChatAPIError.turnAlreadyRunning(
                activeTurnID: conflict.detail.activeTurnID,
                steerable: conflict.detail.steerable
            )
        }
        try validate(response: startResponse, data: startData)
        let turn = try JSONDecoder.chatDecoder.decode(ChatTurnResponse.self, from: startData)
        return ChatTurnStart(
            conversationID: turn.conversationID,
            firstSeq: turn.firstSeq,
            alreadyComplete: turn.alreadyComplete,
            incomplete: turn.incomplete
        )
    }

    /// Request server-side cancellation of a running turn.
    ///
    /// POSTs `/api/v1/chat/turns/{turnID}/cancel`. The server ends the turn as
    /// `cancelled` and rejects pending durable confirmations for that turn; the
    /// caller should keep the stream open and let the terminal SSE event settle
    /// the visible bubble.
    func cancelTurn(turnID: String, conversationID: String) async throws -> ChatTurnCancelResult {
        let encodedTurnID = Self.encodedPathComponent(turnID)
        var request = try await authManager.authorizedRequest(
            url: apiURL("/api/v1/chat/turns/\(encodedTurnID)/cancel"),
            method: "POST"
        )
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder.chatEncoder.encode(ChatTurnControlRequest(conversationID: conversationID))
        let (data, response) = try await urlSession.dataExpectingJSON(for: request, authWallError: ChatAPIError.authWall)
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatTurnCancelResult.self, from: data)
    }

    /// Inject a steering message into a running turn.
    ///
    /// POSTs `/api/v1/chat/turns/{turnID}/steer`. A 409 response may carry
    /// `X-Steer-Error-Code: turn_not_steerable` (running turn cannot be steered)
    /// or `turn_not_running` (turn already finished and prompt can be sent as a
    /// normal follow-up). Older servers omit the header and fall through to a
    /// generic HTTP 409 error.
    func steerTurn(
        turnID: String,
        conversationID: String,
        prompt: String,
        inputID: String? = nil
    ) async throws -> ChatTurnSteerResult {
        let encodedTurnID = Self.encodedPathComponent(turnID)
        var request = try await authManager.authorizedRequest(
            url: apiURL("/api/v1/chat/turns/\(encodedTurnID)/steer"),
            method: "POST"
        )
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder.chatEncoder.encode(
            ChatTurnSteerRequest(conversationID: conversationID, prompt: prompt, inputID: inputID)
        )
        let (data, response) = try await urlSession.dataExpectingJSON(for: request, authWallError: ChatAPIError.authWall)
        if let httpResponse = response as? HTTPURLResponse, httpResponse.statusCode == 409 {
            let detail = try? JSONDecoder.chatDecoder.decode(ChatServerError.self, from: data).detail
            switch httpResponse.value(forHTTPHeaderField: "X-Steer-Error-Code")?.lowercased() {
            case "turn_not_steerable":
                throw ChatAPIError.turnNotSteerable(detail: detail)
            case "turn_not_running":
                throw ChatAPIError.turnNotRunning(detail: detail)
            default:
                break
            }
        }
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatTurnSteerResult.self, from: data)
    }

    /// Subscribe to (or resume) a turn's event stream. Second step of the
    /// resumable-streaming flow.
    ///
    /// Uses `follow=false`: the server drains the buffer from `fromSeq` and the
    /// in-flight turn through `turn_ended`, then closes. The send-and-watch flow
    /// calls this once with the turn's `first_seq`; after a `stream_dropped` or a
    /// transient connect failure it resumes by calling again with the highest seq
    /// already applied, so no events are replayed or missed.
    ///
    /// `ackSeq` marks everything through that seq delivered on (re)subscribe so
    /// the server suppresses the disconnect push for events already applied.
    ///
    /// `eventTypes` narrows the stream to those events (lifecycle frames such
    /// as `turn_ended` always come), for a caller that only waits for the end.
    func subscribeToTurn(
        conversationID: String,
        fromSeq: Int,
        ackSeq: Int? = nil,
        eventTypes: [String]? = nil
    ) async throws -> AsyncThrowingStream<ChatStreamEvent, Error> {
        try await streamConversation(
            conversationID: conversationID,
            fromSeq: fromSeq,
            follow: false,
            ackSeq: ackSeq,
            eventTypes: eventTypes
        )
    }

    /// Connect to a conversation's event stream for live updates. With
    /// `follow=true` the connection stays open across turns so replies started
    /// from other devices/tabs surface here too.
    ///
    /// Defaults to `fromSeq = -1` (tail from the current head): a follow-only
    /// listener wants future events, not a replay, and subscribing from 0 would
    /// 410 once the conversation's hub buffer has rotated.
    func connectEvents(
        conversationID: String,
        fromSeq: Int = -1,
        ackSeq: Int? = nil,
        eventTypes: [String]? = nil
    ) async throws -> AsyncThrowingStream<ChatStreamEvent, Error> {
        try await streamConversation(
            conversationID: conversationID,
            fromSeq: fromSeq,
            follow: true,
            ackSeq: ackSeq,
            eventTypes: eventTypes
        )
    }

    /// Connect to the account-global conversation-activity stream for live
    /// conversation-list updates.
    ///
    /// Emits an activity whenever any conversation the caller owns changes (a
    /// turn starts/ends, a delegated/scheduled reply lands), including conversations
    /// other than the one currently open. Heartbeats are emitted separately as
    /// control events so they restore connection health without refreshing the list.
    /// The caller resubscribes on close/error.
    func connectActivityStream() async throws -> AsyncThrowingStream<ChatActivityStreamEvent, Error> {
        let request = try await authManager.authorizedRequest(
            url: apiURL("/api/v1/chat/activity/stream"),
            method: "GET"
        )
        let rejectedAccessToken = Self.bearerAccessToken(from: request)
        // auth-wall-stream-chokepoint: validatedStreamResponse sniffs the prefix.
        let (bytes, response) = try await streamSession.bytes(for: request)
        let (initialBytes, iterator) = try await validatedStreamResponse(
            bytes,
            response: response,
            rejectedAccessToken: rejectedAccessToken
        )

        return AsyncThrowingStream { continuation in
            let task = Task.detached(priority: .userInitiated) {
                do {
                    var iterator = iterator
                    try await Self.streamActivityEvents(
                        initialBytes: initialBytes,
                        iterator: &iterator,
                        continuation: continuation
                    )
                    continuation.finish()
                } catch {
                    continuation.finish(throwing: error)
                }
            }
            continuation.onTermination = { _ in
                task.cancel()
            }
        }
    }

    private nonisolated static func streamActivityEvents(
        initialBytes: Data,
        iterator: inout URLSession.AsyncBytes.AsyncIterator,
        continuation: AsyncThrowingStream<ChatActivityStreamEvent, Error>.Continuation
    ) async throws {
        let parser = SSEParser()
        var awaitingFirstContentByte = true
        for byte in initialBytes {
            try rejectAuthWallMarkupStart(
                byte,
                awaitingFirstContentByte: &awaitingFirstContentByte
            )
        }
        if !initialBytes.isEmpty {
            for event in parser.append(initialBytes) {
                continuation.yield(activityStreamEvent(from: event))
            }
        }
        var pendingChunk = Data()
        pendingChunk.reserveCapacity(streamReadChunkSize)
        while let byte = try await iterator.next() {
            try rejectAuthWallMarkupStart(
                byte,
                awaitingFirstContentByte: &awaitingFirstContentByte
            )
            pendingChunk.append(byte)
            if byte == UInt8(ascii: "\n") || pendingChunk.count >= streamReadChunkSize {
                for event in parser.append(pendingChunk) {
                    continuation.yield(activityStreamEvent(from: event))
                }
                pendingChunk.removeAll(keepingCapacity: true)
            }
        }
        if !pendingChunk.isEmpty {
            for event in parser.append(pendingChunk) {
                continuation.yield(activityStreamEvent(from: event))
            }
        }
        for event in parser.flush() {
            continuation.yield(activityStreamEvent(from: event))
        }
    }

    /// Preserve decoded control frames as health signals while distinguishing
    /// them from conversation changes that require an authoritative list refresh.
    private nonisolated static func activityStreamEvent(from event: ServerSentEvent) -> ChatActivityStreamEvent {
        guard event.event == "conversation_activity" else {
            return .control
        }
        guard let data = event.data.data(using: .utf8),
              let payload = try? JSONDecoder.chatDecoder.decode([String: JSONValue].self, from: data)
        else {
            return .activity(ChatConversationActivity(conversationID: nil, reason: nil))
        }
        return .activity(
            ChatConversationActivity(
                conversationID: payload["conversation_id"]?.stringValue,
                reason: payload["reason"]?.stringValue
            )
        )
    }

    /// Acknowledge the highest received seq for a conversation so the server
    /// suppresses the "new reply" disconnect push. The server never treats
    /// writing the SSE chunk as delivery — only this explicit ack counts.
    func acknowledge(conversationID: String, ackSeq: Int) async throws {
        var request = try await authManager.authorizedRequest(
            url: apiURL("/api/v1/chat/ack"),
            method: "POST"
        )
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder.chatEncoder.encode(
            ChatAckRequest(conversationID: conversationID, ackSeq: ackSeq)
        )
        let (data, response) = try await urlSession.dataExpectingJSON(for: request, authWallError: ChatAPIError.authWall)
        try validate(response: response, data: data)
    }

    private func streamConversation(
        conversationID: String,
        fromSeq: Int,
        follow: Bool,
        ackSeq: Int? = nil,
        eventTypes: [String]? = nil
    ) async throws -> AsyncThrowingStream<ChatStreamEvent, Error> {
        let encodedConversation = Self.encodedPathComponent(conversationID)
        return try await openEventStream(
            path: "/api/v1/chat/conversations/\(encodedConversation)/stream",
            fromSeq: fromSeq,
            follow: follow,
            ackSeq: ackSeq,
            eventTypes: eventTypes
        )
    }

    private func openEventStream(
        path: String,
        fromSeq: Int,
        follow: Bool,
        ackSeq: Int? = nil,
        eventTypes: [String]? = nil
    ) async throws -> AsyncThrowingStream<ChatStreamEvent, Error> {
        var components = URLComponents(
            url: try apiURL(path),
            resolvingAgainstBaseURL: false
        )
        var queryItems = [
            URLQueryItem(name: "from_seq", value: String(fromSeq)),
            URLQueryItem(name: "follow", value: follow ? "true" : "false"),
        ]
        if let ackSeq {
            // Mark everything through `ackSeq` delivered on (re)subscribe so the
            // server suppresses the disconnect push for events already applied.
            queryItems.append(URLQueryItem(name: "ack_seq", value: String(ackSeq)))
        }
        if let eventTypes, !eventTypes.isEmpty {
            // Lifecycle/control frames (turn_ended, heartbeat, stream_dropped)
            // are always delivered regardless of this filter.
            queryItems.append(URLQueryItem(name: "event_types", value: eventTypes.joined(separator: ",")))
        }
        components?.queryItems = queryItems
        guard let url = components?.url else {
            throw ChatAPIError.invalidServerURL
        }
        let request = try await authManager.authorizedRequest(url: url, method: "GET")
        let rejectedAccessToken = Self.bearerAccessToken(from: request)

        // Establish and validate the connection before returning the stream.
        // Callers rely on errors surfacing here so reconnect backoff is not reset
        // for a stream object that immediately fails.
        // auth-wall-stream-chokepoint: validatedStreamResponse sniffs the prefix.
        let (bytes, response) = try await streamSession.bytes(for: request)
        let (initialBytes, iterator) = try await validatedStreamResponse(
            bytes,
            response: response,
            rejectedAccessToken: rejectedAccessToken
        )

        return AsyncThrowingStream { continuation in
            let task = Task.detached(priority: .userInitiated) {
                do {
                    var iterator = iterator
                    let parser = SSEParser()
                    try await Self.streamServerSentEvents(
                        initialBytes: initialBytes,
                        iterator: &iterator,
                        parser: parser,
                        continuation: continuation
                    )
                    continuation.finish()
                } catch {
                    continuation.finish(throwing: error)
                }
            }
            continuation.onTermination = { _ in
                task.cancel()
            }
        }
    }

    func listPendingConfirmations() async throws -> [ChatPendingConfirmation] {
        let (data, response) = try await authorizedGETWithAuthRetry(
            url: apiURL("/api/v1/chat/confirmations/pending")
        )
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatPendingConfirmationsResponse.self, from: data).confirmations
    }

    func fetchConfirmation(requestID: String) async throws -> ChatConfirmationDetail {
        let encodedID = Self.encodedPathComponent(requestID)
        let (data, response) = try await authorizedGETWithAuthRetry(
            url: apiURL("/api/v1/chat/confirmations/\(encodedID)")
        )
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatConfirmationDetail.self, from: data)
    }

    func confirmTool(requestID: String, conversationID: String?, approved: Bool) async throws {
        var request = try await authManager.authorizedRequest(
            url: apiURL("/api/v1/chat/confirm_tool"),
            method: "POST"
        )
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder.chatEncoder.encode(
            ChatConfirmationActionRequest(
                requestID: requestID,
                approved: approved,
                conversationID: conversationID,
                approvingInterface: "ios"
            )
        )

        let (data, response) = try await urlSession.dataExpectingJSON(for: request, authWallError: ChatAPIError.authWall)
        try validate(response: response, data: data)
        let result = try JSONDecoder.chatDecoder.decode(ChatConfirmationActionResponse.self, from: data)
        if !result.success {
            throw ChatAPIError.server(
                statusCode: 200,
                detail: result.message ?? "Confirmation request failed.",
                retryAfter: nil
            )
        }
    }

    func fetchPendingUserQuestions(conversationID: String? = nil) async throws -> [ChatUserQuestion] {
        var components = URLComponents(
            url: try apiURL("/api/v1/chat/questions/pending"),
            resolvingAgainstBaseURL: false
        )
        if let conversationID {
            components?.queryItems = [URLQueryItem(name: "conversation_id", value: conversationID)]
        }
        guard let url = components?.url else {
            throw ChatAPIError.invalidServerURL
        }
        let (data, response) = try await authorizedGETWithAuthRetry(url: url)
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatPendingUserQuestionsResponse.self, from: data).questions
    }

    func fetchUserQuestion(requestID: String) async throws -> ChatUserQuestion {
        let encodedID = Self.encodedPathComponent(requestID)
        let (data, response) = try await authorizedGETWithAuthRetry(
            url: apiURL("/api/v1/chat/questions/\(encodedID)")
        )
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatUserQuestion.self, from: data)
    }

    func answerUserQuestion(
        requestID: String,
        answers: [String: [String]]? = nil,
        freeText: String? = nil,
        optionIndex: Int? = nil,
        interface: String = "ios"
    ) async throws -> ChatAnswerQuestionResponse {
        let encodedID = Self.encodedPathComponent(requestID)
        var request = try await authManager.authorizedRequest(
            url: apiURL("/api/v1/chat/questions/\(encodedID)/answer"),
            method: "POST"
        )
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder.chatEncoder.encode(
            ChatAnswerQuestionRequest(
                answers: answers,
                freeText: freeText,
                optionIndex: optionIndex,
                interface: interface
            )
        )
        let (data, response) = try await urlSession.dataExpectingJSON(
            for: request,
            authWallError: ChatAPIError.authWall
        )
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatAnswerQuestionResponse.self, from: data)
    }

    func uploadAttachment(fileURL: URL, mimeType: String) async throws -> ChatUploadResponse {
        let values = try fileURL.resourceValues(forKeys: [.fileSizeKey, .nameKey])
        let fileSize = values.fileSize ?? 0
        guard fileSize <= ChatConstants.maxAttachmentSizeBytes else {
            throw ChatAPIError.validation("File size exceeds 100MB.")
        }
        var request = try await authManager.authorizedRequest(
            url: apiURL("/api/attachments/upload"),
            method: "POST"
        )
        let boundary = "Boundary-\(UUID().uuidString)"
        request.setValue("multipart/form-data; boundary=\(boundary)", forHTTPHeaderField: "Content-Type")
        request.httpBody = try await Self.multipartBody(
            fileURL: fileURL,
            filename: values.name ?? fileURL.lastPathComponent,
            mimeType: mimeType,
            boundary: boundary
        )

        let (data, response) = try await urlSession.dataExpectingJSON(for: request, authWallError: ChatAPIError.authWall)
        try validate(response: response, data: data)
        return try JSONDecoder.chatDecoder.decode(ChatUploadResponse.self, from: data)
    }

    func deleteAttachment(attachmentID: String) async throws {
        let request = try await authManager.authorizedRequest(
            url: apiURL("/api/attachments/\(Self.encodedPathComponent(attachmentID))"),
            method: "DELETE"
        )
        let (data, response) = try await urlSession.dataExpectingJSON(for: request, authWallError: ChatAPIError.authWall)
        try validate(response: response, data: data)
    }

    func downloadAttachment(path: String) async throws -> (Data, String?) {
        let request = try await authManager.authorizedRequest(url: apiURL(path), method: "GET")
        // auth-wall-exempt: an attachment may legitimately contain markup.
        let (data, response) = try await urlSession.data(for: request)
        // An attachment body is the payload, not a JSON envelope: an HTML/XML/SVG
        // file is legitimate, so downloads keep status-only checking.
        try validate(response: response, data: data, expectsJSON: false)
        return (data, (response as? HTTPURLResponse)?.value(forHTTPHeaderField: "Content-Type"))
    }

    func mimeType(for fileURL: URL) -> String {
        if let contentType = try? fileURL.resourceValues(forKeys: [.contentTypeKey]).contentType,
           let mimeType = contentType.preferredMIMEType
        {
            return mimeType
        }
        let ext = fileURL.pathExtension
        return UTType(filenameExtension: ext)?.preferredMIMEType ?? "application/octet-stream"
    }

    private func conversationListURL(
        limit: Int,
        offset: Int,
        query: String?,
        ordinaryOnly: Bool,
        includeCount: Bool
    ) throws -> URL {
        var components = URLComponents(url: try apiURL("/api/v1/chat/conversations"), resolvingAgainstBaseURL: false)
        var queryItems = [
            URLQueryItem(name: "interface_type", value: ChatConstants.interfaceType),
            URLQueryItem(name: "limit", value: String(limit)),
            URLQueryItem(name: "offset", value: String(offset)),
        ]
        if let query {
            queryItems.append(URLQueryItem(name: "q", value: query))
        }
        if ordinaryOnly {
            queryItems.append(URLQueryItem(name: "kind", value: "ordinary"))
        }
        if !includeCount {
            queryItems.append(URLQueryItem(name: "include_count", value: "false"))
        }
        components?.queryItems = queryItems
        guard let url = components?.url else {
            throw ChatAPIError.invalidServerURL
        }
        return url
    }

    private func apiURL(_ path: String) throws -> URL {
        guard let baseURL = authManager.validatedServerURL(),
              let url = URL(string: path, relativeTo: baseURL)?.absoluteURL
        else {
            throw ChatAPIError.invalidServerURL
        }
        return url
    }

    /// Perform an IDEMPOTENT GET, transparently refreshing-and-retrying exactly
    /// once on a response-time 401.
    ///
    /// A token can pass the client's clock-based freshness check yet still be
    /// rejected at request time (server-side rotation, revocation, clock skew). For
    /// a GET that only reads — no turn is started, no state mutated — it is safe to
    /// force a single coalesced refresh and replay the request with the new token.
    /// The retry wraps the conversation list, the messages page, the profile list,
    /// and the pending-confirmations poll. It must only ever wrap idempotent reads:
    /// a POST/DELETE (startTurn, steer, stop, ack, confirm, attachment mutations) is
    /// NEVER routed here, so this path cannot double-send a turn.
    ///
    /// Propagation: a rejection surfaces as ``AuthError/noCredentials`` and the
    /// terminal ``AuthManager/authRequired`` state is latched (which drives the
    /// coordinator's `.authRequired` presentation). The view model suppresses the
    /// generic error modal for that error, so a persistent 401 never modals.
    private func timingDelegate(operation: String?) -> URLSessionTaskDelegate? {
        guard let operation, let requestTimingObserver else {
            return nil
        }
        return ChatRequestTimingRecorder(operation: operation, report: requestTimingObserver)
    }

    private func authorizedGETWithAuthRetry(
        url: URL,
        timeout: TimeInterval? = nil,
        timedOperation: String? = nil
    ) async throws -> (Data, URLResponse) {
        // Capture the epoch before the first request so a logout/re-login that
        // completes while the refresh or retried GET is in flight cannot make a
        // stale rejection clear the newly issued credentials.
        let capturedEpoch = authManager.authEpoch
        var request = try await authManager.authorizedRequest(url: url, method: "GET")
        if let timeout {
            request.timeoutInterval = timeout
        }
        let (data, response) = try await urlSession.dataExpectingJSON(
            for: request,
            authWallError: ChatAPIError.authWall,
            delegate: timingDelegate(operation: timedOperation)
        )
        try rejectAuthWall(response: response, data: data)
        guard (response as? HTTPURLResponse)?.statusCode == 401 else {
            return (data, response)
        }

        let rejectedAccessToken = Self.bearerAccessToken(from: request)

        do {
            try await authManager.refreshIfNeeded(
                force: true,
                ownerEpoch: capturedEpoch,
                rejectedAccessToken: rejectedAccessToken
            )
        } catch AuthError.authRejected, AuthError.noCredentials {
            authManager.markAuthRequiredIfCurrent(capturedEpoch: capturedEpoch)
            throw AuthError.noCredentials
        }

        var retryRequest = try await authManager.authorizedRequest(url: url, method: "GET")
        if let timeout {
            retryRequest.timeoutInterval = timeout
        }
        let (retryData, retryResponse) = try await urlSession.dataExpectingJSON(
            for: retryRequest,
            authWallError: ChatAPIError.authWall,
            delegate: timingDelegate(operation: timedOperation)
        )
        try rejectAuthWall(response: retryResponse, data: retryData)
        if (retryResponse as? HTTPURLResponse)?.statusCode == 401 {
            // The refresh endpoint just honoured these credentials, so the session
            // is not what was rejected (see `AuthManager.sessionEndedAfterRejection`).
            throw AuthError.transient(
                underlying: ChatAPIError.server(statusCode: 401, detail: nil, retryAfter: nil)
            )
        }
        return (retryData, retryResponse)
    }

    private func validate(response: URLResponse, data: Data, expectsJSON: Bool = true) throws {
        guard let httpResponse = response as? HTTPURLResponse else {
            throw ChatAPIError.invalidResponse
        }
        try rejectAuthWall(response: httpResponse, data: data, expectsJSON: expectsJSON)
        guard (200 ..< 300).contains(httpResponse.statusCode) else {
            let detail = try? JSONDecoder.chatDecoder.decode(ChatServerError.self, from: data).detail
            throw ChatAPIError.server(
                statusCode: httpResponse.statusCode,
                detail: detail,
                retryAfter: Self.parseRetryAfter(httpResponse)
            )
        }
    }

    private func rejectAuthWall(
        response: URLResponse,
        data: Data,
        expectsJSON: Bool = true
    ) throws {
        guard expectsJSON else { return }
        try AuthWallDetection.rejectIfLikely(
            response: response,
            data: data,
            throwing: ChatAPIError.authWall
        )
    }

    /// A rejected mutation must never be replayed automatically because the server
    /// may have applied it before returning. Refresh instead, so a subsequent user
    /// action starts with fresh credentials; only a rejected refresh asks the user
    /// to sign in again.
    private func validateNonIdempotentResponse(
        response: URLResponse,
        data: Data,
        capturedAuthEpoch: Int,
        rejectedAccessToken: String?
    ) async throws {
        try rejectAuthWall(response: response, data: data)
        if let statusCode = (response as? HTTPURLResponse)?.statusCode,
           statusCode == 401 || statusCode == 403
        {
            if await authManager.sessionEndedAfterRejection(
                ownerEpoch: capturedAuthEpoch,
                rejectedAccessToken: rejectedAccessToken
            ) {
                throw AuthError.noCredentials
            }
            if statusCode == 401 {
                throw AuthError.transient(
                    underlying: ChatAPIError.server(statusCode: 401, detail: nil, retryAfter: nil)
                )
            }
        }
        try validate(response: response, data: data)
    }

    private static func bearerAccessToken(from request: URLRequest) -> String? {
        request.value(forHTTPHeaderField: "Authorization").flatMap { authorization in
            let bearerPrefix = "Bearer "
            guard authorization.hasPrefix(bearerPrefix) else { return nil }
            return String(authorization.dropFirst(bearerPrefix.count))
        }
    }

    /// Parse a `Retry-After` response header into seconds. Handles the delta-seconds
    /// form (`"30"`); an HTTP-date form is ignored (returns nil) so the caller falls
    /// back to its default backoff.
    private static func parseRetryAfter(_ response: HTTPURLResponse) -> TimeInterval? {
        guard let raw = response.value(forHTTPHeaderField: "Retry-After") else {
            return nil
        }
        return TimeInterval(raw.trimmingCharacters(in: .whitespaces))
    }

    private nonisolated static func streamServerSentEvents(
        initialBytes: Data,
        iterator: inout URLSession.AsyncBytes.AsyncIterator,
        parser: SSEParser,
        continuation: AsyncThrowingStream<ChatStreamEvent, Error>.Continuation
    ) async throws {
        var awaitingFirstContentByte = true
        for byte in initialBytes {
            try rejectAuthWallMarkupStart(
                byte,
                awaitingFirstContentByte: &awaitingFirstContentByte
            )
        }
        if !initialBytes.isEmpty {
            for event in parser.append(initialBytes) {
                continuation.yield(parser.decode(event))
            }
        }
        var pendingChunk = Data()
        pendingChunk.reserveCapacity(streamReadChunkSize)
        while let byte = try await iterator.next() {
            try rejectAuthWallMarkupStart(
                byte,
                awaitingFirstContentByte: &awaitingFirstContentByte
            )
            pendingChunk.append(byte)
            if byte == UInt8(ascii: "\n") || pendingChunk.count >= streamReadChunkSize {
                for event in parser.append(pendingChunk) {
                    continuation.yield(parser.decode(event))
                }
                pendingChunk.removeAll(keepingCapacity: true)
            }
        }
        if !pendingChunk.isEmpty {
            for event in parser.append(pendingChunk) {
                continuation.yield(parser.decode(event))
            }
        }
        for event in parser.flush() {
            continuation.yield(parser.decode(event))
        }
    }

    private nonisolated static func rejectAuthWallMarkupStart(
        _ byte: UInt8,
        awaitingFirstContentByte: inout Bool
    ) throws {
        if AuthWallDetection.isMarkupStart(
            byte: byte,
            awaitingFirstContentByte: &awaitingFirstContentByte
        ) {
            throw ChatAPIError.authWall
        }
    }

    private func validatedStreamStart(
        _ bytes: URLSession.AsyncBytes
    ) async throws -> (Data, URLSession.AsyncBytes.AsyncIterator) {
        var iterator = bytes.makeAsyncIterator()
        var initialBytes = Data()
        var awaitingFirstContentByte = true
        while let byte = try await iterator.next() {
            initialBytes.append(byte)
            if AuthWallDetection.isMarkupStart(
                byte: byte,
                awaitingFirstContentByte: &awaitingFirstContentByte
            ) {
                throw ChatAPIError.authWall
            }
            if !awaitingFirstContentByte {
                return (initialBytes, iterator)
            }
        }
        // A server may accept an SSE connection and then close it before the
        // first event. That is a clean stream drop, not a malformed HTTP
        // response; callers must receive the stream so their reconnect state
        // machine observes the connection and applies its normal backoff.
        return (initialBytes, iterator)
    }

    private func validatedStreamResponse(
        _ bytes: URLSession.AsyncBytes,
        response: URLResponse,
        rejectedAccessToken: String? = nil
    ) async throws -> (Data, URLSession.AsyncBytes.AsyncIterator) {
        guard let httpResponse = response as? HTTPURLResponse else {
            throw ChatAPIError.invalidResponse
        }
        if !(200 ..< 300).contains(httpResponse.statusCode) {
            var errorBody = Data()
            for try await byte in bytes {
                errorBody.append(byte)
            }
            // The shared validator sniffs markup before status-driven error
            // handling, so an edge wall cannot be mistaken for an API-token
            // rejection and clear otherwise-valid app credentials.
            do {
                try validate(response: httpResponse, data: errorBody)
            } catch let ChatAPIError.server(statusCode, detail, _)
                where statusCode == 401 || statusCode == 403
            {
                throw ChatAPIError.streamAuthRejected(
                    statusCode: statusCode,
                    detail: detail,
                    rejectedAccessToken: rejectedAccessToken
                )
            }
            throw ChatAPIError.invalidResponse
        }

        // An explicit SSE content type establishes the stream at the headers:
        // do not wait for a first event, because healthy streams can remain
        // silent indefinitely. Redirected edge login pages arrive as HTML (or
        // occasionally a misleading JSON response), so those responses still
        // take the prefix-sniffing path below before the stream is returned.
        if httpResponse.value(forHTTPHeaderField: "Content-Type")?
            .lowercased()
            .hasPrefix("text/event-stream") == true
        {
            return (Data(), bytes.makeAsyncIterator())
        }

        let start = try await validatedStreamStart(bytes)
        try validate(response: httpResponse, data: start.0)
        return start
    }

    private nonisolated static func multipartBody(
        fileURL: URL,
        filename: String,
        mimeType: String,
        boundary: String
    ) async throws -> Data {
        try await Task.detached(priority: .utility) {
            var data = Data()
            data.append("--\(boundary)\r\n")
            data.append("Content-Disposition: form-data; name=\"file\"; filename=\"\(filename)\"\r\n")
            data.append("Content-Type: \(mimeType)\r\n\r\n")
            data.append(try Data(contentsOf: fileURL))
            data.append("\r\n--\(boundary)--\r\n")
            return data
        }.value
    }

    private static func encodedPathComponent(_ value: String) -> String {
        var allowedCharacters = CharacterSet.urlPathAllowed
        allowedCharacters.remove(charactersIn: "/?#")
        return value.addingPercentEncoding(withAllowedCharacters: allowedCharacters) ?? value
    }
}

/// The completed result of a non-streaming chat send.
struct ChatSendResult: Equatable {
    let reply: String
    let conversationID: String
}

/// Result of starting a chat turn (POST `/api/v1/chat/turns`).
///
/// `firstSeq` is the seq to subscribe from. `alreadyComplete` is true for a
/// retried turn that finished durably but is no longer replayable from the hub;
/// in that case the caller reloads persisted history instead of subscribing.
struct ChatTurnStart {
    let conversationID: String
    let firstSeq: Int
    let alreadyComplete: Bool
    let incomplete: Bool
}

private struct EphemeralTokenRequestBody: Encodable {
    let profileID: String?
    let apiVersion: String
    let supportsNonBlockingTools: Bool

    enum CodingKeys: String, CodingKey {
        case profileID = "profile_id"
        case apiVersion = "api_version"
        case supportsNonBlockingTools = "supports_non_blocking_tools"
    }
}

private struct ToolExecuteBody: Encodable {
    let arguments: JSONValue
    let profileID: String?
    let voiceConversationID: String?
    let voiceSessionID: String?
    let taintMetadata: JSONValue

    enum CodingKeys: String, CodingKey {
        case arguments
        case profileID = "profile_id"
        case voiceConversationID = "voice_conversation_id"
        case voiceSessionID = "voice_session_id"
        case taintMetadata = "taint_metadata"
    }
}

private struct VoiceSessionTurnBody: Encodable {
    let role: String
    let text: String
    let timestamp: String
    let toolCallID: String?
    let toolName: String?
    let toolArguments: JSONValue?
    let interrupted: Bool?

    enum CodingKeys: String, CodingKey {
        case role, text, timestamp
        case toolCallID = "tool_call_id"
        case toolName = "tool_name"
        case toolArguments = "tool_arguments"
        case interrupted
    }
}

private struct VoiceSessionOutcomeBody: Encodable {
    let geminiSessionID: String?
    let reportedModelVersion: String?
    let endReason: String?
    let goAwayTimeLeft: String?

    init(_ outcome: VoiceSessionOutcome) {
        geminiSessionID = outcome.geminiSessionID
        reportedModelVersion = outcome.reportedModelVersion
        endReason = outcome.endReason
        goAwayTimeLeft = outcome.goAwayTimeLeft
    }

    enum CodingKeys: String, CodingKey {
        case geminiSessionID = "gemini_session_id"
        case reportedModelVersion = "reported_model_version"
        case endReason = "end_reason"
        case goAwayTimeLeft = "go_away_time_left"
    }
}

private struct VoiceSessionBody: Encodable {
    let conversationID: String?
    let clientSavedAt: String
    let turns: [VoiceSessionTurnBody]
    let profileID: String?
    let voiceSessionID: String?
    let outcome: VoiceSessionOutcomeBody

    enum CodingKeys: String, CodingKey {
        case conversationID = "conversation_id"
        case clientSavedAt = "client_saved_at"
        case turns
        case profileID = "profile_id"
        case voiceSessionID = "voice_session_id"
        case outcome
    }
}

private struct VoiceSessionResponseBody: Decodable {
    let conversationID: String
    let messageCount: Int

    enum CodingKeys: String, CodingKey {
        case conversationID = "conversation_id"
        case messageCount = "message_count"
    }
}

private struct ChatSendMessageRequest: Encodable {
    let prompt: String
    let conversationID: String
    let profileID: String?
    let interfaceType: String

    enum CodingKeys: String, CodingKey {
        case prompt
        case conversationID = "conversation_id"
        case profileID = "profile_id"
        case interfaceType = "interface_type"
    }
}

private struct ChatSendMessageResponse: Decodable {
    let reply: String
    let conversationID: String

    enum CodingKeys: String, CodingKey {
        case reply
        case conversationID = "conversation_id"
    }
}

private struct ChatConversationShareStatusResponse: Decodable {
    let active: Bool
}

private struct ChatConversationShareResponse: Decodable {
    let shareURL: String

    enum CodingKeys: String, CodingKey {
        case shareURL = "share_url"
    }
}

private struct ChatStreamRequest: Encodable {
    let turnID: String
    let prompt: String
    let conversationID: String
    let profileID: String?
    let interfaceType: String
    let attachments: [ChatStreamAttachment]?
    /// Omitted from the body when nil (`encodeIfPresent`), which is what tells
    /// the backend to apply the profile's default tier.
    let modelTier: String?

    enum CodingKeys: String, CodingKey {
        case turnID = "turn_id"
        case prompt
        case conversationID = "conversation_id"
        case profileID = "profile_id"
        case interfaceType = "interface_type"
        case attachments
        case modelTier = "model_tier"
    }
}

/// `POST /api/v1/chat/home/threads`. Nil optionals are left out of the body.
private struct ChatStartThreadRequest: Encodable {
    let profileID: String
    let prompt: String?
    let turnID: String
    let anchorMessageID: Int?
    let includeContext: Bool
    let modelTier: String?
    let attachments: [ChatStreamAttachment]?

    init(start: HomeThreadStart) {
        profileID = start.profileID
        prompt = start.prompt
        turnID = start.turnID
        anchorMessageID = start.anchorMessageID
        includeContext = start.includeContext
        modelTier = start.modelTier
        attachments = start.attachments.isEmpty ? nil : start.attachments.map(ChatStreamAttachment.init(attachment:))
    }

    enum CodingKeys: String, CodingKey {
        case profileID = "profile_id"
        case prompt
        case turnID = "turn_id"
        case anchorMessageID = "anchor_message_id"
        case includeContext = "include_context"
        case modelTier = "model_tier"
        case attachments
    }
}

/// The thread a start made, and its first turn when it was given an opening
/// message.
struct ChatStartThreadResult: Decodable, Equatable {
    struct Turn: Decodable, Equatable {
        let turnID: String
        let firstSeq: Int
        /// A retried start whose turn had already finished: nothing to follow.
        var alreadyComplete = false

        enum CodingKeys: String, CodingKey {
            case turnID = "turn_id"
            case firstSeq = "first_seq"
            case alreadyComplete = "already_complete"
        }

        init(turnID: String, firstSeq: Int, alreadyComplete: Bool = false) {
            self.turnID = turnID
            self.firstSeq = firstSeq
            self.alreadyComplete = alreadyComplete
        }

        init(from decoder: Decoder) throws {
            let container = try decoder.container(keyedBy: CodingKeys.self)
            turnID = try container.decode(String.self, forKey: .turnID)
            firstSeq = try container.decode(Int.self, forKey: .firstSeq)
            alreadyComplete = try container.decodeIfPresent(Bool.self, forKey: .alreadyComplete) ?? false
        }
    }

    let thread: ChatThreadSummary
    let turn: Turn?
}

private struct ChatMoveTurnRequest: Encodable {
    let messageID: Int

    enum CodingKeys: String, CodingKey {
        case messageID = "message_id"
    }
}

/// Where a moved turn went, and the marker Home keeps in its place.
struct ChatMoveTurnResult: Decodable, Equatable {
    let thread: ChatThreadSummary
    let markerMessageID: Int

    enum CodingKeys: String, CodingKey {
        case thread
        case markerMessageID = "marker_message_id"
    }
}

private struct ChatTurnControlRequest: Encodable {
    let conversationID: String

    enum CodingKeys: String, CodingKey {
        case conversationID = "conversation_id"
    }
}

private struct ChatTurnSteerRequest: Encodable {
    let conversationID: String
    let prompt: String
    let inputID: String?

    enum CodingKeys: String, CodingKey {
        case conversationID = "conversation_id"
        case prompt
        case inputID = "input_id"
    }
}

struct ChatTurnCancelResult: Decodable, Equatable {
    let turnID: String
    let conversationID: String
    let status: String
    let alreadyComplete: Bool

    enum CodingKeys: String, CodingKey {
        case turnID = "turn_id"
        case conversationID = "conversation_id"
        case status
        case alreadyComplete = "already_complete"
    }
}

struct ChatTurnSteerResult: Decodable, Equatable {
    let turnID: String
    let conversationID: String
    let accepted: Bool

    enum CodingKeys: String, CodingKey {
        case turnID = "turn_id"
        case conversationID = "conversation_id"
        case accepted
    }
}

private struct ChatTurnResponse: Decodable {
    let turnID: String
    let conversationID: String
    let firstSeq: Int
    let alreadyComplete: Bool
    let incomplete: Bool

    enum CodingKeys: String, CodingKey {
        case turnID = "turn_id"
        case conversationID = "conversation_id"
        case firstSeq = "first_seq"
        case alreadyComplete = "already_complete"
        case incomplete
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        turnID = try container.decode(String.self, forKey: .turnID)
        conversationID = try container.decode(String.self, forKey: .conversationID)
        firstSeq = try container.decode(Int.self, forKey: .firstSeq)
        // Durable-idempotency fallback: a turn found in the DB but not the hub
        // returns already_complete=true and is not replayable from the stream.
        alreadyComplete = try container.decodeIfPresent(Bool.self, forKey: .alreadyComplete) ?? false
        incomplete = try container.decodeIfPresent(Bool.self, forKey: .incomplete) ?? false
    }
}

private struct ChatAckRequest: Encodable {
    let conversationID: String
    let ackSeq: Int

    enum CodingKeys: String, CodingKey {
        case conversationID = "conversation_id"
        case ackSeq = "ack_seq"
    }
}

private struct ChatStreamAttachment: Encodable {
    let id: String
    let type: String
    let name: String
    let content: String

    init(attachment: ChatAttachment) {
        id = attachment.id
        type = attachment.type.rawValue
        name = attachment.name
        content = attachment.contentURL ?? ""
    }
}

private struct ChatConfirmationActionRequest: Encodable {
    let requestID: String
    let approved: Bool
    let conversationID: String?
    let approvingInterface: String

    enum CodingKeys: String, CodingKey {
        case requestID = "request_id"
        case approved
        case conversationID = "conversation_id"
        case approvingInterface = "approving_interface"
    }
}

private struct ChatConfirmationActionResponse: Decodable {
    let success: Bool
    let message: String?
}

private struct ChatServerError: Decodable {
    let detail: String?
}

private struct ChatTurnConflictResponse: Decodable {
    let detail: Detail

    struct Detail: Decodable {
        let activeTurnID: String
        let activeTurnFirstSeq: Int?
        let steerable: Bool

        enum CodingKeys: String, CodingKey {
            case activeTurnID = "active_turn_id"
            case activeTurnFirstSeq = "active_turn_first_seq"
            case steerable
        }

        init(from decoder: Decoder) throws {
            let container = try decoder.container(keyedBy: CodingKeys.self)
            activeTurnID = try container.decode(String.self, forKey: .activeTurnID)
            activeTurnFirstSeq = try container.decodeIfPresent(Int.self, forKey: .activeTurnFirstSeq)
            steerable = try container.decodeIfPresent(Bool.self, forKey: .steerable) ?? true
        }
    }
}

/// Shared by the chat and notes clients: recognises an edge authentication wall
/// (e.g. a Cloudflare Access login page) masquerading as a successful response.
/// Off-LAN, a request can be 302-redirected to the wall's HTML login page and
/// `URLSession` follows it, so the client sees `200 text/html` where JSON was
/// expected — without this check that surfaces as a cryptic decode failure.
enum AuthWallDetection {
    static func rejectIfLikely<E: Error>(
        response: URLResponse,
        data: Data,
        throwing error: @autoclosure () -> E
    ) throws {
        guard let httpResponse = response as? HTTPURLResponse,
              canRepresentAuthWall(statusCode: httpResponse.statusCode),
              isLikely(
                  contentType: httpResponse.value(forHTTPHeaderField: "Content-Type"),
                  data: data
              )
        else {
            return
        }
        throw error()
    }

    private static func canRepresentAuthWall(statusCode: Int) -> Bool {
        (200 ..< 400).contains(statusCode) || statusCode == 401 || statusCode == 403
    }

    static func isMarkupStart(
        byte: UInt8,
        awaitingFirstContentByte: inout Bool
    ) -> Bool {
        guard awaitingFirstContentByte else { return false }
        if byte == UInt8(ascii: " ")
            || byte == UInt8(ascii: "\t")
            || byte == UInt8(ascii: "\r")
            || byte == UInt8(ascii: "\n")
        {
            return false
        }
        awaitingFirstContentByte = false
        return byte == UInt8(ascii: "<")
    }

    static func isLikely(contentType: String?, data: Data) -> Bool {
        if let contentType, contentType.lowercased().hasPrefix("text/html") {
            return true
        }
        var trimmed = data[...]
        while let first = trimmed.first,
              first == UInt8(ascii: " ")
              || first == UInt8(ascii: "\t")
              || first == UInt8(ascii: "\r")
              || first == UInt8(ascii: "\n")
        {
            trimmed = trimmed.dropFirst()
        }
        return trimmed.first == UInt8(ascii: "<")
    }
}

extension URLSession {
    /// Required transport path for API responses whose body is expected to be
    /// JSON. The wall check happens before status handling or decoding, so an
    /// endpoint cannot accidentally accept redirected login markup.
    func dataExpectingJSON<E: Error>(
        for request: URLRequest,
        authWallError: @autoclosure () -> E,
        delegate: URLSessionTaskDelegate? = nil
    ) async throws -> (Data, URLResponse) {
        // auth-wall-transport-chokepoint: all expected-JSON requests route here.
        let (data, response) = try await self.data(for: request, delegate: delegate)
        try AuthWallDetection.rejectIfLikely(
            response: response,
            data: data,
            throwing: authWallError()
        )
        return (data, response)
    }
}

enum ChatAPIError: LocalizedError, Equatable {
    case invalidServerURL
    case invalidResponse
    /// The server answered with an HTML sign-in page (an edge authentication
    /// wall) instead of the expected API payload.
    case authWall
    case validation(String)
    /// Starting a second turn was refused because the conversation already has
    /// a running turn. The client can recover by steering `activeTurnID` when
    /// `steerable` is true, or follow and preserve the draft when false.
    case turnAlreadyRunning(activeTurnID: String, steerable: Bool)
    /// Steering was refused because the running turn does not accept steering.
    case turnNotSteerable(detail: String?)
    /// Steering was refused because the turn is no longer running.
    case turnNotRunning(detail: String?)
    /// A non-2xx HTTP response. `retryAfter` carries the parsed `Retry-After`
    /// header (seconds) when the server attached one — chiefly on a 429 — so the
    /// classifier can honor the server's backoff instead of a hard-coded default.
    case server(statusCode: Int, detail: String?, retryAfter: TimeInterval?)
    /// An HTTP 401/403 on an SSE stream connect, carrying the bearer token that
    /// was presented so single-flight refresh avoids redundant POSTs once a
    /// sibling request has rotated credentials.
    case streamAuthRejected(statusCode: Int, detail: String?, rejectedAccessToken: String?)

    var httpStatusCode: Int? {
        switch self {
        case .server(let statusCode, _, _), .streamAuthRejected(let statusCode, _, _):
            statusCode
        default:
            nil
        }
    }

    var rejectedAccessToken: String? {
        if case .streamAuthRejected(_, _, let token) = self {
            return token
        }
        return nil
    }

    var errorDescription: String? {
        switch self {
        case .invalidServerURL:
            "Invalid server URL."
        case .invalidResponse:
            "The server returned an invalid response."
        case .authWall:
            "Server requires sign-in or is unreachable (authentication wall detected)."
        case .validation(let message):
            message
        case .turnAlreadyRunning:
            "This conversation already has a running turn."
        case .turnNotSteerable(let detail):
            if let detail, !detail.isEmpty {
                detail
            } else {
                "The running reply can’t be steered. Wait for it to finish or stop it first."
            }
        case .turnNotRunning(let detail):
            if let detail, !detail.isEmpty {
                detail
            } else {
                "Turn is not running; start a new turn instead."
            }
        case .server(let statusCode, let detail, _),
             .streamAuthRejected(let statusCode, let detail, _):
            if let detail, !detail.isEmpty {
                detail
            } else {
                "Chat request failed with status \(statusCode)."
            }
        }
    }
}

private extension Data {
    mutating func append(_ string: String) {
        append(Data(string.utf8))
    }
}
