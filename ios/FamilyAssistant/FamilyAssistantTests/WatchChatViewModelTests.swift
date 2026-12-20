import Foundation
import XCTest

@testable import FamilyAssistant

@MainActor
final class WatchChatViewModelTests: XCTestCase {
    func testLoadIfNeededLoadsHomeAndThreadsOnce() async {
        let api = FakeWatchChatAPI()
        api.homeResponse = ChatHomeResponse(enabled: true, conversationID: "home_1")
        api.threadsResponse = ChatHomeThreadsResponse(
            homeConversationID: "home_1",
            threads: [makeThread(id: "thread_1", title: "Grocery list", state: .waiting, unreadCount: 2)]
        )
        let model = WatchChatViewModel(api: api)

        await model.loadIfNeeded()
        await model.loadIfNeeded()

        XCTAssertTrue(model.homeEnabled)
        XCTAssertEqual(model.homeConversationID, "home_1")
        XCTAssertEqual(model.threads.map(\.conversationID), ["thread_1"])
        XCTAssertEqual(model.waitingThreadCount, 1)
        XCTAssertEqual(api.getHomeCallCount, 1)
    }

    func testSendFromFreshChatStartsHomeThreadAndStreamsReply() async {
        let api = FakeWatchChatAPI()
        api.homeResponse = ChatHomeResponse(enabled: true, conversationID: "home_1")
        let startedThread = makeThread(id: "thread_new", title: "Weather tomorrow", state: .working, unreadCount: 0)
        api.startThreadResult = ChatStartThreadResult(
            thread: startedThread,
            turn: ChatStartThreadResult.Turn(turnID: "turn_ignored", firstSeq: 1)
        )
        api.streamEvents = [
            streamEvent(.toolCall, turnID: "turn_ignored", seq: 1, toolName: "get_weather"),
            streamEvent(.toolResult, turnID: "turn_ignored", seq: 2),
            streamEvent(.text, turnID: "turn_ignored", seq: 3, text: "Sunny "),
            streamEvent(.text, turnID: "turn_ignored", seq: 4, text: "and 22°C."),
            streamEvent(.turnEnded, turnID: "turn_ignored", seq: 5, status: "completed"),
        ]
        api.messagesJSONByConversation["thread_new"] = [
            messageJSON(id: "101", role: .user, text: "What is the weather tomorrow?"),
            messageJSON(id: "102", role: .assistant, text: "Sunny and 22°C."),
        ]

        let model = WatchChatViewModel(api: api)
        var spokenReplies: [String] = []
        model.onCompletedReply = { spokenReplies.append($0) }
        await model.loadIfNeeded()

        model.draft = "What is the weather tomorrow?"
        await model.sendDraft()

        XCTAssertEqual(model.draft, "")
        XCTAssertEqual(model.activeConversationID, "thread_new")
        XCTAssertEqual(model.activeTitle, "Weather tomorrow")
        XCTAssertEqual(model.messages.map(\.role), [.user, .assistant])
        XCTAssertEqual(model.messages.last?.text, "Sunny and 22°C.")
        XCTAssertFalse(model.isBusy)
        XCTAssertNil(model.activeToolLabel)
        XCTAssertEqual(api.acknowledgedSeqs.count, 1)
        XCTAssertEqual(api.acknowledgedSeqs.first?.conversationID, "thread_new")
        XCTAssertEqual(api.acknowledgedSeqs.first?.seq, 5)
        XCTAssertEqual(api.markedRead.count, 1)
        XCTAssertEqual(api.markedRead.first?.conversationID, "thread_new")
        XCTAssertEqual(api.markedRead.first?.messageID, 102)
        XCTAssertEqual(spokenReplies, ["Sunny and 22°C."])
    }

