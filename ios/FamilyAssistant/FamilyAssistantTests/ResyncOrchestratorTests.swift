import XCTest

@testable import FamilyAssistant

@MainActor
final class ResyncOrchestratorTests: XCTestCase {
    // MARK: - Coalescing, auth gate, snapshot fencing

    func testSnapshotsAppliedAndStreamsRestartedWhenGenerationAndSelectionMatch() async {
        let host = FakeResyncHost(generation: 3, selectedConversationID: "conv-1")
        let orchestrator = ResyncOrchestrator(host: host)

        await orchestrator.request().value

        XCTAssertEqual(host.authGateCount, 1)
        XCTAssertEqual(host.listSnapshotCount, 1)
        XCTAssertEqual(host.messagesSnapshotConversationIDs, ["conv-1"])
        XCTAssertEqual(host.restartStreamsCount, 1)
        XCTAssertEqual(host.phaseStartCount, 1)
        XCTAssertEqual(host.phaseFinishCount, 1)
    }

    func testHappyPathEmitsEnterAndExitBreadcrumbsForSimplifiedSteps() async {
        let host = FakeResyncHost(generation: 1, selectedConversationID: "conv-1")
        var steps: [String] = []
        let orchestrator = ResyncOrchestrator(
            host: host,
            breadcrumb: { component, extraData in
                guard component == "Chat.resyncStep",
                      let step = extraData["step"],
                      let edge = extraData["edge"],
                      let attempt = extraData["attempt"]
                else {
                    return
                }
                steps.append("\(step):\(edge):\(attempt)")
            }
        )

        await orchestrator.request().value

        XCTAssertEqual(steps.prefix(6), [
            "awaitTermination:enter:1", "awaitTermination:exit:1",
            "gateAuth:enter:1", "gateAuth:exit:1",
            "handoff:enter:1", "handoff:exit:1",
        ])
        XCTAssertEqual(
            Set(steps.dropFirst(6)),
            [
                "listSnapshot:enter:1", "listSnapshot:exit:1",
                "messagesSnapshot:enter:1", "messagesSnapshot:exit:1",
            ]
        )
        XCTAssertEqual(steps.count, 10)
    }

    func testRestartStreamsRunsBeforeAndConcurrentlyWithSnapshots() async {
        let host = FakeResyncHost(generation: 1, selectedConversationID: "conv-1")
        let listGate = AsyncGate()
        host.onListSnapshotAsync = { _ in
            await listGate.wait()
        }
        let orchestrator = ResyncOrchestrator(host: host)

        let task = orchestrator.request()
        try? await waitUntil {
            host.restartStreamsCount == 1
                && host.listSnapshotCount == 1
                && host.messagesSnapshotConversationIDs == ["conv-1"]
        }
        XCTAssertEqual(
            host.stepLog.prefix(3),
            ["awaitTermination", "gateAuth", "restartStreams"],
            "Permanent stream loops start right after auth gate so SSE reconnect overlaps with HTTP snapshots."
        )
        XCTAssertEqual(
            host.messagesSnapshotConversationIDs,
            ["conv-1"],
            "Messages snapshot completes immediately even while listSnapshot is slow and SSE is connecting."
        )

        listGate.open()
        await task.value
        XCTAssertEqual(host.restartStreamsCount, 1)
    }

    func testResyncSkipsListSnapshotWhenHostExcludesListSnapshot() async {
        let host = FakeResyncHost(generation: 1, selectedConversationID: "conv-pushed")
        host.includesListSnapshot = false
        let orchestrator = ResyncOrchestrator(host: host)

        await orchestrator.request().value

        XCTAssertEqual(host.listSnapshotCount, 0)
        XCTAssertEqual(host.messagesSnapshotConversationIDs, ["conv-pushed"])
        XCTAssertEqual(host.restartStreamsCount, 1)
    }

    func testResyncSkipsMessagesSnapshotWhenSelectedConversationIsNil() async {
        // Models Home covered by a pushed conversation: list snapshot and activity
        // stream still run, while Home's own message snapshot is skipped.
        let host = FakeResyncHost(generation: 1, selectedConversationID: nil)
        let orchestrator = ResyncOrchestrator(host: host)

        await orchestrator.request().value

        XCTAssertEqual(host.listSnapshotCount, 1)
        XCTAssertTrue(host.messagesSnapshotConversationIDs.isEmpty)
        XCTAssertEqual(host.restartStreamsCount, 1)
    }

