import Foundation
import XCTest

@testable import FamilyAssistant

@MainActor
final class ConfirmationModalModelTests: XCTestCase {
    private let serverURL = "https://assistant.example.test"
    private let apiToken = "modal-api-token"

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

    func testLoadFetchesConfirmationDetail() async throws {
        ChatMockBackendURLProtocol.respond { request in
            XCTAssertEqual(request.httpMethod, "GET")
            XCTAssertEqual(request.url?.path, "/api/v1/chat/confirmations/confirm_abc")
            return .json(Self.detailJSON(status: "pending"))
        }

        let model = makeModel(requestID: "confirm_abc")
        await model.load()

        let detail = try XCTUnwrap(model.detail)
        XCTAssertEqual(detail.toolName, "add_or_update_note")
        XCTAssertEqual(detail.status, .pending)
        let title = try XCTUnwrap(detail.args["title"])
        XCTAssertEqual(title, .string("Trip"))
        XCTAssertTrue(model.canDecide)
        XCTAssertEqual(model.promptText, "Create a note for this itinerary?")
        XCTAssertNil(model.statusMessage)
    }

    func testResolvedConfirmationIsReadOnly() async {
        ChatMockBackendURLProtocol.respond { _ in
            .json(Self.detailJSON(status: "approved"))
        }

        let model = makeModel(requestID: "confirm_done")
        await model.load()

        XCTAssertFalse(model.canDecide)
        XCTAssertEqual(model.statusMessage, "This request was already approved.")
    }

    func testExpiredConfirmationIsReadOnly() async {
        ChatMockBackendURLProtocol.respond { _ in
            .json(Self.detailJSON(status: "expired"))
        }

        let model = makeModel(requestID: "confirm_old")
        await model.load()

        XCTAssertFalse(model.canDecide)
        XCTAssertEqual(model.statusMessage, "This request has expired.")
    }

    func testDecisionsDisabledOnceDeadlinePasses() async {
        // detailJSON reports time_remaining_seconds: 1800.
        var clock = Date(timeIntervalSince1970: 1_000_000)
        ChatMockBackendURLProtocol.respond { _ in
            .json(Self.detailJSON(status: "pending"))
        }

        let model = makeModel(requestID: "confirm_abc", now: { clock })
        await model.load()

        XCTAssertTrue(model.canDecide)
        XCTAssertFalse(model.didExpire)

        clock = clock.addingTimeInterval(2000)
        model.refreshExpiry()

        XCTAssertTrue(model.didExpire)
        XCTAssertFalse(model.canDecide)
        XCTAssertEqual(model.statusMessage, "This request has expired.")
    }