    func testFollowUpInActiveThreadUsesStartTurnAndHandlesStreamDrop() async {
        let api = FakeWatchChatAPI()
        api.homeResponse = ChatHomeResponse(enabled: false, conversationID: nil)
        api.startTurnResult = ChatTurnStart(
            conversationID: "web_conv_1",
            firstSeq: 10,
            alreadyComplete: false,
            incomplete: false
        )
        api.streamSequences = [
            [
                streamEvent(.text, seq: 10, text: "Part 1 "),
                streamEvent(.streamDropped, seq: 11),
            ],
            [
                streamEvent(.text, seq: 12, text: "Part 2."),
                streamEvent(.turnEnded, seq: 13, status: "completed"),
            ],
        ]
        api.messagesJSONByConversation["web_conv_1"] = [
            messageJSON(id: "1", role: .user, text: "Hello"),
            messageJSON(id: "2", role: .assistant, text: "Part 1 Part 2."),
        ]

        let model = WatchChatViewModel(api: api)
        await model.openConversation(id: "web_conv_1", title: "Existing", profileID: "default_assistant")
        model.draft = "Hello"
        await model.sendDraft()

        XCTAssertEqual(api.startedTurns.count, 1)
        XCTAssertEqual(api.subscribeFromSeqs, [10, 12])
        XCTAssertEqual(model.messages.last?.text, "Part 1 Part 2.")
        XCTAssertNil(model.errorMessage)
    }

    func testFailedSendRestoresDraftAndRemovesOptimisticBubbles() async {
        let api = FakeWatchChatAPI()
        api.homeResponse = ChatHomeResponse(enabled: false, conversationID: nil)
        api.startTurnError = ChatAPIError.server(statusCode: 503, detail: "Unavailable", retryAfter: nil)

        let model = WatchChatViewModel(api: api)
        await model.loadIfNeeded()
        model.draft = "Check calendar"
        await model.sendDraft()

        XCTAssertEqual(model.draft, "Check calendar")
        XCTAssertNil(model.activeConversationID)
        XCTAssertTrue(model.messages.isEmpty)
        XCTAssertNotNil(model.errorMessage)
    }

    func testTurnAlreadyRunningSteersAndReattaches() async {
        let api = FakeWatchChatAPI()
        api.homeResponse = ChatHomeResponse(enabled: false, conversationID: nil)
        api.startTurnError = ChatAPIError.turnAlreadyRunning(activeTurnID: "running_turn_1", steerable: true)
        api.streamEvents = [
            streamEvent(.text, turnID: "running_turn_1", seq: 3, text: "Updated for Friday."),
            streamEvent(.turnEnded, turnID: "running_turn_1", seq: 4, status: "completed"),
        ]

        let model = WatchChatViewModel(api: api)
        await model.openConversation(id: "web_conv_9", title: "Chat", profileID: "default_assistant")
        api.activeTurnsByConversation["web_conv_9"] = [
            [
                "turn_id": "running_turn_1",
                "started_at": "2026-12-19T10:00:00Z",
                "latest_seq": 3,
                "status": "running",
            ],
        ]
        model.draft = "Actually check Friday instead"
        await model.sendDraft()
        await model.waitForActiveStream()

        XCTAssertEqual(api.startedTurns.count, 1)
        XCTAssertEqual(api.steeredTurns.count, 1)
        XCTAssertEqual(api.steeredTurns.first?.turnID, "running_turn_1")
        XCTAssertEqual(api.steeredTurns.first?.prompt, "Actually check Friday instead")
        XCTAssertNotNil(api.steeredTurns.first?.inputID)
        XCTAssertEqual(api.subscribeFromSeqs, [3])
        XCTAssertEqual(api.acknowledgedSeqs.first?.seq, 4)
        XCTAssertFalse(model.isStreaming)
    }

