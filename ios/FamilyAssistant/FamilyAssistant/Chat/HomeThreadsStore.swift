import Foundation
import Observation

/// Home's threads and the ordinary conversations listed beside them, shared by
/// the thread cards in Home's transcript, the threads button's badge and the
/// thread switcher.
@MainActor
@Observable
final class HomeThreadsStore {
    let homeConversationID: String
    private(set) var threads: [ChatThreadSummary] = []
    private(set) var conversations: [ChatConversationSummary] = []
    private(set) var threadsRefreshFailed = false
    private(set) var conversationsRefreshFailed = false
    private(set) var isLoadingConversations = false
    /// Whether the ordinary conversations are on screen, so activity refreshes
    /// them too. Otherwise they are fetched when the switcher opens.
    @ObservationIgnored var listsConversations = false
    /// Opens a conversation over Home. Set by the view that owns navigation.
    @ObservationIgnored var openConversation: ((String) -> Void)?
    /// The conversation model pushed over Home, so a push hint reaches it.
    @ObservationIgnored weak var pushedModel: ChatViewModel?
    /// Home's own model: a turn moved out of it reloads it, and a thread
    /// continued from it quotes the message it started from.
    @ObservationIgnored weak var homeModel: ChatViewModel?
    /// The thread sheet Home shows, when a message or the composer asked for one.
    var presentedSheet: HomeThreadSheet?

    static let defaultMaxConcurrentTurnWatches = 6

    @ObservationIgnored private let apiClient: ChatAPIClient
    @ObservationIgnored private let errorReporter: ErrorReporter
    /// Where a send from Home without a working connection waits.
    @ObservationIgnored private let outbox: SendOutbox?
    @ObservationIgnored private let maxConcurrentTurnWatches: Int
    @ObservationIgnored private var threadsRefreshGeneration = 0
    @ObservationIgnored private nonisolated(unsafe) var inFlightThreadsRefreshTask: Task<Bool, Never>?
    @ObservationIgnored private nonisolated(unsafe) var postSendRefreshTasks: [UUID: Task<Void, Never>] = [:]
    @ObservationIgnored private var needsTrailingThreadsRefresh = false
    @ObservationIgnored private var fullConversationsRefreshGeneration = 0
    @ObservationIgnored private var recentConversationsRefreshGeneration = 0
    @ObservationIgnored private var activeFullConversationsRefreshes = 0
    @ObservationIgnored private var fullConversationsWaiters: [UUID: CheckedContinuation<Void, Never>] = [:]
    @ObservationIgnored private var activeConversationsRefreshes = 0

    init(
        homeConversationID: String,
        apiClient: ChatAPIClient,
        errorReporter: ErrorReporter = .shared,
        outbox: SendOutbox? = nil,
        maxConcurrentTurnWatches: Int = HomeThreadsStore.defaultMaxConcurrentTurnWatches
    ) {
        self.homeConversationID = homeConversationID
        self.apiClient = apiClient
        self.errorReporter = errorReporter
        self.outbox = outbox
        self.maxConcurrentTurnWatches = max(0, maxConcurrentTurnWatches)
        outbox?.observeDeliveries(owner: self) { [weak self] delivery in
            self?.queuedSendDelivered(delivery)
        }
    }

    deinit {
        inFlightThreadsRefreshTask?.cancel()
        for task in postSendRefreshTasks.values {
            task.cancel()
        }
        for task in turnWatches.values {
            task.cancel()
        }
    }

    var waitingCount: Int {
        ThreadSwitcherSections.waitingCount(in: threads)
    }

    var workingThreads: [ChatThreadSummary] {
        threads.filter { $0.presentationState == .working }
    }

    var sections: ThreadSwitcherSections {
        ThreadSwitcherSections(
            threads: threads,
            conversations: conversations,
            homeConversationID: homeConversationID,
            openConversationID: pushedModel?.conversationID
        )
    }

    /// Whether Home, where a quick question's answer shows, is in front of
    /// the user: on screen, uncovered, with the app active. Home sets it.
    @ObservationIgnored var homeIsInFront: @MainActor () -> Bool = { false }

    /// Whether a sheet covers Home, as Home last said. Observed, so a quick
    /// answer that arrived under a sheet is marked read once it is uncovered.
    var isHomeCoveredBySheet = false

