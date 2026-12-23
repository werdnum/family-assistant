import Foundation
#if canImport(UIKit)
import UIKit
#endif

#if DEBUG
enum UITestConfiguration {
    static var isEnabled: Bool {
        ProcessInfo.processInfo.arguments.contains("--ui-testing")
    }

    static var isLiveBackendEnabled: Bool {
        ProcessInfo.processInfo.arguments.contains("--live-ui-testing")
    }

    static var initialNavigationPath: String? {
        guard isEnabled || isLiveBackendEnabled else { return nil }
        return ProcessInfo.processInfo.environment["FAMILY_ASSISTANT_UITEST_INITIAL_PATH"]
    }

    /// True when this app process is hosting the XCTest unit-test bundle.
    ///
    /// Xcode sets `XCTestConfigurationFilePath` in the host app's environment for
    /// app-hosted unit tests, but not for the separately-launched app under UI
    /// test (that env var lives on the UI-test runner instead). When true the app
    /// must not boot its real UI: `ContentView` would run `AuthManager`
    /// bootstrap and start the chat live-events stream against the unit tests'
    /// shared `URLProtocol` mock, racing stray `GET …/stream` requests into
    /// unrelated tests (e.g. `AppIntentsTests`) and making them flaky.
    static var isHostingUnitTests: Bool {
        ProcessInfo.processInfo.environment["XCTestConfigurationFilePath"] != nil
    }

    static func applyIfNeeded() {
        if isLiveBackendEnabled {
            applyLiveBackendConfiguration()
            return
        }

        guard isEnabled else { return }

        #if canImport(UIKit)
        MainActor.assumeIsolated {
            UIView.setAnimationsEnabled(false)
        }
        #endif

        URLProtocol.registerClass(UITestBackendURLProtocol.self)
        UITestBackendURLProtocol.reset()

        KeychainHelper.delete(key: "fa_api_token")
        KeychainHelper.delete(key: "fa_refresh_token")
        KeychainHelper.save(key: "fa_api_token", string: "ui-test-api-token")
        KeychainHelper.save(key: "fa_refresh_token", string: "ui-test-refresh-token")

        UserDefaults.standard.set("https://assistant.example.test", forKey: "fa_server_url")
        UserDefaults.standard.set(
            ISO8601DateFormatter().string(from: Date().addingTimeInterval(7200)),
            forKey: "fa_token_expiry"
        )
        UserDefaults.standard.set(false, forKey: "fa_notifications_enabled")
        UserDefaults.standard.removeObject(forKey: "fa_apns_device_token")
        // Each launch decides Home from this launch's mock, not a prior test's.
        HomeAvailability.clear()
        // Nor does it send what a prior test left waiting.
        MainActor.assumeIsolated {
            SendOutbox.shared.clear()
        }

        injectSharedFileIfRequested()
    }

    /// Simulates a file "Open in Family Assistant" hand-off at cold launch:
    /// writes the named file to disk and buffers its URL in `OpenURLCenter`,
    /// exactly where the scene delegate would put a real
    /// `UIOpenURLContext`-delivered document before the UI exists. Everything
    /// downstream (dispatch → SharedAttachmentInbox import → chat navigation →
    /// draft upload) runs the production code path.
    private static func injectSharedFileIfRequested() {
        guard let filename = ProcessInfo.processInfo.environment["FAMILY_ASSISTANT_UITEST_SHARED_FILE"] else {
            return
        }
        let fileURL = FileManager.default.temporaryDirectory
            .appendingPathComponent("UITestSharedFiles", isDirectory: true)
            .appendingPathComponent(filename)
        do {
            try FileManager.default.createDirectory(
                at: fileURL.deletingLastPathComponent(),
                withIntermediateDirectories: true
            )
            try Data("shared file for UI tests".utf8).write(to: fileURL)
        } catch {
            fatalError("Could not stage UI-test shared file: \(error)")
        }
        // `FamilyAssistantApp.init` runs on the main thread before any scene
        // connects, so this mirrors a cold-launch URL delivery.
        MainActor.assumeIsolated {
            OpenURLCenter.shared.receive([fileURL])
        }
    }

    private static func applyLiveBackendConfiguration() {
        let environment = ProcessInfo.processInfo.environment
        let serverURL = environment["FAMILY_ASSISTANT_LIVE_SERVER_URL"]
            ?? "https://family-assistant-dev.andrewgarrett.dev"
        let apiToken = environment["FAMILY_ASSISTANT_LIVE_API_TOKEN"] ?? "live-ui-test-token"

        KeychainHelper.delete(key: "fa_api_token")
        KeychainHelper.delete(key: "fa_refresh_token")
        KeychainHelper.save(key: "fa_api_token", string: apiToken)

        UserDefaults.standard.set(serverURL, forKey: "fa_server_url")
        UserDefaults.standard.set(
            ISO8601DateFormatter().string(from: Date().addingTimeInterval(7200)),
            forKey: "fa_token_expiry"
        )
        UserDefaults.standard.set(false, forKey: "fa_notifications_enabled")
        UserDefaults.standard.removeObject(forKey: "fa_apns_device_token")
    }
}

/// Scriptable stream behavior for the always-on live-updates endpoints (the
/// per-conversation follow stream and the account-global activity stream),
/// selected via `FAMILY_ASSISTANT_UITEST_STREAM_BEHAVIOR`. Absent the env var the
/// backend keeps its default whole-body-then-finish delivery, so the existing
/// send/history flows are unaffected.
private enum UITestStreamBehavior {
    /// Deliver the initial SSE frames, then hold the connection open (never
    /// finish) so both live channels stay `connected` — the presentation reaches
    /// `.live` and the indicator disappears.
    case hang
    /// Deliver `count` SSE frames on the FIRST follow connect, then inject a
    /// connection-loss error mid-stream. Subsequent connects hang open, so the
    /// coordinator's reconnect loop recovers to `.live`.
    case dropAfterN(count: Int)
    /// Return 503 for the first `count` requests to the target streaming
    /// endpoint, then hang open — exercising the reconnect-backoff recovery.
    case burst503(count: Int)

    static func fromEnvironment() -> UITestStreamBehavior? {
        let environment = ProcessInfo.processInfo.environment
        switch environment["FAMILY_ASSISTANT_UITEST_STREAM_BEHAVIOR"] {
        case "hang":
            return .hang
        case "dropAfterN":
            let count = environment["FAMILY_ASSISTANT_UITEST_STREAM_DROP_AFTER"].flatMap(Int.init) ?? 2
            return .dropAfterN(count: count)
        case "503burst":
            let count = environment["FAMILY_ASSISTANT_UITEST_503_BURST_COUNT"].flatMap(Int.init) ?? 2
            return .burst503(count: count)
        default:
            return nil
        }
    }
}

/// Holds a request open on a background thread until `stopLoading` cancels it,
/// mirroring the unit backend's `HangingStream` but self-contained in the app
/// target. A generous bound frees the worker if a test tears down without the
/// runner cancelling the request.
private final class UITestHangingStream: @unchecked Sendable {
    private let semaphore = DispatchSemaphore(value: 0)

    func cancel() {
        semaphore.signal()
    }

    func awaitCancellation() {
        _ = semaphore.wait(timeout: .now() + 60)
    }
}

private final class UITestBackendURLProtocol: URLProtocol {
    private static let lock = NSLock()
    private static var notes: [String: UITestNote] = [:]
    private static var chatMessages: [String: [UITestChatMessage]] = [:]
    // Reply text + client turn_id captured at POST /turns time so the
    // follow-up GET stream can replay them (mirrors the production two-step
    // resumable-streaming flow).
    private static var pendingChatReplies: [String: String] = [:]
    private static var pendingChatTurnIDs: [String: String] = [:]

