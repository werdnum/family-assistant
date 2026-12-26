import Foundation
import Testing
import UIKit
@testable import FamilyAssistant

private enum BrowserLiveTestError: Error {
    case fetchFailed
}

private func makeTinyPNGData() -> Data {
    let renderer = UIGraphicsImageRenderer(size: CGSize(width: 4, height: 4))
    return renderer.pngData { ctx in
        UIColor.systemBlue.setFill()
        ctx.fill(CGRect(x: 0, y: 0, width: 4, height: 4))
    }
}

private func makeBrowserFrame(
    id: String,
    url: String = "https://example.com/one",
    toolName: String = "browser_open"
) -> ChatBrowserViewFrame {
    ChatBrowserViewFrame(
        frameID: id,
        url: url,
        toolName: toolName,
        backendKind: "local",
        imageURL: "/api/v1/chat/conversations/c1/browser-view/frame?v=\(id)"
    )
}

struct BrowserLiveViewTests {
    @Test
    func decodesBrowserFrameSSEEventWithoutConfusingWithAttachment() throws {
        let parser = SSEParser()
        let raw = "event: browser_frame\n"
            + "data: {\"type\":\"browser_frame\",\"seq\":12,\"turn_id\":\"turn-1\",\"frame_id\":\"7\",\"url\":\"https://example.com/cart\",\"captured_at\":\"2026-11-20T11:30:00Z\",\"tool_name\":\"browser_click\",\"backend_kind\":\"remote\",\"width\":1280,\"height\":720,\"image_url\":\"/api/v1/chat/conversations/c1/browser-view/frame?v=7\"}\n\n"

        let events = parser.append(raw).map { parser.decode($0) }
        try #require(events.count == 1)
        let event = events[0]
        #expect(event.type == .browserFrame)
        #expect(event.seq == 12)
        #expect(event.turnID == "turn-1")
        #expect(event.attachments.isEmpty)
        #expect(event.browserFrame?.frameID == "7")
        #expect(event.browserFrame?.url == "https://example.com/cart")
        #expect(event.browserFrame?.displayURL == "example.com/cart")
        #expect(event.browserFrame?.formattedToolName == "Click")
        #expect(event.browserFrame?.backendKind == "remote")
        #expect(event.browserFrame?.imageURL == "/api/v1/chat/conversations/c1/browser-view/frame?v=7")
    }

    @Test
    func decodesBrowserViewOnConversationAndSubconversationResponses() throws {
        let convJSON = """
        {
          "conversation_id": "conv-1",
          "messages": [],
          "count": 0,
          "total_messages": 0,
          "browser_view": {
            "frame_id": "3",
            "url": "https://news.ycombinator.com/",
            "captured_at": "2026-11-20T11:30:00Z",
            "tool_name": "browser_open",
            "backend_kind": "local",
            "width": 1024,
            "height": 768,
            "image_url": "/api/v1/chat/conversations/conv-1/browser-view/frame?v=3"
          }
        }
        """
        let conv = try JSONDecoder.chatDecoder.decode(
            ChatConversationMessagesResponse.self,
            from: Data(convJSON.utf8)
        )
        #expect(conv.browserView?.frameID == "3")
        #expect(conv.browserView?.backendKind == "local")

        let subJSON = """
        {
          "conversation_id": "conv-1",
          "subconversation_id": "sub-1",
          "messages": [],
          "count": 0,
          "total_messages": 0,
          "browser_view": {
            "frame_id": "4",
            "url": "https://example.org/item",
            "captured_at": "2026-11-20T11:31:00Z",
            "tool_name": "click",
            "backend_kind": "remote",
            "image_url": "/api/v1/chat/conversations/conv-1/subconversations/sub-1/browser-view/frame?v=4"
          }
        }
        """
        let sub = try JSONDecoder.chatDecoder.decode(
            ChatSubconversationMessagesResponse.self,
            from: Data(subJSON.utf8)
        )
        #expect(sub.browserView?.frameID == "4")
        #expect(sub.browserView?.backendKind == "remote")
    }

    @Test
    func decodesHasBrowserViewOnProfileAndDisplayNames() throws {
        let profileJSON = """
        {
          "id": "browser_visual_profile",
          "description": "Visual browser",
          "llm_model": "gemini-3.8-flash",
          "available_tools": ["click", "navigate"],
          "enabled_mcp_servers": [],
          "delegation_only": false,
          "has_browser_view": true
        }
        """
        let profile = try JSONDecoder.chatDecoder.decode(
            ChatProfile.self,
            from: Data(profileJSON.utf8)
        )
        #expect(profile.hasBrowserView == true)

        let delegation = ChatPendingDelegation(
            delegationID: "d1",
            targetProfileID: "browser_visual_profile",
            status: "running",
            requestPreview: "Click checkout",
            createdAt: Date(),
            startedAt: Date(),
            completedAt: nil,
            cancelRequested: false,
            childrenTotal: 0,
            childrenFinished: 0,
            subconversationID: "sub-1"
        )
        #expect(delegation.profileDisplayName == "Visual Browser")
    }