    /// Whether a pushed conversation sits over Home. Observed, so a quick
    /// answer that arrived while a thread was pushed over Home is marked read
    /// only after the user pops back to Home.
    var isHomeCoveredByPushedConversation = false

    func thread(forSourceToolCallID toolCallID: String) -> ChatThreadSummary? {
        threads.first { $0.sourceToolCallID == toolCallID }
    }

    func thread(conversationID: String?) -> ChatThreadSummary? {
        guard let conversationID else {
            return nil
        }
        return threads.first { $0.conversationID == conversationID }
    }

    func open(_ conversationID: String) {
        openConversation?(conversationID)
    }

    @discardableResult
    func refreshThreads() async -> Bool {
        if let inFlight = inFlightThreadsRefreshTask {
            needsTrailingThreadsRefresh = true
            return await inFlight.value
        }
        let task = Task { [weak self] () -> Bool in
            guard let self else {
                return false
            }
            return await self.runThreadsRefreshLoop()
        }
        inFlightThreadsRefreshTask = task
        return await task.value
    }

    private func runThreadsRefreshLoop() async -> Bool {
        defer {
            inFlightThreadsRefreshTask = nil
            needsTrailingThreadsRefresh = false
        }
        var lastSucceeded = false
        while !Task.isCancelled {
            needsTrailingThreadsRefresh = false
            threadsRefreshGeneration += 1
            let generation = threadsRefreshGeneration
            do {
                let fetched = try await apiClient.listHomeThreads().threads
                if generation == threadsRefreshGeneration {
                    threads = fetched
                    threadsRefreshFailed = false
                    lastSucceeded = true
                } else {
                    lastSucceeded = false
                }
            } catch {
                lastSucceeded = false
                if !Self.isCancellation(error), generation == threadsRefreshGeneration {
                    threadsRefreshFailed = true
                    errorReporter.report(error, component: "Chat.homeThreads")
                }
            }
            if !needsTrailingThreadsRefresh {
                break
            }
        }
        return lastSucceeded
    }

    /// Threads a "Mark done" request is out for, so it is not sent twice.
    private(set) var markingDone: Set<String> = []
    /// A user action on a thread that failed, for Home's alert. Actions taken
    /// in a sheet show their failure in the sheet instead.
    var actionFailure: ThreadActionFailure?

    /// Close a thread as done, as the user. The card and row show the closed
    /// thread straight from the server's answer, and the list is refreshed for
    /// anything else that changed. A failure is reported, never dropped.
    func markDone(_ conversationID: String) async {
        guard !markingDone.contains(conversationID) else {
            return
        }
        markingDone.insert(conversationID)
        defer { markingDone.remove(conversationID) }
        do {
            let closed = try await apiClient.markThreadDone(conversationID: conversationID)
            replace(closed)
        } catch {
            guard !Self.isCancellation(error) else {
                return
            }
            actionFailure = ThreadActionFailure(
                title: "Couldn’t Update Thread",
                message: "Couldn’t mark this thread done. \(error.localizedDescription)"
            )
            errorReporter.report(error, component: "Chat.markThreadDone")
            return
        }
        await refreshThreads()
    }

    /// Start a thread of Home. The thread is listed at once from the server's
    /// answer, and the list refreshed for anything else that changed. A
    /// refusal is reported and returned with the server's reason, never
    /// dropped; nil means the attempt was cancelled.
    func startThread(_ start: HomeThreadStart) async -> Result<ChatThreadSummary, ThreadActionFailure>? {
        let started: ChatStartThreadResult
        do {
            started = try await apiClient.startHomeThread(start)
        } catch {
            guard !Self.isCancellation(error) else {
                return nil
            }
            errorReporter.report(error, component: "Chat.startThread")
            return .failure(ThreadActionFailure(title: "Couldn’t Start Thread", message: error.localizedDescription))
        }
        insertOrReplace(started.thread)
        await refreshThreads()
        return .success(started.thread)
    }

