import Foundation
import Observation

/// A message the server has not confirmed receiving yet, kept until it does.
struct QueuedSend: Codable, Equatable, Identifiable {
    enum Request: Codable, Equatable {
        /// The next turn of a conversation.
        case turn(HomeThreadReply)
        /// A message sent from Home, which starts a thread.
        case homeThread(HomeThreadStart)
    }

    let request: Request
    let queuedAt: Date
    /// Why this message will not be sent until the user asks again: the server
    /// refused it, or the session it was written in ended.
    var failure: String?

    /// The turn id every attempt is sent under, so the server starts it once.
    var id: String {
        switch request {
        case let .turn(turn): turn.turnID
        case let .homeThread(start): start.turnID
        }
    }

    /// The conversation it goes to. Nil when sending it creates one.
    var conversationID: String? {
        switch request {
        case let .turn(turn): turn.conversationID
        case .homeThread: nil
        }
    }

    var preview: String {
        let prompt = switch request {
        case let .turn(turn): turn.prompt
        case let .homeThread(start): start.prompt ?? ""
        }
        return prompt.isEmpty ? "Attachment" : prompt
    }
}

/// Messages written without a working connection. They are saved to disk, so
/// they survive the app being closed, and sent in order while the app is open
/// and the server can be reached.
///
/// Sending twice is safe: the server starts a turn id only once, and answers a
/// repeat with the turn it already has.
@MainActor
@Observable
final class SendOutbox {
    static let shared = SendOutbox(fileURL: SendOutbox.defaultFileURL)

    enum Delivery {
        case turn(HomeThreadReply, ChatTurnStart)
        case homeThread(ChatStartThreadResult)
    }

    private struct Observer {
        weak var owner: AnyObject?
        let deliver: (Delivery) -> Void
    }

    private enum Outcome {
        case delivered(Delivery)
        /// The conversation is still answering an earlier message.
        case conversationBusy
        /// Nothing else would get through either.
        case unavailable
        case refused(Error)
    }

    private(set) var entries: [QueuedSend] = []
    /// The message being sent right now.
    private(set) var sendingID: String?
    private(set) var isOffline = false

    @ObservationIgnored private let fileURL: URL?
    @ObservationIgnored private let pathMonitor: PathMonitoring
    @ObservationIgnored private let errorReporter: ErrorReporter
    @ObservationIgnored private let initialRetryDelaySeconds: Double
    @ObservationIgnored private let maxRetryDelaySeconds: Double
    @ObservationIgnored private var authManager: AuthManager?
    @ObservationIgnored private var observers: [Observer] = []
    @ObservationIgnored private var retryTask: Task<Void, Never>?
    @ObservationIgnored private var retryDelaySeconds: Double
    @ObservationIgnored private var isFlushing = false
    @ObservationIgnored private var flushRequestedAgain = false
    @ObservationIgnored private var hasLoaded = false

    init(
        fileURL: URL?,
        pathMonitor: PathMonitoring? = nil,
        errorReporter: ErrorReporter = .shared,
        initialRetryDelaySeconds: Double = 2,
        maxRetryDelaySeconds: Double = 30
    ) {
        self.fileURL = fileURL
        self.pathMonitor = pathMonitor ?? NetworkPathMonitor()
        self.errorReporter = errorReporter
        self.initialRetryDelaySeconds = initialRetryDelaySeconds
        self.maxRetryDelaySeconds = maxRetryDelaySeconds
        retryDelaySeconds = initialRetryDelaySeconds
    }

    static var defaultFileURL: URL? {
        FileManager.default
            .urls(for: .applicationSupportDirectory, in: .userDomainMask)
            .first?
            .appendingPathComponent("SendOutbox.json")
    }

    /// Load what an earlier launch left and begin sending it.
    func start(authManager: AuthManager) {
        guard self.authManager == nil else {
            return
        }
        self.authManager = authManager
        loadIfNeeded()
        pathMonitor.onChange = { [weak self] satisfied in
            self?.isOffline = !satisfied
            if satisfied {
                self?.flushNow()
            }
        }
        pathMonitor.start()
        authManager.addAuthStateObserver { [weak self] signal in
            guard let self else {
                return
            }
            switch signal {
            case .ok:
                // A send can itself refresh the token. Answering that with
                // another attempt would skip the retry delay.
                if !isFlushing {
                    flushNow()
                }
            case .authRequired:
                holdForNewSession()
            case .refreshing:
                break
            }
        }
    }