    @Test
    @MainActor
    func controllerLoadsDedupesAndResetsFrames() async throws {
        let pngData = makeTinyPNGData()
        var fetchedPaths: [String] = []
        var onFetchSettled: CheckedContinuation<Void, Never>?

        let controller = BrowserLiveViewController { path in
            fetchedPaths.append(path)
            defer {
                onFetchSettled?.resume()
                onFetchSettled = nil
            }
            return pngData
        }

        let frame1 = makeBrowserFrame(id: "1")
        await withCheckedContinuation { continuation in
            onFetchSettled = continuation
            controller.apply(frame: frame1)
        }

        let image1 = try #require(controller.currentImage)
        #expect(controller.latestFrame == frame1)
        #expect(fetchedPaths == [frame1.imageURL])

        // Reapplying the same frame ID updates metadata without re-fetching once decoded.
        let updatedFrame1 = makeBrowserFrame(id: "1", url: "https://example.com/one?updated=1")
        controller.apply(frame: updatedFrame1)
        await Task.yield()
        #expect(controller.latestFrame == updatedFrame1)
        #expect(controller.currentImage === image1)
        #expect(fetchedPaths == [frame1.imageURL])

        // Reset clears both metadata and decoded image state so the next apply fetches again.
        controller.reset()
        #expect(controller.latestFrame == nil)
        #expect(controller.currentImage == nil)

        await withCheckedContinuation { continuation in
            onFetchSettled = continuation
            controller.apply(frame: frame1)
        }
        #expect(controller.currentImage != nil)
        #expect(controller.latestFrame == frame1)
        #expect(fetchedPaths == [frame1.imageURL, frame1.imageURL])

        // Applying nil clears both metadata and image.
        controller.apply(frame: nil)
        #expect(controller.latestFrame == nil)
        #expect(controller.currentImage == nil)
    }

    @Test
    @MainActor
    func controllerRetriesRedeliveredFrameAfterErrorOrDecodeFailure() async throws {
        let pngData = makeTinyPNGData()
        var fetchedPaths: [String] = []
        var nextResult: Result<Data, Error> = .success(pngData)
        var onFetchSettled: CheckedContinuation<Void, Never>?

        let controller = BrowserLiveViewController { path in
            fetchedPaths.append(path)
            defer {
                onFetchSettled?.resume()
                onFetchSettled = nil
            }
            return try nextResult.get()
        }

        let frameA = makeBrowserFrame(id: "A", url: "https://example.com/a")
        let frameB = makeBrowserFrame(id: "B", url: "https://example.com/b")
        let frameC = makeBrowserFrame(id: "C", url: "https://example.com/c")

        // A succeeds and decodes.
        await withCheckedContinuation { continuation in
            onFetchSettled = continuation
            controller.apply(frame: frameA)
        }
        let imageA = try #require(controller.currentImage)
        #expect(controller.latestFrame == frameA)
        #expect(fetchedPaths == [frameA.imageURL])

        // B fails with a fetch error; A's decoded image stays displayed.
        nextResult = .failure(BrowserLiveTestError.fetchFailed)
        await withCheckedContinuation { continuation in
            onFetchSettled = continuation
            controller.apply(frame: frameB)
        }
        #expect(controller.latestFrame == frameB)
        #expect(controller.currentImage === imageA)
        #expect(fetchedPaths == [frameA.imageURL, frameB.imageURL])

        // Redelivering B tries again instead of deduplicating against failed latestFrame.
        nextResult = .success(pngData)
        await withCheckedContinuation { continuation in
            onFetchSettled = continuation
            controller.apply(frame: frameB)
        }
        let imageB = try #require(controller.currentImage)
        #expect(imageB !== imageA)
        #expect(controller.latestFrame == frameB)
        #expect(fetchedPaths == [frameA.imageURL, frameB.imageURL, frameB.imageURL])

        // Once B has decoded, another redelivery of B is deduplicated.
        controller.apply(frame: frameB)
        await Task.yield()
        #expect(fetchedPaths == [frameA.imageURL, frameB.imageURL, frameB.imageURL])

        // C returns undecodable bytes; B's decoded image stays displayed and C can retry.
        nextResult = .success(Data("not-a-png".utf8))
        await withCheckedContinuation { continuation in
            onFetchSettled = continuation
            controller.apply(frame: frameC)
        }
        #expect(controller.latestFrame == frameC)
        #expect(controller.currentImage === imageB)
        #expect(fetchedPaths == [frameA.imageURL, frameB.imageURL, frameB.imageURL, frameC.imageURL])

        nextResult = .success(pngData)
        await withCheckedContinuation { continuation in
            onFetchSettled = continuation
            controller.apply(frame: frameC)
        }
        let imageC = try #require(controller.currentImage)
        #expect(imageC !== imageB)
        #expect(controller.latestFrame == frameC)
        #expect(
            fetchedPaths == [
                frameA.imageURL,
                frameB.imageURL,
                frameB.imageURL,
                frameC.imageURL,
                frameC.imageURL,
            ]
        )