    /// A Home send's start: the user stays in Home, where the thread's card
    /// shows the question and then its answer. The opening turn is watched to
    /// its end, so the card is read again then. Without a connection the start
    /// waits in the outbox, which counts as sent. Any other failure goes to
    /// Home's alert, since no sheet is showing by then.
    func startThreadInHome(_ start: HomeThreadStart) async -> Bool {
        if let outbox, outbox.shouldQueue(conversationID: nil) {
            outbox.enqueue(.homeThread(start))
            return true
        }
        let started: ChatStartThreadResult
        do {
            started = try await apiClient.startHomeThread(start)
        } catch {
            guard !Self.isCancellation(error) else {
                return false
            }
            if let outbox, SendOutbox.isConnectivityFailure(error) {
                outbox.enqueue(.homeThread(start))
                return true
            }
            errorReporter.report(error, component: "Chat.startThread")
            actionFailure = ThreadActionFailure(title: "Couldn’t Start Thread", message: error.localizedDescription)
            return false
        }
        showStartedThread(started)
        return true
    }

    private func showStartedThread(_ started: ChatStartThreadResult) {
        insertOrReplace(started.thread)
        if let turn = started.turn, !turn.alreadyComplete {
            watchTurnEnd(conversationID: started.thread.conversationID, turnID: turn.turnID, firstSeq: turn.firstSeq)
        }
        schedulePostSendRefresh(includeHomeHistory: true)
    }

    private func schedulePostSendRefresh(includeHomeHistory: Bool) {
        let taskID = UUID()
        let task = Task { [weak self] in
            defer { self?.postSendRefreshTasks.removeValue(forKey: taskID) }
            guard let self else {
                return
            }
            if includeHomeHistory {
                async let merge: Void = homeModel?.mergeNewHistory() ?? ()
                async let refresh: Bool = refreshThreads()
                _ = await (merge, refresh)
            } else {
                await refreshThreads()
            }
        }
        postSendRefreshTasks[taskID] = task
    }

    private func queuedSendDelivered(_ delivery: SendOutbox.Delivery) {
        switch delivery {
        case let .homeThread(started):
            showStartedThread(started)
        case let .turn(sent, turn):
            // A conversation open over Home follows its own turn.
            if !turn.alreadyComplete, thread(conversationID: sent.conversationID) != nil,
               pushedModel?.conversationID != sent.conversationID
            {
                watchTurnEnd(conversationID: sent.conversationID, turnID: sent.turnID, firstSeq: turn.firstSeq)
            }
            schedulePostSendRefresh(includeHomeHistory: false)
        }
    }

    /// Home's Reply on an answered quick question: the message goes to its
    /// thread as the thread's next turn, and the user stays in Home. Without a
    /// connection it waits in the outbox; any other failure goes to Home's alert.
    func reply(_ reply: HomeThreadReply) async -> Bool {
        if let outbox, outbox.shouldQueue(conversationID: reply.conversationID) {
            outbox.enqueue(.turn(reply))
            return true
        }
        let turn: ChatTurnStart
        do {
            turn = try await apiClient.startTurn(
                turnID: reply.turnID,
                prompt: reply.prompt,
                conversationID: reply.conversationID,
                profileID: reply.profileID,
                attachments: reply.attachments,
                modelTier: reply.modelTier
            )
        } catch ChatAPIError.turnAlreadyRunning(_, _) {
            actionFailure = ThreadActionFailure(
                title: "Couldn’t Send Reply",
                message: "That question is still being answered. Open it to add to it, or wait for the answer."
            )
            return false
        } catch {
            guard !Self.isCancellation(error) else {
                return false
            }
            if let outbox, SendOutbox.isConnectivityFailure(error) {
                outbox.enqueue(.turn(reply))
                return true
            }
            errorReporter.report(error, component: "Chat.replyInThread")
            actionFailure = ThreadActionFailure(title: "Couldn’t Send Reply", message: error.localizedDescription)
            return false
        }
        if !turn.alreadyComplete {
            watchTurnEnd(conversationID: reply.conversationID, turnID: reply.turnID, firstSeq: turn.firstSeq)
        }
        schedulePostSendRefresh(includeHomeHistory: false)
        return true
    }

    /// Turns started from Home in threads nobody has open, by thread.
    @ObservationIgnored private nonisolated(unsafe) var turnWatches: [String: Task<Void, Never>] = [:]
    @ObservationIgnored private var turnWatchIDs: [String: UUID] = [:]

    /// Whether Home is currently foregrounded and permitted to open new
    /// background turn watches. When `homeModel` is attached, a thread-start or
    /// reply POST that completes after background teardown must not reopen an
    /// active SSE stream while suspended.
    private var canOpenTurnWatches: Bool {
        homeModel.map { $0.syncCoordinator.lifecycle == .foreground } ?? true
    }