    // Scriptable-stream bookkeeping (all lock-guarded): the selected behavior,
    // per-endpoint request tallies for `503burst` and `dropAfterN`, and the
    // activity-stream connect count that gates the "row added while backgrounded"
    // reveal (the second connect is the foreground resync's, after bootstrap's).
    private static var streamBehavior: UITestStreamBehavior?
    private static var followConnectCount = 0
    private static var activityConnectCount = 0
    private static var burst503Count = 0
    private static var failedProfileLoads = 0
    // Threads the user marked done, and threads they have read, this launch.
    private static var markedDoneThreadIDs: Set<String> = []
    private static var readThreadIDs: Set<String> = []
    // Threads the user started this launch, newest first.
    private static var startedThreads: [UITestThreadSummary] = []
    private static var pendingConfirmations: [ChatPendingConfirmation] = []

    private let stopLock = NSLock()
    private var stopped = false
    private var activeHangingStream: UITestHangingStream?

    static func reset() {
        lock.withLock {
            streamBehavior = UITestStreamBehavior.fromEnvironment()
            followConnectCount = 0
            activityConnectCount = 0
            burst503Count = 0
            pendingConfirmations = seededPendingConfirmationsFromEnvironment()
            notes = [
                "Shopping": UITestNote(
                    title: "Shopping",
                    content: "Buy milk and apples",
                    includeInPrompt: true,
                    attachmentIds: [],
                    visibilityLabels: ["family"],
                    isSkill: false,
                    skillName: nil,
                    skillDescription: nil
                ),
                "School Pickup": UITestNote(
                    title: "School Pickup",
                    content: "Pickup is at 3:15 by the north gate.",
                    includeInPrompt: false,
                    attachmentIds: ["calendar"],
                    visibilityLabels: ["parents"],
                    isSkill: false,
                    skillName: nil,
                    skillDescription: nil
                ),
            ]
            chatMessages = [
                "web_conv_seed": [
                    UITestChatMessage(
                        internalID: 1,
                        role: "user",
                        content: "What is on the list?",
                        timestamp: "2026-06-08T12:00:00Z",
                        toolCalls: nil,
                        toolCallID: nil,
                        attachments: nil,
                        turnID: "turn_seed"
                    ),
                    UITestChatMessage(
                        internalID: 2,
                        role: "assistant",
                        content: "Milk and apples.",
                        timestamp: "2026-06-08T12:00:01Z",
                        toolCalls: nil,
                        toolCallID: nil,
                        attachments: nil,
                        turnID: "turn_seed"
                    ),
                ],
                // Repro/verify harness for the chat-thread layout watchdog crash:
                // a long thread whose assistant turns are markdown-heavy (nested
                // lists, a wide table, a code block). Launch with --ui-testing,
                // open this conversation, and confirm it scrolls smoothly and shows
                // a "Load earlier messages" control rather than hanging. See
                // docs/design/ios-chat-layout-watchdog-crash.md.
                "web_conv_large": largeMarkdownThread(),
                // Repro for the scene-update watchdog hang on build 23
                // (scratch/FamilyAssistant-2026-06-27-192549.ips): a tool-using
                // turn whose (always-visible) assistant answer is a very large
                // markdown document. Sending a follow-up re-lays out that bubble's
                // unbounded block tree on the main thread and overruns the 10s
                // budget. (A collapsed tool group is NOT laid out, so the large
                // result is incidental; the visible answer is what hangs.) See
                // docs/design/ios-chat-layout-watchdog-crash.md.
                "web_conv_tool_heavy": toolHeavyThread(),
            ]
            pendingChatReplies = [:]
            pendingChatTurnIDs = [:]
            markedDoneThreadIDs = []
            readThreadIDs = []
            startedThreads = []
            if threadsEnabled {
                chatMessages.merge(UITestThreadsFixture.conversations) { current, _ in current }
            }
        }
    }

    /// Threads are on only when a test asks for them, so every other test sees
    /// the server it always has: no Home, and the conversation list.
    /// Fails the first `FAMILY_ASSISTANT_UITEST_PROFILE_FAILURES` profile
    /// loads, as a server that timed out at launch would.
    private static func shouldFailProfileLoad() -> Bool {
        let failures = ProcessInfo.processInfo.environment["FAMILY_ASSISTANT_UITEST_PROFILE_FAILURES"]
            .flatMap(Int.init) ?? 0
        return lock.withLock {
            guard failedProfileLoads < failures else {
                return false
            }
            failedProfileLoads += 1
            return true
        }
    }

    private static var threadsEnabled: Bool {
        ProcessInfo.processInfo.environment["FAMILY_ASSISTANT_UITEST_THREADS"] == "1"
    }

    /// The fixture's threads as this launch has left them: marked done by the
    /// user, or read.
    private static func currentThreads() -> [UITestThreadSummary] {
        let (done, read, started) = lock.withLock { (markedDoneThreadIDs, readThreadIDs, startedThreads) }
        return (started + UITestThreadsFixture.threads).map { thread in
            var thread = thread
            if done.contains(thread.conversationID) {
                thread.state = "done"
                thread.closedBy = "user"
                thread.closedAt = "2026-06-08T10:00:00Z"
                thread.echoMessageID = nil
            }
            if read.contains(thread.conversationID) {
                thread.unreadCount = 0
            }
            return thread
        }
    }

