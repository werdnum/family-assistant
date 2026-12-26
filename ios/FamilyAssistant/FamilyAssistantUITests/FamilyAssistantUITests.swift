import UIKit
import XCTest

final class FamilyAssistantUITests: XCTestCase {
    private var app: XCUIApplication!

    // Post-launch / navigation readiness window. A cold CI simulator can take
    // well over the previous 8s to install, boot, authenticate (mock backend),
    // and render the first screen — a passing run was observed at ~35s total and
    // a sibling run timed out the 8s nav-bar wait. `waitForExistence` returns as
    // soon as the element appears, so a generous bound only adds slack on slow CI
    // without slowing the happy path (mirrors the existing 30s sign-out wait).
    private static let readyTimeout: TimeInterval = 30

    override func setUp() {
        super.setUp()
        continueAfterFailure = false
    }

    override func tearDown() {
        app = nil
        super.tearDown()
    }

    func testNotesListSearchAndDetailFlow() {
        launch(initialPath: "/notes")
        XCTAssertTrue(app.navigationBars["Notes"].waitForExistence(timeout: Self.readyTimeout))
        XCTAssertTrue(app.staticTexts["Shopping"].waitForExistence(timeout: 4))
        XCTAssertTrue(app.staticTexts["School Pickup"].waitForExistence(timeout: 4))

        app.searchFields.firstMatch.tap()
        app.searchFields.firstMatch.typeText("school")

        XCTAssertTrue(app.staticTexts["School Pickup"].waitForExistence(timeout: 2))
        XCTAssertFalse(app.staticTexts["Shopping"].exists)

        app.staticTexts["School Pickup"].tap()

        XCTAssertTrue(app.navigationBars["Note"].waitForExistence(timeout: 4))
        XCTAssertTrue(app.staticTexts["Pickup is at 3:15 by the north gate."].waitForExistence(timeout: 4))
        XCTAssertTrue(app.staticTexts["Visibility"].exists)
        XCTAssertTrue(app.staticTexts["parents"].exists)
    }

    func testAddNoteSavesThroughBackendAndShowsDetail() {
        launch(initialPath: "/notes")
        XCTAssertTrue(app.navigationBars["Notes"].waitForExistence(timeout: Self.readyTimeout))

        app.buttons["Add Note"].tap()
        XCTAssertTrue(app.navigationBars["Add Note"].waitForExistence(timeout: 3))

        typeText("Dentist", into: app.textFields["Note title"])

        let editor = app.textViews["note-content-editor"]
        XCTAssertTrue(editor.waitForExistence(timeout: 4))
        typeText("Appointment is Tuesday at 10.", into: editor)

        tapSaveNoteButton()

        XCTAssertTrue(app.navigationBars["Note"].waitForExistence(timeout: 4))
        XCTAssertTrue(app.staticTexts["Dentist"].waitForExistence(timeout: 4))
        XCTAssertTrue(app.staticTexts["Appointment is Tuesday at 10."].exists)
    }

    func testDeleteNoteRemovesItFromList() {
        launch(initialPath: "/notes")
        XCTAssertTrue(app.navigationBars["Notes"].waitForExistence(timeout: Self.readyTimeout))
        XCTAssertTrue(app.staticTexts["Shopping"].waitForExistence(timeout: 4))
        app.staticTexts["Shopping"].tap()

        XCTAssertTrue(app.navigationBars["Note"].waitForExistence(timeout: 4))
        app.buttons["Delete Note"].tap()

        let deleteSheet = app.sheets["Delete Shopping?"]
        XCTAssertTrue(deleteSheet.waitForExistence(timeout: 3))
        let confirmDelete = deleteSheet.buttons["Delete Note"]
        XCTAssertTrue(confirmDelete.waitForExistence(timeout: 3))
        confirmDelete.tap()

        XCTAssertTrue(app.navigationBars["Notes"].waitForExistence(timeout: 4))
        XCTAssertTrue(waitForNonExistence(of: app.staticTexts["Shopping"], timeout: 4))
        XCTAssertTrue(app.staticTexts["School Pickup"].exists)
    }