    func testConversationSwitchMidResyncSupersedesAndTargetsNewSelection() async {
        let host = FakeResyncHost(generation: 1, selectedConversationID: "conv-a")
        host.onListSnapshot = { host in
            if host.listSnapshotCount == 1 {
                host.selectedConversationID = "conv-b"
            }
        }
        let orchestrator = ResyncOrchestrator(host: host)

        await orchestrator.request().value

        XCTAssertEqual(
            host.messagesSnapshotConversationIDs.last,
            "conv-b",
            "The re-run must snapshot the NEW conversation, never leave the old one active."
        )
        XCTAssertEqual(
            host.restartStreamsCount, 2,
            "Streams restart once for the initial attempt and once for the superseding selection."
        )
        XCTAssertEqual(host.phaseFinishCount, 1, "The syncing phase spans both attempts, closed once.")
    }

    func testGenerationBumpDuringAuthGateAbortsBeforeStreamsAndSnapshots() async {
        let host = FakeResyncHost(generation: 5, selectedConversationID: "conv-x")
        host.onAuthGate = { $0.generation = 6 }
        let orchestrator = ResyncOrchestrator(host: host)

        await orchestrator.request().value

        XCTAssertEqual(host.listSnapshotCount, 0)
        XCTAssertTrue(host.messagesSnapshotConversationIDs.isEmpty)
        XCTAssertEqual(host.restartStreamsCount, 0)
        XCTAssertEqual(host.phaseFinishCount, 1, "The syncing phase is always closed out.")
    }

    func testAuthRejectedMidResyncAbortsCleanlyWithoutRestartingStreams() async {
        let host = FakeResyncHost(generation: 1, selectedConversationID: "conv-1")
        host.authGateError = AuthError.authRejected
        let orchestrator = ResyncOrchestrator(host: host)

        await orchestrator.request().value

        XCTAssertEqual(host.authGateCount, 1)
        XCTAssertEqual(host.listSnapshotCount, 0, "A rejected auth gate aborts before any snapshot.")
        XCTAssertTrue(host.messagesSnapshotConversationIDs.isEmpty)
        XCTAssertEqual(host.restartStreamsCount, 0)
        XCTAssertEqual(host.phaseFinishCount, 1, "The syncing phase is still closed out on abort.")
    }

    func testTransientAuthFailureMidResyncRestartsStreams() async {
        let host = FakeResyncHost(generation: 1, selectedConversationID: "conv-1")
        host.authGateError = AuthError.transient(underlying: URLError(.networkConnectionLost))
        let orchestrator = ResyncOrchestrator(host: host)

        await orchestrator.request().value

        XCTAssertEqual(host.authGateCount, 1)
        XCTAssertEqual(host.listSnapshotCount, 0, "The transient gate failure aborts before any snapshot.")
        XCTAssertEqual(
            host.restartStreamsCount, 1,
            "The reconnect loops must be restarted so backoff/retry resumes."
        )
        XCTAssertEqual(host.phaseFinishCount, 1)
    }

    func testAuthWallMidResyncRestartsStreams() async {
        let host = FakeResyncHost(generation: 1, selectedConversationID: "conv-1")
        host.authGateError = AuthError.authWall
        let orchestrator = ResyncOrchestrator(host: host)

        await orchestrator.request().value

        XCTAssertEqual(host.authGateCount, 1)
        XCTAssertEqual(host.listSnapshotCount, 0)
        XCTAssertEqual(host.restartStreamsCount, 1)
        XCTAssertEqual(host.presentedAuthWallCount, 1)
        XCTAssertEqual(host.phaseFinishCount, 1)
    }

    func testNonAuthGateFailureRestartsStreams() async {
        let host = FakeResyncHost(generation: 1, selectedConversationID: "conv-1")
        host.authGateError = FakeAuthError.rejected
        let orchestrator = ResyncOrchestrator(host: host)

        await orchestrator.request().value

        XCTAssertEqual(host.restartStreamsCount, 1)
        XCTAssertEqual(host.listSnapshotCount, 0)
    }