        // Reset clears both state and decoded frame tracking.
        controller.reset()
        #expect(controller.latestFrame == nil)
        #expect(controller.currentImage == nil)

        await withCheckedContinuation { continuation in
            onFetchSettled = continuation
            controller.apply(frame: frameC)
        }
        #expect(controller.latestFrame == frameC)
        #expect(controller.currentImage != nil)
        #expect(fetchedPaths.count == 6)
    }

    @Test
    @MainActor
    func controllerPreservesLatestImageAcrossCancellationAndReset() async throws {
        let pngData = makeTinyPNGData()
        var bStarted: CheckedContinuation<Void, Never>?
        var bResume: CheckedContinuation<Data, Error>?
        var dStarted: CheckedContinuation<Void, Never>?
        var dResume: CheckedContinuation<Data, Error>?
        var onFetchSettled: CheckedContinuation<Void, Never>?

        let frameA = makeBrowserFrame(id: "A", url: "https://example.com/a")
        let frameB = makeBrowserFrame(id: "B", url: "https://example.com/b")
        let frameC = makeBrowserFrame(id: "C", url: "https://example.com/c")
        let frameD = makeBrowserFrame(id: "D", url: "https://example.com/d")

        let controller = BrowserLiveViewController { path in
            if path == frameB.imageURL {
                bStarted?.resume()
                bStarted = nil
                defer {
                    onFetchSettled?.resume()
                    onFetchSettled = nil
                }
                return try await withCheckedThrowingContinuation { bResume = $0 }
            }
            if path == frameD.imageURL {
                dStarted?.resume()
                dStarted = nil
                defer {
                    onFetchSettled?.resume()
                    onFetchSettled = nil
                }
                return try await withCheckedThrowingContinuation { dResume = $0 }
            }
            defer {
                onFetchSettled?.resume()
                onFetchSettled = nil
            }
            return pngData
        }

        await withCheckedContinuation { continuation in
            onFetchSettled = continuation
            controller.apply(frame: frameA)
        }
        let imageA = try #require(controller.currentImage)
        #expect(controller.latestFrame == frameA)

        // Start B and pause inside its fetch closure.
        await withCheckedContinuation { continuation in
            bStarted = continuation
            controller.apply(frame: frameB)
        }
        #expect(controller.latestFrame == frameB)
        #expect(controller.currentImage === imageA)

        // Supersede B with C (cancels B and increments generation).
        await withCheckedContinuation { continuation in
            onFetchSettled = continuation
            controller.apply(frame: frameC)
        }
        let imageC = try #require(controller.currentImage)
        #expect(imageC !== imageA)
        #expect(controller.latestFrame == frameC)

        // Resuming stale B must not overwrite C.
        await withCheckedContinuation { continuation in
            onFetchSettled = continuation
            bResume?.resume(returning: pngData)
            bResume = nil
        }
        #expect(controller.latestFrame == frameC)
        #expect(controller.currentImage === imageC)

        // Start D and reset while D is in-flight.
        await withCheckedContinuation { continuation in
            dStarted = continuation
            controller.apply(frame: frameD)
        }
        #expect(controller.latestFrame == frameD)
        #expect(controller.currentImage === imageC)

        controller.reset()
        #expect(controller.latestFrame == nil)
        #expect(controller.currentImage == nil)

        // Resuming stale D after reset must leave state cleared.
        await withCheckedContinuation { continuation in
            onFetchSettled = continuation
            dResume?.resume(returning: pngData)
            dResume = nil
        }
        #expect(controller.latestFrame == nil)
        #expect(controller.currentImage == nil)
    }
}