    func testEditNoteRetainsAttachmentsAndVisibility() {
        launch(initialPath: "/notes")
        XCTAssertTrue(app.navigationBars["Notes"].waitForExistence(timeout: Self.readyTimeout))
        XCTAssertTrue(app.staticTexts["School Pickup"].waitForExistence(timeout: 4))
        app.staticTexts["School Pickup"].tap()

        XCTAssertTrue(app.navigationBars["Note"].waitForExistence(timeout: 4))
        app.buttons["Edit"].tap()

        XCTAssertTrue(app.navigationBars["Edit Note"].waitForExistence(timeout: 4))
        XCTAssertTrue(app.staticTexts["1 attachments"].waitForExistence(timeout: 4))
        XCTAssertTrue(app.staticTexts["parents"].exists)

        let editor = app.textViews["note-content-editor"]
        XCTAssertTrue(editor.waitForExistence(timeout: 4))
        typeText(" Bring raincoat.", into: editor)

        tapSaveNoteButton()

        XCTAssertTrue(app.navigationBars["Note"].waitForExistence(timeout: 4))
        XCTAssertTrue(app.staticTexts["School Pickup"].waitForExistence(timeout: 4))
        XCTAssertTrue(app.staticTexts["1 attachments"].exists)
        XCTAssertTrue(app.staticTexts["parents"].exists)
        let updatedContent = app.staticTexts.matching(
            NSPredicate(format: "label CONTAINS %@", "Bring raincoat.")
        ).firstMatch
        XCTAssertTrue(updatedContent.waitForExistence(timeout: 4))
    }

    func testEditNoteFailedLoadShowsRetryWithoutSave() {
        launch(initialPath: "/notes/edit/Missing%20Note")
        XCTAssertTrue(app.navigationBars["Edit Note"].waitForExistence(timeout: Self.readyTimeout))
        XCTAssertTrue(app.staticTexts["Could Not Load Note"].waitForExistence(timeout: 10))
        XCTAssertTrue(app.buttons["Retry"].exists)
        XCTAssertTrue(app.buttons["Cancel"].exists)
        XCTAssertFalse(app.buttons["Save Note"].exists)
        XCTAssertFalse(app.textFields["Note title"].exists)
        XCTAssertFalse(app.textViews["note-content-editor"].exists)

        app.buttons["Retry"].tap()
        XCTAssertTrue(app.staticTexts["Could Not Load Note"].waitForExistence(timeout: 10))
        XCTAssertFalse(app.buttons["Save Note"].exists)
    }

    func testSwipeDeleteInNotesListCancelsAndDeletesSelectedNote() {
        launch(initialPath: "/notes")
        XCTAssertTrue(app.navigationBars["Notes"].waitForExistence(timeout: Self.readyTimeout))
        let shopping = app.staticTexts["Shopping"]
        XCTAssertTrue(shopping.waitForExistence(timeout: 4))
        XCTAssertTrue(app.staticTexts["School Pickup"].waitForExistence(timeout: 4))

        let shoppingCell = app.cells.containing(.staticText, identifier: "Shopping").firstMatch
        XCTAssertTrue(shoppingCell.waitForExistence(timeout: 4))
        shoppingCell.swipeLeft()

        let deleteSwipeButton = app.buttons["Delete"]
        XCTAssertTrue(deleteSwipeButton.waitForExistence(timeout: 4))
        deleteSwipeButton.tap()

        let deleteSheet = app.sheets["Delete Shopping?"]
        XCTAssertTrue(deleteSheet.waitForExistence(timeout: 4))
        let cancelButton = app.buttons["Cancel"]
        if cancelButton.waitForExistence(timeout: 2) {
            cancelButton.tap()
        } else {
            let dismissRegion = app.otherElements["PopoverDismissRegion"]
            XCTAssertTrue(dismissRegion.waitForExistence(timeout: 2))
            dismissRegion.tap()
        }
        XCTAssertTrue(waitForNonExistence(of: deleteSheet, timeout: 4))
        XCTAssertTrue(shopping.exists)

        shoppingCell.swipeLeft()
        XCTAssertTrue(deleteSwipeButton.waitForExistence(timeout: 4))
        deleteSwipeButton.tap()

        XCTAssertTrue(deleteSheet.waitForExistence(timeout: 4))
        deleteSheet.buttons["Delete Note"].tap()

        XCTAssertTrue(waitForNonExistence(of: shopping, timeout: 4))
        XCTAssertTrue(app.staticTexts["School Pickup"].exists)
    }