    func testTransientAuthFailureAfterBackgroundBumpDoesNotRestartStreams() async {
        let host = FakeResyncHost(generation: 1, selectedConversationID: "conv-1")
        host.authGateError = AuthError.transient(underlying: URLError(.networkConnectionLost))
        host.onAuthGate = { $0.generation += 1 }
        let orchestrator = ResyncOrchestrator(host: host)

        await orchestrator.request().value

        XCTAssertEqual(host.authGateCount, 1)
        XCTAssertEqual(
            host.restartStreamsCount, 0,
            "A background bump mid-gate must leave reconnection to the next foreground resync."
        )
    }

    func testNonAuthGateFailureAfterBackgroundBumpDoesNotRestartStreams() async {
        let host = FakeResyncHost(generation: 1, selectedConversationID: "conv-1")
        host.authGateError = FakeAuthError.rejected
        host.onAuthGate = { $0.generation += 1 }
        let orchestrator = ResyncOrchestrator(host: host)

        await orchestrator.request().value

        XCTAssertEqual(host.restartStreamsCount, 0)
    }

    func testSecondRequestWhileRunningCoalesces() async {
        let host = FakeResyncHost(generation: 1, selectedConversationID: "conv-1")
        let gate = AsyncGate()
        host.onListSnapshotAsync = { host in
            if host.listSnapshotCount == 1 {
                await gate.wait()
            }
        }
        let orchestrator = ResyncOrchestrator(host: host)

        let first = orchestrator.request()
        let second = orchestrator.request()

        gate.open()
        await first.value
        await second.value

        XCTAssertEqual(host.authGateCount, 1, "The joined request does no duplicate work.")
        XCTAssertEqual(host.listSnapshotCount, 1)
        XCTAssertEqual(host.restartStreamsCount, 1)
    }

    func testSupersedingRequestSchedulesFollowUpRunForNewGenerations() async {
        let host = FakeResyncHost(generation: 1, selectedConversationID: "conv-1")
        let firstSnapshotGate = AsyncGate()
        host.onListSnapshotAsync = { host in
            if host.listSnapshotCount == 1 {
                host.generation = 2
                await firstSnapshotGate.wait()
            }
        }
        let orchestrator = ResyncOrchestrator(host: host)

        let first = orchestrator.request()
        try? await waitUntil { host.listSnapshotCount == 1 }
        let second = orchestrator.request()
        firstSnapshotGate.open()
        await first.value
        await second.value

        XCTAssertGreaterThanOrEqual(
            host.authGateCount, 2,
            "The follow-up run is a full second pass, not a joined no-op."
        )
        XCTAssertEqual(
            host.messagesSnapshotConversationIDs.last, "conv-1",
            "The follow-up run snapshots the selection under the new generations."
        )
    }

    func testSameGenerationBurstStillCoalescesWithoutFollowUp() async {
        let host = FakeResyncHost(generation: 4, selectedConversationID: "conv-1")
        let gate = AsyncGate()
        host.onListSnapshotAsync = { host in
            if host.listSnapshotCount == 1 {
                await gate.wait()
            }
        }
        let orchestrator = ResyncOrchestrator(host: host)

        let first = orchestrator.request()
        try? await waitUntil { host.listSnapshotCount == 1 }
        let second = orchestrator.request()
        gate.open()
        await first.value
        await second.value

        XCTAssertEqual(host.authGateCount, 1, "A same-generation burst does the work exactly once.")
        XCTAssertEqual(host.restartStreamsCount, 1)
    }

    func testDeletionConvergesViaFullReplacementListSnapshot() async {
        let host = FakeResyncHost(generation: 1, selectedConversationID: nil)
        host.localConversationIDs = ["conv-kept", "conv-deleted"]
        host.serverConversationIDs = ["conv-kept"]
        let orchestrator = ResyncOrchestrator(host: host)

        await orchestrator.request().value

        XCTAssertEqual(
            host.localConversationIDs,
            ["conv-kept"],
            "A conversation absent from the server snapshot must disappear (full replacement)."
        )
    }

    // MARK: - Cancel race fix & background/foreground turnaround

