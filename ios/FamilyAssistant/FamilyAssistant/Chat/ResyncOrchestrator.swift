import Foundation

/// The application-side steps a foreground resync drives. Implemented by
/// ``ChatViewModel``; factored behind a protocol so the orchestration ordering
/// (await termination → auth gate → concurrent permanent streams + snapshots)
/// is unit-testable against a fake host without standing up the full view model
/// and its `URLProtocol` backend.
///
/// The host is the source of truth for the values every step guards on — the
/// coordinator's per-channel `followGeneration`/`activityGeneration` and the
/// selected conversation — so a resync started before a background bump or a
/// conversation switch aborts or supersedes cleanly.
@MainActor
protocol ResyncHost: AnyObject {
    /// The coordinator's follow/activity generations current when read. A resync
    /// captures both at the start and re-reads them before starting streams or
    /// finishing; a mismatch on either means a newer lifecycle transition or
    /// conversation switch superseded this resync.
    var resyncFollowGeneration: Int { get }
    var resyncActivityGeneration: Int { get }

    /// The conversation whose messages a resync snapshots, or `nil` when none
    /// should be snapshotted (e.g. a launch draft or Home while covered by a
    /// pushed conversation). A switch mid-resync changes this, superseding the
    /// attempt so the new selection is reconciled.
    var resyncSelectedConversationID: String? { get }

    /// Whether this host owns a conversation/thread list to snapshot on resync.
    /// Pushed threads return `false` because Home owns the thread list and the
    /// account-level activity stream.
    var resyncIncludesListSnapshot: Bool { get }

    /// Await termination of the old follow/activity consumer tasks torn down on
    /// background before this resync starts fresh streams (§4.3). Bounded so a
    /// socket-wedged old task cannot wedge the resync; the generation fence still
    /// rejects any late event it emits.
    func awaitStreamTermination() async

    /// Complete one auth gate before touching the network: a single-flight token
    /// refresh when the stored token is near expiry. Throws when the refresh is
    /// rejected (the credentials are gone); the resync then aborts cleanly and
    /// the coordinator's `authRequired` presentation stands, with no error modal.
    func gateAuthIfNeeded(generation: Int) async throws

    /// Surface an edge authentication wall through the chat's actionable inline
    /// error lane. Unlike a credential rejection, this does not latch re-auth.
    func presentResyncAuthWall(_ error: AuthError)

    /// Snapshot the full conversation/thread list with full-replacement
    /// semantics, so deletions while backgrounded converge on resume.
    func applyListSnapshot() async -> Bool

    /// Snapshot the selected conversation's messages and `active_turns`, merging
    /// around the live send session and tail-attaching to any running turn the
    /// server reports.
    func applyMessagesSnapshot(conversationID: String) async

    /// Start the coordinator's permanent reconnect loops. Called concurrently
    /// with the HTTP snapshots so the UI paints immediately without waiting on
    /// SSE headers; the loops' own on-connect catch-up closes the window between
    /// snapshot start and stream connect.
    func restartStreams()

    /// Publish the reconciliation phase so the indicator shows `.syncing` for the
    /// duration of the resync.
    func resyncPhaseDidStart()
    func resyncPhaseDidFinish()
}

extension ResyncHost {
    var resyncIncludesListSnapshot: Bool { true }
}

/// Drives foreground and recovery reconciliation as one coalesced, cancellable
/// unit of work owned by ``ChatViewModel``.
///
/// Ordering:
/// 1. Generation is already bumped by the trigger; the resync captures it.
/// 2. Await bounded termination of the old follow/activity consumer tasks torn
///    down on background (§4.3) so old and new consumers never overlap.
/// 3. Auth gate: single-flight refresh if near expiry. A terminal rejection
///    aborts cleanly; transient/auth-wall failures restart the permanent loops
///    so backoff resumes.
/// 4. Concurrently start the coordinator's permanent stream loops
///    (`restartStreams()`) AND fetch the authoritative HTTP snapshots
///    (`listSnapshot` + `messagesSnapshot`, skipping whichever the host omits).
///    HTTP paints the UI immediately even if SSE headers stall, and the loops'
///    on-connect catch-up reconciles anything committed between snapshot start
///    and stream connect.
///
/// Coalescing: a resync request that arrives while one is running joins the
/// in-flight task instead of starting a second, or schedules a follow-up pass
/// when the host's target (generations or selection) changed. Calling
/// ``cancelInFlight()`` clears `currentTask` synchronously so an immediate
/// foreground after background starts a fresh resync rather than joining the
/// cancelled task.
@MainActor
final class ResyncOrchestrator {
    private weak var host: ResyncHost?
    // Cancelled from the owning view model's nonisolated `deinit` as well as on
    // background/hide, so this is `nonisolated(unsafe)`. `cancelInFlight()`
    // clears `currentTask` synchronously and `request()`'s completion checks
    // `currentTaskToken` so a cancelling task's unwind can never clobber a newer
    // task.
    nonisolated(unsafe) private var currentTask: Task<Void, Never>?
    private var currentTaskToken: UUID?