    func testNativeChatLoadsSeededConversationAndToolSurface() {
        launch(initialPath: "/chat?conversation_id=web_conv_seed")

        openSeededConversationIfNeeded()

        XCTAssertTrue(app.staticTexts["Milk and apples."].waitForExistence(timeout: 20))
        XCTAssertTrue(
            app.buttons["share-conversation"].waitForExistence(timeout: 10),
            "A persisted conversation should offer the owner-side share button."
        )
        XCTAssertTrue(app.buttons["default_assistant"].exists || app.buttons["default_assistant, Profile"].exists)
        attachScreenshot(named: "native-chat-history")
    }

    func testRateAReplyThumbsUpThenDownWithAComment() {
        launch(initialPath: "/chat?conversation_id=web_conv_seed")

        openSeededConversationIfNeeded()
        XCTAssertTrue(app.staticTexts["Milk and apples."].waitForExistence(timeout: 20))

        // The bubble's identifier covers its controls; they are told apart by label.
        let reply = app.buttons.matching(identifier: "chat-message-msg_2")
        let up = reply.matching(NSPredicate(format: "label == %@", "Good response")).firstMatch
        let down = reply.matching(NSPredicate(format: "label == %@", "Bad response")).firstMatch
        XCTAssertTrue(up.waitForExistence(timeout: Self.readyTimeout))
        XCTAssertFalse(up.isSelected)
        up.tap()
        XCTAssertTrue(waitUntilSelected(up), "A thumbs up shows as chosen once the server takes it.")

        down.tap()
        let alert = app.alerts["What was wrong?"]
        XCTAssertTrue(alert.waitForExistence(timeout: Self.readyTimeout), "A thumbs down asks what was wrong.")
        attachScreenshot(named: "native-chat-feedback-comment")
        alert.textFields.firstMatch.typeText("Forgot the bread")
        alert.buttons["Send"].tap()

        XCTAssertTrue(waitUntilSelected(down))
        XCTAssertFalse(up.isSelected, "One rating per reply: the thumbs down replaced the thumbs up.")
        attachScreenshot(named: "native-chat-feedback-rated")
    }

    private func waitUntilSelected(_ element: XCUIElement) -> Bool {
        let selected = expectation(for: NSPredicate(format: "isSelected == true"), evaluatedWith: element)
        return XCTWaiter().wait(for: [selected], timeout: Self.readyTimeout) == .completed
    }

    func testReopenConversationAfterBackNavigation() {
        // Start a fresh chat so the seeded conversation is listed in the sidebar
        // but not auto-opened: the bug only manifests when a row is opened by a
        // tap (driving the list selection) rather than via a deep link.
        launch(initialPath: "/chat")

        let row = app.descendants(matching: .any).matching(identifier: "conversation-row-web_conv_seed").firstMatch
        showConversationList(row: row)

        // Open the seeded conversation by tapping its row.
        row.tap()
        XCTAssertTrue(app.staticTexts["Milk and apples."].waitForExistence(timeout: 20))

        // Navigate back to the conversation list (compact width).
        let backButton = app.navigationBars.buttons["Chats"]
        XCTAssertTrue(backButton.waitForExistence(timeout: Self.readyTimeout))
        backButton.tap()

        // Re-open the same conversation. Before the fix the row stayed selected
        // after returning, so the selection value never changed and this tap was
        // a no-op: the thread would never load.
        XCTAssertTrue(row.waitForExistence(timeout: Self.readyTimeout))
        row.tap()
        XCTAssertTrue(app.staticTexts["Milk and apples."].waitForExistence(timeout: 20))
        attachScreenshot(named: "native-chat-reopen-after-back")
    }

    /// Ensures the conversation list is visible. In compact width the fresh chat
    /// detail can be pushed on launch, so pop back to the sidebar if needed.
    private func showConversationList(row: XCUIElement) {
        if row.waitForExistence(timeout: 4) {
            return
        }
        let backButton = app.navigationBars.buttons["Chats"]
        if backButton.waitForExistence(timeout: 4) {
            backButton.tap()
        }
        XCTAssertTrue(row.waitForExistence(timeout: Self.readyTimeout))
    }

