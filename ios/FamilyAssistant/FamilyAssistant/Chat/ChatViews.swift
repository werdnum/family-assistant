import Combine
import PhotosUI
import SwiftUI
import UIKit
import UniformTypeIdentifiers

struct ChatRootView: View {
    @Environment(SharedAttachmentInbox.self) private var sharedAttachmentInbox
    @Environment(NotificationManager.self) private var notificationManager
    @State private var viewModel: ChatViewModel
    // Drives which column the compact (iPhone) split view shows. Bound so the
    // launch decision (restore a thread vs. land on the list) is honored
    // deterministically and stays in sync as the user opens threads / taps Back,
    // rather than letting the selection-before-data-loads race decide.
    @State private var preferredColumn: NavigationSplitViewColumn
    let authManager: AuthManager
    let route: ChatRoute
    private let draftSource: ProvisionalDraftSource?
    private let onConsumeOneShotRoute: (ChatRoute) -> Void
    private let onReturnToRoot: () -> Void

    init(
        authManager: AuthManager,
        route: ChatRoute,
        draftSource: ProvisionalDraftSource? = nil,
        onConsumeOneShotRoute: @escaping (ChatRoute) -> Void = { _ in },
        onReturnToRoot: @escaping () -> Void = {}
    ) {
        let model = ChatViewModel(
            authManager: authManager,
            conversationID: route.conversationID,
            initialPrompt: route.initialPrompt,
            startsNewConversation: route.newConversationRequestID != nil,
            outbox: .shared
        )
        _viewModel = State(initialValue: model)
        _preferredColumn = State(initialValue: model.conversationSelection == nil ? .sidebar : .detail)
        self.authManager = authManager
        self.route = route
        self.draftSource = draftSource
        self.onConsumeOneShotRoute = onConsumeOneShotRoute
        self.onReturnToRoot = onReturnToRoot
    }

    var body: some View {
        NavigationSplitView(preferredCompactColumn: $preferredColumn) {
            ConversationListView(viewModel: viewModel)
                .navigationTitle("Chats")
                .toolbar {
                    ToolbarItem(placement: .topBarTrailing) {
                        Button {
                            viewModel.startNewConversation()
                        } label: {
                            Label("New Chat", systemImage: "square.and.pencil")
                        }
                    }
                }
        } detail: {
            ChatThreadView(viewModel: viewModel)
                .navigationTitle("Chat")
                .navigationBarTitleDisplayMode(.inline)
                .toolbar {
                    if viewModel.syncPresentation != .live {
                        ToolbarItem(placement: .topBarLeading) {
                            LiveUpdatesIndicator(viewModel: viewModel)
                        }
                    }
                    ToolbarItemGroup(placement: .topBarTrailing) {
                        ConversationShareToolbar(
                            authManager: authManager,
                            conversationID: viewModel.shareableConversationID
                        )
                        ProfilePickerView(viewModel: viewModel)
                        IntelligencePickerView(viewModel: viewModel)
                    }
                }
        }
        .task {
            draftSource?.model = viewModel
            await viewModel.bootstrap(initialPrompt: route.initialPrompt)
            await importSharedAttachments(for: route)
            onConsumeOneShotRoute(route)
            // `onChange` below does not fire for a hint already pending at mount
            // (e.g. a push delivered during auth bootstrap or before this view
            // mounted), so consume the current value once the chat UI is ready.
            consumePendingPushHint()
        }
        .onChange(of: route) { _, newRoute in
            guard newRoute.navigationNonce != 0 || !newRoute.isEmpty else {
                return
            }
            Task {
                await viewModel.applyRoute(
                    conversationID: newRoute.conversationID,
                    initialPrompt: newRoute.initialPrompt,
                    newConversationRequestID: newRoute.newConversationRequestID
                )
                await importSharedAttachments(for: newRoute)
                onConsumeOneShotRoute(newRoute)
            }
        }
        .onChange(of: viewModel.conversationSelection) { _, selection in
            // Opening a thread reveals the detail column; tapping Back to the
            // list clears the selection and returns to the sidebar.
            preferredColumn = selection == nil ? .sidebar : .detail
            if selection == nil {
                onReturnToRoot()
            }
        }
        .onChange(of: notificationManager.pendingPushHint) { _, _ in
            consumePendingPushHint()
        }
        .alert(
            "Chat Error",
            isPresented: Binding(
                get: { viewModel.errorMessage != nil },
                set: { if !$0 { viewModel.errorMessage = nil } }
            )
        ) {
            Button("OK", role: .cancel) {}
        } message: {
            Text(viewModel.errorMessage ?? "")
        }
    }

    /// Deliver a foreground push hint (§4.6): targeted refresh of the referenced
    /// conversation + recent list, consumed once so a repeat push (a fresh id)
    /// re-fires. Backgrounded delivery is filtered in the coordinator. Called both
    /// from the `pendingPushHint` observer and once on mount, because `onChange`
    /// does not fire for a value already set before the view appeared.
    private func consumePendingPushHint() {
        guard let hint = notificationManager.pendingPushHint else {
            return
        }
        viewModel.pushHintReceived(conversationID: hint.conversationID)
        notificationManager.clearPendingPushHint()
    }

    private func importSharedAttachments(for route: ChatRoute) async {
        guard let batchID = route.sharedAttachmentBatchID,
              let batch = sharedAttachmentInbox.consume(batchID: batchID)
        else {
            return
        }
        await viewModel.addSharedAttachments(batch)
    }
}

struct ConversationShareToolbar: View {
    let conversationID: String?

    @State private var shareViewModel: ConversationShareViewModel
    @State private var shareURL: URL?

    init(authManager: AuthManager, conversationID: String?) {
        self.conversationID = conversationID
        _shareViewModel = State(
            initialValue: ConversationShareViewModel(
                apiClient: ChatAPIClient(authManager: authManager)
            )
        )
    }

    var body: some View {
        HStack(spacing: 12) {
            switch shareViewModel.status {
            case .unavailable:
                EmptyView()
            case .loading:
                Button {} label: {
                    Label("Loading sharing status", systemImage: "square.and.arrow.up")
                }
                .disabled(true)
            case .inactive:
                shareButton(label: "Share Conversation")
            case .active:
                shareButton(label: "Replace Shared Conversation Link")
                Button(role: .destructive) {
                    guard let conversationID else { return }
                    Task { await shareViewModel.revokeShare(target: .conversation(conversationID)) }
                } label: {
                    Label("Stop Sharing Conversation", systemImage: "link.badge.minus")
                }
                .disabled(shareViewModel.isUpdating)
                .accessibilityIdentifier("stop-sharing-conversation")
            case .failed:
                Button {
                    Task { await shareViewModel.loadStatus(target: conversationID.map { .conversation($0) }) }
                } label: {
                    Label("Retry Loading Sharing Status", systemImage: "arrow.clockwise")
                }
                .accessibilityIdentifier("retry-sharing-status")
            }
        }
        .task(id: conversationID) {
            await shareViewModel.loadStatus(target: conversationID.map { .conversation($0) })
        }
        .sheet(
            item: Binding(
                get: { shareURL.map(ShareURL.init(url:)) },
                set: { if $0 == nil { shareURL = nil } }
            )
        ) { item in
            ShareSheet(activityItems: [item.url])
        }
        .alert(
            "Sharing Error",
            isPresented: Binding(
                get: { shareViewModel.actionErrorMessage != nil },
                set: { if !$0 { shareViewModel.actionErrorMessage = nil } }
            )
        ) {
            Button("OK", role: .cancel) {}
        } message: {
            Text(shareViewModel.actionErrorMessage ?? "")
        }
    }

    private func shareButton(label: String) -> some View {
        Button {
            guard let conversationID else { return }
            Task {
                shareURL = await shareViewModel.createShare(target: .conversation(conversationID))
            }
        } label: {
            Label(label, systemImage: "square.and.arrow.up")
        }
        .disabled(shareViewModel.isUpdating)
        .accessibilityIdentifier("share-conversation")
    }
}

private struct ConversationListView: View {
    var viewModel: ChatViewModel
    @State private var searchText = ""
    /// Server results for the query they were fetched for; results for an older
    /// query are never shown against newer text.
    @State private var searchResults: ChatConversationSearchResults?
    @State private var searchFailed = false

    private static let searchDebounce: Duration = .milliseconds(300)

    private var searchQuery: String {
        searchText.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private var isAwaitingSearchResults: Bool {
        !searchQuery.isEmpty && searchResults?.query != searchQuery && !searchFailed
    }

    /// The whole list, or the server's matches for the current query (empty
    /// until they arrive).
    private var displayedConversations: [ChatConversationSummary] {
        let query = searchQuery
        guard !query.isEmpty else {
            return viewModel.conversations
        }
        guard let searchResults, searchResults.query == query else {
            return []
        }
        return searchResults.conversations
    }

    var body: some View {
        List(selection: Binding(
            get: { viewModel.conversationSelection },
            set: { viewModel.updateSelection($0) }
        )) {
            if viewModel.conversationsRefreshFailed {
                ConversationListRefreshBanner(
                    lastRefreshed: viewModel.conversationsLastRefreshedAt,
                    message: viewModel.conversationsRefreshFailureMessage
                )
            }
            if searchFailed {
                Label("Couldn’t search chats. Edit the search to try again.", systemImage: "exclamationmark.triangle")
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                    .accessibilityIdentifier("conversation-search-failed")
            }
            if displayedConversations.isEmpty && !viewModel.isLoadingConversations && !isAwaitingSearchResults
                && !searchFailed
            {
                if searchQuery.isEmpty {
                    ContentUnavailableView("No Chats", systemImage: "message", description: Text("Start a new chat."))
                } else {
                    ContentUnavailableView.search(text: searchQuery)
                }
            } else {
                ForEach(displayedConversations) { conversation in
                    ConversationRow(conversation: conversation)
                        .tag(conversation.conversationID)
                        .accessibilityIdentifier("conversation-row-\(conversation.conversationID)")
                }
                if let searchResults, searchResults.query == searchQuery {
                    ConversationSearchMoreRow(results: searchResults) {
                        await loadMoreSearchResults()
                    }
                }
            }
        }
        .searchable(text: $searchText, prompt: "Search chats")
        .task(id: searchQuery) {
            await runSearch(for: searchQuery)
        }
        .refreshable {
            await viewModel.refreshConversations()
        }
        .overlay {
            if viewModel.isLoadingConversations && viewModel.conversations.isEmpty {
                ProgressView("Loading chats...")
            } else if isAwaitingSearchResults && displayedConversations.isEmpty {
                ProgressView()
            }
        }
    }

    /// Runs as the `.task(id:)` for the current query, so typing another
    /// character cancels both the debounce and any request still in flight.
    private func runSearch(for query: String) async {
        searchFailed = false
        guard !query.isEmpty else {
            searchResults = nil
            return
        }
        do {
            try await Task.sleep(for: Self.searchDebounce)
            let firstPage = try await viewModel.searchConversations(matching: query)
            searchResults = ChatConversationSearchResults(query: query, firstPage: firstPage)
        } catch {
            if !Task.isCancelled {
                searchFailed = true
            }
        }
    }

    /// Runs while the end of the current matches is on screen; a newer query
    /// replaces `searchResults`, so a page for an older one is dropped.
    private func loadMoreSearchResults() async {
        guard let results = searchResults, results.hasMore, !results.loadMoreFailed else {
            return
        }
        do {
            let page = try await viewModel.searchConversations(matching: results.query, offset: results.nextOffset)
            guard searchResults?.query == results.query, searchResults?.nextOffset == results.nextOffset else {
                return
            }
            searchResults?.append(page)
        } catch {
            if !Task.isCancelled, searchResults?.query == results.query {
                searchResults?.loadMoreFailed = true
            }
        }
    }
}

/// The end of a search's matches: loads the next page once scrolled into view.
struct ConversationSearchMoreRow: View {
    let results: ChatConversationSearchResults
    let loadMore: () async -> Void

    var body: some View {
        if results.loadMoreFailed {
            Label("Couldn’t load more chats. Edit the search to try again.", systemImage: "exclamationmark.triangle")
                .font(.footnote)
                .foregroundStyle(.secondary)
                .accessibilityIdentifier("conversation-search-more-failed")
        } else if results.hasMore {
            ProgressView()
                .frame(maxWidth: .infinity)
                // Keyed by offset, so a page that lands while the row is still
                // visible starts the next one.
                .task(id: results.nextOffset) {
                    await loadMore()
                }
                .accessibilityIdentifier("conversation-search-loading-more")
        }
    }
}

/// A non-blocking row shown atop the conversation list when a refresh failed. The
/// list keeps its cached rows (iOS convention: a failed pull-to-refresh doesn't clear
/// content); this surfaces the failure and the last-good time in-place, which a modal
/// or the thread-scoped banner couldn't do on the list column.
private struct ConversationListRefreshBanner: View {
    let lastRefreshed: Date?
    /// Actionable detail replacing the generic title (an auth wall); nil keeps
    /// the default text.
    let message: String?

    private var subtitle: String {
        guard let lastRefreshed else {
            return "Not yet refreshed"
        }
        return "Last updated \(lastRefreshed.formatted(date: .omitted, time: .standard))"
    }

    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: "exclamationmark.triangle.fill")
                .foregroundStyle(.orange)
            VStack(alignment: .leading, spacing: 2) {
                Text(message ?? "Couldn’t refresh")
                    .font(.subheadline.weight(.medium))
                Text(subtitle)
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("conversation-list-refresh-failed")
    }
}

private struct ConversationRow: View {
    let conversation: ChatConversationSummary

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text(conversation.displayTitle)
                    .lineLimit(2)
                    .font(.headline)
                Spacer()
                Text(conversation.lastTimestamp, style: .date)
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            if let matchExcerpt = conversation.matchExcerpt, !matchExcerpt.isEmpty {
                Text(matchExcerpt)
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
            }
            HStack(spacing: 8) {
                Label("\(conversation.messageCount)", systemImage: "text.bubble")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                Text(conversation.conversationID)
                    .font(.caption2)
                    .foregroundStyle(.tertiary)
                    .lineLimit(1)
            }
        }
        .padding(.vertical, 4)
        .contextMenu {
            Button {
                UIPasteboard.general.string = conversation.conversationID
            } label: {
                Label("Copy Conversation ID", systemImage: "doc.on.doc")
            }
        }
    }
}

struct ChatThreadView: View {
    var viewModel: ChatViewModel
    /// Keep the reader's place when the view reappears, as Home does when a
    /// pushed thread is popped. Otherwise every appearance lands at the bottom.
    var keepsScrollPositionOnReappear = false

    @State private var peekedDelegation: ChatPendingDelegation?
    @State private var expandedConfirmationID: ExpandedConfirmationID?
    @State private var autoPresentedConfirmationIDs: Set<String> = []
    @State private var isOnScreen = false

    var body: some View {
        VStack(spacing: 0) {
            PendingConfirmationsBanner(viewModel: viewModel) { confirmation in
                autoPresentedConfirmationIDs.insert(confirmation.requestID)
                expandedConfirmationID = ExpandedConfirmationID(id: confirmation.requestID)
            }
            BrowserLiveViewCard(
                controller: viewModel.browserLiveView,
                isRunning: viewModel.isBrowserActivityRunning,
                isBrowserProfile: viewModel.isBrowserProfile
            )
            ChatScenePhaseMountGate(viewModel: viewModel) {
                messageScrollArea
            }

            PendingDelegationsChip(viewModel: viewModel) { delegation in
                if delegation.subconversationID != nil {
                    peekedDelegation = delegation
                }
            }
            ThreadInlineBanner(viewModel: viewModel)
            Divider()
            ChatComposerView(viewModel: viewModel)
        }
        // A view pushed over this one, or another tab, takes it off screen,
        // so nothing read underneath is marked read.
        .onAppear {
            isOnScreen = true
            viewModel.setOnScreen(true)
            syncPendingConfirmationPresentation()
        }
        .onDisappear {
            isOnScreen = false
            viewModel.setOnScreen(false)
        }
        .onChange(of: viewModel.conversationID) { _, _ in
            peekedDelegation = nil
        }
        .onChange(of: viewModel.pendingConfirmations) { _, _ in
            syncPendingConfirmationPresentation()
        }
        .sheet(item: $peekedDelegation) { delegation in
            if let context = viewModel.subconversationPeekContext(),
               delegation.subconversationID != nil {
                SubconversationPeekSheetView(
                    conversationID: context.conversationID,
                    rootDelegation: delegation,
                    authManager: context.authManager,
                    apiClient: context.apiClient,
                    modelTierLabels: viewModel.modelTierLabels,
                    onClose: { peekedDelegation = nil }
                )
            }
        }
        .fullScreenCover(item: $expandedConfirmationID) { selection in
            if let confirmation = viewModel.pendingConfirmations.first(where: { $0.requestID == selection.id }) {
                ConfirmationFullScreenView(
                    confirmation: confirmation,
                    totalPendingCount: viewModel.pendingConfirmations.count,
                    viewModel: viewModel,
                    onMinimize: { expandedConfirmationID = nil }
                )
            } else {
                Color.clear
                    .onAppear { expandedConfirmationID = nil }
            }
        }
    }

    private func syncPendingConfirmationPresentation() {
        let liveIDs = Set(viewModel.pendingConfirmations.map(\.requestID))
        autoPresentedConfirmationIDs.formIntersection(liveIDs)

        if let expandedID = expandedConfirmationID?.id, !liveIDs.contains(expandedID) {
            expandedConfirmationID = nil
        }

        guard isOnScreen, expandedConfirmationID == nil else {
            return
        }
        if let next = ConfirmationPresentationPolicy.nextAutoFullScreenConfirmation(
            from: viewModel.pendingConfirmations,
            alreadyAutoPresented: autoPresentedConfirmationIDs
        ) {
            autoPresentedConfirmationIDs.insert(next.requestID)
            expandedConfirmationID = ExpandedConfirmationID(id: next.requestID)
        }
    }