    func testCancelInFlightClearsTaskSynchronouslySoImmediateForegroundStartsFreshResync() async throws {
        let host = FakeResyncHost(generation: 1, selectedConversationID: "conv-1")
        let firstGate = AsyncGate()
        let secondGate = AsyncGate()
        host.onListSnapshotAsync = { host in
            if host.listSnapshotCount == 1 {
                await firstGate.wait()
            } else if host.listSnapshotCount == 2 {
                await secondGate.wait()
            }
        }
        let orchestrator = ResyncOrchestrator(host: host)

        let cancelledTask = orchestrator.request(trigger: .foreground)
        try await waitUntil { host.listSnapshotCount == 1 }

        // Background cancels the in-flight resync, then foreground immediately
        // requests a fresh one before the cancelled task finishes unwinding.
        host.generation = 2
        orchestrator.cancelInFlight()
        let freshTask = orchestrator.request(trigger: .foreground)

        try await waitUntil { host.listSnapshotCount == 2 }
        XCTAssertEqual(
            host.authGateCount, 2,
            "Immediate foreground after cancelInFlight must start a fresh resync instead of joining the cancelled task."
        )

        // Let the cancelled task unwind while the fresh task is still running;
        // its cleanup must NOT clobber the newer task or clear the active phase.
        firstGate.open()
        await cancelledTask.value
        XCTAssertTrue(
            host.isResyncPhaseActive,
            "The cancelled task's defer must not finish the fresh run's syncing phase."
        )

        // A third request while the fresh task is still in flight must coalesce
        // onto the fresh task (proving the cancelled task did not nil currentTask).
        let coalescedTask = orchestrator.request(trigger: .foreground)
        secondGate.open()
        await freshTask.value
        await coalescedTask.value

        XCTAssertEqual(host.authGateCount, 2)
        XCTAssertFalse(host.isResyncPhaseActive)
    }

    // MARK: - Await old-consumer termination & overall deadline

    func testResyncAwaitsOldConsumerTerminationBeforeRestartingStreams() async {
        let host = FakeResyncHost(generation: 1, selectedConversationID: "conv-1")
        let orchestrator = ResyncOrchestrator(host: host)

        await orchestrator.request().value

        XCTAssertEqual(host.awaitTerminationCount, 1)
        let terminationIndex = host.stepLog.firstIndex(of: "awaitTermination")
        let restartIndex = host.stepLog.firstIndex(of: "restartStreams")
        XCTAssertNotNil(terminationIndex)
        XCTAssertNotNil(restartIndex)
        XCTAssertLessThan(
            terminationIndex ?? .max,
            restartIndex ?? .min,
            "Old-consumer termination must complete before new streams start."
        )
    }

    func testWedgedOldConsumerDoesNotHangResync() async {
        let host = FakeResyncHost(generation: 1, selectedConversationID: "conv-1")
        host.onAwaitTermination = {
            try? await Task.sleep(for: .milliseconds(20))
        }
        let orchestrator = ResyncOrchestrator(host: host)

        await orchestrator.request().value

        XCTAssertEqual(host.awaitTerminationCount, 1)
        XCTAssertEqual(host.restartStreamsCount, 1, "The resync still completes past a wedged old consumer.")
        XCTAssertEqual(host.listSnapshotCount, 1)
    }

    func testOverallDeadlineFinishesWedgedAuthGateAndRestartsStreams() async {
        let host = FakeResyncHost(generation: 1, selectedConversationID: "conv-1")
        let neverFinish = AsyncGate()
        host.onAuthGate = { _ in
            await neverFinish.wait()
        }
        var breadcrumbs: [(component: String, extraData: [String: String])] = []
        let orchestrator = ResyncOrchestrator(
            host: host,
            overallDeadlineSeconds: 0.05,
            breadcrumb: { component, extraData in
                breadcrumbs.append((component, extraData))
            }
        )

        await orchestrator.request().value
        neverFinish.open()

        XCTAssertEqual(host.phaseStartCount, 1)
        XCTAssertEqual(host.phaseFinishCount, 1)
        XCTAssertFalse(host.isResyncPhaseActive, "The deadline must clear the syncing phase.")
        XCTAssertEqual(host.restartStreamsCount, 1)
        XCTAssertTrue(
            breadcrumbs.contains {
                $0.component == "Chat.resyncStuck"
                    && $0.extraData["last_step"] == "gateAuth"
            }
        )
    }