    /// Wait, without showing it, for a turn of a thread nobody has open to
    /// end, then read the thread list again so its card shows the outcome.
    /// The turn is acknowledged only if Home is in front of the user, so the
    /// server doesn't push an answer that is on screen, and pushes it
    /// otherwise. A stream that fails also ends the wait: the stored record
    /// is then the only way to learn the outcome.
    func watchTurnEnd(conversationID: String, turnID: String, firstSeq: Int) {
        if let existing = turnWatches.removeValue(forKey: conversationID) {
            existing.cancel()
            turnWatchIDs[conversationID] = nil
        }
        guard canOpenTurnWatches, turnWatches.count < maxConcurrentTurnWatches else {
            return
        }
        let apiClient = apiClient
        let watchID = UUID()
        let task = Task { [weak self] in
            var ackSeq: Int?
            do {
                let events = try await apiClient.subscribeToTurn(
                    conversationID: conversationID,
                    fromSeq: firstSeq,
                    eventTypes: ["turn_ended"]
                )
                for try await event in events where event.type == .turnEnded {
                    if let endedTurnID = event.turnID, endedTurnID != turnID {
                        continue
                    }
                    ackSeq = event.seq
                    break
                }
            } catch {
                if Self.isCancellation(error) {
                    return
                }
            }
            guard !Task.isCancelled, let self else {
                return
            }
            defer {
                if self.turnWatchIDs[conversationID] == watchID {
                    self.turnWatches[conversationID] = nil
                    self.turnWatchIDs[conversationID] = nil
                }
            }
            let refreshed = await self.refreshThreads()
            // Acknowledge only after the thread refresh succeeds and Home is
            // visible & uncovered, so a transient fetch failure does not
            // suppress server recovery or push delivery.
            if refreshed,
               let seq = ackSeq,
               !self.isHomeCoveredBySheet,
               !self.isHomeCoveredByPushedConversation,
               self.homeIsInFront()
            {
                try? await apiClient.acknowledge(conversationID: conversationID, ackSeq: seq)
            }
        }
        turnWatches[conversationID] = task
        turnWatchIDs[conversationID] = watchID
    }

    /// Cancel all active background turn watches (called on Home backgrounding
    /// so SSE sockets are released while the app is suspended).
    func cancelTurnWatches() {
        for task in turnWatches.values {
            task.cancel()
        }
        turnWatches.removeAll()
        turnWatchIDs.removeAll()
    }

    /// Whether a turn of `conversationID` is being watched from Home.
    func isWatchingTurn(in conversationID: String) -> Bool {
        turnWatches[conversationID] != nil
    }

    /// Number of active turn watches currently open.
    var activeTurnWatchCount: Int {
        turnWatches.count
    }

    /// Main-actor isolated like the store: a nested type does not inherit `@MainActor`, and a
    /// `wait()` running off the main actor could append its continuation after `finish()` ran.
    @MainActor
    private final class AnswerMarkReadSlot {
        private var finished = false
        private var waiters: [CheckedContinuation<Void, Never>] = []

        func wait() async {
            guard !finished else {
                return
            }
            await withCheckedContinuation { continuation in
                if finished {
                    continuation.resume()
                } else {
                    waiters.append(continuation)
                }
            }
        }

        func finish() {
            guard !finished else {
                return
            }
            finished = true
            let pending = waiters
            waiters.removeAll()
            for waiter in pending {
                waiter.resume()
            }
        }
    }

    /// Tail of the per-conversation serialization chain for `answerShown`.
    /// Each invocation chains behind the previous slot and only clears its own
    /// tail entry, so SwiftUI `.task(id:)` cancellation of an earlier mark-read
    /// never wipes a newer visible task's pending work.
    @ObservationIgnored private var activeAnswerMarkReadTailByConversationID: [String: AnswerMarkReadSlot] = [:]