    private var messageScrollArea: some View {
        // Auto-follow is centralized in `StickyBottomScroll`: it lands at the
        // bottom on appear and follows new content only while the user is near
        // the bottom — a passive reply that arrives while they have scrolled up
        // to read history must not yank them down (nor force a non-settling
        // bottom-anchored re-measure that trips the scene-update watchdog).
        // Sending a message is a user-initiated event that always pins to the
        // bottom, signalled explicitly via `scrollToLatestRequestID` (it can't be
        // inferred from the last bubble, which is the assistant loading
        // placeholder right after a send). Passive follow is gated on application
        // state inside `StickyBottomScroll`, without making this heavy parent
        // observe `scenePhase`; a background phase change must not invalidate the
        // eager message stack. `forceFollowTrigger` is not gated — it only ever
        // changes on an active user send.
        StickyBottomScroll(
            followTrigger: viewModel.visibleGroupedMessages.last?.id,
            forceFollowTrigger: viewModel.scrollToLatestRequestID,
            canFollow: { UIApplication.shared.applicationState == .active },
            landsAtBottomOnlyOnFirstAppear: keepsScrollPositionOnReappear,
            onNearBottomChange: { viewModel.setScrolledToLatest($0) }
        ) {
            VStack(spacing: 14) {
                if !viewModel.hasEarlierMessages {
                    ThreadOriginBanner(viewModel: viewModel)
                }
                if viewModel.messages.isEmpty && !viewModel.isLoadingMessages {
                    ContentUnavailableView {
                        Label("Ask Family Assistant", systemImage: "sparkles")
                    } description: {
                        Text("Start with a message or attach a file.")
                    }
                    .padding(.top, 80)
                }
                if viewModel.hasEarlierMessages {
                    Button {
                        Task { await viewModel.loadEarlierMessages() }
                    } label: {
                        if viewModel.isLoadingEarlierMessages {
                            HStack(spacing: 8) {
                                ProgressView()
                                    .controlSize(.small)
                                Text("Loading earlier messages…")
                            }
                        } else {
                            Text("Load earlier messages")
                        }
                    }
                    .font(.subheadline)
                    .padding(.vertical, 4)
                    .disabled(viewModel.isLoadingEarlierMessages)
                    .accessibilityIdentifier("chat-load-earlier")
                }
                ForEach(viewModel.visibleGroupedMessages) { message in
                    MessageBubble(message: message, viewModel: viewModel)
                        .id(message.id)
                        .accessibilityIdentifier("chat-message-\(message.id)")
                }
                if viewModel.hasNewerMessages {
                    Button("Load newer messages") {
                        viewModel.showNewerMessages()
                    }
                    .font(.subheadline)
                    .padding(.vertical, 4)
                    .accessibilityIdentifier("chat-load-newer")
                }
            }
            .padding()
        }
        // Dragging the messages is how the keyboard goes away: nothing else
        // in the thread dismisses it, so a keyboard that ends up over the
        // composer would otherwise stay there.
        .scrollDismissesKeyboard(.interactively)
        .overlay {
            if viewModel.isLoadingMessages && viewModel.messages.isEmpty {
                ProgressView("Loading messages...")
            }
        }
    }
}

/// Keeps scene lifecycle observation out of `ChatThreadView`, whose body owns the
/// bounded eager message stack. A phase change should update only a lightweight
/// observer; invalidating the parent while backgrounding can spend the entire
/// scene-update watchdog budget rebuilding dynamic properties for every row.
private struct ChatScenePhaseMountGate<Content: View>: View {
    var viewModel: ChatViewModel
    @ViewBuilder let content: () -> Content

    @State private var hasMountedContent = false

    var body: some View {
        Group {
            if hasMountedContent {
                content()
            } else {
                // Offscreen background launch (push / state restoration /
                // snapshot): laying out a restored thread before the scene has
                // ever been active overruns the scene-update watchdog.
                Color.clear
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .background {
            ChatScenePhaseObserver { oldPhase, newPhase in
                if !hasMountedContent, viewModel.shouldRenderThread(
                    isActive: newPhase == .active,
                    hasMountedBefore: false
                ) {
                    hasMountedContent = true
                }

                // A turn can finish while the app is suspended. The coordinator
                // latches the observed background and runs the resync on the next
                // real resume — catching the two-firing `.background → .inactive →
                // .active` sequence a single-transition predicate used to miss —
                // while transient `.inactive → .active` blips are ignored.
                viewModel.scenePhaseChanged(old: oldPhase, new: newPhase)
            }
        }
    }
}

private struct ChatScenePhaseObserver: View {
    @Environment(\.scenePhase) private var scenePhase
    let phaseChanged: (_ oldPhase: ScenePhase, _ newPhase: ScenePhase) -> Void

    var body: some View {
        Color.clear
            .frame(width: 0, height: 0)
            .accessibilityHidden(true)
            .onChange(of: scenePhase, initial: true) { oldPhase, newPhase in
                phaseChanged(oldPhase, newPhase)
            }
    }
}

/// Whether `text` contains anything that could render as formatted markdown.
///
/// Used as a cheap fast path: plain prose (the common reply, and most of every
/// streamed reply before any syntax appears) skips the markdown parser entirely
/// and renders as plain `Text`. It is deliberately conservative — it returns
/// `true` whenever any markdown construct *could* be present, so formatting is
/// never silently dropped; only genuinely plain text takes the fast path.
func containsMarkdownSyntax(_ text: String) -> Bool {
    // Inline markers can appear anywhere on a line.
    let inlineMarkers: Set<Character> = ["*", "_", "`", "[", "]", "|", "~", "<"]
    if text.contains(where: inlineMarkers.contains) {
        return true
    }
    // Block markers only count at the start of a (whitespace-stripped) line:
    // headings (#), blockquotes (>), unordered lists (-, +) and ordered lists
    // (digits followed by . or )).
    for rawLine in text.split(separator: "\n", omittingEmptySubsequences: false) {
        let line = rawLine.drop { $0 == " " || $0 == "\t" }
        guard let first = line.first else {
            continue
        }
        if first == "#" || first == ">" || first == "-" || first == "+" {
            return true
        }
        if first.isNumber {
            let afterDigits = line.drop(while: \.isNumber)
            if let marker = afterDigits.first, marker == "." || marker == ")" {
                return true
            }
        }
    }
    return false
}

@MainActor
protocol ChatAttachmentLoading: AnyObject {
    var attachmentCacheScope: String { get }

    func authenticatedImageData(for attachment: ChatAttachment) async throws -> Data
    func authenticatedAttachmentFileURL(for attachment: ChatAttachment) async throws -> URL
    func downloadAttachmentForSharing(_ attachment: ChatAttachment) async -> URL?
}

extension ChatViewModel: ChatAttachmentLoading {}

/// What served a reply, spelled out under its thumbs.
private struct ServedByDetailsView: View {
    let rows: [ServedByRow]

    var body: some View {
        Group {
            if rows.isEmpty {
                Text("No model details were recorded.")
                    .foregroundStyle(.secondary)
            } else {
                Grid(alignment: .leadingFirstTextBaseline, horizontalSpacing: 12, verticalSpacing: 2) {
                    ForEach(rows, id: \.label) { row in
                        GridRow {
                            Text(row.label)
                                .foregroundStyle(.secondary)
                            Text(row.value)
                                .frame(maxWidth: .infinity, alignment: .leading)
                        }
                        .accessibilityElement(children: .combine)
                    }
                }
            }
        }
        .font(.caption)
        .padding(.horizontal, 10)
        .padding(.vertical, 6)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color(.tertiarySystemBackground), in: RoundedRectangle(cornerRadius: 6))
        .accessibilityIdentifier("served-by-details")
    }
}

struct MessageBubble: View {
    @Environment(\.homeThreads) private var homeThreads
    let message: ChatMessage
    let attachmentLoader: any ChatAttachmentLoading
    let retryViewModel: ChatViewModel?
    let userRoleTitle: String
    /// Tier id to user-facing name. Empty where no profile list is available (a
    /// shared transcript), which falls back to naming the tier by its id.
    let modelTierLabels: [String: String]
    @State private var isAskingWhatWasWrong = false
    @State private var feedbackComment = ""
    @State private var feedbackSaveFailed = false
    @State private var showsServedBy = false

    init(
        message: ChatMessage,
        viewModel: ChatViewModel,
        userRoleTitle: String = "You"
    ) {
        self.message = message
        attachmentLoader = viewModel
        retryViewModel = viewModel
        self.userRoleTitle = userRoleTitle
        modelTierLabels = viewModel.modelTierLabels
    }

    init(
        message: ChatMessage,
        attachmentLoader: any ChatAttachmentLoading,
        userRoleTitle: String,
        modelTierLabels: [String: String] = [:]
    ) {
        self.message = message
        self.attachmentLoader = attachmentLoader
        retryViewModel = nil
        self.userRoleTitle = userRoleTitle
        self.modelTierLabels = modelTierLabels
    }

    /// The intelligence level this reply ran at, named as the user chose it.
    ///
    /// Shown only on a bubble that carries no tool calls — the answer that ends
    /// the turn. Every assistant message of a turn records the same resolved
    /// tier (it is frozen for the run), so badging the tool-call bubbles too
    /// would repeat one fact several times down a single turn.
    private var modelTierLabel: String? {
        guard !isUser, message.toolCalls.isEmpty, let tier = message.modelTier else {
            return nil
        }
        // A live experiment's arm stays hidden so ratings of it are blind.
        if message.modelTierSource == "experiment" {
            return "Experiment"
        }
        return modelTierLabels[tier] ?? tier
    }

    private var isUser: Bool {
        message.role == .user
    }

    /// Images hoisted into the reply itself.
    private var inlineImages: [ChatAttachment] {
        message.inlineImageAttachments
    }

    /// Videos hoisted into the reply itself as playable poster cards.
    private var inlineVideos: [ChatAttachment] {
        message.inlineVideoAttachments
    }

    /// Audio attachments hoisted into the reply itself as inline players.
    private var inlineAudios: [ChatAttachment] {
        message.inlineAudioAttachments
    }

    /// Non-media files hoisted out of collapsed tool groups so they remain
    /// directly visible, previewable, and downloadable on the bubble.
    private var hoistedFiles: [ChatAttachment] {
        message.hoistedFileAttachments
    }

    /// The hoisted attachments' identities, so neither the message's own strip
    /// nor the tool group renders a second copy of what is already shown on the
    /// bubble.
    private var hoistedKeys: Set<String> {
        Set(inlineImages.map(\.dedupeKey))
            .union(inlineVideos.map(\.dedupeKey))
            .union(inlineAudios.map(\.dedupeKey))
            .union(hoistedFiles.map(\.dedupeKey))
    }

    var body: some View {
        if let threadID = message.movedToThread {
            // The turn itself is in the thread now; Home shows where it went.
            MovedTurnMarker(threadID: threadID, store: homeThreads)
        } else if let threadID = message.startedThread, let homeThreads {
            if let thread = homeThreads.thread(conversationID: threadID), thread.isOneShot {
                QuickAnswerCardView(thread: thread, store: homeThreads)
                    .padding(.vertical, 4)
            } else {
                ThreadCardView(threadID: threadID, store: homeThreads)
                    .padding(.vertical, 4)
            }
        } else if let rejection = message.reviewRejection {
            ReviewRejectionCardView(rejection: rejection)
                .padding(.vertical, 4)
        } else {
            bubble
        }
    }

    /// What the context menu quotes for a thread action on this bubble.
    private var threadActionQuote: String {
        let text = message.text.trimmingCharacters(in: .whitespacesAndNewlines)
        return text.isEmpty ? "This exchange" : String(text.prefix(300))
    }

    @ViewBuilder
    private var threadActionMenuItems: some View {
        if let homeThreads, let actions = retryViewModel?.threadActions(for: message) {
            if actions.canContinue {
                Button {
                    homeThreads.presentedSheet = .continueFrom(
                        anchorMessageID: actions.messageID,
                        quote: threadActionQuote
                    )
                } label: {
                    Label("Continue in Thread…", systemImage: "arrow.turn.down.right")
                }
            }
            if actions.canMove {
                Button {
                    homeThreads.presentedSheet = .move(messageID: actions.messageID, quote: threadActionQuote)
                } label: {
                    Label("Move to Thread…", systemImage: "arrow.right.square")
                }
            }
        }
        if let homeThreads, let target = retryViewModel?.shareTarget(for: message) {
            Button {
                homeThreads.presentedSheet = .share(target)
            } label: {
                Label("Share Message…", systemImage: "square.and.arrow.up")
            }
        }
    }

    private var bubble: some View {
        VStack(alignment: .leading, spacing: 10) {
            if let threadID = message.echoedFromThread {
                EchoedThreadHeader(threadID: threadID, store: homeThreads)
            }
            HStack(spacing: 6) {
                Label(roleTitle, systemImage: isUser ? "person.crop.circle" : "sparkles")
                    .font(.caption.bold())
                if let profile = message.processingProfileID {
                    Text(profile)
                        .font(.caption2)
                        .padding(.horizontal, 6)
                        .padding(.vertical, 2)
                        .background(.thinMaterial, in: Capsule())
                }
                if let modelTierLabel {
                    Text(modelTierLabel)
                        .font(.caption2)
                        .padding(.horizontal, 6)
                        .padding(.vertical, 2)
                        .background(.thinMaterial, in: Capsule())
                        .accessibilityLabel(
                            message.modelTierSource == "user"
                                ? "Intelligence: \(modelTierLabel), you chose it"
                                : "Intelligence: \(modelTierLabel)"
                        )
                        .accessibilityIdentifier("model-tier-badge")
                }
            }
            .foregroundStyle(.secondary)

            let liveQuestion: ChatUserQuestion? =
                message.userQuestionID.flatMap { retryViewModel?.userQuestionsByID[$0] }
                ?? message.userQuestion
            let suppressFallbackSegments = AskUserQuestionCardView.shouldSuppressFallbackSegments(
                for: message,
                hasLiveQuestion: liveQuestion != nil
            )

            if message.isLoading && message.text.isEmpty && message.toolCalls.isEmpty && liveQuestion == nil {
                LoadingDotsView()
            }
            if !suppressFallbackSegments {
                // Text and tool calls in the order they happened, so text written
                // after a lookup sits below it.
                ForEach(message.segments) { segment in
                    switch segment {
                    case .text(_, let text):
                        // Always route through the budgeted renderer. It decides plain
                        // vs markdown on a bounded prefix, so a huge plain response
                        // can't render as one unbounded `Text` and the syntax scan
                        // stays bounded — both layout-watchdog hazards if the plain
                        // fast path lived here.
                        NativeMarkdownView(markdown: text)
                    case .tools(_, let toolCalls):
                        // In Home, a call that started a thread is the thread's card,
                        // kept out of the collapsed group so it is always visible.
                        let split = ThreadCardSplit(
                            toolCalls: toolCalls,
                            showsCards: homeThreads != nil,
                            hasThread: { homeThreads?.thread(forSourceToolCallID: $0) != nil }
                        )
                        if !split.otherCalls.isEmpty {
                            ToolGroupView(
                                toolCalls: split.otherCalls,
                                hoistedAttachmentKeys: hoistedKeys,
                                attachmentLoader: attachmentLoader
                            )
                        }
                        if let homeThreads {
                            ForEach(split.threadCalls) { call in
                                ThreadCardView(call: call, store: homeThreads)
                            }
                        }
                    }
                }
            }
            if let liveQuestion {
                AskUserQuestionCardView(question: liveQuestion) { answers, freeText, optionIndex in
                    guard let retryViewModel else { return }
                    try await retryViewModel.answerQuestion(
                        liveQuestion,
                        answers: answers,
                        freeText: freeText,
                        optionIndex: optionIndex
                    )
                }
            }
            if let suggestions = message.suggestedResponses,
               !suggestions.isEmpty,
               let retryViewModel,
               !retryViewModel.isStreaming,
               retryViewModel.messages.last?.id == message.id
            {
                SuggestedResponseChipsView(
                    suggestions: suggestions,
                    disabled: retryViewModel.isSubmittingDraft
                ) { text in
                    let anchorID = ReadMarkerGate.persistedID(of: message.id)
                    Task {
                        await retryViewModel.sendSuggestedResponse(text, anchorMessageID: anchorID)
                    }
                }
            }
            // Attachments belong with the answer, not behind a disclosure arrow:
            // a tool group stays collapsed, so an image, video, audio, or document
            // left inside it would be invisible even though the reply produced it.
            if !inlineImages.isEmpty {
                ResponseImageGallery(images: inlineImages, attachmentLoader: attachmentLoader)
            }
            if !inlineVideos.isEmpty {
                ResponseVideoGallery(videos: inlineVideos, attachmentLoader: attachmentLoader)
            }
            if !inlineAudios.isEmpty {
                ResponseAudioGallery(audios: inlineAudios, attachmentLoader: attachmentLoader)
            }
            if !isUser, !hoistedFiles.isEmpty {
                ResponseDocumentList(files: hoistedFiles, attachmentLoader: attachmentLoader)
            }
            let stripAttachments: [ChatAttachment] = if isUser {
                message.attachments
            } else {
                message.attachments.filter { !hoistedKeys.contains($0.dedupeKey) }
            }
            if !stripAttachments.isEmpty {
                AttachmentStrip(attachments: stripAttachments, attachmentLoader: attachmentLoader)
            }
            if let retryViewModel, let failed = retryViewModel.failedSend(for: message) {
                Button {
                    Task { await retryViewModel.retryFailedSend(turnID: failed.turnID) }
                } label: {
                    Label("Retry", systemImage: "arrow.clockwise")
                        .font(.caption.bold())
                }
                .buttonStyle(.bordered)
                .tint(.red)
                // Retrying tears down the current transport before resubscribing, so
                // it must not fire while a newer turn is actively streaming (it would
                // cancel that unrelated in-flight reply). Mirrors the composer's
                // send guard.
                .disabled(retryViewModel.isStreaming)
                .accessibilityIdentifier("chat-retry-\(message.id)")
            }
            if let retryViewModel, retryViewModel.canRate(message) {
                // Re-derived on every render, so withdrawing an experiment
                // turn's rating hides details that were open.
                let canReveal = message.canRevealServedBy
                HStack(spacing: 4) {
                    feedbackButtons
                    if canReveal {
                        servedByButton
                    }
                }
                if canReveal && showsServedBy {
                    ServedByDetailsView(rows: message.servedByRows(
                        profileLabel: message.processingProfileID.map { id in
                            retryViewModel.profiles.first { $0.id == id }?.description ?? id
                        },
                        tierLabels: modelTierLabels
                    ))
                }
            }
        }
        // One textSelection for the whole bubble. It applies to every Text in the
        // subtree, so per-element copies are redundant and only add layout work.
        .textSelection(.enabled)
        // Long-press copies the entire message in one tap. textSelection stays
        // enabled alongside it, so press-and-drag partial selection (and the
        // selection menu's Select All) remain available for sub-message copies.
        .contextMenu {
            if !message.text.isEmpty {
                Button {
                    UIPasteboard.general.string = message.text
                } label: {
                    Label("Copy", systemImage: "doc.on.doc")
                }
            }
            threadActionMenuItems
        }
        .alert("What was wrong?", isPresented: $isAskingWhatWasWrong) {
            TextField("Optional", text: $feedbackComment)
                .onChange(of: feedbackComment) { _, comment in
                    if comment.count > maxTurnFeedbackCommentLength {
                        feedbackComment = String(comment.prefix(maxTurnFeedbackCommentLength))
                    }
                }
            Button("Send") {
                let comment = feedbackComment.trimmingCharacters(in: .whitespacesAndNewlines)
                if !comment.isEmpty {
                    Task { await rate(.down, comment: comment) }
                }
            }
            Button("Skip", role: .cancel) {}
        }
        .alert("Couldn't save your feedback", isPresented: $feedbackSaveFailed) {
            Button("OK", role: .cancel) {}
        } message: {
            Text("Try again.")
        }
        .padding(12)
        .background(isUser ? Color.accentColor.opacity(0.16) : Color(.secondarySystemBackground))
        .clipShape(RoundedRectangle(cornerRadius: 8))
        .overlay {
            if message.status == .failed {
                RoundedRectangle(cornerRadius: 8)
                    .strokeBorder(Color.red.opacity(0.5), lineWidth: 1)
            }
        }
        // Cap the bubble to a single concrete width, then push it to its side with
        // alignment rather than a flexible Spacer. The old HStack + Spacer(minLength:)
        // + maxWidth:680 combination made the bubble width depend on a flexible
        // sibling, so SwiftUI re-proposed candidate widths and re-measured the
        // (selectable, possibly markdown) text repeatedly — a layout-watchdog hazard.
        .frame(maxWidth: 680, alignment: .leading)
        .frame(maxWidth: .infinity, alignment: isUser ? .trailing : .leading)
    }

