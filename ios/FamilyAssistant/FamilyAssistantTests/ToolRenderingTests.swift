import Foundation
import SwiftUI
import UIKit
import XCTest

@testable import FamilyAssistant

final class ToolRenderingTests: XCTestCase {
    func testRenderMessagesCorrelatesToolCallsResultsAndAttachments() throws {
        let messages = try renderMessages("""
        [
          {
            "internal_id": 10,
            "role": "assistant",
            "content": "I will check.",
            "timestamp": "2026-06-08T12:00:00Z",
            "tool_calls": [
              {
                "id": "call-1",
                "type": "function",
                "function": {
                  "name": "search_notes",
                  "arguments": "{\\"query\\":\\"school\\"}"
                }
              }
            ]
          },
          {
            "internal_id": 11,
            "role": "tool",
            "content": "{\\"status\\":\\"ok\\"}",
            "timestamp": "2026-06-08T12:00:01Z",
            "tool_call_id": "call-1",
            "attachments": [
              {
                "attachment_id": "att-1",
                "name": "notes.md",
                "content_url": "/api/attachments/att-1",
                "mime_type": "text/markdown",
                "size": 42
              }
            ]
          }
        ]
        """)

        XCTAssertEqual(messages.count, 1)
        let toolCall = try XCTUnwrap(messages.first?.toolCalls.first)
        XCTAssertEqual(toolCall.name, "search_notes")
        XCTAssertEqual(toolCall.resultText, #"{"status":"ok"}"#)
        XCTAssertEqual(toolCall.status, .succeeded)
        XCTAssertEqual(toolCall.attachments.first?.name, "notes.md")
    }

    func testRenderMessagesUsesBackendOutcomeAndNeverMarksMissingResultsRunning() throws {
        let messages = try renderMessages("""
        [
          {
            "internal_id": 20,
            "role": "assistant",
            "content": "",
            "timestamp": "2026-06-08T12:00:00Z",
            "tool_calls": [
              {"id": "call-failed", "type": "function", "function": {"name": "add_or_update_note", "arguments": "{}"}},
              {"id": "call-declined", "type": "function", "function": {"name": "delete_note", "arguments": "{}"}},
              {"id": "call-raised", "type": "function", "function": {"name": "get_note", "arguments": "{}"}},
              {"id": "call-missing", "type": "function", "function": {"name": "get_weather", "arguments": "{}"}}
            ]
          },
          {
            "internal_id": 21,
            "role": "tool",
            "content": "Error: Database temporarily unavailable",
            "timestamp": "2026-06-08T12:00:01Z",
            "tool_call_id": "call-failed",
            "tool_outcome": "failed"
          },
          {
            "internal_id": 22,
            "role": "tool",
            "content": "OK. Action cancelled by user for tool 'delete_note'.",
            "timestamp": "2026-06-08T12:00:02Z",
            "tool_call_id": "call-declined",
            "tool_outcome": "rejected"
          },
          {
            "internal_id": 23,
            "role": "tool",
            "content": "Error executing get_note: boom",
            "timestamp": "2026-06-08T12:00:03Z",
            "tool_call_id": "call-raised",
            "error_traceback": "Traceback ..."
          }
        ]
        """)

        let toolCalls = try XCTUnwrap(messages.first?.toolCalls)

        XCTAssertEqual(toolCalls.map(\.status), [.failed, .rejected, .failed, .unknown])
        XCTAssertEqual(toolCalls.first?.resultText, "Error: Database temporarily unavailable")
        XCTAssertFalse(toolCalls.contains { $0.status.isPending })
    }

    func testRenderMessagesKeepsUnansweredCallsOfARunningTurnRunning() throws {
        let messages = try renderMessages("""
        [
          {
            "internal_id": 30,
            "turn_id": "turn-live",
            "role": "assistant",
            "content": "",
            "timestamp": "2026-06-08T12:00:00Z",
            "tool_calls": [
              {"id": "call-live", "type": "function", "function": {"name": "get_weather", "arguments": "{}"}}
            ]
          },
          {
            "internal_id": 31,
            "turn_id": "turn-old",
            "role": "assistant",
            "content": "",
            "timestamp": "2026-06-08T11:00:00Z",
            "tool_calls": [
              {"id": "call-old", "type": "function", "function": {"name": "get_weather", "arguments": "{}"}}
            ]
          }
        ]
        """, runningTurnIDs: ["turn-live"])

        XCTAssertEqual(messages.flatMap(\.toolCalls).map(\.status), [.running, .unknown])
    }

    func testToolStatusLabelsDistinguishEveryOutcome() {
        let statuses: [ChatToolStatus] = [.running, .awaitingApproval, .succeeded, .failed, .rejected, .unknown]

        let labels = statuses.compactMap(\.displayLabel)

        // Success is the quiet state; every other outcome is named, and named differently.
        XCTAssertNil(ChatToolStatus.succeeded.displayLabel)
        XCTAssertEqual(labels.count, statuses.count - 1)
        XCTAssertEqual(Set(labels).count, labels.count)
        XCTAssertEqual(ChatToolStatus(backendOutcome: "succeeded"), .succeeded)
        XCTAssertEqual(ChatToolStatus(backendOutcome: "failed"), .failed)
        XCTAssertEqual(ChatToolStatus(backendOutcome: "rejected"), .rejected)
        XCTAssertNil(ChatToolStatus(backendOutcome: "running"))
        XCTAssertNil(ChatToolStatus(backendOutcome: nil))
    }

    func testRenderMessagesKeepsGenericUnknownToolFallback() throws {
        let messages = try renderMessages("""
        [
          {
            "internal_id": 12,
            "role": "assistant",
            "content": "",
            "timestamp": "2026-06-08T12:00:00Z",
            "tool_calls": [
              {
                "id": "call-unknown",
                "type": "function",
                "arguments": {"value": 1}
              }
            ],
            "metadata": {
              "attachments": [
                {
                  "attachment_id": "att-2",
                  "filename": "image.png",
                  "content_url": "/api/attachments/att-2",
                  "mime_type": "image/png"
                }
              ]
            }
          }
        ]
        """)

        XCTAssertEqual(messages.first?.toolCalls.first?.name, "unknown")
        XCTAssertEqual(messages.first?.toolCalls.first?.argumentsText, #"{"value":1}"#)
        XCTAssertEqual(messages.first?.attachments.first?.type, .image)
    }

    // MARK: - Inline response images

    /// The reported bug: a reply delivered through a chat interface persists a
    /// bare `attachment_reference`, and before the read path resolved it the
    /// client had nothing to go on and drew a paperclip. With the mime type and
    /// URL present the image is hoisted into the reply itself, rather than
    /// living on a strip below it.
    func testAssistantMessageImageAttachmentIsHoistedInline() throws {
        let messages = try renderMessages("""
        [
          {
            "internal_id": 20,
            "role": "assistant",
            "content": "Here is the chart.",
            "timestamp": "2026-07-01T12:00:00Z",
            "attachments": [
              {
                "type": "attachment_reference",
                "attachment_id": "att-image",
                "mime_type": "image/png",
                "content_url": "/api/attachments/att-image",
                "description": "chart.png"
              }
            ]
          }
        ]
        """)

        let images = try XCTUnwrap(messages.first?.inlineImageAttachments)
        XCTAssertEqual(images.map(\.attachmentID), ["att-image"])
        XCTAssertEqual(images.first?.name, "chart.png")
        XCTAssertEqual(images.first?.contentURL, "/api/attachments/att-image")
    }

    /// A tool-produced image comes back on the tool row, which `renderMessages`
    /// folds into the tool call. The tool group collapses once its calls
    /// complete, so leaving the image there hides it on reload; it has to be
    /// hoisted out of the group like the message's own attachments.
    func testToolResultImageIsHoistedOutOfTheCollapsedToolGroup() throws {
        let messages = try renderMessages(chartToolResultJSON())

        let message = try XCTUnwrap(messages.first)
        XCTAssertEqual(message.toolCalls.first?.attachments.map(\.attachmentID), ["att-chart"])
        XCTAssertEqual(message.inlineImageAttachments.map(\.attachmentID), ["att-chart"])
    }

    /// A persisted tool-result row records the mime type but not always a URL.
    /// The id is enough to address it, so the image still renders.
    func testImageWithoutContentURLResolvesItFromTheAttachmentID() throws {
        let messages = try renderMessages("""
        [
          {
            "internal_id": 40,
            "role": "assistant",
            "content": "",
            "timestamp": "2026-07-01T12:00:00Z",
            "attachments": [
              {"type": "tool_result", "attachment_id": "att with space", "mime_type": "image/jpeg"}
            ]
          }
        ]
        """)

        XCTAssertEqual(
            messages.first?.inlineImageAttachments.map(\.contentURL),
            ["/api/attachments/att%20with%20space"]
        )
    }

    /// The live turn appends the response attachment to the assistant bubble,
    /// while the persisted rows carry the same attachment on the tool row. A
    /// message holding both must show the image once.
    func testImageReportedByBothTheMessageAndItsToolCallRendersOnce() {
        let image = makeAttachment(id: "att-dup", type: .image)
        let message = assistantMessage(
            id: "msg-dup",
            text: "Done.",
            toolCalls: [
                toolCall(
                    id: "call-1",
                    name: "attach_to_response",
                    arguments: "{}",
                    result: "ok",
                    attachments: [image]
                ),
            ],
            attachments: [image]
        )

        XCTAssertEqual(message.inlineImageAttachments.map(\.attachmentID), ["att-dup"])
    }

    /// Only images are hoisted. A document keeps its strip, where its name and
    /// download affordance live, and an attachment with no mime type is not
    /// guessed at — nothing here can prove it is an image.
    func testNonImageAndUnprovableAttachmentsAreNotHoisted() throws {
        let messages = try renderMessages("""
        [
          {
            "internal_id": 50,
            "role": "assistant",
            "content": "",
            "timestamp": "2026-07-01T12:00:00Z",
            "attachments": [
              {"type": "tool_result", "attachment_id": "att-doc", "mime_type": "application/pdf"},
              {"type": "attachment_reference", "attachment_id": "att-unknown"}
            ]
          }
        ]
        """)

        let message = try XCTUnwrap(messages.first)
        XCTAssertTrue(message.inlineImageAttachments.isEmpty)
        XCTAssertEqual(message.attachments.map(\.type), [.document, .file])
    }

    /// A bubble is a whole agentic turn, so a turn full of image-producing tool
    /// calls could otherwise stack an unbounded number of full-width images into
    /// one message. Inline hoisting caps at `maxInlineImages` in order.
    func testInlineImagesAreCappedInOrder() {
        let toolCalls = (0..<10).map { index in
            toolCall(
                id: "call-\(index)",
                name: "take_snapshot",
                arguments: "{}",
                result: "ok",
                attachments: [
                    makeAttachment(
                        id: "att-\(index)",
                        name: "snapshot-\(index).png",
                        type: .image
                    ),
                ]
            )
        }
        let message = assistantMessage(
            id: "msg-many",
            text: "Here they are.",
            toolCalls: toolCalls
        )

        let inline = message.inlineImageAttachments
        XCTAssertEqual(inline.count, ChatMessage.maxInlineImages)
        XCTAssertEqual(inline.map(\.attachmentID), (0..<ChatMessage.maxInlineImages).map { "att-\($0)" })
    }

    /// The user's own uploads already render on the user bubble's strip.
    func testUserUploadsAreNotHoisted() throws {
        let messages = try renderMessages("""
        [
          {
            "internal_id": 60,
            "role": "user",
            "content": "Look at this",
            "timestamp": "2026-07-01T12:00:00Z",
            "attachments": [
              {
                "type": "user",
                "attachment_id": "att-upload",
                "mime_type": "image/png",
                "content_url": "/api/attachments/att-upload"
              }
            ]
          }
        ]
        """)

        XCTAssertTrue(try XCTUnwrap(messages.first).inlineImageAttachments.isEmpty)
        XCTAssertTrue(try XCTUnwrap(messages.first).hoistedFileAttachments.isEmpty)
    }

    /// A non-image file produced by a tool (such as a CSV export) must still be
    /// hoisted onto the bubble with a download URL rather than buried inside
    /// the collapsed tool group.
    func testNonImageToolAttachmentIsHoistedWithResolvedDownloadURL() throws {
        let messages = try renderMessages("""
        [
          {
            "internal_id": 61,
            "turn_id": "turn-csv-legacy",
            "role": "assistant",
            "content": "",
            "timestamp": "2026-07-01T12:00:00Z",
            "tool_calls": [
              {"id": "call-csv", "type": "function",
               "function": {"name": "execute_script", "arguments": "{}"}}
            ]
          },
          {
            "internal_id": 62,
            "turn_id": "turn-csv-legacy",
            "role": "tool",
            "tool_call_id": "call-csv",
            "content": "ok",
            "timestamp": "2026-07-01T12:00:01Z",
            "attachments": [
              {
                "type": "tool_result",
                "attachment_id": "att-csv-1",
                "mime_type": "text/csv",
                "description": "mnt_info.csv"
              }
            ]
          },
          {
            "internal_id": 63,
            "turn_id": "turn-csv-legacy",
            "role": "assistant",
            "content": "Downloaded mnt_info.csv.",
            "timestamp": "2026-07-01T12:00:02Z"
          }
        ]
        """)

        let grouped = ChatViewModel.groupToolCallTurns(messages)
        XCTAssertEqual(grouped.count, 2)
        // Legacy turn: closing reply has no attachments, so the tool bubble
        // hoists the CSV file visibly out of its collapsed tool group.
        XCTAssertEqual(grouped[0].hoistedFileAttachments.map(\.attachmentID), ["att-csv-1"])
        XCTAssertEqual(grouped[0].hoistedFileAttachments.first?.contentURL, "/api/attachments/att-csv-1")
        XCTAssertEqual(grouped[0].hoistedFileAttachments.first?.name, "mnt_info.csv")
        XCTAssertTrue(grouped[1].hoistedFileAttachments.isEmpty)
    }

    /// When the closing assistant reply carries the turn's delivered file (or
    /// image), earlier tool-call bubbles of the same turn suppress hoisting it
    /// so the attachment renders once — right on the reply bubble.
    func testClosingReplyAttachmentSuppressesHoistingFromEarlierToolBubbleInSameTurn() throws {
        func deliveredAttachmentsJSON(_ type: String) -> String {
            """
            [
              {
                "type": "\(type)",
                "attachment_id": "att-csv-2",
                "mime_type": "text/csv",
                "description": "mnt_info.csv",
                "content_url": "/api/attachments/att-csv-2"
              },
              {
                "type": "\(type)",
                "attachment_id": "att-img-2",
                "mime_type": "image/png",
                "description": "chart.png",
                "content_url": "/api/attachments/att-img-2"
              }
            ]
            """
        }

        let messages = try renderMessages("""
        [
          {
            "internal_id": 64,
            "turn_id": "turn-csv-new",
            "role": "assistant",
            "content": "",
            "timestamp": "2026-07-01T12:00:00Z",
            "tool_calls": [
              {"id": "call-fetch", "type": "function",
               "function": {"name": "execute_script", "arguments": "{}"}},
              {"id": "call-attach", "type": "function",
               "function": {"name": "attach_to_response", "arguments": "{\\"attachment_ids\\":[\\"att-csv-2\\",\\"att-img-2\\"]}"}}
            ]
          },
          {
            "internal_id": 65,
            "turn_id": "turn-csv-new",
            "role": "tool",
            "tool_call_id": "call-fetch",
            "content": "ok",
            "timestamp": "2026-07-01T12:00:01Z",
            "attachments": \(deliveredAttachmentsJSON("tool_result"))
          },
          {
            "internal_id": 66,
            "turn_id": "turn-csv-new",
            "role": "tool",
            "tool_call_id": "call-attach",
            "content": "{\\"status\\":\\"attachments_queued\\"}",
            "timestamp": "2026-07-01T12:00:02Z",
            "attachments": \(deliveredAttachmentsJSON("tool_result"))
          },
          {
            "internal_id": 67,
            "turn_id": "turn-csv-new",
            "role": "assistant",
            "content": "Downloaded mnt_info.csv and attached it.",
            "timestamp": "2026-07-01T12:00:03Z",
            "attachments": \(deliveredAttachmentsJSON("attachment_reference"))
          }
        ]
        """)

        let grouped = ChatViewModel.groupToolCallTurns(messages)
        XCTAssertEqual(grouped.count, 2)
        // Tool bubble stays collapsed without hoisting duplicates.
        XCTAssertTrue(grouped[0].hoistedFileAttachments.isEmpty)
        XCTAssertTrue(grouped[0].inlineImageAttachments.isEmpty)
        // Closing reply bubble presents both visibly.
        XCTAssertEqual(grouped[1].hoistedFileAttachments.map(\.attachmentID), ["att-csv-2"])
        XCTAssertEqual(grouped[1].inlineImageAttachments.map(\.attachmentID), ["att-img-2"])
    }

    /// The collector decides *what* to show; this checks the bubble actually
    /// draws it. Hosts the production message list against a stubbed backend
    /// serving a real PNG and samples the rendered pixels for the image's own
    /// colour — a paperclip, a placeholder, or an image left inside the
    /// collapsed tool group all fail this.
    @MainActor
    func testAssistantBubbleDrawsTheResponseImageItself() throws {
        let imageColor = UIColor(red: 1, green: 0, blue: 1, alpha: 1)
        seedAuth()
        defer { clearAuth() }
        URLProtocol.registerClass(ChatMockBackendURLProtocol.self)
        defer {
            ChatMockBackendURLProtocol.reset()
            URLProtocol.unregisterClass(ChatMockBackendURLProtocol.self)
        }
        let pngData = try XCTUnwrap(Self.solidImage(color: imageColor).pngData())
        ChatMockBackendURLProtocol.respond { request in
            guard request.url?.path.hasPrefix("/api/attachments/") == true else {
                return .json("{}", statusCode: 404)
            }
            return ChatMockResponse(statusCode: 200, data: pngData, headers: ["Content-Type": "image/png"])
        }

        // The image arrives on the tool row, as it does after a reload — the
        // shape that is otherwise buried in the collapsed tool group.
        let messages = try renderMessages(chartToolResultJSON(assistantContent: "Here is the chart."))

        let viewModel = ChatViewModel(
            authManager: Self.mockAuthManager(),
            errorReporter: ErrorReporter(spoolDirectory: nil)
        )
        let host = UIHostingController(
            rootView: ChatMessageListLayoutProbe(messages: messages, viewModel: viewModel)
        )
        let window = UIWindow(frame: CGRect(x: 0, y: 0, width: 393, height: 852))
        window.rootViewController = host
        window.makeKeyAndVisible()
        host.view.frame = window.bounds
        defer {
            window.isHidden = true
            window.rootViewController = nil
        }

        // The fetch is asynchronous, so pump until the image lands rather than
        // sleeping for a fixed interval.
        var snapshot = Self.snapshot(of: window)
        let deadline = Date(timeIntervalSinceNow: 10)
        while Date() < deadline, !Self.contains(color: imageColor, in: snapshot) {
            RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.1))
            host.view.setNeedsLayout()
            host.view.layoutIfNeeded()
            snapshot = Self.snapshot(of: window)
        }

        let attachment = XCTAttachment(image: snapshot)
        attachment.name = "assistant-bubble-with-response-image"
        attachment.lifetime = .keepAlways
        add(attachment)

        XCTAssertTrue(
            Self.contains(color: imageColor, in: snapshot),
            "The response image was not drawn in the assistant bubble."
        )
    }

