import Foundation
import UserNotifications
import XCTest

@testable import FamilyAssistant

@MainActor
final class AskUserQuestionTests: XCTestCase {
    override func setUp() {
        super.setUp()
        resetStoredAuth()
        resetStoredNotificationState()
        URLProtocol.registerClass(AskQuestionBackendURLProtocol.self)
        AskQuestionBackendURLProtocol.reset()
    }

    override func tearDown() {
        AskQuestionBackendURLProtocol.reset()
        URLProtocol.unregisterClass(AskQuestionBackendURLProtocol.self)
        resetStoredAuth()
        resetStoredNotificationState()
        super.tearDown()
    }

    func testDynamicCategoryBuildsExactQuestionOptionButtonsAndReply() throws {
        let userInfo: [AnyHashable: Any] = [
            "request_id": "q_abc123",
            "conversation_id": "conv_1",
            "question_options": ["Saturday", "Sunday", "Next week", "Ignored 4th"],
            "allow_free_text": true,
        ]

        let category = try XCTUnwrap(
            NotificationActionBuilder.dynamicCategory(
                from: userInfo,
                fallbackCategory: NotificationCategoryID.question
            )
        )

        XCTAssertEqual(category.identifier, "FAMILY_ASSISTANT_QUESTION_q_abc123")
        XCTAssertEqual(category.actions.count, 4)
        XCTAssertEqual(category.actions[0].identifier, "FAMILY_ASSISTANT_QUESTION_OPTION_0")
        XCTAssertEqual(category.actions[0].title, "Saturday")
        XCTAssertEqual(category.actions[1].title, "Sunday")
        XCTAssertEqual(category.actions[2].title, "Next week")
        XCTAssertTrue(category.actions[3] is UNTextInputNotificationAction)
        XCTAssertEqual(category.actions[3].identifier, NotificationActionID.questionReply)
    }

    func testDynamicCategoryRespectsAllowFreeTextFalse() throws {
        let userInfo: [AnyHashable: Any] = [
            "request_id": "q_no_free",
            "question_options": ["Approve", "Decline"],
            "allow_free_text": false,
        ]

        let category = try XCTUnwrap(
            NotificationActionBuilder.dynamicCategory(
                from: userInfo,
                fallbackCategory: NotificationCategoryID.question
            )
        )

        XCTAssertEqual(category.actions.count, 2)
        XCTAssertFalse(category.actions.contains { $0 is UNTextInputNotificationAction })
    }

    func testDynamicCategoryBuildsSuggestedResponseActionsOnMessage() throws {
        let userInfo: [AnyHashable: Any] = [
            "conversation_id": "conv_7",
            "turn_id": "turn_99",
            "suggested_responses": ["Track package", "Add reminder"],
            "allow_free_text": true,
        ]

        let category = try XCTUnwrap(
            NotificationActionBuilder.dynamicCategory(
                from: userInfo,
                fallbackCategory: NotificationCategoryID.message
            )
        )

        XCTAssertEqual(category.identifier, "FAMILY_ASSISTANT_MESSAGE_turn_99")
        XCTAssertEqual(category.actions.count, 3)
        XCTAssertEqual(category.actions[0].identifier, "FAMILY_ASSISTANT_SUGGESTION_0")
        XCTAssertEqual(category.actions[0].title, "Track package")
        XCTAssertEqual(category.actions[1].title, "Add reminder")
        XCTAssertEqual(category.actions[2].identifier, NotificationActionID.messageReply)
    }

    func testMergedCategoriesPreservesStaticAndCapsDynamic() {
        var existing = NotificationActionBuilder.staticCategories()
        for i in 1...5 {
            existing.insert(
                UNNotificationCategory(
                    identifier: "FAMILY_ASSISTANT_QUESTION_q_\(i)",
                    actions: [],
                    intentIdentifiers: [],
                    options: []
                )
            )
        }
        let newest = UNNotificationCategory(
            identifier: "FAMILY_ASSISTANT_QUESTION_q_99",
            actions: [],
            intentIdentifiers: [],
            options: []
        )

        let merged = NotificationActionBuilder.mergedCategories(
            existing: existing,
            adding: newest,
            maxDynamic: 3
        )

        let ids = Set(merged.map(\.identifier))
        XCTAssertTrue(ids.contains(NotificationCategoryID.confirmation))
        XCTAssertTrue(ids.contains(NotificationCategoryID.question))
        XCTAssertTrue(ids.contains(NotificationCategoryID.message))
        XCTAssertTrue(ids.contains("FAMILY_ASSISTANT_QUESTION_q_99"))
        let dynamicCount = ids.filter { NotificationCategoryID.isDynamicCategory($0) }.count
        XCTAssertEqual(dynamicCount, 3)
    }