    func testNativeChatSendsAndStreamsResponse() {
        launch(initialPath: "/chat?conversation_id=web_conv_seed")

        openSeededConversationIfNeeded()
        let composer = app.textViews["chat-composer"]
        XCTAssertTrue(composer.waitForExistence(timeout: Self.readyTimeout))
        composer.tap()
        composer.typeText("Hello")
        app.buttons["chat-send-button"].tap()

        XCTAssertTrue(app.staticTexts["Native reply to Hello"].waitForExistence(timeout: 20))
        // The group's collapsed line says what the call did, in the server's words.
        let toolGroup = app.descendants(matching: .any)
            .matching(NSPredicate(format: "label CONTAINS %@", "Searched notes for “shopping”"))
            .firstMatch
        XCTAssertTrue(toolGroup.waitForExistence(timeout: 20))
        attachScreenshot(named: "native-chat-streamed-tool-call")

        toolGroup.tap()
        XCTAssertTrue(app.staticTexts["Found shopping note"].waitForExistence(timeout: 10))
        attachScreenshot(named: "native-chat-tool-group-expanded")
    }

    /// Regression test for the scene-update watchdog hang (0x8BADF00D) that
    /// killed the app when sending a follow-up after a turn that used a tool
    /// returning a large result (build 23,
    /// scratch/FamilyAssistant-2026-06-27-192549.ips). The seeded conversation's
    /// latest turn carries a very large tool result; opening it and sending a
    /// follow-up must keep the app responsive. Before the fix the main thread
    /// wedges re-laying out the tool group and the streamed reply never arrives
    /// within budget, so the wait below times out (the in-test manifestation of
    /// the device watchdog kill).
    func testFollowUpAfterToolTurnStaysResponsive() {
        launch(initialPath: "/chat?conversation_id=web_conv_tool_heavy")

        openConversationIfNeeded(id: "web_conv_tool_heavy")

        // The "Show more" control is produced only by web_conv_tool_heavy's very
        // large (bounded) assistant answer, and sits at the bottom of that bubble
        // where the open-time scroll-to-bottom leaves it visible. Its presence
        // proves both that the *seeded* thread opened (a fresh chat has no
        // messages, so a missed row tap fails here) and that the large message
        // rendered without wedging the main thread.
        // web_conv_tool_heavy ends with this small message, so the open-time
        // scroll-to-bottom leaves it visible. Its presence proves the *seeded*
        // thread opened (a fresh chat has no messages, so a missed row tap fails
        // here) and that the thread — including the huge answer just above it —
        // rendered without wedging the main thread.
        XCTAssertTrue(
            app.staticTexts["Tool-heavy summary complete."].waitForExistence(timeout: 30),
            "Tool-heavy thread did not open/render — main thread likely wedged in layout."
        )

        let composer = app.textViews["chat-composer"]
        XCTAssertTrue(composer.waitForExistence(timeout: Self.readyTimeout))
        typeText("Anything else?", into: composer)
        app.buttons["chat-send-button"].tap()

        XCTAssertTrue(
            app.staticTexts["Native reply to Anything else?"].waitForExistence(timeout: 20),
            "Follow-up reply never appeared — the app froze re-laying out the tool-heavy thread."
        )
        attachScreenshot(named: "native-chat-tool-heavy-followup")
    }

    func testNativeChatInitialPromptDeepLinkSendsNewConversation() {
        launch(initialPath: "/chat?q=Deep%20link")

        XCTAssertTrue(app.staticTexts["Native reply to Deep link"].waitForExistence(timeout: 20))
        attachScreenshot(named: "native-chat-initial-prompt")
    }

    /// Regression test for external URL delivery. The app installs a custom
    /// scene delegate for home-screen quick actions, which replaces SwiftUI's
    /// internal scene delegate — the one that feeds `.onOpenURL`. URLs opened
    /// from outside the app (the `familyassistant://` scheme, and file "Open in
    /// Family Assistant" hand-offs, which use the same delivery path) must
    /// therefore be forwarded by the custom scene delegate; before that
    /// forwarding existed this test timed out because the deep link was
    /// silently dropped.
    func testExternalURLOpenRoutesIntoChat() {
        launch(initialPath: "/notes")
        XCTAssertTrue(app.navigationBars["Notes"].waitForExistence(timeout: Self.readyTimeout))

        XCUIDevice.shared.system.open(URL(string: "familyassistant://chat?q=External%20link")!)
        confirmOpenLinkAlertIfNeeded()

        XCTAssertTrue(
            app.staticTexts["Native reply to External link"].waitForExistence(timeout: 20),
            "Externally opened familyassistant:// URL was not routed into the chat tab."
        )
        attachScreenshot(named: "external-url-open-chat")
    }

    /// Taps "Open" on the system confirmation alert that can accompany an
    /// externally requested custom-scheme open. The alert is SpringBoard's, so
    /// it is not part of `app`'s element tree.
    private func confirmOpenLinkAlertIfNeeded() {
        let springboard = XCUIApplication(bundleIdentifier: "com.apple.springboard")
        let openButton = springboard.buttons["Open"]
        if openButton.waitForExistence(timeout: 5) {
            openButton.tap()
        }
    }

