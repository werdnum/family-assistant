import Foundation
import XCTest

@testable import FamilyAssistant

@MainActor
final class SendOutboxTests: XCTestCase {
    private var fileURL: URL!
    private var models: [ChatViewModel] = []

    override func setUp() {
        super.setUp()
        resetStoredState()
        KeychainHelper.save(key: "fa_api_token", string: "send-outbox-token")
        UserDefaults.standard.set(
            ISO8601DateFormatter().string(from: Date().addingTimeInterval(7200)),
            forKey: "fa_token_expiry"
        )
        URLProtocol.registerClass(ChatMockBackendURLProtocol.self)
        ChatMockBackendURLProtocol.reset()
        fileURL = FileManager.default.temporaryDirectory
            .appendingPathComponent("SendOutboxTests-\(UUID().uuidString)", isDirectory: true)
            .appendingPathComponent("SendOutbox.json")
    }

    override func tearDown() {
        for model in models {
            model.scenePhaseChanged(old: .active, new: .background)
            model.cancelStream()
        }
        models.removeAll()
        ChatMockBackendURLProtocol.reset()
        URLProtocol.unregisterClass(ChatMockBackendURLProtocol.self)
        resetStoredState()
        try? FileManager.default.removeItem(at: fileURL.deletingLastPathComponent())
        super.tearDown()
    }

    func testAMessageQueuedOfflineSurvivesARelaunchAndIsSentOnce() async throws {
        let server = FakeServer()
        server.isReachable = false
        install(server)
        var first: SendOutbox? = makeOutbox()
        first?.enqueue(.turn(turn("turn-1", in: "conv", prompt: "Buy milk")))
        try await waitUntil { server.attempts >= 1 && first?.sendingID == nil }
        XCTAssertEqual(first?.entries.map(\.id), ["turn-1"])
        weak let closed = first
        first = nil
        try await waitUntil { closed == nil }

        server.isReachable = true
        let relaunched = makeOutbox()
        try await waitUntil { relaunched.entries.isEmpty }

        XCTAssertEqual(server.acceptedTurnIDs, ["turn-1"])
        XCTAssertTrue(makeOutbox().entries.isEmpty, "A delivered message is gone from disk too.")
    }

    func testMessagesToOneConversationWaitForEachOther() async throws {
        let server = FakeServer()
        server.isReachable = false
        install(server)
        let path = StubPathMonitor(isSatisfied: false)
        let outbox = makeOutbox(path: path)
        path.setSatisfied(false)
        outbox.enqueue(.turn(turn("turn-1", in: "conv", prompt: "One")))
        outbox.enqueue(.turn(turn("turn-2", in: "conv", prompt: "Two")))
        outbox.enqueue(.turn(turn("turn-3", in: "other", prompt: "Three")))
        XCTAssertTrue(outbox.isOffline)

        // The first turn keeps running, so the server refuses the second.
        server.finishesTurns = false
        server.isReachable = true
        path.setSatisfied(true)
        try await waitUntil { server.refusedTurnIDs.contains("turn-2") }
        XCTAssertEqual(server.acceptedTurnIDs, ["turn-1", "turn-3"])
        XCTAssertEqual(outbox.entries.map(\.id), ["turn-2"])
        XCTAssertTrue(outbox.shouldQueue(conversationID: "conv"), "A newer message must not overtake it.")
        XCTAssertFalse(outbox.shouldQueue(conversationID: "other"))

        server.finishesTurns = true
        try await waitUntil { outbox.entries.isEmpty }
        XCTAssertEqual(server.acceptedTurnIDs, ["turn-1", "turn-3", "turn-2"])
    }

    func testARefusedMessageIsKeptWithItsReasonUntilRetried() async throws {
        let server = FakeServer()
        server.refusal = "Unknown profile"
        install(server)
        let outbox = makeOutbox()
        outbox.enqueue(.turn(turn("turn-1", in: "conv", prompt: "Hi")))
        try await waitUntil { outbox.entries.first?.failure != nil }
        XCTAssertEqual(outbox.entries.first?.failure, "Unknown profile")
        XCTAssertFalse(outbox.shouldQueue(conversationID: "conv"), "A refused message holds nothing up.")

        server.refusal = nil
        outbox.retry("turn-1")
        try await waitUntil { outbox.entries.isEmpty }
        XCTAssertEqual(server.acceptedTurnIDs, ["turn-1"])
    }

    func testMessagesAreHeldWhenTheSessionEnds() async throws {
        let server = FakeServer()
        server.isReachable = false
        install(server)
        let authManager = makeAuthManager()
        let outbox = makeOutbox(authManager: authManager)
        outbox.enqueue(.turn(turn("turn-1", in: "conv", prompt: "Private")))
        try await waitUntil { server.attempts >= 1 && outbox.sendingID == nil }

        authManager.markAuthRequired()

        XCTAssertNotNil(outbox.entries.first?.failure, "Someone else may sign in next.")
    }

