import Foundation
import Observation

@MainActor
protocol WatchChatAPIService {
    func getHome() async throws -> ChatHomeResponse
    func listHomeThreads() async throws -> ChatHomeThreadsResponse
    func listRecentOrdinaryConversations() async throws -> [ChatConversationSummary]
    func getMessages(
        conversationID: String,
        includeConversationProfile: Bool,
        limit: Int
    ) async throws -> ChatConversationMessagesResponse
    func startHomeThread(_ start: HomeThreadStart) async throws -> ChatStartThreadResult
    func startTurn(
        turnID: String,
        prompt: String,
        conversationID: String,
        profileID: String?,
        attachments: [ChatAttachment],
        modelTier: String?
    ) async throws -> ChatTurnStart
    func steerTurn(
        turnID: String,
        conversationID: String,
        prompt: String,
        inputID: String?
    ) async throws -> ChatTurnSteerResult
    func cancelTurn(turnID: String, conversationID: String) async throws -> ChatTurnCancelResult
    func subscribeToTurn(
        conversationID: String,
        fromSeq: Int,
        ackSeq: Int?,
        eventTypes: [String]?
    ) async throws -> AsyncThrowingStream<ChatStreamEvent, Error>
    func acknowledge(conversationID: String, ackSeq: Int) async throws
    func markConversationRead(conversationID: String, throughMessageID: Int?) async throws -> ChatMarkReadResponse
    func confirmTool(requestID: String, conversationID: String?, approved: Bool) async throws
}

extension ChatAPIClient: WatchChatAPIService {}

struct WatchChatMessage: Identifiable, Equatable {
    enum Role: Equatable {
        case user
        case assistant
        case error
        case threadCard(
            conversationID: String,
            title: String,
            state: ThreadPresentationState,
            preview: String?
        )
    }

    let id: String
    let role: Role
    var text: String
    let timestamp: Date
    var isStreaming = false
    var turnID: String?
    var echoedFromThread: String?
}

enum WatchMarkdownPlainText {
    /// Converts lightweight Markdown in assistant replies into natural plain text
    /// for watchOS speech synthesis.
    static func plainText(from markdown: String) -> String {
        var text = markdown
        if let linkRegex = try? NSRegularExpression(pattern: #"\[([^\]]+)\]\([^)]+\)"#) {
            let range = NSRange(text.startIndex..<text.endIndex, in: text)
            text = linkRegex.stringByReplacingMatches(in: text, range: range, withTemplate: "$1")
        }
        text = text.replacingOccurrences(of: "```", with: " ")
        text = text.replacingOccurrences(of: "`", with: "")
        text = text.replacingOccurrences(of: "**", with: "")
        text = text.replacingOccurrences(of: "__", with: "")
        text = text.replacingOccurrences(of: "~~", with: "")
        let lines = text.components(separatedBy: .newlines).map { line -> String in
            var trimmed = line.trimmingCharacters(in: .whitespaces)
            while trimmed.hasPrefix("#") {
                trimmed.removeFirst()
            }
            if trimmed.hasPrefix("- ") || trimmed.hasPrefix("* ") {
                trimmed.removeFirst(2)
            }
            return trimmed.trimmingCharacters(in: .whitespaces)
        }
        return lines.filter { !$0.isEmpty }.joined(separator: "\n")
    }
}

@MainActor
@Observable
final class WatchChatViewModel {
    private(set) var homeEnabled = false
    private(set) var homeConversationID: String?
    private(set) var threads: [ChatThreadSummary] = []
    private(set) var recentConversations: [ChatConversationSummary] = []
    private(set) var activeConversationID: String?
    private(set) var activeConversationKind: ChatConversationKind?
    private(set) var activeTitle = "Assistant"
    private(set) var activeProfileID = PreferredProfile.fallbackID
    private(set) var messages: [WatchChatMessage] = []
    private(set) var pendingConfirmations: [ChatPendingConfirmation] = []
    private(set) var isLoading = false
    private(set) var isSending = false
    private(set) var isStreaming = false
    private(set) var activeToolLabel: String?
    private(set) var errorMessage: String?

    var draft = ""
    @ObservationIgnored var onCompletedReply: (@MainActor (String) -> Void)?