    /// End-to-end coverage for the file "Open in Family Assistant" hand-off:
    /// a file staged into `OpenURLCenter` at cold launch (where the scene
    /// delegate puts real document opens) must pull the app onto the Chat tab
    /// with the file uploaded as a draft attachment.
    func testSharedFileOpensChatWithDraftAttachment() {
        launch(
            initialPath: "/notes",
            extraEnvironment: ["FAMILY_ASSISTANT_UITEST_SHARED_FILE": "trip-itinerary.txt"]
        )

        // The share must win over the /notes launch route and land on Chat.
        XCTAssertTrue(
            app.staticTexts["trip-itinerary.txt"].waitForExistence(timeout: Self.readyTimeout),
            "Shared file never appeared as a chat draft attachment."
        )
        XCTAssertTrue(app.tabBars.firstMatch.buttons["Chat"].isSelected)
        attachScreenshot(named: "shared-file-draft-attachment")
    }

    /// Pasting a copied image via the composer's paste control must create a
    /// draft attachment.
    func testPastingImageAttachesDraftAttachment() {
        UIPasteboard.general.image = solidTestImage()
        launch(initialPath: "/chat")

        let composer = app.textViews["chat-composer"]
        XCTAssertTrue(composer.waitForExistence(timeout: Self.readyTimeout))

        let pasteButton = app.descendants(matching: .any)
            .matching(identifier: "chat-paste-button").firstMatch
        XCTAssertTrue(pasteButton.waitForExistence(timeout: 10))
        pasteButton.tap()

        let draftChip = app.descendants(matching: .any)
            .matching(NSPredicate(format: "identifier BEGINSWITH 'draft-attachment-'"))
            .firstMatch
        XCTAssertTrue(
            draftChip.waitForExistence(timeout: 20),
            "Pasted image never appeared as a chat draft attachment."
        )
        attachScreenshot(named: "pasted-image-draft-attachment")
    }

    /// Pasting a copied image directly into the composer input via the system
    /// edit menu must attach it as a draft attachment without inserting text.
    func testPastingImageDirectlyIntoComposerAttachesDraftAttachment() {
        UIPasteboard.general.image = solidTestImage()
        launch(initialPath: "/chat")

        let composer = app.textViews["chat-composer"]
        XCTAssertTrue(composer.waitForExistence(timeout: Self.readyTimeout))

        // Focus the composer, then open the system edit menu and tap Paste.
        composer.tap()
        let pasteMenuItem = app.menuItems["Paste"]
        if !pasteMenuItem.waitForExistence(timeout: 2) {
            composer.tap()
        }
        if !pasteMenuItem.waitForExistence(timeout: 3) {
            composer.press(forDuration: 1.0)
        }
        XCTAssertTrue(
            pasteMenuItem.waitForExistence(timeout: 5),
            "System Paste menu item did not appear for a copied image in the composer."
        )
        pasteMenuItem.tap()

        let draftChip = app.descendants(matching: .any)
            .matching(NSPredicate(format: "identifier BEGINSWITH 'draft-attachment-'"))
            .firstMatch
        XCTAssertTrue(
            draftChip.waitForExistence(timeout: 20),
            "Image pasted directly into the composer never appeared as a draft attachment."
        )
        XCTAssertEqual((composer.value as? String) ?? "", "")
        attachScreenshot(named: "pasted-image-directly-in-composer")
    }

    func testChatComposerOffersCameraCapture() {
        launch(initialPath: "/chat")

        XCTAssertTrue(app.textViews["chat-composer"].waitForExistence(timeout: Self.readyTimeout))
        XCTAssertTrue(
            app.buttons["chat-camera-button"].waitForExistence(timeout: 10),
            "Camera capture control never appeared in the chat composer."
        )
    }

    private func solidTestImage() -> UIImage {
        let size = CGSize(width: 8, height: 8)
        return UIGraphicsImageRenderer(size: size).image { context in
            UIColor.systemTeal.setFill()
            context.fill(CGRect(origin: .zero, size: size))
        }
    }