    /// Thumbs up and down under a finished reply. Pressing the active one
    /// withdraws the rating; a thumbs down then asks, optionally, what was wrong.
    private var feedbackButtons: some View {
        HStack(spacing: 4) {
            feedbackButton(.up, label: "Good response", systemImage: "hand.thumbsup")
            feedbackButton(.down, label: "Bad response", systemImage: "hand.thumbsdown")
        }
        .font(.caption)
        .foregroundStyle(.secondary)
    }

    /// "Which model answered": opens the summary of what served the reply.
    private var servedByButton: some View {
        Button {
            showsServedBy.toggle()
        } label: {
            Image(systemName: showsServedBy ? "eye.slash" : "eye")
                .foregroundStyle(showsServedBy ? Color.accentColor : Color.secondary)
                .frame(minWidth: 32, minHeight: 28)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .font(.caption)
        .accessibilityLabel("Which model answered")
        .accessibilityValue(showsServedBy ? "Shown" : "Hidden")
        .accessibilityIdentifier("reveal-served-by")
    }

    private func feedbackButton(_ rating: ChatTurnRating, label: String, systemImage: String) -> some View {
        let isActive = message.feedback == rating
        return Button {
            Task { await toggle(rating) }
        } label: {
            Image(systemName: isActive ? "\(systemImage).fill" : systemImage)
                .foregroundStyle(isActive ? (rating == .up ? Color.accentColor : Color.red) : Color.secondary)
                .frame(minWidth: 32, minHeight: 28)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(label)
        .accessibilityAddTraits(isActive ? .isSelected : [])
    }

    private func toggle(_ rating: ChatTurnRating) async {
        if message.feedback == rating {
            await rate(nil)
            return
        }
        if await rate(rating) == .saved, rating == .down {
            feedbackComment = ""
            isAskingWhatWasWrong = true
        }
    }

    @discardableResult
    private func rate(_ rating: ChatTurnRating?, comment: String? = nil) async -> TurnFeedbackOutcome {
        guard let retryViewModel, let turnID = message.turnID else {
            return .failed
        }
        let outcome = await retryViewModel.rateTurn(turnID, rating: rating, comment: comment)
        if outcome == .failed {
            feedbackSaveFailed = true
        }
        return outcome
    }

    private var roleTitle: String {
        switch message.role {
        case .user:
            userRoleTitle
        case .assistant:
            "Assistant"
        case .system:
            "System"
        case .tool:
            "Tool"
        case .error:
            "Error"
        }
    }
}

#if DEBUG
/// Test seam for the chat-layout budget/fuzz harness (`ChatLayoutBudgetTests`).
/// Renders the production message-list layout — `ScrollView` + bounded `VStack` +
/// `MessageBubble` — over an explicit message array so a hosting controller can
/// force a content-sizing pass and time it. This also covers the fixed maximum
/// eager window used to stay below the process-exit watchdog. Mirrors
/// `ChatThreadView.messageScrollArea` without the scroll-position plumbing. The
/// invariant the harness enforces is that this layout stays bounded (well under
/// the scene-update watchdog) for any message shape; see
/// docs/design/ios-chat-layout-watchdog-crash.md.
struct ChatMessageListLayoutProbe: View {
    let messages: [ChatMessage]
    let viewModel: ChatViewModel

    var body: some View {
        ScrollView {
            VStack(spacing: 14) {
                ForEach(messages) { message in
                    MessageBubble(message: message, viewModel: viewModel)
                        .id(message.id)
                }
            }
            .padding()
        }
    }
}
#endif

/// Reports whether a view inside a `ScrollView` is actually in the viewport.
/// An eager child of a `ScrollView` stays mounted when scrolled out of view, so
/// its appearance alone cannot prove it is visible; iOS 18's scroll visibility
/// can. iOS 17 falls back to appearance.
private struct ScrollViewportVisibilityReporter: ViewModifier {
    let report: ((Bool) -> Void)?

    func body(content: Content) -> some View {
        if let report {
            if #available(iOS 18.0, *) {
                content.onScrollVisibilityChange(threshold: 0.01) { report($0) }
            } else {
                content
                    .onAppear { report(true) }
                    .onDisappear { report(false) }
            }
        } else {
            content
        }
    }
}

/// A vertically scrolling container that keeps the newest content pinned to the
/// bottom as it grows — but only when the caller's `shouldFollow` gate allows,
/// and NEVER with animation.
///
/// This is the single choke point for every auto-following list in the app (the
/// chat thread and the voice transcript), mirroring how `MarkdownRenderBudget`
/// is the single choke point for per-message layout cost. Both invariants exist
/// to keep the app clear of the scene-update layout watchdog (0x8BADF00D), which
/// is a *class* of bug rather than one shape:
///
/// - **Never animate the follow scroll.** An animated `scrollTo(.bottom)` past a
///   tall row re-places the message stack on every animation frame without
///   settling — a main-thread wedge. (This is why the voice transcript, which
///   previously animated on every streamed token, is routed through here.)
/// - **Only follow when the gate allows.** A passive arrival while the user has
///   scrolled up must not fire a bottom-anchored `scrollTo`, which forces the
///   stack to re-resolve its bottom anchor and re-measure backwards over the
///   visible rows without converging (scratch/FamilyAssistant-2026-07-07-090155.ips).
///
/// Near-bottom is tracked with a zero-height sentinel at the end of the content:
/// it is laid out only when the true bottom is on screen, so its appearance
/// state is exactly "is the user at the bottom". `shouldFollow` receives that
/// state and returns whether to follow. A user-initiated event that should
/// always pin to the bottom regardless of scroll position (e.g. the user
/// sending a message) is signalled separately via `forceFollowTrigger`, because
/// that intent is an event, not something derivable from the content.
/// See docs/design/ios-chat-layout-watchdog-crash.md.
struct StickyBottomScroll<Content: View>: View {
    /// Changes whenever new content that may warrant a follow has arrived (the
    /// newest row's id, its streamed text, …). A `nil` value never follows.
    let followTrigger: AnyHashable?
    /// Changes whenever a user-initiated event should scroll to the bottom
    /// unconditionally (ignoring `shouldFollow`) — e.g. the user just sent a
    /// message and expects to see it. `nil`/unchanged never scrolls.
    let forceFollowTrigger: AnyHashable?
    /// Given whether the user is currently near the bottom, whether to follow a
    /// `followTrigger` change. Defaults to "only when near the bottom".
    let shouldFollow: (_ isNearBottom: Bool) -> Bool
    /// Read at trigger time so lifecycle suppression does not require an
    /// `@Environment(\.scenePhase)` dependency in the heavy scrolling subtree.
    let canFollow: () -> Bool
    /// Land at the bottom only the first time the list appears, so a list that
    /// stays mounted under a pushed view keeps its place when shown again.
    let landsAtBottomOnlyOnFirstAppear: Bool
    /// Told whenever the reader arrives at or leaves the bottom.
    let onNearBottomChange: ((Bool) -> Void)?
    @ViewBuilder let content: () -> Content

    @State private var isNearBottom = true
    @State private var hasPendingFollow = false
    @State private var hasLandedAtBottom = false

    init(
        followTrigger: AnyHashable?,
        forceFollowTrigger: AnyHashable? = nil,
        shouldFollow: @escaping (_ isNearBottom: Bool) -> Bool = { $0 },
        canFollow: @escaping () -> Bool = { true },
        landsAtBottomOnlyOnFirstAppear: Bool = false,
        onNearBottomChange: ((Bool) -> Void)? = nil,
        @ViewBuilder content: @escaping () -> Content
    ) {
        self.followTrigger = followTrigger
        self.forceFollowTrigger = forceFollowTrigger
        self.shouldFollow = shouldFollow
        self.canFollow = canFollow
        self.landsAtBottomOnlyOnFirstAppear = landsAtBottomOnlyOnFirstAppear
        self.onNearBottomChange = onNearBottomChange
        self.content = content
    }

    /// Stable id of the bottom sentinel. Scrolling to it (anchor `.bottom`)
    /// places the last real row fully on screen.
    private static var bottomAnchorID: String { "sticky-bottom-anchor" }

    var body: some View {
        ScrollViewReader { proxy in
            ScrollView {
                content()
                Color.clear
                    .frame(height: 1)
                    .id(Self.bottomAnchorID)
                    .accessibilityHidden(true)
                    .onAppear { isNearBottom = true }
                    .onDisappear { isNearBottom = false }
                    .modifier(ScrollViewportVisibilityReporter(report: onNearBottomChange))
            }
            .onAppear {
                // The list can mount already populated (a restored thread, or
                // returning from a backgrounded scene). Land at the bottom so the
                // newest content is visible. No animation.
                guard !(landsAtBottomOnlyOnFirstAppear && hasLandedAtBottom) else {
                    return
                }
                hasLandedAtBottom = true
                proxy.scrollTo(Self.bottomAnchorID, anchor: .bottom)
            }
            .onChange(of: followTrigger) {
                guard followTrigger != nil, shouldFollow(isNearBottom) else {
                    return
                }
                guard canFollow() else {
                    hasPendingFollow = true
                    return
                }
                hasPendingFollow = false
                proxy.scrollTo(Self.bottomAnchorID, anchor: .bottom)
            }
            .onReceive(NotificationCenter.default.publisher(for: UIApplication.didBecomeActiveNotification)) { _ in
                guard hasPendingFollow, canFollow() else {
                    return
                }
                hasPendingFollow = false
                proxy.scrollTo(Self.bottomAnchorID, anchor: .bottom)
            }
            .onChange(of: forceFollowTrigger) {
                guard forceFollowTrigger != nil else {
                    return
                }
                hasPendingFollow = false
                proxy.scrollTo(Self.bottomAnchorID, anchor: .bottom)
            }
        }
    }
}

struct ChatComposerView: View {
    @Environment(\.homeThreads) private var homeThreads
    var viewModel: ChatViewModel
    @State private var selectedPhotoItem: PhotosPickerItem?
    @State private var capturesPhoto = false
    @State private var importsFiles = false
    @State private var handledFocusRequestID: UUID?
    @State private var isComposerFocused = false