    @ObservationIgnored private let api: WatchChatAPIService
    @ObservationIgnored private(set) var activeTurnID: String?
    @ObservationIgnored private var activeTurnSteerable = true
    @ObservationIgnored private var activeStreamID: UUID?
    @ObservationIgnored private var streamTask: Task<Void, Never>?
    @ObservationIgnored private var hasLoadedOnce = false

    private static let messagePageLimit = 30
    private static let maxStreamRetries = 2

    init(api: WatchChatAPIService) {
        self.api = api
    }

    var isBusy: Bool {
        isSending || isStreaming
    }

    var isViewingHome: Bool {
        homeEnabled && activeConversationID != nil && activeConversationID == homeConversationID
    }

    var waitingThreadCount: Int {
        ThreadSwitcherSections.waitingCount(in: threads)
    }

    var switcherSections: ThreadSwitcherSections {
        ThreadSwitcherSections(
            threads: threads,
            conversations: recentConversations,
            homeConversationID: homeConversationID,
            openConversationID: activeConversationID
        )
    }

    func loadIfNeeded() async {
        guard !hasLoadedOnce else { return }
        await refresh()
    }

    func refresh() async {
        guard !isLoading else { return }
        isLoading = true
        defer { isLoading = false }
        errorMessage = nil

        do {
            let home = try await api.getHome()
            homeEnabled = home.enabled
            homeConversationID = home.conversationID
            hasLoadedOnce = true
        } catch {
            guard !Task.isCancelled else { return }
            errorMessage = error.localizedDescription
            return
        }

        await refreshLists()

        if let activeConversationID, !isStreaming {
            await loadMessages(for: activeConversationID, markRead: true)
        }
    }

    func refreshLists() async {
        if homeEnabled {
            do {
                threads = try await api.listHomeThreads().threads
            } catch {
                if !Task.isCancelled && errorMessage == nil {
                    errorMessage = error.localizedDescription
                }
            }
        }
        do {
            recentConversations = try await api.listRecentOrdinaryConversations()
        } catch {
            if !homeEnabled && !Task.isCancelled && errorMessage == nil {
                errorMessage = error.localizedDescription
            }
        }
    }

    func startNewChat() {
        cancelLocalStreamTracking()
        activeConversationID = nil
        activeConversationKind = nil
        activeTitle = "Assistant"
        activeProfileID = PreferredProfile.fallbackID
        messages = []
        pendingConfirmations = []
        errorMessage = nil
    }

    func openHome() async {
        guard let homeConversationID else { return }
        await openConversation(
            id: homeConversationID,
            title: "Home",
            profileID: PreferredProfile.fallbackID,
            kind: .home
        )
    }

    func openThread(_ thread: ChatThreadSummary) async {
        await openConversation(
            id: thread.conversationID,
            title: thread.displayTitle,
            profileID: thread.profileID,
            kind: .thread
        )
    }

    func openConversation(_ conversation: ChatConversationSummary) async {
        let resolvedKind: ChatConversationKind = conversation.conversationID == homeConversationID
            ? .home
            : (ChatConversationKind(rawValue: conversation.kind) ?? .conversation)
        await openConversation(
            id: conversation.conversationID,
            title: conversation.displayTitle,
            profileID: PreferredProfile.fallbackID,
            kind: resolvedKind
        )
    }

    func openThread(byID conversationID: String, fallbackTitle: String = "Thread") async {
        if let thread = threads.first(where: { $0.conversationID == conversationID }) {
            await openThread(thread)
        } else {
            await openConversation(
                id: conversationID,
                title: fallbackTitle,
                profileID: PreferredProfile.fallbackID,
                kind: .thread
            )
        }
    }

    func openConversation(
        id: String,
        title: String,
        profileID: String,
        kind: ChatConversationKind? = nil
    ) async {
        cancelLocalStreamTracking()
        activeConversationID = id
        activeConversationKind = kind
        activeTitle = title
        activeProfileID = profileID
        pendingConfirmations = []
        errorMessage = nil
        await loadMessages(for: id, markRead: true)
    }