    func testTabBarSwitchesBetweenFeatureTabs() {
        launch(initialPath: "/notes")
        XCTAssertTrue(app.navigationBars["Notes"].waitForExistence(timeout: Self.readyTimeout))

        let tabBar = app.tabBars.firstMatch
        XCTAssertTrue(tabBar.buttons["Chat"].waitForExistence(timeout: 4))
        XCTAssertTrue(tabBar.buttons["Voice"].exists)
        XCTAssertTrue(tabBar.buttons["Notes"].exists)
        XCTAssertTrue(tabBar.buttons["Documents"].exists)
        XCTAssertTrue(tabBar.buttons["More"].exists)

        tabBar.buttons["More"].tap()
        XCTAssertTrue(app.navigationBars["More"].waitForExistence(timeout: 4))
        XCTAssertTrue(app.staticTexts["Events"].exists)
        attachScreenshot(named: "tab-more-list")

        tabBar.buttons["Documents"].tap()
        XCTAssertTrue(app.navigationBars["Documents"].waitForExistence(timeout: 6))

        tabBar.buttons["Notes"].tap()
        XCTAssertTrue(app.staticTexts["Shopping"].waitForExistence(timeout: 4))
    }

    func testNativeVoiceDeepLinkShowsMicrophoneFeedback() {
        launch(initialPath: "/voice")
        acceptMicrophonePermissionIfNeeded()

        XCTAssertTrue(app.navigationBars["Voice"].waitForExistence(timeout: Self.readyTimeout))
        XCTAssertTrue(app.otherElements["voice-mic-level"].waitForExistence(timeout: 10))
        attachScreenshot(named: "native-voice-microphone-feedback")
    }

    func testMoreTabOpensSettingsAndSignsOut() {
        launch(initialPath: "/notes")
        XCTAssertTrue(app.navigationBars["Notes"].waitForExistence(timeout: Self.readyTimeout))

        openMoreSettings()

        let signOut = app.buttons["settings-sign-out"]
        XCTAssertTrue(signOut.waitForExistence(timeout: 4))
        attachScreenshot(named: "settings-screen")

        signOut.tap()
        // Sign-out awaits a WKWebsiteDataStore cleanup that is slow in CI
        // simulators, so allow a generous window for the sign-in screen.
        XCTAssertTrue(
            app.staticTexts["Enter your server URL to get started"].waitForExistence(timeout: 30)
        )
    }

    func testPerTabNavigationStateIsPreservedAcrossTabSwitches() {
        launch(initialPath: "/notes")
        XCTAssertTrue(app.navigationBars["Notes"].waitForExistence(timeout: Self.readyTimeout))

        openMoreSettings()

        let tabBar = app.tabBars.firstMatch
        tabBar.buttons["Chat"].tap()
        tabBar.buttons["More"].tap()

        // The More tab kept its pushed Settings screen across the tab switch.
        XCTAssertTrue(app.navigationBars["Settings"].waitForExistence(timeout: 4))
    }

    /// Opens the More tab and drills into the Settings screen, scrolling the
    /// long destination list if the Settings row is below the fold.
    private func openMoreSettings() {
        let moreTab = app.tabBars.firstMatch.buttons["More"]
        XCTAssertTrue(moreTab.waitForExistence(timeout: Self.readyTimeout))
        moreTab.tap()

        // Wait for the overflow list itself before hunting for a row: on CI
        // simulators the tab transition and list render lag several seconds,
        // and looking for "Settings" too early is what made this flaky.
        XCTAssertTrue(app.navigationBars["More"].waitForExistence(timeout: Self.readyTimeout))

        // Settings sits below the fold in the overflow list. Scroll it into
        // view, retrying because the list can still be settling after it loads.
        let settings = app.staticTexts["Settings"]
        var attempts = 0
        while !settings.waitForExistence(timeout: 2), attempts < 5 {
            app.swipeUp()
            attempts += 1
        }

        XCTAssertTrue(settings.waitForExistence(timeout: 4))
        settings.tap()
        XCTAssertTrue(app.navigationBars["Settings"].waitForExistence(timeout: Self.readyTimeout))
    }

    func testDeepLinkSelectsDocumentsTab() {
        launch(initialPath: "/documents/")

        // A launch deep link must finish the cold start, the AuthManager session
        // bootstrap, and the tab routing before the Documents tab appears. That
        // chain runs long on CI simulators (observed >8s after the app idles), so
        // allow a generous window like the other launch-sensitive assertions.
        XCTAssertTrue(app.navigationBars["Documents"].waitForExistence(timeout: 30))
        XCTAssertTrue(app.tabBars.firstMatch.buttons["Documents"].isSelected)
        attachScreenshot(named: "deep-link-documents")
    }