    // While a turn runs the main composer doubles as the steer input: an empty
    // box → Stop, text in the box → Steer. When idle it sends a normal message.
    private var hasComposerText: Bool {
        !viewModel.draftText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    private var sendButtonEnabled: Bool {
        viewModel.isStreaming || viewModel.canSendDraft
    }

    private var actionButtonImage: String {
        guard viewModel.isStreaming else { return "arrow.up" }
        return hasComposerText ? "arrow.up" : "stop.fill"
    }

    private var actionButtonLabel: String {
        if viewModel.isSubmittingDraft { return "Sending" }
        guard viewModel.isStreaming else { return "Send" }
        return hasComposerText ? "Steer" : "Stop"
    }

    private var actionButtonIdentifier: String {
        guard viewModel.isStreaming else { return "chat-send-button" }
        return hasComposerText ? "chat-steer-button" : "chat-stop-button"
    }

    var body: some View {
        VStack(spacing: 8) {
            // Steering sends text only, so attachments can't ride along on a
            // steer. Hide the attachment UI while a turn runs to avoid a picked
            // file being silently dropped from the steer and then sent with the
            // next normal message.
            if !viewModel.isStreaming, !viewModel.draftAttachments.isEmpty {
                DraftAttachmentStrip(viewModel: viewModel)
            }
            if let steerError = viewModel.steerErrorMessage {
                Text(steerError)
                    .font(.caption)
                    .foregroundStyle(.red)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .accessibilityIdentifier("chat-steer-error")
            }
            if !viewModel.pendingSteers.isEmpty {
                PendingSteersStrip(steers: viewModel.pendingSteers)
            }
            if let outbox = viewModel.outbox, !viewModel.queuedSends.isEmpty {
                QueuedSendsStrip(outbox: outbox, sends: viewModel.queuedSends)
            }
            if let replyTarget = viewModel.homeReplyTarget, !viewModel.isStreaming {
                HomeReplyTargetBar(thread: replyTarget) {
                    viewModel.cancelHomeReply()
                }
            }
            if let stopWarning = viewModel.stopWarningMessage {
                Text(stopWarning)
                    .font(.caption)
                    .foregroundStyle(.orange)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .accessibilityIdentifier("chat-stop-warning")
            }
            HStack(alignment: .bottom, spacing: 4) {
                if !viewModel.isStreaming {
                    Button {
                        capturesPhoto = true
                    } label: {
                        Image(systemName: "camera")
                            .font(.title3)
                            .foregroundStyle(.secondary)
                            .frame(width: 44, height: 44)
                            .contentShape(Rectangle())
                    }
                    .disabled(!UIImagePickerController.isSourceTypeAvailable(.camera))
                    .accessibilityLabel("Take Photo")
                    .accessibilityIdentifier("chat-camera-button")

                    PhotosPicker(selection: $selectedPhotoItem, matching: .images) {
                        Image(systemName: "photo")
                            .font(.title3)
                            .foregroundStyle(.secondary)
                            .frame(width: 44, height: 44)
                            .contentShape(Rectangle())
                    }
                    .accessibilityLabel("Add Photo")

                    Button {
                        importsFiles = true
                    } label: {
                        Image(systemName: "paperclip")
                            .font(.title3)
                            .foregroundStyle(.secondary)
                            .frame(width: 44, height: 44)
                            .contentShape(Rectangle())
                    }
                    .accessibilityLabel("Add File")

                    // PasteButton reads the pasteboard without the system
                    // paste-permission prompt and disables itself while the
                    // pasteboard holds no image, giving a one-tap shortcut
                    // alongside pasting directly into the composer.
                    PasteButton(payloadType: PastedChatImage.self) { images in
                        Task { @MainActor in
                            for image in images {
                                await viewModel.addImageData(
                                    image.data,
                                    filename: "\(UUID().uuidString).\(image.filenameExtension)",
                                    mimeType: image.mimeType
                                )
                            }
                        }
                    }
                    .labelStyle(.iconOnly)
                    .buttonBorderShape(.capsule)
                    .frame(height: 44)
                    .accessibilityLabel("Paste Image")
                    .accessibilityIdentifier("chat-paste-button")
                }

                ChatComposerTextInput(
                    placeholder: viewModel.isStreaming
                        ? "Steer the assistant"
                        : viewModel.homeReplyTarget != nil ? "Reply" : "Message",
                    text: Binding(
                        get: { viewModel.draftText },
                        set: { viewModel.draftText = $0 }
                    ),
                    isFocused: $isComposerFocused,
                    allowsImagePaste: !viewModel.isStreaming,
                    accessibilityIdentifier: "chat-composer",
                    onPasteImage: { image in
                        Task { @MainActor in
                            await viewModel.addImageData(
                                image.data,
                                filename: "\(UUID().uuidString).\(image.filenameExtension)",
                                mimeType: image.mimeType
                            )
                        }
                    },
                    onPasteImageError: { error in
                        viewModel.reportAttachmentImportError(
                            "Could not import the pasted image. \(error.localizedDescription)"
                        )
                    }
                )
                    .frame(maxWidth: .infinity, minHeight: 44)
                    .padding(.horizontal, 4)

                Button {
                    if viewModel.isStreaming {
                        if hasComposerText {
                            Task { await viewModel.sendSteerDraft() }
                        } else {
                            Task { await viewModel.stopTurn() }
                        }
                    } else {
                        Task { await viewModel.sendDraft() }
                    }
                } label: {
                    Group {
                        if viewModel.isSubmittingDraft {
                            ProgressView()
                                .tint(.white)
                                .accessibilityIdentifier("chat-send-progress")
                        } else {
                            Image(systemName: actionButtonImage)
                                .font(.body.weight(.semibold))
                                .foregroundStyle(.white)
                        }
                    }
                        .frame(width: 32, height: 32)
                        .background(
                            sendButtonEnabled || viewModel.isSubmittingDraft
                                ? Color.accentColor : Color.secondary.opacity(0.4)
                        )
                        .clipShape(Circle())
                        // The visible circle stays compact; the tappable area
                        // is the 44pt minimum touch target.
                        .frame(width: 44, height: 44)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .disabled(viewModel.isSubmittingDraft || (!viewModel.isStreaming && !viewModel.canSendDraft))
                // In Home, a long press picks another assistant for the message.
                .contextMenu {
                    if let homeThreads, viewModel.canSendDraftAsThread, viewModel.homeReplyTarget == nil {
                        Button {
                            homeThreads.presentedSheet = .sendAsThread
                        } label: {
                            Label("Send To…", systemImage: "person.2")
                        }
                    }
                }
                .accessibilityLabel(actionButtonLabel)
                .accessibilityIdentifier(actionButtonIdentifier)
            }
            .padding(.horizontal, 6)
            .background(
                RoundedRectangle(cornerRadius: 22, style: .continuous)
                    .fill(Color(.secondarySystemBackground))
            )
        }
        .padding(.horizontal)
        .padding(.vertical, 6)
        .frame(maxWidth: .infinity)
        .background(.bar)
        .onChange(of: viewModel.composerFocusRequestID, initial: true) { _, requestID in
            guard let requestID, handledFocusRequestID != requestID else {
                return
            }
            handledFocusRequestID = requestID
            isComposerFocused = true
        }
        // iOS 27 restores a backgrounded app's keyboard without restoring the
        // keyboard's safe area, leaving the composer underneath it. Coming
        // back without the keyboard avoids that; the draft is kept, and a tap
        // on the composer brings the keyboard back laid out correctly.
        .onReceive(NotificationCenter.default.publisher(for: UIApplication.didEnterBackgroundNotification)) { _ in
            isComposerFocused = false
        }
        .onChange(of: selectedPhotoItem) { _, item in
            guard let item else { return }
            Task {
                defer { selectedPhotoItem = nil }
                guard let contentType = Self.supportedPhotoContentType(for: item),
                      let mimeType = contentType.preferredMIMEType
                else {
                    viewModel.reportAttachmentImportError("Selected image type is not supported.")
                    return
                }
                do {
                    guard let data = try await item.loadTransferable(type: Data.self) else {
                        viewModel.reportAttachmentImportError("Could not import the selected photo.")
                        return
                    }
                    let uploadData = try Self.uploadData(forPickedPhotoData: data, mimeType: mimeType)
                    let uploadMIMEType = ChatConstants.uploadMIMEType(forPickedPhotoMIMEType: mimeType)
                    let fileExtension = ChatConstants.uploadFilenameExtension(
                        forPickedPhotoMIMEType: mimeType,
                        fallback: contentType.preferredFilenameExtension
                    )
                    await viewModel.addImageData(
                        uploadData,
                        filename: "\(UUID().uuidString).\(fileExtension)",
                        mimeType: uploadMIMEType
                    )
                } catch {
                    viewModel.reportAttachmentImportError("Could not import the selected photo. \(error.localizedDescription)")
                }
            }
        }
        .fullScreenCover(isPresented: $capturesPhoto) {
            CameraImagePicker(isPresented: $capturesPhoto) { image in
                do {
                    let capturedImage = try CapturedChatImage(image: image)
                    Task {
                        await viewModel.addImageData(
                            capturedImage.data,
                            filename: "\(UUID().uuidString).\(capturedImage.filenameExtension)",
                            mimeType: capturedImage.mimeType
                        )
                    }
                } catch {
                    viewModel.reportAttachmentImportError(
                        "Could not import the captured photo. \(error.localizedDescription)"
                    )
                }
            }
            .ignoresSafeArea()
        }
        .fileImporter(
            isPresented: $importsFiles,
            allowedContentTypes: [.item],
            allowsMultipleSelection: true
        ) { result in
            if case .success(let urls) = result {
                for url in urls {
                    Task { await viewModel.addAttachment(fileURL: url) }
                }
            }
        }
    }

    private static func supportedPhotoContentType(for item: PhotosPickerItem) -> UTType? {
        item.supportedContentTypes.first { contentType in
            guard contentType.conforms(to: .image),
                  let mimeType = contentType.preferredMIMEType
            else {
                return false
            }
            return ChatConstants.allowedPhotoPickerMIMETypes.contains(mimeType)
        }
    }

    private static func uploadData(forPickedPhotoData data: Data, mimeType: String) throws -> Data {
        guard ChatConstants.photoPickerTranscodedMIMETypes.contains(mimeType) else {
            return data
        }
        guard let image = UIImage(data: data),
              let jpegData = image.jpegData(compressionQuality: 0.9)
        else {
            throw ChatAPIError.validation("Could not convert the selected photo to JPEG.")
        }
        return jpegData
    }
}

struct CapturedChatImage: Equatable {
    let data: Data
    let mimeType = "image/jpeg"
    let filenameExtension = "jpg"

    init(image: UIImage) throws {
        guard let data = image.jpegData(compressionQuality: 0.9) else {
            throw ChatAPIError.validation("Could not convert the captured photo to JPEG.")
        }
        self.data = data
    }
}

private struct CameraImagePicker: UIViewControllerRepresentable {
    @Binding var isPresented: Bool
    let onCapture: (UIImage) -> Void

    func makeCoordinator() -> Coordinator {
        Coordinator(parent: self)
    }

    func makeUIViewController(context: Context) -> UIImagePickerController {
        let picker = UIImagePickerController()
        picker.sourceType = .camera
        picker.cameraCaptureMode = .photo
        picker.allowsEditing = false
        picker.delegate = context.coordinator
        return picker
    }

    func updateUIViewController(_ uiViewController: UIImagePickerController, context: Context) {}

    final class Coordinator: NSObject, UINavigationControllerDelegate, UIImagePickerControllerDelegate {
        private let parent: CameraImagePicker

        init(parent: CameraImagePicker) {
            self.parent = parent
        }

        func imagePickerControllerDidCancel(_ picker: UIImagePickerController) {
            parent.isPresented = false
        }

        func imagePickerController(
            _ picker: UIImagePickerController,
            didFinishPickingMediaWithInfo info: [UIImagePickerController.InfoKey: Any]
        ) {
            if let image = info[.originalImage] as? UIImage {
                parent.onCapture(image)
            }
            parent.isPresented = false
        }
    }
}

/// Multiline text input backed by `UITextView` so standard iOS paste gestures
/// (edit-menu Paste, hardware-keyboard Cmd+V, three-finger paste, drag/drop)
/// can import images directly into the composer as draft attachments instead
/// of being rejected by SwiftUI's text-only `TextField`.
private struct ChatComposerTextInput: UIViewRepresentable {
    let placeholder: String
    @Binding var text: String
    @Binding var isFocused: Bool
    let allowsImagePaste: Bool
    let accessibilityIdentifier: String
    let onPasteImage: (PastedChatImage) -> Void
    let onPasteImageError: (Error) -> Void

    static let maxLines = 6

    func makeCoordinator() -> Coordinator {
        Coordinator(parent: self)
    }

    func makeUIView(context: Context) -> ComposerTextView {
        let textView = ComposerTextView()
        textView.delegate = context.coordinator
        textView.pasteDelegate = context.coordinator.pasteHandler
        textView.font = UIFont.preferredFont(forTextStyle: .body)
        textView.adjustsFontForContentSizeCategory = true
        textView.textColor = .label
        textView.backgroundColor = .clear
        textView.allowsEditingTextAttributes = false
        textView.isScrollEnabled = false
        textView.textContainer.lineFragmentPadding = 0
        textView.textContainerInset = UIEdgeInsets(top: 12, left: 0, bottom: 12, right: 0)
        textView.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        textView.setContentHuggingPriority(.defaultLow, for: .horizontal)
        textView.accessibilityIdentifier = accessibilityIdentifier
        textView.maxLines = Self.maxLines
        textView.placeholder = placeholder
        textView.allowsImagePaste = allowsImagePaste
        textView.text = text
        textView.updatePlaceholderVisibility()
        textView.updateScrollEnabledIfNeeded(maxLines: Self.maxLines, scrollCaretIntoView: false)
        return textView
    }

    func updateUIView(_ uiView: ComposerTextView, context: Context) {
        context.coordinator.parent = self
        uiView.placeholder = placeholder
        uiView.allowsImagePaste = allowsImagePaste
        uiView.accessibilityIdentifier = accessibilityIdentifier
        // Skip programmatic writes while IME marked text is active so CJK or
        // accented composition is not interrupted, unless the draft was cleared
        // (for example on send) and the text view must empty immediately.
        if text.isEmpty {
            if !(uiView.text ?? "").isEmpty || uiView.markedTextRange != nil {
                context.coordinator.applyingProgrammaticText {
                    if uiView.markedTextRange != nil {
                        uiView.unmarkText()
                    }
                    applyText("", to: uiView)
                }
            }
        } else if uiView.markedTextRange == nil, uiView.text != text {
            context.coordinator.applyingProgrammaticText {
                applyText(text, to: uiView)
            }
        }
        context.coordinator.syncFocus(of: uiView, requested: isFocused)
    }

    private func applyText(_ text: String, to uiView: ComposerTextView) {
        uiView.text = text
        uiView.updatePlaceholderVisibility()
        uiView.updateScrollEnabledIfNeeded(maxLines: Self.maxLines, scrollCaretIntoView: false)
        uiView.invalidateIntrinsicContentSize()
    }

    func sizeThatFits(_ proposal: ProposedViewSize, uiView: ComposerTextView, context: Context) -> CGSize? {
        let fallbackWidth = uiView.bounds.width > 0 ? uiView.bounds.width : 200
        if let proposedWidth = proposal.width, proposedWidth.isFinite {
            let width = max(0, proposedWidth)
            let height = uiView.preferredHeight(
                forWidth: width > 0 ? width : fallbackWidth,
                maxLines: Self.maxLines
            )
            return CGSize(width: width, height: height)
        }
        let height = uiView.preferredHeight(forWidth: fallbackWidth, maxLines: Self.maxLines)
        return CGSize(width: fallbackWidth, height: height)
    }

    final class Coordinator: NSObject, UITextViewDelegate {
        var parent: ChatComposerTextInput
        private var lastAppliedFocus = false
        private var isApplyingProgrammaticText = false
        lazy var pasteHandler = ComposerImagePasteHandler(
            allowsImagePaste: { [weak self] in self?.parent.allowsImagePaste ?? false },
            onPasteImage: { [weak self] image in self?.parent.onPasteImage(image) },
            onPasteImageError: { [weak self] error in self?.parent.onPasteImageError(error) }
        )

        init(parent: ChatComposerTextInput) {
            self.parent = parent
        }

        func applyingProgrammaticText(_ body: () -> Void) {
            let wasApplying = isApplyingProgrammaticText
            isApplyingProgrammaticText = true
            defer { isApplyingProgrammaticText = wasApplying }
            body()
        }

        @MainActor
        func syncFocus(of textView: ComposerTextView, requested: Bool) {
            guard requested != lastAppliedFocus else {
                return
            }
            lastAppliedFocus = requested
            if requested {
                if textView.window != nil {
                    textView.pendingFocusOnWindowAttach = false
                    if !textView.isFirstResponder {
                        textView.becomeFirstResponder()
                    }
                } else {
                    textView.pendingFocusOnWindowAttach = true
                }
            } else {
                textView.pendingFocusOnWindowAttach = false
                if textView.isFirstResponder {
                    textView.resignFirstResponder()
                }
            }
        }

        func textViewDidBeginEditing(_ textView: UITextView) {
            lastAppliedFocus = true
            if !parent.isFocused {
                DispatchQueue.main.async { [weak self] in
                    self?.parent.isFocused = true
                }
            }
        }

        func textViewDidEndEditing(_ textView: UITextView) {
            lastAppliedFocus = false
            if parent.isFocused {
                DispatchQueue.main.async { [weak self] in
                    self?.parent.isFocused = false
                }
            }
        }

        func textViewDidChange(_ textView: UITextView) {
            if let composer = textView as? ComposerTextView {
                composer.updatePlaceholderVisibility()
                composer.updateScrollEnabledIfNeeded(maxLines: ChatComposerTextInput.maxLines, scrollCaretIntoView: true)
            }
            textView.invalidateIntrinsicContentSize()
            guard !isApplyingProgrammaticText else {
                return
            }
            let updatedText = textView.text ?? ""
            if parent.text != updatedText {
                parent.text = updatedText
            }
        }
    }
}

/// `UITextPasteDelegate` shared by the composer's `UITextView` to intercept
/// pasted or dropped image items while letting plain text paste normally.
@MainActor
final class ComposerImagePasteHandler: NSObject, UITextPasteDelegate {
    private let allowsImagePaste: () -> Bool
    private let onPasteImage: (PastedChatImage) -> Void
    private let onPasteImageError: (Error) -> Void

    init(
        allowsImagePaste: @escaping () -> Bool,
        onPasteImage: @escaping (PastedChatImage) -> Void,
        onPasteImageError: @escaping (Error) -> Void
    ) {
        self.allowsImagePaste = allowsImagePaste
        self.onPasteImage = onPasteImage
        self.onPasteImageError = onPasteImageError
    }

    func textPasteConfigurationSupporting(
        _ textPasteConfigurationSupporting: any UITextPasteConfigurationSupporting,
        transform item: any UITextPasteItem
    ) {
        let provider = item.itemProvider
        guard allowsImagePaste(), PastedChatImage.canLoad(from: provider) else {
            item.setDefaultResult()
            return
        }
        // Keep the paste item open while loading bytes from the provider so
        // UIKit preserves the trusted pasteboard grant (and Universal
        // Clipboard transfer progress) across the async read, then discard
        // the item so nothing is inserted into the text view itself.
        let onPasteImage = onPasteImage
        let onPasteImageError = onPasteImageError
        Task { @MainActor in
            defer { item.setNoResult() }
            do {
                let image = try await PastedChatImage.load(from: provider)
                onPasteImage(image)
            } catch {
                onPasteImageError(error)
            }
        }
    }
}

/// `UITextView` subclass that accepts pasted images alongside plain text and
/// hands them off to the composer's attachment pipeline via `UITextPasteDelegate`.
final class ComposerTextView: UITextView {
    static let imagePasteboardTypeIdentifiers: [String] = [
        UTType.image.identifier,
        UTType.png.identifier,
        UTType.jpeg.identifier,
        UTType.gif.identifier,
        UTType.webP.identifier,
        UTType.heic.identifier,
        UTType.tiff.identifier,
    ]

    var pasteboard: UIPasteboard = .general
    var pendingFocusOnWindowAttach = false
    var maxLines = ChatComposerTextInput.maxLines

    var allowsImagePaste = true {
        didSet {
            if oldValue != allowsImagePaste {
                updatePasteConfiguration()
            }
        }
    }

    var placeholder = "" {
        didSet {
            placeholderLabel.text = placeholder
            accessibilityLabel = placeholder
        }
    }

    private let placeholderLabel: UILabel = {
        let label = UILabel()
        label.font = UIFont.preferredFont(forTextStyle: .body)
        label.adjustsFontForContentSizeCategory = true
        label.textColor = .placeholderText
        label.numberOfLines = 1
        label.lineBreakMode = .byTruncatingTail
        label.isUserInteractionEnabled = false
        label.isAccessibilityElement = false
        return label
    }()

    override init(frame: CGRect, textContainer: NSTextContainer?) {
        super.init(frame: frame, textContainer: textContainer)
        commonInit()
    }

    required init?(coder: NSCoder) {
        super.init(coder: coder)
        commonInit()
    }

    private func commonInit() {
        addSubview(placeholderLabel)
        updatePasteConfiguration()
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(handleDidEnterBackground),
            name: UIApplication.didEnterBackgroundNotification,
            object: nil
        )
    }

    deinit {
        NotificationCenter.default.removeObserver(self)
    }

    @objc private func handleDidEnterBackground() {
        // Resign synchronously before suspension: SwiftUI may defer
        // `updateUIView` until foreground, leaving the keyboard up on resume.
        pendingFocusOnWindowAttach = false
        if isFirstResponder {
            resignFirstResponder()
        }
    }

    override func didMoveToWindow() {
        super.didMoveToWindow()
        if window != nil, pendingFocusOnWindowAttach {
            pendingFocusOnWindowAttach = false
            becomeFirstResponder()
        }
    }

    override func layoutSubviews() {
        super.layoutSubviews()
        let inset = textContainerInset
        let padding = textContainer.lineFragmentPadding
        let x = inset.left + padding
        let width = max(0, bounds.width - x - inset.right - padding)
        let height = ceil((placeholderLabel.font ?? UIFont.preferredFont(forTextStyle: .body)).lineHeight)
        placeholderLabel.frame = CGRect(x: x, y: inset.top, width: width, height: height)
        // Reconcile scrolling once the view has a real width (e.g. a
        // pre-populated >6-line draft on initial mount, or a rotation/width
        // change that pushes a draft over or back under the line cap).
        updateScrollEnabledIfNeeded(maxLines: maxLines, scrollCaretIntoView: false)
    }

    func updatePlaceholderVisibility() {
        placeholderLabel.isHidden = !text.isEmpty
    }

    func preferredHeight(forWidth width: CGFloat, maxLines: Int) -> CGFloat {
        let lineHeight = (font ?? UIFont.preferredFont(forTextStyle: .body)).lineHeight
        let verticalInset = textContainerInset.top + textContainerInset.bottom
        let minHeight = max(44, ceil(lineHeight + verticalInset))
        let maxHeight = max(minHeight, ceil(lineHeight * CGFloat(maxLines) + verticalInset))
        let fitting = sizeThatFits(CGSize(width: width, height: .greatestFiniteMagnitude)).height
        return min(max(ceil(fitting), minHeight), maxHeight)
    }

    func updateScrollEnabledIfNeeded(maxLines: Int, scrollCaretIntoView: Bool = false) {
        let width = bounds.width
        guard width > 0 else {
            return
        }
        let lineHeight = (font ?? UIFont.preferredFont(forTextStyle: .body)).lineHeight
        let verticalInset = textContainerInset.top + textContainerInset.bottom
        let minHeight = max(44, ceil(lineHeight + verticalInset))
        let maxHeight = max(minHeight, ceil(lineHeight * CGFloat(maxLines) + verticalInset))
        let fitting = sizeThatFits(CGSize(width: width, height: .greatestFiniteMagnitude)).height
        let shouldScroll = fitting > maxHeight + 1
        if isScrollEnabled != shouldScroll {
            isScrollEnabled = shouldScroll
            if shouldScroll, scrollCaretIntoView {
                scrollRangeToVisible(selectedRange)
            }
        }
    }

    private func updatePasteConfiguration() {
        let configuration = UIPasteConfiguration(forAccepting: NSString.self)
        configuration.addTypeIdentifiers(forAccepting: NSURL.self)
        if allowsImagePaste {
            configuration.addTypeIdentifiers(forAccepting: UIImage.self)
            configuration.addAcceptableTypeIdentifiers(Self.imagePasteboardTypeIdentifiers)
        }
        pasteConfiguration = configuration
    }

    private func pasteboardHasImage() -> Bool {
        // Metadata queries only — never triggers the iOS 16+ paste-permission prompt.
        pasteboard.hasImages || pasteboard.contains(pasteboardTypes: Self.imagePasteboardTypeIdentifiers)
    }

    override func canPerformAction(_ action: Selector, withSender sender: Any?) -> Bool {
        if action == #selector(UIResponderStandardEditActions.paste(_:)),
           allowsImagePaste,
           pasteboardHasImage()
        {
            return true
        }
        return super.canPerformAction(action, withSender: sender)
    }
}

/// An image imported from the system pasteboard via either direct composer
/// paste or the composer's `PasteButton`. Formats the backend accepts are
/// uploaded as-is; anything else `UIImage` can decode (HEIC from Photos, TIFF
/// via Universal Clipboard, …) is transcoded to JPEG, mirroring the photo
/// picker's HEIC handling.
struct PastedChatImage: Transferable, Equatable {
    let data: Data
    let mimeType: String
    let filenameExtension: String