    /// Cached image bytes are private to the session that fetched them: a
    /// different deployment must never hit an entry cached from another (the
    /// same attachment id can exist on both, e.g. a restored database), and
    /// logging out must drop them so the next person on this device cannot be
    /// handed them without a re-authorized download.
    func testAttachmentImageCacheIsScopedToItsServerAndClearable() throws {
        let attachment = makeAttachment(id: "att-cache", type: .image)
        let serverOne = "https://one.example.test"
        let serverTwo = "https://two.example.test"
        let image = Self.solidImage(color: .red)
        defer { AttachmentImageCache.clear() }

        AttachmentImageCache.store(image, for: attachment, server: serverOne)

        XCTAssertNotNil(AttachmentImageCache.image(for: attachment, server: serverOne))
        XCTAssertNil(AttachmentImageCache.image(for: attachment, server: serverTwo))

        AttachmentImageCache.clear()
        XCTAssertNil(AttachmentImageCache.image(for: attachment, server: serverOne))
    }

    /// Signing out is not the only way the account behind a session changes: a
    /// terminal 401 latches `authRequired` and the user signs in again in place,
    /// possibly as somebody else, without the authenticated shell ever
    /// unmounting. The cache scope has to move with that transition too, or the
    /// previous account's images stay reachable.
    @MainActor
    func testCacheScopeChangesWhenCredentialsAreRejectedWithoutLogout() {
        let authManager = Self.mockAuthManager()
        let viewModel = ChatViewModel(
            authManager: authManager,
            errorReporter: ErrorReporter(spoolDirectory: nil)
        )
        let before = viewModel.attachmentCacheScope
        XCTAssertFalse(before.isEmpty)

        authManager.markAuthRequired()

        XCTAssertNotEqual(
            viewModel.attachmentCacheScope,
            before,
            "Rejected credentials must invalidate the image cache scope even though logout() is never called."
        )
    }