    /// A quick question's answer is on screen: mark its thread read through the
    /// rendered latest visible message ID, so it doesn't wait on the user for
    /// something they have seen. Only while Home is in front and uncovered, and
    /// only once an assistant answer is actually present.
    func answerShown(_ thread: ChatThreadSummary) async {
        guard !Task.isCancelled, canMarkAnswerShown(thread) else {
            return
        }
        let conversationID = thread.conversationID
        let previousSlot = activeAnswerMarkReadTailByConversationID[conversationID]
        let mySlot = AnswerMarkReadSlot()
        activeAnswerMarkReadTailByConversationID[conversationID] = mySlot
        defer {
            mySlot.finish()
            if activeAnswerMarkReadTailByConversationID[conversationID] === mySlot {
                activeAnswerMarkReadTailByConversationID.removeValue(forKey: conversationID)
            }
        }

        if let previousSlot {
            await previousSlot.wait()
        }

        // Re-check cancellation, visibility, and whether an earlier serialized
        // request already cleared unread state for this target. Always send
        // `thread.latestVisibleMessageID` (the rendered message passed to
        // `answerShown`), never substituting a newer, potentially unseen snapshot.
        guard !Task.isCancelled, canMarkAnswerShown(thread) else {
            return
        }
        if let current = self.thread(conversationID: conversationID),
           current.unreadCount == 0,
           !Self.isNewerMarkReadTarget(thread, than: current)
        {
            return
        }

        let markedThrough = thread.latestVisibleMessageID
        do {
            let read = try await apiClient.markConversationRead(
                conversationID: conversationID,
                throughMessageID: markedThrough
            )
            // Guard against a late mark-read response zeroing out a newer reply
            // that arrived while this POST was in flight.
            if !isMarkReadResponseStale(for: thread, markedThrough: markedThrough) {
                applyUnreadCount(read.unreadCount, for: conversationID)
            }
        } catch {
            guard !Self.isCancellation(error) else {
                return
            }
            errorReporter.report(error, component: "Chat.markAnswerRead")
        }
    }

    private func canMarkAnswerShown(_ thread: ChatThreadSummary) -> Bool {
        thread.presentationState != .working
            && thread.quickAnswer != nil
            && thread.unreadCount > 0
            && !isHomeCoveredBySheet
            && !isHomeCoveredByPushedConversation
            && homeIsInFront()
    }

    private func isMarkReadResponseStale(
        for target: ChatThreadSummary,
        markedThrough: Int?
    ) -> Bool {
        guard let current = self.thread(conversationID: target.conversationID) else {
            return false
        }
        if let markedThrough,
           let currentLatestID = current.latestVisibleMessageID,
           currentLatestID > markedThrough
        {
            return true
        }
        if markedThrough == nil,
           current.latestVisibleMessageID != nil || current.updatedAt > target.updatedAt
        {
            return true
        }
        return false
    }

    private static func isNewerMarkReadTarget(
        _ candidate: ChatThreadSummary,
        than previous: ChatThreadSummary
    ) -> Bool {
        if let candidateID = candidate.latestVisibleMessageID {
            if let previousID = previous.latestVisibleMessageID {
                return candidateID > previousID
            }
            return true
        }
        if previous.latestVisibleMessageID != nil {
            return false
        }
        return candidate.updatedAt > previous.updatedAt
    }

    /// Move the Home turn `messageID` belongs to into `conversationID`. Home
    /// is reloaded so its marker replaces the turn, and the thread's row is
    /// updated from the server's answer.
    func moveTurn(messageID: Int, to conversationID: String) async -> Result<ChatMoveTurnResult, ThreadActionFailure>? {
        let moved: ChatMoveTurnResult
        do {
            moved = try await apiClient.moveTurnToThread(conversationID: conversationID, messageID: messageID)
        } catch {
            guard !Self.isCancellation(error) else {
                return nil
            }
            errorReporter.report(error, component: "Chat.moveTurnToThread")
            return .failure(ThreadActionFailure(title: "Couldn’t Move to Thread", message: error.localizedDescription))
        }
        insertOrReplace(moved.thread)
        await homeModel?.reloadMessages()
        await refreshThreads()
        return .success(moved)
    }

    /// The text of the Home message a thread was continued from, while Home
    /// still holds it.
    func anchorQuote(for thread: ChatThreadSummary) -> String? {
        guard thread.homeConversationID == homeConversationID, let anchor = thread.anchorMessageID else {
            return nil
        }
        return homeModel?.shownText(ofPersistedMessage: anchor)
    }

    private func noteLocalThreadsMutation() {
        threadsRefreshGeneration += 1
        if inFlightThreadsRefreshTask != nil {
            needsTrailingThreadsRefresh = true
        }
    }