    private static let directFormats: [(type: UTType, mimeType: String, filenameExtension: String)] = [
        (.png, "image/png", "png"),
        (.jpeg, "image/jpeg", "jpg"),
        (.gif, "image/gif", "gif"),
        (.webP, "image/webp", "webp"),
    ]

    static var transferRepresentation: some TransferRepresentation {
        DataRepresentation(importedContentType: .png) {
            PastedChatImage(data: $0, mimeType: "image/png", filenameExtension: "png")
        }
        DataRepresentation(importedContentType: .jpeg) {
            PastedChatImage(data: $0, mimeType: "image/jpeg", filenameExtension: "jpg")
        }
        DataRepresentation(importedContentType: .gif) {
            PastedChatImage(data: $0, mimeType: "image/gif", filenameExtension: "gif")
        }
        DataRepresentation(importedContentType: .webP) {
            PastedChatImage(data: $0, mimeType: "image/webp", filenameExtension: "webp")
        }
        DataRepresentation(importedContentType: .image) {
            try PastedChatImage.transcodedToJPEG(data: $0)
        }
    }

    static func transcodedToJPEG(data: Data) throws -> PastedChatImage {
        guard let image = UIImage(data: data) else {
            throw ChatAPIError.validation("Pasted image format is not supported.")
        }
        return try transcodedToJPEG(image: image)
    }

    static func transcodedToJPEG(image: UIImage) throws -> PastedChatImage {
        guard let jpegData = image.jpegData(compressionQuality: 0.9) else {
            throw ChatAPIError.validation("Pasted image format is not supported.")
        }
        return PastedChatImage(data: jpegData, mimeType: "image/jpeg", filenameExtension: "jpg")
    }

    static func canLoad(from provider: NSItemProvider) -> Bool {
        provider.hasItemConformingToTypeIdentifier(UTType.image.identifier)
            || provider.canLoadObject(ofClass: UIImage.self)
    }

    /// Loads an image from a pasteboard or drop `NSItemProvider`, preserving
    /// backend-supported formats in the provider's own registered preference
    /// order (so an animated GIF keeps its GIF bytes rather than degrading to a
    /// static PNG fallback) and transcoding other decodable images to JPEG.
    static func load(from provider: NSItemProvider) async throws -> PastedChatImage {
        if let direct = preferredDirectFormat(for: provider) {
            let data = try await loadData(from: provider, typeIdentifier: direct.typeIdentifier)
            return PastedChatImage(
                data: data,
                mimeType: direct.mimeType,
                filenameExtension: direct.filenameExtension
            )
        }
        if provider.hasItemConformingToTypeIdentifier(UTType.image.identifier) {
            do {
                let data = try await loadData(from: provider, typeIdentifier: UTType.image.identifier)
                return try transcodedToJPEG(data: data)
            } catch {
                if provider.canLoadObject(ofClass: UIImage.self) {
                    let image = try await loadUIImage(from: provider)
                    return try transcodedToJPEG(image: image)
                }
                throw error
            }
        }
        if provider.canLoadObject(ofClass: UIImage.self) {
            let image = try await loadUIImage(from: provider)
            return try transcodedToJPEG(image: image)
        }
        throw ChatAPIError.validation("Pasted image format is not supported.")
    }

    private static func preferredDirectFormat(
        for provider: NSItemProvider
    ) -> (typeIdentifier: String, mimeType: String, filenameExtension: String)? {
        for identifier in provider.registeredTypeIdentifiers {
            guard let utType = UTType(identifier) else {
                continue
            }
            if let match = directFormats.first(where: { utType.conforms(to: $0.type) }) {
                return (identifier, match.mimeType, match.filenameExtension)
            }
        }
        for format in directFormats where provider.hasItemConformingToTypeIdentifier(format.type.identifier) {
            return (format.type.identifier, format.mimeType, format.filenameExtension)
        }
        return nil
    }

    private static func loadData(from provider: NSItemProvider, typeIdentifier: String) async throws -> Data {
        try await withCheckedThrowingContinuation { continuation in
            _ = provider.loadDataRepresentation(forTypeIdentifier: typeIdentifier) { data, error in
                if let error {
                    continuation.resume(throwing: error)
                } else if let data {
                    continuation.resume(returning: data)
                } else {
                    continuation.resume(
                        throwing: ChatAPIError.validation("Pasted image data could not be read.")
                    )
                }
            }
        }
    }

    private static func loadUIImage(from provider: NSItemProvider) async throws -> UIImage {
        try await withCheckedThrowingContinuation { continuation in
            _ = provider.loadObject(ofClass: UIImage.self) { object, error in
                if let error {
                    continuation.resume(throwing: error)
                } else if let image = object as? UIImage {
                    continuation.resume(returning: image)
                } else {
                    continuation.resume(
                        throwing: ChatAPIError.validation("Pasted image format is not supported.")
                    )
                }
            }
        }
    }
}

private struct DraftAttachmentStrip: View {
    var viewModel: ChatViewModel

    var body: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 8) {
                ForEach(viewModel.draftAttachments) { attachment in
                    VStack(alignment: .leading, spacing: 2) {
                        HStack(spacing: 6) {
                            Image(systemName: icon(for: attachment))
                            Text(attachment.name)
                                .lineLimit(1)
                            if attachment.uploadState == .uploading {
                                ProgressView()
                            }
                            if attachment.uploadState == .failed {
                                Image(systemName: "exclamationmark.triangle.fill")
                                    .foregroundStyle(.red)
                                Button {
                                    Task { await viewModel.retryDraftAttachment(attachment) }
                                } label: {
                                    Image(systemName: "arrow.clockwise.circle.fill")
                                }
                                .accessibilityLabel("Retry uploading \(attachment.name)")
                                .accessibilityIdentifier("draft-attachment-retry-\(attachment.id)")
                            }
                            Button {
                                Task { await viewModel.removeDraftAttachment(attachment) }
                            } label: {
                                Image(systemName: "xmark.circle.fill")
                            }
                            .disabled(attachment.uploadState == .uploading)
                            .accessibilityLabel("Remove \(attachment.name)")
                        }
                        if let error = attachment.errorMessage {
                            Text(error)
                                .foregroundStyle(.red)
                                .lineLimit(2)
                                .accessibilityIdentifier("draft-attachment-error-\(attachment.id)")
                        }
                    }
                    .font(.caption)
                    .padding(.horizontal, 8)
                    .padding(.vertical, 6)
                    .background(.thinMaterial, in: RoundedRectangle(cornerRadius: 8))
                    .accessibilityIdentifier("draft-attachment-\(attachment.id)")
                }
            }
        }
    }

    private func icon(for attachment: ChatAttachment) -> String {
        switch attachment.type {
        case .image:
            "photo"
        case .document:
            "doc.text"
        case .file:
            "paperclip"
        }
    }
}

/// Presentation-driven connection affordance. Each non-`.live` sync state renders
/// a distinct symbol/label/identifier and its own tap action, instead of
/// collapsing degraded/offline/authRequired into one false "no connection" icon.
/// `.live` and `.suspended` (background) render nothing.
struct LiveUpdatesIndicator: View {
    var viewModel: ChatViewModel

    private struct Style {
        let systemImage: String
        let tint: Color
        let label: String
        let identifier: String
        let action: (ChatViewModel) -> Void
    }

    private var style: Style? {
        switch viewModel.syncPresentation {
        case .live, .suspended:
            return nil
        case .syncing:
            return Style(
                systemImage: "arrow.triangle.2.circlepath",
                tint: .secondary,
                label: "Syncing live updates.",
                identifier: "chat-live-updates-syncing",
                action: { model in Task { await model.requestManualReconnect() } }
            )
        case .degraded:
            return Style(
                systemImage: "wifi.exclamationmark",
                tint: .orange,
                label: "Live updates degraded. Tap to reconnect.",
                identifier: "chat-live-updates-degraded",
                action: { model in Task { await model.requestManualReconnect() } }
            )
        case .offline:
            return Style(
                systemImage: "wifi.slash",
                tint: .orange,
                label: "No connection. Tap to reconnect.",
                identifier: "chat-live-updates-offline",
                action: { model in Task { await model.requestManualReconnect() } }
            )
        case .authRequired:
            return Style(
                systemImage: "person.crop.circle.badge.exclamationmark",
                tint: .red,
                label: "Sign-in required. Tap to sign in.",
                identifier: "chat-live-updates-auth-required",
                action: { model in model.requestReauthentication() }
            )
        }
    }

    var body: some View {
        if let style {
            Button {
                style.action(viewModel)
            } label: {
                if viewModel.syncPresentation == .syncing {
                    ProgressView()
                        .controlSize(.small)
                } else {
                    Image(systemName: style.systemImage)
                        .foregroundStyle(style.tint)
                }
            }
            .accessibilityLabel(style.label)
            .accessibilityIdentifier(style.identifier)
        }
    }
}

struct ProfilePickerView: View {
    var viewModel: ChatViewModel

    var body: some View {
        Menu {
            ForEach(viewModel.profiles) { profile in
                Button {
                    viewModel.changeProfile(to: profile.id)
                } label: {
                    VStack(alignment: .leading) {
                        Text(profile.id)
                        Text(profile.description)
                    }
                }
                .disabled(viewModel.isStreaming)
            }
        } label: {
            Label(viewModel.selectedProfileID, systemImage: "person.badge.gearshape")
                .labelStyle(.titleAndIcon)
        }
        .accessibilityIdentifier("profile-picker")
    }
}

/// Picks how much model capability the conversation runs at, beside the
/// profile picker that says which agent handles it.
///
/// Renders nothing where the active profile offers no choice — one pinned to a
/// single model, or a profile list that has not loaded — rather than a dead
/// control the user can open and find nothing to decide in. It is disabled while
/// a turn runs, where the next submission steers that turn at its already-frozen
/// tier instead of starting one this choice could apply to.
///
/// The label is icon-only while the profile's own default is in force, and names
/// the tier once the user has chosen one: a selection is the state that has to be
/// visible, and a phone toolbar should not spend permanent width restating a
/// default.
struct IntelligencePickerView: View {
    var viewModel: ChatViewModel

    private var choice: String? {
        viewModel.modelTierChoice
    }

    private var selectedLabel: String? {
        guard let choice else {
            return nil
        }
        return viewModel.selectableModelTiers.first { $0.id == choice }?.label ?? choice
    }

    var body: some View {
        if viewModel.offersModelTierChoice {
            Menu {
                Picker("Intelligence", selection: tierSelection) {
                    ForEach(viewModel.availableModelTiers) { tier in
                        tierRow(tier).tag(tier.id)
                    }
                }
                .pickerStyle(.inline)
                if !viewModel.availableModelPresets.isEmpty {
                    // A submenu, so the everyday choice stays a short list.
                    Menu {
                        Picker("Specific model", selection: tierSelection) {
                            ForEach(viewModel.availableModelPresets) { preset in
                                tierRow(preset).tag(preset.id)
                            }
                        }
                        .pickerStyle(.inline)
                    } label: {
                        Label("Specific model", systemImage: "cpu")
                    }
                    .accessibilityIdentifier("intelligence-specific-model")
                }
            } label: {
                label
            }
            .disabled(!viewModel.canSelectModelTier)
            .accessibilityIdentifier("intelligence-picker")
            .accessibilityLabel(accessibilityLabel)
        }
    }

    @ViewBuilder
    private func tierRow(_ tier: ChatModelTier) -> some View {
        VStack(alignment: .leading) {
            Text(tier.id == viewModel.defaultModelTierID ? "\(tier.label) (Default)" : tier.label)
            if let description = tier.tierDescription {
                Text(description)
            }
        }
    }

    @ViewBuilder
    private var label: some View {
        if let selectedLabel {
            Label(selectedLabel, systemImage: "gauge.with.dots.needle.67percent")
                .labelStyle(.titleAndIcon)
        } else {
            Image(systemName: "gauge.with.dots.needle.67percent")
        }
    }

    private var accessibilityLabel: String {
        guard let selectedLabel else {
            return "Intelligence"
        }
        return "Intelligence: \(selectedLabel), for this chat"
    }

    /// The menu shows the tier actually in force, which is the profile's default
    /// until the user chooses otherwise. Selecting the default is selecting
    /// nothing, which `selectModelTier` turns back into no choice at all.
    private var tierSelection: Binding<String> {
        Binding(
            get: { choice ?? viewModel.defaultModelTierID ?? "" },
            set: { viewModel.selectModelTier($0) }
        )
    }
}

private struct ExpandedConfirmationID: Identifiable, Equatable {
    let id: String
}

private struct PendingConfirmationsBanner: View {
    private static let singleCardBodyMaxHeight: CGFloat = 200
    private static let multiCardBannerMaxHeight: CGFloat = 300

    var viewModel: ChatViewModel
    let onExpand: (ChatPendingConfirmation) -> Void

    @State private var multiCardContentHeight: CGFloat = 0

    var body: some View {
        if !viewModel.pendingConfirmations.isEmpty {
            VStack(spacing: 0) {
                if viewModel.pendingConfirmations.count == 1,
                   let confirmation = viewModel.pendingConfirmations.first
                {
                    ConfirmationCard(
                        confirmation: confirmation,
                        viewModel: viewModel,
                        bodyMaxHeight: Self.singleCardBodyMaxHeight,
                        onExpand: { onExpand(confirmation) }
                    )
                } else {
                    ScrollView {
                        VStack(spacing: 8) {
                            ForEach(viewModel.pendingConfirmations) { confirmation in
                                ConfirmationCard(
                                    confirmation: confirmation,
                                    viewModel: viewModel,
                                    bodyMaxHeight: nil,
                                    onExpand: { onExpand(confirmation) }
                                )
                            }
                        }
                        .onGeometryChange(for: CGFloat.self) { proxy in
                            proxy.size.height
                        } action: { newHeight in
                            multiCardContentHeight = newHeight
                        }
                    }
                    .scrollIndicators(
                        multiCardContentHeight > Self.multiCardBannerMaxHeight ? .visible : .automatic
                    )
                    .frame(
                        maxHeight: multiCardContentHeight > 0
                            ? min(multiCardContentHeight, Self.multiCardBannerMaxHeight)
                            : Self.multiCardBannerMaxHeight
                    )
                    .accessibilityIdentifier("pending-confirmations-scroll")
                }
            }
            .padding(10)
            .background(Color.yellow.opacity(0.16))
            .accessibilityElement(children: .contain)
            .accessibilityIdentifier("pending-confirmations-banner")
        }
    }
}

/// One line per background delegation the open conversation is waiting on, so a
/// long-running handoff shows progress until its result arrives as a message.
private struct PendingDelegationsChip: View {
    var viewModel: ChatViewModel
    var onSelect: ((ChatPendingDelegation) -> Void)? = nil

    var body: some View {
        if !viewModel.pendingDelegations.isEmpty {
            TimelineView(.periodic(from: .now, by: 30)) { context in
                VStack(alignment: .leading, spacing: 4) {
                    ForEach(viewModel.pendingDelegations) { delegation in
                        let canPeek = onSelect != nil && delegation.subconversationID != nil
                        if canPeek {
                            Button {
                                onSelect?(delegation)
                            } label: {
                                delegationRow(delegation, now: context.date, showChevron: true)
                                    .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                            .accessibilityElement(children: .combine)
                            .accessibilityHint("Double-tap to peek into this subconversation. \(delegation.requestPreview)")
                            .accessibilityIdentifier("pending-delegation")
                        } else {
                            delegationRow(delegation, now: context.date, showChevron: false)
                                .accessibilityElement(children: .combine)
                                .accessibilityHint(delegation.requestPreview)
                                .accessibilityIdentifier("pending-delegation")
                        }
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 6)
            .background(Color.secondary.opacity(0.08))
            .accessibilityIdentifier("pending-delegations")
        }
    }

    private func delegationRow(
        _ delegation: ChatPendingDelegation,
        now: Date,
        showChevron: Bool
    ) -> some View {
        HStack(spacing: 6) {
            ProgressView()
                .controlSize(.mini)
            Text(
                "\(Text(delegation.profileDisplayName).fontWeight(.medium)) · \(delegation.statusLabel) · \(delegation.startedAgo(now: now))"
            )
            .font(.caption)
            .foregroundStyle(.secondary)
            .lineLimit(1)
            if showChevron {
                Spacer(minLength: 4)
                Image(systemName: "chevron.right")
                    .font(.caption2.weight(.semibold))
                    .foregroundStyle(.tertiary)
            }
        }
    }
}

/// A small non-modal banner above the composer for the thread-scoped inline
/// surfaces the classifier routes here (§4.5): a 403 access-changed, a 404-gone
/// conversation, a user-initiated read that failed, or a rate-limited action.
/// Distinct from the modal error alert — it never blocks the UI and is dismissible.
private struct ThreadInlineBanner: View {
    var viewModel: ChatViewModel

    var body: some View {
        if let message = viewModel.threadInlineMessage {
            HStack(alignment: .top, spacing: 8) {
                Image(systemName: "exclamationmark.circle")
                    .foregroundStyle(.orange)
                Text(message)
                    .font(.caption)
                    .frame(maxWidth: .infinity, alignment: .leading)
                Button {
                    viewModel.threadInlineMessage = nil
                } label: {
                    Image(systemName: "xmark")
                        .font(.caption)
                }
                .accessibilityLabel("Dismiss")
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 8)
            .background(Color.orange.opacity(0.12))
            .accessibilityIdentifier("chat-thread-inline-banner")
        }
    }
}

private struct ConfirmationCard: View {
    let confirmation: ChatPendingConfirmation
    var viewModel: ChatViewModel
    /// Non-nil when this card is the sole confirmation in the banner, so its
    /// header and action buttons stay pinned while its prompt and arguments
    /// scroll inside a bounded container. Nil when an outer banner ScrollView
    /// handles scrolling across multiple cards.
    let bodyMaxHeight: CGFloat?
    let onExpand: () -> Void

    @State private var bodyContentHeight: CGFloat = 0
    @State private var submittingDecision: Bool?

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 8) {
                Label(confirmation.toolName, systemImage: "hand.raised")
                    .font(.headline)
                    .lineLimit(1)
                Spacer(minLength: 4)
                if let remaining = confirmation.timeRemainingSeconds {
                    Text(ConfirmationPresentationPolicy.formatTimeRemaining(remaining))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .monospacedDigit()
                }
                Button(action: onExpand) {
                    Image(systemName: "arrow.up.left.and.arrow.down.right")
                        .font(.subheadline.weight(.medium))
                }
                .buttonStyle(.borderless)
                .accessibilityLabel("Expand confirmation to full screen")
                .accessibilityIdentifier("approval-expand-\(confirmation.requestID)")
            }

            if let bodyMaxHeight {
                ScrollView {
                    cardDetails
                        .onGeometryChange(for: CGFloat.self) { proxy in
                            proxy.size.height
                        } action: { newHeight in
                            bodyContentHeight = newHeight
                        }
                }
                .scrollIndicators(bodyContentHeight > bodyMaxHeight ? .visible : .automatic)
                .frame(
                    maxHeight: bodyContentHeight > 0
                        ? min(bodyContentHeight, bodyMaxHeight)
                        : bodyMaxHeight
                )
                .accessibilityIdentifier("pending-confirmations-scroll")
            } else {
                cardDetails
            }

            if let error = confirmation.errorMessage {
                Text(error)
                    .font(.caption)
                    .foregroundStyle(.red)
            }

            HStack {
                Button(role: .destructive) {
                    submit(approved: false)
                } label: {
                    Label("Reject", systemImage: "xmark")
                }
                .buttonStyle(.bordered)
                .disabled(submittingDecision != nil)
                .accessibilityIdentifier("approval-reject-\(confirmation.requestID)")

                Button {
                    submit(approved: true)
                } label: {
                    Label("Approve", systemImage: "checkmark")
                }
                .buttonStyle(.borderedProminent)
                .disabled(submittingDecision != nil)
                .accessibilityIdentifier("approval-approve-\(confirmation.requestID)")
            }
        }
        .padding(10)
        .background(Color(.systemBackground), in: RoundedRectangle(cornerRadius: 8))
    }