    func testOverallDeadlineRestartsStreamsAfterGenerationChange() async {
        let host = FakeResyncHost(generation: 1, selectedConversationID: "conv-1")
        let neverFinish = AsyncGate()
        host.onAuthGate = { host in
            host.generation = 2
            await neverFinish.wait()
        }
        var breadcrumbs: [(component: String, extraData: [String: String])] = []
        let orchestrator = ResyncOrchestrator(
            host: host,
            overallDeadlineSeconds: 0.05,
            breadcrumb: { component, extraData in
                breadcrumbs.append((component, extraData))
            }
        )

        await orchestrator.request().value
        neverFinish.open()

        XCTAssertEqual(host.phaseFinishCount, 1)
        XCTAssertFalse(host.isResyncPhaseActive, "The deadline must still clear the syncing phase.")
        XCTAssertEqual(
            host.restartStreamsCount, 1,
            "Deadline recovery must serve the current target after a superseding generation change."
        )
        XCTAssertTrue(
            breadcrumbs.contains {
                $0.component == "Chat.resyncStuck"
                    && $0.extraData["last_step"] == "gateAuth"
            }
        )
    }

    func testMessagesSnapshotRunsConcurrentlyWithSlowListSnapshot() async {
        let host = FakeResyncHost(generation: 1, selectedConversationID: "conv-1")
        let listGate = AsyncGate()
        host.onListSnapshotAsync = { _ in
            await listGate.wait()
        }
        let orchestrator = ResyncOrchestrator(host: host)

        let task = orchestrator.request()
        try? await waitUntil {
            host.listSnapshotCount == 1 && host.messagesSnapshotConversationIDs == ["conv-1"]
        }
        XCTAssertEqual(
            host.messagesSnapshotConversationIDs,
            ["conv-1"],
            "messagesSnapshot must complete while listSnapshot is still in flight."
        )

        listGate.open()
        await task.value
        XCTAssertEqual(host.restartStreamsCount, 1)
    }

    func testDeadlineWhileListSnapshotRunningAfterMessagesFinishedReportsListSnapshot() async {
        let host = FakeResyncHost(generation: 1, selectedConversationID: "conv-1")
        let neverFinishList = AsyncGate()
        host.onListSnapshotAsync = { _ in
            await neverFinishList.wait()
        }
        var breadcrumbs: [(component: String, extraData: [String: String])] = []
        let orchestrator = ResyncOrchestrator(
            host: host,
            overallDeadlineSeconds: 0.05,
            breadcrumb: { component, extraData in
                breadcrumbs.append((component, extraData))
            }
        )

        await orchestrator.request().value
        neverFinishList.open()

        XCTAssertEqual(host.messagesSnapshotConversationIDs, ["conv-1"])
        XCTAssertTrue(
            breadcrumbs.contains {
                $0.component == "Chat.resyncStuck"
                    && $0.extraData["last_step"] == "listSnapshot"
            },
            "When messagesSnapshot already exited, the stuck step must name listSnapshot."
        )
    }

    func testOverallDeadlineAfterHandoffRestartsStreamsWhenGenerationsBumpedMidSnapshot() async throws {
        // P2 #2: streams were restarted at Step 3 for generation 1, then reachability
        // recovery bumped generations to 2 and requested a superseding resync while
        // the list snapshot hung. When the deadline fires, recovery MUST restart
        // streams for generation 2 rather than leaving the old loops fenced out.
        let host = FakeResyncHost(generation: 1, selectedConversationID: "conv-1")
        let snapshotEntered = AsyncGate()
        let neverFinishList = AsyncGate()
        host.onListSnapshotAsync = { _ in
            snapshotEntered.open()
            await neverFinishList.wait()
        }
        let orchestrator = ResyncOrchestrator(host: host, overallDeadlineSeconds: 0.08)

        let firstTask = orchestrator.request(trigger: .foreground)
        await snapshotEntered.wait()
        XCTAssertEqual(host.restartStreamsCount, 1)

        // Reachability recovery bumps channel generations and queues a supersede.
        host.generation = 2
        let supersedingTask = orchestrator.request(trigger: .reachabilityRecovery)

        await firstTask.value
        await supersedingTask.value
        neverFinishList.open()

        XCTAssertEqual(
            host.restartStreamsCount,
            2,
            "Deadline recovery must restart streams when generations changed after Step 3 handoff."
        )
        XCTAssertFalse(host.isResyncPhaseActive)
    }