    private func insertOrReplace(_ thread: ChatThreadSummary) {
        noteLocalThreadsMutation()
        if let index = threads.firstIndex(where: { $0.conversationID == thread.conversationID }) {
            threads[index] = thread
        } else {
            threads.insert(thread, at: 0)
        }
    }

    /// Show the caller's unread count for a thread they have just read.
    func applyUnreadCount(_ unreadCount: Int, for conversationID: String) {
        guard let index = threads.firstIndex(where: { $0.conversationID == conversationID }),
              threads[index].unreadCount != unreadCount
        else {
            return
        }
        noteLocalThreadsMutation()
        threads[index].unreadCount = unreadCount
    }

    private func replace(_ thread: ChatThreadSummary) {
        guard let index = threads.firstIndex(where: { $0.conversationID == thread.conversationID }) else {
            return
        }
        noteLocalThreadsMutation()
        threads[index] = thread
    }

    func refreshConversations() async {
        fullConversationsRefreshGeneration += 1
        let generation = fullConversationsRefreshGeneration
        activeFullConversationsRefreshes += 1
        activeConversationsRefreshes += 1
        isLoadingConversations = true
        defer {
            activeFullConversationsRefreshes -= 1
            if activeFullConversationsRefreshes == 0 {
                resumeFullConversationsWaiters()
            }
            activeConversationsRefreshes -= 1
            if activeConversationsRefreshes == 0 {
                isLoadingConversations = false
            }
        }
        do {
            let fetched = try await apiClient.listOrdinaryConversations()
            guard generation == fullConversationsRefreshGeneration else {
                return
            }
            conversations = fetched
            conversationsRefreshFailed = false
        } catch {
            guard !Self.isCancellation(error), generation == fullConversationsRefreshGeneration else {
                return
            }
            conversationsRefreshFailed = true
            errorReporter.report(error, component: "Chat.ordinaryConversations")
        }
    }

    func refreshRecentConversations() async {
        // An incremental recent-page refresh must never invalidate or discard an
        // authoritative in-flight full refresh (which paginates >100 rows and
        // reconciles deletions). Wait for any active full refresh to land first,
        // then merge the newest page on top of it.
        if activeFullConversationsRefreshes > 0 {
            await waitForActiveFullConversationsRefreshes()
            guard !Task.isCancelled else {
                return
            }
        }
        let baselineFullGeneration = fullConversationsRefreshGeneration
        recentConversationsRefreshGeneration += 1
        let recentGeneration = recentConversationsRefreshGeneration
        activeConversationsRefreshes += 1
        isLoadingConversations = true
        defer {
            activeConversationsRefreshes -= 1
            if activeConversationsRefreshes == 0 {
                isLoadingConversations = false
            }
        }
        do {
            let recent = try await apiClient.listRecentOrdinaryConversations()
            guard baselineFullGeneration == fullConversationsRefreshGeneration,
                  recentGeneration == recentConversationsRefreshGeneration
            else {
                return
            }
            let recentIDs = Set(recent.map(\.conversationID))
            let untouched = conversations.filter { !recentIDs.contains($0.conversationID) }
            conversations = (recent + untouched).sorted { $0.lastTimestamp > $1.lastTimestamp }
            // Do not clear `conversationsRefreshFailed` here: only a successful
            // authoritative full `refreshConversations()` proves older rows and
            // deletions are in sync.
        } catch {
            guard !Self.isCancellation(error),
                  baselineFullGeneration == fullConversationsRefreshGeneration,
                  recentGeneration == recentConversationsRefreshGeneration
            else {
                return
            }
            conversationsRefreshFailed = true
            errorReporter.report(error, component: "Chat.recentOrdinaryConversations")
        }
    }

    private func waitForActiveFullConversationsRefreshes() async {
        while activeFullConversationsRefreshes > 0, !Task.isCancelled {
            let waiterID = UUID()
            await withTaskCancellationHandler {
                await withCheckedContinuation { continuation in
                    if activeFullConversationsRefreshes == 0 || Task.isCancelled {
                        continuation.resume()
                        return
                    }
                    fullConversationsWaiters[waiterID] = continuation
                }
            } onCancel: {
                Task { @MainActor [weak self] in
                    self?.resumeFullConversationsWaiter(id: waiterID)
                }
            }
        }
    }