    func testLoadFailureFallsBackToNotificationBody() async {
        ChatMockBackendURLProtocol.respond { _ in
            .json(#"{"detail":"not found"}"#, statusCode: 404)
        }

        let model = makeModel(requestID: "confirm_missing", body: "Original body")
        await model.load()

        XCTAssertNil(model.detail)
        XCTAssertTrue(model.canDecide)
        XCTAssertEqual(model.promptText, "Original body")
    }

    func testSubmitApprovalPostsToConfirmEndpoint() async throws {
        var capturedPayload: [String: Any]?
        ChatMockBackendURLProtocol.respond { request in
            if request.url?.path == "/api/v1/chat/confirm_tool" {
                capturedPayload = try Self.jsonObject(from: request) as? [String: Any]
                return .json(#"{"success":true}"#)
            }
            return .json(Self.detailJSON(status: "pending"))
        }

        let model = makeModel(requestID: "confirm_abc", conversationID: "web_conv_2")
        let shouldDismiss = await model.submit(approved: true)

        XCTAssertTrue(shouldDismiss)
        XCTAssertTrue(model.didResolve)
        let payload = try XCTUnwrap(capturedPayload)
        XCTAssertEqual(payload["request_id"] as? String, "confirm_abc")
        XCTAssertEqual(payload["approved"] as? Bool, true)
        XCTAssertEqual(payload["conversation_id"] as? String, "web_conv_2")
        XCTAssertEqual(payload["approving_interface"] as? String, "ios")
    }

    func testSubmitRejectionPostsRejection() async throws {
        var capturedApproved: Bool?
        ChatMockBackendURLProtocol.respond { request in
            let payload = try Self.jsonObject(from: request) as? [String: Any]
            capturedApproved = payload?["approved"] as? Bool
            return .json(#"{"success":true}"#)
        }

        let model = makeModel(requestID: "confirm_abc")
        let shouldDismiss = await model.submit(approved: false)

        XCTAssertTrue(shouldDismiss)
        XCTAssertEqual(capturedApproved, false)
    }

    func testSubmitFailureSurfacesErrorAndDoesNotDismiss() async {
        ChatMockBackendURLProtocol.respond { _ in
            .json(#"{"detail":"already handled"}"#, statusCode: 409)
        }

        let model = makeModel(requestID: "confirm_abc")
        let shouldDismiss = await model.submit(approved: false)

        XCTAssertFalse(shouldDismiss)
        XCTAssertFalse(model.didResolve)
        XCTAssertNotNil(model.errorMessage)
    }

    func testPresentationPolicyKeepsCompactConfirmationsInBanner() {
        let noArgs = makePendingConfirmation(
            requestID: "req_no_args",
            prompt: "Delete event 'Dentist' on Tuesday at 10am?",
            args: [:]
        )
        XCTAssertFalse(ConfirmationPresentationPolicy.needsFullScreen(noArgs))

        let shortArgs = makePendingConfirmation(
            requestID: "req_short_args",
            prompt: "Turn on kitchen light?",
            args: ["entity_id": .string("light.kitchen")]
        )
        XCTAssertFalse(ConfirmationPresentationPolicy.needsFullScreen(shortArgs))
    }

    func testPresentationPolicyRequiresFullScreenForLargeOrStructuredArguments() {
        let manyArgs = makePendingConfirmation(
            requestID: "req_many_args",
            prompt: "Send email?",
            args: [
                "to": .string("alice@example.com"),
                "subject": .string("Hello"),
                "body": .string("Short note"),
            ]
        )
        XCTAssertTrue(ConfirmationPresentationPolicy.needsFullScreen(manyArgs))

        let longSingleArg = makePendingConfirmation(
            requestID: "req_long_arg",
            prompt: "Fetch URL?",
            args: ["url": .string(String(repeating: "a", count: 90))]
        )
        XCTAssertTrue(ConfirmationPresentationPolicy.needsFullScreen(longSingleArg))

        let multilineArg = makePendingConfirmation(
            requestID: "req_multiline",
            prompt: "Update note?",
            args: ["content": .string("Line 1\nLine 2\nLine 3\nLine 4\nLine 5")]
        )
        XCTAssertTrue(ConfirmationPresentationPolicy.needsFullScreen(multilineArg))

        let nestedObjectArg = makePendingConfirmation(
            requestID: "req_nested",
            prompt: "Call Home Assistant?",
            args: [
                "data": .object([
                    "a": .number(1),
                    "b": .number(2),
                    "c": .number(3),
                ]),
            ]
        )
        XCTAssertTrue(ConfirmationPresentationPolicy.needsFullScreen(nestedObjectArg))

        let longPrompt = makePendingConfirmation(
            requestID: "req_long_prompt",
            prompt: String(repeating: "Detailed explanation. ", count: 15),
            args: [:]
        )
        XCTAssertTrue(ConfirmationPresentationPolicy.needsFullScreen(longPrompt))
    }

    func testNextAutoFullScreenSkipsAlreadyPresentedConfirmations() {
        let compact = makePendingConfirmation(
            requestID: "req_compact",
            prompt: "Short?",
            args: ["id": .string("1")]
        )
        let large1 = makePendingConfirmation(
            requestID: "req_large_1",
            prompt: "Send email?",
            args: ["body": .string(String(repeating: "word ", count: 30))]
        )
        let large2 = makePendingConfirmation(
            requestID: "req_large_2",
            prompt: "Create note?",
            args: ["content": .string("1\n2\n3\n4\n5")]
        )

        let first = ConfirmationPresentationPolicy.nextAutoFullScreenConfirmation(
            from: [compact, large1, large2],
            alreadyAutoPresented: []
        )
        XCTAssertEqual(first?.requestID, "req_large_1")

        let second = ConfirmationPresentationPolicy.nextAutoFullScreenConfirmation(
            from: [compact, large1, large2],
            alreadyAutoPresented: ["req_large_1"]
        )
        XCTAssertEqual(second?.requestID, "req_large_2")

        let none = ConfirmationPresentationPolicy.nextAutoFullScreenConfirmation(
            from: [compact, large1, large2],
            alreadyAutoPresented: ["req_large_1", "req_large_2"]
        )
        XCTAssertNil(none)
    }

    func testFormattedArgumentValueUnwrapsStringsAndPrettyPrintsStructuredJSON() {
        XCTAssertEqual(
            ConfirmationPresentationPolicy.formattedArgumentValue(.string("Line 1\nLine 2")),
            "Line 1\nLine 2"
        )
        XCTAssertEqual(
            ConfirmationPresentationPolicy.formattedArgumentValue(.number(42)),
            "42"
        )
        let pretty = ConfirmationPresentationPolicy.formattedArgumentValue(
            .object(["z": .bool(true), "a": .string("first")])
        )
        XCTAssertTrue(pretty.contains("\n"), "Structured JSON should be pretty-printed")
        let aRange = pretty.range(of: "\"a\"")
        let zRange = pretty.range(of: "\"z\"")
        XCTAssertNotNil(aRange)
        XCTAssertNotNil(zRange)
        if let aRange, let zRange {
            XCTAssertLessThan(aRange.lowerBound, zRange.lowerBound, "Keys should be sorted")
        }
    }

    func testDisplayTextCapsOversizedPayloadsAndFormatsTimeRemaining() {
        let short = ConfirmationPresentationPolicy.displayText("hello", limit: 10)
        XCTAssertEqual(short.text, "hello")
        XCTAssertFalse(short.wasTruncated)

        let long = ConfirmationPresentationPolicy.displayText("0123456789abcdef", limit: 10)
        XCTAssertEqual(long.text, "0123456789\n…")
        XCTAssertTrue(long.wasTruncated)

        XCTAssertEqual(ConfirmationPresentationPolicy.formatTimeRemaining(45), "45s")
        XCTAssertEqual(ConfirmationPresentationPolicy.formatTimeRemaining(120), "2m")
        XCTAssertEqual(ConfirmationPresentationPolicy.formatTimeRemaining(125), "2m 5s")
        XCTAssertEqual(ConfirmationPresentationPolicy.formatTimeRemaining(3600), "1h")
        XCTAssertEqual(ConfirmationPresentationPolicy.formatTimeRemaining(3660), "1h 1m")
    }

    private func makePendingConfirmation(
        requestID: String,
        prompt: String,
        args: [String: JSONValue]
    ) -> ChatPendingConfirmation {
        ChatPendingConfirmation(
            requestID: requestID,
            toolName: "test_tool",
            toolCallID: "call_\(requestID)",
            confirmationPrompt: prompt,
            args: args,
            createdAt: nil,
            expiresAt: nil,
            timeoutSeconds: 300,
            timeRemainingSeconds: 295
        )
    }

    private func makeModel(
        requestID: String,
        conversationID: String? = nil,
        body: String = "Notification body",
        now: @escaping () -> Date = Date.init
    ) -> ConfirmationModalModel {
        let authManager = AuthManager()
        authManager.serverURL = serverURL
        return ConfirmationModalModel(
            request: PendingConfirmationModal(
                requestID: requestID,
                conversationID: conversationID,
                title: "Confirmation needed",
                body: body
            ),
            authManager: authManager,
            now: now
        )
    }

    private func resetStoredAuth() {
        KeychainHelper.delete(key: "fa_api_token")
        KeychainHelper.delete(key: "fa_refresh_token")
        UserDefaults.standard.removeObject(forKey: "fa_token_expiry")
        UserDefaults.standard.removeObject(forKey: "fa_server_url")
    }

    private static func detailJSON(status: String) -> String {
        """
        {
          "request_id": "confirm_abc",
          "tool_name": "add_or_update_note",
          "tool_call_id": "tool-call-123",
          "confirmation_prompt": "Create a note for this itinerary?",
          "args": {"title": "Trip", "content": "Flight lands at 6pm"},
          "status": "\(status)",
          "created_at": "2026-06-08T12:00:00Z",
          "expires_at": "2026-06-08T12:30:00Z",
          "time_remaining_seconds": 1800.0
        }
        """
    }

    private static func jsonObject(from request: URLRequest) throws -> Any {
        try JSONSerialization.jsonObject(with: request.bodyData)
    }
}