    // MARK: - Helpers

    private func waitUntil(
        timeout: TimeInterval = 4,
        _ predicate: @escaping @MainActor () -> Bool
    ) async throws {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if predicate() {
                return
            }
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTFail("Timed out waiting for predicate")
    }
}

private enum FakeAuthError: Error {
    case rejected
}

@MainActor
private final class FakeResyncHost: ResyncHost {
    var generation: Int
    var selectedConversationID: String?
    var includesListSnapshot = true

    var authGateError: Error?
    var onAuthGate: ((FakeResyncHost) async -> Void)?
    private(set) var awaitTerminationCount = 0
    private(set) var authGateCount = 0
    private(set) var presentedAuthWallCount = 0
    private(set) var listSnapshotCount = 0
    private(set) var stepLog: [String] = []
    private(set) var messagesSnapshotConversationIDs: [String] = []
    private(set) var restartStreamsCount = 0
    private(set) var phaseStartCount = 0
    private(set) var phaseFinishCount = 0
    private(set) var isResyncPhaseActive = false

    var onAwaitTermination: (() async -> Void)?
    var onListSnapshot: ((FakeResyncHost) -> Void)?
    var onListSnapshotAsync: ((FakeResyncHost) async -> Void)?

    var localConversationIDs: [String] = []
    var serverConversationIDs: [String] = []
    var listSnapshotResults: [Bool] = []

    init(generation: Int, selectedConversationID: String?) {
        self.generation = generation
        self.selectedConversationID = selectedConversationID
    }

    var resyncFollowGeneration: Int { generation }
    var resyncActivityGeneration: Int { generation }
    var resyncSelectedConversationID: String? { selectedConversationID }
    var resyncIncludesListSnapshot: Bool { includesListSnapshot }

    func awaitStreamTermination() async {
        awaitTerminationCount += 1
        stepLog.append("awaitTermination")
        await onAwaitTermination?()
    }

    func gateAuthIfNeeded(generation _: Int) async throws {
        authGateCount += 1
        stepLog.append("gateAuth")
        await onAuthGate?(self)
        if let authGateError {
            throw authGateError
        }
    }

    func presentResyncAuthWall(_: AuthError) {
        presentedAuthWallCount += 1
    }

    func applyListSnapshot() async -> Bool {
        listSnapshotCount += 1
        stepLog.append("listSnapshot")
        onListSnapshot?(self)
        await onListSnapshotAsync?(self)
        let succeeded = listSnapshotResults.isEmpty ? true : listSnapshotResults.removeFirst()
        guard succeeded else {
            return false
        }
        localConversationIDs = serverConversationIDs
        return true
    }

    func applyMessagesSnapshot(conversationID: String) async {
        guard selectedConversationID == conversationID else {
            return
        }
        stepLog.append("messagesSnapshot")
        messagesSnapshotConversationIDs.append(conversationID)
    }

    func restartStreams() {
        restartStreamsCount += 1
        stepLog.append("restartStreams")
    }

    func resyncPhaseDidStart() {
        phaseStartCount += 1
        isResyncPhaseActive = true
    }

    func resyncPhaseDidFinish() {
        phaseFinishCount += 1
        isResyncPhaseActive = false
    }
}

/// A one-shot gate a test opens to release a held async step.
private final class AsyncGate: @unchecked Sendable {
    private let lock = NSLock()
    private var opened = false
    private var continuations: [CheckedContinuation<Void, Never>] = []

    func wait() async {
        await withCheckedContinuation { continuation in
            lock.lock()
            if opened {
                lock.unlock()
                continuation.resume()
                return
            }
            continuations.append(continuation)
            lock.unlock()
        }
    }

    func open() {
        lock.lock()
        opened = true
        let pending = continuations
        continuations.removeAll()
        lock.unlock()
        for continuation in pending {
            continuation.resume()
        }
    }
}