    func testTurnAlreadyRunningNonSteerablePreservesDraftAndReattaches() async {
        let api = FakeWatchChatAPI()
        api.homeResponse = ChatHomeResponse(enabled: false, conversationID: nil)
        api.startTurnError = ChatAPIError.turnAlreadyRunning(activeTurnID: "running_turn_2", steerable: false)
        api.streamEvents = [
            streamEvent(.text, turnID: "running_turn_2", seq: 3, text: "Still finishing."),
            streamEvent(.turnEnded, turnID: "running_turn_2", seq: 4, status: "completed"),
        ]

        let model = WatchChatViewModel(api: api)
        await model.openConversation(id: "web_conv_10", title: "Chat", profileID: "default_assistant")
        api.activeTurnsByConversation["web_conv_10"] = [
            [
                "turn_id": "running_turn_2",
                "started_at": "2026-12-19T10:00:00Z",
                "latest_seq": 3,
                "status": "running",
                "steerable": false,
            ],
        ]
        model.draft = "Follow-up question"
        await model.sendDraft()
        await model.waitForActiveStream()

        XCTAssertEqual(api.startedTurns.count, 1)
        XCTAssertTrue(api.steeredTurns.isEmpty)
        XCTAssertEqual(model.draft, "Follow-up question")
        XCTAssertEqual(model.errorMessage, ChatAPIError.turnNotSteerable(detail: nil).localizedDescription)
        XCTAssertEqual(api.subscribeFromSeqs, [3])
        XCTAssertEqual(api.acknowledgedSeqs.first?.seq, 4)
        XCTAssertFalse(model.isStreaming)
    }

    func testSendingWhileAttachedToNonSteerableTurnPreservesDraft() async {
        let api = FakeWatchChatAPI()
        api.homeResponse = ChatHomeResponse(enabled: false, conversationID: nil)
        api.activeTurnsByConversation["web_conv_11"] = [
            [
                "turn_id": "running_turn_3",
                "started_at": "2026-12-19T10:00:00Z",
                "latest_seq": 1,
                "status": "running",
                "steerable": false,
            ],
        ]
        api.streamEvents = [
            streamEvent(.text, turnID: "running_turn_3", seq: 1, text: "Working..."),
            streamEvent(.turnEnded, turnID: "running_turn_3", seq: 2, status: "completed"),
        ]

        let model = WatchChatViewModel(api: api)
        await model.openConversation(id: "web_conv_11", title: "Chat", profileID: "default_assistant")
        model.draft = "Wait a second"
        await model.sendDraft()
        await model.waitForActiveStream()

        XCTAssertTrue(api.startedTurns.isEmpty)
        XCTAssertTrue(api.steeredTurns.isEmpty)
        XCTAssertEqual(model.draft, "Wait a second")
        XCTAssertEqual(model.errorMessage, ChatAPIError.turnNotSteerable(detail: nil).localizedDescription)
    }

    func testOpeningThreadWithRunningTurnAttachesStreamAndReceivesReply() async {
        let api = FakeWatchChatAPI()
        api.homeResponse = ChatHomeResponse(enabled: true, conversationID: "home_1")
        let workingThread = makeThread(id: "thread_work", title: "Research", state: .working, unreadCount: 0)
        api.threadsResponse = ChatHomeThreadsResponse(homeConversationID: "home_1", threads: [workingThread])
        api.messagesJSONByConversation["thread_work"] = [
            messageJSON(id: "10", role: .user, text: "Check flights"),
        ]
        api.activeTurnsByConversation["thread_work"] = [
            [
                "turn_id": "turn_remote",
                "started_at": "2026-12-19T10:00:00Z",
                "latest_seq": 5,
                "status": "running",
            ],
        ]
        api.streamHandler = { _, _ in
            api.activeTurnsByConversation["thread_work"] = []
            api.messagesJSONByConversation["thread_work"] = [
                self.messageJSON(id: "10", role: .user, text: "Check flights"),
                self.messageJSON(id: "11", role: .assistant, text: "Found two non-stop flights."),
            ]
            return [
                self.streamEvent(.text, turnID: "turn_remote", seq: 5, text: "Found two "),
                self.streamEvent(.text, turnID: "turn_remote", seq: 6, text: "non-stop flights."),
                self.streamEvent(.turnEnded, turnID: "turn_remote", seq: 7, status: "completed"),
            ]
        }

        let model = WatchChatViewModel(api: api)
        await model.loadIfNeeded()
        await model.openThread(workingThread)

        XCTAssertTrue(model.isStreaming)
        XCTAssertEqual(model.activeTurnID, "turn_remote")

        await model.waitForActiveStream()

        XCTAssertFalse(model.isStreaming)
        XCTAssertNil(model.activeTurnID)
        XCTAssertEqual(api.subscribeFromSeqs, [5])
        XCTAssertEqual(model.messages.last?.text, "Found two non-stop flights.")
    }