    private let overallDeadlineSeconds: Double
    private let breadcrumb: ChatSyncBreadcrumb?

    private var runningTarget: ResyncTarget?
    private var pendingSupersede = false
    private var currentAttempt = 0
    private var restartedTargetInCurrentRun: ResyncTarget?
    private var lastEnteredResyncStep: String?
    private var activeResyncSteps: [String] = []
    private var activeRunID: UUID?

    init(
        host: ResyncHost,
        overallDeadlineSeconds: Double = 35,
        breadcrumb: ChatSyncBreadcrumb? = nil
    ) {
        self.host = host
        self.overallDeadlineSeconds = overallDeadlineSeconds
        self.breadcrumb = breadcrumb
    }

    private struct ResyncTarget: Equatable {
        let follow: Int
        let activity: Int
        let selectedConversationID: String?

        @MainActor
        init(host: ResyncHost) {
            follow = host.resyncFollowGeneration
            activity = host.resyncActivityGeneration
            selectedConversationID = host.resyncSelectedConversationID
        }
    }

    /// Start a resync, or join the one already running. Returns the driving task
    /// so callers (and tests) can await completion. When a request joins an
    /// in-flight resync whose target no longer matches (generations bumped or the
    /// selection changed), it is remembered as superseding so a fresh pass covers
    /// the new target once the stale attempt unwinds.
    @discardableResult
    func request(trigger: SyncCoordinator.RestartReason = .initial) -> Task<Void, Never> {
        if let currentTask {
            if let host, runningTarget != nil, ResyncTarget(host: host) != runningTarget {
                pendingSupersede = true
            }
            return currentTask
        }
        let token = UUID()
        currentTaskToken = token
        let task = Task { [weak self] in
            await self?.run(trigger: trigger)
            guard let self, self.currentTaskToken == token else {
                return
            }
            self.currentTask = nil
            self.currentTaskToken = nil
        }
        currentTask = task
        return task
    }

    /// Cancel the in-flight resync and detach it synchronously so an immediate
    /// foreground resume starts a fresh resync instead of joining the cancelled
    /// task. Safe to call from `deinit` (nonisolated) as well as from `@MainActor`.
    nonisolated func cancelInFlight() {
        let task = currentTask
        currentTask = nil
        task?.cancel()
    }