    func loadMessages(
        for conversationID: String,
        markRead: Bool,
        attachActiveTurns: Bool = true
    ) async {
        do {
            let response = try await api.getMessages(
                conversationID: conversationID,
                includeConversationProfile: true,
                limit: Self.messagePageLimit
            )
            guard activeConversationID == conversationID else { return }

            if let responseKind = response.conversationKind {
                activeConversationKind = responseKind
            }
            if let thread = response.thread {
                upsertThread(thread)
                activeTitle = thread.displayTitle
                activeProfileID = thread.profileID
            } else if let profileID = response.latestUserProfileID, !profileID.isEmpty {
                activeProfileID = profileID
            }

            let threadsByID = Dictionary(uniqueKeysWithValues: threads.map { ($0.conversationID, $0) })
            messages = Self.mapMessages(response.messages, threadsByID: threadsByID)

            if markRead, activeConversationKind == .home || activeConversationKind == .thread {
                let latestID = response.messages.compactMap {
                    Int($0.internalID) ?? ReadMarkerGate.persistedID(of: $0.internalID)
                }.max()
                if let latestID {
                    _ = try? await api.markConversationRead(
                        conversationID: conversationID,
                        throughMessageID: latestID
                    )
                    if let index = threads.firstIndex(where: { $0.conversationID == conversationID }) {
                        threads[index].unreadCount = 0
                    }
                }
            }

            if attachActiveTurns {
                attachToRunningTurnIfNeeded(in: response.activeTurns, conversationID: conversationID)
            }
        } catch {
            guard !Task.isCancelled, activeConversationID == conversationID else { return }
            errorMessage = error.localizedDescription
        }
    }

    func waitForActiveStream() async {
        await streamTask?.value
    }

    func sendDraft() async {
        let trimmed = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, !isSending else { return }
        draft = ""
        await sendPrompt(trimmed)
    }

    func sendPrompt(_ prompt: String) async {
        let trimmed = prompt.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, !isSending else { return }

        if isStreaming, let activeTurnID, let conversationID = activeConversationID {
            if activeTurnSteerable {
                await steerRunningTurn(prompt: trimmed, turnID: activeTurnID, conversationID: conversationID)
            } else {
                if draft.isEmpty {
                    draft = trimmed
                }
                errorMessage = ChatAPIError.turnNotSteerable(detail: nil).localizedDescription
            }
            return
        }

        isSending = true
        errorMessage = nil

        let turnID = UUID().uuidString.lowercased()
        let userMessageID = "local_user_\(turnID)"
        let assistantMessageID = "local_assistant_\(turnID)"
        let now = Date()

        messages.append(WatchChatMessage(
            id: userMessageID,
            role: .user,
            text: trimmed,
            timestamp: now,
            turnID: turnID
        ))
        messages.append(WatchChatMessage(
            id: assistantMessageID,
            role: .assistant,
            text: "",
            timestamp: now,
            isStreaming: true,
            turnID: turnID
        ))

        let startedFromHomeOrEmpty = activeConversationID == nil || isViewingHome
        if homeEnabled && startedFromHomeOrEmpty {
            await sendViaHomeThread(
                prompt: trimmed,
                turnID: turnID,
                userMessageID: userMessageID,
                assistantMessageID: assistantMessageID
            )
        } else {
            await sendViaConversationTurn(
                prompt: trimmed,
                turnID: turnID,
                userMessageID: userMessageID,
                assistantMessageID: assistantMessageID
            )
        }
    }

    func cancelActiveTurn() async {
        guard let turnID = activeTurnID, let conversationID = activeConversationID else { return }
        do {
            _ = try await api.cancelTurn(turnID: turnID, conversationID: conversationID)
        } catch {
            if !Task.isCancelled {
                errorMessage = error.localizedDescription
            }
        }
    }

    func respondToConfirmation(_ confirmation: ChatPendingConfirmation, approved: Bool) async {
        do {
            try await api.confirmTool(
                requestID: confirmation.requestID,
                conversationID: activeConversationID,
                approved: approved
            )
            pendingConfirmations.removeAll { $0.requestID == confirmation.requestID }
        } catch {
            if !Task.isCancelled {
                errorMessage = error.localizedDescription
            }
        }
    }

    func dismissError() {
        errorMessage = nil
    }

    // MARK: - Private