    // MARK: - Queueing

    /// Whether a message to `conversationID` should be queued rather than sent
    /// directly: there is no connection, or an earlier one is still waiting and
    /// this one must not overtake it.
    func shouldQueue(conversationID: String?) -> Bool {
        isOffline || entries.contains {
            $0.failure == nil && $0.conversationID != nil && $0.conversationID == conversationID
        }
    }

    func enqueue(_ request: QueuedSend.Request) {
        loadIfNeeded()
        let entry = QueuedSend(request: request, queuedAt: Date())
        guard !entries.contains(where: { $0.id == entry.id }) else {
            return
        }
        entries.append(entry)
        save()
        breadcrumb("queued", entry)
        // An attempt costs nothing when there really is no connection, and the
        // path monitor can be wrong about that.
        flushNow()
    }

    func remove(_ id: String) {
        // A message already on its way can no longer be taken back.
        guard id != sendingID else {
            return
        }
        entries.removeAll { $0.id == id }
        save()
    }

    func retry(_ id: String) {
        guard let index = entries.firstIndex(where: { $0.id == id }) else {
            return
        }
        entries[index].failure = nil
        save()
        flushNow()
    }

    /// Forget everything, as when the user signs out: what they wrote must not
    /// be sent by whoever signs in next.
    func clear() {
        retryTask?.cancel()
        retryTask = nil
        entries = []
        save()
    }

    /// The session ended without the user signing out. Whoever signs in again
    /// may be someone else, so nothing goes out until they say so.
    private func holdForNewSession() {
        guard entries.contains(where: { $0.failure == nil }) else {
            return
        }
        for index in entries.indices where entries[index].failure == nil {
            entries[index].failure = "Your session ended before this was sent."
        }
        save()
    }

    // MARK: - Sending

    /// Call `deliver` for each message that gets through, while `owner` lives.
    func observeDeliveries(owner: AnyObject, _ deliver: @escaping (Delivery) -> Void) {
        observers.removeAll { $0.owner == nil }
        observers.append(Observer(owner: owner, deliver: deliver))
    }

    /// Try now rather than when the next retry is due.
    func flushNow() {
        retryDelaySeconds = initialRetryDelaySeconds
        flush()
    }

    private func flush() {
        retryTask?.cancel()
        retryTask = nil
        loadIfNeeded()
        guard !isFlushing else {
            flushRequestedAgain = true
            return
        }
        guard canSend, hasSendableEntries else {
            return
        }
        isFlushing = true
        Task {
            repeat {
                flushRequestedAgain = false
                await sendEntriesOnce()
            } while flushRequestedAgain && canSend && hasSendableEntries
            isFlushing = false
            scheduleRetry()
        }
    }

    private var canSend: Bool {
        guard let authManager else {
            return false
        }
        return authManager.isAuthenticated && !authManager.authRequired
    }

    private var hasSendableEntries: Bool {
        entries.contains { $0.failure == nil }
    }

    private func scheduleRetry() {
        guard canSend, hasSendableEntries else {
            return
        }
        let delay = retryDelaySeconds
        retryDelaySeconds = min(delay * 2, maxRetryDelaySeconds)
        retryTask = Task { [weak self] in
            try? await Task.sleep(for: .seconds(delay))
            guard !Task.isCancelled else {
                return
            }
            self?.flush()
        }
    }

    private func sendEntriesOnce() async {
        // One turn at a time per conversation: the server refuses a second
        // while the first runs.
        var busyConversations: Set<String> = []
        for entry in entries where entry.failure == nil {
            guard canSend, entries.contains(where: { $0.id == entry.id && $0.failure == nil }) else {
                continue
            }
            if let conversationID = entry.conversationID, busyConversations.contains(conversationID) {
                continue
            }
            sendingID = entry.id
            let outcome = await send(entry)
            sendingID = nil
            switch outcome {
            case let .delivered(delivery):
                entries.removeAll { $0.id == entry.id }
                save()
                retryDelaySeconds = initialRetryDelaySeconds
                breadcrumb("delivered", entry)
                if let conversationID = entry.conversationID {
                    busyConversations.insert(conversationID)
                }
                for observer in observers where observer.owner != nil {
                    observer.deliver(delivery)
                }
            case .conversationBusy:
                if let conversationID = entry.conversationID {
                    busyConversations.insert(conversationID)
                }
            case .unavailable:
                return
            case let .refused(error):
                errorReporter.report(error, component: "Chat.sendOutbox")
                if let index = entries.firstIndex(where: { $0.id == entry.id }) {
                    entries[index].failure = error.localizedDescription
                    save()
                }
            }
        }
    }