    func testParseActionHandlesQuestionOptionsRepliesAndSuggestions() {
        XCTAssertEqual(
            NotificationActionBuilder.parseAction(
                actionIdentifier: "FAMILY_ASSISTANT_QUESTION_OPTION_1",
                userInfo: ["request_id": "q_1", "conversation_id": "c_1"]
            ),
            .questionOption(requestID: "q_1", optionIndex: 1, conversationID: "c_1")
        )
        XCTAssertEqual(
            NotificationActionBuilder.parseAction(
                actionIdentifier: NotificationActionID.questionReply,
                userInfo: ["request_id": "q_1", "conversation_id": "c_1"],
                userText: "  After 3pm  "
            ),
            .questionReply(requestID: "q_1", text: "After 3pm", conversationID: "c_1")
        )
        XCTAssertEqual(
            NotificationActionBuilder.parseAction(
                actionIdentifier: "FAMILY_ASSISTANT_SUGGESTION_0",
                userInfo: [
                    "conversation_id": "c_2",
                    "suggested_responses": ["Yes, add it", "Skip"],
                ]
            ),
            .suggestedResponse(conversationID: "c_2", prompt: "Yes, add it")
        )
    }

    func testNotificationManagerSubmitsQuestionOptionAndAwaitsCompletion() async throws {
        seedStoredAuth()
        let authManager = makeAuthManager()
        let manager = NotificationManager()
        manager.bind(authManager: authManager)

        var capturedPath: String?
        var capturedPayload: [String: Any]?
        AskQuestionBackendURLProtocol.respond { request in
            capturedPath = request.url?.path
            capturedPayload = Self.jsonObject(from: request) as? [String: Any]
            return .json(Self.answeredQuestionResponseJSON)
        }

        await manager.handleNotificationActionAsync(
            actionIdentifier: "FAMILY_ASSISTANT_QUESTION_OPTION_1",
            categoryIdentifier: "FAMILY_ASSISTANT_QUESTION_q_123",
            title: "Pick a day",
            body: "Which day works?",
            userInfo: [
                "request_id": "q_123",
                "conversation_id": "conv_42",
                "question_options": ["Saturday", "Sunday"],
            ]
        )

        XCTAssertEqual(capturedPath, "/api/v1/chat/questions/q_123/answer")
        XCTAssertEqual(capturedPayload?["option_index"] as? Int, 1)
        XCTAssertEqual(capturedPayload?["interface"] as? String, "ios_notification")
        XCTAssertNil(manager.errorMessage)
    }