    @ViewBuilder
    private var cardDetails: some View {
        let boundedPrompt = ConfirmationPresentationPolicy.displayText(confirmation.confirmationPrompt)
        VStack(alignment: .leading, spacing: 8) {
            Text(boundedPrompt.text)
                .font(.subheadline)
                .frame(maxWidth: .infinity, alignment: .leading)
                .textSelection(.enabled)
            if boundedPrompt.wasTruncated {
                Text("Open full screen to inspect or copy the full prompt.")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
            }
            if !confirmation.args.isEmpty {
                ConfirmationArgumentsView(args: confirmation.args, showCopyButton: false)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func submit(approved: Bool) {
        guard submittingDecision == nil else {
            return
        }
        submittingDecision = approved
        Task {
            await viewModel.confirm(confirmation, approved: approved)
            submittingDecision = nil
        }
    }
}

private struct ConfirmationFullScreenView: View {
    let confirmation: ChatPendingConfirmation
    let totalPendingCount: Int
    var viewModel: ChatViewModel
    let onMinimize: () -> Void

    @State private var submittingDecision: Bool?

    var body: some View {
        let boundedPrompt = ConfirmationPresentationPolicy.displayText(confirmation.confirmationPrompt)
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    HStack(spacing: 10) {
                        Image(systemName: "hand.raised.fill")
                            .font(.title2)
                            .foregroundStyle(.orange)
                        VStack(alignment: .leading, spacing: 2) {
                            Text(confirmation.toolName)
                                .font(.headline)
                            if let remaining = confirmation.timeRemainingSeconds, remaining > 0 {
                                Text("Expires in \(ConfirmationPresentationPolicy.formatTimeRemaining(remaining))")
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                                    .monospacedDigit()
                            }
                        }
                        Spacer(minLength: 4)
                        if totalPendingCount > 1 {
                            Text("\(totalPendingCount) pending")
                                .font(.caption.weight(.medium))
                                .foregroundStyle(.secondary)
                                .padding(.horizontal, 8)
                                .padding(.vertical, 4)
                                .background(Color(.secondarySystemBackground), in: Capsule())
                        }
                    }

                    Text(boundedPrompt.text)
                        .font(.body)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .textSelection(.enabled)
                        .accessibilityIdentifier("confirmation-fullscreen-prompt")

                    if boundedPrompt.wasTruncated {
                        HStack {
                            Text("Showing the first \(ConfirmationPresentationPolicy.displayCharacterLimit) characters.")
                                .font(.caption2)
                                .foregroundStyle(.secondary)
                            Spacer()
                            Button {
                                UIPasteboard.general.string = confirmation.confirmationPrompt
                            } label: {
                                Label("Copy Prompt", systemImage: "doc.on.doc")
                                    .font(.caption)
                            }
                            .buttonStyle(.borderless)
                        }
                    }

                    if !confirmation.args.isEmpty {
                        ConfirmationArgumentsView(args: confirmation.args)
                            .accessibilityElement(children: .contain)
                            .accessibilityIdentifier("confirmation-fullscreen-args")
                    }

                    if let error = confirmation.errorMessage {
                        Label(error, systemImage: "exclamationmark.triangle.fill")
                            .font(.subheadline)
                            .foregroundStyle(.red)
                            .accessibilityIdentifier("confirmation-fullscreen-error")
                    }
                }
                .padding()
            }
            .accessibilityIdentifier("confirmation-fullscreen-scroll")
            .safeAreaInset(edge: .bottom) {
                HStack(spacing: 12) {
                    Button(role: .destructive) {
                        submit(approved: false)
                    } label: {
                        Label("Reject", systemImage: "xmark")
                            .frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.bordered)
                    .accessibilityIdentifier("confirmation-fullscreen-reject")

                    Button {
                        submit(approved: true)
                    } label: {
                        Label("Approve", systemImage: "checkmark")
                            .frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.borderedProminent)
                    .accessibilityIdentifier("confirmation-fullscreen-approve")
                }
                .disabled(submittingDecision != nil)
                .padding()
                .background(.bar)
            }
            .navigationTitle("Approval Needed")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Minimize", action: onMinimize)
                        .accessibilityIdentifier("confirmation-fullscreen-minimize")
                }
            }
        }
    }

    private func submit(approved: Bool) {
        guard submittingDecision == nil else {
            return
        }
        submittingDecision = approved
        Task {
            await viewModel.confirm(confirmation, approved: approved)
            submittingDecision = nil
        }
    }
}

/// Bounds the layout cost of a single rendered message.
///
/// A message can be arbitrarily large (a long assistant answer, or an expanded
/// tool result that dumped a whole document), and a large message is not just
/// many top-level blocks — it can be one block with thousands of children (a
/// huge list/table) or one enormous `Text` (a giant code block or unbroken
/// string). Rendering any of these unbounded builds a view tree the enclosing
/// ScrollView must size in one main-thread pass; under the stack layout's
/// multi-proposal sizing that overruns the scene-update watchdog (0x8BADF00D)
/// and the app is killed. See docs/design/ios-chat-layout-watchdog-crash.md.
///
/// `leafBudget` caps the total leaf views (paragraphs, list items, table rows,
/// …) realized; content beyond it is paged in behind "Show more". `textCharCap`
/// clamps any single `Text` so one giant string can't dominate a layout pass on
/// its own (truncation is marked inline with an ellipsis, never silent).
enum MarkdownRenderBudget {
    static let leafBudget = 150
    static let textCharCap = 2000
    static let maxTableColumns = 16
    /// Deeply nested lists/quotes are cheap by leaf *count* but layout cost grows
    /// super-linearly with nesting *depth* (each level re-proposes sizes), so cap
    /// the depth independently and collapse anything deeper to an ellipsis.
    static let maxNestingDepth = 6
    /// Raw markdown parsed per page. Bounds parse cost (and, transitively, any
    /// shape we haven't reasoned about) before structural bounding even runs.
    static let charsPerPage = 16384
    /// Upper bound on "Show more" pages. Each page grows the parsed prefix and the
    /// leaf/text budget, so without a ceiling repeated taps could rebuild the very
    /// thousands-node tree this budget exists to prevent — re-arming the watchdog.
    /// At the cap the affordance is hidden and the tail stays truncated (ellipsis).
    /// The worst realized size is therefore `maxPages * leafBudget` leaves /
    /// `maxPages * charsPerPage` parsed characters.
    static let maxPages = 6

    enum RenderPlan {
        // `canPageMore`: more content is revealable by tapping "Show more" (the
        // source prefix / leaf budget / per-Text cap all grow with pages).
        // `truncatedPermanently`: content was dropped that paging can NEVER reveal
        // (table columns past `maxTableColumns`, nesting past `maxNestingDepth`),
        // so it gets a static truncation indicator instead of a no-op button.
        case markdown(blocks: [NativeMarkdownBlock], canPageMore: Bool, truncatedPermanently: Bool)
        case plain(text: String, canPageMore: Bool)
    }

    /// A bounded prefix of `markdown` for `pages` worth of budget, plus whether the
    /// source was truncated. O(prefix), never O(markdown.count): `body` is
    /// re-evaluated many times per message (scroll, animation, stack layout), so an
    /// O(n) scan over a multi-hundred-KB message here is itself a main-thread hang.
    /// `prefix` stops after charLimit+1 Characters.
    static func boundedSource(_ markdown: String, pages: Int) -> (text: String, truncated: Bool) {
        let charLimit = charsPerPage * max(1, min(pages, maxPages))
        let head = markdown.prefix(charLimit + 1)
        let truncated = head.count > charLimit
        return (truncated ? String(head.prefix(charLimit)) : markdown, truncated)
    }

    /// The single choke point that bounds every layout cost — parse size (char
    /// prefix), structure (leaf budget + table cells), nesting depth, and
    /// single-`Text` length. The plain-vs-markdown decision is made on the FIRST
    /// page's prefix (not the full message and not the current page), so the
    /// syntax scan stays bounded AND the render mode can't flip across pages (which
    /// would otherwise make "Show more" *shrink* already-visible text). Shared by
    /// `NativeMarkdownView` and the layout-budget tests.
    static func renderPlan(for markdown: String, pages: Int) -> RenderPlan {
        let clampedPages = max(1, min(pages, maxPages))
        // Mode is decided once, on the first page, so paging only ever reveals
        // more — it never re-classifies the message.
        let modeIsMarkdown = containsMarkdownSyntax(boundedSource(markdown, pages: 1).text)
        let source = boundedSource(markdown, pages: clampedPages)
        guard modeIsMarkdown else {
            return .plain(text: source.text, canPageMore: source.truncated)
        }
        let parsed = NativeMarkdownRenderer.blocks(from: source.text)
        // Grow the per-Text cap with pages too, so "Show more" reveals the rest of
        // a single oversized block (a long paragraph or code dump), not just more
        // structure.
        let bounded = boundedMarkdownBlocks(
            parsed,
            leafBudget: leafBudget * clampedPages,
            textCharCap: textCharCap * clampedPages,
            depth: 0
        )
        return .markdown(
            blocks: bounded.blocks,
            canPageMore: bounded.outcome.canPageMore || source.truncated,
            truncatedPermanently: bounded.outcome.truncatedPermanently
        )
    }
}

private func cappedMarkdownText(_ text: String, cap: Int) -> (text: String, truncated: Bool) {
    guard text.count > cap else {
        return (text, false)
    }
    return (String(text.prefix(cap)) + "…", true)
}

/// Approximate number of leaf views a block realizes, used to spend the budget.
private func markdownLeafCount(_ block: NativeMarkdownBlock) -> Int {
    switch block {
    case .paragraph, .fallback, .heading, .thematicBreak, .codeBlock:
        return 1
    case .unorderedList(let items), .orderedList(_, let items):
        return items.reduce(0) { $0 + 1 + $1.blocks.reduce(0) { $0 + markdownLeafCount($1) } }
    case .blockQuote(let blocks):
        return max(1, blocks.reduce(0) { $0 + markdownLeafCount($1) })
    case .table(let header, let rows):
        return (rows.count + 1) * max(1, header.count)
    }
}

/// Why content was dropped during bounding. `canPageMore` means tapping "Show
/// more" (which grows the source/leaf/text budgets) would reveal more.
/// `truncatedPermanently` means it never would — table columns past
/// `maxTableColumns` or nesting past `maxNestingDepth` are clamped regardless of
/// pages — so the view shows a static truncation indicator, not a no-op button.
struct MarkdownBudgetOutcome {
    var canPageMore = false
    var truncatedPermanently = false

    mutating func merge(_ other: MarkdownBudgetOutcome) {
        canPageMore = canPageMore || other.canPageMore
        truncatedPermanently = truncatedPermanently || other.truncatedPermanently
    }
}

/// Truncate a block tree to `leafBudget` leaves, capping single-`Text` content to
/// `textCharCap`. Returns the bounded blocks and an outcome distinguishing
/// pageable truncation (leaf/text budget) from permanent truncation (depth).
func boundedMarkdownBlocks(
    _ blocks: [NativeMarkdownBlock],
    leafBudget: Int,
    textCharCap: Int,
    depth: Int
) -> (blocks: [NativeMarkdownBlock], outcome: MarkdownBudgetOutcome) {
    if depth > MarkdownRenderBudget.maxNestingDepth {
        // Nesting depth is fixed; paging never reveals the collapsed subtree.
        var outcome = MarkdownBudgetOutcome()
        outcome.truncatedPermanently = !blocks.isEmpty
        return (blocks.isEmpty ? [] : [.paragraph("…")], outcome)
    }
    var remaining = leafBudget
    var result: [NativeMarkdownBlock] = []
    var outcome = MarkdownBudgetOutcome()
    for block in blocks {
        if remaining <= 0 {
            outcome.canPageMore = true
            break
        }
        let bounded = boundOneMarkdownBlock(block, leafBudget: remaining, textCharCap: textCharCap, depth: depth)
        result.append(bounded.block)
        remaining -= bounded.cost
        outcome.merge(bounded.outcome)
    }
    if result.count < blocks.count {
        outcome.canPageMore = true
    }
    return (result, outcome)
}

private func boundOneMarkdownBlock(
    _ block: NativeMarkdownBlock,
    leafBudget: Int,
    textCharCap: Int,
    depth: Int
) -> (block: NativeMarkdownBlock, cost: Int, outcome: MarkdownBudgetOutcome) {
    func pageable(_ truncated: Bool) -> MarkdownBudgetOutcome {
        var outcome = MarkdownBudgetOutcome()
        outcome.canPageMore = truncated
        return outcome
    }
    // A single-`Text` block clamped by the char cap is *pageable* (paging grows
    // `textCharCap`, see renderPlan), so the rest of an oversized paragraph/code
    // block stays reachable rather than stranded behind a bare ellipsis.
    switch block {
    case .paragraph(let text):
        let capped = cappedMarkdownText(text, cap: textCharCap)
        return (.paragraph(capped.text), 1, pageable(capped.truncated))
    case .fallback(let text):
        let capped = cappedMarkdownText(text, cap: textCharCap)
        return (.fallback(capped.text), 1, pageable(capped.truncated))
    case .heading(let level, let text):
        let capped = cappedMarkdownText(text, cap: textCharCap)
        return (.heading(level: level, text: capped.text), 1, pageable(capped.truncated))
    case .thematicBreak:
        return (.thematicBreak, 1, MarkdownBudgetOutcome())
    case .codeBlock(let language, let code):
        let capped = cappedMarkdownText(code, cap: textCharCap)
        return (.codeBlock(language: language, code: capped.text), 1, pageable(capped.truncated))
    case .unorderedList(let items):
        let bounded = boundedMarkdownItems(items, leafBudget: leafBudget, textCharCap: textCharCap, depth: depth)
        return (.unorderedList(bounded.items), bounded.cost, bounded.outcome)
    case .orderedList(let startIndex, let items):
        let bounded = boundedMarkdownItems(items, leafBudget: leafBudget, textCharCap: textCharCap, depth: depth)
        return (.orderedList(startIndex: startIndex, items: bounded.items), bounded.cost, bounded.outcome)
    case .blockQuote(let blocks):
        let bounded = boundedMarkdownBlocks(blocks, leafBudget: leafBudget, textCharCap: textCharCap, depth: depth + 1)
        let cost = max(1, bounded.blocks.reduce(0) { $0 + markdownLeafCount($1) })
        return (.blockQuote(bounded.blocks), cost, bounded.outcome)
    case .table(let header, let rows):
        // Bound BOTH dimensions: a wide table builds rows×cols cells in a Grid
        // under a horizontal ScrollView, which is super-linear to lay out.
        let columnCount = max(1, header.count)
        let keptColumns = min(columnCount, MarkdownRenderBudget.maxTableColumns)
        let maxRows = max(0, leafBudget / keptColumns - 1)
        var outcome = MarkdownBudgetOutcome()
        let keptRows = rows.prefix(maxRows).map { row in
            row.prefix(keptColumns).map { cell -> String in
                let capped = cappedMarkdownText(cell, cap: textCharCap)
                outcome.canPageMore = outcome.canPageMore || capped.truncated
                return capped.text
            }
        }
        let cappedHeader = header.prefix(keptColumns).map { cell -> String in
            let capped = cappedMarkdownText(cell, cap: textCharCap)
            outcome.canPageMore = outcome.canPageMore || capped.truncated
            return capped.text
        }
        // Rows grow with the leaf budget (pageable); columns are capped at
        // `maxTableColumns` regardless of pages (permanent), so a >16-column table
        // gets a truncation indicator rather than a no-op "Show more".
        if keptRows.count < rows.count {
            outcome.canPageMore = true
        }
        if keptColumns < columnCount {
            outcome.truncatedPermanently = true
        }
        return (.table(header: cappedHeader, rows: keptRows), (keptRows.count + 1) * keptColumns, outcome)
    }
}