    private func resumeFullConversationsWaiter(id: UUID) {
        fullConversationsWaiters.removeValue(forKey: id)?.resume()
    }

    private func resumeFullConversationsWaiters() {
        let waiters = Array(fullConversationsWaiters.values)
        fullConversationsWaiters.removeAll()
        for waiter in waiters {
            waiter.resume()
        }
    }

    /// Refresh on an activity ping: a thread run starting or ending, or any
    /// conversation of the caller's changing.
    func refreshForActivity() async {
        if listsConversations {
            async let threadsRefresh: Bool = refreshThreads()
            async let conversationsRefresh: Void = refreshConversations()
            _ = await (threadsRefresh, conversationsRefresh)
        } else {
            await refreshThreads()
        }
    }

    /// Incremental refresh after resync handoff or an activity ping, fetching
    /// only the most recent page of ordinary conversations when listed.
    func refreshRecentForActivity() async {
        if listsConversations {
            async let threadsRefresh: Bool = refreshThreads()
            async let conversationsRefresh: Void = refreshRecentConversations()
            _ = await (threadsRefresh, conversationsRefresh)
        } else {
            await refreshThreads()
        }
    }

    func searchConversations(matching query: String, offset: Int = 0) async throws -> ChatConversationSearchPage {
        do {
            return try await apiClient.searchConversations(query: query, offset: offset)
        } catch {
            if !Self.isCancellation(error) {
                errorReporter.report(error, component: "Chat.conversationSearch")
            }
            throw error
        }
    }

    private static func isCancellation(_ error: Error) -> Bool {
        error is CancellationError || (error as? URLError)?.code == .cancelled
    }
}

/// A user action on threads that failed: what the alert reporting it says.
struct ThreadActionFailure: Error, Equatable, Identifiable {
    let title: String
    let message: String

    var id: String { title + message }
}

/// A sheet Home shows for starting a thread or moving a turn into one.
enum HomeThreadSheet: Identifiable, Equatable {
    /// Start a thread from scratch.
    case newThread
    /// Send-as-thread: pick the profile the composer's message opens a thread on.
    case sendAsThread
    /// Continue in a thread from the Home message `anchorMessageID`.
    case continueFrom(anchorMessageID: Int, quote: String)
    /// Move the Home turn holding `messageID` into a thread.
    case move(messageID: Int, quote: String)
    /// Manage the read-only link to a thread or a Home message.
    case share(ConversationShareTarget)

    var id: String {
        switch self {
        case .newThread: "new-thread"
        case .sendAsThread: "send-as-thread"
        case let .continueFrom(anchor, _): "continue-\(anchor)"
        case let .move(messageID, _): "move-\(messageID)"
        case let .share(target): "share-\(target.path { $0 })"
        }
    }
}

/// Whether this server gives the caller a Home, remembered between launches so
/// the chat tab opens straight onto the right screen. It is refreshed on every
/// launch; a Home that has gone away or changed is corrected in place.
enum HomeAvailability {
    enum State: Equatable {
        case unknown
        case disabled
        case enabled(homeConversationID: String)
        /// The lookup failed, which says nothing about whether threads are on.
        /// Never remembered: the next lookup decides.
        case failed
    }

    static let serverKey = "chat.home.server"
    static let conversationKey = "chat.home.conversationID"

    static func cached(serverURL: String?, defaults: UserDefaults = .standard) -> State {
        guard let serverURL, defaults.string(forKey: serverKey) == serverURL,
              let stored = defaults.string(forKey: conversationKey)
        else {
            return .unknown
        }
        return stored.isEmpty ? .disabled : .enabled(homeConversationID: stored)
    }

    static func state(for response: ChatHomeResponse) -> State {
        guard response.enabled, let conversationID = response.conversationID, !conversationID.isEmpty else {
            return .disabled
        }
        return .enabled(homeConversationID: conversationID)
    }

    static func store(_ state: State, serverURL: String?, defaults: UserDefaults = .standard) {
        guard let serverURL else {
            return
        }
        switch state {
        case .unknown:
            clear(defaults: defaults)
            return
        case .failed:
            return
        case .disabled:
            defaults.set("", forKey: conversationKey)
        case let .enabled(homeConversationID):
            defaults.set(homeConversationID, forKey: conversationKey)
        }
        defaults.set(serverURL, forKey: serverKey)
    }