    func testLargeConfirmationAutoOpensFullScreenScrollsAndCanMinimizeToScrollableBanner() {
        launch(
            initialPath: "/chat?conversation_id=web_conv_seed",
            extraEnvironment: ["FAMILY_ASSISTANT_UITEST_PENDING_CONFIRMATION": "long_args"]
        )
        openSeededConversationIfNeeded(readyElement: app.navigationBars["Approval Needed"])

        // Large arguments automatically open full screen so argument values are readable.
        XCTAssertTrue(
            app.navigationBars["Approval Needed"].waitForExistence(timeout: 15),
            "A confirmation with large argument values should automatically open full screen."
        )
        let fullScreenScroll = app.scrollViews["confirmation-fullscreen-scroll"]
        XCTAssertTrue(fullScreenScroll.waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts["school@example.test"].exists)

        // Scroll inside the full-screen confirmation to reach the bottom argument value.
        let fullScreenBottomMarker = fullScreenScroll.staticTexts["BOTTOM_OF_ARGUMENT_VALUE_MARKER"]
        XCTAssertFalse(
            fullScreenBottomMarker.isHittable,
            "The bottom argument value starts below the fold before scrolling."
        )
        for _ in 0..<8 where !fullScreenBottomMarker.isHittable {
            fullScreenScroll.swipeUp()
        }
        XCTAssertTrue(
            fullScreenBottomMarker.isHittable,
            "The full argument value should be rendered and reachable by scrolling."
        )
        attachScreenshot(named: "confirmation-fullscreen-scrolled")

        // Minimizing drops back to the scrollable top banner without immediately re-popping.
        app.buttons["confirmation-fullscreen-minimize"].tap()
        XCTAssertTrue(waitForNonExistence(of: app.navigationBars["Approval Needed"], timeout: 5))

        let banner = app.descendants(matching: .any)["pending-confirmations-banner"]
        XCTAssertTrue(banner.waitForExistence(timeout: 5))
        let bannerScroll = app.scrollViews["pending-confirmations-scroll"]
        XCTAssertTrue(bannerScroll.waitForExistence(timeout: 5))
        let bannerBottomMarker = bannerScroll.staticTexts["BOTTOM_OF_ARGUMENT_VALUE_MARKER"]
        XCTAssertFalse(
            bannerBottomMarker.isHittable,
            "In the compact top banner, the bottom argument value should start below the fold."
        )
        for _ in 0..<20 where !bannerBottomMarker.isHittable {
            bannerScroll.swipeUp()
        }
        XCTAssertTrue(
            bannerBottomMarker.isHittable,
            "Even when minimized to the top banner, scrolling should reach the bottom argument value."
        )
        XCTAssertFalse(app.navigationBars["Approval Needed"].exists)
        attachScreenshot(named: "confirmation-banner-scrolled")

        // Re-expanding returns to full screen and approving resolves the confirmation.
        let expandButton = app.buttons["approval-expand-req_long_args"]
        XCTAssertTrue(expandButton.waitForExistence(timeout: 5))
        expandButton.tap()
        XCTAssertTrue(app.navigationBars["Approval Needed"].waitForExistence(timeout: 5))

        let approveButton = app.buttons["confirmation-fullscreen-approve"]
        XCTAssertTrue(approveButton.waitForExistence(timeout: 5))
        approveButton.tap()

        XCTAssertTrue(waitForNonExistence(of: app.navigationBars["Approval Needed"], timeout: 5))
        XCTAssertTrue(waitForNonExistence(of: banner, timeout: 5))
    }

    func testCompactConfirmationStaysInScrollableBannerAndCanExpandToFullScreen() {
        launch(
            initialPath: "/chat?conversation_id=web_conv_seed",
            extraEnvironment: ["FAMILY_ASSISTANT_UITEST_PENDING_CONFIRMATION": "compact"]
        )
        let banner = app.descendants(matching: .any)["pending-confirmations-banner"]
        openSeededConversationIfNeeded(readyElement: banner)

        XCTAssertTrue(banner.waitForExistence(timeout: 15))
        XCTAssertFalse(
            app.navigationBars["Approval Needed"].exists,
            "A compact confirmation should stay in the scrollable top banner."
        )
        XCTAssertTrue(app.scrollViews["pending-confirmations-scroll"].waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts["light.kitchen"].waitForExistence(timeout: 5))

        let expandButton = app.buttons["approval-expand-req_compact"]
        XCTAssertTrue(expandButton.waitForExistence(timeout: 5))
        expandButton.tap()
        XCTAssertTrue(app.navigationBars["Approval Needed"].waitForExistence(timeout: 5))

        let rejectButton = app.buttons["confirmation-fullscreen-reject"]
        XCTAssertTrue(rejectButton.waitForExistence(timeout: 5))
        rejectButton.tap()

        XCTAssertTrue(waitForNonExistence(of: app.navigationBars["Approval Needed"], timeout: 5))
        XCTAssertTrue(waitForNonExistence(of: banner, timeout: 5))
    }