private func boundedMarkdownItems(
    _ items: [NativeMarkdownListItem],
    leafBudget: Int,
    textCharCap: Int,
    depth: Int
) -> (items: [NativeMarkdownListItem], cost: Int, outcome: MarkdownBudgetOutcome) {
    var remaining = leafBudget
    var result: [NativeMarkdownListItem] = []
    var outcome = MarkdownBudgetOutcome()
    for item in items {
        if remaining <= 1 {
            outcome.canPageMore = true
            break
        }
        remaining -= 1
        let bounded = boundedMarkdownBlocks(item.blocks, leafBudget: remaining, textCharCap: textCharCap, depth: depth + 1)
        remaining -= bounded.blocks.reduce(0) { $0 + markdownLeafCount($1) }
        result.append(NativeMarkdownListItem(checkbox: item.checkbox, blocks: bounded.blocks))
        outcome.merge(bounded.outcome)
    }
    if result.count < items.count {
        outcome.canPageMore = true
    }
    let cost = max(1, result.reduce(0) { $0 + 1 + $1.blocks.reduce(0) { $0 + markdownLeafCount($1) } })
    return (result, cost, outcome)
}

struct NativeMarkdownView: View {
    let markdown: String

    @State private var pages = 1

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            switch MarkdownRenderBudget.renderPlan(for: markdown, pages: pages) {
            case let .markdown(blocks, canPageMore, truncatedPermanently):
                ForEach(Array(blocks.enumerated()), id: \.offset) { _, block in
                    MarkdownBlockView(block: block)
                }
                truncationAffordance(canPageMore: canPageMore, truncatedPermanently: truncatedPermanently)
            case let .plain(text, canPageMore):
                Text(text)
                    .frame(maxWidth: .infinity, alignment: .leading)
                truncationAffordance(canPageMore: canPageMore, truncatedPermanently: false)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    /// Trailing affordance for truncated content:
    /// - "Show more" only when paging would actually reveal more and we are below
    ///   the page ceiling (so repeated taps can't grow the realized tree without
    ///   bound — see maxPages).
    /// - Otherwise, a static indicator when content was dropped that paging cannot
    ///   reveal (columns/nesting) or that remains at the ceiling, so the tail is
    ///   never silently dropped behind a no-op control.
    @ViewBuilder
    private func truncationAffordance(canPageMore: Bool, truncatedPermanently: Bool) -> some View {
        let atCeiling = pages >= MarkdownRenderBudget.maxPages
        if canPageMore, !atCeiling {
            Button {
                pages += 1
            } label: {
                Label("Show more", systemImage: "chevron.down")
                    .font(.caption)
            }
            .buttonStyle(.borderless)
            .accessibilityIdentifier("markdown-show-more")
        } else if truncatedPermanently || (canPageMore && atCeiling) {
            Label("Message truncated", systemImage: "ellipsis.circle")
                .font(.caption)
                .foregroundStyle(.secondary)
                .accessibilityIdentifier("markdown-truncated")
        }
    }
}

private struct MarkdownBlockView: View {
    let block: NativeMarkdownBlock

    var body: some View {
        switch block {
        case let .paragraph(markdown), let .fallback(markdown):
            inlineText(markdown)
                .frame(maxWidth: .infinity, alignment: .leading)
        case let .heading(level, text):
            Text(text)
                .font(headingFont(for: level))
                .frame(maxWidth: .infinity, alignment: .leading)
        case let .unorderedList(items):
            VStack(alignment: .leading, spacing: 6) {
                ForEach(Array(items.enumerated()), id: \.offset) { _, item in
                    MarkdownListItemView(marker: marker(for: item), item: item)
                }
            }
        case let .orderedList(startIndex, items):
            VStack(alignment: .leading, spacing: 6) {
                ForEach(Array(items.enumerated()), id: \.offset) { offset, item in
                    MarkdownListItemView(marker: "\(Int(startIndex) + offset).", item: item)
                }
            }
        case let .blockQuote(blocks):
            HStack(alignment: .top, spacing: 8) {
                Rectangle()
                    .fill(Color.secondary.opacity(0.35))
                    .frame(width: 3)
                VStack(alignment: .leading, spacing: 6) {
                    ForEach(Array(blocks.enumerated()), id: \.offset) { _, block in
                        MarkdownBlockView(block: block)
                    }
                }
            }
            .foregroundStyle(.secondary)
        case let .codeBlock(language, code):
            VStack(alignment: .leading, spacing: 4) {
                if let language, !language.isEmpty {
                    Text(language)
                        .font(.caption2.monospaced())
                        .foregroundStyle(.secondary)
                }
                ScrollView(.horizontal, showsIndicators: false) {
                    Text(code)
                        .font(.caption.monospaced())
                        .padding(8)
                }
            }
            .background(Color(.tertiarySystemFill), in: RoundedRectangle(cornerRadius: 6))
        case let .table(header, rows):
            ScrollView(.horizontal, showsIndicators: false) {
                Grid(alignment: .leading, horizontalSpacing: 0, verticalSpacing: 0) {
                    markdownTableRow(header, isHeader: true)
                    ForEach(Array(rows.enumerated()), id: \.offset) { _, row in
                        markdownTableRow(row, isHeader: false)
                    }
                }
            }
        case .thematicBreak:
            Divider()
        }
    }

    private func marker(for item: NativeMarkdownListItem) -> String {
        switch item.checkbox {
        case .checked:
            "[x]"
        case .unchecked:
            "[ ]"
        case nil:
            "•"
        }
    }

    private func headingFont(for level: Int) -> Font {
        switch level {
        case 1:
            .title3.bold()
        case 2:
            .headline
        default:
            .subheadline.bold()
        }
    }

    @ViewBuilder
    private func markdownTableRow(_ cells: [String], isHeader: Bool) -> some View {
        GridRow {
            ForEach(Array(cells.enumerated()), id: \.offset) { _, cell in
                // Cells size to their content. `.frame(maxWidth: .infinity)` here
                // is a non-converging width proposal inside the enclosing
                // horizontal ScrollView (which proposes unbounded width), which can
                // hang the layout engine; the Grid's `.leading` alignment handles
                // column alignment instead.
                inlineText(cell)
                    .font(isHeader ? .caption.bold() : .caption)
                    .multilineTextAlignment(.leading)
                    .padding(.horizontal, 8)
                    .padding(.vertical, 6)
                    .background(isHeader ? Color(.tertiarySystemFill) : Color(.secondarySystemFill).opacity(0.45))
                    .border(Color(.separator), width: 0.5)
            }
        }
    }

    private func inlineText(_ markdown: String) -> SwiftUI.Text {
        if let attributed = NativeMarkdownRenderer.inlineAttributedString(from: markdown) {
            return Text(attributed)
        }
        return Text(markdown)
    }
}

private struct MarkdownListItemView: View {
    let marker: String
    let item: NativeMarkdownListItem

    var body: some View {
        HStack(alignment: .top, spacing: 8) {
            Text(marker)
                .font(.caption.monospaced())
                .foregroundStyle(.secondary)
                .frame(width: 24, alignment: .trailing)
            VStack(alignment: .leading, spacing: 6) {
                ForEach(Array(item.blocks.enumerated()), id: \.offset) { _, block in
                    MarkdownBlockView(block: block)
                }
            }
        }
    }
}

private struct ToolGroupView: View {
    let toolCalls: [ChatToolCall]
    /// Attachments already shown inline in the reply, which the cards must not
    /// render a second time.
    let hoistedAttachmentKeys: Set<String>
    let attachmentLoader: any ChatAttachmentLoading
    /// nil until the user opens or closes the group; after that their choice
    /// holds whatever state the calls move through.
    @State private var userExpanded: Bool?

    private var summary: ChatToolGroupSummary {
        ChatToolGroupSummary(calls: toolCalls)
    }

    private var autoExpanded: Bool {
        toolCalls.contains { $0.status.wantsAttention }
    }

    var body: some View {
        let summary = summary
        DisclosureGroup(isExpanded: Binding(get: { userExpanded ?? autoExpanded }, set: { userExpanded = $0 })) {
            VStack(spacing: 8) {
                ForEach(toolCalls) { toolCall in
                    ToolCallCard(
                        toolCall: toolCall,
                        hoistedAttachmentKeys: hoistedAttachmentKeys,
                        attachmentLoader: attachmentLoader
                    )
                }
            }
            .padding(.top, 6)
        } label: {
            HStack(spacing: 6) {
                ToolGroupStatusIcon(summary: summary, hasFailures: toolCalls.contains { $0.status.didNotSucceed })
                Text(summary.headline)
                    .font(.subheadline)
                    .foregroundStyle(summary.isRunning ? Color.primary : Color.secondary)
                    .lineLimit(1)
                    .truncationMode(.tail)
                    .accessibilityIdentifier("tool-group-headline")
                if let detail = summary.detail {
                    Spacer(minLength: 4)
                    Text(detail)
                        .font(.caption)
                        .foregroundStyle(toolCalls.contains { $0.status.didNotSucceed } ? Color.red : Color.secondary)
                        .lineLimit(1)
                        .layoutPriority(1)
                }
            }
            .accessibilityElement(children: .combine)
            .accessibilityLabel([summary.headline, summary.detail].compactMap { $0 }.joined(separator: ", "))
        }
        .accessibilityIdentifier("tool-group")
    }
}

private struct ToolGroupStatusIcon: View {
    let summary: ChatToolGroupSummary
    let hasFailures: Bool

    var body: some View {
        Group {
            if summary.needsApproval {
                Image(systemName: "hand.raised")
                    .foregroundStyle(.orange)
            } else if summary.isRunning {
                ProgressView()
                    .controlSize(.mini)
                    .accessibilityIdentifier("tool-group-spinner")
            } else if hasFailures {
                Image(systemName: "exclamationmark.triangle")
                    .foregroundStyle(.red)
            } else {
                Image(systemName: "checkmark.circle")
                    .foregroundStyle(.secondary)
            }
        }
        .frame(width: 16, height: 16)
    }
}

private struct ToolCallCard: View {
    let toolCall: ChatToolCall
    let hoistedAttachmentKeys: Set<String>
    let attachmentLoader: any ChatAttachmentLoading
    @State private var showsDetails = false

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                Image(systemName: icon)
                    .foregroundStyle(.secondary)
                Text(toolCall.phrase)
                    .font(.subheadline.bold())
                    .lineLimit(2)
                Spacer(minLength: 4)
                if let label = toolCall.status.displayLabel {
                    Text(label)
                        .font(.caption)
                        .foregroundStyle(toolCall.status == .failed ? Color.red : Color.secondary)
                        .accessibilityIdentifier("tool-call-status-\(toolCall.id)")
                }
            }
            // The server's phrase already names the telling argument.
            if toolCall.display == nil, let summary = toolCall.argumentsSummary {
                Text(summary)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }
            if let preview = toolCall.resultPreview {
                Text(preview)
                    .font(.caption)
                    .foregroundStyle(toolCall.status == .failed ? Color.red : Color.primary)
                    .lineLimit(3)
            }
            let remainingAttachments = toolCall.attachments.filter {
                !hoistedAttachmentKeys.contains($0.dedupeKey)
            }
            if !remainingAttachments.isEmpty {
                AttachmentStrip(attachments: remainingAttachments, attachmentLoader: attachmentLoader)
            }
            DisclosureGroup("Details", isExpanded: $showsDetails) {
                VStack(alignment: .leading, spacing: 8) {
                    Text(toolCall.name)
                        .font(.caption.monospaced())
                        .foregroundStyle(.secondary)
                    ToolRawTextSection(title: "Arguments", text: toolCall.prettyArgumentsText)
                    if let result = toolCall.prettyResultText {
                        ToolRawTextSection(title: "Result", text: result)
                    }
                }
                .padding(.top, 4)
            }
            .font(.caption)
            .accessibilityIdentifier("tool-call-details-\(toolCall.id)")
        }
        .padding(10)
        .background(.thinMaterial, in: RoundedRectangle(cornerRadius: 8))
        .accessibilityIdentifier("tool-call-\(toolCall.id)")
    }

    private var icon: String {
        switch toolCall.status {
        case .running:
            "hourglass"
        case .awaitingApproval:
            "hand.raised"
        case .succeeded:
            "checkmark.circle"
        case .failed:
            "xmark.octagon"
        case .rejected:
            "nosign"
        case .unknown:
            "questionmark.circle"
        }
    }
}

/// Raw arguments or result, selectable and copyable in full. What is drawn is
/// capped, because one unbounded `Text` is a layout-watchdog hazard; Copy always
/// takes the whole value.
private struct ToolRawTextSection: View {
    private static let displayLimit = 20_000

    let title: String
    let text: String

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                Text(title)
                    .font(.caption.bold())
                    .foregroundStyle(.secondary)
                Spacer()
                Button {
                    UIPasteboard.general.string = text
                } label: {
                    Label("Copy", systemImage: "doc.on.doc")
                        .font(.caption)
                }
                .buttonStyle(.borderless)
                .accessibilityLabel("Copy \(title.lowercased())")
            }
            Text(text.count > Self.displayLimit ? String(text.prefix(Self.displayLimit)) + "\n…" : text)
                .font(.caption.monospaced())
                .textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(6)
                .background(Color.secondary.opacity(0.08), in: RoundedRectangle(cornerRadius: 6))
            if text.count > Self.displayLimit {
                Text("Showing the first \(Self.displayLimit) characters. Copy takes the whole \(title.lowercased()).")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
            }
        }
    }
}

private struct AttachmentStrip: View {
    let attachments: [ChatAttachment]
    let attachmentLoader: any ChatAttachmentLoading

    var body: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            // Lazy so a turn that produced many attachments only fetches the
            // previews actually scrolled into view: each `AttachmentPreview`
            // starts its own authenticated download on appear, so an eager
            // stack would pull every one of them at once.
            LazyHStack(spacing: 10) {
                ForEach(attachments) { attachment in
                    AttachmentPreview(attachment: attachment, attachmentLoader: attachmentLoader)
                }
            }
        }
    }
}

private struct AttachmentPreview: View {
    let attachment: ChatAttachment
    let attachmentLoader: any ChatAttachmentLoading
    @State private var sheet: Sheet?

    private enum Sheet: Identifiable {
        case image(ChatAttachment)
        case video(ChatAttachment)
        case document(ChatAttachment)
        case share(URL)

        var id: String {
            switch self {
            case let .image(att): "image-\(att.id)"
            case let .video(att): "video-\(att.id)"
            case let .document(att): "document-\(att.id)"
            case let .share(url): "share-\(url.absoluteString)"
            }
        }
    }

    private func triggerPreview() {
        switch attachment.previewKind {
        case .image:
            sheet = .image(attachment.withResolvedContentURL)
        case .video:
            sheet = .video(attachment.withResolvedContentURL)
        case .pdf, .markdown, .csv, .json, .text, .quickLook, .audio:
            sheet = .document(attachment.withResolvedContentURL)
        case .file:
            triggerDownload()
        }
    }

    private func triggerDownload() {
        Task {
            if let url = await attachmentLoader.downloadAttachmentForSharing(attachment) {
                sheet = .share(url)
            }
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            if attachment.previewKind == .image {
                Button(action: triggerPreview) {
                    AuthenticatedAttachmentImage(attachment: attachment, attachmentLoader: attachmentLoader)
                        .frame(width: 160, height: 110)
                        .clipShape(RoundedRectangle(cornerRadius: 8))
                }
                .buttonStyle(.plain)
            } else if attachment.previewKind == .video {
                Button(action: triggerPreview) {
                    ZStack {
                        Color.black.opacity(0.85)
                        if let thumb = attachment.videoThumbnailAttachment {
                            AuthenticatedAttachmentImage(
                                attachment: thumb,
                                attachmentLoader: attachmentLoader,
                                contentMode: .fill,
                                fallbackSystemImage: "film"
                            )
                        } else {
                            Image(systemName: "film")
                                .font(.title2)
                                .foregroundStyle(.white.opacity(0.6))
                        }
                        Circle()
                            .fill(.ultraThinMaterial)
                            .frame(width: 40, height: 40)
                            .overlay {
                                Image(systemName: "play.fill")
                                    .font(.subheadline)
                                    .foregroundStyle(.white)
                                    .offset(x: 1)
                            }
                    }
                    .frame(width: 160, height: 100)
                    .clipShape(RoundedRectangle(cornerRadius: 8))
                }
                .buttonStyle(.plain)
            } else {
                Button(action: triggerPreview) {
                    VStack(spacing: 4) {
                        AttachmentKindBadge(
                            kind: attachment.previewKind,
                            systemImage: attachment.previewSystemImageName
                        )
                        Text(attachment.previewKindLabel)
                            .font(.caption2.weight(.medium))
                            .foregroundStyle(.secondary)
                    }
                    .frame(width: 160, height: 80)
                    .background(Color(.secondarySystemBackground), in: RoundedRectangle(cornerRadius: 8))
                }
                .buttonStyle(.plain)
            }
            HStack {
                Text(attachment.name)
                    .font(.caption)
                    .lineLimit(1)
                Spacer()
                Button(action: triggerDownload) {
                    Image(systemName: "square.and.arrow.down")
                }
                .accessibilityLabel("Download \(attachment.name)")
            }
        }
        .frame(width: 170)
        .sheet(item: $sheet) { sheet in
            switch sheet {
            case let .image(image):
                ResponseImageViewer(attachment: image, attachmentLoader: attachmentLoader)
            case let .video(video):
                AttachmentVideoPlayerSheet(attachment: video, attachmentLoader: attachmentLoader)
            case let .document(doc):
                AttachmentDocumentPreviewSheet(attachment: doc, attachmentLoader: attachmentLoader)
            case let .share(url):
                ShareSheet(activityItems: [url])
            }
        }
        .accessibilityIdentifier("attachment-preview-\(attachment.id)")
    }
}

/// The reply's images, rendered directly in the assistant bubble.
///
/// Each image is given a fixed maximum height so a reply carrying several of
/// them costs a bounded, predictable amount of layout — the same discipline
/// `MarkdownRenderBudget` applies to text (see `StickyBottomScroll`'s notes on
/// the scene-update watchdog).
private struct ResponseImageGallery: View {
    let images: [ChatAttachment]
    let attachmentLoader: any ChatAttachmentLoading
    // One sheet binding for both destinations: stacking two `.sheet` modifiers
    // on the same view leaves only one of them able to present.
    @State private var sheet: Sheet?

    private static let maxImageHeight: CGFloat = 240

    private enum Sheet: Identifiable {
        case fullSize(ChatAttachment)
        case share(URL)