    static func clear(defaults: UserDefaults = .standard) {
        defaults.removeObject(forKey: serverKey)
        defaults.removeObject(forKey: conversationKey)
    }

    /// What to show once a fresh answer arrives, given what is showing now.
    /// Home that has gone or moved is replaced at once, since its routes no
    /// longer answer for it. A Home that appears while the conversation list is
    /// showing waits for the next launch rather than pulling the screen away
    /// from someone mid-chat. After a failed lookup the answer is taken as it
    /// comes: the user asked for it with Retry, or signed in again.
    static func resolved(current: State, fetched: State) -> State {
        switch current {
        case .unknown, .enabled, .failed:
            return fetched
        case .disabled:
            return .disabled
        }
    }

    /// What to show when a lookup fails. A launch with nothing remembered shows
    /// the failure (with the conversation list, so chat stays usable) rather
    /// than reading it as threads being off; anything already showing stays.
    static func afterLookupFailure(current: State) -> State {
        current == .unknown ? .failed : current
    }
}

/// Looks up the caller's Home for the chat tab, and looks again on request
/// after a failure.
@MainActor
@Observable
final class HomeDiscovery {
    private(set) var state: HomeAvailability.State
    @ObservationIgnored private let serverURL: String?
    @ObservationIgnored private let defaults: UserDefaults
    @ObservationIgnored private let lookUp: @MainActor () async throws -> ChatHomeResponse
    @ObservationIgnored private let reportFailure: @MainActor (Error) -> Void

    init(
        serverURL: String?,
        defaults: UserDefaults = .standard,
        lookUp: @escaping @MainActor () async throws -> ChatHomeResponse,
        reportFailure: @escaping @MainActor (Error) -> Void
    ) {
        self.serverURL = serverURL
        self.defaults = defaults
        self.lookUp = lookUp
        self.reportFailure = reportFailure
        state = HomeAvailability.cached(serverURL: serverURL, defaults: defaults)
    }

    func refresh() async {
        do {
            let fetched = HomeAvailability.state(for: try await lookUp())
            HomeAvailability.store(fetched, serverURL: serverURL, defaults: defaults)
            state = HomeAvailability.resolved(current: state, fetched: fetched)
        } catch {
            reportFailure(error)
            state = HomeAvailability.afterLookupFailure(current: state)
        }
    }

    /// The route a root may act on in `state`. Until the lookup has settled
    /// whether there is a Home, a route is held (an empty route stands in), so
    /// a prompt or shared file is not consumed by a provisional conversation
    /// list that Home then replaces. The root that wins receives it.
    static func deliverableRoute(_ route: ChatRoute, state: HomeAvailability.State) -> ChatRoute {
        switch state {
        case .enabled, .disabled:
            return route
        case .unknown, .failed:
            return ChatRoute()
        }
    }

    /// Forget what is showing and look Home up afresh, as after signing in
    /// again, which may be as someone else. The remembered Home is ignored: it
    /// may be the previous account's.
    func restart() async {
        state = .unknown
        await refresh()
    }

    /// Look again, if the last lookup failed.
    func retryIfFailed() async {
        guard state == .failed else {
            return
        }
        await refresh()
    }
}

/// What a chat route asks of the Home screen.
enum HomeRouteAction: Equatable {
    /// Show Home itself, popping anything opened over it.
    case showHome
    /// Open a conversation over Home.
    case open(conversationID: String)
    /// Show Home with the keyboard up, ready for a new message. "New chat"
    /// from outside the app means this: a new conversation is Home's next
    /// message, or a thread the user starts from there.
    case composeInHome
    /// Send a prompt in Home, the way quick questions go.
    case sendInHome(prompt: String)

    static func resolve(_ route: ChatRoute, homeConversationID: String) -> HomeRouteAction {
        // A share hand-off lands in Home's composer: quick capture lives there.
        if route.sharedAttachmentBatchID != nil {
            return .showHome
        }
        if let prompt = route.initialPrompt, !prompt.isEmpty {
            return .sendInHome(prompt: prompt)
        }
        if route.newConversationRequestID != nil {
            return .composeInHome
        }
        if let conversationID = route.conversationID, conversationID != homeConversationID {
            return .open(conversationID: conversationID)
        }
        return .showHome
    }
}