    private func run(trigger: SyncCoordinator.RestartReason) async {
        guard let host else {
            return
        }
        let startedAt = Date()
        var terminalOutcome = RunOutcome.aborted
        let runID = UUID()
        activeRunID = runID
        currentAttempt = 0
        restartedTargetInCurrentRun = nil
        lastEnteredResyncStep = nil
        activeResyncSteps.removeAll()
        breadcrumb?("Chat.resync", ["phase": "start", "trigger": trigger.rawValue])
        host.resyncPhaseDidStart()
        defer {
            if activeRunID == runID {
                activeRunID = nil
                runningTarget = nil
                host.resyncPhaseDidFinish()
            }
            breadcrumb?(
                "Chat.resync",
                [
                    "phase": "finish",
                    "outcome": terminalOutcome.rawValue,
                    "duration_seconds": String(format: "%.3f", max(0, Date().timeIntervalSince(startedAt))),
                ]
            )
        }

        let race = RunRace()
        let workTask = Task { [weak self, weak host] in
            guard let self, let host else {
                race.resolve(.cancelled)
                return
            }
            let result = await self.runToCompletion(host: host, runID: runID)
            race.resolve(.completed(result))
        }
        let deadlineSeconds = overallDeadlineSeconds
        let deadlineTask = Task {
            do {
                try await Task.sleep(for: .seconds(deadlineSeconds))
            } catch {
                return
            }
            race.resolve(.deadline)
        }
        let resolution = await withTaskCancellationHandler {
            await race.wait()
        } onCancel: {
            Task { @MainActor in
                race.resolve(.cancelled)
            }
        }
        workTask.cancel()
        deadlineTask.cancel()

        switch resolution {
        case let .completed(outcome):
            terminalOutcome = outcome
        case .deadline:
            terminalOutcome = .degraded
            let stuckStep = activeResyncSteps.isEmpty
                ? (lastEnteredResyncStep ?? "unknown")
                : activeResyncSteps.joined(separator: ",")
            let currentTarget = ResyncTarget(host: host)
            if restartedTargetInCurrentRun != currentTarget {
                restartStreams(host: host, attempt: max(currentAttempt, 1), runID: runID)
                restartedTargetInCurrentRun = currentTarget
            }
            breadcrumb?(
                "Chat.resyncStuck",
                ["last_step": stuckStep]
            )
        case .cancelled:
            terminalOutcome = .aborted
        }
    }

    private func runToCompletion(host: ResyncHost, runID: UUID) async -> RunOutcome {
        while true {
            guard !Task.isCancelled, activeRunID == runID else {
                return .aborted
            }
            pendingSupersede = false
            currentAttempt += 1
            runningTarget = ResyncTarget(host: host)
            let outcome = await attemptResync(host: host, attempt: currentAttempt, runID: runID)
            guard !Task.isCancelled, activeRunID == runID else {
                return .aborted
            }
            switch outcome {
            case .completed:
                if pendingSupersede {
                    continue
                }
                return .completed
            case .aborted:
                if pendingSupersede {
                    continue
                }
                return .aborted
            case .superseded:
                continue
            }
        }
    }

    private enum RunResolution {
        case completed(RunOutcome)
        case deadline
        case cancelled
    }

    @MainActor
    private final class RunRace {
        private var resolution: RunResolution?
        private var continuation: CheckedContinuation<RunResolution, Never>?

        func wait() async -> RunResolution {
            if let resolution {
                return resolution
            }
            return await withCheckedContinuation { continuation in
                self.continuation = continuation
            }
        }

        func resolve(_ resolution: RunResolution) {
            guard self.resolution == nil else {
                return
            }
            self.resolution = resolution
            continuation?.resume(returning: resolution)
            continuation = nil
        }
    }

    private enum RunOutcome: String {
        case completed
        case aborted
        case degraded
    }

    private enum ResyncOutcome {
        case completed
        case aborted
        case superseded
    }

    private struct ResyncGenerations {
        let follow: Int
        let activity: Int
    }

    private func generationsStillCurrent(
        _ generations: ResyncGenerations,
        host: ResyncHost
    ) -> Bool {
        host.resyncFollowGeneration == generations.follow
            && host.resyncActivityGeneration == generations.activity
    }