    private func send(_ entry: QueuedSend) async -> Outcome {
        guard let authManager else {
            return .unavailable
        }
        let apiClient = ChatAPIClient(authManager: authManager)
        let authEpoch = authManager.authEpoch
        do {
            switch entry.request {
            case let .turn(turn):
                let started = try await apiClient.startTurn(
                    turnID: turn.turnID,
                    prompt: turn.prompt,
                    conversationID: turn.conversationID,
                    profileID: turn.profileID,
                    attachments: turn.attachments,
                    modelTier: turn.modelTier
                )
                return .delivered(.turn(turn, started))
            case let .homeThread(start):
                return .delivered(.homeThread(try await apiClient.startHomeThread(start)))
            }
        } catch ChatAPIError.turnAlreadyRunning {
            return .conversationBusy
        } catch {
            if ChatErrorClassifier.isAuthTerminal(error) || Self.isWorthRetrying(error) {
                return .unavailable
            }
            if let status = ChatErrorClassifier.serverStatusCode(error), status == 401 || status == 403 {
                let sessionEnded = await authManager.sessionEndedAfterRejection(
                    ownerEpoch: authEpoch,
                    rejectedAccessToken: nil
                )
                // The gateway answers 401 while the backend restarts; a 403 with
                // good credentials is a refusal.
                return sessionEnded || status == 401 ? .unavailable : .refused(error)
            }
            return .refused(error)
        }
    }

    /// A failure that says the request never got a usable answer, so the
    /// message is worth keeping and sending again.
    static func isConnectivityFailure(_ error: Error) -> Bool {
        if let error = error as? URLError {
            return ChatViewModel.mayHaveLostResponse(error)
        }
        // An expired token cannot be refreshed without a connection.
        if case AuthError.transient = error {
            return true
        }
        return false
    }

    private static func isWorthRetrying(_ error: Error) -> Bool {
        if isConnectivityFailure(error) || error is URLError || error is CancellationError
            || ChatErrorClassifier.isAuthWall(error)
        {
            return true
        }
        guard let status = ChatErrorClassifier.serverStatusCode(error) else {
            return false
        }
        return status >= 500 || status == 408 || status == 429
    }

    // MARK: - Storage

    private func loadIfNeeded() {
        guard !hasLoaded else {
            return
        }
        guard let fileURL, FileManager.default.fileExists(atPath: fileURL.path) else {
            hasLoaded = true
            return
        }
        let data: Data
        do {
            data = try Data(contentsOf: fileURL)
        } catch {
            // Unreadable until the phone is first unlocked. Leave the file be and
            // look again at the next flush.
            errorReporter.report(error, component: "Chat.sendOutboxLoad")
            return
        }
        hasLoaded = true
        do {
            let queuedSinceLaunch = Set(entries.map(\.id))
            let saved = try JSONDecoder().decode([QueuedSend].self, from: data)
            entries = saved.filter { !queuedSinceLaunch.contains($0.id) } + entries
        } catch {
            errorReporter.report(error, component: "Chat.sendOutboxLoad")
        }
    }

    private func save() {
        guard let fileURL else {
            return
        }
        do {
            try FileManager.default.createDirectory(
                at: fileURL.deletingLastPathComponent(),
                withIntermediateDirectories: true
            )
            try JSONEncoder().encode(entries).write(
                to: fileURL,
                options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication]
            )
        } catch {
            // Still held in memory, so it is sent if the app stays open.
            errorReporter.report(error, component: "Chat.sendOutboxSave")
        }
    }

    private func breadcrumb(_ step: String, _ entry: QueuedSend) {
        errorReporter.report(
            message: "iOS chat sync breadcrumb",
            component: "Chat.sendOutbox",
            errorType: .component,
            extraData: ["step": step, "turn_id": entry.id, "queued_count": String(entries.count)],
            bypassDedupe: true
        )
    }
}