    func testASendWithNoConnectionWaitsAndThenShowsInItsConversation() async throws {
        let server = FakeServer()
        server.isReachable = false
        install(server)
        let path = StubPathMonitor(isSatisfied: true)
        let outbox = makeOutbox(path: path)
        let model = makeModel(conversationID: "conv", role: .standalone, outbox: outbox)
        model.activateSyncForTesting()
        model.draftText = "Buy milk"

        await model.sendDraft()
        try await waitUntil { !model.isStreaming && !model.queuedSends.isEmpty }

        XCTAssertEqual(model.queuedSends.map(\.preview), ["Buy milk"])
        XCTAssertTrue(model.failedSends.isEmpty)
        XCTAssertTrue(model.messages.isEmpty, "It shows as waiting, not as sent.")
        XCTAssertEqual(model.draftText, "")

        server.isReachable = true
        outbox.flushNow()
        try await waitUntil { model.messages.contains { $0.text == "Buy milk" } }
        XCTAssertTrue(model.queuedSends.isEmpty)
        XCTAssertEqual(server.acceptedTurnIDs.count, 1)
    }

    func testHomeOpenedOfflineCanSendAndStartsTheThreadLater() async throws {
        let server = FakeServer()
        server.isReachable = false
        install(server)
        let path = StubPathMonitor(isSatisfied: false)
        let outbox = makeOutbox(path: path)
        path.setSatisfied(false)
        let store = HomeThreadsStore(
            homeConversationID: "home",
            apiClient: ChatAPIClient(authManager: makeAuthManager()),
            errorReporter: ErrorReporter(spoolDirectory: nil),
            outbox: outbox
        )
        let model = makeModel(conversationID: "home", role: .home, outbox: outbox)
        model.startHomeThread = { await store.startThreadInHome($0) }
        await model.selectConversation("home")
        XCTAssertTrue(model.conversationMetadataLoadFailed)

        model.draftText = "Is the bin out?"
        XCTAssertTrue(model.canSendDraft)
        await model.sendDraft()

        XCTAssertEqual(model.draftText, "")
        XCTAssertNil(store.actionFailure)
        XCTAssertEqual(model.queuedSends.map(\.preview), ["Is the bin out?"])

        server.isReachable = true
        path.setSatisfied(true)
        try await waitUntil { store.thread(conversationID: "t-new") != nil }
        XCTAssertTrue(model.queuedSends.isEmpty)
    }

    // MARK: - Helpers

    private func turn(_ id: String, in conversationID: String, prompt: String) -> HomeThreadReply {
        HomeThreadReply(turnID: id, conversationID: conversationID, profileID: "default_assistant", prompt: prompt)
    }

    private func makeAuthManager() -> AuthManager {
        let authManager = AuthManager()
        authManager.serverURL = "https://assistant.example.test"
        return authManager
    }

    private func makeOutbox(path: StubPathMonitor? = nil, authManager: AuthManager? = nil) -> SendOutbox {
        let outbox = SendOutbox(
            fileURL: fileURL,
            pathMonitor: path ?? StubPathMonitor(isSatisfied: true),
            errorReporter: ErrorReporter(spoolDirectory: nil),
            initialRetryDelaySeconds: 0.05,
            maxRetryDelaySeconds: 0.05
        )
        outbox.start(authManager: authManager ?? makeAuthManager())
        return outbox
    }

    private func makeModel(
        conversationID: String,
        role: ChatViewModel.Role,
        outbox: SendOutbox
    ) -> ChatViewModel {
        let model = ChatViewModel(
            authManager: makeAuthManager(),
            conversationID: conversationID,
            role: role,
            errorReporter: ErrorReporter(spoolDirectory: nil),
            pathMonitor: StubPathMonitor(isSatisfied: true),
            lostStartRetries: 0,
            outbox: outbox
        )
        models.append(model)
        return model
    }

    private func install(_ server: FakeServer) {
        ChatMockBackendURLProtocol.respond { try server.respond(to: $0) }
    }

    private func resetStoredState() {
        KeychainHelper.delete(key: "fa_api_token")
        KeychainHelper.delete(key: "fa_refresh_token")
        for key in ["fa_token_expiry", "fa_server_url", "lastConversationId", "lastConversationActiveAt"] {
            UserDefaults.standard.removeObject(forKey: key)
        }
    }

    private func waitUntil(timeout: TimeInterval = 10, _ condition: () -> Bool) async throws {
        let deadline = Date().addingTimeInterval(timeout)
        while !condition() {
            guard Date() < deadline else {
                XCTFail("Timed out waiting for condition")
                return
            }
            try await Task.sleep(for: .milliseconds(20))
        }
    }
}