    func testReturningToWatchStartedConversationReattachesToRunningTurn() async {
        let api = FakeWatchChatAPI()
        api.homeResponse = ChatHomeResponse(enabled: true, conversationID: "home_1")
        let threadA = makeThread(id: "thread_a", title: "Thread A", state: .working)
        let threadB = makeThread(id: "thread_b", title: "Thread B", state: .waiting)
        api.threadsResponse = ChatHomeThreadsResponse(homeConversationID: "home_1", threads: [threadA, threadB])
        api.activeTurnsByConversation["thread_a"] = [
            [
                "turn_id": "turn_a",
                "started_at": "2026-12-19T10:00:00Z",
                "latest_seq": 2,
                "status": "running",
            ],
        ]
        api.streamHandler = { _, _ in
            api.activeTurnsByConversation["thread_a"] = []
            api.messagesJSONByConversation["thread_a"] = [
                self.messageJSON(id: "20", role: .user, text: "Question A"),
                self.messageJSON(id: "21", role: .assistant, text: "Answer A"),
            ]
            return [
                self.streamEvent(.text, turnID: "turn_a", seq: 2, text: "Answer A"),
                self.streamEvent(.turnEnded, turnID: "turn_a", seq: 3, status: "completed"),
            ]
        }

        let model = WatchChatViewModel(api: api)
        await model.loadIfNeeded()
        await model.openThread(threadB)
        await model.openThread(threadA)
        await model.waitForActiveStream()

        XCTAssertEqual(api.subscribeFromSeqs, [2])
        XCTAssertEqual(model.messages.last?.text, "Answer A")
    }

    func testToolConfirmationCanBeApprovedDuringTurn() async {
        let api = FakeWatchChatAPI()
        api.homeResponse = ChatHomeResponse(enabled: false, conversationID: nil)
        api.startTurnResult = ChatTurnStart(
            conversationID: "web_conv_confirm",
            firstSeq: 1,
            alreadyComplete: false,
            incomplete: false
        )
        let confirmation = ChatPendingConfirmation(
            requestID: "req_1",
            toolName: "send_email",
            toolCallID: "call_1",
            confirmationPrompt: "Send email to Alex?",
            args: [:],
            createdAt: Date(),
            expiresAt: nil,
            timeoutSeconds: 60,
            timeRemainingSeconds: 60,
            receivedAt: Date()
        )
        api.streamEvents = [
            ChatStreamEvent(
                type: .toolConfirmationRequest,
                turnID: nil,
                seq: 1,
                text: nil,
                toolCall: nil,
                toolCallID: nil,
                toolResult: nil,
                attachments: [],
                attachmentSource: .response,
                confirmation: confirmation,
                confirmationResult: nil,
                errorMessage: nil,
                status: nil
            ),
            streamEvent(.turnEnded, seq: 2, status: "completed"),
        ]

        let model = WatchChatViewModel(api: api)
        await model.openConversation(id: "web_conv_confirm", title: "Email", profileID: "default_assistant")
        model.draft = "Email Alex"
        await model.sendDraft()

        XCTAssertEqual(model.pendingConfirmations.map(\.requestID), ["req_1"])
        await model.respondToConfirmation(confirmation, approved: true)
        XCTAssertTrue(model.pendingConfirmations.isEmpty)
        XCTAssertEqual(api.confirmedTools.count, 1)
        XCTAssertEqual(api.confirmedTools.first?.approved, true)
    }

    func testMapMessagesConvertsThreadMarkersAndFiltersToolRows() {
        let thread = makeThread(id: "thread_abc", title: "Flight options", state: .waiting, preview: "Found 2 flights")
        let rows = [
            messageJSON(id: "1", role: .user, text: "Hi"),
            messageJSON(id: "2", role: .tool, text: "{\"ok\":true}"),
            messageJSON(id: "3", role: .system, text: "System"),
            messageJSON(id: "4", role: .assistant, text: "Marker", startedThread: "thread_abc"),
            messageJSON(id: "5", role: .assistant, text: "Final answer", echoedFromThread: "thread_abc"),
        ].map { dict in
            let data = try! JSONSerialization.data(withJSONObject: dict)
            return try! JSONDecoder.chatDecoder.decode(ChatBackendMessage.self, from: data)
        }

        let mapped = WatchChatViewModel.mapMessages(rows, threadsByID: ["thread_abc": thread])

        XCTAssertEqual(mapped.count, 3)
        XCTAssertEqual(mapped[0].role, .user)
        XCTAssertEqual(
            mapped[1].role,
            .threadCard(conversationID: "thread_abc", title: "Flight options", state: .waiting, preview: "Found 2 flights")
        )
        XCTAssertEqual(mapped[2].role, .assistant)
        XCTAssertEqual(mapped[2].echoedFromThread, "thread_abc")
    }