        var id: String {
            switch self {
            case .fullSize(let attachment):
                "full-size-\(attachment.id)"
            case .share(let url):
                "share-\(url.absoluteString)"
            }
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            ForEach(images) { image in
                VStack(alignment: .leading, spacing: 4) {
                    Button {
                        sheet = .fullSize(image)
                    } label: {
                        AuthenticatedAttachmentImage(
                            attachment: image,
                            attachmentLoader: attachmentLoader,
                            contentMode: .fit
                        )
                            // A cap rather than a fixed height: a wide, short
                            // image keeps its own proportions instead of sitting
                            // in a tall empty band, while a tall one still costs
                            // a bounded amount of layout.
                            .frame(maxWidth: .infinity, maxHeight: Self.maxImageHeight)
                            .clipShape(RoundedRectangle(cornerRadius: 10))
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Image \(image.name)")
                    .accessibilityHint("Opens full size")
                    HStack {
                        Text(image.name)
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                        Spacer()
                        Button {
                            Task {
                                if let url = await attachmentLoader.downloadAttachmentForSharing(image) {
                                    sheet = .share(url)
                                }
                            }
                        } label: {
                            Image(systemName: "square.and.arrow.down")
                        }
                        .accessibilityLabel("Download \(image.name)")
                    }
                }
                .accessibilityIdentifier("response-image-\(image.id)")
            }
        }
        .sheet(item: $sheet) { sheet in
            switch sheet {
            case .fullSize(let image):
                ResponseImageViewer(attachment: image, attachmentLoader: attachmentLoader)
            case .share(let url):
                ShareSheet(activityItems: [url])
            }
        }
    }
}

/// Full-size view of one response image, reached by tapping its inline copy.
private struct ResponseImageViewer: View {
    let attachment: ChatAttachment
    let attachmentLoader: any ChatAttachmentLoading
    @Environment(\.dismiss) private var dismiss
    @State private var shareURL: URL?

    var body: some View {
        NavigationStack {
            AuthenticatedAttachmentImage(
                attachment: attachment,
                attachmentLoader: attachmentLoader,
                contentMode: .fit
            )
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .navigationTitle(attachment.name)
                .navigationBarTitleDisplayMode(.inline)
                .toolbar {
                    ToolbarItem(placement: .topBarLeading) {
                        Button("Done") { dismiss() }
                    }
                    ToolbarItem(placement: .topBarTrailing) {
                        Button {
                            Task { shareURL = await attachmentLoader.downloadAttachmentForSharing(attachment) }
                        } label: {
                            Image(systemName: "square.and.arrow.up")
                        }
                        .accessibilityLabel("Share \(attachment.name)")
                    }
                }
        }
        .sheet(item: Binding(
            get: { shareURL.map(ShareURL.init(url:)) },
            set: { if $0 == nil { shareURL = nil } }
        )) { item in
            ShareSheet(activityItems: [item.url])
        }
        .accessibilityIdentifier("response-image-viewer")
    }
}

struct AuthenticatedAttachmentImage: View {
    let attachment: ChatAttachment
    let attachmentLoader: any ChatAttachmentLoading
    var contentMode: ContentMode = .fill
    var fallbackSystemImage: String = "photo"
    @State private var image: UIImage?
    @State private var failed = false

    var body: some View {
        Group {
            if let image {
                Image(uiImage: image)
                    .resizable()
                    .aspectRatio(contentMode: contentMode)
            } else if failed {
                Image(systemName: fallbackSystemImage)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .background(Color(.secondarySystemBackground))
            } else {
                ProgressView()
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .background(Color(.secondarySystemBackground))
            }
        }
        // Keyed on the session scope as well as the URL: a change of
        // credentials must re-run this rather than leave the previously decoded
        // image on screen.
        .task(id: "\(attachmentLoader.attachmentCacheScope)|\(attachment.contentURL ?? "")") {
            let server = attachmentLoader.attachmentCacheScope
            if let cached = AttachmentImageCache.image(for: attachment, server: server) {
                image = cached
                failed = false
                return
            }
            image = nil
            failed = false
            do {
                let data = try await attachmentLoader.authenticatedImageData(for: attachment)
                guard let decodedImage = UIImage(data: data) else {
                    image = nil
                    failed = true
                    return
                }
                AttachmentImageCache.store(decodedImage, for: attachment, server: server)
                image = decodedImage
                failed = false
            } catch {
                image = nil
                failed = true
            }
        }
    }
}

/// Bounded in-memory cache of decoded attachment images.
///
/// The thread realizes only a fixed window of bubbles, so scrolling tears these
/// views down and rebuilds them; and the attachment route deliberately serves
/// owned files `private, no-store` (a shared cache keyed on URL could hand one
/// user's file to another), so `URLSession` will not hold them either. Without
/// this, scrolling past an image re-downloads it every time.
///
/// That same reasoning bounds what may be cached across a session: an entry is
/// keyed by the authenticated session it was fetched under (server plus auth
/// epoch, see `ChatViewModel.attachmentCacheScope`), and the cache is dropped on
/// every auth transition (`AuthManager.bumpAuthEpoch`). Otherwise the next
/// person to sign in on this device could be handed bytes from the previous
/// session's attachment of the same id without the download ever being
/// re-authorized — including via the in-place re-auth after a terminal 401,
/// which never unmounts the authenticated shell.
enum AttachmentImageCache {
    private static let cache: NSCache<NSString, UIImage> = {
        let cache = NSCache<NSString, UIImage>()
        cache.countLimit = 32
        cache.totalCostLimit = 64 * 1024 * 1024
        return cache
    }()

    private static func key(for attachment: ChatAttachment, server: String) -> NSString? {
        guard let contentURL = attachment.contentURL, !server.isEmpty else {
            return nil
        }
        return "\(server)|\(contentURL)" as NSString
    }

    static func image(for attachment: ChatAttachment, server: String) -> UIImage? {
        key(for: attachment, server: server).flatMap { cache.object(forKey: $0) }
    }

    static func store(_ image: UIImage, for attachment: ChatAttachment, server: String) {
        guard let key = key(for: attachment, server: server) else {
            return
        }
        cache.setObject(image, forKey: key, cost: decodedByteCount(of: image))
    }

    static func clear() {
        cache.removeAllObjects()
    }

    /// Resident size of the decoded bitmap, which is what the limit needs to
    /// bound. The compressed byte count off the wire is far smaller — a few
    /// megabytes of JPEG decodes to tens of megabytes — so costing by it would
    /// let the cache hold many times its nominal limit.
    private static func decodedByteCount(of image: UIImage) -> Int {
        guard let cgImage = image.cgImage else {
            return 0
        }
        return cgImage.bytesPerRow * cgImage.height
    }
}

private struct LoadingDotsView: View {
    @State private var phase = 0
    @State private var timer: Timer?

    var body: some View {
        Text(String(repeating: ".", count: phase + 1))
            .font(.title3.monospaced())
            .onAppear {
                timer?.invalidate()
                timer = Timer.scheduledTimer(withTimeInterval: 0.4, repeats: true) { _ in
                    phase = (phase + 1) % 3
                }
            }
            .onDisappear {
                timer?.invalidate()
                timer = nil
            }
    }
}

struct ShareURL: Identifiable {
    let url: URL
    var id: URL { url }
}

struct ShareSheet: UIViewControllerRepresentable {
    let activityItems: [Any]

    func makeUIViewController(context: Context) -> UIActivityViewController {
        UIActivityViewController(activityItems: activityItems, applicationActivities: nil)
    }

    func updateUIViewController(_ uiViewController: UIActivityViewController, context: Context) {}
}

private extension UTType {
    static let markdown = UTType(filenameExtension: "md") ?? .plainText
}

/// Script review refused to run one of the user's automations. Each button opens
/// the artifact review page at an artifact whose confirmation lets it run; the
/// relative link goes through the app's `openURL` handler, so it opens in-app.
struct ReviewRejectionCardView: View {
    let rejection: ChatReviewRejection
    @Environment(\.openURL) private var openURL

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .top, spacing: 8) {
                Image(systemName: "exclamationmark.shield")
                    .foregroundStyle(.red)
                    .accessibilityHidden(true)
                VStack(alignment: .leading, spacing: 4) {
                    Text(verbatim: rejection.headline)
                        .font(.subheadline.weight(.semibold))
                    if !rejection.reason.isEmpty {
                        Text(verbatim: rejection.reason)
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                }
            }
            if rejection.artifacts.isEmpty {
                Text(verbatim: "Nothing here can be reviewed, so it will not run as it is.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            } else {
                ForEach(rejection.artifacts, id: \.identity) { artifact in
                    Button {
                        if let url = URL(string: artifact.reviewURL) {
                            openURL(url)
                        }
                    } label: {
                        Label {
                            Text(verbatim: "Review \u{201C}\(artifact.name)\u{201D}")
                        } icon: {
                            Image(systemName: "checkmark.shield")
                        }
                        .font(.footnote.weight(.semibold))
                    }
                    .buttonStyle(.bordered)
                    .accessibilityIdentifier("review-rejection-link-\(artifact.identity)")
                }
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.red.opacity(0.06), in: RoundedRectangle(cornerRadius: 12))
        .overlay(
            RoundedRectangle(cornerRadius: 12)
                .strokeBorder(Color.red.opacity(0.3))
        )
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("review-rejection-card")
    }
}

/// Queued steering messages shown above the composer until the active turn
/// drains them (`user_input`) or dispatches them as follow-up turns.
private struct PendingSteersStrip: View {
    let steers: [ChatPendingSteer]

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            ForEach(steers) { steer in
                HStack(alignment: .top, spacing: 8) {
                    Label(
                        steer.kind == .followUp ? "Next" : "Queued",
                        systemImage: "clock"
                    )
                    .font(.caption.weight(.medium))
                    .foregroundStyle(Color.accentColor)
                    .fixedSize()
                    Text(steer.prompt)
                        .font(.caption)
                        .foregroundStyle(.primary)
                        .lineLimit(3)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .padding(.horizontal, 10)
                .padding(.vertical, 6)
                .background(Color.accentColor.opacity(0.08), in: RoundedRectangle(cornerRadius: 10))
                .overlay(
                    RoundedRectangle(cornerRadius: 10)
                        .stroke(Color.accentColor.opacity(0.2), lineWidth: 0.5)
                )
                .accessibilityElement(children: .combine)
                .accessibilityIdentifier("chat-pending-steer")
            }
        }
        .accessibilityIdentifier("chat-pending-steers")
    }
}

/// Messages waiting for a connection, above the composer until they are sent.
private struct QueuedSendsStrip: View {
    /// Enough to see what is waiting without pushing the transcript away. The
    /// rest move up as these are sent.
    private static let maxShown = 3

    let outbox: SendOutbox
    let sends: [QueuedSend]

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            ForEach(sends.prefix(Self.maxShown)) { send in
                row(send)
            }
            if sends.count > Self.maxShown {
                Text("and \(sends.count - Self.maxShown) more waiting")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
    }

    private func row(_ send: QueuedSend) -> some View {
        let tint = send.failure == nil ? Color.accentColor : Color.red
        return HStack(spacing: 8) {
            Image(systemName: send.failure == nil ? "clock" : "exclamationmark.circle")
                .font(.caption)
                .foregroundStyle(tint)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 2) {
                Text(verbatim: send.preview)
                    .font(.caption)
                    .lineLimit(2)
                Text(verbatim: status(of: send))
                    .font(.caption2)
                    .foregroundStyle(send.failure == nil ? Color.secondary : Color.red)
                    .accessibilityIdentifier("chat-queued-send-status")
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            if send.failure != nil {
                Button("Send") {
                    outbox.retry(send.id)
                }
                .font(.caption.weight(.semibold))
                .buttonStyle(.borderless)
                .frame(minHeight: 44)
                .accessibilityIdentifier("chat-queued-send-retry")
            }
            Button {
                outbox.remove(send.id)
            } label: {
                Image(systemName: "xmark.circle.fill")
                    .foregroundStyle(.secondary)
                    .frame(width: 44, height: 44)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.borderless)
            .disabled(outbox.sendingID == send.id)
            .accessibilityLabel("Delete Waiting Message")
            .accessibilityIdentifier("chat-queued-send-delete")
        }
        .padding(.leading, 10)
        .background(tint.opacity(0.08), in: RoundedRectangle(cornerRadius: 10))
    }

    private func status(of send: QueuedSend) -> String {
        if let failure = send.failure {
            return "Not sent. \(failure)"
        }
        if outbox.sendingID == send.id {
            return "Sending…"
        }
        return outbox.isOffline ? "Sends when you’re back online" : "Waiting to send"
    }
}

/// "Replying to …" above Home's composer while its next send goes to an
/// answered question's thread, with a way back to asking something new.
private struct HomeReplyTargetBar: View {
    let thread: ChatThreadSummary
    let onCancel: () -> Void

    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: "arrowshape.turn.up.left")
                .font(.caption)
                .foregroundStyle(Color.accentColor)
                .accessibilityHidden(true)
            Text("Replying to \(Text(thread.question ?? thread.displayTitle).fontWeight(.medium))")
                .font(.caption)
                .lineLimit(1)
                .frame(maxWidth: .infinity, alignment: .leading)
            Button(action: onCancel) {
                Image(systemName: "xmark")
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(.secondary)
                    .frame(width: 28, height: 28)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Stop replying and ask something new")
            .accessibilityIdentifier("home-reply-cancel")
        }
        .padding(.leading, 10)
        .padding(.vertical, 2)
        .background(Color.accentColor.opacity(0.08), in: RoundedRectangle(cornerRadius: 10))
    }
}

/// A question asked from Home that is still one exchange: the question, then
/// a working indicator, then the answer, with Reply to follow it up from Home
/// and Open to go to its thread. Home draws the thread's card instead once the
/// server says it has grown.
struct QuickAnswerCardView: View {
    let thread: ChatThreadSummary
    let store: HomeThreadsStore

    @Environment(\.scenePhase) private var scenePhase
    @State private var isAnswerInScrollViewport = false

    private var isWorking: Bool { thread.presentationState == .working }
    private var isFailed: Bool { thread.presentationState == .failed }
    private var isReplyTarget: Bool {
        store.homeModel?.homeReplyTarget?.conversationID == thread.conversationID
    }

    var body: some View {
        VStack(alignment: .trailing, spacing: 8) {
            Text(thread.question ?? thread.title)
                .font(.body)
                .foregroundStyle(.white)
                .padding(.horizontal, 14)
                .padding(.vertical, 9)
                .background(Color.accentColor, in: RoundedRectangle(cornerRadius: 18))
                .frame(maxWidth: .infinity, alignment: .trailing)
                .padding(.leading, 48)
                .accessibilityIdentifier("quick-answer-question")
            VStack(alignment: .leading, spacing: 8) {
                // On the answer alone: a context menu over the buttons would
                // hide them from accessibility, and scroll-visibility tracks
                // whether the answer itself (not just the question) is in view.
                answer
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .contentShape(Rectangle())
                    .modifier(ScrollViewportVisibilityReporter { isAnswerInScrollViewport = $0 })
                    .contextMenu {
                        ThreadMenuItems(thread: thread, store: store)
                    }
                HStack(spacing: 4) {
                    Spacer()
                    if !isWorking, !isFailed {
                        Button {
                            store.homeModel?.startHomeReply(to: thread)
                        } label: {
                            Label("Reply", systemImage: "arrowshape.turn.up.left")
                                .font(.footnote)
                        }
                        .buttonStyle(.borderless)
                        .accessibilityIdentifier("quick-answer-reply")
                    }
                    Button {
                        store.open(thread.conversationID)
                    } label: {
                        Label("Open", systemImage: "chevron.right")
                            .labelStyle(TrailingIconLabelStyle())
                            .font(.footnote)
                    }
                    .buttonStyle(.borderless)
                    .accessibilityLabel("Open thread: \(thread.displayTitle)")
                    .accessibilityIdentifier("quick-answer-open")
                }
            }
            .padding(12)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(
                isReplyTarget ? Color.accentColor.opacity(0.06) : Color(.systemBackground),
                in: RoundedRectangle(cornerRadius: 14)
            )
            .overlay {
                RoundedRectangle(cornerRadius: 14)
                    .strokeBorder(isReplyTarget ? Color.accentColor.opacity(0.5) : Color(.separator))
            }
        }
        // The answer is read once the rendered answer itself is visible in the
        // viewport on an uncovered, active Home screen, scoped to
        // `latestVisibleMessageID` so a newer reply arriving later re-triggers
        // if still visible.
        .task(id: AnswerVisibility(
            unread: thread.unreadCount,
            hasAnswer: thread.quickAnswer != nil,
            latestVisibleMessageID: thread.latestVisibleMessageID,
            isWorking: isWorking,
            sceneActive: scenePhase == .active,
            coveredBySheet: store.isHomeCoveredBySheet,
            coveredByPushed: store.isHomeCoveredByPushedConversation,
            inViewport: isAnswerInScrollViewport
        )) {
            guard isAnswerInScrollViewport else {
                return
            }
            await store.answerShown(thread)
        }
    }

    @ViewBuilder
    private var answer: some View {
        if isWorking {
            HStack(spacing: 8) {
                ProgressView()
                    .controlSize(.small)
                Text("Working on it…")
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            }
            .accessibilityElement(children: .combine)
            .accessibilityIdentifier("quick-answer-working")
        } else if isFailed {
            Label("This couldn’t be answered. Open it to see what happened.", systemImage: "exclamationmark.circle")
                .font(.subheadline)
                .foregroundStyle(.red)
                .accessibilityIdentifier("quick-answer-failed")
        } else if let text = thread.quickAnswer {
            NativeMarkdownView(markdown: text)
        } else {
            Text("No answer was written. Open it to see what was done.")
                .font(.subheadline)
                .italic()
                .foregroundStyle(.secondary)
                .accessibilityIdentifier("quick-answer-empty")
        }
    }

    private struct AnswerVisibility: Equatable {
        let unread: Int
        let hasAnswer: Bool
        let latestVisibleMessageID: Int?
        let isWorking: Bool
        let sceneActive: Bool
        let coveredBySheet: Bool
        let coveredByPushed: Bool
        let inViewport: Bool
    }
}

private struct TrailingIconLabelStyle: LabelStyle {
    func makeBody(configuration: Configuration) -> some View {
        HStack(spacing: 3) {
            configuration.title
            configuration.icon
                .imageScale(.small)
        }
    }
}