    private func sendViaHomeThread(
        prompt: String,
        turnID: String,
        userMessageID: String,
        assistantMessageID: String
    ) async {
        let start = HomeThreadStart(
            turnID: turnID,
            profileID: activeProfileID,
            prompt: prompt,
            anchorMessageID: nil,
            includeContext: false,
            modelTier: nil,
            attachments: []
        )
        do {
            let result = try await api.startHomeThread(start)
            isSending = false
            activeConversationID = result.thread.conversationID
            activeConversationKind = .thread
            activeTitle = result.thread.displayTitle
            activeProfileID = result.thread.profileID
            upsertThread(result.thread)

            if let turn = result.turn, !turn.alreadyComplete {
                await startStreamingTurn(
                    conversationID: result.thread.conversationID,
                    turnID: turn.turnID,
                    fromSeq: turn.firstSeq,
                    assistantMessageID: assistantMessageID
                ).value
            } else {
                await loadMessages(for: result.thread.conversationID, markRead: true, attachActiveTurns: false)
                await refreshLists()
            }
        } catch {
            isSending = false
            restoreFailedSend(
                prompt: prompt,
                userMessageID: userMessageID,
                assistantMessageID: assistantMessageID,
                error: error
            )
        }
    }

    private func sendViaConversationTurn(
        prompt: String,
        turnID: String,
        userMessageID: String,
        assistantMessageID: String
    ) async {
        let wasUnassigned = activeConversationID == nil
        let targetConversationID = activeConversationID ?? ChatConstants.newConversationID()
        activeConversationID = targetConversationID

        do {
            let start = try await api.startTurn(
                turnID: turnID,
                prompt: prompt,
                conversationID: targetConversationID,
                profileID: activeProfileID,
                attachments: [],
                modelTier: nil
            )
            isSending = false
            activeConversationID = start.conversationID

            if start.alreadyComplete {
                await loadMessages(for: start.conversationID, markRead: true, attachActiveTurns: false)
                await refreshLists()
            } else {
                await startStreamingTurn(
                    conversationID: start.conversationID,
                    turnID: turnID,
                    fromSeq: start.firstSeq,
                    assistantMessageID: assistantMessageID
                ).value
            }
        } catch ChatAPIError.turnAlreadyRunning(let runningTurnID, let steerable) {
            isSending = false
            if steerable {
                messages.removeAll { $0.id == assistantMessageID }
                await steerRunningTurn(prompt: prompt, turnID: runningTurnID, conversationID: targetConversationID)
            } else {
                restoreFailedSend(
                    prompt: prompt,
                    userMessageID: userMessageID,
                    assistantMessageID: assistantMessageID,
                    error: ChatAPIError.turnNotSteerable(detail: nil)
                )
            }
            await loadMessages(for: targetConversationID, markRead: true, attachActiveTurns: true)
        } catch {
            isSending = false
            if wasUnassigned {
                activeConversationID = nil
            }
            restoreFailedSend(
                prompt: prompt,
                userMessageID: userMessageID,
                assistantMessageID: assistantMessageID,
                error: error
            )
        }
    }

    private func steerRunningTurn(prompt: String, turnID: String, conversationID: String) async {
        do {
            _ = try await api.steerTurn(
                turnID: turnID,
                conversationID: conversationID,
                prompt: prompt,
                inputID: UUID().uuidString.lowercased()
            )
        } catch {
            if !Task.isCancelled {
                if draft.isEmpty {
                    draft = prompt
                }
                errorMessage = error.localizedDescription
            }
        }
    }

    private func attachToRunningTurnIfNeeded(
        in activeTurns: [ChatActiveTurnInfo],
        conversationID: String
    ) {
        guard let runningTurn = activeTurns
            .filter({ $0.status == "running" })
            .max(by: { $0.startedAt < $1.startedAt })
        else {
            return
        }
        if isStreaming, activeTurnID == runningTurn.turnID, streamTask != nil {
            return
        }
        let assistantMessageID = "local_assistant_\(runningTurn.turnID)"
        if !messages.contains(where: { $0.id == assistantMessageID }) {
            messages.append(WatchChatMessage(
                id: assistantMessageID,
                role: .assistant,
                text: "",
                timestamp: runningTurn.startedAt,
                isStreaming: true,
                turnID: runningTurn.turnID
            ))
        }
        let resumeSeq = runningTurn.firstSeq ?? max(0, runningTurn.latestSeq)
        _ = startStreamingTurn(
            conversationID: conversationID,
            turnID: runningTurn.turnID,
            fromSeq: resumeSeq,
            assistantMessageID: assistantMessageID,
            steerable: runningTurn.steerable
        )
    }