    func testWatchMarkdownPlainTextStripsFormattingForSpeech() {
        let markdown = """
        # Morning Summary
        - **Weather**: Sunny, 22°C
        - See [the forecast](https://example.com) and run `tuit now`.
        """

        let plain = WatchMarkdownPlainText.plainText(from: markdown)

        XCTAssertEqual(
            plain,
            "Morning Summary\nWeather: Sunny, 22°C\nSee the forecast and run tuit now."
        )
    }

    // MARK: - Helpers

    private func makeThread(
        id: String,
        title: String,
        state: ChatThreadState,
        unreadCount: Int = 0,
        preview: String? = nil
    ) -> ChatThreadSummary {
        ChatThreadSummary(
            conversationID: id,
            homeConversationID: "home_1",
            title: title,
            profileID: "default_assistant",
            state: state,
            sourceToolCallID: nil,
            seedRequest: nil,
            preview: preview,
            createdAt: Date(),
            updatedAt: Date(),
            unreadCount: unreadCount
        )
    }

    private func messageJSON(
        id: String,
        role: ChatMessageRole,
        text: String,
        startedThread: String? = nil,
        echoedFromThread: String? = nil
    ) -> [String: Any] {
        var json: [String: Any] = [
            "internal_id": id,
            "role": role.rawValue,
            "content": text,
            "timestamp": "2026-12-19T10:00:00Z",
        ]
        if let startedThread {
            json["started_thread"] = startedThread
        }
        if let echoedFromThread {
            json["echoed_from_thread"] = echoedFromThread
        }
        return json
    }