    private func tapSaveNoteButton() {
        let saveButton = app.buttons["Save Note"]
        if app.keyboards.firstMatch.exists {
            let start = app.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.35))
            let end = app.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.1))
            start.press(forDuration: 0.01, thenDragTo: end)
        }
        for _ in 0..<4 where !saveButton.exists || !saveButton.isHittable {
            let start = app.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.35))
            let end = app.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.1))
            start.press(forDuration: 0.01, thenDragTo: end)
        }
        XCTAssertTrue(saveButton.waitForExistence(timeout: 4))
        saveButton.tap()
    }

    private func launch(initialPath: String, extraEnvironment: [String: String] = [:]) {
        app = XCUIApplication()
        app.launchArguments = ["--ui-testing"]
        var environment = ["FAMILY_ASSISTANT_UITEST_INITIAL_PATH": initialPath]
        for (key, value) in extraEnvironment {
            environment[key] = value
        }
        app.launchEnvironment = environment
        app.launch()
    }

    private func waitForNonExistence(of element: XCUIElement, timeout: TimeInterval = 5) -> Bool {
        let expectation = XCTNSPredicateExpectation(predicate: NSPredicate(format: "exists == false"), object: element)
        return XCTWaiter.wait(for: [expectation], timeout: timeout) == .completed
    }

    private func acceptMicrophonePermissionIfNeeded() {
        addUIInterruptionMonitor(withDescription: "Microphone permission") { alert in
            let allowButton = alert.buttons["Allow"]
            if allowButton.exists {
                allowButton.tap()
                return true
            }
            let okButton = alert.buttons["OK"]
            if okButton.exists {
                okButton.tap()
                return true
            }
            return false
        }
        app.tap()
    }

    private func openSeededConversationIfNeeded(readyElement: XCUIElement? = nil) {
        if let readyElement, readyElement.waitForExistence(timeout: 3) {
            return
        }
        if app.staticTexts["Milk and apples."].waitForExistence(timeout: 3) {
            return
        }
        if let readyElement, readyElement.exists {
            return
        }
        let row = app.descendants(matching: .any)["conversation-row-web_conv_seed"]
        if row.waitForExistence(timeout: 6) {
            row.tap()
        }
    }

    /// Opens a seeded conversation by id when the launch deep link did not
    /// auto-open it (compact width can land on the conversation list). `marker`
    /// is a piece of the thread's content used to detect that it is already open.
    private func openConversationIfNeeded(id: String) {
        // The deep link normally opens the thread directly; in compact width the
        // launch can land on the conversation list, so tap the row if it's shown.
        if app.textViews["chat-composer"].waitForExistence(timeout: 4) {
            return
        }
        let row = app.descendants(matching: .any)["conversation-row-\(id)"]
        if row.waitForExistence(timeout: 6) {
            row.tap()
        }
    }

    /// Types into a field after ensuring it holds keyboard focus. On CI the
    /// first tap can land before a previously focused field resigns first
    /// responder, leaving `typeText` with no focused element; re-tapping until
    /// the element reports keyboard focus makes the flow deterministic.
    private func typeText(_ text: String, into element: XCUIElement, file: StaticString = #filePath, line: UInt = #line) {
        element.tap()
        var attempts = 0
        while !(element.value(forKey: "hasKeyboardFocus") as? Bool ?? false), attempts < 5 {
            element.tap()
            attempts += 1
        }
        XCTAssertTrue(
            element.value(forKey: "hasKeyboardFocus") as? Bool ?? false,
            "element did not gain keyboard focus",
            file: file,
            line: line
        )
        element.typeText(text)
    }

    private func attachScreenshot(named name: String) {
        let attachment = XCTAttachment(screenshot: app.screenshot())
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }
}