    func testNotificationManagerSubmitsSuggestedResponseStartsTurn() async throws {
        seedStoredAuth()
        let authManager = makeAuthManager()
        let manager = NotificationManager()
        manager.bind(authManager: authManager)

        var capturedPath: String?
        var capturedPayload: [String: Any]?
        AskQuestionBackendURLProtocol.respond { request in
            capturedPath = request.url?.path
            capturedPayload = Self.jsonObject(from: request) as? [String: Any]
            return .json(#"{"turn_id":"t_1","conversation_id":"conv_42","first_seq":0}"#)
        }

        await manager.handleNotificationActionAsync(
            actionIdentifier: "FAMILY_ASSISTANT_SUGGESTION_0",
            categoryIdentifier: "FAMILY_ASSISTANT_MESSAGE_t_0",
            title: "New message",
            body: "Your package arrives tomorrow.",
            userInfo: [
                "conversation_id": "conv_42",
                "suggested_responses": ["Track package", "Add reminder"],
            ]
        )

        XCTAssertEqual(capturedPath, "/api/v1/chat/turns")
        XCTAssertEqual(capturedPayload?["conversation_id"] as? String, "conv_42")
        XCTAssertEqual(capturedPayload?["prompt"] as? String, "Track package")
        XCTAssertNil(manager.errorMessage)
    }

    func testDefaultTapOnDynamicQuestionCategoryOpensQuestionModal() throws {
        let manager = NotificationManager()

        manager.handleNotificationAction(
            actionIdentifier: UNNotificationDefaultActionIdentifier,
            categoryIdentifier: "FAMILY_ASSISTANT_QUESTION_q_555",
            title: "Confirm plan",
            body: "Which option do you prefer?",
            userInfo: ["request_id": "q_555", "conversation_id": "conv_9"]
        )

        let modal = try XCTUnwrap(manager.pendingQuestionModal)
        XCTAssertEqual(modal.requestID, "q_555")
        XCTAssertEqual(modal.conversationID, "conv_9")
        XCTAssertNil(manager.pendingNavigationPath)
    }

    func testSSEParserDecodesUserQuestionAndSuggestedResponses() throws {
        let parser = SSEParser()

        let questionSSE = ServerSentEvent(
            event: "user_question_request",
            data: Self.pendingQuestionJSON
        )
        let qEvent = parser.decode(questionSSE)
        XCTAssertEqual(qEvent.type, .userQuestionRequest)
        XCTAssertEqual(qEvent.userQuestion?.requestID, "q_123")
        XCTAssertEqual(qEvent.userQuestion?.questions.first?.options.count, 2)

        let chipsSSE = ServerSentEvent(
            event: "suggested_responses",
            data: #"{"turn_id":"t_5","seq":12,"suggestions":["Yes","No thanks"]}"#
        )
        let cEvent = parser.decode(chipsSSE)
        XCTAssertEqual(cEvent.type, .suggestedResponses)
        XCTAssertEqual(cEvent.suggestedResponses, ["Yes", "No thanks"])
    }

    func testQuestionModalModelLoadsAndSubmitsAnswer() async throws {
        seedStoredAuth()
        let authManager = makeAuthManager()
        let modal = PendingQuestionModal(
            requestID: "q_123",
            conversationID: "conv_42",
            title: "Pick a day",
            body: "Which day works?"
        )
        let model = QuestionModalModel(request: modal, authManager: authManager)

        AskQuestionBackendURLProtocol.respond { request in
            if request.httpMethod == "GET" {
                return .json(Self.pendingQuestionJSON)
            }
            return .json(Self.answeredQuestionResponseJSON)
        }

        await model.load()
        XCTAssertEqual(model.question?.requestID, "q_123")
        XCTAssertEqual(model.question?.status, .pending)

        let resp = try await model.submitAnswer(answers: nil, freeText: nil, optionIndex: 1)
        XCTAssertEqual(resp.status, "answered")
        XCTAssertEqual(model.question?.status, .answered)
        XCTAssertTrue(model.didSubmit)
    }

    // MARK: - Helpers

    private static let pendingQuestionJSON = """
    {
      "request_id": "q_123",
      "status": "pending",
      "conversation_id": "conv_42",
      "turn_id": "t_1",
      "title": "Pick a day",
      "questions": [
        {
          "id": "q1",
          "header": "Day",
          "question": "Which day works?",
          "options": [
            {"label": "Saturday", "description": "Morning"},
            {"label": "Sunday", "description": "Afternoon"}
          ],
          "multi_select": false,
          "allow_other": true
        }
      ],
      "created_at": "2026-12-13T00:00:00Z",
      "updated_at": "2026-12-13T00:00:00Z"
    }
    """

    private static let answeredQuestionResponseJSON = """
    {
      "status": "answered",
      "conversation_id": "conv_42",
      "turn_id": "t_2",
      "question": {
        "request_id": "q_123",
        "status": "answered",
        "conversation_id": "conv_42",
        "turn_id": "t_1",
        "title": "Pick a day",
        "questions": [
          {
            "id": "q1",
            "header": "Day",
            "question": "Which day works?",
            "options": [
              {"label": "Saturday", "description": "Morning"},
              {"label": "Sunday", "description": "Afternoon"}
            ],
            "multi_select": false,
            "allow_other": true
          }
        ],
        "answers": {"q1": ["Sunday"]},
        "answer_text": "Sunday",
        "answer_turn_id": "t_2",
        "created_at": "2026-12-13T00:00:00Z",
        "updated_at": "2026-12-13T00:00:01Z"
      }
    }
    """

    func testCollectStructuredAnswersIgnoresHiddenOtherText() {
        let questions = [
            ChatUserQuestionItem(
                id: "day",
                header: "Day",
                question: "Which day?",
                options: [
                    ChatUserQuestionOption(label: "Saturday", description: nil),
                    ChatUserQuestionOption(label: "Sunday", description: nil),
                ],
                multiSelect: false,
                allowOther: true
            ),
            ChatUserQuestionItem(
                id: "time",
                header: "Time",
                question: "Which time?",
                options: [
                    ChatUserQuestionOption(label: "Morning", description: nil),
                    ChatUserQuestionOption(label: "Evening", description: nil),
                ],
                multiSelect: false,
                allowOther: true
            ),
        ]

        // Hidden custom text on "day" must be ignored once Other is closed.
        let collected = AskUserQuestionCardView.collectStructuredAnswers(
            questions: questions,
            selectedByQ: ["day": ["Sunday"]],
            otherOpenByQ: ["day": false, "time": true],
            otherTextByQ: ["day": "Friday", "time": "Late afternoon"]
        )

        XCTAssertEqual(collected["day"], ["Sunday"])
        XCTAssertEqual(collected["time"], ["Late afternoon"])

        // Multi-question completeness requires an answer for every question.
        XCTAssertFalse(
            AskUserQuestionCardView.areAllQuestionsAnswered(
                questions: questions,
                selectedByQ: ["day": ["Sunday"]],
                otherOpenByQ: ["day": false, "time": false],
                otherTextByQ: ["day": "", "time": "Hidden"]
            )
        )
        XCTAssertTrue(
            AskUserQuestionCardView.areAllQuestionsAnswered(
                questions: questions,
                selectedByQ: ["day": ["Sunday"]],
                otherOpenByQ: ["day": false, "time": true],
                otherTextByQ: ["day": "", "time": "Late afternoon"]
            )
        )
    }

    func testSendSuggestedResponsePreservesDraftAndAnchorsHomeThread() async {
        seedStoredAuth()
        let authManager = makeAuthManager()
        AskQuestionBackendURLProtocol.respond { request in
            if request.url?.path.hasSuffix("/messages") == true {
                return .json(#"{"conversation_id":"web_home_1","messages":[],"count":0,"total_messages":0,"conversation_kind":"home"}"#)
            }
            return .json(#"{"detail":"unexpected"}"#, status: 404)
        }
        var startedThread: HomeThreadStart?
        let vm = ChatViewModel(
            authManager: authManager,
            conversationID: "web_home_1",
            role: .home
        )
        await vm.selectConversation("web_home_1")
        vm.startHomeThread = { start in
            startedThread = start
            return true
        }
        vm.draftText = "Unsent composer draft"

        await vm.sendSuggestedResponse("Add to calendar", anchorMessageID: 77)

        XCTAssertEqual(vm.draftText, "Unsent composer draft")
        XCTAssertEqual(startedThread?.prompt, "Add to calendar")
        XCTAssertEqual(startedThread?.anchorMessageID, 77)
        XCTAssertEqual(startedThread?.includeContext, true)
    }

    func testShouldSuppressFallbackSegmentsPreservesStreamedProse() {
        let liveMessage = ChatMessage(
            id: "local_assistant_1",
            role: .assistant,
            text: "I checked your calendar and found two open slots.",
            createdAt: Date(),
            toolCalls: [],
            attachments: [],
            isLoading: false,
            status: .running
        )
        XCTAssertFalse(
            AskUserQuestionCardView.shouldSuppressFallbackSegments(
                for: liveMessage,
                hasLiveQuestion: true
            )
        )

        let persistedFallback = ChatMessage(
            id: "msg_42",
            role: .assistant,
            text: "Which day works best?\n  1. Saturday\n  2. Sunday",
            createdAt: Date(),
            toolCalls: [],
            attachments: [],
            isLoading: false,
            status: .complete
        )
        XCTAssertTrue(
            AskUserQuestionCardView.shouldSuppressFallbackSegments(
                for: persistedFallback,
                hasLiveQuestion: true
            )
        )
    }

    func testReconcileUserQuestionsOverwritesStalePendingCacheWithAnsweredHistory() {
        seedStoredAuth()
        let authManager = makeAuthManager()
        let vm = ChatViewModel(authManager: authManager)

        let item = ChatUserQuestionItem(
            id: "q1",
            header: "Day",
            question: "Which day?",
            options: [
                ChatUserQuestionOption(label: "Saturday", description: nil),
                ChatUserQuestionOption(label: "Sunday", description: nil),
            ],
            multiSelect: false,
            allowOther: true
        )
        let pending = ChatUserQuestion(
            requestID: "q_stale_1",
            status: .pending,
            conversationID: "conv_1",
            turnID: "t_1",
            toolCallID: nil,
            processingProfileID: nil,
            title: "Pick a day",
            questions: [item],
            answers: nil,
            answerText: nil,
            answerTurnID: nil,
            answeredAt: nil,
            answeredViaInterface: nil,
            createdAt: nil,
            updatedAt: nil
        )
        let answered = ChatUserQuestion(
            requestID: "q_stale_1",
            status: .answered,
            conversationID: "conv_1",
            turnID: "t_1",
            toolCallID: nil,
            processingProfileID: nil,
            title: "Pick a day",
            questions: [item],
            answers: ["q1": ["Sunday"]],
            answerText: "Sunday",
            answerTurnID: "t_2",
            answeredAt: Date(),
            answeredViaInterface: "web",
            createdAt: nil,
            updatedAt: nil
        )

        // Simulate stale pending entry left behind after a missed SSE answer event.
        vm.userQuestionsByID[pending.requestID] = pending

        let historyMessage = ChatMessage(
            id: "msg_10",
            role: .assistant,
            text: "Pick a day",
            createdAt: Date(),
            toolCalls: [],
            attachments: [],
            isLoading: false,
            status: .complete,
            userQuestionID: answered.requestID,
            userQuestion: answered
        )
        vm.reconcileUserQuestions(
            from: [historyMessage],
            authoritative: [historyMessage],
            replace: true
        )

        XCTAssertEqual(vm.userQuestionsByID["q_stale_1"]?.status, .answered)
        XCTAssertEqual(vm.userQuestionsByID["q_stale_1"]?.answerText, "Sunday")
    }

    private func seedStoredAuth() {
        UserDefaults.standard.set("https://assistant.example.test", forKey: "fa_server_url")
        KeychainHelper.save(key: "fa_api_token", string: "test-api-token")
        KeychainHelper.save(key: "fa_refresh_token", string: "test-refresh-token")
        UserDefaults.standard.set(
            ISO8601DateFormatter().string(from: Date().addingTimeInterval(7200)),
            forKey: "fa_token_expiry"
        )
    }

    private func makeAuthManager() -> AuthManager {
        let manager = AuthManager()
        manager.serverURL = "https://assistant.example.test"
        manager.isAuthenticated = true
        manager.isBootstrapping = false
        return manager
    }

    private func resetStoredAuth() {
        UserDefaults.standard.removeObject(forKey: "fa_server_url")
        UserDefaults.standard.removeObject(forKey: "fa_token_expiry")
        KeychainHelper.delete(key: "fa_api_token")
        KeychainHelper.delete(key: "fa_refresh_token")
    }

    private func resetStoredNotificationState() {
        UserDefaults.standard.removeObject(forKey: "fa_notifications_enabled")
        UserDefaults.standard.removeObject(forKey: "fa_apns_device_token")
        UserDefaults.standard.removeObject(forKey: "fa_installation_id")
    }

    private static func jsonObject(from request: URLRequest) -> Any? {
        if let body = request.httpBody {
            return try? JSONSerialization.jsonObject(with: body)
        }
        guard let stream = request.httpBodyStream else { return nil }
        stream.open()
        defer { stream.close() }
        var data = Data()
        var buffer = [UInt8](repeating: 0, count: 4096)
        while stream.hasBytesAvailable {
            let count = stream.read(&buffer, maxLength: buffer.count)
            if count <= 0 { break }
            data.append(buffer, count: count)
        }
        return try? JSONSerialization.jsonObject(with: data)
    }
}

private final class AskQuestionBackendURLProtocol: URLProtocol {
    enum MockResponse {
        case json(String, status: Int = 200)
    }

    private static let lock = NSLock()
    private static var handler: ((URLRequest) throws -> MockResponse)?

    static func reset() {
        lock.lock()
        handler = nil
        lock.unlock()
    }

    static func respond(_ block: @escaping (URLRequest) throws -> MockResponse) {
        lock.lock()
        handler = block
        lock.unlock()
    }

    override class func canInit(with request: URLRequest) -> Bool {
        request.url?.host == "assistant.example.test"
    }

    override class func canonicalRequest(for request: URLRequest) -> URLRequest {
        request
    }

    override func startLoading() {
        Self.lock.lock()
        let current = Self.handler
        Self.lock.unlock()

        guard let current else {
            client?.urlProtocol(self, didFailWithError: URLError(.badServerResponse))
            return
        }
        do {
            let mock = try current(request)
            switch mock {
            case .json(let body, let status):
                let response = HTTPURLResponse(
                    url: request.url!,
                    statusCode: status,
                    httpVersion: "HTTP/1.1",
                    headerFields: ["Content-Type": "application/json"]
                )!
                client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
                client?.urlProtocol(self, didLoad: Data(body.utf8))
                client?.urlProtocolDidFinishLoading(self)
            }
        } catch {
            client?.urlProtocol(self, didFailWithError: error)
        }
    }

    override func stopLoading() {}
}