    private func streamEvent(
        _ type: ChatStreamEventType,
        turnID: String? = nil,
        seq: Int? = nil,
        text: String? = nil,
        status: String? = nil,
        toolName: String? = nil
    ) -> ChatStreamEvent {
        let toolCall: ChatBackendToolCall? = toolName.map {
            ChatBackendToolCall(
                id: "call_1",
                type: "function",
                function: ChatBackendToolFunction(name: $0, arguments: "{}"),
                name: $0,
                arguments: nil
            )
        }
        return ChatStreamEvent(
            type: type,
            turnID: turnID,
            seq: seq,
            text: text,
            toolCall: toolCall,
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
private final class FakeWatchChatAPI: WatchChatAPIService {
    var homeResponse = ChatHomeResponse(enabled: false, conversationID: nil)
    var threadsResponse = ChatHomeThreadsResponse(homeConversationID: nil, threads: [])
    var ordinaryConversations: [ChatConversationSummary] = []
    var messagesJSONByConversation: [String: [[String: Any]]] = [:]
    var activeTurnsByConversation: [String: [[String: Any]]] = [:]
    var startThreadResult: ChatStartThreadResult?
    var startTurnResult: ChatTurnStart?
    var startTurnError: Error?
    var streamEvents: [ChatStreamEvent] = []
    var streamSequences: [[ChatStreamEvent]] = []
    var streamHandler: ((String, Int) -> [ChatStreamEvent])?

    var getHomeCallCount = 0
    var startedTurns: [(turnID: String, prompt: String, conversationID: String)] = []
    var steeredTurns: [(turnID: String, conversationID: String, prompt: String, inputID: String?)] = []
    var subscribeFromSeqs: [Int] = []
    var acknowledgedSeqs: [(conversationID: String, seq: Int)] = []
    var markedRead: [(conversationID: String, messageID: Int?)] = []
    var confirmedTools: [(requestID: String, conversationID: String?, approved: Bool)] = []

    func getHome() async throws -> ChatHomeResponse {
        getHomeCallCount += 1
        return homeResponse
    }

    func listHomeThreads() async throws -> ChatHomeThreadsResponse {
        threadsResponse
    }

    func listRecentOrdinaryConversations() async throws -> [ChatConversationSummary] {
        ordinaryConversations
    }

    func getMessages(
        conversationID: String,
        includeConversationProfile _: Bool,
        limit _: Int
    ) async throws -> ChatConversationMessagesResponse {
        let rows = messagesJSONByConversation[conversationID] ?? []
        let activeTurns = activeTurnsByConversation[conversationID] ?? []
        var payload: [String: Any] = [
            "conversation_id": conversationID,
            "messages": rows,
            "count": rows.count,
            "total_messages": rows.count,
            "active_turns": activeTurns,
            "conversation_kind": conversationID == homeResponse.conversationID ? "home" : "thread",
            "latest_user_profile_id": "default_assistant",
        ]
        if let thread = threadsResponse.threads.first(where: { $0.conversationID == conversationID }) {
            payload["thread"] = [
                "conversation_id": thread.conversationID,
                "home_conversation_id": thread.homeConversationID,
                "title": thread.title,
                "profile_id": thread.profileID,
                "state": "waiting",
                "created_at": "2026-12-19T10:00:00Z",
                "updated_at": "2026-12-19T10:00:00Z",
                "unread_count": thread.unreadCount,
            ]
        }
        let data = try JSONSerialization.data(withJSONObject: payload)
        return try JSONDecoder.chatDecoder.decode(ChatConversationMessagesResponse.self, from: data)
    }

    func startHomeThread(_ start: HomeThreadStart) async throws -> ChatStartThreadResult {
        if let startThreadResult {
            return startThreadResult
        }
        throw ChatAPIError.validation("Missing fake startThreadResult")
    }

    func startTurn(
        turnID: String,
        prompt: String,
        conversationID: String,
        profileID _: String?,
        attachments _: [ChatAttachment],
        modelTier _: String?
    ) async throws -> ChatTurnStart {
        startedTurns.append((turnID, prompt, conversationID))
        if let startTurnError {
            throw startTurnError
        }
        return startTurnResult ?? ChatTurnStart(
            conversationID: conversationID,
            firstSeq: 1,
            alreadyComplete: false,
            incomplete: false
        )
    }

    func steerTurn(
        turnID: String,
        conversationID: String,
        prompt: String,
        inputID: String?
    ) async throws -> ChatTurnSteerResult {
        steeredTurns.append((turnID, conversationID, prompt, inputID))
        return ChatTurnSteerResult(turnID: turnID, conversationID: conversationID, accepted: true)
    }

    func cancelTurn(turnID: String, conversationID: String) async throws -> ChatTurnCancelResult {
        ChatTurnCancelResult(turnID: turnID, conversationID: conversationID, status: "cancelled", alreadyComplete: false)
    }

    func subscribeToTurn(
        conversationID: String,
        fromSeq: Int,
        ackSeq _: Int?,
        eventTypes _: [String]?
    ) async throws -> AsyncThrowingStream<ChatStreamEvent, Error> {
        subscribeFromSeqs.append(fromSeq)
        let batch: [ChatStreamEvent] = if let streamHandler {
            streamHandler(conversationID, fromSeq)
        } else if !streamSequences.isEmpty {
            streamSequences.removeFirst()
        } else {
            streamEvents
        }
        return AsyncThrowingStream { continuation in
            for event in batch {
                continuation.yield(event)
            }
            continuation.finish()
        }
    }

    func acknowledge(conversationID: String, ackSeq: Int) async throws {
        acknowledgedSeqs.append((conversationID, ackSeq))
    }

    func markConversationRead(conversationID: String, throughMessageID: Int?) async throws -> ChatMarkReadResponse {
        markedRead.append((conversationID, throughMessageID))
        return ChatMarkReadResponse(conversationID: conversationID, unreadCount: 0)
    }

    func confirmTool(requestID: String, conversationID: String?, approved: Bool) async throws {
        confirmedTools.append((requestID, conversationID, approved))
    }
}