    @discardableResult
    private func startStreamingTurn(
        conversationID: String,
        turnID: String,
        fromSeq: Int,
        assistantMessageID: String,
        steerable: Bool = true
    ) -> Task<Void, Never> {
        streamTask?.cancel()
        let streamID = UUID()
        activeStreamID = streamID
        isStreaming = true
        activeTurnID = turnID
        activeTurnSteerable = steerable
        activeToolLabel = nil

        let task = Task { @MainActor [weak self] in
            guard let self else { return }
            defer {
                if self.activeStreamID == streamID {
                    self.isStreaming = false
                    self.activeTurnID = nil
                    self.activeTurnSteerable = true
                    self.activeToolLabel = nil
                    self.activeStreamID = nil
                    self.streamTask = nil
                }
            }

            var highestSeq = fromSeq - 1
            var retries = 0
            var reachedTurnEnd = false

            while !reachedTurnEnd && !Task.isCancelled
                && self.activeConversationID == conversationID
                && self.activeStreamID == streamID
            {
                let nextSeq = max(fromSeq, highestSeq + 1)
                let ack = highestSeq >= fromSeq ? highestSeq : nil
                var sawStreamDrop = false

                do {
                    let events = try await self.api.subscribeToTurn(
                        conversationID: conversationID,
                        fromSeq: nextSeq,
                        ackSeq: ack,
                        eventTypes: nil
                    )
                    for try await event in events {
                        if Task.isCancelled || self.activeConversationID != conversationID
                            || self.activeStreamID != streamID
                        {
                            break
                        }
                        if let seq = event.seq {
                            highestSeq = max(highestSeq, seq)
                        }
                        if let eventTurnID = event.turnID, eventTurnID != turnID {
                            continue
                        }

                        switch event.type {
                        case .text:
                            if let delta = event.text, !delta.isEmpty {
                                self.appendAssistantDelta(delta, messageID: assistantMessageID)
                            }
                        case .toolCall:
                            if let toolName = event.toolCall?.function?.name ?? event.toolCall?.name {
                                self.activeToolLabel = Self.formatToolLabel(toolName)
                            }
                        case .toolResult:
                            self.activeToolLabel = nil
                        case .toolConfirmationRequest:
                            if let confirmation = event.confirmation,
                               !self.pendingConfirmations.contains(where: { $0.requestID == confirmation.requestID }) {
                                self.pendingConfirmations.append(confirmation)
                            }
                        case .toolConfirmationResult:
                            if let result = event.confirmationResult {
                                self.pendingConfirmations.removeAll { $0.requestID == result.requestID }
                            }
                        case .error:
                            self.errorMessage = event.errorMessage ?? "Something went wrong."
                        case .streamDropped:
                            sawStreamDrop = true
                        case .turnEnded:
                            if event.status == "failed", let error = event.errorMessage, !error.isEmpty {
                                self.errorMessage = error
                            }
                            if highestSeq >= 0 {
                                try? await self.api.acknowledge(conversationID: conversationID, ackSeq: highestSeq)
                            }
                            reachedTurnEnd = true
                        default:
                            break
                        }

                        if reachedTurnEnd || sawStreamDrop {
                            break
                        }
                    }

                    if !reachedTurnEnd && !sawStreamDrop {
                        break
                    }
                } catch {
                    if Task.isCancelled || self.activeConversationID != conversationID
                        || self.activeStreamID != streamID
                    {
                        break
                    }
                    if retries >= Self.maxStreamRetries {
                        if self.errorMessage == nil {
                            self.errorMessage = error.localizedDescription
                        }
                        break
                    }
                }

                if !reachedTurnEnd {
                    guard retries < Self.maxStreamRetries else { break }
                    retries += 1
                    try? await Task.sleep(for: .milliseconds(300))
                }
            }

            guard !Task.isCancelled, self.activeConversationID == conversationID,
                  self.activeStreamID == streamID
            else {
                return
            }

            let streamedText = self.messages.first(where: { $0.id == assistantMessageID })?.text ?? ""
            self.markAssistantFinished(messageID: assistantMessageID)
            self.isStreaming = false
            self.activeTurnID = nil
            self.activeTurnSteerable = true
            self.activeToolLabel = nil
            self.activeStreamID = nil
            self.streamTask = nil

            await self.loadMessages(for: conversationID, markRead: true, attachActiveTurns: false)
            await self.refreshLists()

            let finalReply = self.latestAssistantReply(forTurnID: turnID) ?? streamedText
            let trimmedReply = finalReply.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmedReply.isEmpty {
                self.onCompletedReply?(trimmedReply)
            }
        }

        streamTask = task
        return task
    }