    /// With no server configured there is nothing to scope an entry to, so
    /// nothing is cached.
    func testAttachmentImageCacheIgnoresEntriesWithoutAServer() {
        let attachment = makeAttachment(id: "att-nowhere", type: .image)
        defer { AttachmentImageCache.clear() }

        AttachmentImageCache.store(Self.solidImage(color: .green), for: attachment, server: "")

        XCTAssertNil(AttachmentImageCache.image(for: attachment, server: ""))
    }

    private func seedAuth() {
        KeychainHelper.save(key: "fa_api_token", string: "render-test-token")
        UserDefaults.standard.set(
            ISO8601DateFormatter().string(from: Date().addingTimeInterval(7200)),
            forKey: "fa_token_expiry"
        )
    }

    private func clearAuth() {
        KeychainHelper.delete(key: "fa_api_token")
        UserDefaults.standard.removeObject(forKey: "fa_token_expiry")
        UserDefaults.standard.removeObject(forKey: "fa_server_url")
    }

    @MainActor
    private static func mockAuthManager() -> AuthManager {
        let authManager = AuthManager()
        // Matches ChatMockBackendURLProtocol's host filter.
        authManager.serverURL = "https://assistant.example.test"
        return authManager
    }

    private static func solidImage(color: UIColor, size: CGSize = CGSize(width: 64, height: 64)) -> UIImage {
        UIGraphicsImageRenderer(size: size).image { context in
            color.setFill()
            context.fill(CGRect(origin: .zero, size: size))
        }
    }