/// The parts of the server a queued send touches, with a connection that can be
/// cut. Read on the URL loading thread, so every access takes the lock.
private final class FakeServer: @unchecked Sendable {
    private struct State {
        var isReachable = true
        var finishesTurns = true
        var refusal: String?
        var attempts = 0
        var acceptedTurnIDs: [String] = []
        var refusedTurnIDs: [String] = []
        var busyConversations: Set<String> = []
        var messages: [(conversationID: String, turnID: String, text: String)] = []
    }

    private let lock = NSLock()
    private var state = State()

    var isReachable: Bool {
        get { lock.withLock { state.isReachable } }
        set { lock.withLock { state.isReachable = newValue } }
    }

    /// Whether a turn ends as soon as it starts. Turning it on ends those running.
    var finishesTurns: Bool {
        get { lock.withLock { state.finishesTurns } }
        set {
            lock.withLock {
                state.finishesTurns = newValue
                if newValue {
                    state.busyConversations = []
                }
            }
        }
    }

    var refusal: String? {
        get { lock.withLock { state.refusal } }
        set { lock.withLock { state.refusal = newValue } }
    }

    var attempts: Int { lock.withLock { state.attempts } }
    var acceptedTurnIDs: [String] { lock.withLock { state.acceptedTurnIDs } }
    var refusedTurnIDs: [String] { lock.withLock { state.refusedTurnIDs } }

    func respond(to request: URLRequest) throws -> ChatMockResponse {
        let path = request.url?.path ?? ""
        let body = Self.jsonObject(of: request)
        return try lock.withLock {
            let isSend = request.httpMethod == "POST"
                && (path == "/api/v1/chat/turns" || path == "/api/v1/chat/home/threads")
            if isSend {
                state.attempts += 1
            }
            guard state.isReachable else {
                throw URLError(.notConnectedToInternet)
            }
            if isSend, let refusal = state.refusal {
                return .json(#"{"detail":"\#(refusal)"}"#, statusCode: 400)
            }
            let turnID = body["turn_id"] as? String ?? ""
            if isSend, path == "/api/v1/chat/turns" {
                let conversationID = body["conversation_id"] as? String ?? ""
                guard !state.busyConversations.contains(conversationID) else {
                    state.refusedTurnIDs.append(turnID)
                    return .json(
                        #"{"detail":{"message":"busy","active_turn_id":"running","steerable":true}}"#,
                        statusCode: 409
                    )
                }
                if !state.finishesTurns {
                    state.busyConversations.insert(conversationID)
                }
                state.acceptedTurnIDs.append(turnID)
                state.messages.append((conversationID, turnID, body["prompt"] as? String ?? ""))
                return .json(#"{"turn_id":"\#(turnID)","conversation_id":"\#(conversationID)","first_seq":0}"#)
            }
            if isSend {
                state.acceptedTurnIDs.append(turnID)
                return .json(#"{"thread":\#(Self.threadJSON),"turn":null}"#)
            }
            if path == "/api/v1/chat/home/threads" {
                let threads = state.acceptedTurnIDs.isEmpty ? "" : Self.threadJSON
                return .json(#"{"home_conversation_id":"home","threads":[\#(threads)]}"#)
            }
            if path.hasSuffix("/messages") {
                let conversationID = path.split(separator: "/").dropLast().last.map(String.init) ?? ""
                let rows = state.messages.enumerated()
                    .filter { $0.element.conversationID == conversationID }
                    .map { index, message in
                        """
                        {"internal_id":\(index + 1),"role":"user","content":"\(message.text)",
                         "turn_id":"\(message.turnID)","timestamp":"2026-06-08T12:00:00Z"}
                        """
                    }
                return .json("""
                {"conversation_id":"\(conversationID)","messages":[\(rows.joined(separator: ","))],
                 "count":\(rows.count),"total_messages":\(rows.count)}
                """)
            }
            if path == "/api/v1/chat/conversations" {
                return .json(#"{"conversations":[],"count":0}"#)
            }
            return .json(#"{"detail":"unexpected"}"#, statusCode: 404)
        }
    }

    private static let threadJSON = """
    {"conversation_id":"t-new","home_conversation_id":"home","title":"Bin","profile_id":"default_assistant",
     "state":"waiting","source_tool_call_id":null,"seed_request":"Bin","preview":null,
     "created_at":"2026-06-08T12:00:00Z","updated_at":"2026-06-08T12:05:00Z"}
    """

    private static func jsonObject(of request: URLRequest) -> [String: Any] {
        var data = request.httpBody ?? Data()
        if data.isEmpty, let stream = request.httpBodyStream {
            stream.open()
            defer { stream.close() }
            var buffer = [UInt8](repeating: 0, count: 4096)
            while case let count = stream.read(&buffer, maxLength: buffer.count), count > 0 {
                data.append(buffer, count: count)
            }
        }
        return (try? JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:]
    }
}