    private func appendAssistantDelta(_ delta: String, messageID: String) {
        guard let index = messages.firstIndex(where: { $0.id == messageID }) else { return }
        messages[index].text += delta
    }

    private func markAssistantFinished(messageID: String) {
        guard let index = messages.firstIndex(where: { $0.id == messageID }) else { return }
        messages[index].isStreaming = false
        if messages[index].text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            messages.remove(at: index)
        }
    }

    private func latestAssistantReply(forTurnID turnID: String) -> String? {
        messages.last(where: {
            $0.role == .assistant && ($0.turnID == turnID || $0.turnID == nil)
        })?.text
    }

    private func restoreFailedSend(
        prompt: String,
        userMessageID: String,
        assistantMessageID: String,
        error: Error
    ) {
        guard !Task.isCancelled else { return }
        messages.removeAll { $0.id == userMessageID || $0.id == assistantMessageID }
        if draft.isEmpty {
            draft = prompt
        }
        errorMessage = error.localizedDescription
    }

    private func cancelLocalStreamTracking() {
        activeStreamID = nil
        streamTask?.cancel()
        streamTask = nil
        isStreaming = false
        isSending = false
        activeTurnID = nil
        activeTurnSteerable = true
        activeToolLabel = nil
    }

    private func upsertThread(_ thread: ChatThreadSummary) {
        if let index = threads.firstIndex(where: { $0.conversationID == thread.conversationID }) {
            threads[index] = thread
        } else {
            threads.insert(thread, at: 0)
        }
    }

    static func formatToolLabel(_ rawName: String) -> String {
        let cleaned = rawName.replacingOccurrences(of: "_", with: " ").trimmingCharacters(in: .whitespaces)
        guard !cleaned.isEmpty else { return "Working…" }
        return cleaned.prefix(1).uppercased() + cleaned.dropFirst() + "…"
    }

    static func mapMessages(
        _ backendMessages: [ChatBackendMessage],
        threadsByID: [String: ChatThreadSummary]
    ) -> [WatchChatMessage] {
        backendMessages.compactMap { msg in
            if let threadID = msg.startedThread ?? msg.movedToThread {
                let thread = threadsByID[threadID]
                let state = thread.map { ThreadPresentationState($0.state, isQuiet: $0.isQuiet) } ?? .waiting
                let title = thread?.displayTitle ?? (msg.startedThread != nil ? "Thread" : "Moved to thread")
                let preview = thread?.quickAnswer ?? thread?.preview
                return WatchChatMessage(
                    id: "msg_\(msg.internalID)",
                    role: .threadCard(
                        conversationID: threadID,
                        title: title,
                        state: state,
                        preview: preview
                    ),
                    text: title,
                    timestamp: msg.timestamp,
                    turnID: msg.turnID
                )
            }

            let trimmed = msg.text.trimmingCharacters(in: .whitespacesAndNewlines)
            switch msg.role {
            case .user:
                guard !trimmed.isEmpty else { return nil }
                return WatchChatMessage(
                    id: "msg_\(msg.internalID)",
                    role: .user,
                    text: msg.text,
                    timestamp: msg.timestamp,
                    turnID: msg.turnID
                )
            case .assistant:
                guard !trimmed.isEmpty else { return nil }
                return WatchChatMessage(
                    id: "msg_\(msg.internalID)",
                    role: .assistant,
                    text: msg.text,
                    timestamp: msg.timestamp,
                    turnID: msg.turnID,
                    echoedFromThread: msg.echoedFromThread
                )
            case .error:
                guard !trimmed.isEmpty else { return nil }
                return WatchChatMessage(
                    id: "msg_\(msg.internalID)",
                    role: .error,
                    text: msg.text,
                    timestamp: msg.timestamp,
                    turnID: msg.turnID
                )
            case .system, .tool:
                return nil
            }
        }
    }
}