    /// Renders through the layer tree rather than `drawHierarchy`, which returns
    /// a blank image for a window that was never attached to a scene.
    @MainActor
    private static func snapshot(of window: UIWindow) -> UIImage {
        UIGraphicsImageRenderer(bounds: window.bounds).image { context in
            window.layer.render(in: context.cgContext)
        }
    }

    /// Whether any pixel matches `color`, allowing for rendering/colour-space
    /// rounding.
    private static func contains(color: UIColor, in image: UIImage, tolerance: Int = 12) -> Bool {
        guard let cgImage = image.cgImage else {
            return false
        }
        let width = cgImage.width
        let height = cgImage.height
        var pixels = [UInt8](repeating: 0, count: width * height * 4)
        guard let context = CGContext(
            data: &pixels,
            width: width,
            height: height,
            bitsPerComponent: 8,
            bytesPerRow: width * 4,
            space: CGColorSpaceCreateDeviceRGB(),
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else {
            return false
        }
        context.draw(cgImage, in: CGRect(x: 0, y: 0, width: width, height: height))

        var red: CGFloat = 0
        var green: CGFloat = 0
        var blue: CGFloat = 0
        var alpha: CGFloat = 0
        color.getRed(&red, green: &green, blue: &blue, alpha: &alpha)
        let target = (
            red: Int(red * 255),
            green: Int(green * 255),
            blue: Int(blue * 255)
        )
        for index in stride(from: 0, to: pixels.count, by: 4) {
            if abs(Int(pixels[index]) - target.red) <= tolerance,
               abs(Int(pixels[index + 1]) - target.green) <= tolerance,
               abs(Int(pixels[index + 2]) - target.blue) <= tolerance
            {
                return true
            }
        }
        return false
    }

    private func renderMessages(
        _ json: String,
        runningTurnIDs: Set<String> = []
    ) throws -> [ChatMessage] {
        let backendMessages = try JSONDecoder.chatDecoder.decode(
            [ChatBackendMessage].self,
            from: Data(json.utf8)
        )
        return ChatViewModel.renderMessages(from: backendMessages, runningTurnIDs: runningTurnIDs)
    }

    private func chartToolResultJSON(assistantContent: String = "") -> String {
        """
        [
          {
            "internal_id": 30,
            "role": "assistant",
            "content": "\(assistantContent)",
            "timestamp": "2026-07-01T12:00:00Z",
            "tool_calls": [
              {"id": "call-chart", "type": "function",
               "function": {"name": "generate_chart", "arguments": "{}"}}
            ]
          },
          {
            "internal_id": 31,
            "role": "tool",
            "content": "{\\"status\\":\\"ok\\"}",
            "timestamp": "2026-07-01T12:00:01Z",
            "tool_call_id": "call-chart",
            "attachments": [
              {
                "type": "tool_result",
                "attachment_id": "att-chart",
                "mime_type": "image/png",
                "content_url": "/api/attachments/att-chart",
                "description": "chart.png"
              }
            ]
          }
        ]
        """
    }

    /// An agentic turn that loops over many tool calls is persisted as one
    /// backend assistant message per step. Those steps must collapse into a
    /// single tool group so the thread shows one collapsible box for the turn
    /// rather than one box per tool call (matching the web client).
    func testRenderMessagesGroupsConsecutiveToolCallTurnsIntoOneBubble() throws {
        let toolSteps = (0..<30).map { index in
            """
            {
              "internal_id": \(100 + index),
              "role": "assistant",
              "content": "",
              "timestamp": "2026-06-08T12:\(String(format: "%02d", index)):00Z",
              "tool_calls": [
                {"id": "call-\(index)", "type": "function",
                 "function": {"name": "search_notes", "arguments": "{}"}}
              ]
            },
            {
              "internal_id": \(200 + index),
              "role": "tool",
              "content": "{\\"ok\\":true}",
              "timestamp": "2026-06-08T12:\(String(format: "%02d", index)):00Z",
              "tool_call_id": "call-\(index)"
            }
            """
        }
        let messages = ChatViewModel.groupToolCallTurns(try renderMessages("""
        [
          {"internal_id": 1, "role": "user", "content": "Find everything",
           "timestamp": "2026-06-08T11:59:00Z"},
          \(toolSteps.joined(separator: ",\n")),
          {"internal_id": 999, "role": "assistant", "content": "Here is the summary.",
           "timestamp": "2026-06-08T12:31:00Z"}
        ]
        """))

        // user bubble, one grouped tool bubble, and the final text answer.
        XCTAssertEqual(messages.map(\.role), [.user, .assistant, .assistant])
        let toolBubble = try XCTUnwrap(messages.first { $0.role == .assistant && !$0.toolCalls.isEmpty })
        XCTAssertEqual(toolBubble.toolCalls.count, 30)
        XCTAssertEqual(toolBubble.toolCalls.map(\.id), (0..<30).map { "call-\($0)" })
        let answer = try XCTUnwrap(messages.last)
        XCTAssertEqual(answer.text, "Here is the summary.")
        XCTAssertTrue(answer.toolCalls.isEmpty)
    }

    /// Tool calls from different turns (separated by a user message) must stay in
    /// separate bubbles rather than collapsing across the turn boundary.
    func testRenderMessagesDoesNotGroupToolCallsAcrossTurns() throws {
        let messages = ChatViewModel.groupToolCallTurns(try renderMessages("""
        [
          {"internal_id": 1, "role": "user", "content": "First", "timestamp": "2026-06-08T12:00:00Z"},
          {"internal_id": 2, "role": "assistant", "content": "", "timestamp": "2026-06-08T12:00:01Z",
           "tool_calls": [{"id": "a", "type": "function", "function": {"name": "t", "arguments": "{}"}}]},
          {"internal_id": 3, "role": "user", "content": "Second", "timestamp": "2026-06-08T12:00:02Z"},
          {"internal_id": 4, "role": "assistant", "content": "", "timestamp": "2026-06-08T12:00:03Z",
           "tool_calls": [{"id": "b", "type": "function", "function": {"name": "t", "arguments": "{}"}}]}
        ]
        """))

        XCTAssertEqual(messages.map(\.role), [.user, .assistant, .user, .assistant])
        XCTAssertEqual(messages.filter { !$0.toolCalls.isEmpty }.map { $0.toolCalls.map(\.id) }, [["a"], ["b"]])
    }

    /// `renderMessages` itself stays one-to-one with persisted backend messages
    /// (preserving the delta-merge cursor and per-message identity), and the
    /// grouped bubble is dated by its newest folded-in step.
    func testRenderMessagesKeepsRawIdentitiesBeforeGroupingAndUsesLatestTimestamp() throws {
        let messages = try renderMessages("""
        [
          {"internal_id": 1, "role": "assistant", "content": "", "timestamp": "2026-06-08T12:00:00Z",
           "tool_calls": [{"id": "a", "type": "function", "function": {"name": "t", "arguments": "{}"}}]},
          {"internal_id": 2, "role": "assistant", "content": "", "timestamp": "2026-06-08T12:05:00Z",
           "tool_calls": [{"id": "b", "type": "function", "function": {"name": "t", "arguments": "{}"}}]}
        ]
        """)

        XCTAssertEqual(messages.map(\.id), ["msg_1", "msg_2"])
        XCTAssertEqual(messages.map { $0.toolCalls.map(\.id) }, [["a"], ["b"]])

        let grouped = ChatViewModel.groupToolCallTurns(messages)
        XCTAssertEqual(grouped.count, 1)
        let expected = ISO8601DateFormatter().date(from: "2026-06-08T12:05:00Z")
        XCTAssertEqual(grouped.first?.createdAt, expected)
    }

    /// A merged turn keeps each step's text ahead of the calls that step made,
    /// rather than gathering all the text above all the calls.
    func testMergedTurnKeepsEachStepsTextBeforeItsCalls() throws {
        let messages = ChatViewModel.groupToolCallTurns(try renderMessages("""
        [
          {"internal_id": 1, "role": "assistant", "content": "Let me look.", "timestamp": "2026-06-08T12:00:00Z",
           "tool_calls": [{"id": "a", "type": "function", "function": {"name": "get_note", "arguments": "{}"},
                           "display": {"active": "Reading note", "done": "Read note", "changes": false}}]},
          {"internal_id": 2, "role": "assistant", "content": "Now the calendar.", "timestamp": "2026-06-08T12:00:01Z",
           "tool_calls": [{"id": "b", "type": "function", "function": {"name": "search_calendar_events", "arguments": "{}"}}]}
        ]
        """))

        let bubble = try XCTUnwrap(messages.first)
        XCTAssertEqual(bubble.segments.map(segmentSummary), ["Let me look.", "[a]", "Now the calendar.", "[b]"])
        XCTAssertEqual(bubble.toolCalls.first?.display?.done, "Read note")
    }

    /// Text that streamed in after a call is drawn after it.
    func testSegmentsPlaceCallsWhereTheyHappened() {
        var first = toolCall(arguments: "{}")
        first.textOffset = "Checking.".utf16.count
        let message = assistantMessage(text: "Checking. Found it.", toolCalls: [first])

        XCTAssertEqual(message.segments.map(segmentSummary), ["Checking.", "[call]", " Found it."])
    }

    /// Whitespace between two calls does not split them into two groups.
    func testWhitespaceBetweenCallsKeepsThemInOneGroup() {
        let first = toolCall(id: "a", name: "t", textOffset: 0)
        let second = toolCall(id: "b", name: "t", textOffset: 2)
        let message = assistantMessage(text: "\n\nDone.", toolCalls: [first, second])

        XCTAssertEqual(message.segments.map(segmentSummary), ["[a,b]", "Done."])
    }

    func testGroupSummaryNamesTheRunningCall() {
        let summary = ChatToolGroupSummary(calls: [
            phrased("a", status: .succeeded, active: "Reading note", done: "Read note"),
            phrased("b", status: .running, active: "Checking calendar", done: "Checked calendar"),
        ])

        XCTAssertEqual(summary.headline, "Checking calendar")
        XCTAssertEqual(summary.detail, "1 done")
        XCTAssertTrue(summary.isRunning)
    }

    func testGroupSummaryPrefersACallThatChangedSomething() {
        let summary = ChatToolGroupSummary(calls: [
            phrased("a", status: .succeeded, active: "Reading note", done: "Read note"),
            phrased("b", status: .succeeded, active: "Adding event", done: "Added event", changes: true),
        ])

        XCTAssertEqual(summary.headline, "Added event and 1 more")
        XCTAssertFalse(summary.isRunning)
    }

    func testGroupSummaryDoesNotCallAFailedChangeDone() {
        let summary = ChatToolGroupSummary(calls: [
            phrased("a", status: .failed, active: "Adding event", done: "Added event", changes: true),
        ])

        XCTAssertEqual(summary.headline, "Adding event")
        XCTAssertEqual(summary.detail, "1 didn't finish")
    }

    func testGroupSummaryPutsAnApprovalFirst() {
        let summary = ChatToolGroupSummary(calls: [
            phrased("a", status: .running, active: "Reading note", done: "Read note"),
            phrased("b", status: .awaitingApproval, active: "Deleting note", done: "Deleted note", changes: true),
        ])

        XCTAssertEqual(summary.headline, "Needs your approval: Deleting note")
        XCTAssertTrue(summary.needsApproval)
    }

    private func phrased(
        _ id: String,
        status: ChatToolStatus,
        active: String,
        done: String,
        changes: Bool = false
    ) -> ChatToolCall {
        ChatToolCall(
            id: id,
            name: "t",
            argumentsText: "{}",
            attachments: [],
            status: status,
            display: ChatToolCallDisplay(active: active, done: done, changes: changes)
        )
    }

    private func assistantMessage(
        id: String = "m",
        text: String,
        toolCalls: [ChatToolCall] = [],
        attachments: [ChatAttachment] = []
    ) -> ChatMessage {
        ChatMessage(
            id: id,
            role: .assistant,
            text: text,
            createdAt: Date(timeIntervalSince1970: 0),
            toolCalls: toolCalls,
            attachments: attachments,
            isLoading: false,
            status: .complete
        )
    }

    private func segmentSummary(_ segment: ChatMessageSegment) -> String {
        switch segment {
        case .text(_, let text):
            text
        case .tools(_, let calls):
            "[" + calls.map(\.id).joined(separator: ",") + "]"
        }
    }

    private func toolCall(
        id: String = "call",
        name: String = "query_trino",
        arguments: String = "{}",
        result: String? = nil,
        attachments: [ChatAttachment] = [],
        status: ChatToolStatus = .succeeded,
        textOffset: Int? = nil
    ) -> ChatToolCall {
        ChatToolCall(
            id: id,
            name: name,
            argumentsText: arguments,
            resultText: result,
            attachments: attachments,
            status: status,
            textOffset: textOffset
        )
    }

    func testToolCallCardLeadsWithReadableSummaries() {
        let call = toolCall(
            arguments: #"{"limit": 5, "sql": "SELECT id\n  FROM t"}"#,
            result: #"{"columns": ["id"], "rows": [[1], [2], [3]]}"#
        )

        XCTAssertEqual(call.displayName, "Query trino")
        XCTAssertEqual(call.argumentsSummary, "SELECT id FROM t")
        XCTAssertEqual(call.resultPreview, "3 rows")
    }

    func testToolCallSummariesFallBackSensibly() {
        XCTAssertEqual(toolCall(arguments: #"{"days": 3, "start_date": "2026-10-01"}"#).argumentsSummary, "days: 3 · start date: 2026-10-01")
        XCTAssertNil(toolCall(arguments: "{}").argumentsSummary)
        XCTAssertNil(toolCall(arguments: "not json").argumentsSummary)
        XCTAssertEqual(toolCall(arguments: "{}", result: #"{"error": "Table not found"}"#).resultPreview, "Table not found")
        XCTAssertEqual(toolCall(arguments: "{}", result: #"{"notes": ["Test note"]}"#).resultPreview, "Test note")
        XCTAssertEqual(toolCall(arguments: "{}", result: "Found 5 events").resultPreview, "Found 5 events")
        XCTAssertNil(toolCall(arguments: "{}").resultPreview)
    }

    /// An integral number too large for `Int` must not trap while a card renders.
    func testHugeIntegralArgumentsSummariseWithoutTrapping() throws {
        let summary = try XCTUnwrap(toolCall(arguments: #"{"limit": 1e100}"#).argumentsSummary)
        XCTAssertTrue(summary.hasPrefix("limit: 1e+100"))
        XCTAssertEqual(JSONValue.number(3).displayString, "3")
    }

    func testLongArgumentsAreClippedInTheSummaryButKeptWholeInDetails() throws {
        let longQuery = String(repeating: "x", count: 500)
        let call = toolCall(arguments: #"{"query": "\#(longQuery)"}"#)

        let summary = try XCTUnwrap(call.argumentsSummary)
        XCTAssertEqual(summary.count, 80)
        XCTAssertTrue(summary.hasSuffix("…"))
        XCTAssertTrue(call.prettyArgumentsText.contains(longQuery))
    }

    func testRawDetailsArePrettyPrinted() throws {
        let call = toolCall(arguments: #"{"b":1,"a":"x/y"}"#, result: "plain text")

        let pretty = call.prettyArgumentsText
        XCTAssertEqual(pretty.split(separator: "\n").count, 4)
        XCTAssertTrue(pretty.contains("x/y"))
        XCTAssertLessThan(
            try XCTUnwrap(pretty.range(of: "\"a\"")).lowerBound,
            try XCTUnwrap(pretty.range(of: "\"b\"")).lowerBound
        )
        XCTAssertEqual(call.prettyResultText, "plain text")
    }

    /// Only a call awaiting the user's approval opens its group on its own; a
    /// running call is named in the collapsed header instead.
    func testOnlyApprovalsWantAttention() {
        XCTAssertFalse(ChatToolStatus.running.wantsAttention)
        XCTAssertTrue(ChatToolStatus.awaitingApproval.wantsAttention)
        XCTAssertFalse(ChatToolStatus.succeeded.wantsAttention)
        XCTAssertFalse(ChatToolStatus.failed.wantsAttention)
        XCTAssertFalse(ChatToolStatus.rejected.wantsAttention)
        XCTAssertFalse(ChatToolStatus.unknown.wantsAttention)
        XCTAssertNil(ChatToolStatus.succeeded.displayLabel)
        XCTAssertEqual(ChatToolStatus.failed.displayLabel, "Failed")
    }

    // MARK: - Rich attachment previews

    private func makeAttachment(
        id: String = "att-1",
        name: String = "photo.png",
        mimeType: String? = "image/png",
        contentURL: String? = nil,
        type: ChatAttachmentType = .document
    ) -> ChatAttachment {
        ChatAttachment(
            id: id,
            attachmentID: id,
            type: type,
            name: name,
            contentURL: contentURL ?? "/api/attachments/\(id)",
            mimeType: mimeType,
            size: 1024,
            localFileURL: nil,
            uploadState: .uploaded,
            errorMessage: nil
        )
    }

    func testAttachmentPreviewKindClassification() {
        XCTAssertEqual(makeAttachment(name: "Generated video: elf...", mimeType: "video/mp4").previewKind, .video)
        XCTAssertEqual(makeAttachment(name: "memo.mp3", mimeType: "audio/mpeg").previewKind, .audio)
        XCTAssertEqual(makeAttachment(name: "statement", mimeType: "application/pdf").previewKind, .pdf)
        XCTAssertEqual(makeAttachment(name: "plan.md", mimeType: "text/markdown; charset=utf-8").previewKind, .markdown)
        XCTAssertEqual(makeAttachment(name: "table.csv", mimeType: "text/csv").previewKind, .csv)
        XCTAssertEqual(makeAttachment(name: "payload.json", mimeType: "application/json").previewKind, .json)
        XCTAssertEqual(makeAttachment(name: "notes.md", mimeType: "text/plain").previewKind, .markdown)
        XCTAssertEqual(makeAttachment(name: "page.html", mimeType: "text/html").previewKind, .text)
        XCTAssertEqual(makeAttachment(name: "slides.pptx", mimeType: "application/octet-stream").previewKind, .quickLook)
        XCTAssertEqual(makeAttachment(name: "script.py", mimeType: "application/octet-stream").previewKind, .text)
        XCTAssertEqual(makeAttachment(name: "archive.zip", mimeType: "application/zip").previewKind, .file)
    }

    func testVideoThumbnailURLDerivation() {
        let regular = makeAttachment(name: "clip.mp4", mimeType: "video/mp4", contentURL: "/api/attachments/abc-123")
        XCTAssertEqual(regular.videoThumbnailURL, "/api/attachments/abc-123/thumbnail")

        let shared = makeAttachment(
            name: "clip.mp4",
            mimeType: "video/mp4",
            contentURL: "/api/v1/shared-conversations/tok123/attachments/abc-123"
        )
        XCTAssertEqual(shared.videoThumbnailURL, "/api/v1/shared-conversations/tok123/attachments/abc-123/thumbnail")

        let pdf = makeAttachment(name: "doc.pdf", mimeType: "application/pdf", contentURL: "/api/attachments/abc-123")
        XCTAssertNil(pdf.videoThumbnailURL)

        let external = makeAttachment(name: "clip.mp4", mimeType: "video/mp4", contentURL: "https://example.com/v.mp4")
        XCTAssertNil(external.videoThumbnailURL)
    }

    func testResolvedDownloadFilenameSanitizesAndAppendsMediaExtension() {
        let generated = ChatAttachment.resolvedDownloadFilename(
            name: "Generated video: A single elf/hat...",
            mimeType: "video/mp4"
        )
        XCTAssertTrue(generated.hasSuffix(".mp4"), "Expected .mp4 suffix, got \(generated)")
        XCTAssertFalse(generated.contains("/"))
        XCTAssertFalse(generated.contains(":"))

        let existing = ChatAttachment.resolvedDownloadFilename(
            name: "quarterly_report.pdf",
            mimeType: "application/pdf"
        )
        XCTAssertEqual(existing, "quarterly_report.pdf")

        let fromHeader = ChatAttachment.resolvedDownloadFilename(
            name: "The elf jumps into the suitcase",
            mimeType: nil,
            contentTypeHeader: "video/mp4; charset=binary"
        )
        XCTAssertEqual(fromHeader, "The elf jumps into the suitcase.mp4")
    }

    func testVideoAndAudioHoistIntoInlineGalleriesWithoutDuplicatingInHoistedFiles() throws {
        let messages = try renderMessages("""
        [
          {
            "internal_id": 90,
            "role": "assistant",
            "content": "Here are the finished assets.",
            "timestamp": "2026-12-22T12:00:00Z",
            "tool_calls": [
              {"id": "call-vid", "type": "function",
               "function": {"name": "generate_video", "arguments": "{}"}}
            ]
          },
          {
            "internal_id": 91,
            "role": "tool",
            "content": "ok",
            "timestamp": "2026-12-22T12:00:01Z",
            "tool_call_id": "call-vid",
            "attachments": [
              {
                "attachment_id": "vid-1",
                "description": "Generated video: elf jump",
                "mime_type": "video/mp4",
                "content_url": "/api/attachments/vid-1"
              },
              {
                "attachment_id": "aud-1",
                "description": "voice-memo.mp3",
                "mime_type": "audio/mpeg",
                "content_url": "/api/attachments/aud-1"
              },
              {
                "attachment_id": "pdf-1",
                "description": "report.pdf",
                "mime_type": "application/pdf",
                "content_url": "/api/attachments/pdf-1"
              }
            ]
          }
        ]
        """)

        let message = try XCTUnwrap(messages.first)
        XCTAssertEqual(message.inlineVideoAttachments.map(\.attachmentID), ["vid-1"])
        XCTAssertEqual(message.inlineAudioAttachments.map(\.attachmentID), ["aud-1"])
        XCTAssertEqual(message.hoistedFileAttachments.map(\.attachmentID), ["pdf-1"])
    }

    func testDelimitedTableParserHandlesQuotesAndMaxRows() {
        let csv = "Name,Notes\r\n\"Alice, A.\",\"Said \"\"hello\"\"\"\r\nBob,Plain\r\nCharlie,Third\r\n"
        let parsed = ChatDelimitedTableParser.parse(csv, delimiter: ",", maxRows: 3)
        XCTAssertTrue(parsed.truncated)
        XCTAssertFalse(parsed.truncatedColumns)
        XCTAssertEqual(
            parsed.rows,
            [
                ["Name", "Notes"],
                ["Alice, A.", "Said \"hello\""],
                ["Bob", "Plain"],
            ]
        )

        let wide = "c1,c2,c3\nv1,v2,v3\n"
        let wideParsed = ChatDelimitedTableParser.parse(wide, delimiter: ",", maxRows: 200, maxCols: 2)
        XCTAssertFalse(wideParsed.truncated)
        XCTAssertTrue(wideParsed.truncatedColumns)
        XCTAssertEqual(
            wideParsed.rows,
            [
                ["c1", "c2"],
                ["v1", "v2"],
            ]
        )
    }

    func testAttachmentFileCacheIsolatesScopesAndClearsOnAuthTransition() throws {
        AttachmentFileCache.clear()
        defer { AttachmentFileCache.clear() }

        let contentURL = "/api/attachments/vid-1"
        let scopeA = "https://server.test#1"
        let scopeB = "https://server.test#2"

        let urlA = try AttachmentFileCache.store(
            data: Data("video-bytes-a".utf8),
            filename: "elf.mp4",
            for: contentURL,
            scope: scopeA
        )
        XCTAssertEqual(urlA.pathExtension, "mp4")
        XCTAssertEqual(
            AttachmentFileCache.cachedURL(for: contentURL, scope: scopeA),
            urlA
        )
        XCTAssertNil(
            AttachmentFileCache.cachedURL(for: contentURL, scope: scopeB)
        )

        AttachmentFileCache.clear()
        XCTAssertNil(
            AttachmentFileCache.cachedURL(for: contentURL, scope: scopeA)
        )
        XCTAssertFalse(FileManager.default.fileExists(atPath: urlA.path))
    }
}