    private func attemptResync(host: ResyncHost, attempt: Int, runID: UUID) async -> ResyncOutcome {
        activeResyncSteps.removeAll()
        restartedTargetInCurrentRun = nil
        let generations = ResyncGenerations(
            follow: host.resyncFollowGeneration,
            activity: host.resyncActivityGeneration
        )

        // Step 1: await bounded termination of old stream consumer tasks (§4.3).
        reportStep("awaitTermination", edge: "enter", attempt: attempt, runID: runID)
        await host.awaitStreamTermination()
        guard activeRunID == runID, !Task.isCancelled else {
            return .aborted
        }
        reportStep("awaitTermination", edge: "exit", attempt: attempt, runID: runID)

        // Step 2: auth gate — single-flight near-expiry refresh.
        reportStep("gateAuth", edge: "enter", attempt: attempt, runID: runID)
        do {
            try await host.gateAuthIfNeeded(generation: generations.follow)
            guard activeRunID == runID, !Task.isCancelled else {
                return .aborted
            }
            reportStep("gateAuth", edge: "exit", attempt: attempt, runID: runID)
        } catch let error as AuthError {
            guard activeRunID == runID else {
                return .aborted
            }
            reportStep("gateAuth", edge: "exit", attempt: attempt, runID: runID)
            switch error {
            case .authWall:
                host.presentResyncAuthWall(error)
                if generationsStillCurrent(generations, host: host) {
                    restartStreams(host: host, attempt: attempt, runID: runID)
                    restartedTargetInCurrentRun = ResyncTarget(host: host)
                }
                return .aborted
            case .transient:
                if generationsStillCurrent(generations, host: host) {
                    restartStreams(host: host, attempt: attempt, runID: runID)
                    restartedTargetInCurrentRun = ResyncTarget(host: host)
                }
                return .aborted
            case .authRejected, .noCredentials, .invalidServerURL, .exchangeFailed:
                return .aborted
            }
        } catch {
            guard activeRunID == runID else {
                return .aborted
            }
            reportStep("gateAuth", edge: "exit", attempt: attempt, runID: runID)
            if generationsStillCurrent(generations, host: host) {
                restartStreams(host: host, attempt: attempt, runID: runID)
                restartedTargetInCurrentRun = ResyncTarget(host: host)
            }
            return .aborted
        }

        guard !Task.isCancelled, generationsStillCurrent(generations, host: host) else {
            return .aborted
        }

        let selectedConversationID = host.resyncSelectedConversationID

        // Step 3: start the permanent reconnect loops AND fetch authoritative HTTP
        // snapshots concurrently so the UI paints immediately without waiting on
        // SSE headers. On-connect catch-up in SyncCoordinator closes any gap
        // between snapshot start and stream connect.
        let handoffTarget = ResyncTarget(host: host)
        restartStreams(host: host, attempt: attempt, runID: runID)
        restartedTargetInCurrentRun = handoffTarget

        async let listSnapshotTask: Void = runListSnapshotStep(
            host: host,
            attempt: attempt,
            runID: runID
        )
        async let messagesSnapshotTask: Void = runMessagesSnapshotStep(
            host: host,
            selectedConversationID: selectedConversationID,
            attempt: attempt,
            runID: runID
        )
        _ = await (listSnapshotTask, messagesSnapshotTask)
        guard activeRunID == runID else {
            return .aborted
        }

        if host.resyncSelectedConversationID != selectedConversationID {
            return .superseded
        }
        guard !Task.isCancelled, generationsStillCurrent(generations, host: host) else {
            return .aborted
        }
        return .completed
    }

    private func runListSnapshotStep(host: ResyncHost, attempt: Int, runID: UUID) async {
        guard host.resyncIncludesListSnapshot else {
            return
        }
        reportStep("listSnapshot", edge: "enter", attempt: attempt, runID: runID)
        _ = await host.applyListSnapshot()
        reportStep("listSnapshot", edge: "exit", attempt: attempt, runID: runID)
    }

    private func runMessagesSnapshotStep(
        host: ResyncHost,
        selectedConversationID: String?,
        attempt: Int,
        runID: UUID
    ) async {
        guard let selectedConversationID else {
            return
        }
        reportStep("messagesSnapshot", edge: "enter", attempt: attempt, runID: runID)
        await host.applyMessagesSnapshot(conversationID: selectedConversationID)
        reportStep("messagesSnapshot", edge: "exit", attempt: attempt, runID: runID)
    }

    private func reportStep(_ step: String, edge: String, attempt: Int, runID: UUID) {
        guard activeRunID == runID else {
            return
        }
        if edge == "enter" {
            lastEnteredResyncStep = step
            if !activeResyncSteps.contains(step) {
                activeResyncSteps.append(step)
            }
        } else if edge == "exit" {
            activeResyncSteps.removeAll { $0 == step }
        }
        breadcrumb?(
            "Chat.resyncStep",
            [
                "step": step,
                "edge": edge,
                "attempt": String(attempt),
            ]
        )
    }

    private func restartStreams(host: ResyncHost, attempt: Int, runID: UUID) {
        guard activeRunID == runID else {
            return
        }
        reportStep("handoff", edge: "enter", attempt: attempt, runID: runID)
        host.restartStreams()
        reportStep("handoff", edge: "exit", attempt: attempt, runID: runID)
    }
}