    /// `POST /api/v1/chat/home/threads/{id}/done` and
    /// `POST /api/v1/chat/conversations/{id}/read`.
    private static func threadAction(for request: URLRequest) -> UITestResponse? {
        guard threadsEnabled, request.httpMethod == "POST", let path = request.url?.path else {
            return nil
        }
        let components = path.split(separator: "/").map(String.init)
        if path == "/api/v1/chat/home/threads" {
            return startThread(from: request)
        }
        if components.count == 7, path.hasPrefix("/api/v1/chat/home/threads/"), components[6] == "moved-turns" {
            return moveTurn(from: request, into: components[5])
        }
        if components.count == 7, path.hasPrefix("/api/v1/chat/home/threads/"), components[6] == "done" {
            let conversationID = components[5]
            _ = lock.withLock { markedDoneThreadIDs.insert(conversationID) }
            guard let closed = currentThreads().first(where: { $0.conversationID == conversationID }) else {
                return .json(#"{"detail":"Not Found"}"#, statusCode: 404)
            }
            return encode(closed)
        }
        if components.count == 6, path.hasPrefix("/api/v1/chat/conversations/"), components[5] == "read" {
            let conversationID = components[4]
            _ = lock.withLock { readThreadIDs.insert(conversationID) }
            return encode(UITestMarkReadResponse(conversationID: conversationID, unreadCount: 0))
        }
        return nil
    }

    /// `PUT` and `DELETE /api/v1/chat/conversations/{id}/turns/{turn}/feedback`:
    /// the rating is kept on every row of the turn, as the messages route
    /// reports it.
    private static func turnFeedback(for request: URLRequest) -> UITestResponse? {
        guard let path = request.url?.path, path.hasPrefix("/api/v1/chat/conversations/") else {
            return nil
        }
        let components = path.split(separator: "/").map(String.init)
        guard components.count == 8, components[5] == "turns", components[7] == "feedback" else {
            return nil
        }
        let conversationID = components[4]
        let turnID = components[6]
        let rating: String?
        switch request.httpMethod {
        case "PUT":
            guard let body = try? JSONDecoder().decode(UITestTurnFeedbackRequest.self, from: request.bodyData) else {
                return .json(#"{"detail":"Invalid feedback payload."}"#, statusCode: 422)
            }
            rating = body.rating
        case "DELETE":
            rating = nil
        default:
            return nil
        }
        let found = lock.withLock { () -> Bool in
            guard var rows = chatMessages[conversationID],
                  rows.contains(where: { $0.turnID == turnID && $0.role == "assistant" })
            else {
                return false
            }
            for index in rows.indices where rows[index].turnID == turnID {
                rows[index].feedback = rating
            }
            chatMessages[conversationID] = rows
            return true
        }
        guard found else {
            return .json(#"{"detail":"Not Found"}"#, statusCode: 404)
        }
        guard let rating else {
            return .json("", statusCode: 204)
        }
        return .json(#"{"turn_id":"\#(turnID)","rating":"\#(rating)","comment":null}"#)
    }

    /// The profiles Home's turns may enter, as the profile list reports them.
    private static let householdContextProfileIDs: Set<String> = ["default_assistant", "research"]

    /// `POST /api/v1/chat/home/threads`: the thread is named after the
    /// request's turn id, so a retry returns the thread it already started.
    /// The opening turn is answered at once.
    private static func startThread(from request: URLRequest) -> UITestResponse {
        guard let body = try? JSONDecoder().decode(UITestStartThreadRequest.self, from: request.bodyData) else {
            return .json(#"{"detail":"Invalid thread payload."}"#, statusCode: 400)
        }
        let conversationID = "web_conv_thread_\(body.turnID.prefix(8).lowercased())"
        if let existing = currentThreads().first(where: { $0.conversationID == conversationID }) {
            return encode(UITestStartThreadResponse(thread: existing, turn: nil))
        }
        let trimmed = body.prompt?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let prompt: String? = trimmed.isEmpty ? nil : trimmed
        let carriesContext = body.anchorMessageID != nil && body.includeContext
        guard prompt != nil || carriesContext else {
            return .json(#"{"detail":"A thread needs an opening message."}"#, statusCode: 422)
        }
        if carriesContext, !householdContextProfileIDs.contains(body.profileID) {
            return .json(
                #"{"detail":"Profile '\#(body.profileID)' does not receive household context, so Home conversation can't be carried into it. Continue without context, or choose another profile."}"#,
                statusCode: 409
            )
        }
        let reply = prompt.map { "Native reply to \($0)" }
        let thread = UITestThreadSummary(
            conversationID: conversationID,
            homeConversationID: UITestThreadsFixture.homeID,
            title: prompt.map { String($0.prefix(60)) } ?? "Continued from Home",
            profileID: body.profileID,
            state: "waiting",
            sourceToolCallID: nil,
            seedRequest: nil,
            preview: reply,
            createdAt: "2026-06-08T10:00:00Z",
            updatedAt: "2026-06-08T10:00:01Z",
            anchorMessageID: body.anchorMessageID,
            // As the server reports it: a question asked without an anchor is
            // one exchange, which Home shows answered in place.
            oneShot: body.anchorMessageID == nil && prompt != nil,
            question: body.anchorMessageID == nil ? prompt : nil,
            previewRole: reply == nil ? nil : "assistant"
        )
        lock.withLock {
            var messages: [UITestChatMessage] = []
            let home = chatMessages[UITestThreadsFixture.homeID] ?? []
            if carriesContext, let anchor = body.anchorMessageID,
               let turnID = home.first(where: { $0.internalID == anchor })?.turnID {
                messages = home
                    .filter { $0.turnID == turnID }
                    .enumerated()
                    .map { index, row in row.copied(internalID: index + 1, timestamp: "2026-06-08T10:00:00Z") }
            }
            if let prompt, let reply {
                let nextID = messages.count + 1
                messages.append(UITestChatMessage(
                    internalID: nextID,
                    role: "user",
                    content: prompt,
                    timestamp: "2026-06-08T10:00:00Z",
                    toolCalls: nil,
                    toolCallID: nil,
                    attachments: nil,
                    turnID: body.turnID
                ))
                messages.append(UITestChatMessage(
                    internalID: nextID + 1,
                    role: "assistant",
                    content: reply,
                    timestamp: "2026-06-08T10:00:01Z",
                    toolCalls: nil,
                    toolCallID: nil,
                    attachments: nil,
                    turnID: body.turnID
                ))
            }
            chatMessages[conversationID] = messages
            if thread.oneShot {
                // Home keeps a marker where the question was asked.
                var home = chatMessages[UITestThreadsFixture.homeID] ?? []
                home.append(UITestChatMessage(
                    internalID: (home.map(\.internalID).max() ?? 0) + 1,
                    role: "assistant",
                    content: "(The user started a thread.)",
                    timestamp: "2026-06-08T10:00:00Z",
                    toolCalls: nil,
                    toolCallID: nil,
                    attachments: nil,
                    startedThread: conversationID
                ))
                chatMessages[UITestThreadsFixture.homeID] = home
            }
            startedThreads.insert(thread, at: 0)
        }
        return encode(UITestStartThreadResponse(
            thread: thread,
            turn: prompt == nil
                ? nil
                : UITestChatTurnResponse(turnID: body.turnID, conversationID: conversationID, firstSeq: 0)
        ))
    }

    /// `POST /api/v1/chat/home/threads/{id}/moved-turns`: the Home turn's
    /// rows move to the thread, and Home keeps a marker under the turn's id.
    private static func moveTurn(from request: URLRequest, into conversationID: String) -> UITestResponse {
        guard let body = try? JSONDecoder().decode(UITestMoveTurnRequest.self, from: request.bodyData) else {
            return .json(#"{"detail":"Invalid move payload."}"#, statusCode: 400)
        }
        guard let thread = currentThreads().first(where: { $0.conversationID == conversationID }) else {
            return .json(#"{"detail":"Not Found"}"#, statusCode: 404)
        }
        guard householdContextProfileIDs.contains(thread.profileID) else {
            return .json(
                #"{"detail":"This thread runs on '\#(thread.profileID)', which does not receive household context, so a Home turn can't be moved into it."}"#,
                statusCode: 409
            )
        }
        let moved = lock.withLock { () -> (marker: Int, ids: [Int])? in
            let home = chatMessages[UITestThreadsFixture.homeID] ?? []
            guard let turnID = home.first(where: { $0.internalID == body.messageID })?.turnID else {
                return nil
            }
            var destination = chatMessages[conversationID] ?? []
            let firstID = (destination.map(\.internalID).max() ?? 0) + 1
            let copies = home.filter { $0.turnID == turnID }.enumerated().map { index, row in
                row.copied(internalID: firstID + index, timestamp: "2026-06-08T10:30:0\(min(index, 9))Z")
            }
            destination.append(contentsOf: copies)
            chatMessages[conversationID] = destination
            let markerID = (home.map(\.internalID).max() ?? 0) + 1
            var remaining = home.filter { $0.turnID != turnID }
            remaining.append(UITestChatMessage(
                internalID: markerID,
                role: "assistant",
                content: "(The user moved an exchange from here into one of their threads.)",
                timestamp: "2026-06-08T10:30:00Z",
                toolCalls: nil,
                toolCallID: nil,
                attachments: nil,
                turnID: turnID,
                movedToThread: conversationID
            ))
            chatMessages[UITestThreadsFixture.homeID] = remaining
            return (markerID, copies.map(\.internalID))
        }
        guard let moved else {
            return .json(#"{"detail":"This message is not part of a turn that can be carried."}"#, statusCode: 409)
        }
        return encode(UITestMoveTurnResponse(
            thread: thread,
            markerMessageID: moved.marker,
            movedMessageIDs: moved.ids
        ))
    }


    override class func canInit(with request: URLRequest) -> Bool {
        request.url?.host == "assistant.example.test"
    }

    override class func canonicalRequest(for request: URLRequest) -> URLRequest {
        request
    }

    override func startLoading() {
        let response = Self.response(for: request)
        client?.urlProtocol(self, didReceive: response.httpResponse(for: request), cacheStoragePolicy: .notAllowed)

        if response.holdsConnectionOpen {
            if !response.data.isEmpty {
                client?.urlProtocol(self, didLoad: response.data)
            }
            let controller = UITestHangingStream()
            stopLock.withLock { activeHangingStream = controller }
            // Resolve on a background thread (not the loader thread) so other
            // concurrent mock requests aren't starved while this stream is held.
            DispatchQueue.global().async { [weak self] in
                controller.awaitCancellation()
                guard let self, !self.stopLock.withLock({ self.stopped }) else {
                    return
                }
                self.client?.urlProtocol(self, didFailWithError: URLError(.cancelled))
            }
            return
        }

        client?.urlProtocol(self, didLoad: response.data)
        if response.dropsConnectionAfterData {
            client?.urlProtocol(self, didFailWithError: URLError(.networkConnectionLost))
        } else {
            client?.urlProtocolDidFinishLoading(self)
        }
    }

    override func stopLoading() {
        stopLock.withLock { stopped = true }
        activeHangingStream?.cancel()
    }

    private static func response(for request: URLRequest) -> UITestResponse {
        guard request.value(forHTTPHeaderField: "Authorization") == "Bearer ui-test-api-token"
            || request.url?.path.hasPrefix("/api/auth/") == true
        else {
            return .json(#"{"detail":"missing auth"}"#, statusCode: 401)
        }

        switch (request.httpMethod ?? "GET", request.url?.path ?? "") {
        case ("POST", "/api/auth/token-session"):
            return .json("{}", headers: ["Set-Cookie": "session=ui-test; Path=/; HttpOnly"])
        case ("POST", "/api/auth/refresh"):
            return .json(
                #"{"api_token":"ui-test-api-token","refresh_token":"ui-test-refresh-token","expires_in":7200}"#
            )
        case ("POST", "/api/auth/logout"):
            return .json("{}")
        case ("GET", "/api/v1/profiles"):
            if shouldFailProfileLoad() {
                return .json(#"{"detail":"unavailable"}"#, statusCode: 500)
            }
            return .json(
                """
                {
                  "profiles": [
                    {
                      "id": "default_assistant",
                      "description": "Default assistant",
                      "llm_model": "ui-test-model",
                      "available_tools": ["notes", "calendar"],
                      "enabled_mcp_servers": [],
                      "delegation_only": false,
                      "receives_household_context": true
                    },
                    {
                      "id": "research",
                      "description": "Research profile",
                      "llm_model": "ui-test-research",
                      "available_tools": ["search"],
                      "enabled_mcp_servers": [],
                      "delegation_only": false,
                      "receives_household_context": true
                    },
                    {
                      "id": "browser_profile",
                      "description": "Browser profile",
                      "llm_model": "ui-test-browser",
                      "available_tools": [],
                      "enabled_mcp_servers": [],
                      "delegation_only": false,
                      "user_selectable": false,
                      "receives_household_context": false
                    }
                  ],
                  "default_profile_id": "default_assistant"
                }
                """
            )
        case ("GET", "/api/v1/chat/conversations"):
            var summaries = chatConversationSummaries()
            if request.url?.query?.contains("kind=ordinary") == true {
                summaries.removeAll { UITestThreadsFixture.nonOrdinaryIDs.contains($0.conversationID) }
            }
            return encode(UITestConversationListResponse(conversations: summaries, count: summaries.count))
        case ("GET", "/api/v1/chat/home"):
            guard threadsEnabled else {
                return .json(#"{"detail":"Not Found"}"#, statusCode: 404)
            }
            return .json(#"{"enabled":true,"conversation_id":"\#(UITestThreadsFixture.homeID)"}"#)
        case ("GET", "/api/v1/chat/home/threads"):
            guard threadsEnabled else {
                return .json(#"{"detail":"Not Found"}"#, statusCode: 404)
            }
            return encode(UITestHomeThreadsResponse(
                homeConversationID: UITestThreadsFixture.homeID,
                threads: currentThreads()
            ))
        case ("GET", "/api/v1/chat/confirmations/pending"):
            let confirmations = lock.withLock { pendingConfirmations }
            return encodeChatJSON(UITestPendingConfirmationsResponse(confirmations: confirmations))
        case ("POST", "/api/v1/chat/confirm_tool"):
            return handleConfirmTool(from: request)
        case ("GET", "/api/v1/chat/activity/stream"):
            return activityStreamResponse()
        case ("POST", "/api/v1/chat/turns"):
            return startChatTurn(from: request)
        case ("POST", "/api/attachments/upload"):
            return attachmentUploadResponse(from: request)
        case ("GET", "/api/notes"), ("GET", "/api/notes/"):
            return encode(lock.withLock { notes.values.sorted { $0.title < $1.title } })
        case ("POST", "/api/notes"), ("POST", "/api/notes/"):
            return saveNote(from: request)
        default:
            if let feedback = turnFeedback(for: request) {
                return feedback
            }
            if let action = threadAction(for: request) {
                return action
            }
            if request.httpMethod == "GET", shareConversationID(from: request) != nil {
                return .json(#"{"active":false}"#)
            }
            if request.httpMethod == "GET",
               let path = request.url?.path,
               path.hasPrefix("/api/v1/chat/conversations/"),
               path.hasSuffix("/pending-delegations") {
                return .json(#"{"conversation_id":"","delegations":[]}"#)
            }
            if request.httpMethod == "GET", let conversationID = streamConversationID(from: request) {
                return chatStreamResponse(conversationID: conversationID)
            }
            if request.httpMethod == "GET", let conversationID = conversationID(from: request) {
                let messages = lock.withLock { chatMessages[conversationID] ?? [] }
                var response = UITestConversationMessagesResponse(
                    conversationID: conversationID,
                    messages: messages,
                    count: messages.count,
                    totalMessages: messages.count,
                    hasMoreBefore: false,
                    hasMoreAfter: false
                )
                if threadsEnabled, request.url?.query?.contains("include_conversation_profile=true") == true {
                    let thread = currentThreads().first { $0.conversationID == conversationID }
                    response.thread = thread
                    response.latestUserProfileID = thread?.profileID ?? "default_assistant"
                    response.conversationKind = thread != nil
                        ? "thread"
                        : conversationID == UITestThreadsFixture.homeID ? "home" : "conversation"
                }
                return encode(response)
            }
            if (request.httpMethod ?? "GET") == "GET", let title = noteTitle(from: request) {
                guard let note = lock.withLock({ notes[title] }) else {
                    return .json(#"{"detail":"Note not found."}"#, statusCode: 404)
                }
                return encode(note)
            }
            if request.httpMethod == "DELETE", let title = noteTitle(from: request) {
                lock.withLock {
                    _ = notes.removeValue(forKey: title)
                }
                return .json("{}")
            }
            return .json(#"{"detail":"Unhandled UI test route."}"#, statusCode: 404)
        }
    }

    /// Echoes the uploaded file's multipart filename and content type back so
    /// tests can assert on the specific attachment they added.
    private static func attachmentUploadResponse(from request: URLRequest) -> UITestResponse {
        let body = String(data: request.bodyData, encoding: .isoLatin1) ?? ""
        let filename = firstMatch(of: #"filename="([^"]+)""#, in: body) ?? "uploaded-file"
        let contentType = firstMatch(of: #"Content-Type: (\S+)"#, in: body) ?? "application/octet-stream"
        return encode(UITestUploadResponse(
            attachmentID: "44444444-4444-4444-4444-444444444444",
            filename: filename,
            contentType: contentType,
            size: request.bodyData.count,
            url: "/api/attachments/44444444-4444-4444-4444-444444444444"
        ))
    }

    private static func firstMatch(of pattern: String, in text: String) -> String? {
        guard let regex = try? NSRegularExpression(pattern: pattern),
              let match = regex.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)),
              let range = Range(match.range(at: 1), in: text)
        else {
            return nil
        }
        return String(text[range])
    }

    private static func startChatTurn(from request: URLRequest) -> UITestResponse {
        do {
            let body = try JSONDecoder().decode(UITestChatStreamRequest.self, from: request.bodyData)
            let conversationID = body.conversationID
            let reply = "Native reply to \(body.prompt)"
            lock.withLock {
                var messages = chatMessages[conversationID] ?? []
                let nextID = (messages.map(\.internalID).max() ?? 0) + 1
                messages.append(UITestChatMessage(
                    internalID: nextID,
                    role: "user",
                    content: body.prompt,
                    timestamp: "2026-06-08T12:00:02Z",
                    toolCalls: nil,
                    toolCallID: nil,
                    attachments: nil
                ))
                messages.append(UITestChatMessage(
                    internalID: nextID + 1,
                    role: "assistant",
                    content: reply,
                    timestamp: "2026-06-08T12:00:03Z",
                    toolCalls: [
                        UITestToolCall(
                            id: "call-ui-test",
                            type: "function",
                            function: UITestToolFunction(
                                name: "search_notes",
                                arguments: #"{"query":"shopping"}"#
                            ),
                            display: searchNotesDisplay
                        ),
                    ],
                    toolCallID: nil,
                    attachments: [
                        UITestAttachment(
                            attachmentID: "33333333-3333-3333-3333-333333333333",
                            name: "reply.md",
                            contentURL: "/api/attachments/33333333-3333-3333-3333-333333333333",
                            mimeType: "text/markdown",
                            size: 20
                        ),
                    ]
                ))
                messages.append(UITestChatMessage(
                    internalID: nextID + 2,
                    role: "tool",
                    content: "Found shopping note",
                    timestamp: "2026-06-08T12:00:03Z",
                    toolCalls: nil,
                    toolCallID: "call-ui-test",
                    attachments: nil
                ))
                chatMessages[conversationID] = messages
                pendingChatReplies[conversationID] = reply
                pendingChatTurnIDs[conversationID] = body.turnID
            }
            return encode(UITestChatTurnResponse(
                turnID: body.turnID,
                conversationID: conversationID,
                firstSeq: 0
            ))
        } catch {
            return .json(#"{"detail":"Invalid chat payload."}"#, statusCode: 400)
        }
    }

    private static func chatStreamResponse(conversationID: String) -> UITestResponse {
        if let behavior = lock.withLock({ streamBehavior }) {
            return scriptedFollowStreamResponse(behavior: behavior)
        }
        return defaultChatStreamResponse(conversationID: conversationID)
    }

    /// The always-on follow stream under a scripted behavior. `hang` connects and
    /// stays open (follow health `connected`); `dropAfterN` drops the FIRST
    /// connect after delivering N heartbeat frames, then hangs subsequent connects
    /// so the reconnect loop recovers; `503burst` fails the first K connects.
    private static func scriptedFollowStreamResponse(behavior: UITestStreamBehavior) -> UITestResponse {
        let connectIndex = lock.withLock { () -> Int in
            followConnectCount += 1
            return followConnectCount
        }
        switch behavior {
        case .hang:
            return .hangingStream(sseHeartbeats(1))
        case let .dropAfterN(count):
            if connectIndex == 1 {
                return .droppedStream(sseHeartbeats(count))
            }
            return .hangingStream(sseHeartbeats(1))
        case let .burst503(count):
            if connectIndex <= count {
                return .json(#"{"detail":"temporarily unavailable"}"#, statusCode: 503)
            }
            return .hangingStream(sseHeartbeats(1))
        }
    }

    /// The account-global activity stream. Default (no scripted behavior) keeps
    /// the connection open with no events; under a scripted behavior it obeys the
    /// same hang / 503-burst shape so the activity channel reaches `connected`
    /// (needed for `.live`).
    private static func activityStreamResponse() -> UITestResponse {
        let connectIndex = lock.withLock { () -> Int in
            activityConnectCount += 1
            return activityConnectCount
        }
        if case let .burst503(count) = lock.withLock({ streamBehavior }), connectIndex <= count {
            return .json(#"{"detail":"temporarily unavailable"}"#, statusCode: 503)
        }
        return .hangingStream("")
    }

    /// One or more SSE comment frames — valid heartbeats the client parses and
    /// ignores, letting a scripted stream deliver a bounded number of frames
    /// before it hangs or drops without emitting spurious turn content.
    private static func sseHeartbeats(_ count: Int) -> String {
        guard count > 0 else {
            return ""
        }
        return String(repeating: ": heartbeat\n\n", count: count)
    }

    private static func defaultChatStreamResponse(conversationID: String) -> UITestResponse {
        let (reply, turnID) = lock.withLock {
            (pendingChatReplies[conversationID] ?? "Native reply",
             pendingChatTurnIDs[conversationID] ?? "mock-turn")
        }
        let escapedReply = reply.replacingOccurrences(of: "\"", with: "\\\"")
        // Stamp every event with the real (client-supplied) turn_id so the
        // native client's send-and-watch turn filter accepts them.
        return .json(
            """
            event: turn_started
            data: {"turn_id":"\(turnID)","seq":0}

            event: text
            data: {"turn_id":"\(turnID)","content":"\(escapedReply)"}

            event: tool_call
            data: {"turn_id":"\(turnID)","tool_call":{"id":"call-ui-test","type":"function","function":{"name":"search_notes","arguments":"{\\"query\\":\\"shopping\\"}"},"display":{"active":"Searching notes for “shopping”","done":"Searched notes for “shopping”","changes":false}}}

            event: tool_result
            data: {"turn_id":"\(turnID)","tool_call_id":"call-ui-test","result":"Found shopping note"}

            event: turn_ended
            data: {"turn_id":"\(turnID)","status":"complete"}

            """,
            headers: ["Content-Type": "text/event-stream"]
        )
    }

    private static func streamConversationID(from request: URLRequest) -> String? {
        guard let url = request.url,
              let path = URLComponents(url: url, resolvingAgainstBaseURL: false)?.percentEncodedPath,
              path.hasPrefix("/api/v1/chat/conversations/"),
              path.hasSuffix("/stream")
        else {
            return nil
        }
        let withoutPrefix = String(path.dropFirst("/api/v1/chat/conversations/".count))
        let encodedID = String(withoutPrefix.dropLast("/stream".count))
        return encodedID.removingPercentEncoding
    }

    private static func saveNote(from request: URLRequest) -> UITestResponse {
        do {
            let body = try JSONDecoder().decode(UITestNoteSaveRequest.self, from: request.bodyData)
            let originalTitle = body.originalTitle ?? body.title
            lock.withLock {
                let existing = notes[originalTitle]
                notes.removeValue(forKey: originalTitle)
                notes[body.title] = UITestNote(
                    title: body.title,
                    content: body.content,
                    includeInPrompt: body.includeInPrompt,
                    attachmentIds: body.attachmentIds.isEmpty ? existing?.attachmentIds ?? [] : body.attachmentIds,
                    visibilityLabels: body.visibilityLabels.isEmpty ? existing?.visibilityLabels ?? [] : body.visibilityLabels,
                    isSkill: existing?.isSkill ?? false,
                    skillName: existing?.skillName,
                    skillDescription: existing?.skillDescription
                )
            }
            return .json("{}")
        } catch {
            return .json(#"{"detail":"Invalid note payload."}"#, statusCode: 400)
        }
    }

    private static func noteTitle(from request: URLRequest) -> String? {
        guard let url = request.url,
              let path = URLComponents(url: url, resolvingAgainstBaseURL: false)?.percentEncodedPath,
              path.hasPrefix("/api/notes/")
        else {
            return nil
        }
        let encodedTitle = String(path.dropFirst("/api/notes/".count))
        return encodedTitle.removingPercentEncoding
    }

    private static func conversationID(from request: URLRequest) -> String? {
        guard let url = request.url,
              let path = URLComponents(url: url, resolvingAgainstBaseURL: false)?.percentEncodedPath,
              path.hasPrefix("/api/v1/chat/conversations/"),
              path.hasSuffix("/messages")
        else {
            return nil
        }
        let withoutPrefix = String(path.dropFirst("/api/v1/chat/conversations/".count))
        let encodedID = String(withoutPrefix.dropLast("/messages".count))
        return encodedID.removingPercentEncoding
    }

    private static func shareConversationID(from request: URLRequest) -> String? {
        guard let url = request.url,
              let path = URLComponents(url: url, resolvingAgainstBaseURL: false)?.percentEncodedPath,
              path.hasPrefix("/api/v1/chat/conversations/"),
              path.hasSuffix("/share")
        else {
            return nil
        }
        let withoutPrefix = String(path.dropFirst("/api/v1/chat/conversations/".count))
        let encodedID = String(withoutPrefix.dropLast("/share".count))
        return encodedID.removingPercentEncoding
    }

    /// A long, markdown-heavy thread used to reproduce / verify the chat-thread
    /// layout watchdog fix. Assistant turns carry nested lists, a wide table, and
    /// a code block so the layout cost per bubble is non-trivial; the thread is
    /// long enough to exercise the rendered-message window.
    private static func largeMarkdownThread() -> [UITestChatMessage] {
        let assistantBody = """
        ## Summary for step \u{2116}

        Here is a paragraph with **bold**, _italic_, and `inline code` that wraps
        across several lines so the text engine has real work to measure.

        - First point about the topic
          - A nested detail
          - Another nested detail
            - A deeply nested detail
        - Second point about the topic

        > A block quote that also contains a list:
        > - quoted item one
        > - quoted item two

        | Column A | Column B | Column C | Column D | Column E |
        | --- | --- | --- | --- | --- |
        | alpha | beta | gamma | delta | epsilon |
        | one | two | three | four | five |

        ```swift
        let result = compute(aLongIdentifier, anotherLongArgument, thirdArgument)
        ```
        """

        var messages: [UITestChatMessage] = []
        let turns = 30
        for turn in 0..<turns {
            let base = turn * 2
            let minute = String(format: "%02d", turn % 60)
            messages.append(UITestChatMessage(
                internalID: base + 1,
                role: "user",
                content: "Question number \(turn + 1): can you explain topic \(turn + 1)?",
                timestamp: "2026-06-08T10:\(minute):00Z",
                toolCalls: nil,
                toolCallID: nil,
                attachments: nil
            ))
            messages.append(UITestChatMessage(
                internalID: base + 2,
                role: "assistant",
                content: assistantBody.replacingOccurrences(of: "\u{2116}", with: "\(turn + 1)"),
                timestamp: "2026-06-08T10:\(minute):30Z",
                toolCalls: nil,
                toolCallID: nil,
                attachments: nil
            ))
        }
        return messages
    }

    /// A tool-using turn whose (always-visible) assistant answer is a very large
    /// markdown document. Reproduces the production scene-update watchdog hang
    /// (0x8BADF00D) seen when sending a follow-up after a tool-using turn:
    /// re-laying out the bubble's unbounded block tree (thousands of `Text` nodes
    /// across headings, wrapping paragraphs, nested lists, and wide tables) under
    /// the stack layout's multi-proposal sizing overruns the main-thread budget.
    /// The tool call/result are present so the turn matches the reported trigger,
    /// but the collapsed tool group is not laid out — the visible answer is the
    /// hang.
    private static func toolHeavyThread() -> [UITestChatMessage] {
        let chunk = """
        ## Section \u{2116}

        Paragraph with **bold**, _italic_, and `inline code` that wraps across
        several lines so the text engine has real work to measure on each pass.

        - point one
          - nested detail a
          - nested detail b
        - point two

        | Col A | Col B | Col C | Col D |
        | --- | --- | --- | --- |
        | alpha | beta | gamma | delta |
        | one | two | three | four |
        """
        let largeResult = (0..<1000)
            .map { chunk.replacingOccurrences(of: "\u{2116}", with: "\($0 + 1)") }
            .joined(separator: "\n\n")
        return [
            UITestChatMessage(
                internalID: 1,
                role: "user",
                content: "Search everything and summarize.",
                timestamp: "2026-06-08T09:00:00Z",
                toolCalls: nil,
                toolCallID: nil,
                attachments: nil
            ),
            UITestChatMessage(
                internalID: 2,
                role: "assistant",
                content: "",
                timestamp: "2026-06-08T09:00:01Z",
                toolCalls: [
                    UITestToolCall(
                        id: "call-large",
                        type: "function",
                        function: UITestToolFunction(
                            name: "search_notes",
                            arguments: #"{"query":"everything"}"#
                        )
                    ),
                ],
                toolCallID: nil,
                attachments: nil
            ),
            UITestChatMessage(
                internalID: 3,
                role: "tool",
                content: "Found 3 matching notes.",
                timestamp: "2026-06-08T09:00:02Z",
                toolCalls: nil,
                toolCallID: "call-large",
                attachments: nil
            ),
            UITestChatMessage(
                internalID: 4,
                role: "assistant",
                content: largeResult + "\n\nHere is what I found.",
                timestamp: "2026-06-08T09:00:03Z",
                toolCalls: nil,
                toolCallID: nil,
                attachments: nil
            ),
            // A small final message so the open-time scroll-to-bottom lands on
            // content that is reliably visible and unique to this seeded thread
            // (the huge answer above is a tall stack item whose interior is
            // not realized in the accessibility tree once scrolled). The follow-up
            // still re-lays out the huge answer just above it, exercising the
            // watchdog scenario.
            UITestChatMessage(
                internalID: 5,
                role: "assistant",
                content: "Tool-heavy summary complete.",
                timestamp: "2026-06-08T09:00:04Z",
                toolCalls: nil,
                toolCallID: nil,
                attachments: nil
            ),
        ]
    }

    private static func chatConversationSummaries() -> [UITestConversationSummary] {
        var summaries = lock.withLock {
            chatMessages.map { conversationID, messages in
                UITestConversationSummary(
                    conversationID: conversationID,
                    lastMessage: messages.last?.content ?? "",
                    lastTimestamp: messages.last?.timestamp ?? "2026-06-08T12:00:00Z",
                    messageCount: messages.count
                )
            }
        }
        if let added = backgroundedConversationSummaryIfRevealed() {
            summaries.append(added)
        }
        return summaries.sorted { $0.lastTimestamp > $1.lastTimestamp }
    }

    /// The conversation named by `FAMILY_ASSISTANT_UITEST_BACKGROUNDED_CONVERSATION`,
    /// revealed only once the activity stream has reconnected at least twice —
    /// bootstrap connects it once, and the foreground resync re-establishes it
    /// after a background/foreground cycle. Modelling a row created server-side
    /// while the app was backgrounded that must surface on resume without a manual
    /// refresh (design §6.2).
    private static func backgroundedConversationSummaryIfRevealed() -> UITestConversationSummary? {
        guard let conversationID =
            ProcessInfo.processInfo.environment["FAMILY_ASSISTANT_UITEST_BACKGROUNDED_CONVERSATION"]
        else {
            return nil
        }
        guard lock.withLock({ activityConnectCount }) >= 2 else {
            return nil
        }
        return UITestConversationSummary(
            conversationID: conversationID,
            lastMessage: "Added while backgrounded",
            lastTimestamp: "2026-06-08T13:00:00Z",
            messageCount: 1
        )
    }

    private static func seededPendingConfirmationsFromEnvironment() -> [ChatPendingConfirmation] {
        switch ProcessInfo.processInfo.environment["FAMILY_ASSISTANT_UITEST_PENDING_CONFIRMATION"] {
        case "compact":
            return [
                ChatPendingConfirmation(
                    requestID: "req_compact",
                    toolName: "toggle_light",
                    toolCallID: "call_req_compact",
                    confirmationPrompt: "Turn on the kitchen light?",
                    args: ["entity_id": .string("light.kitchen")],
                    createdAt: nil,
                    expiresAt: nil,
                    timeoutSeconds: 300,
                    timeRemainingSeconds: 240
                ),
            ]
        case "long_args":
            let paragraphs = (1...24).map { index in
                "Paragraph \(index): Review this detailed argument value line before approving the tool call."
            }.joined(separator: "\n\n")
            return [
                ChatPendingConfirmation(
                    requestID: "req_long_args",
                    toolName: "send_email",
                    toolCallID: "call_req_long_args",
                    confirmationPrompt: "Send this email with the arguments below?",
                    args: [
                        "to": .string("school@example.test"),
                        "subject": .string("Tomorrow's pickup plan"),
                        "body": .string(paragraphs),
                        "z_footer": .string("BOTTOM_OF_ARGUMENT_VALUE_MARKER"),
                    ],
                    createdAt: nil,
                    expiresAt: nil,
                    timeoutSeconds: 300,
                    timeRemainingSeconds: 290
                ),
            ]
        default:
            return []
        }
    }

    private static func handleConfirmTool(from request: URLRequest) -> UITestResponse {
        if let payload = try? JSONDecoder().decode(UITestConfirmToolRequest.self, from: request.bodyData) {
            lock.withLock {
                pendingConfirmations.removeAll { $0.requestID == payload.requestID }
            }
        }
        return .json(#"{"success":true}"#)
    }

    private static func encodeChatJSON<T: Encodable>(_ value: T) -> UITestResponse {
        do {
            return UITestResponse(
                statusCode: 200,
                data: try JSONEncoder.chatEncoder.encode(value),
                headers: ["Content-Type": "application/json"]
            )
        } catch {
            return .json(#"{"detail":"Failed to encode response."}"#, statusCode: 500)
        }
    }

    private static func encode<T: Encodable>(_ value: T) -> UITestResponse {
        do {
            return UITestResponse(
                statusCode: 200,
                data: try JSONEncoder().encode(value),
                headers: ["Content-Type": "application/json"]
            )
        } catch {
            return .json(#"{"detail":"Failed to encode response."}"#, statusCode: 500)
        }
    }
}

private struct UITestPendingConfirmationsResponse: Encodable {
    let confirmations: [ChatPendingConfirmation]
}

private struct UITestConfirmToolRequest: Decodable {
    let requestID: String

    enum CodingKeys: String, CodingKey {
        case requestID = "request_id"
    }
}

private struct UITestNote: Codable {
    let title: String
    let content: String
    let includeInPrompt: Bool
    let attachmentIds: [String]
    let visibilityLabels: [String]
    let isSkill: Bool
    let skillName: String?
    let skillDescription: String?

    enum CodingKeys: String, CodingKey {
        case title
        case content
        case includeInPrompt = "include_in_prompt"
        case attachmentIds = "attachment_ids"
        case visibilityLabels = "visibility_labels"
        case isSkill = "is_skill"
        case skillName = "skill_name"
        case skillDescription = "skill_description"
    }
}

private struct UITestNoteSaveRequest: Decodable {
    let title: String
    let content: String
    let includeInPrompt: Bool
    let originalTitle: String?
    let attachmentIds: [String]
    let visibilityLabels: [String]

    enum CodingKeys: String, CodingKey {
        case title
        case content
        case includeInPrompt = "include_in_prompt"
        case originalTitle = "original_title"
        case attachmentIds = "attachment_ids"
        case visibilityLabels = "visibility_labels"
    }
}

private struct UITestConversationSummary: Codable {
    let conversationID: String
    let lastMessage: String
    let lastTimestamp: String
    let messageCount: Int

    enum CodingKeys: String, CodingKey {
        case conversationID = "conversation_id"
        case lastMessage = "last_message"
        case lastTimestamp = "last_timestamp"
        case messageCount = "message_count"
    }
}

private struct UITestConversationListResponse: Codable {
    let conversations: [UITestConversationSummary]
    let count: Int
}

private struct UITestConversationMessagesResponse: Codable {
    let conversationID: String
    let messages: [UITestChatMessage]
    let count: Int
    let totalMessages: Int
    let hasMoreBefore: Bool
    let hasMoreAfter: Bool
    var latestUserProfileID: String?
    var conversationKind: String?
    var thread: UITestThreadSummary?

    enum CodingKeys: String, CodingKey {
        case conversationID = "conversation_id"
        case messages
        case count
        case totalMessages = "total_messages"
        case hasMoreBefore = "has_more_before"
        case hasMoreAfter = "has_more_after"
        case latestUserProfileID = "latest_user_profile_id"
        case conversationKind = "conversation_kind"
        case thread
    }
}

private struct UITestThreadSummary: Codable {
    let conversationID: String
    let homeConversationID: String
    let title: String
    let profileID: String
    var state: String
    let sourceToolCallID: String?
    let seedRequest: String?
    let preview: String?
    let createdAt: String
    let updatedAt: String
    var closedBy: String? = nil
    var closedAt: String? = nil
    var echoMessageID: Int? = nil
    var unreadCount = 0
    var anchorMessageID: Int? = nil
    var oneShot = false
    var question: String? = nil
    var previewRole: String? = nil

    enum CodingKeys: String, CodingKey {
        case conversationID = "conversation_id"
        case homeConversationID = "home_conversation_id"
        case title
        case profileID = "profile_id"
        case state
        case sourceToolCallID = "source_tool_call_id"
        case seedRequest = "seed_request"
        case preview
        case createdAt = "created_at"
        case updatedAt = "updated_at"
        case closedBy = "closed_by"
        case closedAt = "closed_at"
        case echoMessageID = "echo_message_id"
        case unreadCount = "unread_count"
        case anchorMessageID = "anchor_message_id"
        case oneShot = "one_shot"
        case question
        case previewRole = "preview_role"
    }
}

private struct UITestStartThreadRequest: Decodable {
    let profileID: String
    let prompt: String?
    let turnID: String
    let anchorMessageID: Int?
    let includeContext: Bool

    enum CodingKeys: String, CodingKey {
        case profileID = "profile_id"
        case prompt
        case turnID = "turn_id"
        case anchorMessageID = "anchor_message_id"
        case includeContext = "include_context"
    }
}

private struct UITestStartThreadResponse: Encodable {
    let thread: UITestThreadSummary
    let turn: UITestChatTurnResponse?
}

private struct UITestMoveTurnRequest: Decodable {
    let messageID: Int

    enum CodingKeys: String, CodingKey {
        case messageID = "message_id"
    }
}

private struct UITestMoveTurnResponse: Encodable {
    let thread: UITestThreadSummary
    let markerMessageID: Int
    let movedMessageIDs: [Int]

    enum CodingKeys: String, CodingKey {
        case thread
        case markerMessageID = "marker_message_id"
        case movedMessageIDs = "moved_message_ids"
    }
}

private struct UITestMarkReadResponse: Codable {
    let conversationID: String
    let unreadCount: Int

    enum CodingKeys: String, CodingKey {
        case conversationID = "conversation_id"
        case unreadCount = "unread_count"
    }
}

private struct UITestHomeThreadsResponse: Codable {
    let homeConversationID: String
    let threads: [UITestThreadSummary]

    enum CodingKeys: String, CodingKey {
        case homeConversationID = "home_conversation_id"
        case threads
    }
}

/// Home and two of its threads, served when `FAMILY_ASSISTANT_UITEST_THREADS=1`.
/// Home's transcript holds the `start_thread` call that started the first
/// thread, so its card can be found by that call's id.
private enum UITestThreadsFixture {
    static let homeID = "web_conv_home"
    static let quotesThreadID = "web_conv_thread_quotes"
    static let flightsThreadID = "web_conv_thread_flights"
    static let guttersThreadID = "web_conv_thread_gutters"
    static let startQuotesCallID = "call-start-quotes"
    static let guttersOutcome = "Booked Sam's Gutters for Saturday at 9am."
    static let binsQuestion = "Is bin night Tuesday this week?"
    static let binsAnswer = "Yes, bins go out Tuesday night."

    static var nonOrdinaryIDs: Set<String> {
        [homeID, quotesThreadID, flightsThreadID, guttersThreadID]
    }

    static let threads = [
        UITestThreadSummary(
            conversationID: quotesThreadID,
            homeConversationID: homeID,
            title: "Hot water system quotes",
            profileID: "research",
            state: "waiting",
            sourceToolCallID: startQuotesCallID,
            seedRequest: "Find a plumber and get a couple of quotes for the hot water system.",
            preview: "Gas or electric heat pump?",
            createdAt: "2026-06-08T09:14:00Z",
            updatedAt: "2026-06-08T09:40:00Z",
            unreadCount: 1
        ),
        UITestThreadSummary(
            conversationID: flightsThreadID,
            homeConversationID: homeID,
            title: "Melbourne flights",
            profileID: "research",
            state: "working",
            sourceToolCallID: nil,
            seedRequest: "Find flights to Melbourne for the September holidays.",
            preview: "Checking Qantas",
            createdAt: "2026-06-08T09:20:00Z",
            updatedAt: "2026-06-08T09:42:00Z"
        ),
        UITestThreadSummary(
            conversationID: guttersThreadID,
            homeConversationID: homeID,
            title: "Gutter cleaning",
            profileID: "browser_profile",
            state: "done",
            sourceToolCallID: nil,
            seedRequest: "Book someone to clean the gutters.",
            preview: guttersOutcome,
            createdAt: "2026-06-07T08:00:00Z",
            updatedAt: "2026-06-07T08:30:00Z",
            closedBy: "assistant",
            closedAt: "2026-06-07T08:30:00Z",
            echoMessageID: 5
        ),
    ]

    static var conversations: [String: [UITestChatMessage]] {
        [
            homeID: [
                UITestChatMessage(
                    internalID: 1,
                    role: "user",
                    content: "Hot water system is leaking again. Can you get a couple of quotes?",
                    timestamp: "2026-06-08T09:13:00Z",
                    toolCalls: nil,
                    toolCallID: nil,
                    attachments: nil,
                    turnID: "turn-hot-water"
                ),
                UITestChatMessage(
                    internalID: 2,
                    role: "assistant",
                    content: "",
                    timestamp: "2026-06-08T09:14:00Z",
                    toolCalls: [
                        UITestToolCall(
                            id: startQuotesCallID,
                            type: "function",
                            function: UITestToolFunction(
                                name: "start_thread",
                                arguments: #"{"target_service_id":"research","title":"Hot water system quotes","request":"Find a plumber and get a couple of quotes for the hot water system."}"#
                            )
                        ),
                    ],
                    toolCallID: nil,
                    attachments: nil,
                    turnID: "turn-hot-water"
                ),
                UITestChatMessage(
                    internalID: 3,
                    role: "tool",
                    content: "Started the thread 'Hot water system quotes' on 'research'.",
                    timestamp: "2026-06-08T09:14:01Z",
                    toolCalls: nil,
                    toolCallID: startQuotesCallID,
                    attachments: nil,
                    turnID: "turn-hot-water"
                ),
                UITestChatMessage(
                    internalID: 4,
                    role: "assistant",
                    content: "On it. I've started a thread for the quotes.",
                    timestamp: "2026-06-08T09:14:02Z",
                    toolCalls: nil,
                    toolCallID: nil,
                    attachments: nil,
                    turnID: "turn-hot-water"
                ),
                UITestChatMessage(
                    internalID: 5,
                    role: "assistant",
                    content: guttersOutcome,
                    timestamp: "2026-06-08T09:15:00Z",
                    toolCalls: nil,
                    toolCallID: nil,
                    attachments: nil,
                    echoedFromThread: guttersThreadID
                ),
                UITestChatMessage(
                    internalID: 6,
                    role: "user",
                    content: binsQuestion,
                    timestamp: "2026-06-08T09:16:00Z",
                    toolCalls: nil,
                    toolCallID: nil,
                    attachments: nil,
                    turnID: "turn-bins"
                ),
                UITestChatMessage(
                    internalID: 7,
                    role: "assistant",
                    content: binsAnswer,
                    timestamp: "2026-06-08T09:16:01Z",
                    toolCalls: nil,
                    toolCallID: nil,
                    attachments: nil,
                    turnID: "turn-bins"
                ),
            ],
            quotesThreadID: [
                UITestChatMessage(
                    internalID: 1,
                    role: "assistant",
                    content: "Gas or electric heat pump? Heat pumps qualify for a rebate.",
                    timestamp: "2026-06-08T09:40:00Z",
                    toolCalls: nil,
                    toolCallID: nil,
                    attachments: nil
                ),
            ],
            flightsThreadID: [
                UITestChatMessage(
                    internalID: 1,
                    role: "assistant",
                    content: "Checking Qantas first.",
                    timestamp: "2026-06-08T09:42:00Z",
                    toolCalls: nil,
                    toolCallID: nil,
                    attachments: nil
                ),
            ],
            guttersThreadID: [
                UITestChatMessage(
                    internalID: 1,
                    role: "assistant",
                    content: "Sam's Gutters can come Saturday at 9am. Booked.",
                    timestamp: "2026-06-07T08:30:00Z",
                    toolCalls: nil,
                    toolCallID: nil,
                    attachments: nil
                ),
            ],
        ]
    }
}

private struct UITestChatMessage: Codable {
    let internalID: Int
    let role: String
    let content: String
    let timestamp: String
    let toolCalls: [UITestToolCall]?
    let toolCallID: String?
    let attachments: [UITestAttachment]?
    var echoedFromThread: String? = nil
    var turnID: String? = nil
    var movedToThread: String? = nil
    var feedback: String? = nil
    var startedThread: String? = nil

    enum CodingKeys: String, CodingKey {
        case internalID = "internal_id"
        case role
        case content
        case timestamp
        case toolCalls = "tool_calls"
        case toolCallID = "tool_call_id"
        case attachments
        case echoedFromThread = "echoed_from_thread"
        case turnID = "turn_id"
        case movedToThread = "moved_to_thread"
        case feedback
        case startedThread = "started_thread"
    }

    /// This row as copied into another conversation.
    func copied(internalID: Int, timestamp: String) -> UITestChatMessage {
        UITestChatMessage(
            internalID: internalID,
            role: role,
            content: content,
            timestamp: timestamp,
            toolCalls: toolCalls,
            toolCallID: toolCallID,
            attachments: attachments,
            turnID: turnID
        )
    }
}

private struct UITestTurnFeedbackRequest: Decodable {
    let rating: String
}

private struct UITestToolCall: Codable {
    let id: String
    let type: String
    let function: UITestToolFunction
    var display: UITestToolCallDisplay? = nil
}

private struct UITestToolCallDisplay: Codable {
    let active: String
    let done: String
    let changes: Bool
}

private let searchNotesDisplay = UITestToolCallDisplay(
    active: "Searching notes for “shopping”",
    done: "Searched notes for “shopping”",
    changes: false
)

private struct UITestToolFunction: Codable {
    let name: String
    let arguments: String
}

private struct UITestAttachment: Codable {
    let attachmentID: String
    let name: String
    let contentURL: String
    let mimeType: String
    let size: Int

    enum CodingKeys: String, CodingKey {
        case attachmentID = "attachment_id"
        case name
        case contentURL = "content_url"
        case mimeType = "mime_type"
        case size
    }
}

private struct UITestUploadResponse: Encodable {
    let attachmentID: String
    let filename: String
    let contentType: String
    let size: Int
    let url: String

    enum CodingKeys: String, CodingKey {
        case attachmentID = "attachment_id"
        case filename
        case contentType = "content_type"
        case size
        case url
    }
}

private struct UITestChatStreamRequest: Decodable {
    let turnID: String
    let prompt: String
    let conversationID: String

    enum CodingKeys: String, CodingKey {
        case turnID = "turn_id"
        case prompt
        case conversationID = "conversation_id"
    }
}

private struct UITestChatTurnResponse: Encodable {
    let turnID: String
    let conversationID: String
    let firstSeq: Int

    enum CodingKeys: String, CodingKey {
        case turnID = "turn_id"
        case conversationID = "conversation_id"
        case firstSeq = "first_seq"
    }
}

private struct UITestResponse {
    let statusCode: Int
    let data: Data
    let headers: [String: String]
    /// When true, the loader delivers `data` and then fails the request with a
    /// network error instead of finishing cleanly — modelling a stream that
    /// dropped mid-turn (`dropAfterN`).
    var dropsConnectionAfterData = false
    /// When true, the loader delivers `data` and then holds the request open
    /// until it is cancelled — modelling a live stream that stays connected
    /// (`hang`).
    var holdsConnectionOpen = false

    static func json(
        _ json: String,
        statusCode: Int = 200,
        headers: [String: String] = ["Content-Type": "application/json"]
    ) -> UITestResponse {
        UITestResponse(statusCode: statusCode, data: Data(json.utf8), headers: headers)
    }

    static func hangingStream(_ initial: String) -> UITestResponse {
        UITestResponse(
            statusCode: 200,
            data: Data(initial.utf8),
            headers: ["Content-Type": "text/event-stream"],
            holdsConnectionOpen: true
        )
    }

    static func droppedStream(_ initial: String) -> UITestResponse {
        UITestResponse(
            statusCode: 200,
            data: Data(initial.utf8),
            headers: ["Content-Type": "text/event-stream"],
            dropsConnectionAfterData: true
        )
    }

    func httpResponse(for request: URLRequest) -> HTTPURLResponse {
        HTTPURLResponse(
            url: request.url!,
            statusCode: statusCode,
            httpVersion: "HTTP/1.1",
            headerFields: headers
        )!
    }
}

private extension URLRequest {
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
#endif
