import Foundation
import Observation
import os
import SwiftUI

@MainActor
@Observable
final class ChatViewModel {
    /// Where the model is shown. `standalone` is the conversation list with one
    /// conversation open, as when threads are off. With threads on, `home` is the
    /// landing stream and `pushed` is a conversation opened on top of it (a
    /// thread, or an ordinary conversation from "Earlier"). Neither of those
    /// keeps a conversation list or the restore-on-launch record: the thread
    /// switcher lists conversations, and the app always lands on Home.
    enum Role {
        case standalone
        case home
        case pushed
    }

    @ObservationIgnored let role: Role
    var conversations: [ChatConversationSummary] = []
    /// What the open conversation is, as the server reports it. Known only for
    /// `home` and `pushed`, whose loads ask for it.
    private(set) var conversationKind: ChatConversationKind? {
        didSet { readPositionMayHaveChanged() }
    }
    /// The open thread's card, when the open conversation is a thread.
    private(set) var threadSummary: ChatThreadSummary?
    /// The profile the server says the open conversation's history is under.
    @ObservationIgnored private var serverConversationProfileID: String?
    /// The sticky model tier the server says the open conversation is on.
    @ObservationIgnored private var serverConversationModelTier: String?
    /// Whether the server has described the open conversation (its kind and
    /// profile). Home and conversations pushed over it cannot send until it
    /// has: the profile a send runs under, and so the history it sees, comes
    /// from that description, not from a guess.
    private(set) var hasConversationMetadata = false {
        didSet { routedPromptReadinessMayHaveChanged() }
    }
    /// The load that would have described the open conversation failed. The
    /// composer stays closed until `retryConversationLoad` succeeds.
    private(set) var conversationMetadataLoadFailed = false

    /// Whether sending waits on the server describing the conversation: true
    /// for an existing conversation shown as Home or over it, until it has.
    private var awaitsConversationMetadata: Bool {
        role != .standalone && !hasConversationMetadata && !opensGeneratedLaunchDraft
    }

    /// Whether the open conversation's profile is known, so controls that
    /// depend on it (sending, the intelligence picker) may be offered.
    var isConversationDescribed: Bool {
        !awaitsConversationMetadata
    }
    /// Called whenever the model refreshes its conversation list for an
    /// activity ping or a resync, after its own refresh, so the owner can
    /// refresh what it shows alongside (the thread list). A resync matters as
    /// much as a ping: the activity stream does not replay what it missed.
    @ObservationIgnored var onListRefresh: (@MainActor () async -> Void)?
    /// Optional incremental list refresh used on activity pings and resync handoff.
    /// Falls back to `onListRefresh` when not set.
    @ObservationIgnored var onRecentListRefresh: (@MainActor () async -> Void)?
    var messages: [ChatMessage] = [] {
        // Cheap unless a read could be recorded: the check that reads the
        // messages runs once the position has settled, not per streamed token.
        didSet {
            readPositionMayHaveChanged()
            pushGapTracker.noteVisibleReplies(in: messages)
            if !failedSends.isEmpty {
                retireFailuresWithSavedReplies()
            }
            if role == .home {
                userStartedTurnIDs = HomeTurnThreadActions.userStartedTurnIDs(in: messages)
            }
        }
    }
    /// Home's turns that hold a message the user wrote, kept with `messages`
    /// so a bubble's context menu need not scan the transcript.
    @ObservationIgnored private var userStartedTurnIDs: Set<String> = []
    @ObservationIgnored private let pushGapTracker: PushGapTracker
    /// Tells this model's reports apart from those of the other live models, so
    /// one that outlives its screen is visible in telemetry.
    @ObservationIgnored private let modelID: String
    /// Turns with a saved reply, and the turns the server last reported running.
    /// Together they say which frames arriving now are late copies of a reply.
    @ObservationIgnored private var savedReplyTurnIDs: Set<String> = []
    @ObservationIgnored private var serverRunningTurnIDs: Set<String> = []
    /// False while this model's screen is off-stack (see ``setScreenVisible(_:)``).
    @ObservationIgnored private var isScreenVisible = true
    /// True while Home is underneath a pushed conversation: Home keeps its
    /// account-level activity stream alive so the pushed thread gets list
    /// updates, while pausing Home's own follow stream, message snapshots, and
    /// confirmation/delegation polls.
    @ObservationIgnored private var isCoveredByPushedConversation = false
    /// Called when this model tears down streams for app backgrounding so Home
    /// can cancel background turn watches.
    @ObservationIgnored var onBackground: (@MainActor () -> Void)?
    /// User-facing non-fatal feedback when a running turn cannot accept mid-turn
    /// steering messages.
    static let nonSteerableTurnMessage =
        "The running reply can’t be steered. Wait for it to finish or stop it first."
    /// How many more times a turn start is tried when its response is lost.
    private let lostStartRetries: Int
    // Fixed upper bound on how many grouped bubbles are realized into the chat
    // view at once. The full thread is still loaded into `messages`; only a
    // recent window is shown, and `showEarlierMessages()` /
    // `showNewerMessages()` slide that fixed eager-render window through
    // history. See `visibleGroupedMessages`.
    var displayedMessageNewerOffset = 0 {
        // Paging back to the newest window can bring unread messages into view
        // with the bottom of the transcript visible throughout.
        didSet { readPositionMayHaveChanged() }
    }
    var profiles: [ChatProfile] = [] {
        didSet { modelTierLabels = Self.modelTierLabels(from: profiles) }
    }
    /// Tier id to label across every loaded profile, for naming the tier recorded
    /// on a past message whose profile is not the one now selected. An id with no
    /// known label (a tier removed since the turn ran) still names what served
    /// it. Derived from `profiles` at the one place they are assigned, so the
    /// thread reads a dictionary rather than rebuilding one per bubble.
    private(set) var modelTierLabels: [String: String] = [:]
    /// The profiles Home's turns may enter, from the full profile list. Nil
    /// until that list has loaded once, so nothing is offered on a guess.
    private(set) var householdContextProfileIDs: Set<String>?
    var defaultProfileID = "default_assistant"

    /// Snapshot of already-loaded profile data that Home can seed into newly
    /// pushed conversation models so opening a thread needs zero `/v1/profiles`
    /// requests when Home already has profiles.
    var seededProfiles: SeededChatProfiles? {
        guard !profiles.isEmpty else {
            return nil
        }
        return SeededChatProfiles(
            profiles: profiles,
            defaultProfileID: defaultProfileID,
            householdContextProfileIDs: householdContextProfileIDs
        )
    }
    // The profile the active conversation runs under: it drives the picker label
    // and is sent on every turn. The backend partitions a conversation's history
    // by `processing_profile_id` (see `get_recent_history`), so a follow-up sent
    // under a different profile than the thread was built in loads NONE of its
    // prior history. Opening an existing conversation therefore adopts that
    // conversation's profile rather than carrying over a stale global selection.
    var selectedProfileID: String {
        didSet { clearModelTierChoiceIfScopeChanged(oldValue != selectedProfileID) }
    }
    // The profile to use for NEW conversations, persisted across launches. Set
    // when the user picks from the profile picker (which starts a new chat). Kept
    // separate from `selectedProfileID` so viewing an existing conversation in a
    // different profile doesn't overwrite the user's preferred profile for new
    // chats.
    @ObservationIgnored private var preferredProfileID: String
    /// The intelligence (model tier) this conversation is on, as the control
    /// shows it. Nil — the usual state — means the profile's own default tier.
    ///
    /// A choice is sticky: the server carries it forward to every later turn
    /// that names no tier, so it holds for the rest of the conversation until
    /// the user picks again. Switching tiers turn by turn would make each
    /// switched turn start without the provider's cached copy of the thread.
    ///
    /// It is scoped to the conversation and profile it was made in — the
    /// `didSet` observers on `conversationID` and `selectedProfileID` clear it,
    /// so no path can carry a spend decision into a conversation or an agent the
    /// user did not make it for. Opening a conversation restores the tier its
    /// history says it is on (`adoptConversationModelTier`).
    private(set) var modelTierChoice: String?
    /// Whether this conversation has been on a chosen tier. From then on every
    /// send names its tier, the default included: a send naming none continues
    /// whatever the server last recorded, which a failed send could leave
    /// different from what the control shows.
    @ObservationIgnored private var namesModelTier = false
    /// Whether the user explicitly picked a tier (including the default `nil`)
    /// in the current conversation/profile scope, so deferred bootstrap profile
    /// arrival never overwrites an explicit user choice back to a historical tier.
    @ObservationIgnored private var hasExplicitModelTierSelection = false
    var conversationID: String? {
        didSet {
            clearModelTierChoiceIfScopeChanged(oldValue != conversationID)
            if oldValue != conversationID {
                resetReadMarker()
            }
        }
    }
    var conversationSelection: String?
    /// The conversation whose persisted messages are currently rendered. This is
    /// intentionally separate from `conversationID`: during a switch the old
    /// bubbles remain visible while the new request loads, and those bubbles must
    /// not make sharing controls target the newly selected conversation.
    private(set) var persistedMessagesConversationID: String?
    var draftText = ""
    var draftAttachments: [ChatAttachment] = []
    /// Composer contents of the conversations the user has switched away from,
    /// keyed by conversation id. Text and attachments travel together, so
    /// leaving a conversation neither loses its draft nor carries part of it
    /// into the next one; returning puts it back in the composer.
    private var savedDrafts: [String: ConversationDraft] = [:]
    var pendingConfirmations: [ChatPendingConfirmation] = []
    var userQuestionsByID: [String: ChatUserQuestion] = [:]
    /// Background delegations the open conversation is waiting on.
    private(set) var pendingDelegations: [ChatPendingDelegation] = []
    let browserLiveView: BrowserLiveViewController
    var isLoadingConversations = false
    var isLoadingMessages = false {
        // `sendDraft` refuses to send while messages load, so a follow-up steer
        // that became ready during a load (e.g. a reattached turn retired while
        // the follow stream's catch-up reload was in flight) must be drained
        // once the load settles, or it strands with the composer already cleared.
        didSet {
            if oldValue, !isLoadingMessages, !queuedFollowUpSteers.isEmpty {
                Task { [weak self] in
                    await self?.sendNextQueuedFollowUpSteerIfReady()
                }
            }
            routedPromptReadinessMayHaveChanged()
        }
    }
    @ObservationIgnored private var activeMessageLoads = 0
    /// Whether the server has older messages before the oldest loaded page.
    private(set) var hasMoreEarlierMessagesOnServer = false
    /// Whether an older-messages page fetch is currently in flight.
    private(set) var isLoadingEarlierMessages = false
    /// Oldest backend message `internal_id` currently loaded, used as `before_id`
    /// when paging older history on demand.
    @ObservationIgnored private var oldestLoadedPersistedMessageID: Int?
    /// Raw persisted backend rows retained across page loads and deltas so
    /// assistant tool-call rows and their `.tool` result rows can still be
    /// paired even when a page boundary falls between them.
    @ObservationIgnored private var persistedBackendMessages: [ChatBackendMessage] = []
    /// Monotonic counter bumped on full message replacements and conversation
    /// switches so an in-flight older-page fetch cannot insert into a replaced transcript.
    @ObservationIgnored private var messageLoadEpoch = 0
    /// Monotonic fetch sequence and last applied sequence for the current
    /// conversation, preventing an older delayed full `loadMessages` response
    /// from erasing a newer reply already applied by `turn_ended` + merge/load.
    @ObservationIgnored private var historyFetchSeq = 0
    @ObservationIgnored private var lastAppliedHistoryFetchSeq = 0
    /// Whether `bootstrap` has finished once: the conversation is loaded and
    /// its profile adopted. An input to `isReadyForRoutedPrompt`.
    @ObservationIgnored private(set) var hasBootstrapped = false {
        didSet { routedPromptReadinessMayHaveChanged() }
    }
    /// Prompts routed into this conversation (a `?q=` link, an App Intent, or a
    /// suggested response) that are held until it is ready to take them. Observed
    /// so the composer can say one is waiting rather than holding it silently.
    private(set) var heldRoutedPrompts: [String] = []
    /// Conversation-scoped backing queue for `heldRoutedPrompts` so a prompt
    /// held for one conversation can never drain into a different conversation
    /// after switching.
    @ObservationIgnored private var heldRoutedPromptEntries: [HeldRoutedPrompt] = []
    /// Completion callbacks fired once a held routed prompt is actually submitted,
    /// so callers (e.g. `HomeRootView`) consume the one-shot route only after
    /// submission rather than discarding a queued prompt prematurely.
    @ObservationIgnored private var routedPromptSubmitHandlers: [String: [@MainActor () -> Void]] = [:]
    /// Turns the server or the follow stream says are running here, whoever
    /// started them. An input to `isReadyForRoutedPrompt`: a turn running on
    /// another device holds a routed prompt as much as one of our own does.
    @ObservationIgnored private var knownRunningTurnIDs: Set<String> = [] {
        didSet {
            if knownRunningTurnIDs != oldValue {
                routedPromptReadinessMayHaveChanged()
            }
        }
    }
    @ObservationIgnored private var isDrainingRoutedPrompts = false
    /// Read-marker inputs: see `ReadMarkerGate`.
    @ObservationIgnored private var isOnScreen = false
    @ObservationIgnored private var isCoveredBySheet = false
    @ObservationIgnored private var isSceneActive = true
    @ObservationIgnored private var isScrolledToLatest = false
    @ObservationIgnored private var markedReadThrough: Int?
    @ObservationIgnored private var failedReadThrough: Int?
    @ObservationIgnored private var markReadTask: Task<Void, Never>?
    /// How long a read position must settle before it is recorded.
    @ObservationIgnored var markReadDelay: Duration = .seconds(1)
    /// Called with the caller's unread count once a read is recorded, so the
    /// thread's badge clears without waiting for the list to refresh.
    @ObservationIgnored var onMarkedRead: (@MainActor (_ conversationID: String, _ unreadCount: Int) -> Void)?
    var isLoadingProfiles = false
    var isStreaming = false {
        didSet { routedPromptReadinessMayHaveChanged() }
    }
    /// A composer send has been accepted but its turn has not started yet:
    /// `sendDraft` is asking the server whether a turn is already running
    /// before it shows the message. The composer shows it as sending and takes
    /// no second send meanwhile. Scoped to the conversation the send was made
    /// in, so opening another one mid-preflight leaves its composer free.
    var isSubmittingDraft: Bool {
        submittingDraftConversationID != nil && submittingDraftConversationID == conversationID
    }
    private var submittingDraftConversationID: String? {
        didSet { routedPromptReadinessMayHaveChanged() }
    }
    var errorMessage: String?
    var mobileShowsConversationList = false
    var steerErrorMessage: String?
    /// Steers queued on the running turn or waiting to send as follow-ups, shown
    /// right above the composer until the turn drains them (`user_input`) or ends.
    private(set) var pendingSteers: [ChatPendingSteer] = []
    /// Inline, non-modal feedback shown on the active thread when a user-initiated
    /// read fails, a conversation's access changed (403), or a user action was
    /// rate-limited (429). Distinct from the modal `errorMessage`: this never
    /// blocks the UI and is cleared when the thread reloads or the user acts again.
    var threadInlineMessage: String?
    /// Whether the last conversation-list refresh (pull-to-refresh or background)
    /// failed. Drives a list-scoped banner instead of a modal or the thread-scoped
    /// `threadInlineMessage` (which never renders on the list column). Cleared on the
    /// next successful list refresh. A rate-limit (429) that schedules a retry does
    /// NOT set it — that isn't a failure, just a throttle that self-recovers.
    private(set) var conversationsRefreshFailed = false
    /// Actionable detail for the list failure banner, when the classifier's
    /// verdict carries one (an auth wall). Nil keeps the generic "Couldn't
    /// refresh" text. Cleared with the banner on the next successful refresh.
    private(set) var conversationsRefreshFailureMessage: String?
    /// When the conversation list was last refreshed successfully, shown alongside the
    /// failure banner ("Last updated …") so a stale list is diagnosable at a glance.
    private(set) var conversationsLastRefreshedAt: Date?
    var stopWarningMessage: String?
    var composerFocusRequestID: UUID?
    /// Failed user sends keyed by DURABLE turn id, each retaining the inputs to
    /// reissue (or reconcile) the SAME turn. Keying by turn id — not the local
    /// assistant-bubble id — keeps the retry affordance attached across the
    /// optimistic→persisted bubble swap `mergeNewMessages` performs: a server-failed
    /// `turn_ended` records the failure, then the merge replaces the `local_` bubble
    /// with its `msg_` row (which carries the same `turnID`), so the affordance must
    /// resolve by turn identity rather than a bubble id that vanishes (finding F4). A
    /// present entry drives the failed-bubble retry affordance (§4.5, §8.1 — the
    /// decision was to REUSE the existing failed-bubble styling rather than add a
    /// dedicated component). Cleared when the retry succeeds or the thread reloads.
    var failedSends: [String: FailedSend] = [:]

    /// The retry payload for a rendered bubble, resolved by its durable turn id.
    /// Bubbles without a known turn id (pre-`turn_id` backends) cannot carry a
    /// failed-send affordance and resolve to nil. The user and assistant messages of
    /// a turn share the same `turnID`, so the affordance is restricted to the
    /// assistant bubble — otherwise Retry would render onto (and clear) the user's
    /// prompt.
    func failedSend(for message: ChatMessage) -> FailedSend? {
        guard message.role == .assistant, let turnID = message.turnID else {
            return nil
        }
        return failedSends[turnID]
    }

    /// Drop the retry payload for the turn a rendered bubble belongs to, if any.
    private func clearFailedSend(forAssistantMessageID assistantMessageID: String) {
        guard let turnID = messages.first(where: { $0.id == assistantMessageID })?.turnID else {
            return
        }
        failedSends.removeValue(forKey: turnID)
    }

    var canSendDraft: Bool {
        let prompt = draftText.trimmingCharacters(in: .whitespacesAndNewlines)
        let hasContent = !prompt.isEmpty || !draftAttachments.isEmpty
        let attachmentsReady = draftAttachments.allSatisfy { $0.uploadState == .uploaded }
        // Block sending while a conversation's history is loading: until it
        // completes, `selectConversation` hasn't adopted the thread's profile yet,
        // so a send would post under the previous profile and the backend would
        // filter this thread's history out of the turn's context.
        let conversationReady = sendsWithoutHomeLoaded || (!isLoadingMessages && !awaitsConversationMetadata)
        return hasContent && attachmentsReady && conversationReady && !isSubmittingDraft
    }

    /// Home could not be loaded, as when the app is opened offline. A send from
    /// Home starts a thread on a profile of its own, so it needs nothing the
    /// load would have told us.
    private var sendsWithoutHomeLoaded: Bool {
        role == .home && startHomeThread != nil && conversationMetadataLoadFailed
    }

    /// Messages waiting for a connection, for the strip above the composer: a
    /// pushed conversation shows its own, and the chat root shows them all, so
    /// none waits out of sight.
    var queuedSends: [QueuedSend] {
        guard let outbox else {
            return []
        }
        return role == .pushed
            ? outbox.entries.filter { $0.conversationID == conversationID }
            : outbox.entries
    }

    /// A queued message got through. Its turn runs on the server like one
    /// started on another device, so show it the same way.
    private func queuedSendDelivered(_ delivery: SendOutbox.Delivery) {
        guard case let .turn(sent, _) = delivery, isScreenVisible else {
            return
        }
        if sent.conversationID == conversationID {
            if opensGeneratedLaunchDraft {
                // The conversation exists on the server from here.
                opensGeneratedLaunchDraft = false
                persistConversationID()
                startLiveEvents(reason: .newConversation)
            }
        } else if role != .standalone {
            return
        }
        Task { [weak self] in
            await self?.targetedRefresh(conversationID: sent.conversationID)
        }
    }

    /// Owner-side share controls mirror the web app and appear only after this
    /// conversation has at least one server-persisted message.
    var shareableConversationID: String? {
        guard !isLoadingMessages,
              persistedMessagesConversationID == conversationID,
              messages.contains(where: { !$0.id.hasPrefix("local_") })
        else {
            return nil
        }
        return conversationID
    }

    /// Derived connection state for the toolbar indicator. Forwards the
    /// coordinator's presentation so the view renders one derived value instead of
    /// the former single `liveUpdatesConnected` boolean.
    var syncPresentation: SyncCoordinator.Presentation {
        syncCoordinator.presentation
    }

    @ObservationIgnored private let apiClient: ChatAPIClient
    @ObservationIgnored private var feedbackRequestByTurnID: [String: Int] = [:]
    // The last write sent for each turn, which the next one waits behind.
    @ObservationIgnored private var feedbackWriteByTurnID: [String: Task<TurnFeedbackOutcome, Never>] = [:]
    // The rating the server last took for each turn rated here: what a
    // refused write restores. The outer optional is whether it is known.
    @ObservationIgnored private var confirmedFeedbackByTurnID: [String: ChatTurnRating?] = [:]
    // Injectable so tests can observe the diagnostic breadcrumbs emitted on a
    // stream drop without going through the shared singleton.
    /// Where a send without a working connection waits. Nil leaves such a send
    /// failed in place with Retry.
    @ObservationIgnored let outbox: SendOutbox?
    @ObservationIgnored private let errorReporter: ErrorReporter
    @ObservationIgnored private let syncBreadcrumb: ChatSyncBreadcrumb
    // Diagnostic logger for the SSE streaming paths. Pairs with the
    // ErrorReporter breadcrumbs emitted on a stream drop: os.Logger is the live
    // (tethered) view, ErrorReporter persists the same facts to the backend
    // error log / diagnostics export.
    @ObservationIgnored private let streamLogger = Logger(
        subsystem: "com.familyassistant.app",
        category: "chat-stream"
    )
    @ObservationIgnored private var streamTask: Task<Void, Never>?
    // Identifies the active send. A superseded (cancelled) streamTask resuming
    // across an await must not clobber the turn that replaced it, so its tail
    // work is gated on this token still matching.
    @ObservationIgnored private var currentStreamToken: UUID?
    // Stream tokens whose transport task was cancelled by `suspendActiveSend()`
    // (a real-background teardown), NOT by the user-facing `cancelStream()`. The
    // cancellation propagates asynchronously, so `runSendTurn`'s cancellation and
    // rollback paths check this set to distinguish a suspend from a user cancel:
    // a suspended token exits WITHOUT any user-cancel semantics (no bubble
    // mutation, no error surfacing, no optimistic rollback) and WITHOUT clearing
    // the `ActiveTurnSession`, so foreground resync can reattach to the turn
    // (§4.3). The entry is cleared as the suspended task terminates.
    @ObservationIgnored private var suspendedStreamTokens: Set<UUID> = []
    // Owns the follow + activity stream tasks and their reconnect loops. This
    // view model retains all per-event application (history merges, ack cursor,
    // live-token rendering) as the coordinator's stream delegate; the coordinator
    // owns cancellation/restart and derives the connection presentation state.
    @ObservationIgnored let syncCoordinator: SyncCoordinator
    // Drives the foreground reconciliation (auth gate → snapshots → restart
    // streams) as one coalesced unit. Owned here (not by the coordinator) so the
    // app-side snapshot steps stay behind the SyncStreamDelegate boundary.
    @ObservationIgnored private var resyncOrchestrator: ResyncOrchestrator!
    // Retained so the toolbar's `.authRequired` affordance can drive the existing
    // re-auth flow, and so `deinit` can unregister this model's auth observer.
    @ObservationIgnored private let authManager: AuthManager
    // Token for this model's entry in `AuthManager`'s observer registry; removed on
    // `deinit` so a discarded model's closure stops driving its dead coordinator.
    @ObservationIgnored private var authObserverToken: UUID?
    @ObservationIgnored private var pendingConfirmationsTask: Task<Void, Never>?
    @ObservationIgnored private var shouldPollPendingConfirmations = false
    @ObservationIgnored private var pendingDelegationsPollTask: Task<Void, Never>?
    // Consecutive advisory-read failures tracked PER operation (list refresh,
    // recent-list refresh, approvals poll, profile load, catch-up merges). A single
    // global counter would let a persistently-failing endpoint be masked forever by
    // an interleaved succeeding poll (a failing conversations refresh never crossing
    // the threshold because the 15s approvals poll keeps resetting it), which
    // violates the design's "silent-forever failure is impossible" (finding F6). So
    // each operation owns its own run: degraded health = ANY operation at/over
    // `advisoryDegradedThreshold`, and an operation's own success clears only its
    // counter (recovery is per-endpoint).
    @ObservationIgnored private var advisoryFailureCounts: [ChatOperation: Int] = [:]
    @ObservationIgnored private let advisoryDegradedThreshold = 3
    // Guards the one scheduled retry a 429 grants an advisory read, so a burst of
    // rate-limited polls doesn't stack retries.
    @ObservationIgnored private var advisoryRetryTask: Task<Void, Never>?
    // The durable state of the one in-flight send turn (see `ActiveTurnSession`).
    // Survives its transport task: cleared only on turn completion/reconciliation
    // (`finishStreaming` / `cancelStream` / conversation switch), never on a
    // transport drop the send loop recovers from. The lightweight `ActiveChatTurn`
    // identity the steer/stop helpers use is derived via `activeTurnIdentity`.
    @ObservationIgnored private var activeTurnSession: ActiveTurnSession?
    // The turn id of a suspended session that foreground resync confirmed is STILL
    // running server-side (its turnID appeared in `active_turns` as running). Set
    // during reattach and cleared when that turn ends or is reconciled away. While
    // set, `isStreaming` is restored to `true` so the composer shows steer/stop and
    // a second submit can't fire a normal overlapping send — but the turn no longer
    // has a local send transport, so its live rendering flows through the passive
    // follow-stream path. `isSendActivelyStreaming` distinguishes the two: the
    // passive render/merge guards key off it (not raw `isStreaming`) so restoring
    // steer/stop mode never re-suppresses the reattached turn's own follow tokens.
    @ObservationIgnored private var reattachedRunningTurnID: String?

    /// Whether a local send transport is actively rendering its own turn. True only
    /// during a live send (`isStreaming` set with no reattached turn); false for a
    /// turn reattached on foreground, whose rendering the follow stream owns. The
    /// passive-render / history-merge / follow-drop suppression guards use this
    /// rather than raw `isStreaming`, so a reattached turn (composer in steer/stop
    /// mode, `isStreaming == true`) still streams and finalizes through the follow
    /// path instead of being suppressed as if a send owned it.
    private var isSendActivelyStreaming: Bool {
        isStreaming && reattachedRunningTurnID == nil
    }

    /// The lightweight turn identity for the active local session or a running
    /// turn recovered from the server. The steer/stop control dictionaries key
    /// on this identity.
    /// Whether the active running turn (if any) can accept mid-turn steering.
    var isActiveTurnSteerable: Bool {
        guard let turnID = activeTurnIdentity?.turnID else {
            return true
        }
        return !nonSteerableTurnIDs.contains(turnID)
    }

    private var activeTurnIdentity: ActiveChatTurn? {
        if let activeTurnSession {
            return ActiveChatTurn(
                turnID: activeTurnSession.turnID,
                conversationID: activeTurnSession.conversationID
            )
        }
        guard let reattachedRunningTurnID, let conversationID else {
            return nil
        }
        return ActiveChatTurn(turnID: reattachedRunningTurnID, conversationID: conversationID)
    }
    // In-flight optimistic summaries, keyed by the owning turn id (value is the
    // conversation id). While a conversation has any pending turn,
    // `refreshRecentConversations` keeps its held optimistic row over a stale
    // server summary; the entry is cleared when that turn settles via any path
    // (a lifecycle signal, not a wall-clock comparison a skewed client clock
    // could keep "newer" forever). Keying by turn id means a superseding re-send
    // to the same conversation doesn't clobber the new turn's mark when the old
    // turn unwinds.
    @ObservationIgnored private var optimisticPendingByTurnID: [String: String] = [:]
    @ObservationIgnored private var registeredTurnIDs: Set<String> = []
    @ObservationIgnored private var pendingStopTurnIDs: Set<String> = []
    @ObservationIgnored private var stopAfterRegistrationByTurnID: [String: String] = [:]
    @ObservationIgnored private var stopRequestedTurnIDs: Set<String> = []
    @ObservationIgnored private var pendingSteersByTurnID: [String: [String]] = [:]
    @ObservationIgnored private var nonSteerableTurnIDs: Set<String> = []
    @ObservationIgnored private var followUpConflictHopsByPrompt: [String: Int] = [:]
    @ObservationIgnored private var inFlightSteers: [String] = [] {
        didSet { syncPendingSteers() }
    }
    @ObservationIgnored private var awaitingEchoSteers: [String] = [] {
        didSet { syncPendingSteers() }
    }
    @ObservationIgnored private var queuedFollowUpSteers: [String] = [] {
        didSet { syncPendingSteers() }
    }
    @ObservationIgnored private var remotePendingSteers: [RemotePendingSteer] = [] {
        didSet { syncPendingSteers() }
    }
    @ObservationIgnored private var localUserInputConversationIDByMessageID: [String: String] = [:]
    @ObservationIgnored private var representedPersistedUserInputEchoCounts: [UserInputEchoKey: Int] = [:]
    @ObservationIgnored private var importedDraftFileURLByAttachmentID: [String: URL] = [:]
    @ObservationIgnored private var lastProcessedInitialPrompt: String?
    // A prompt seeded into the composer at init (share extension / App Intent)
    // that bootstrap should auto-send. Distinct from whatever the user later
    // types into the launch composer, which must never be auto-submitted.
    @ObservationIgnored private var launchSeededDraftPrompt: String?
    @ObservationIgnored private var opensGeneratedLaunchDraft = false
    // Highest stream seq applied for the active conversation, threaded into the
    // follow subscribe's `ack_seq` and the `/ack` POST after a turn_ended so the
    // server suppresses the disconnect push for events this client has seen.
    // Reset whenever the active conversation changes.
    @ObservationIgnored private var highestAppliedSeq: Int?
    // Maps a turn id observed live on the always-on follow stream to the local
    // assistant bubble its tokens render into. Lets a turn started elsewhere
    // (another device, or after our own send task gave up) stream live into the
    // right bubble. The `local_` prefixed bubble is reconciled to persisted
    // history on `turn_ended`. Reset whenever the active conversation changes.
    @ObservationIgnored private var liveFollowBubbleByTurnID: [String: String] = [:]
    // Turn ids whose `turn_ended` has already been seen (from either the send
    // path or the follow stream). The follow stream and a send connection both
    // carry a turn's tokens out of step, so after a send finishes a stray
    // late-delivered token for it could otherwise spawn a duplicate live bubble;
    // skip rendering follow tokens for an already-ended turn. Reset per
    // conversation.
    @ObservationIgnored private var endedTurnIDs: Set<String> = []
    @ObservationIgnored private var endedTurnStatusByTurnID: [String: String] = [:]
    /// Monotonic epoch bumped whenever a turn ends so a delayed HTTP snapshot
    /// started before `turn_ended` cannot resurrect the finished turn.
    @ObservationIgnored private var turnLifecycleEpoch = 0
    @ObservationIgnored private var turnEndedEpochByTurnID: [String: Int] = [:]

    private enum Keys {
        static let lastConversationID = "lastConversationId"
        static let lastConversationActiveAt = "lastConversationActiveAt"
    }

    private struct HeldRoutedPrompt: Equatable {
        let prompt: String
        let conversationID: String?
    }

    private struct ActiveChatTurn: Equatable {
        let turnID: String
        let conversationID: String
    }

    private struct UserInputEchoKey: Hashable {
        let turnID: String
        let text: String
    }

    private struct RemotePendingSteer: Equatable {
        let content: String
        let inputID: String?
        let turnID: String?
        let seq: Int?
    }

    // How recently the last conversation must have been active for it to reopen
    // on launch. Past this, launch lands on the conversation list instead of
    // restoring (then bouncing away from) a thread the user has moved on from.
    static let conversationRestoreWindow: TimeInterval = 15 * 60

    // Windowing for the chat thread. A long thread is loaded in full, but only a
    // fixed recent window of grouped bubbles is realized into the view at once.
    // The view intentionally uses an eager VStack for that bounded window: the
    // LazyStack placement path is the recurring watchdog hot spot when the user
    // scrolls while the streaming tail mutates. The eager window must not grow:
    // placing or tearing down 120 complex bubbles can itself overrun the shorter
    // process-exit watchdog. Earlier/newer controls slide this fixed window so
    // the whole thread remains reachable.
    static let displayedMessageWindowCount = 30
    private static let displayedMessagePageSize = 30

    // Max characters of an optimistic conversation-list preview, matching the
    // server's `last_message` truncation so the row doesn't jump in length when
    // the authoritative summary replaces it.
    private static let conversationPreviewMaxLength = 100

    // Page size for incremental `after`-timestamp message loads. The server's
    // paginated path ignores `after` when limit=0, so a bounded page is needed;
    // `mergeNewMessages` pages through on `hasMoreAfter`.
    private static let messageDeltaPageSize = 100

    // Backoff bounds for auto-reconnecting the live-updates follow stream after
    // an unexpected drop. A mobile SSE connection is dropped routinely
    // (backgrounding, network changes, idle proxy timeouts, backend redeploys);
    // without an automatic retry the disconnected indicator stays stuck until
    // the user taps it. Injectable so tests can drive reconnects without waiting
    // out the production delay.
    @ObservationIgnored private let liveReconnectInitialDelaySeconds: Double
    @ObservationIgnored private let liveReconnectMaxDelaySeconds: Double

    // While a send is in flight the watch stream is resumed across mid-turn drops
    // (see `runSendTurn`). This caps the number of *consecutive* resumes that end
    // immediately with no new events before the client gives up and reloads
    // history, so an already-gone turn can't reconnect forever. A resume that
    // applies new events OR is held open by the server (proof the turn is still
    // running — `follow=false` only blocks while a turn is live) resets the
    // streak, so a healthy turn — even a quiet one mid tool-call — streams on.
    @ObservationIgnored private let maxConsecutiveStreamResumes: Int
    // A resume that stayed connected at least this long without new events was
    // held open by the server for a still-running turn (it blocks on the live
    // queue), not an instant drain-and-close of a finished/gone turn — so it must
    // not count toward the give-up streak above. Injectable for tests.
    @ObservationIgnored private let streamResumeLivenessSeconds: Double

    // Streamed assistant text arrives as many small deltas. Appending each one to
    // `messages` directly would re-render and re-lay-out the whole thread per
    // token; instead deltas are buffered per assistant message and flushed on a
    // timer (and synchronously before any turn finalizes), capping main-thread
    // work regardless of token rate. Keyed by assistant message id so a
    // superseded turn's buffer can't leak into a different bubble.
    @ObservationIgnored private var pendingTextByMessageID: [String: String] = [:]
    @ObservationIgnored private var textFlushTask: Task<Void, Never>?
    @ObservationIgnored private let streamTextFlushInterval: Duration

    #if DEBUG
    /// Test-only: the currently buffered (not-yet-flushed) streamed text. Lets
    /// tests wait deterministically for a delta to be received and buffered
    /// instead of racing on a fixed delay.
    var bufferedStreamTextForTesting: String {
        pendingTextByMessageID.values.joined()
    }

    /// Test-only: the durable active-turn session. Lets tests assert the session
    /// SURVIVES a transport drop (same instance, retained payload and cursor)
    /// rather than being reconstructed each subscription attempt.
    var activeTurnSessionForTesting: ActiveTurnSession? {
        activeTurnSession
    }

    /// Test-only: the in-flight send transport task, captured BEFORE
    /// `suspendActiveSend()` nils `streamTask`. Lets a suspend test drive the
    /// cancelled `runSendTurn` to completion and assert the session survives its
    /// asynchronous cancellation aftermath.
    var sendTaskForTesting: Task<Void, Never>? {
        streamTask
    }

    /// Test-only: a snapshot of the per-turn control state that
    /// `cancelStream()` clears but `suspendActiveSend()` must preserve. Lets a
    /// background-suspend test assert the dictionaries/sets are intact without an
    /// observable side effect to key on.
    struct TurnControlStateSnapshot: Equatable {
        var registeredTurnIDs: Set<String>
        var pendingStopTurnIDs: Set<String>
        var stopAfterRegistrationByTurnID: [String: String]
        var stopRequestedTurnIDs: Set<String>
        var pendingSteersByTurnID: [String: [String]]
    }

    var turnControlStateForTesting: TurnControlStateSnapshot {
        TurnControlStateSnapshot(
            registeredTurnIDs: registeredTurnIDs,
            pendingStopTurnIDs: pendingStopTurnIDs,
            stopAfterRegistrationByTurnID: stopAfterRegistrationByTurnID,
            stopRequestedTurnIDs: stopRequestedTurnIDs,
            pendingSteersByTurnID: pendingSteersByTurnID
        )
    }

    /// Run the advisory pending-approvals poll once, so a test can interleave its
    /// (succeeding) advisory read with another failing advisory operation and verify
    /// per-operation degraded tracking (finding F6).
    func loadPendingConfirmationsForTesting() async {
        await loadPendingConfirmations()
    }

    func loadPendingDelegationsForTesting() async {
        await loadPendingDelegations()
    }

    var isPollingPendingDelegationsForTesting: Bool {
        pendingDelegationsPollTask != nil
    }

    var isPollingPendingConfirmationsForTesting: Bool {
        pendingConfirmationsTask != nil
    }

    var isCoveredByPushedConversationForTesting: Bool {
        isCoveredByPushedConversation
    }

    /// Test-only: register the coordinator's auth observer (and start the path
    /// monitor) the way `bootstrap()` does, WITHOUT starting the account-global
    /// activity stream. Tests that exercise `sendDraft` in isolation (no
    /// `bootstrap()`) need the observer registered so a send-path auth latch surfaces
    /// as the coordinator's `.authRequired` presentation, but must not trip a mock
    /// that 401s every `/stream` request before the send's POST runs.
    func activateSyncForTesting() {
        activateSync()
    }
    #endif

    init(
        authManager: AuthManager,
        conversationID: String? = nil,
        initialPrompt: String? = nil,
        startsNewConversation: Bool = false,
        role: Role = .standalone,
        seededProfiles: SeededChatProfiles? = nil,
        liveReconnectInitialDelaySeconds: Double = 2,
        liveReconnectMaxDelaySeconds: Double = 30,
        maxConsecutiveStreamResumes: Int = 5,
        streamResumeLivenessSeconds: Double = 2,
        streamTextFlushInterval: Duration = .milliseconds(50),
        errorReporter: ErrorReporter = .shared,
        pathMonitor: PathMonitoring? = nil,
        pushGapTracker: PushGapTracker = .shared,
        lostStartRetries: Int = 2,
        outbox: SendOutbox? = nil
    ) {
        self.outbox = outbox
        self.pushGapTracker = pushGapTracker
        self.lostStartRetries = lostStartRetries
        self.role = role
        self.liveReconnectInitialDelaySeconds = liveReconnectInitialDelaySeconds
        self.liveReconnectMaxDelaySeconds = liveReconnectMaxDelaySeconds
        self.maxConsecutiveStreamResumes = maxConsecutiveStreamResumes
        self.streamResumeLivenessSeconds = streamResumeLivenessSeconds
        self.streamTextFlushInterval = streamTextFlushInterval
        self.errorReporter = errorReporter
        self.authManager = authManager
        let modelID = String(UUID().uuidString.prefix(8))
        self.modelID = modelID
        let modelTag = ["model_id": modelID, "model_role": String(describing: role)]
        let syncBreadcrumb: ChatSyncBreadcrumb = { component, extraData in
            errorReporter.report(
                message: "iOS chat sync breadcrumb",
                component: component,
                errorType: .component,
                extraData: extraData.merging(modelTag) { current, _ in current },
                bypassDedupe: true
            )
        }
        self.syncBreadcrumb = syncBreadcrumb
        var client = ChatAPIClient(authManager: authManager)
        client.requestTimingObserver = { timing in
            errorReporter.report(
                message: "iOS chat sync breadcrumb",
                component: "Chat.requestTiming",
                errorType: .component,
                extraData: modelTag.merging([
                    "operation": timing.operation,
                    "queued_ms": String(Int((timing.queuedSeconds * 1000).rounded())),
                    "total_ms": String(Int((timing.totalSeconds * 1000).rounded())),
                    "protocol": timing.networkProtocol,
                    "reused_connection": String(timing.reusedConnection),
                ]) { current, _ in current },
                bypassDedupe: true
            )
        }
        apiClient = client
        browserLiveView = BrowserLiveViewController { path in
            try await client.downloadAttachment(path: path).0
        }
        syncBreadcrumb("Chat.modelLifecycle", ["event": "created", "conversation_id": conversationID ?? "none"])
        syncCoordinator = SyncCoordinator(
            authManager: authManager,
            pathMonitor: pathMonitor ?? NetworkPathMonitor(),
            followReconnectInitialDelaySeconds: liveReconnectInitialDelaySeconds,
            followReconnectMaxDelaySeconds: liveReconnectMaxDelaySeconds,
            requiresActivityStream: role != .pushed,
            breadcrumb: syncBreadcrumb
        )
        if let seededProfiles, !seededProfiles.profiles.isEmpty {
            defaultProfileID = seededProfiles.defaultProfileID
            profiles = seededProfiles.profiles
            modelTierLabels = Self.modelTierLabels(from: seededProfiles.profiles)
            householdContextProfileIDs = seededProfiles.householdContextProfileIDs
        }
        let storedProfileID = PreferredProfile.id
        preferredProfileID = storedProfileID
        // Starts at the preferred profile; if launch restores a conversation,
        // `bootstrap` reopens it via `selectConversation`, which adopts that
        // conversation's own profile.
        selectedProfileID = storedProfileID
        if startsNewConversation {
            self.conversationID = Self.generateConversationID()
            conversationSelection = self.conversationID
            composerFocusRequestID = UUID()
            // Same client-minted, server-less thread as the fresh-launch branch
            // below: without the sentinel, `bootstrap` would load messages and
            // open a follow stream against an id that has no server row, which
            // 404-loops the reconnect backoff and pins the connection indicator
            // to `.degraded`.
            opensGeneratedLaunchDraft = true
        } else if let initialPrompt, !initialPrompt.isEmpty {
            // Launched to start a brand-new chat (share extension / App Intent).
            self.conversationID = Self.generateConversationID()
            conversationSelection = self.conversationID
            draftText = initialPrompt
            launchSeededDraftPrompt = initialPrompt
            persistConversationID()
        } else if let conversationID {
            // Explicit route / deep link: open that thread regardless of age.
            self.conversationID = conversationID
            conversationSelection = conversationID
            persistConversationID()
        } else if let restored = Self.recentlyActiveConversationID() {
            // Reopened within the restore window: resume the prior conversation.
            self.conversationID = restored
            conversationSelection = restored
            persistConversationID()
        } else {
            // No recent conversation: open a fresh thread and focus the composer
            // for quick capture. Leave the stored last conversation untouched so
            // merely opening the app does not make an empty draft the restored
            // thread on the next launch.
            self.conversationID = Self.generateConversationID()
            conversationSelection = self.conversationID
            composerFocusRequestID = UUID()
            opensGeneratedLaunchDraft = true
        }
        syncCoordinator.delegate = self
        resyncOrchestrator = ResyncOrchestrator(host: self, breadcrumb: syncBreadcrumb)
    }

    deinit {
        errorReporter.report(
            message: "iOS chat sync breadcrumb",
            component: "Chat.modelLifecycle",
            errorType: .component,
            extraData: ["event": "released", "model_id": modelID],
            bypassDedupe: true
        )
        streamTask?.cancel()
        pendingConfirmationsTask?.cancel()
        pendingDelegationsPollTask?.cancel()
        textFlushTask?.cancel()
        // The coordinator's stream tasks retain it across their open connections,
        // so its own deinit can't run; cancel them here (the owner is not in that
        // cycle) to break it and stop the streams when this model is torn down.
        syncCoordinator.cancelOwnedStreams()
        // Tear down any in-flight resync too: a fire-and-forget resync (the
        // auth-observer re-auth path does not await request()) would otherwise
        // outlive this model, holding open SSE sockets and running its handover.
        resyncOrchestrator?.cancelInFlight()
        if let authObserverToken {
            let authManager = authManager
            Task { @MainActor in authManager.removeAuthStateObserver(authObserverToken) }
        }
    }

    private func activateSync() {
        guard authObserverToken == nil else { return }
        syncCoordinator.start()
        outbox?.observeDeliveries(owner: self) { [weak self] delivery in
            self?.queuedSendDelivered(delivery)
        }
        // Bridge auth transitions into the coordinator so a token refresh surfaces
        // as `.syncing`-adjacent degraded state and a rejection surfaces as the
        // dedicated `.authRequired` presentation — never the generic error modal.
        let coordinator = syncCoordinator
        authObserverToken = authManager.addAuthStateObserver { [weak coordinator] signal in
            switch signal {
            case .refreshing:
                coordinator?.apply(.authRefreshing)
            case .ok:
                coordinator?.apply(.authOK)
            case .authRequired:
                coordinator?.apply(.authRequired)
            }
        }
    }

    func bootstrap(initialPrompt: String? = nil) async {
        guard !Task.isCancelled, isScreenVisible else {
            return
        }
        activateSync()
        // Open the account-global activity stream FIRST, before the awaited fetches
        // below (no-op on `.pushed`, which relies on Home's activity stream).
        syncCoordinator.startActivityStream(reason: .initial)
        let needsProfileLoad = profiles.isEmpty
        let initialConversationID =
            (conversationID != nil && conversationSelection != nil && !opensGeneratedLaunchDraft)
            ? conversationID
            : nil
        async let profilesLoad: Void = loadProfilesIfNeeded(needsProfileLoad)
        async let conversationsLoad: Bool = refreshConversations()
        // Only load through the normal selection path when launch restored or
        // explicitly opened a real conversation. Auto-created empty drafts stay
        // visible without becoming the persisted "last conversation" until the
        // user sends. Do NOT wait for profiles before loading messages: messages
        // paint immediately and model-tier adoption re-runs if profiles arrive
        // later.
        if let initialConversationID {
            await selectConversation(initialConversationID, shouldLoadMessages: true)
        }
        await profilesLoad
        guard !Task.isCancelled, isScreenVisible else {
            return
        }
        // Run deferred profile/tier adoption immediately once profiles land,
        // without waiting on a slow conversation list, and never overwrite an
        // explicit user tier selection (including picking the default `nil`).
        if needsProfileLoad, let initialConversationID, conversationID == initialConversationID {
            if role == .home {
                adoptConversationProfile()
            }
            if !hasExplicitModelTierSelection, modelTierChoice == nil {
                adoptConversationModelTier()
            }
        }
        _ = await conversationsLoad
        guard !Task.isCancelled, isScreenVisible else {
            return
        }
        shouldPollPendingConfirmations = true
        startPendingConfirmationsPollingIfEligible()
        if let initialPrompt, shouldProcessInitialPrompt(initialPrompt) {
            lastProcessedInitialPrompt = initialPrompt
            draftText = initialPrompt
            await sendDraft()
        } else if let seeded = launchSeededDraftPrompt,
                  shouldProcessInitialPrompt(seeded),
                  draftText == seeded {
            // Only auto-send a draft that was seeded at launch and is still
            // untouched. bootstrap's fetches await, and the composer may already
            // be focused, so a word the user typed in the meantime must not be
            // submitted for them.
            lastProcessedInitialPrompt = seeded
            await sendDraft()
        }
        hasBootstrapped = true
    }

    private func loadProfilesIfNeeded(_ needed: Bool) async {
        guard needed else {
            return
        }
        await loadProfiles()
    }

    /// Send `prompt` in the open conversation rather than a new one, as a
    /// request routed into Home is. A prompt already sent this way is not sent
    /// again when the same route is applied twice.
    ///
    /// The prompt is held until `isReadyForRoutedPrompt`, and `onSubmitted` is
    /// invoked only once it has actually been submitted (or immediately when the
    /// prompt was already processed earlier).
    func sendPromptInPlace(_ prompt: String, onSubmitted: (@MainActor () -> Void)? = nil) async {
        guard shouldProcessInitialPrompt(prompt) else {
            onSubmitted?()
            return
        }
        if let onSubmitted {
            routedPromptSubmitHandlers[prompt, default: []].append(onSubmitted)
        }
        enqueueHeldRoutedPrompt(prompt, conversationID: conversationID, atFront: false)
        await drainRoutedPrompts()
    }

    private func enqueueHeldRoutedPrompt(_ prompt: String, conversationID: String?, atFront: Bool) {
        let entry = HeldRoutedPrompt(prompt: prompt, conversationID: conversationID)
        if !heldRoutedPromptEntries.contains(entry) {
            if atFront {
                heldRoutedPromptEntries.insert(entry, at: 0)
            } else {
                heldRoutedPromptEntries.append(entry)
            }
        }
        syncHeldRoutedPrompts()
    }

    private func clearHeldRoutedPrompts(notMatching targetConversationID: String?) {
        let dropped = heldRoutedPromptEntries.filter { entry in
            entry.conversationID != nil && entry.conversationID != targetConversationID
        }
        guard !dropped.isEmpty else {
            syncHeldRoutedPrompts()
            return
        }
        heldRoutedPromptEntries.removeAll { entry in
            entry.conversationID != nil && entry.conversationID != targetConversationID
        }
        let retainedPrompts = Set(heldRoutedPromptEntries.map(\.prompt))
        for entry in dropped where !retainedPrompts.contains(entry.prompt) {
            routedPromptSubmitHandlers.removeValue(forKey: entry.prompt)
        }
        syncHeldRoutedPrompts()
    }

    private func syncHeldRoutedPrompts() {
        let next = heldRoutedPromptEntries
            .filter { $0.conversationID == nil || $0.conversationID == conversationID }
            .map(\.prompt)
        if heldRoutedPrompts != next {
            heldRoutedPrompts = next
        }
    }

    /// Bring the keyboard up in the composer.
    func requestComposerFocus() {
        composerFocusRequestID = UUID()
    }

    /// What the composer holds.
    var currentDraft: ChatDraft {
        ChatDraft(text: draftText, attachments: draftAttachments)
    }

    /// Take over a draft written somewhere this model replaces (the fallback
    /// conversation list, when Retry finds Home), unless something is already
    /// being written here.
    func inheritDraft(_ draft: ChatDraft) {
        guard draftText.isEmpty, draftAttachments.isEmpty else {
            return
        }
        draftText = draft.text
        draftAttachments = draft.attachments
    }

    /// The one condition a routed prompt waits for: the conversation has been
    /// bootstrapped, loaded and described (so it sends on the right profile),
    /// and no turn is running in it, here or on another device. Every input is a
    /// stored property whose change calls `routedPromptReadinessMayHaveChanged`.
    var isReadyForRoutedPrompt: Bool {
        hasBootstrapped && !isLoadingMessages && !awaitsConversationMetadata
            && !isStreaming && !isSubmittingDraft
            && activeTurnIdentity == nil && knownRunningTurnIDs.isEmpty
    }

    /// The single drain point for held routed prompts.
    private func routedPromptReadinessMayHaveChanged() {
        guard !heldRoutedPrompts.isEmpty, !isDrainingRoutedPrompts, isReadyForRoutedPrompt else {
            return
        }
        Task { [weak self] in
            await self?.drainRoutedPrompts()
        }
    }

    private func drainRoutedPrompts() async {
        guard !isDrainingRoutedPrompts else {
            return
        }
        isDrainingRoutedPrompts = true
        defer { isDrainingRoutedPrompts = false }
        while isReadyForRoutedPrompt,
              let index = heldRoutedPromptEntries.firstIndex(where: {
                  $0.conversationID == nil || $0.conversationID == conversationID
              })
        {
            let entry = heldRoutedPromptEntries[index]
            let prompt = entry.prompt
            guard shouldProcessInitialPrompt(prompt) else {
                heldRoutedPromptEntries.remove(at: index)
                syncHeldRoutedPrompts()
                let handlers = routedPromptSubmitHandlers.removeValue(forKey: prompt) ?? []
                for handler in handlers {
                    handler()
                }
                continue
            }
            // Sent on its own: whatever the user has in the composer stays there.
            guard await sendDraft(fallbackFromSteer: false, routedPrompt: prompt) else {
                return
            }
            heldRoutedPromptEntries.removeAll { $0 == entry }
            syncHeldRoutedPrompts()
            lastProcessedInitialPrompt = prompt
            let handlers = routedPromptSubmitHandlers.removeValue(forKey: prompt) ?? []
            for handler in handlers {
                handler()
            }
        }
    }

    func applyRoute(
        conversationID: String?,
        initialPrompt: String?,
        newConversationRequestID: String? = nil
    ) async {
        if newConversationRequestID != nil {
            startNewConversation()
            if let initialPrompt, !initialPrompt.isEmpty {
                lastProcessedInitialPrompt = initialPrompt
                draftText = initialPrompt
                await sendDraft()
            }
            return
        }
        if let initialPrompt, shouldProcessInitialPrompt(initialPrompt) {
            lastProcessedInitialPrompt = initialPrompt
            startNewConversation()
            draftText = initialPrompt
            await sendDraft()
            return
        }
        guard let conversationID else {
            return
        }
        if conversationID != self.conversationID {
            await selectConversation(conversationID, shouldLoadMessages: true)
        } else if conversationSelection != conversationID {
            // The active conversation is still loaded, but the user navigated
            // back to the list so the selection was cleared. Restore it so a
            // deep link to the same thread reopens it instead of leaving the
            // user stranded on the conversation list.
            conversationSelection = conversationID
            // Clear the launch-draft sentinel if selecting a saved conversation.
            opensGeneratedLaunchDraft = false
        }
    }

    /// Refresh the full conversation list. `userInitiated` selects the surface via
    /// the central taxonomy (§4.5): a background (resync/push) refresh is advisory —
    /// its failure feeds the breadcrumb and, after a persistent run, degrades
    /// coordinator health, but never raises a modal (the popup this design removes);
    /// a user-initiated refresh (pull-to-refresh, bootstrap) keeps its existing
    /// modal/inline surface.
    @discardableResult
    func refreshConversations() async -> Bool {
        guard role == .standalone else {
            return true
        }
        isLoadingConversations = true
        defer { isLoadingConversations = false }
        let succeeded: Bool
        do {
            conversations = try await apiClient.listConversations()
            errorMessage = nil
            markConversationListRefreshed(operation: .conversationsRefresh)
            succeeded = true
        } catch {
            guard !Self.isCancellation(error) else {
                return false
            }
            handleConversationListRefreshFailure(
                operation: .conversationsRefresh,
                error: error,
                retry: { [weak self] in _ = await self?.refreshConversations() }
            )
            errorReporter.report(error, component: "Chat.conversations")
            succeeded = false
        }
        return succeeded
    }

    /// Server-side conversation search. Leaves `conversations` untouched — the
    /// caller shows the results only while its query is current — and reports a
    /// failure unless it was a superseded (cancelled) search.
    func searchConversations(matching query: String, offset: Int = 0) async throws -> ChatConversationSearchPage {
        do {
            return try await apiClient.searchConversations(query: query, offset: offset)
        } catch {
            if !Task.isCancelled {
                errorReporter.report(error, component: "Chat.conversationSearch")
            }
            throw error
        }
    }

    /// Refresh only the most recent page of conversation summaries.
    ///
    /// Used after a turn or live event: the changed conversation surfaces on the
    /// first (most-recent-first) page, so paging the entire history each time is
    /// wasteful. Merges the page over the held list, preserving older summaries
    /// the page didn't include.
    ///
    /// Lifecycle guard: for a conversation whose send is still in flight (in
    /// ``optimisticPendingConversationIDs``), keep the held optimistic row over
    /// the server's summary, so a stale in-flight refresh — which still carries
    /// the old preview/position for an existing thread, or omits a brand-new one
    /// entirely — can't undo the optimistic insert/bump. The pending mark is
    /// cleared when the turn settles (not by a client/server timestamp compare,
    /// which a skewed clock could keep "newer" forever), after which the server
    /// row is authoritative. The whole list is sorted most-recent-first so a kept
    /// optimistic row stays at the top.
    private func refreshRecentConversations() async {
        guard role == .standalone else {
            return
        }
        do {
            let recent = try await apiClient.listRecentConversations()
            let recentIDs = Set(recent.map(\.conversationID))
            let heldByID = Dictionary(
                conversations.map { ($0.conversationID, $0) },
                uniquingKeysWith: { first, _ in first }
            )
            let pendingIDs = Set(optimisticPendingByTurnID.values)
            let merged = recent.map { serverRow -> ChatConversationSummary in
                if pendingIDs.contains(serverRow.conversationID),
                   let held = heldByID[serverRow.conversationID]
                {
                    return held
                }
                return serverRow
            }
            let untouched = conversations.filter { !recentIDs.contains($0.conversationID) }
            conversations = (merged + untouched).sorted { $0.lastTimestamp > $1.lastTimestamp }
            errorMessage = nil
            markConversationListRefreshed(operation: .recentConversationsRefresh)
        } catch {
            guard !Self.isCancellation(error) else {
                return
            }
            handleConversationListRefreshFailure(
                operation: .recentConversationsRefresh,
                error: error,
                retry: { [weak self] in await self?.refreshRecentConversations() }
            )
            errorReporter.report(error, component: "Chat.recentConversations")
        }
    }

    /// Record a successful conversation-list refresh: clear the failure banner, stamp
    /// the freshness time, and record the per-operation advisory-health success.
    private func markConversationListRefreshed(operation: ChatOperation) {
        conversationsRefreshFailed = false
        conversationsRefreshFailureMessage = nil
        conversationsLastRefreshedAt = Date()
        recordAdvisorySuccess(operation: operation)
    }

    /// Surface a conversation-list refresh failure on the LIST itself (a banner),
    /// never a modal or the thread-scoped inline message (which does not render on the
    /// list column). A rate-limit schedules exactly one retry and is not treated as a
    /// failure; every other error shows the banner and counts toward advisory health,
    /// so a persistent list outage still degrades the connection indicator.
    private func handleConversationListRefreshFailure(
        operation: ChatOperation,
        error: Error,
        retry: @escaping @MainActor () async -> Void
    ) {
        let surface = ChatErrorClassifier.classify(
            ChatErrorContext(
                operation: operation,
                error: error,
                userInitiated: false,
                retryAfter: Self.retryAfterSeconds(from: error)
            )
        )
        if case let .retryAfter(delay) = surface {
            scheduleAdvisoryRetry(after: delay, retry: retry)
            return
        }
        conversationsRefreshFailureMessage = nil
        if case .inlineFeedback(.authWall) = surface {
            // The wall is persistent and actionable: carry its explanation onto
            // the list banner instead of the generic refresh-failed text.
            conversationsRefreshFailureMessage = ChatAPIError.authWall.errorDescription
        }
        conversationsRefreshFailed = true
        recordAdvisoryFailure(operation: operation)
    }

    /// Optimistically surface the active conversation in the list the instant the
    /// user sends, so a brand-new chat appears immediately (and an existing one
    /// bumps to the top) without waiting for a server round-trip or notification.
    ///
    /// The authoritative `refreshRecentConversations` that runs on turn
    /// completion reconciles this row by `conversationID` — the server summary
    /// replaces it, so there is no duplication — and if that refresh ever races
    /// ahead of persistence the optimistic row is preserved as `untouched`, so
    /// the new chat never flickers out of the list.
    private func upsertLocalConversationSummary(conversationID: String, lastMessage: String) {
        let preview = String(lastMessage.prefix(Self.conversationPreviewMaxLength))
        let existing = conversations.first { $0.conversationID == conversationID }
        let summary = ChatConversationSummary(
            conversationID: conversationID,
            lastMessage: preview,
            lastTimestamp: Date(),
            messageCount: (existing?.messageCount ?? 0) + 1,
            // Keep the existing label while the bump is pending; the server
            // refreshes it once the conversation goes quiet.
            summary: existing?.summary
        )
        conversations.removeAll { $0.conversationID == conversationID }
        conversations.insert(summary, at: 0)
    }

    /// Undo an optimistic summary when starting the turn failed before anything
    /// was persisted. A brand-new conversation (`previous == nil`) is dropped so
    /// it doesn't linger as a phantom; an existing conversation is restored to
    /// its pre-send summary (preview/timestamp), re-inserted in recency order, so
    /// the failed bump doesn't stay pinned at the top with never-persisted text
    /// (the freshness guard in `refreshRecentConversations` would otherwise keep
    /// the newer optimistic row).
    /// Roll back the optimistic summary unless a superseding send for the same
    /// conversation (a different in-flight turn) still owns it — that turn will
    /// reconcile or roll back its own row. ``turnID`` is the failing turn, whose
    /// own pending entry is ignored (it is cleared by ``runSendTurn``'s defer).
    private func rollbackOptimisticSummaryIfUnowned(
        conversationID: String,
        turnID: String,
        to previous: ChatConversationSummary?
    ) {
        let ownedByAnotherTurn = optimisticPendingByTurnID.contains {
            $0.key != turnID && $0.value == conversationID
        }
        if ownedByAnotherTurn {
            return
        }
        rollbackOptimisticSummary(conversationID: conversationID, to: previous)
    }

    private func rollbackOptimisticSummary(
        conversationID: String,
        to previous: ChatConversationSummary?
    ) {
        conversations.removeAll { $0.conversationID == conversationID }
        guard let previous else {
            return
        }
        let insertIndex =
            conversations.firstIndex { $0.lastTimestamp < previous.lastTimestamp }
            ?? conversations.endIndex
        conversations.insert(previous, at: insertIndex)
    }

    /// Drives the conversation list selection binding in the sidebar.
    ///
    /// In compact width, `NavigationSplitView` writes `nil` here when the user
    /// taps Back out of a conversation. Honoring that nil clears the row
    /// highlight so the same conversation can be reopened with a single tap.
    /// Swallowing it (the previous behavior) left the row stuck selected, and
    /// because the selection value never changed, tapping it again was a no-op.
    func updateSelection(_ id: String?) {
        conversationSelection = id
        guard let id else {
            return
        }
        // Weakly captured for the same reason as the resync/refresh effect tasks: a
        // discarded model must not be held alive (blocking `deinit`) by an in-flight
        // `selectConversation` load; if it's gone the selection is moot.
        Task { [weak self] in await self?.selectConversation(id) }
    }

    func selectConversation(_ id: String, shouldLoadMessages: Bool = true) async {
        // The main composer doubles as the steer input and is shared across
        // conversations, so on an actual switch its contents are set aside with
        // the conversation they were written in: steer text typed for the
        // previous turn must not leak into — and be sent in — the newly selected
        // thread. Restoring the current conversation (id unchanged) keeps any
        // draft the user is typing.
        let isSwitchingConversation = id != conversationID
        let queuedStopTurnID = activeTurnSession.flatMap { session in
            stopAfterRegistrationByTurnID[session.turnID] == nil ? nil : session.turnID
        }
        cancelStream(sendQueuedStopCancel: false)
        // Tear down the previous conversation's follow loop NOW, before the
        // `await loadMessages` below suspends. `cancelStream` only cancels the
        // send task; without this the old conversation's still-live follow loop
        // would keep delivering events across the suspension and mutate the new
        // conversation's shared state (merging its rows, polluting the ack cursor,
        // appending stray bubbles). `startLiveEvents` re-cancels and restarts it.
        syncCoordinator.cancelFollowStream(
            reason: isSwitchingConversation ? .conversationSwitch : .initial
        )
        highestAppliedSeq = nil
        liveFollowBubbleByTurnID.removeAll()
        endedTurnIDs.removeAll()
        endedTurnStatusByTurnID.removeAll()
        turnEndedEpochByTurnID.removeAll()
        resetTurnControlState()
        displayedMessageNewerOffset = 0
        hasMoreEarlierMessagesOnServer = false
        oldestLoadedPersistedMessageID = nil
        persistedBackendMessages.removeAll()
        persistedMessagesConversationID = nil
        isLoadingEarlierMessages = false
        messageLoadEpoch += 1
        lastAppliedHistoryFetchSeq = historyFetchSeq
        if isSwitchingConversation {
            clearHeldRoutedPrompts(notMatching: id)
            swapDraft(leaving: conversationID, entering: id)
            setPendingDelegations([])
            clearConversationIdentity()
        }
        conversationID = id
        syncHeldRoutedPrompts()
        conversationSelection = id
        // Clear the launch-draft sentinel when opening a saved conversation so
        // currentConversationID() returns the real id and the follow stream is managed.
        opensGeneratedLaunchDraft = false
        // The relevance flip above (launch-draft → real conversation) changes what
        // `channelsAreLive` requires — an activity-only-live launch draft now also
        // needs a follow stream that has not started yet. Notify the coordinator so
        // its warning grace arms on this live→non-live transition and holds `.live`
        // through message loading instead of flashing the warning.
        syncCoordinator.noteConversationRelevanceChanged()
        persistConversationID()
        mobileShowsConversationList = false
        // Mark loading synchronously, before the first suspension below, so the
        // composer is gated (see `canSendDraft`) for the entire switch — the
        // thread's profile isn't adopted until `loadMessages` returns, and a send
        // before then would go out under the previous profile. `loadMessages`
        // clears this flag when it finishes.
        if shouldLoadMessages {
            isLoadingMessages = true
        }
        if let queuedStopTurnID {
            _ = await cancelStopQueuedBeforeRegistration(for: queuedStopTurnID)
        }
        // Load persisted history BEFORE starting the live-events follow loop. The
        // follow stream now renders live tokens into local bubbles, and
        // `loadMessages` does a full `messages =` replace — starting the loop
        // first lets a token bubble render and then be wiped by the history load
        // (its mapping left dangling). Loading first means live tokens only ever
        // append onto already-loaded history.
        if shouldLoadMessages {
            guard !Task.isCancelled, isScreenVisible, conversationID == id else {
                if activeMessageLoads == 0 {
                    isLoadingMessages = false
                }
                return
            }
            await loadMessages(conversationID: id)
            guard !Task.isCancelled, isScreenVisible else {
                return
            }
            // Adopt the opened conversation's profile so follow-ups continue in
            // it. Guarded on the id still being active because `loadMessages`
            // suspends and the user may have switched away meanwhile.
            if conversationID == id {
                adoptConversationProfile()
                adoptConversationModelTier()
            }
        }
        guard !Task.isCancelled, isScreenVisible, conversationID == id else {
            return
        }
        if !isCoveredByPushedConversation {
            startLiveEvents(reason: isSwitchingConversation ? .conversationSwitch : .initial)
            Task { [weak self] in await self?.loadPendingDelegations() }
        }
    }

    /// Set the active profile from the conversation just loaded into `messages`.
    ///
    /// The backend filters a conversation's LLM history by `processing_profile_id`
    /// (see `get_recent_history`), so the active profile must match the one the
    /// thread's turns were sent under or the assistant loads none of the prior
    /// history. The most recent USER message carries the entry profile the user
    /// actually selected for the thread (a delegated sub-turn's reply may be
    /// tagged with the delegate's profile, so user messages are the reliable
    /// signal). An empty conversation, or one whose messages predate profile
    /// tagging, falls back to the preferred profile.
    ///
    /// Home and pushed conversations take the server's word first: a thread's
    /// opening request is not a user message, so its messages alone would
    /// leave it on the preferred profile and outside its own history. Home
    /// with no history yet runs on the server's default profile.
    private func adoptConversationProfile() {
        let conversationProfile = messages.last {
            $0.role == .user && $0.processingProfileID != nil
        }?.processingProfileID
        if role != .standalone, !hasConversationMetadata {
            // Nothing to adopt yet; sending stays closed until the server has
            // described the conversation (see `awaitsConversationMetadata`).
            return
        }
        switch role {
        case .standalone:
            selectedProfileID = conversationProfile ?? preferredProfileID
        case .home:
            // Home always runs on the default profile, whatever its latest row
            // ran on (as on the web).
            selectedProfileID = defaultProfileID
        case .pushed:
            selectedProfileID = threadSummary?.profileID ?? serverConversationProfileID
                ?? conversationProfile ?? preferredProfileID
        }
    }

    /// Whether the server has said this is an ordinary conversation. A thread
    /// opened by a link is not known to be a thread until its history loads,
    /// so controls meant only for ordinary conversations wait for this.
    var isConfirmedOrdinaryConversation: Bool {
        conversationKind == .conversation && threadSummary == nil
    }

    /// Restore the tier the conversation just loaded is on, for its profile.
    ///
    /// The server continues a person's chosen tier on every turn that names
    /// none, and records on each reply who chose the tier it ran at. So the
    /// tier in force is the latest reply's, when the user chose it and it is
    /// not the profile's default (choosing the default is how a chosen tier is
    /// left). Without this a reopened thread would show the default while its
    /// turns still ran at the chosen tier.
    private func adoptConversationModelTier() {
        // A tier chosen in Home held for its own turn only (see
        // `modelTierForSend`), so reopening Home starts on the default.
        guard role != .home, !hasExplicitModelTierSelection else {
            return
        }
        let latest = messages.last {
            $0.role == .assistant
                && $0.processingProfileID == selectedProfileID
                && $0.modelTierSource != nil
        }
        // A tier the profile no longer offers is not restored: the server
        // already continues such a conversation on the default, and naming the
        // tier on the next send would be refused.
        guard let tier = serverConversationModelTier ?? latest.flatMap(Self.chosenModelTier(of:)),
              tier != defaultModelTierID,
              selectableModelTiers.contains(where: { $0.id == tier })
        else {
            return
        }
        modelTierChoice = tier
        namesModelTier = true
    }

    /// The tier the person chose for the turn `message` ended, if they chose
    /// one. A live experiment covering their chosen tier serves the turn on its
    /// own arm, but keeps the choice as the requested tier, which the server
    /// goes on continuing.
    nonisolated static func chosenModelTier(of message: ChatMessage) -> String? {
        switch message.modelTierSource {
        case "user":
            message.modelTier
        case "experiment":
            message.modelTierRequested
        default:
            nil
        }
    }

    func startNewConversation(preservingDraft: Bool = false) {
        cancelStream()
        syncCoordinator.cancelFollowStream(reason: .newConversation)
        highestAppliedSeq = nil
        liveFollowBubbleByTurnID.removeAll()
        endedTurnIDs.removeAll()
        endedTurnStatusByTurnID.removeAll()
        turnEndedEpochByTurnID.removeAll()
        resetTurnControlState()
        displayedMessageNewerOffset = 0
        hasMoreEarlierMessagesOnServer = false
        oldestLoadedPersistedMessageID = nil
        persistedBackendMessages.removeAll()
        isLoadingEarlierMessages = false
        messageLoadEpoch += 1
        lastAppliedHistoryFetchSeq = historyFetchSeq
        if !preservingDraft {
            swapDraft(leaving: conversationID, entering: nil)
        }
        let nextConversationID = Self.generateConversationID()
        clearHeldRoutedPrompts(notMatching: nextConversationID)
        conversationID = nextConversationID
        syncHeldRoutedPrompts()
        conversationSelection = conversationID
        setPendingDelegations([])
        clearConversationIdentity()
        if role != .standalone {
            conversationKind = .conversation
            hasConversationMetadata = true
        }
        messages = []
        persistedMessagesConversationID = nil
        composerFocusRequestID = UUID()
        mobileShowsConversationList = false
        // A brand-new conversation has no history to load, so it is never in a
        // loading state. Clear the flag explicitly: starting a new conversation
        // supersedes any in-flight `selectConversation` whose `loadMessages` will
        // early-return (leaving the flag set) now that it is no longer the active
        // conversation. Without this the composer would stay gated and a deep-link
        // auto-send would be dropped (see `canSendDraft`/`sendDraft`).
        isLoadingMessages = false
        // A brand-new conversation runs under the user's preferred profile, not
        // whatever an existing thread we were viewing was pinned to.
        selectedProfileID = preferredProfileID
        persistConversationID()
        // A brand-new conversation has no server-side row yet, so there is nothing
        // to follow: opening a follow stream on this client-generated id would just
        // 404-loop the reconnect backoff and pin the connection indicator to
        // `.degraded` (a permanent "Live updates degraded" warning + reconnect
        // spinner) even though the first send streams fine over its own transport.
        // Mark it a generated launch draft — exactly like a fresh thread opened at
        // launch (see init) — so `currentConversationID()` returns nil (liveness
        // falls back to the account-global activity stream) and the follow stream is
        // deferred until the first accepted turn makes the conversation server-backed
        // (see `runSendTurn`, which flips this flag and starts following then).
        opensGeneratedLaunchDraft = true
    }

    private func clearConversationIdentity() {
        conversationKind = nil
        threadSummary = nil
        serverConversationProfileID = nil
        serverConversationModelTier = nil
        hasConversationMetadata = false
        conversationMetadataLoadFailed = false
        browserLiveView.reset()
    }

    var isBrowserProfile: Bool {
        if let profile = profiles.first(where: { $0.id == selectedProfileID }) {
            return profile.hasBrowserView
        }
        return selectedProfileID.contains("browser")
    }

    var isBrowserActivityRunning: Bool {
        isStreaming
            || !knownRunningTurnIDs.isEmpty
            || (isBrowserProfile && pendingDelegations.contains { $0.status != "completed" && $0.status != "failed" })
    }

    /// Load the open conversation again after the load that would have
    /// described it failed, adopting its profile once it succeeds.
    func retryConversationLoad() async {
        guard let conversationID else {
            return
        }
        await selectConversation(conversationID, shouldLoadMessages: true)
    }

    private func resetTurnControlState() {
        activeTurnSession = nil
        reattachedRunningTurnID = nil
        registeredTurnIDs.removeAll()
        pendingStopTurnIDs.removeAll()
        stopRequestedTurnIDs.removeAll()
        pendingSteersByTurnID.removeAll()
        nonSteerableTurnIDs.removeAll()
        followUpConflictHopsByPrompt.removeAll()
        inFlightSteers.removeAll()
        awaitingEchoSteers.removeAll()
        queuedFollowUpSteers.removeAll()
        followUpConflictHopsByPrompt.removeAll()
        remotePendingSteers.removeAll()
        localUserInputConversationIDByMessageID.removeAll()
        representedPersistedUserInputEchoCounts.removeAll()
        steerErrorMessage = nil
        stopWarningMessage = nil
        // A failed send and its inline banner are scoped to the thread they
        // occurred on; switching away or starting fresh clears both so a stale
        // retry bubble / banner can't linger over an unrelated conversation.
        failedSends.removeAll()
        threadInlineMessage = nil
        userQuestionsByID.removeAll()
    }

    func changeProfile(to profileID: String) {
        // Skip only a true no-op: the chosen profile is both the preferred one and
        // already active. Picking the current preferred while viewing a
        // conversation pinned to a different profile must still start a fresh chat
        // in the chosen profile rather than silently doing nothing.
        guard preferredProfileID != profileID || selectedProfileID != profileID else {
            return
        }
        preferredProfileID = profileID
        PreferredProfile.store(profileID)
        if isEmptyUnsentConversation {
            // Nothing has been said yet, so there is no context to separate and a
            // fresh conversation would only churn the id. Switch in place.
            selectedProfileID = profileID
            return
        }
        // startNewConversation sets `selectedProfileID` to the preferred profile.
        // The user is mid-composing the message they'll send under the new
        // profile, so the draft (text and attachments) carries over.
        startNewConversation(preservingDraft: true)
    }

    /// The profile the active conversation runs under, when the profile list has
    /// loaded and still describes it.
    private var selectedProfile: ChatProfile? {
        profiles.first { $0.id == selectedProfileID }
    }

    /// The intelligence levels the active profile lets the user choose between,
    /// in configuration order. Empty for a profile pinned to one model, and while
    /// the profile list is still loading.
    var availableModelTiers: [ChatModelTier] {
        selectedProfile?.modelTiers ?? []
    }

    /// The specific models the active profile may also run on, offered apart
    /// from the intelligence levels.
    var availableModelPresets: [ChatModelTier] {
        selectedProfile?.modelPresets ?? []
    }

    /// Every tier the user may choose for the active profile.
    var selectableModelTiers: [ChatModelTier] {
        selectedProfile?.selectableModelTiers ?? []
    }

    /// The tier the active profile runs at when a request names none.
    var defaultModelTierID: String? {
        selectedProfile?.defaultModelTier
    }

    /// Whether the active profile gives the user a decision to make. One tier is
    /// not a choice, so the intelligence control is hidden rather than dead.
    var offersModelTierChoice: Bool {
        selectedProfile?.offersModelTierChoice ?? false
    }

    private nonisolated static func modelTierLabels(
        from profiles: [ChatProfile]
    ) -> [String: String] {
        var labels: [String: String] = [:]
        for profile in profiles {
            for tier in profile.selectableModelTiers where labels[tier.id] == nil {
                labels[tier.id] = tier.label
            }
        }
        return labels
    }

    /// Whether the intelligence control accepts a choice right now.
    ///
    /// It does not while a turn runs. The composer doubles as the steer box in
    /// that state, so the next thing the user sends folds into the running turn —
    /// whose tier was frozen when it started and cannot be changed — rather than
    /// starting a turn the selection could apply to. Offering a live control
    /// there would let "applies to your next message" mean a message that ran at
    /// the old tier. The profile picker is unavailable mid-turn for the same
    /// reason.
    var canSelectModelTier: Bool {
        offersModelTierChoice && !isStreaming
    }

    /// Record the user's intelligence selection for this conversation.
    ///
    /// Choosing the profile's default is choosing nothing, so it clears the
    /// choice rather than storing a selection that happens to name the default.
    /// A tier the active profile does not offer clears it too — the menu cannot
    /// produce one, but a profile whose tiers narrowed under a held selection
    /// must not keep sending it.
    func selectModelTier(_ tierID: String?) {
        hasExplicitModelTierSelection = true
        guard let tierID,
              tierID != defaultModelTierID,
              selectableModelTiers.contains(where: { $0.id == tierID })
        else {
            modelTierChoice = nil
            return
        }
        modelTierChoice = tierID
    }

    /// Drop the selection when the conversation or profile it was made in changes.
    private func clearModelTierChoiceIfScopeChanged(_ scopeChanged: Bool) {
        guard scopeChanged else {
            return
        }
        modelTierChoice = nil
        namesModelTier = false
        hasExplicitModelTierSelection = false
    }

    /// The tier this send names.
    ///
    /// A chosen tier goes on every send, so the turn runs at what the control
    /// shows whatever the server last recorded. The default is sent as nothing
    /// until the conversation has been on a chosen tier; after that it is
    /// named, which is how the server is told to leave one.
    ///
    /// Called once the turn is being built, so a submission rejected before that
    /// point (an empty draft, an attachment still uploading) changes nothing.
    ///
    /// In Home a choice applies to the one turn it was made for and then goes
    /// back to the profile's default: Home is everlasting, so a sticky tier
    /// would quietly carry one deep request onto every later quick question.
    /// Naming nothing afterwards is how Home leaves it, so nothing is named.
    private func modelTierForSend() -> String? {
        if role == .home {
            let tier = modelTierChoice
            modelTierChoice = nil
            return tier
        }
        let tier = modelTierChoice ?? (namesModelTier ? defaultModelTierID : nil)
        namesModelTier = namesModelTier || modelTierChoice != nil
        return tier
    }

    /// True for a conversation that exists only on this client and holds no turns:
    /// a launch draft or one from `startNewConversation`, before its first send.
    ///
    /// `opensGeneratedLaunchDraft` is the load-bearing part. `messages.isEmpty`
    /// alone is not enough: an existing thread reads as empty for the window
    /// between `selectConversation` and its `loadMessages` returning, and treating
    /// that as fresh would pin a real thread to a new profile — which
    /// `adoptConversationProfile` would then immediately contradict when the
    /// history landed.
    private var isEmptyUnsentConversation: Bool {
        opensGeneratedLaunchDraft && messages.isEmpty && !isLoadingMessages && !isStreaming
    }

    @discardableResult
    func loadMessages(conversationID: String? = nil, userInitiated: Bool = true) async -> Bool {
        guard let id = conversationID ?? self.conversationID else {
            return false
        }
        messageLoadEpoch += 1
        activeMessageLoads += 1
        isLoadingMessages = true
        // Reset on EVERY exit, including the stale-selection guards below: a
        // conversation switch during the await returns early, and a leaked
        // `isLoadingMessages` would permanently disable the composer on the thread
        // the user moved to. Reachable when a delayed advisory retry lands after a
        // switch. Loads can overlap (a follow-stream catch-up alongside a resync
        // or retry), and each replaces `messages` wholesale, so the flag clears
        // only when the LAST one settles: a send started while another load is
        // still in flight would have its optimistic bubbles replaced away.
        defer {
            activeMessageLoads -= 1
            if activeMessageLoads == 0 {
                isLoadingMessages = false
            }
        }
        let snapshotStartEpoch = turnLifecycleEpoch
        historyFetchSeq += 1
        let fetchSeq = historyFetchSeq
        do {
            let response = try await apiClient.getMessages(
                conversationID: id,
                includeConversationProfile: role != .standalone
            )
            // The user may have switched conversations during the network await;
            // applying this thread's rows now would clobber the one they moved to.
            // (`self.` is required: the `conversationID` parameter shadows it.)
            guard self.conversationID == id else {
                return false
            }
            // A newer history load or delta merge already applied for this
            // conversation while this full load was in flight; applying this
            // older snapshot would erase the newer reply.
            guard fetchSeq > lastAppliedHistoryFetchSeq else {
                return false
            }
            lastAppliedHistoryFetchSeq = fetchSeq
            if role != .standalone {
                conversationKind = response.conversationKind
                threadSummary = response.thread
                serverConversationProfileID = response.latestUserProfileID
                serverConversationModelTier = response.conversationModelTier
                hasConversationMetadata = true
                conversationMetadataLoadFailed = false
            }
            let effectiveActiveTurns = filterNonStaleActiveTurns(
                response.activeTurns,
                snapshotStartEpoch: snapshotStartEpoch
            )
            hasMoreEarlierMessagesOnServer = response.hasMoreBefore
            persistedBackendMessages = response.messages
            oldestLoadedPersistedMessageID = persistedBackendMessages.compactMap { Int($0.internalID) }.first
            let runningTurnIDs = Self.runningTurnIDs(in: effectiveActiveTurns)
            let rendered = Self.renderMessages(
                from: persistedBackendMessages,
                runningTurnIDs: runningTurnIDs
            )
            let combined = withLiveFollowBubbles(
                rendered,
                conversationID: id,
                runningTurnIDs: runningTurnIDs
            )
            reconcileUserQuestions(from: combined, authoritative: rendered, replace: true)
            replaceMessagesPreservingPagedBackWindow(combined)
            persistedMessagesConversationID = response.messages.isEmpty ? nil : id
            if role != .standalone {
                adoptConversationProfile()
                adoptConversationModelTier()
            } else {
                if messages.contains(where: { $0.role == .user && $0.processingProfileID != nil }) {
                    adoptConversationProfile()
                }
                adoptConversationModelTier()
            }
            browserLiveView.apply(frame: response.browserView)
            await attachDiscoveredActiveTurns(
                effectiveActiveTurns,
                snapshotStartEpoch: snapshotStartEpoch,
                conversationID: id
            )
            guard self.conversationID == id else {
                return false
            }
            errorMessage = nil
            // A prior failed load of THIS thread may have left a stale inline banner
            // (e.g. an access-changed 403 or a load error). The thread just reloaded
            // successfully, so clear it — matching the documented "cleared when the
            // thread reloads" contract; otherwise it lingers over fresh content.
            threadInlineMessage = nil
            recordAdvisorySuccess(operation: .messagesLoad)
            return true
        } catch {
            guard !Self.isCancellation(error) else {
                return false
            }
            guard self.conversationID == id else {
                return false
            }
            if role != .standalone, !hasConversationMetadata {
                conversationMetadataLoadFailed = true
            }
            if userInitiated {
                handleUserReadFailure(
                    operation: .messagesLoad,
                    reason: .messagesLoad,
                    conversationID: id,
                    error: error
                )
            } else {
                handleAdvisoryReadFailure(
                    operation: .messagesLoad,
                    conversationID: id,
                    error: error,
                    retry: { [weak self] in _ = await self?.loadMessages(conversationID: id, userInitiated: false) }
                )
            }
            errorReporter.report(error, component: "Chat.messages")
            return false
        }
    }

    /// Tail-attach to a turn the server reports as still running in `active_turns`
    /// for the SELECTED conversation but for which this client holds no local
    /// session — e.g. a turn started on another device, or one whose own send task
    /// gave up before it finished. Renders a progressive placeholder so the
    /// always-on follow stream tails its remaining tokens live; the missed prefix
    /// is supplied by the canonical history replacement at `turn_ended` (see
    /// `finalizeLiveFollowBubble` / `reconcileLiveFollowBubbles`). No mid-turn
    /// prefix reconstruction is attempted — tail-only, matching server semantics.
    ///
    /// Deliberately narrow to avoid disturbing the pinned send/follow behavior:
    /// - a turn THIS device is actively sending (`isSendActivelyStreaming`) is
    ///   skipped; its send path owns rendering, and a follow bubble would duplicate
    ///   it;
    /// - a turn already ended, or already mapped to a live-follow bubble, is
    ///   skipped (the placeholder is idempotent, but this keeps intent clear);
    /// - only turns the server marks running are attached.
    ///
    /// A SUSPENDED session (its transport torn down for a background but its
    /// `ActiveTurnSession` preserved) is reconciled here against the authoritative
    /// snapshot before the foreign-turn loop: see `reconcileSuspendedSession`.
    /// Filter out turns reported as running by a snapshot that started before
    /// this client observed `turn_ended` for them, so a delayed HTTP snapshot
    /// racing the follow stream can never resurrect a finished turn.
    private func filterNonStaleActiveTurns(
        _ activeTurns: [ChatActiveTurnInfo],
        snapshotStartEpoch: Int
    ) -> [ChatActiveTurnInfo] {
        activeTurns.filter { turn in
            guard let endedEpoch = turnEndedEpochByTurnID[turn.turnID] else {
                return true
            }
            return endedEpoch <= snapshotStartEpoch
        }
    }

    private func attachDiscoveredActiveTurns(
        _ activeTurns: [ChatActiveTurnInfo],
        snapshotStartEpoch: Int,
        conversationID: String
    ) async {
        let initialActiveTurns = filterNonStaleActiveTurns(
            activeTurns,
            snapshotStartEpoch: snapshotStartEpoch
        )
        knownRunningTurnIDs = Self.runningTurnIDs(in: initialActiveTurns)
        serverRunningTurnIDs = knownRunningTurnIDs
        syncNonSteerableTurnIDs(from: initialActiveTurns)
        await reconcileSuspendedSession(against: initialActiveTurns)
        // `reconcileSuspendedSession` may suspend while flushing queued
        // stop/steer HTTP requests. Re-check the conversation selection and
        // re-fence against `turnLifecycleEpoch` so a turn that ended during
        // that suspension is never resurrected from the pre-await snapshot.
        guard self.conversationID == conversationID else {
            return
        }
        let effectiveActiveTurns = filterNonStaleActiveTurns(
            initialActiveTurns,
            snapshotStartEpoch: snapshotStartEpoch
        )
        knownRunningTurnIDs = Self.runningTurnIDs(in: effectiveActiveTurns)
        serverRunningTurnIDs = knownRunningTurnIDs
        syncNonSteerableTurnIDs(from: effectiveActiveTurns)
        if activeTurnSession == nil, let reattachedRunningTurnID,
           !effectiveActiveTurns.contains(where: {
               $0.turnID == reattachedRunningTurnID && $0.status == "running"
           }) {
            clearReattachedSession()
        }
        for turn in effectiveActiveTurns {
            guard turn.status == "running",
                  turn.turnID != activeTurnSession?.turnID,
                  liveFollowBubbleByTurnID[turn.turnID] == nil
            else {
                continue
            }
            if endedTurnIDs.contains(turn.turnID) {
                endedTurnIDs.remove(turn.turnID)
            }
            // If this turn previously failed locally before the server reported
            // it running (e.g. POST timed out after server acceptance), retire
            // its failed placeholder/retry state before attaching live-follow so
            // the turn never renders duplicate assistant bubbles.
            failedSends.removeValue(forKey: turn.turnID)
            messages.removeAll { $0.id.hasPrefix("local_assistant_") && $0.turnID == turn.turnID }
            _ = makeLiveFollowBubble(for: turn.turnID)
        }
        // Hydrate any steering messages queued server-side on running turns so
        // foreground resync or opening a conversation mid-turn shows them.
        remotePendingSteers = effectiveActiveTurns
            .filter { $0.status == "running" }
            .flatMap { turn in
                turn.pendingSteers.map { steer in
                    RemotePendingSteer(
                        content: steer.content,
                        inputID: steer.inputID,
                        turnID: turn.turnID,
                        seq: nil
                    )
                }
            }
    }

    private func syncNonSteerableTurnIDs(from activeTurns: [ChatActiveTurnInfo]) {
        for turn in activeTurns {
            if turn.status == "running" {
                if !turn.steerable {
                    nonSteerableTurnIDs.insert(turn.turnID)
                }
            } else {
                nonSteerableTurnIDs.remove(turn.turnID)
            }
        }
    }

    /// Reconcile a SUSPENDED send session (transport gone, `isStreaming` false, but
    /// `ActiveTurnSession` preserved for reattach — see `suspendActiveSend`) against
    /// the server's authoritative `active_turns` snapshot on foreground.
    ///
    /// - If the session's turn is STILL running server-side, restore the composer's
    ///   steer/stop mode (`isStreaming = true`) and mark it reattached so its live
    ///   rendering flows through the follow stream (`isSendActivelyStreaming` stays
    ///   false, so this restore never re-suppresses the reattach). Without this the
    ///   composer keys off `isStreaming` alone and would let the user fire a second
    ///   NORMAL send into the same conversation, overlapping the running turn. A
    ///   live-follow bubble is created so the always-on follow stream tails the
    ///   turn's remaining tokens — the send path that used to own rendering is gone.
    /// - If the session's turn is NO LONGER in `active_turns`, it finished
    ///   server-side while backgrounded: clear the session so the composer returns
    ///   to a normal send. The history merge that just ran surfaces the reply.
    ///
    /// A no-op while a send is actively streaming (`isSendActivelyStreaming`): that
    /// session owns its transport and must not be reconciled away mid-send.
    private func reconcileSuspendedSession(against activeTurns: [ChatActiveTurnInfo]) async {
        guard !isSendActivelyStreaming, let session = activeTurnSession else {
            return
        }
        let stillRunning = activeTurns.contains {
            $0.turnID == session.turnID && $0.status == "running"
        }
        if stillRunning {
            guard !endedTurnIDs.contains(session.turnID) else {
                clearReattachedSession()
                return
            }
            reattachedRunningTurnID = session.turnID
            isStreaming = true
            if liveFollowBubbleByTurnID[session.turnID] == nil {
                _ = makeLiveFollowBubble(for: session.turnID)
            }
            // The reattached turn has NO live send task: the suspended session's
            // transport was torn down, and the follow stream (not a send task) now
            // renders it. Stop/steer branch on `registeredTurnIDs`, and the send
            // task that used to flush the pre-registration queues is gone — so a
            // turn left unregistered would silently swallow Stop/steer into
            // `stopAfterRegistrationByTurnID`/`pendingSteersByTurnID` forever. Mark
            // it registered so the controls take the normal request path, and flush
            // anything queued before this reattach through that same path.
            registeredTurnIDs.insert(session.turnID)
            await flushQueuedControlsForReattachedTurn(session.turnID)
        } else if reattachedRunningTurnID == session.turnID || streamTask == nil {
            // Not running server-side: either a turn we had reattached that has
            // since ended, or a suspended session whose turn finished while
            // backgrounded. Retire it so the composer leaves steer/stop mode.
            if reattachedRunningTurnID != session.turnID {
                // A pure suspended turn (not a reattached one, which finalizes via
                // its live-follow bubble). A turn that finished while backgrounded
                // brings its reply in this merge's delta, which replaces the
                // placeholder; a turn whose initial POST never registered brings an
                // EMPTY delta, whose early return in `mergeNewMessages` skips the
                // `local_` drop — leaving the optimistic assistant bubble stranded
                // in `running` forever. Remove it here so it can't spin indefinitely.
                removeLocalAssistantPlaceholder(session.assistantMessageID)
            }
            clearReattachedSession()
        }
    }

    /// Flush stop/steer requests that were queued before a suspended turn was
    /// reattached, now that it is registered. Mirrors the send task's
    /// post-registration flush: a queued stop wins over queued steers (a stopped
    /// turn takes no further steers); otherwise each queued steer is submitted in
    /// order. The reattached turn owns no send task, so this is the only place the
    /// queues get drained for it.
    private func flushQueuedControlsForReattachedTurn(_ turnID: String) async {
        let conversationID = activeTurnSession?.conversationID ?? self.conversationID
        guard let conversationID else {
            return
        }
        let activeTurn = ActiveChatTurn(turnID: turnID, conversationID: conversationID)
        let pendingSteers = pendingSteersByTurnID.removeValue(forKey: turnID) ?? []
        let hadPendingStop = pendingStopTurnIDs.remove(turnID) != nil
        if hadPendingStop {
            detachPendingSteers(pendingSteers, requeue: false)
            do {
                let secured = try await requestStopWithRetry(activeTurn)
                if !secured, shouldSurfaceStopWarning(for: activeTurn) {
                    stopWarningMessage =
                        "Stop could not be confirmed. Pending approvals from this turn may still be active."
                }
            } catch {
                if shouldSurfaceStopWarning(for: activeTurn) {
                    // Match `stopTurn`'s M3 inline surface: a stop failure shows on
                    // the stop-warning line under the composer, never a modal (§4.5).
                    let message = "Could not stop the assistant. \(error.localizedDescription)"
                    stopWarningMessage = message
                    recordInlineActionFailure(message, operation: .stopTurn)
                }
                errorReporter.report(error, component: "Chat.stopTurn")
            }
            return
        }
        for prompt in pendingSteers {
            guard self.conversationID == conversationID else {
                recoverSteerAsDraft(prompt, inConversation: conversationID)
                continue
            }
            do {
                let result = try await requestSteerWithRetry(activeTurn, prompt: prompt)
                await handleSteerSubmissionResult(result, prompt: prompt, activeTurn: activeTurn)
            } catch {
                errorReporter.report(error, component: "Chat.steerTurn")
                guard activeTurnIdentity == activeTurn
                    || (self.conversationID == conversationID && activeTurnIdentity == nil)
                else {
                    if self.conversationID != conversationID {
                        recoverSteerAsDraft(prompt, inConversation: conversationID)
                    }
                    continue
                }
                removeInFlightSteer(prompt)
                removeAwaitingEchoSteer(prompt)
                steerErrorMessage = error.localizedDescription
            }
        }
    }

    /// Retire a reattached turn's end-of-turn state observed off the follow stream
    /// (a reattached turn has no send transport, so `finishStreaming` never runs for
    /// it). Only fires for the currently reattached turn.
    private func reconcileReattachedTurnEnded(_ turnID: String) {
        guard reattachedRunningTurnID == turnID else {
            return
        }
        clearReattachedSession()
    }

    /// Clear the reattached-session bookkeeping: drop the marker, leave steer/stop
    /// mode (`isStreaming = false`), and release the preserved session and its
    /// per-turn control state so the composer returns to a normal send.
    private func clearReattachedSession() {
        let turnID = activeTurnSession?.turnID ?? reattachedRunningTurnID
        reattachedRunningTurnID = nil
        isStreaming = false
        if let turnID {
            registeredTurnIDs.remove(turnID)
            pendingStopTurnIDs.remove(turnID)
            stopAfterRegistrationByTurnID.removeValue(forKey: turnID)
            stopRequestedTurnIDs.remove(turnID)
            pendingSteersByTurnID[turnID] = nil
            nonSteerableTurnIDs.remove(turnID)
        }
        activeTurnSession = nil
        remotePendingSteers.removeAll()
        // Leaving streaming mode: drain any follow-up steer queued against this
        // (reattached) turn, mirroring `finishStreaming`. A steer that resolved
        // `.finished` before the follow-stream `turn_ended` is queued but its
        // immediate drain no-ops while `isStreaming` is still true; without this the
        // cleared composer text would stay queued and never send.
        Task { [weak self] in
            await self?.sendNextQueuedFollowUpSteerIfReady()
        }
    }

    /// Bubbles for live-follow turns still held — mapped in
    /// `liveFollowBubbleByTurnID` because their canonical persisted row hasn't
    /// arrived yet. Held across a reload/merge so a streaming (or just-finished)
    /// reply isn't wiped before its persisted row reconciles it.
    private func heldLiveFollowBubbles() -> [ChatMessage] {
        let ids = Set(liveFollowBubbleByTurnID.values)
        return messages.filter { ids.contains($0.id) }
    }

    /// Drop the mapping for any live-follow turn whose canonical persisted row has
    /// now arrived in `persisted`, matched precisely by `turnID`. A
    /// `local_follow_<turnID>` bubble is the optimistic/live copy of that turn's
    /// reply; once the persisted row is present it is authoritative, so the local
    /// copy is released (and dropped by the `local_` filter on assignment). When
    /// the backend does not tag rows with a turn id (no `turnID` on any persisted
    /// row — a pre-`turn_id` server), fall back to releasing a turn once it has
    /// ended, so the optimistic bubble can't be left to duplicate the reply.
    private func reconcileLiveFollowBubbles(against persisted: [ChatMessage]) {
        let persistedTurnIDs = Set(persisted.compactMap(\.turnID))
        let backendTagsTurns = !persistedTurnIDs.isEmpty
        // A saved reply means frames still in flight would render it a second
        // time, so they are ignored unless the server says the turn is still
        // running, as it is when a steer continues it. A turn with only saved tool
        // rows has no reply yet, so its bubble stays.
        savedReplyTurnIDs.formUnion(Self.repliedTurnIDs(in: persisted))
        let reconciled = liveFollowBubbleByTurnID.keys.filter { turnID in
            hasFinishedWithSavedReply(turnID)
                || (persistedTurnIDs.contains(turnID) && endedTurnIDs.contains(turnID))
                || (!backendTagsTurns && endedTurnIDs.contains(turnID))
        }
        for turnID in reconciled {
            if let bubbleID = liveFollowBubbleByTurnID.removeValue(forKey: turnID) {
                pendingTextByMessageID[bubbleID] = nil
            }
        }
    }

    /// The turns whose reply has been saved: a persisted assistant row with text
    /// and no tool calls is how a turn finishes.
    static func repliedTurnIDs(in messages: [ChatMessage]) -> Set<String> {
        Set(messages.lazy
            .filter { message in
                message.id.hasPrefix("msg_") && message.role == .assistant && message.status != .failed
                    && message.toolCalls.isEmpty && !message.text.isEmpty
            }
            .compactMap(\.turnID))
    }

    private func hasFinishedWithSavedReply(_ turnID: String) -> Bool {
        savedReplyTurnIDs.contains(turnID) && !serverRunningTurnIDs.contains(turnID)
    }

    /// Remove live bubbles whose reply is already saved. A merge that brings new
    /// rows does this as it replaces the list, but one with nothing new returns
    /// early, and a bubble made from a late frame has no later merge to clear it.
    private func retireBubblesWithSavedReplies() {
        savedReplyTurnIDs.formUnion(Self.repliedTurnIDs(in: messages))
        let ownTurn = isSendActivelyStreaming ? activeTurnSession?.turnID : nil
        let stale = messages.filter { message in
            guard message.id.hasPrefix("local_"), message.role == .assistant,
                  let turnID = message.turnID
            else {
                return false
            }
            return hasFinishedWithSavedReply(turnID) && turnID != ownTurn
        }
        guard !stale.isEmpty else {
            return
        }
        let staleIDs = Set(stale.map(\.id))
        for message in stale {
            if let turnID = message.turnID {
                markTurnEnded(turnID, status: nil)
                knownRunningTurnIDs.remove(turnID)
                liveFollowBubbleByTurnID[turnID] = nil
            }
            pendingTextByMessageID[message.id] = nil
            syncBreadcrumb("Chat.stateAnomaly", [
                "kind": "bubble_after_saved_reply",
                "turn_id": message.turnID ?? "none",
                "bubble_running": String(message.status == .running),
            ])
        }
        replaceMessagesPreservingPagedBackWindow(messages.filter { !staleIDs.contains($0.id) })
    }

    /// A send that lost its connection but whose reply was saved did not fail:
    /// its response was lost, not its turn. Retire the failure rather than leave
    /// Retry on a reply that arrived. A failure the server itself reported stays,
    /// because its saved row is the failure.
    private func retireFailuresWithSavedReplies() {
        let replied = Self.repliedTurnIDs(in: messages)
        for (turnID, failed) in failedSends where replied.contains(turnID) && !failed.reportedByServer {
            failedSends[turnID] = nil
            syncBreadcrumb("Chat.stateAnomaly", ["kind": "failure_with_saved_reply", "turn_id": turnID])
        }
    }

    /// Reconcile against the rendered persisted rows, then combine them with the
    /// still-held live-follow bubbles and local user-input echoes. A single
    /// in-progress reply lands last (its bubble was created after every persisted
    /// row), and two overlapping turns keep their relative order instead of the
    /// older one being forced after the newer finished one. A local user echo for
    /// the same turn is kept before its assistant bubble even when its timestamp
    /// is newer because it arrived after the first token. The index tiebreaker
    /// keeps a stable order for equal timestamps (preserving backend order).
    private func withLiveFollowBubbles(
        _ base: [ChatMessage],
        conversationID id: String,
        runningTurnIDs: Set<String> = []
    ) -> [ChatMessage] {
        reconcileLiveFollowBubbles(against: base)
        let heldMessages = heldLocalUserInputEchoes(against: base)
            + heldLiveFollowBubbles()
            + reconcileAndHoldFailedSendBubbles(
                against: base,
                conversationID: id,
                runningTurnIDs: runningTurnIDs
            )
        guard !heldMessages.isEmpty else {
            return base
        }
        let baseIDs = Set(base.map(\.id))
        let combined = base + heldMessages.filter { !baseIDs.contains($0.id) }
        return combined.enumerated()
            .sorted { lhs, rhs in
                let left = lhs.element
                let right = rhs.element
                if left.turnID == right.turnID, left.turnID != nil {
                    let leftIsUser = left.role == .user
                    let rightIsUser = right.role == .user
                    let leftIsLocalAssistant = isLiveFollowBubble(left)
                        || (left.id.hasPrefix("local_assistant_") && left.role == .assistant)
                    let rightIsLocalAssistant = isLiveFollowBubble(right)
                        || (right.id.hasPrefix("local_assistant_") && right.role == .assistant)
                    if leftIsUser, rightIsLocalAssistant {
                        return true
                    }
                    if leftIsLocalAssistant, rightIsUser {
                        return false
                    }
                }
                return (left.createdAt, lhs.offset) < (right.createdAt, rhs.offset)
            }
            .map(\.element)
    }

    /// Preserve local optimistic bubbles (`local_user_` / `local_assistant_`) for
    /// failed sends whose canonical persisted rows have not yet appeared in
    /// backend history. User and assistant placeholders are reconciled
    /// independently by role so a persisted user row without a persisted
    /// assistant row drops `local_user_` while preserving `local_assistant_` and
    /// its Retry affordance (`failedSends[turnID]`).
    private func reconcileAndHoldFailedSendBubbles(
        against persisted: [ChatMessage],
        conversationID id: String,
        runningTurnIDs: Set<String>
    ) -> [ChatMessage] {
        guard !failedSends.isEmpty else {
            return []
        }
        let persistedUserTurnIDs = Set(
            persisted
                .filter { $0.id.hasPrefix("msg_") && $0.role == .user }
                .compactMap(\.turnID)
        )
        let persistedAssistantTurnIDs = Set(
            persisted
                .filter { $0.id.hasPrefix("msg_") && $0.role == .assistant }
                .compactMap(\.turnID)
        )
        let persistedFailedAssistantTurnIDs = Set(
            persisted
                .filter { $0.id.hasPrefix("msg_") && $0.role == .assistant && $0.status == .failed }
                .compactMap(\.turnID)
        )
        let activeRunningTurnIDs = runningTurnIDs
            .union(liveFollowBubbleByTurnID.keys)
        for (turnID, failed) in failedSends where failed.conversationID == id {
            let isActivelyRunning = activeRunningTurnIDs.contains(turnID)
            let hasAuthoritativeAssistant = !failed.postAccepted
                && persistedAssistantTurnIDs.contains(turnID)
                && !persistedFailedAssistantTurnIDs.contains(turnID)
            if isActivelyRunning || hasAuthoritativeAssistant {
                failedSends.removeValue(forKey: turnID)
            }
        }
        let activeFailedTurnIDs = Set(
            failedSends.values
                .filter { $0.conversationID == id }
                .map(\.turnID)
        )
        guard !activeFailedTurnIDs.isEmpty else {
            return []
        }
        return messages.filter { message in
            guard message.id.hasPrefix("local_"),
                  !isLiveFollowBubble(message),
                  !isLocalUserInputEcho(message),
                  let turnID = message.turnID,
                  activeFailedTurnIDs.contains(turnID)
            else {
                return false
            }
            if message.role == .user {
                return !persistedUserTurnIDs.contains(turnID)
            }
            if message.role == .assistant {
                return !persistedAssistantTurnIDs.contains(turnID)
                    && !activeRunningTurnIDs.contains(turnID)
            }
            return false
        }
    }

    private func heldLocalUserInputEchoes(against persisted: [ChatMessage]) -> [ChatMessage] {
        guard let conversationID else {
            return []
        }
        var persistedUserCounts: [UserInputEchoKey: Int] = [:]
        // Only persisted USER rows can stand in for a local user-input echo. An
        // assistant reply that happens to share the steer's turn id and text
        // (e.g. both are "OK") must not consume the echo's slot, or the user's
        // mid-turn steer bubble would vanish on the next history merge.
        for message in persisted where message.id.hasPrefix("msg_") && message.role == .user {
            guard let key = userInputEchoKey(for: message) else {
                continue
            }
            persistedUserCounts[key, default: 0] += 1
        }
        return messages.filter { message in
            guard isLocalUserInputEcho(message),
                  localUserInputConversationIDByMessageID[message.id] == conversationID
            else {
                return false
            }
            guard let key = userInputEchoKey(for: message) else {
                return true
            }
            guard let persistedCount = persistedUserCounts[key], persistedCount > 0 else {
                return true
            }
            persistedUserCounts[key] = persistedCount - 1
            representedPersistedUserInputEchoCounts[key, default: 0] += 1
            return false
        }
    }

    private func isLocalUserInputEcho(_ message: ChatMessage) -> Bool {
        message.id.hasPrefix("local_user_input_") && message.role == .user
    }

    private func userInputEchoKey(for message: ChatMessage) -> UserInputEchoKey? {
        userInputEchoKey(turnID: message.turnID, text: message.text)
    }

    private func userInputEchoKey(turnID: String?, text: String) -> UserInputEchoKey? {
        guard let turnID else {
            return nil
        }
        return UserInputEchoKey(turnID: turnID, text: text)
    }

    private func isLiveFollowBubble(_ message: ChatMessage) -> Bool {
        message.id.hasPrefix("local_follow_") && message.role == .assistant
    }

    /// Reconcile the held thread with newly persisted messages without refetching
    /// the entire history. Fetches only messages newer than the newest persisted
    /// one held for `id` (sending both `after_id` and legacy `after`), drops any
    /// local optimistic placeholders (while preserving live-follow and failed
    /// pre-acceptance bubbles), then appends the delta de-duped by id. Falls back
    /// to a full load when `persistedMessagesConversationID != id` or nothing
    /// persisted is held yet (e.g. the very first turn in a conversation).
    @discardableResult
    private func mergeNewMessages(
        conversationID id: String,
        userInitiated: Bool = true,
        allowingStreamToken: UUID? = nil
    ) async -> Bool {
        let afterID = newestLoadedPersistedMessageID(for: id)
        let after = latestPersistedTimestamp(for: id)
        guard persistedMessagesConversationID == id, afterID != nil || after != nil else {
            return await loadMessages(conversationID: id, userInitiated: userInitiated)
        }
        let snapshotStartEpoch = turnLifecycleEpoch
        historyFetchSeq += 1
        let fetchSeq = historyFetchSeq
        do {
            let deltaPage = try await fetchMessages(
                conversationID: id,
                afterID: afterID,
                after: after
            )
            let delta = deltaPage.messages
            let activeTurns = deltaPage.activeTurns
            // A conversation switch during the await would otherwise merge this
            // thread's delta into the one the user moved to.
            guard conversationID == id else {
                return false
            }
            let effectiveActiveTurns = filterNonStaleActiveTurns(
                activeTurns,
                snapshotStartEpoch: snapshotStartEpoch
            )
            // Surface running turns the server reports on the incremental path too:
            // reconnect / 410 catch-up flow through here (not `loadMessages`), so a
            // turn discovered during the PRIMARY reconnect path must render a
            // progressive placeholder before any token arrives. Same narrow guards
            // as the full-load path (selected, not locally owned, not ended).
            await attachDiscoveredActiveTurns(
                effectiveActiveTurns,
                snapshotStartEpoch: snapshotStartEpoch,
                conversationID: id
            )
            // `attachDiscoveredActiveTurns` can itself await (a suspended turn's
            // queued Stop/steer flush issues HTTP), so re-check the selection and
            // persisted-transcript ownership before applying this thread's delta:
            // a switch or invalidation during that await must never merge a delta
            // into another conversation's `persistedBackendMessages`.
            guard conversationID == id, persistedMessagesConversationID == id else {
                return false
            }
            guard !delta.isEmpty else {
                retireBubblesWithSavedReplies()
                await reconcilePendingUserQuestions(conversationID: id, skipping: [])
                guard deltaPage.reachedEnd else {
                    return false
                }
                errorMessage = nil
                recordAdvisorySuccess(operation: .messagesMerge)
                return true
            }
            // A send may have STARTED during the fetch await above: the entry guards
            // (applyMessagesSnapshot / targetedRefresh / catchUpPersistedHistory) all
            // check `isSendActivelyStreaming` before this async fetch, so a send that
            // begins mid-fetch would have its fresh `local_` placeholders dropped
            // below, out from under the still-rendering send task. Re-check here (the
            // TOCTOU companion to those entry guards) and bail — EXCEPT when this
            // merge belongs to the completing send itself (`allowingStreamToken`
            // matches `currentStreamToken`).
            let canApplyDuringActiveSend = allowingStreamToken != nil && currentStreamToken == allowingStreamToken
            guard !isSendActivelyStreaming || canApplyDuringActiveSend else {
                return false
            }
            let runningIDs = Self.runningTurnIDs(in: effectiveActiveTurns)
            let movedTurnIDs = Set(delta.filter { $0.movedToThread != nil }.compactMap(\.turnID))
            if !movedTurnIDs.isEmpty {
                persistedBackendMessages.removeAll { row in
                    row.movedToThread == nil && (row.turnID.map(movedTurnIDs.contains) ?? false)
                }
            }
            let existingBackendIDs = Set(persistedBackendMessages.map(\.internalID))
            persistedBackendMessages.append(contentsOf: delta.filter { !existingBackendIDs.contains($0.internalID) })
            let renderedAll = Self.renderMessages(from: persistedBackendMessages, runningTurnIDs: runningIDs)
            let renderedByID = Dictionary(renderedAll.map { ($0.id, $0) }, uniquingKeysWith: { _, latest in latest })
            let rendered = Self.renderMessages(from: delta, runningTurnIDs: runningIDs)
            reconcileUserQuestions(from: rendered, authoritative: rendered, replace: false)
            // Drop optimistic local placeholders now that persisted copies exist,
            // update tool calls on held persisted rows (e.g. pairing newly arrived
            // tool results while preserving client-mutated state like feedback),
            // and append any new persisted rows. Still-running live-follow bubbles
            // and failed pre-acceptance bubbles are preserved and ordered by
            // creation time (see withLiveFollowBubbles).
            var merged = Self.removingMovedTurns(
                messages.filter { !$0.id.hasPrefix("local_") },
                markedIn: rendered
            ).map { Self.reconcilingToolCalls(in: $0, with: renderedByID[$0.id]) }
            let existingIDs = Set(merged.map(\.id))
            merged.append(contentsOf: renderedAll.filter { !existingIDs.contains($0.id) })
            replaceMessagesPreservingPagedBackWindow(
                withLiveFollowBubbles(merged, conversationID: id, runningTurnIDs: runningIDs)
            )
            let updatedQuestionIDs = Set(rendered.compactMap { $0.userQuestion?.requestID })
            await reconcilePendingUserQuestions(conversationID: id, skipping: updatedQuestionIDs)
            persistedMessagesConversationID = id
            lastAppliedHistoryFetchSeq = max(lastAppliedHistoryFetchSeq, fetchSeq)
            guard deltaPage.reachedEnd else {
                // Pagination broke out early while `has_more_after` remained true
                // (stalled/repeated anchor). Return `false` so callers do not
                // advance `highestAppliedSeq` or acknowledge an incomplete merge.
                return false
            }
            errorMessage = nil
            recordAdvisorySuccess(operation: .messagesMerge)
            return true
        } catch {
            guard !Self.isCancellation(error) else {
                return false
            }
            guard conversationID == id else {
                return false
            }
            if userInitiated {
                handleUserReadFailure(
                    operation: .messagesMerge,
                    reason: .messagesMerge,
                    conversationID: id,
                    error: error
                )
            } else {
                handleAdvisoryReadFailure(
                    operation: .messagesMerge,
                    conversationID: id,
                    error: error,
                    retry: { [weak self] in _ = await self?.mergeNewMessages(conversationID: id, userInitiated: false) }
                )
            }
            errorReporter.report(error, component: "Chat.mergeMessages")
            return false
        }
    }

    /// Page through all persisted messages newer than `afterID` / `after`. Also
    /// surfaces the server's `active_turns` from the last page so the incremental
    /// path can reattach to a turn discovered mid-reconnect.
    private func fetchMessages(
        conversationID id: String,
        afterID: Int?,
        after: Date?
    ) async throws -> ChatAPIClient.MessagesDeltaPage {
        try await apiClient.fetchMessages(
            conversationID: id,
            afterID: afterID,
            after: after,
            pageSize: Self.messageDeltaPageSize
        )
    }

    /// Highest persisted backend message `internal_id` currently held for
    /// `conversationID`, or nil if `persistedBackendMessages` belongs to another
    /// conversation or has no integer IDs yet.
    private func newestLoadedPersistedMessageID(for conversationID: String) -> Int? {
        guard persistedMessagesConversationID == conversationID else {
            return nil
        }
        return persistedBackendMessages.compactMap { Int($0.internalID) }.max()
    }

    /// Timestamp of the newest persisted (server-backed) message currently held
    /// for `conversationID`, or nil if `persistedMessagesConversationID` does not
    /// match or only local placeholders are present.
    private func latestPersistedTimestamp(for conversationID: String) -> Date? {
        guard persistedMessagesConversationID == conversationID else {
            return nil
        }
        return persistedBackendMessages.map(\.timestamp).max()
            ?? messages.filter { $0.id.hasPrefix("msg_") }.map(\.createdAt).max()
    }

    private func recordAppliedSeq(_ seq: Int) {
        if let current = highestAppliedSeq {
            highestAppliedSeq = max(current, seq)
        } else {
            highestAppliedSeq = seq
        }
    }

    private func removeLocalAssistantPlaceholder(_ assistantMessageID: String) {
        pendingTextByMessageID[assistantMessageID] = nil
        messages.removeAll { $0.id == assistantMessageID }
    }

    func loadProfiles() async {
        isLoadingProfiles = true
        defer { isLoadingProfiles = false }
        do {
            let response = try await apiClient.listProfiles()
            defaultProfileID = response.defaultProfileID
            profiles = response.profiles.filter { $0.userSelectable }
            // From every profile, not only the selectable ones: a thread the
            // assistant started may run on a profile no picker offers.
            householdContextProfileIDs = Set(
                response.profiles.filter(\.receivesHouseholdContext).map(\.id)
            )
            // Deliberately do NOT reset the selection when it's absent from the
            // fetched list. The list is empty during a backend cold start
            // (`/v1/profiles` returns `{"profiles":[]}` before the registry is
            // populated), and resetting then would permanently overwrite the
            // user's persisted choice with the default. The backend already falls
            // back to its default for an unknown profile id on send, so keeping a
            // possibly-stale selection is safe. Matches the web frontend.
            errorMessage = nil
            recordAdvisorySuccess(operation: .profilesLoad)
        } catch {
            guard !Self.isCancellation(error) else {
                return
            }
            // Profile load is an advisory read (§4.5): a failure is never modal. The
            // held selection is kept and the backend falls back to its default on
            // send, so a transient load failure degrades health rather than blocking.
            handleAdvisoryReadFailure(
                operation: .profilesLoad,
                error: error,
                retry: { [weak self] in await self?.loadProfiles() }
            )
            errorReporter.report(error, component: "Chat.profiles")
        }
    }

    /// Load the profile list if it is still missing. It is otherwise fetched
    /// once, at bootstrap, so a timeout or a server still starting up would
    /// leave it empty for as long as the app runs.
    func ensureProfilesLoaded() async {
        guard profiles.isEmpty, !isLoadingProfiles else {
            return
        }
        await loadProfiles()
    }

    /// What a control offering a choice of profile should show.
    var profileListState: ProfileListState {
        if !profiles.isEmpty {
            return .ready
        }
        return isLoadingProfiles ? .loading : .unavailable
    }

    func sendDraft() async {
        // A second tap while the first is still submitting must not send twice.
        guard !isSubmittingDraft else {
            return
        }
        if let target = homeReplyTarget, let replyInHomeThread, !isStreaming {
            await sendDraftAsReply(to: target, using: replyInHomeThread)
            return
        }
        if let startHomeThread, !isStreaming {
            guard canSendDraftAsThread else {
                // Only text is missing from a draft that could otherwise go.
                if canSendDraft {
                    presentErrorAlert(
                        "Add a message to send with your attachment.",
                        reason: .sendAttachmentNeedsMessage
                    )
                }
                return
            }
            await sendDraftAsThread(profileID: defaultProfileID, using: startHomeThread)
            return
        }
        _ = await sendDraft(fallbackFromSteer: false)
    }

    func sendSuggestedResponse(_ text: String, anchorMessageID: Int? = nil) async {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, !isStreaming, !isSubmittingDraft else {
            return
        }
        // Submit via the routed-prompt path so composer draft text and attachments
        // remain untouched, and carry the originating Home message when in Home.
        await sendDraft(
            fallbackFromSteer: false,
            routedPrompt: trimmed,
            anchorMessageID: anchorMessageID
        )
    }

    func answerQuestion(
        _ question: ChatUserQuestion,
        answers: [String: [String]]?,
        freeText: String?,
        optionIndex: Int?
    ) async throws {
        let response = try await apiClient.answerUserQuestion(
            requestID: question.requestID,
            answers: answers,
            freeText: freeText,
            optionIndex: optionIndex,
            interface: "ios"
        )
        upsertUserQuestion(response.question)
        if response.conversationID == currentConversationID() {
            await mergeNewMessages(conversationID: response.conversationID, userInitiated: true)
        }
    }

    private func upsertUserQuestion(_ question: ChatUserQuestion) {
        userQuestionsByID[question.requestID] = question
        for idx in messages.indices where messages[idx].userQuestionID == question.requestID {
            messages[idx].userQuestion = question
        }
    }

    /// Reconcile cached question state against freshly loaded messages so a missed
    /// `user_question_answered` SSE event cannot leave a card stuck pending.
    func reconcileUserQuestions(
        from displayedMessages: [ChatMessage],
        authoritative: [ChatMessage],
        replace: Bool
    ) {
        if replace {
            userQuestionsByID = [:]
        }
        for msg in displayedMessages {
            if let question = msg.userQuestion {
                userQuestionsByID[question.requestID] = question
            }
        }
        for msg in authoritative {
            if let question = msg.userQuestion {
                userQuestionsByID[question.requestID] = question
            }
        }
    }

    /// Refresh any locally-pending questions for `conversationID` that were not
    /// carried in an incremental delta fetch (e.g., answered on another client or
    /// from a push notification while the app was backgrounded).
    private func reconcilePendingUserQuestions(
        conversationID id: String,
        skipping alreadyUpdatedIDs: Set<String>
    ) async {
        var pendingIDs: Set<String> = []
        for (requestID, question) in userQuestionsByID
            where question.status == .pending
                && question.conversationID == id
                && !alreadyUpdatedIDs.contains(requestID)
        {
            pendingIDs.insert(requestID)
        }
        for msg in messages {
            if let question = msg.userQuestion,
               question.status == .pending,
               question.conversationID == id,
               !alreadyUpdatedIDs.contains(question.requestID)
            {
                pendingIDs.insert(question.requestID)
            }
        }
        guard !pendingIDs.isEmpty else {
            return
        }
        for requestID in pendingIDs {
            guard self.conversationID == id else {
                return
            }
            if let refreshed = try? await apiClient.fetchUserQuestion(requestID: requestID) {
                guard self.conversationID == id else {
                    return
                }
                upsertUserQuestion(refreshed)
            }
        }
    }

    // MARK: - Home's thread actions

    /// Whether no reply is in progress here, by this device or another, and
    /// the conversation is loaded: what moving a turn out of it needs.
    var isAtRest: Bool {
        !isLoadingMessages && !awaitsConversationMetadata && !isStreaming && !isSubmittingDraft
            && activeTurnIdentity == nil && knownRunningTurnIDs.isEmpty
    }

    /// What a message's context menu offers for threads. Only Home offers
    /// anything: a thread's own messages are already in a thread.
    func threadActions(for message: ChatMessage) -> HomeTurnThreadActions? {
        guard role == .home else {
            return nil
        }
        return HomeTurnThreadActions.resolve(
            for: message,
            userStartedTurnIDs: userStartedTurnIDs,
            homeIsAtRest: isAtRest,
            runningTurnIDs: knownRunningTurnIDs.union(activeTurnIdentity.map { [$0.turnID] } ?? [])
        )
    }

    /// The link Home's context menu offers for `message`, if it can have one.
    func shareTarget(for message: ChatMessage) -> ConversationShareTarget? {
        guard role == .home, let conversationID else {
            return nil
        }
        return ConversationShareTarget.homeMessage(message, in: conversationID)
    }

    /// Whether `message` offers thumbs up and down: the last bubble of a
    /// finished turn, whether that is the reply's text or, for a turn that
    /// ended on a tool call, its tool group. An echoed thread outcome is rated
    /// in its thread, and a bubble the server holds no row for (a send it
    /// never accepted, a reply still being reconciled) has nothing to rate.
    func canRate(_ message: ChatMessage) -> Bool {
        guard message.role == .assistant, ReadMarkerGate.persistedID(of: message.id) != nil,
              message.echoedFromThread == nil, message.movedToThread == nil,
              message.status != .running, !message.isLoading,
              let turnID = message.turnID, conversationID != nil,
              !knownRunningTurnIDs.contains(turnID), activeTurnIdentity?.turnID != turnID,
              let last = messages.last(where: { $0.turnID == turnID && $0.role == .assistant })
        else {
            return false
        }
        // A tool group's bubble is named after its first step, so the turn's
        // last step is found among its calls.
        return last.id == message.id
            || last.toolCalls.last.map { lastCall in message.toolCalls.contains { $0.id == lastCall.id } } ?? false
    }

    /// Record the user's rating of `turnID`, or withdraw it with nil. It is
    /// shown at once on every message of the turn. Writes for a turn go out in
    /// the order they were made, and one a newer choice replaced before it was
    /// sent is skipped. If the latest is refused, the rating the server last
    /// took is shown again.
    func rateTurn(_ turnID: String, rating: ChatTurnRating?, comment: String? = nil) async -> TurnFeedbackOutcome {
        guard let conversationID else {
            return .failed
        }
        let request = (feedbackRequestByTurnID[turnID] ?? 0) + 1
        feedbackRequestByTurnID[turnID] = request
        if confirmedFeedbackByTurnID[turnID] == nil {
            confirmedFeedbackByTurnID[turnID] = .some(messages.first { $0.turnID == turnID }?.feedback)
        }
        setFeedback(rating, onTurn: turnID)

        let earlier = feedbackWriteByTurnID[turnID]
        let write = Task { [apiClient] () -> TurnFeedbackOutcome in
            await earlier?.value
            guard self.feedbackRequestByTurnID[turnID] == request else {
                return .superseded
            }
            do {
                try await apiClient.setTurnFeedback(
                    conversationID: conversationID,
                    turnID: turnID,
                    rating: rating,
                    comment: comment
                )
            } catch {
                return .failed
            }
            self.confirmedFeedbackByTurnID[turnID] = .some(rating)
            return .saved
        }
        feedbackWriteByTurnID[turnID] = write
        let outcome = await write.value
        guard feedbackRequestByTurnID[turnID] == request else {
            // A newer choice owns what is shown, and its outcome is reported.
            return .superseded
        }
        feedbackWriteByTurnID[turnID] = nil
        if outcome == .failed, self.conversationID == conversationID,
           let confirmed = confirmedFeedbackByTurnID[turnID] {
            setFeedback(confirmed, onTurn: turnID)
        }
        return outcome
    }

    private func setFeedback(_ rating: ChatTurnRating?, onTurn turnID: String) {
        for index in messages.indices where messages[index].turnID == turnID {
            messages[index].feedback = rating
        }
    }

    /// The text a bubble showed for a saved message, for a thread's "Started
    /// from" quote. Nil once the message is no longer held here.
    func shownText(ofPersistedMessage messageID: Int) -> String? {
        let id = "msg_\(messageID)"
        guard let message = groupedMessages.first(where: { $0.id == id }) else {
            return nil
        }
        let text = message.text.trimmingCharacters(in: .whitespacesAndNewlines)
        return text.isEmpty ? nil : text
    }

    /// Whether the composer's contents can go out as a new thread's opening
    /// turn: everything a send needs, and some text, since the server takes
    /// attachments only with an opening message.
    var canSendDraftAsThread: Bool {
        role == .home && !isStreaming && canSendDraft
            && !draftText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    /// How a send from Home starts a thread: every send there does. Set by
    /// Home, which holds the thread store; nil in any other conversation.
    @ObservationIgnored var startHomeThread: (@MainActor (HomeThreadStart) async -> Bool)?

    /// How Home's Reply on an answered quick question sends: to that
    /// question's thread, as its next turn. Set by Home; nil elsewhere.
    @ObservationIgnored var replyInHomeThread: (@MainActor (HomeThreadReply) async -> Bool)?

    /// The answered quick question the composer's next send in Home replies
    /// to, instead of starting a new thread. Nil asks something new.
    private(set) var homeReplyTarget: ChatThreadSummary?

    /// The reply a retry of the same draft to the same question is sent as,
    /// so it reuses its turn id.
    @ObservationIgnored private var pendingReply: (draft: ChatDraft, reply: HomeThreadReply)?

    /// Reply to an answered question in Home: make the composer's next send
    /// go to its thread, and bring the keyboard up for it.
    func startHomeReply(to thread: ChatThreadSummary) {
        guard role == .home else {
            return
        }
        homeReplyTarget = thread
        requestComposerFocus()
    }

    /// Go back to asking something new with the next send.
    func cancelHomeReply() {
        homeReplyTarget = nil
    }

    /// Send the composer's message to `target`'s thread as its next turn. The
    /// composer is cleared immediately on send; on failure it is restored
    /// (unless the user already edited it) and `sendReply` reports why.
    func sendDraftAsReply(
        to target: ChatThreadSummary,
        using sendReply: @MainActor (HomeThreadReply) async -> Bool
    ) async {
        guard role == .home, !isStreaming, canSendDraft, let id = conversationID else {
            return
        }
        let draft = currentDraft
        let submittedTierChoice = modelTierChoice
        let reply = homeReply(for: draft, to: target)
        pendingReply = (draft, reply)
        submittingDraftConversationID = id
        defer {
            if submittingDraftConversationID == id {
                submittingDraftConversationID = nil
            }
        }
        draftText = ""
        draftAttachments = []
        if homeReplyTarget?.conversationID == target.conversationID {
            homeReplyTarget = nil
        }
        guard await sendReply(reply) else {
            restoreDraftAfterFailedHomeSend(draft, forConversationID: id)
            if conversationID == id, homeReplyTarget == nil {
                homeReplyTarget = target
            }
            return
        }
        pendingReply = nil
        cleanupTemporaryImports(for: draft.attachments)
        // Home's choice was for the message just sent.
        if conversationID == id, modelTierChoice == submittedTierChoice {
            modelTierChoice = nil
        }
    }

    private func homeReply(for draft: ChatDraft, to target: ChatThreadSummary) -> HomeThreadReply {
        // Home's tier goes with the reply where the thread's profile offers it.
        let targetTiers = profiles.first { $0.id == target.profileID }?.selectableModelTiers ?? []
        let tier = modelTierChoice.flatMap { choice in
            targetTiers.contains { $0.id == choice } ? choice : nil
        }
        let reply = HomeThreadReply(
            turnID: UUID().uuidString,
            conversationID: target.conversationID,
            profileID: target.profileID,
            prompt: draft.text.trimmingCharacters(in: .whitespacesAndNewlines),
            modelTier: tier,
            attachments: draft.attachments.filter { $0.uploadState == .uploaded }
        )
        // A retry is the same reply only while nothing about it changed.
        if let pending = pendingReply, pending.draft == draft,
           pending.reply.conversationID == reply.conversationID, pending.reply.modelTier == reply.modelTier {
            return pending.reply
        }
        return reply
    }

    /// The turn id each routed prompt's thread start is retried under.
    @ObservationIgnored private var routedThreadTurnIDs: [String: String] = [:]

    /// The start a send-as-thread of the composer's contents is retried under,
    /// so a retry of the same draft to the same profile reuses its turn id.
    @ObservationIgnored private var pendingThreadSend: (
        draft: ChatDraft, homeTierChoice: String?, start: HomeThreadStart
    )?

    /// Send the composer's message, with its attachments and the intelligence
    /// chosen for it, as the opening turn of a new thread on `profileID`.
    /// The send button shows it in progress, as for an ordinary send. On
    /// success the composer is cleared, unless it was edited meanwhile; on
    /// failure it is kept, and `startThread` reports why.
    func sendDraftAsThread(
        profileID: String,
        using startThread: @MainActor (HomeThreadStart) async -> Bool
    ) async {
        await sendDraftAsThread(
            profileID: profileID,
            modelTier: threadTierDefault(for: profileID),
            using: startThread
        )
    }

    /// As above, at `modelTier` (nil for the profile's default), which the
    /// user chose beside the profile. The composer is cleared immediately on
    /// send; on failure it is restored so the user can retry.
    func sendDraftAsThread(
        profileID: String,
        modelTier: String?,
        using startThread: @MainActor (HomeThreadStart) async -> Bool
    ) async {
        guard canSendDraftAsThread, let id = conversationID else {
            return
        }
        let draft = currentDraft
        let submittedTierChoice = modelTierChoice
        let start = threadStart(for: draft, profileID: profileID, modelTier: modelTier)
        pendingThreadSend = (draft, submittedTierChoice, start)
        submittingDraftConversationID = id
        defer {
            if submittingDraftConversationID == id {
                submittingDraftConversationID = nil
            }
        }
        // Clear the composer immediately on send; keep temporary attachment
        // imports until the server accepts the thread so a failure can restore them.
        draftText = ""
        draftAttachments = []
        guard await startThread(start) else {
            restoreDraftAfterFailedHomeSend(draft, forConversationID: id)
            return
        }
        pendingThreadSend = nil
        cleanupTemporaryImports(for: draft.attachments)
        // Home's choice was for the message just sent. One made since is for
        // the next message, and stays.
        if conversationID == id, modelTierChoice == submittedTierChoice {
            modelTierChoice = nil
        }
    }

    private func restoreDraftAfterFailedHomeSend(
        _ draft: ChatDraft,
        forConversationID targetConversationID: String
    ) {
        if conversationID == targetConversationID {
            restoreDraft(draft, text: &draftText, attachments: &draftAttachments)
            return
        }
        var saved = savedDrafts[targetConversationID] ?? ConversationDraft(text: "", attachments: [])
        restoreDraft(draft, text: &saved.text, attachments: &saved.attachments)
        savedDrafts[targetConversationID] = (saved.text.isEmpty && saved.attachments.isEmpty) ? nil : saved
    }

    private func restoreDraft(
        _ draft: ChatDraft,
        text: inout String,
        attachments: inout [ChatAttachment]
    ) {
        if text.isEmpty && attachments.isEmpty {
            text = draft.text
            attachments = draft.attachments
            return
        }
        if !draft.text.isEmpty {
            if text.isEmpty {
                text = draft.text
            } else {
                text = Self.appendingPrompt(draft.text, to: text)
            }
        }
        if !draft.attachments.isEmpty {
            let existingIDs = Set(attachments.map(\.id))
            let missing = draft.attachments.filter { !existingIDs.contains($0.id) }
            attachments = missing + attachments
        }
    }

    /// The tier a send-as-thread of the composer's contents to `profileID`
    /// starts at unless the user picks another. A failed send of this same
    /// draft is retried at the tier it was sent with, so the retry is the same
    /// start, unless Home's choice has changed since. Otherwise Home's choice, which is for the profile Home runs on,
    /// carries over only where the thread's profile offers the same tier.
    func threadTierDefault(for profileID: String) -> String? {
        if let pending = pendingThreadSend, pending.draft == currentDraft,
           pending.homeTierChoice == modelTierChoice, pending.start.profileID == profileID {
            return pending.start.modelTier
        }
        let targetTiers = profiles.first { $0.id == profileID }?.selectableModelTiers ?? []
        return modelTierChoice.flatMap { choice in
            targetTiers.contains { $0.id == choice } ? choice : nil
        }
    }

    private func threadStart(for draft: ChatDraft, profileID: String, modelTier tier: String?) -> HomeThreadStart {
        // A retry is the same start only while the draft, profile and tier
        // are what was sent; anything changed is a new start.
        if let pending = pendingThreadSend, pending.draft == draft,
           pending.start.profileID == profileID, pending.start.modelTier == tier {
            return pending.start
        }
        return HomeThreadStart(
            turnID: UUID().uuidString,
            profileID: profileID,
            prompt: draft.text.trimmingCharacters(in: .whitespacesAndNewlines),
            modelTier: tier,
            attachments: draft.attachments.filter { $0.uploadState == .uploaded }
        )
    }

    /// Fetch what arrived since the newest message held, as after a thread
    /// was started from here, so its marker shows without waiting on the live
    /// stream.
    func mergeNewHistory() async {
        guard let conversationID, !isSendActivelyStreaming else {
            return
        }
        await mergeNewMessages(conversationID: conversationID, userInitiated: false)
    }

    /// Reload the transcript in full, as after a turn was moved out of it:
    /// the moved rows are gone and a delta would only add the marker.
    func reloadMessages() async {
        await loadMessages(userInitiated: false)
    }

    /// `routedPrompt` sends that text on its own instead of the composer's
    /// contents, which it leaves untouched: a request routed into the
    /// conversation must neither take the draft's attachments with it nor clear
    /// what the user was typing. A routed prompt never steers a running turn;
    /// it is refused (and its caller retries) until the conversation is idle.
    @discardableResult
    private func sendDraft(
        fallbackFromSteer: Bool,
        routedPrompt: String? = nil,
        anchorMessageID: Int? = nil,
        conflictSteerHopsUsed: Int = 0
    ) async -> Bool {
        let isRouted = routedPrompt != nil
        let submittedDraftText = routedPrompt ?? draftText
        let submittedDraftAttachments = isRouted ? [] : draftAttachments
        let prompt = submittedDraftText.trimmingCharacters(in: .whitespacesAndNewlines)
        let hadActiveTurnAtSubmission = activeTurnIdentity != nil
        guard !prompt.isEmpty || !submittedDraftAttachments.isEmpty else {
            return false
        }
        // Defensive: the send button is disabled while a conversation loads, but
        // never post a turn before its profile is adopted (see `canSendDraft`).
        guard !isLoadingMessages, !awaitsConversationMetadata else {
            return false
        }
        if isRouted {
            guard conversationID != nil, !hadActiveTurnAtSubmission, !isStreaming,
                  !isSubmittingDraft
            else {
                return false
            }
            if let startHomeThread {
                // A held prompt is retried under the same id, so a start whose
                // answer was lost isn't made twice.
                let retryKey = anchorMessageID.map { "\($0):\(prompt)" } ?? prompt
                let turnID = routedThreadTurnIDs[retryKey] ?? UUID().uuidString
                routedThreadTurnIDs[retryKey] = turnID
                let started = await startHomeThread(HomeThreadStart(
                    turnID: turnID,
                    profileID: defaultProfileID,
                    prompt: prompt,
                    anchorMessageID: anchorMessageID
                ))
                if started {
                    routedThreadTurnIDs[retryKey] = nil
                }
                return started
            }
        }
        guard isRouted || draftAttachments.allSatisfy({ $0.uploadState != .uploading }) else {
            presentErrorAlert(
                "Wait for attachments to finish uploading before sending.",
                reason: .sendAttachmentsUploading
            )
            return false
        }
        guard isRouted || draftAttachments.allSatisfy({ $0.uploadState == .uploaded }) else {
            presentErrorAlert(
                "Retry or remove failed attachments before sending.",
                reason: .sendAttachmentFailed
            )
            return false
        }
        guard let id = conversationID else {
            startNewConversation()
            // startNewConversation clears the composer; restore the captured
            // prompt so the recursive send still has it.
            draftText = prompt
            return await sendDraft(
                fallbackFromSteer: fallbackFromSteer,
                conflictSteerHopsUsed: conflictSteerHopsUsed
            )
        }

        if fallbackFromSteer {
            reportSteerDegradedToSend(reason: "no_local_running_turn")
        }

        if let outbox, outbox.shouldQueue(conversationID: id) {
            outbox.enqueue(.turn(HomeThreadReply(
                turnID: UUID().uuidString,
                conversationID: id,
                profileID: selectedProfileID,
                prompt: prompt,
                modelTier: isRouted ? nil : modelTierForSend(),
                attachments: submittedDraftAttachments.filter { $0.uploadState == .uploaded }
            )))
            if !isRouted {
                draftText = ""
                cleanupTemporaryImports(for: draftAttachments)
                draftAttachments = []
            }
            return true
        }

        cancelStream()

        let turnID = UUID().uuidString
        // Past every early return: this send is happening, so it is what tells
        // the server which tier the conversation is on from here.
        // A routed prompt runs at the default tier: the composer's choice is
        // for what the user sends from it, like its text and attachments.
        let modelTier = isRouted ? nil : modelTierForSend()
        let uploadedAttachments = submittedDraftAttachments.filter { $0.uploadState == .uploaded }
        let userMessage = ChatMessage(
            id: "local_user_\(UUID().uuidString)",
            role: .user,
            text: prompt,
            createdAt: Date(),
            toolCalls: [],
            attachments: uploadedAttachments,
            isLoading: false,
            status: .complete,
            processingProfileID: selectedProfileID,
            errorTraceback: nil,
            turnID: turnID
        )
        let assistantMessageID = "local_assistant_\(UUID().uuidString)"
        let assistantMessage = ChatMessage(
            id: assistantMessageID,
            role: .assistant,
            text: "",
            createdAt: Date(),
            toolCalls: [],
            attachments: [],
            isLoading: true,
            status: .running,
            processingProfileID: selectedProfileID,
            errorTraceback: nil,
            turnID: turnID
        )
        appendMessagePreservingPagedBackWindow(userMessage)
        appendMessagePreservingPagedBackWindow(assistantMessage)
        // A local send always scrolls into view, even if the user had scrolled
        // up: the newest bubble is now the assistant loading placeholder, so the
        // near-bottom auto-follow gate can't recognize this as user-initiated.
        requestScrollToLatest()
        if !isRouted {
            draftText = ""
            cleanupTemporaryImports(for: draftAttachments)
            draftAttachments = []
        }
        isStreaming = true
        persistConversationID()
        // The conversation's summary before the optimistic bump below, so a turn
        // that fails to start (nothing persisted) can roll back to it: nil for a
        // brand-new conversation (drop the row), the prior summary for an
        // existing one (restore preview/position).
        let previousSummary = conversations.first { $0.conversationID == id }
        upsertLocalConversationSummary(
            conversationID: id,
            lastMessage: prompt.isEmpty ? "Attachment" : prompt
        )
        // Mark this conversation optimistically pending for this turn so a stale
        // refresh keeps the row until the turn settles (cleared on every
        // runSendTurn return path, see its `defer`).
        optimisticPendingByTurnID[turnID] = id

        let streamToken = UUID()
        currentStreamToken = streamToken
        let session = ActiveTurnSession(
            turnID: turnID,
            conversationID: id,
            assistantMessageID: assistantMessageID,
            prompt: prompt,
            attachments: uploadedAttachments,
            profileID: selectedProfileID,
            modelTier: modelTier,
            previousSummary: previousSummary,
            streamToken: streamToken,
            isRouted: isRouted,
            conflictSteerHopsUsed: conflictSteerHopsUsed
        )
        activeTurnSession = session
        steerErrorMessage = nil
        stopWarningMessage = nil
        streamTask = Task { [weak self] in
            guard let self else { return }
            await runSendTurn(session)
        }
        return true
    }

    /// Outcome of consuming (or attempting to consume) a turn subscription.
    ///
    /// The send-and-watch flow maps a dropped/interrupted stream to a history
    /// reload rather than a hard error, because the turn keeps running durably on
    /// the server whether or not this client stays connected — closing the app or
    /// losing the connection mid-turn must recover, not surface a spurious error.
    private enum TurnSubscriptionOutcome: Equatable {
        /// `turn_ended` seen — the turn finished while we were watching.
        case completed(status: String?)
        /// Server sent `stream_dropped` (subscriber overflow / shutdown), or the
        /// connect failed transiently (5xx). Resumable: resubscribe from the last
        /// applied seq.
        case dropped
        /// The stream closed (or the connection dropped mid-bytes) without
        /// `turn_ended`. The reply may still be in flight or already persisted;
        /// reload history rather than fabricate a completion.
        case interrupted
        /// The turn's events have rotated out of the hub buffer (410). Nothing to
        /// replay, but the reply is durably persisted; reload history.
        case reloadHistory
        /// A genuinely fatal subscribe failure that recovery can't paper over. The
        /// underlying error is preserved (not flattened to a string) so an auth
        /// failure (a stream-GET 401/403 after an accepted POST) can route to the
        /// re-auth flow instead of a Retry button (finding F3).
        case failed(message: String, error: Error?)

        var isCompleted: Bool {
            if case .completed = self {
                return true
            }
            return false
        }

        /// Custom equality: the `.failed` payload carries a non-`Equatable` `Error`,
        /// and the resume loop only ever compares the resumable cases (`.dropped` /
        /// `.interrupted`). Two `.failed` values compare by message alone.
        static func == (lhs: TurnSubscriptionOutcome, rhs: TurnSubscriptionOutcome) -> Bool {
            switch (lhs, rhs) {
            case let (.completed(l), .completed(r)):
                l == r
            case (.dropped, .dropped), (.interrupted, .interrupted), (.reloadHistory, .reloadHistory):
                true
            case let (.failed(lMessage, _), .failed(rMessage, _)):
                lMessage == rMessage
            default:
                false
            }
        }
    }

    /// Retry a failed turn-start on 401/403. Performs one forced refresh
    /// (single-flight); if it succeeds, retries startTurn with the same turnID
    /// (server dedupes) and returns its result. On refresh failure or a second
    /// 401/403, throws so the caller's existing catch can latch signInRequired.
    ///
    /// CRITICAL: The retry must be transparent — the caller's post-start flow
    /// runs exactly once on the returned result, never duplicated for the retry.
    /// Start a turn, asking again if the response is lost.
    ///
    /// A transport failure says nothing about whether the server got the request:
    /// a response can be lost after the turn was saved and started. The turn id
    /// makes the request idempotent, so asking again returns the turn the first
    /// attempt started, or starts it if that attempt never arrived.
    private func startTurnRecoveringLostResponse(
        turnID: String,
        prompt: String,
        conversationID: String,
        profileID: String?,
        attachments: [ChatAttachment],
        modelTier: String?,
        ownerEpoch: Int
    ) async throws -> ChatTurnStart {
        var retriesLeft = lostStartRetries
        var delay = liveReconnectInitialDelaySeconds
        syncBreadcrumb("Chat.sendStep", ["step": "turn_start_requested", "turn_id": turnID])
        while true {
            do {
                return try await startTurnWithAuthRetry(
                    turnID: turnID,
                    prompt: prompt,
                    conversationID: conversationID,
                    profileID: profileID,
                    attachments: attachments,
                    modelTier: modelTier,
                    ownerEpoch: ownerEpoch
                )
            } catch let error as URLError where retriesLeft > 0 && Self.mayHaveLostResponse(error) {
                retriesLeft -= 1
                syncBreadcrumb("Chat.sendStep", [
                    "step": "turn_start_retrying",
                    "turn_id": turnID,
                    "url_error_code": String(error.errorCode),
                ])
                try await Task.sleep(for: .seconds(delay))
                delay = min(delay * 2, liveReconnectMaxDelaySeconds)
            }
        }
    }

    /// Transport failures after which the outcome of a request is unknown or it
    /// never left. A cancellation is deliberate and is not retried.
    static func mayHaveLostResponse(_ error: URLError) -> Bool {
        switch error.code {
        case .timedOut, .networkConnectionLost, .notConnectedToInternet, .cannotConnectToHost,
             .cannotFindHost, .dnsLookupFailed, .secureConnectionFailed:
            return true
        default:
            return false
        }
    }

    private func startTurnWithAuthRetry(
        turnID: String,
        prompt: String,
        conversationID: String,
        profileID: String?,
        attachments: [ChatAttachment],
        modelTier: String?,
        ownerEpoch: Int
    ) async throws -> ChatTurnStart {
        do {
            return try await apiClient.startTurn(
                turnID: turnID,
                prompt: prompt,
                conversationID: conversationID,
                profileID: profileID,
                attachments: attachments,
                modelTier: modelTier
            )
        } catch let ChatAPIError.server(statusCode, _, _) where statusCode == 401 || statusCode == 403 {
            // First attempt got a 401/403. Try one forced refresh; if it succeeds,
            // retry once. A rejected refresh is terminal (it latched `authRequired`);
            // a retry that is rejected again is not, because the refresh endpoint
            // just honoured the credentials (see
            // `AuthManager.sessionEndedAfterRejection`).
            do {
                try await authManager.refreshIfNeeded(force: true, ownerEpoch: ownerEpoch)
            } catch {
                // The forced refresh is single-flight, so awaiting it does not observe
                // this send's cancellation. If a chat switch cancelled runSendTurn
                // while it was in flight, bail as cancelled rather than surface a
                // superseded send's error (terminal OR transient).
                try Task.checkCancellation()
                switch error {
                case AuthError.authRejected, AuthError.noCredentials:
                    // Terminal rejection (or superseded session): runSendTurn's catch
                    // finalizes the bubble without a Retry affordance.
                    throw AuthError.noCredentials
                default:
                    // Transient refresh failure: surface it via the normal path.
                    throw error
                }
            }

            // Refresh succeeded but is single-flight, so awaiting it did not observe
            // this send's cancellation. If a chat switch cancelled runSendTurn, bail
            // before issuing a second POST — the first rejection registered no turn,
            // so retrying would start an orphan server-side turn.
            try Task.checkCancellation()

            // Refresh succeeded; retry the turn start with the SAME turnID.
            return try await apiClient.startTurn(
                turnID: turnID,
                prompt: prompt,
                conversationID: conversationID,
                profileID: profileID,
                attachments: attachments,
                modelTier: modelTier
            )
        }
    }

    private func runSendTurn(_ session: ActiveTurnSession) async {
        let turnID = session.turnID
        let prompt = session.prompt
        let id = session.conversationID
        let attachments = session.attachments
        let assistantMessageID = session.assistantMessageID
        let streamToken = session.streamToken
        let previousSummary = session.previousSummary
        // Capture the auth epoch at send start; a 401 that arrives after a
        // logout+login (epoch bumped) must not clear the new session's credentials.
        let startEpoch = authManager.authEpoch
        // Retire this turn's optimistic pending mark on EVERY return path —
        // completion, recovery, failure, cancellation, and the superseded early
        // returns below — so a row can never stay pending (and pinned over the
        // server summary) forever. The explicit removals on the completed/
        // recovered paths run earlier so their refresh already uses the server;
        // this is the catch-all and is idempotent.
        defer { optimisticPendingByTurnID.removeValue(forKey: turnID) }
        // Retire this send's suspend marker on EVERY exit — including the
        // superseded early returns that bypass `finishStreaming` — so a stale
        // token can never linger and make a later transport for a reattached
        // session look suspended.
        defer { clearSuspendedToken(streamToken) }
        // The send's resume/ack cursor. Threaded `inout` through the subscription
        // consumers as the working value, then mirrored into the session
        // (`session.lastAppliedSeq`) after each subscription so the cursor
        // SURVIVES this transport task — a resync/retry reattaching to the session
        // resumes from just past it (see `ActiveTurnSession`).
        var lastSeq: Int? = session.lastAppliedSeq
        // Becomes true once startTurn returns: the backend persists the user
        // message inside start_turn, so a successful return means the
        // conversation is now server-backed and its optimistic row must NOT be
        // removed on a later failure.
        var startSucceeded = false
        do {
            let start = try await startTurnRecoveringLostResponse(
                turnID: turnID,
                prompt: prompt,
                conversationID: id,
                profileID: session.profileID,
                attachments: attachments,
                modelTier: session.modelTier,
                ownerEpoch: startEpoch
            )
            startSucceeded = true
            syncBreadcrumb("Chat.sendStep", [
                "step": "turn_started",
                "turn_id": turnID,
                "already_complete": String(start.alreadyComplete),
            ])
            // The first send of a generated launch draft makes the conversation
            // server-backed. Clear the launch-draft sentinel — gated on
            // `id == self.conversationID` (this send is still for the displayed
            // conversation), NOT the supersession guard below: a New Chat / switch
            // moves `conversationID` to a DIFFERENT draft (the flag then belongs to
            // that draft, and following the current unsaved id would re-introduce the
            // 404 loop), but a background/suspend — which cancels this task WITHOUT
            // changing `conversationID` — must still clear the flag so the
            // now-server-backed turn reattaches and follows on foreground instead of
            // staying stuck. Only eagerly (re)start the stream when this send is still
            // current; otherwise the foreground resync establishes it.
            if opensGeneratedLaunchDraft, id == self.conversationID {
                opensGeneratedLaunchDraft = false
                if !Task.isCancelled, currentStreamToken == streamToken {
                    startLiveEvents(reason: .newConversation)
                }
            }
            let stopAfterRegistrationConversationID = stopAfterRegistrationByTurnID.removeValue(forKey: turnID)
            guard !Task.isCancelled, currentStreamToken == streamToken else {
                if let stopConversationID = stopAfterRegistrationConversationID {
                    let turnToCancel = ActiveChatTurn(turnID: turnID, conversationID: stopConversationID)
                    Task { [weak self] in
                        guard let self else {
                            return
                        }
                        do {
                            _ = try await self.requestStopWithRetry(turnToCancel)
                        } catch {
                            if self.shouldSurfaceStopWarning(for: turnToCancel) {
                                // Surface inline on the stop-warning line, not a modal.
                                let message = "Could not stop the assistant. \(error.localizedDescription)"
                                self.stopWarningMessage = message
                                self.recordInlineActionFailure(message, operation: .stopTurn)
                            }
                            self.errorReporter.report(error, component: "Chat.stopTurn")
                        }
                    }
                }
                return
            }
            registeredTurnIDs.insert(turnID)
            let pendingSteers = pendingSteersByTurnID.removeValue(forKey: turnID) ?? []
            let hadPendingStop = pendingStopTurnIDs.remove(turnID) != nil
                || stopAfterRegistrationConversationID != nil
            if start.alreadyComplete {
                if hadPendingStop || stopRequestedTurnIDs.contains(turnID) {
                    detachPendingSteers(pendingSteers, requeue: false)
                } else {
                    detachPendingSteers(pendingSteers, requeue: true)
                }
                // The retried turn finished durably but is not replayable from the
                // hub. Don't subscribe; reload persisted history to surface it.
                if start.incomplete {
                    // Surface inline at the point of action (§4.5), never a modal.
                    // The turn is durable server-side, so the retry affordance
                    // reconciles (reloads history) rather than re-POSTing.
                    presentInlineSendFailure(
                        "The assistant reply could not be recovered. Tap retry to reload.",
                        session: session,
                        postAccepted: true,
                        lastAppliedSeq: lastSeq
                    )
                } else {
                    // Turn settled (durably complete): retire the optimistic mark
                    // before the recovery refresh so it surfaces the authoritative
                    // server summary, matching the completed/410 paths.
                    optimisticPendingByTurnID.removeValue(forKey: turnID)
                    await recoverByReloadingHistory(
                        conversationID: id,
                        assistantMessageID: assistantMessageID,
                        streamToken: streamToken
                    )
                }
                finishStreaming(streamToken)
                return
            }
            if hadPendingStop {
                detachPendingSteers(pendingSteers, requeue: false)
                let secured: Bool
                do {
                    secured = try await requestStopWithRetry(ActiveChatTurn(turnID: turnID, conversationID: id))
                } catch {
                    errorReporter.report(error, component: "Chat.stopTurn")
                    guard !Task.isCancelled, currentStreamToken == streamToken, conversationID == id else {
                        return
                    }
                    // The stop's retried cancel threw: surface inline on the
                    // stop-warning line, never a modal (§4.5). The turn keeps
                    // running, so leave the bubble as-is rather than marking failed.
                    let message = "Could not stop the assistant. \(error.localizedDescription)"
                    stopWarningMessage = message
                    recordInlineActionFailure(message, operation: .stopTurn)
                    finishStreaming(streamToken)
                    return
                }
                guard !Task.isCancelled, currentStreamToken == streamToken else {
                    return
                }
                if !secured {
                    stopWarningMessage = "Stop could not be confirmed. Pending approvals from this turn may still be active."
                }
            }
            if !hadPendingStop {
                for prompt in pendingSteers {
                    let activeTurn = ActiveChatTurn(turnID: turnID, conversationID: id)
                    let result: SteerSubmissionResult
                    do {
                        result = try await requestSteerWithRetry(activeTurn, prompt: prompt)
                    } catch {
                        errorReporter.report(error, component: "Chat.steerTurn")
                        guard !Task.isCancelled, currentStreamToken == streamToken, conversationID == id else {
                            return
                        }
                        removeInFlightSteer(prompt)
                        removeAwaitingEchoSteer(prompt)
                        steerErrorMessage = error.localizedDescription
                        continue
                    }
                    guard !Task.isCancelled, currentStreamToken == streamToken, conversationID == id else {
                        if conversationID != id {
                            await handleSteerSubmissionResult(
                                result,
                                prompt: prompt,
                                activeTurn: activeTurn
                            )
                        }
                        return
                    }
                    await handleSteerSubmissionResult(
                        result,
                        prompt: prompt,
                        activeTurn: activeTurn
                    )
                }
            }

            // Capture the auth epoch BEFORE the GET so a 401/403 forced refresh is
            // fenced on the session that made the request, not one re-read after the
            // failure (a logout/re-login mid-flight would otherwise be missed).
            let firstSubscribeEpoch = authManager.authEpoch
            var outcome = await runTurnSubscription(
                conversationID: id,
                fromSeq: start.firstSeq,
                ackSeq: lastSeq,
                turnID: turnID,
                assistantMessageID: assistantMessageID,
                lastSeq: &lastSeq
            ).outcome
            session.lastAppliedSeq = lastSeq
            // Resume the live token stream across mid-turn drops instead of
            // stranding on the disconnected indicator. The turn keeps running
            // durably on the server and the hub replays events with
            // `seq >= from_seq`, so a severed connection — a `stream_dropped`
            // frame, a transient 5xx, or a bare EOF from a proxy request-timeout
            // (`.dropped`/`.interrupted`) — is recoverable: resubscribe from just
            // after the last applied seq (still acking `lastSeq`; resuming from
            // `lastSeq` would re-apply the last event) and keep streaming.
            //
            // The loop continues for the whole life of the turn. A resume only
            // counts toward giving up when it ends *immediately with no new
            // events* — an instant drain-and-close, which is how `follow=false`
            // reports a turn that has finished or rotated out of the hub. A resume
            // that applies new events, or that the server held open for a while
            // (it blocks on the live queue only while a turn is still running —
            // e.g. a quiet, long-running tool call between streamed frames),
            // resets the streak so a healthy turn is never abandoned mid-flight.
            // Only after `maxConsecutiveStreamResumes` instant no-progress closes
            // do we stop and fall back to a history reload. Back off only between
            // those closes so a healthy resume after a real drop is immediate.
            var noProgressResumes = 0
            var resumeDelay = liveReconnectInitialDelaySeconds
            // A stream-GET 401/403 after the accepted POST is not fatal on its own:
            // force one credential refresh and, on success, resume the durable turn
            // (finding F3). One attempt only — a repeated 401 after refresh is a real
            // rejection that latched `authRequired` and must stop the loop.
            var authRefreshAttempted = false
            var authFailureIsTerminal = false
            if !authRefreshAttempted, Self.authStatusForFailure(outcome) != nil {
                authRefreshAttempted = true
                (outcome, authFailureIsTerminal) = await resolveAuthFailure(
                    outcome,
                    capturedEpoch: firstSubscribeEpoch
                )
                session.lastAppliedSeq = lastSeq
            }
            while outcome == .dropped || outcome == .interrupted {
                guard !Task.isCancelled, currentStreamToken == streamToken,
                      noProgressResumes < maxConsecutiveStreamResumes
                else {
                    break
                }
                if noProgressResumes > 0 {
                    try? await Task.sleep(for: .seconds(resumeDelay))
                    guard !Task.isCancelled, currentStreamToken == streamToken else {
                        return
                    }
                }
                let seqBeforeResume = lastSeq
                let resumeSubscribeEpoch = authManager.authEpoch
                let resumeAttempt = await runTurnSubscription(
                    conversationID: id,
                    fromSeq: lastSeq.map { $0 + 1 } ?? start.firstSeq,
                    ackSeq: lastSeq,
                    turnID: turnID,
                    assistantMessageID: assistantMessageID,
                    lastSeq: &lastSeq
                )
                let resumeEndedAt = Date()
                outcome = resumeAttempt.outcome
                session.lastAppliedSeq = lastSeq
                if Self.authStatusForFailure(outcome) != nil {
                    if !authRefreshAttempted {
                        authRefreshAttempted = true
                        (outcome, authFailureIsTerminal) = await resolveAuthFailure(
                            outcome,
                            capturedEpoch: resumeSubscribeEpoch
                        )
                    } else {
                        let rejectedToken: String? = if case .failed(_, let error) = outcome {
                            (error as? ChatAPIError)?.rejectedAccessToken
                        } else {
                            nil
                        }
                        if await authManager.sessionEndedAfterRejection(
                            ownerEpoch: resumeSubscribeEpoch,
                            rejectedAccessToken: rejectedToken
                        ) {
                            authManager.markAuthRequiredIfCurrent(capturedEpoch: resumeSubscribeEpoch)
                            authFailureIsTerminal = true
                        }
                    }
                    session.lastAppliedSeq = lastSeq
                    guard !Task.isCancelled, currentStreamToken == streamToken else {
                        return
                    }
                }
                let heldOpen = resumeAttempt.connectedAt.map {
                    resumeEndedAt.timeIntervalSince($0) >= streamResumeLivenessSeconds
                } ?? false
                if lastSeq != seqBeforeResume || heldOpen {
                    noProgressResumes = 0
                    resumeDelay = liveReconnectInitialDelaySeconds
                } else {
                    noProgressResumes += 1
                    resumeDelay = min(resumeDelay * 2, liveReconnectMaxDelaySeconds)
                }
            }

            // A superseded send (newer send or conversation switch) must not apply
            // the tail work below — that belongs to the turn that replaced us.
            guard !Task.isCancelled, currentStreamToken == streamToken, conversationID == id else {
                return
            }

            switch outcome {
            case .completed(let status):
                // Acknowledge the highest received seq so the server suppresses the
                // disconnect push for a reply we actually saw. Fire-and-forget so
                // UI completion isn't blocked on the ack.
                if let lastSeq {
                    let ackClient = apiClient
                    Task { try? await ackClient.acknowledge(conversationID: id, ackSeq: lastSeq) }
                }
                completeStream(assistantMessageID: assistantMessageID)
                // Turn settled: the server reflects this send, so retire the
                // optimistic mark before refreshing so the authoritative summary
                // (with the reply preview) replaces the held row.
                optimisticPendingByTurnID.removeValue(forKey: turnID)
                await refreshRecentConversations()
                await mergeNewMessages(
                    conversationID: id,
                    userInitiated: false,
                    allowingStreamToken: streamToken
                )
                guard !Task.isCancelled, currentStreamToken == streamToken, conversationID == id else {
                    return
                }
                if status == "cancelled" || status == "failed" || stopRequestedTurnIDs.contains(turnID) {
                    clearRecoverableSteers()
                } else {
                    recoverUnconsumedSteers()
                }
            case .reloadHistory, .dropped, .interrupted:
                if stopRequestedTurnIDs.contains(turnID) {
                    clearRecoverableSteers()
                } else {
                    dropAcceptedSteersAwaitingEcho()
                }
                // The connection dropped before turn_ended, but the turn keeps
                // running durably. Mark it ended for the follow loop FIRST: the
                // always-on follow stream still carries this turn's later tokens,
                // and once `finishStreaming` flips `isStreaming` false it would
                // otherwise render that tail into a fresh `local_follow_` bubble —
                // a duplicate of the partial reply this reload surfaces as a `msg_`
                // row. Suppressing the live re-render lets the durable reply land
                // through history catch-up (and the completion push) instead.
                markTurnEnded(turnID, status: nil)
                // The durable turn has settled; retire the optimistic mark so the
                // reload below surfaces the authoritative server summary.
                optimisticPendingByTurnID.removeValue(forKey: turnID)
                // Reload persisted history silently. Don't write to `errorMessage`:
                // that drives a modal "Chat Error" alert, which would be spurious
                // for a reply that actually succeeded. The disconnected indicator
                // is the appropriate non-modal signal.
                await recoverByReloadingHistory(
                    conversationID: id,
                    assistantMessageID: assistantMessageID,
                    streamToken: streamToken
                )
            case let .failed(message, error):
                // A fatal subscribe failure ends this send. Clear any steer the
                // user had in flight/awaiting echo (as the failed-completion path
                // does) so a stranded text entry doesn't keep blocking re-sending
                // the same steer as a normal draft.
                clearRecoverableSteers()
                session.lastAppliedSeq = lastSeq
                if Self.authStatusForFailure(outcome) != nil && (authFailureIsTerminal || authManager.authRequired) {
                    // A stream 401/403 whose forced refresh was rejected: the auth
                    // layer latched `authRequired`, which drives the re-auth
                    // affordance. Finalize the bubble (no lingering spinner) but
                    // record NO Retry — retrying would just replay the unauthorized
                    // request (finding F3).
                    finalizeBubbleAuthRejected(message, assistantMessageID: assistantMessageID)
                } else {
                    // The POST was accepted (`startTurn` returned), so the turn is
                    // durable server-side: surface inline with a reconcile-on-retry
                    // affordance, never a modal (§4.5).
                    presentInlineSendFailure(
                        message,
                        session: session,
                        postAccepted: true,
                        lastAppliedSeq: lastSeq,
                        underlyingError: error
                    )
                }
            }
        } catch ChatAPIError.turnAlreadyRunning(let activeTurnID, let steerable) {
            // Another client already has a running turn in this conversation.
            // Remove the rejected optimistic send, adopt the server's turn, and
            // steer when steerable (bounded to 1 conflict→steer→409→resend hop
            // for legacy servers that omit `steerable`), or preserve the draft
            // with non-fatal feedback when the running turn cannot be steered.
            guard !isSuspendCancelled(streamToken),
                  !Task.isCancelled,
                  currentStreamToken == streamToken,
                  conversationID == id
            else {
                return
            }
            removeLocalAssistantPlaceholder(assistantMessageID)
            messages.removeAll {
                $0.id.hasPrefix("local_user_") && $0.turnID == turnID
            }
            registeredTurnIDs.remove(turnID)
            let pendingSteers = pendingSteersByTurnID.removeValue(forKey: turnID) ?? []
            let wasPendingStop = pendingStopTurnIDs.remove(turnID) != nil
            let hadStopAfterRegistration = stopAfterRegistrationByTurnID.removeValue(forKey: turnID) != nil
            let wasStopRequested = stopRequestedTurnIDs.remove(turnID) != nil
            let hadPendingStop = wasPendingStop || hadStopAfterRegistration || wasStopRequested
            activeTurnSession = nil
            currentStreamToken = nil
            streamTask = nil
            if !steerable {
                nonSteerableTurnIDs.insert(activeTurnID)
            }
            if session.isRouted {
                rollbackOptimisticSummaryIfUnowned(
                    conversationID: id, turnID: turnID, to: previousSummary
                )
                knownRunningTurnIDs.insert(activeTurnID)
                _ = adoptRunningTurn(turnID: activeTurnID, conversationID: id)
                if lastProcessedInitialPrompt == prompt {
                    lastProcessedInitialPrompt = nil
                }
                enqueueHeldRoutedPrompt(prompt, conversationID: id, atFront: true)
                return
            }
            prependMissingDraftAttachments(attachments)
            reportTurnHandleRecovery(source: "start_turn_conflict", turnID: activeTurnID)
            guard let activeTurn = adoptRunningTurn(turnID: activeTurnID, conversationID: id) else {
                return
            }
            if hadPendingStop {
                rollbackOptimisticSummaryIfUnowned(
                    conversationID: id, turnID: turnID, to: previousSummary
                )
                detachPendingSteers(pendingSteers, requeue: false)
                await stopTurn()
                return
            }
            for pendingSteer in pendingSteers {
                removeInFlightSteer(pendingSteer)
                removeAwaitingEchoSteer(pendingSteer)
            }
            if !steerable || session.conflictSteerHopsUsed >= 1 {
                nonSteerableTurnIDs.insert(activeTurnID)
                rollbackOptimisticSummaryIfUnowned(
                    conversationID: id, turnID: turnID, to: previousSummary
                )
                recoverSteerAsDraft(prompt)
                for pendingSteer in pendingSteers {
                    recoverSteerAsDraft(pendingSteer)
                }
                steerErrorMessage = Self.nonSteerableTurnMessage
                return
            }
            if prompt.isEmpty {
                rollbackOptimisticSummaryIfUnowned(
                    conversationID: id, turnID: turnID, to: previousSummary
                )
                steerErrorMessage = "Wait for the running reply to finish before sending attachments."
                for pendingSteer in pendingSteers {
                    recoverSteerAsDraft(pendingSteer)
                }
                return
            }
            let nextConflictHops = session.conflictSteerHopsUsed + 1
            if !(await submitSteerPrompt(prompt, activeTurn: activeTurn, conflictSteerHopsUsed: nextConflictHops)) {
                rollbackOptimisticSummaryIfUnowned(
                    conversationID: id, turnID: turnID, to: previousSummary
                )
                if conversationID == id {
                    // `.notSteerable` already restored the prompt in `handleSteerSubmissionResult`;
                    // only restore here for non-steerable-independent steer failures (e.g. 400/500).
                    if !nonSteerableTurnIDs.contains(activeTurnID) {
                        recoverSteerAsDraft(prompt)
                    }
                } else {
                    recoverSteerAsDraft(prompt, inConversation: id)
                }
            }
            for pendingSteer in pendingSteers {
                guard conversationID == id else {
                    recoverSteerAsDraft(pendingSteer, inConversation: id)
                    continue
                }
                // Each submission yields: history reconciliation or a turn-ended
                // event can retire the adopted turn before the next prompt.
                // No send task remains to drain a pre-registration queue for it.
                guard activeTurnIdentity == activeTurn else {
                    if canRecoverSteerAfterTurnEnded(activeTurnID, defaultWhenUnknown: true) {
                        recoverSteerAsDraft(pendingSteer)
                    }
                    continue
                }
                if nonSteerableTurnIDs.contains(activeTurnID) {
                    recoverSteerAsDraft(pendingSteer)
                    continue
                }
                _ = await submitSteerPrompt(
                    pendingSteer,
                    activeTurn: activeTurn,
                    conflictSteerHopsUsed: nextConflictHops
                )
            }
            return
        } catch is CancellationError {
            // A suspend-cancel (real background) must preserve the turn for
            // foreground reattach: no queued stop-cancel POST, no optimistic
            // rollback, no "Response stopped." bubble text, and — via the
            // suspend-aware `finishStreaming` below — the `ActiveTurnSession`
            // survives. Bail before any user-cancel side effect.
            if isSuspendCancelled(streamToken) {
                queueIfUnconfirmed(session, startSucceeded: startSucceeded)
                finishStreaming(streamToken)
                return
            }
            _ = await cancelStopQueuedBeforeRegistration(for: turnID)
            // A kickoff cancelled before startTurn returned (switch/new chat right
            // after sending) persisted nothing, so roll back its optimistic row —
            // unless a superseding send for the same conversation now owns it.
            if !startSucceeded {
                rollbackOptimisticSummaryIfUnowned(
                    conversationID: id, turnID: turnID, to: previousSummary
                )
            }
            if conversationID == id {
                markStreamStopped(assistantMessageID: assistantMessageID)
            }
        } catch {
            // A suspend-cancel (real background) whose in-flight turn POST was torn
            // down surfaces as a transport cancellation (URLError.cancelled), NOT a
            // Swift CancellationError, so it lands in this generic catch rather than
            // the one above. `isSuspendCancelled` is the authoritative signal
            // regardless of the thrown error type: take the same silent suspend path
            // (preserve the turn for foreground reattach) with no user-cancel side
            // effects — no rollback, no error modal, no "failed" bubble.
            if isSuspendCancelled(streamToken) {
                queueIfUnconfirmed(session, startSucceeded: startSucceeded)
                finishStreaming(streamToken)
                return
            }
            let stopRequested = await cancelStopQueuedBeforeRegistration(for: turnID)
            if !stopRequested, conversationID == id {
                recoverPendingSteersAsDraft(for: turnID)
            }
            // Reaching here means starting the turn failed even after asking again.
            // The server may still have the turn if every response was lost; its
            // saved reply retires this failure when it arrives (see
            // `retireFailuresWithSavedReplies`).
            // Undo the optimistic list change: drop a brand-new conversation's
            // phantom row, or restore an existing conversation's pre-send summary
            // so the failed prompt doesn't stay pinned at the top (the freshness
            // guard would otherwise keep the newer optimistic row).
            if !startSucceeded {
                rollbackOptimisticSummaryIfUnowned(
                    conversationID: id, turnID: turnID, to: previousSummary
                )
            }
            // Without a connection the message waits in the outbox under the same
            // turn id instead of failing, unless the user has since stopped it.
            if !startSucceeded, !stopRequested, !Task.isCancelled, currentStreamToken == streamToken,
               conversationID == id,
               let outbox, SendOutbox.isConnectivityFailure(error)
            {
                removeLocalAssistantPlaceholder(assistantMessageID)
                messages.removeAll { $0.id.hasPrefix("local_user_") && $0.turnID == turnID }
                outbox.enqueue(.turn(session.queuedTurn))
                finishStreaming(streamToken)
                return
            }
            guard !Task.isCancelled, currentStreamToken == streamToken, conversationID == id else {
                return
            }
            // A terminal auth failure on turn-start has already latched
            // `authRequired`; `presentInlineSendFailure` suppresses its inline retry,
            // which would just re-POST into the same rejection (finding 7). A 401/403
            // that survived a successful refresh keeps its Retry: the session is fine.
            // Retry re-POSTs the SAME turn id, which cannot double-send whether or not
            // the server got it (it dedupes on the id). Surface inline at the point
            // of action with that retry affordance, not a modal.
            presentInlineSendFailure(
                error.localizedDescription,
                session: session,
                postAccepted: startSucceeded,
                lastAppliedSeq: lastSeq,
                underlyingError: error
            )
        }
        finishStreaming(streamToken)
    }

    /// The app left the screen before the server confirmed the turn, so it may
    /// never have arrived. Leave it with the outbox: a repeat under the same id
    /// is harmless if it did.
    private func queueIfUnconfirmed(_ session: ActiveTurnSession, startSucceeded: Bool) {
        guard !startSucceeded, stopAfterRegistrationByTurnID[session.turnID] == nil else {
            return
        }
        outbox?.enqueue(.turn(session.queuedTurn))
    }

    /// The HTTP status of a subscription-`.failed` outcome that must route to the
    /// auth flow (a stream-GET 401/403 after an accepted POST), or nil for any
    /// other fatal failure. A 401/403 here means the token the client believed
    /// fresh was rejected mid-turn; a Retry button would just replay the
    /// unauthorized request (finding F3).
    private static func authStatusForFailure(_ outcome: TurnSubscriptionOutcome) -> Int? {
        guard case .failed(_, let error) = outcome,
              let apiError = error as? ChatAPIError,
              let statusCode = apiError.httpStatusCode,
              statusCode == 401 || statusCode == 403
        else {
            return nil
        }
        return statusCode
    }

    /// Resolve a subscription outcome that failed with an auth 401/403 by forcing
    /// exactly one credential refresh through M1's epoch-fenced single-flight
    /// `refreshIfNeeded(force:ownerEpoch:)`: on success the durable turn is
    /// resumable, so return `.dropped` to feed the resume loop; on a terminal
    /// rejection latch `authRequired` (matching the coordinator's stream loops) and
    /// return the original `.failed` so the caller finalizes the bubble without a
    /// Retry affordance. A transient refresh failure is likewise treated as
    /// non-resumable rather than spinning the resume loop against a still-401
    /// stream. Any non-auth failure passes through unchanged.
    /// - Parameter capturedEpoch: the auth epoch captured by the caller BEFORE the
    ///   subscription GET began. Fencing the forced refresh and the terminal latch on
    ///   this epoch (rather than re-reading `authEpoch` here, after the failure)
    ///   ensures a logout/re-login that completed while the GET was in flight causes
    ///   the stale rejection to be ignored rather than acting on the fresh session.
    private func resolveAuthFailure(
        _ outcome: TurnSubscriptionOutcome,
        capturedEpoch: Int
    ) async -> (outcome: TurnSubscriptionOutcome, isTerminalAuth: Bool) {
        guard Self.authStatusForFailure(outcome) != nil else {
            return (outcome, false)
        }
        let rejectedAccessToken: String? = if case .failed(_, let error) = outcome {
            (error as? ChatAPIError)?.rejectedAccessToken
        } else {
            nil
        }
        do {
            try await authManager.refreshIfNeeded(
                force: true,
                ownerEpoch: capturedEpoch,
                rejectedAccessToken: rejectedAccessToken
            )
            return (.dropped, false)
        } catch AuthError.authRejected, AuthError.noCredentials {
            authManager.markAuthRequiredIfCurrent(capturedEpoch: capturedEpoch)
            return (outcome, true)
        } catch {
            return (outcome, false)
        }
    }

    /// Subscribe to a turn and consume its events, mapping connection failures to
    /// a ``TurnSubscriptionOutcome`` instead of throwing. Only a fatal,
    /// non-recoverable failure (e.g. auth) becomes `.failed`; a dropped or
    /// interrupted connection becomes a recoverable outcome because the durable
    /// turn keeps running server-side. Also returns `connectedAt` (nil if the
    /// stream failed before headers arrived) so callers measure stream liveness
    /// from an established connection, not from pre-connect timeout latency.
    private func runTurnSubscription(
        conversationID id: String,
        fromSeq: Int,
        ackSeq: Int?,
        turnID: String,
        assistantMessageID: String,
        lastSeq: inout Int?
    ) async -> (outcome: TurnSubscriptionOutcome, connectedAt: Date?) {
        var diagnostics = ChatStreamDiagnostics()
        do {
            let events = try await apiClient.subscribeToTurn(
                conversationID: id,
                fromSeq: fromSeq,
                ackSeq: ackSeq
            )
            diagnostics.connectedAt = Date()
            let outcome = try await consumeTurnStream(
                events,
                turnID: turnID,
                assistantMessageID: assistantMessageID,
                lastSeq: &lastSeq,
                diagnostics: &diagnostics
            )
            // A clean turn_ended is the happy path; only breadcrumb the cases the
            // recovery layer otherwise swallows silently (the reported symptom).
            if !outcome.isCompleted {
                reportStreamOutcome(
                    phase: "send-subscribe",
                    outcome: Self.outcomeLabel(outcome),
                    error: nil,
                    fromSeq: fromSeq,
                    diagnostics: diagnostics
                )
            }
            return (outcome, diagnostics.connectedAt)
        } catch is CancellationError {
            reportStreamOutcome(
                phase: "send-subscribe",
                outcome: "interrupted",
                error: CancellationError(),
                fromSeq: fromSeq,
                diagnostics: diagnostics
            )
            return (.interrupted, diagnostics.connectedAt)
        } catch let error as ChatAPIError {
            let outcome: TurnSubscriptionOutcome
            if case .server(let statusCode, _, _) = error, statusCode == 410 {
                outcome = .reloadHistory
            } else if case .server(let statusCode, _, _) = error, statusCode >= 500 {
                // The producer keeps running through a transient server error
                // on the subscribe GET; treat it as resumable rather than
                // failing the whole turn.
                outcome = .dropped
            } else {
                // Preserve the ChatAPIError so the caller can route a 401/403 to the
                // auth flow (finding F3) rather than a Retry button that would just
                // replay the unauthorized request.
                outcome = .failed(message: error.localizedDescription, error: error)
            }
            reportStreamOutcome(
                phase: "send-subscribe",
                outcome: Self.outcomeLabel(outcome),
                error: error,
                fromSeq: fromSeq,
                diagnostics: diagnostics
            )
            return (outcome, diagnostics.connectedAt)
        } catch {
            // A network drop establishing or reading the stream. The turn is
            // durable, so recover by reloading history.
            reportStreamOutcome(
                phase: "send-subscribe",
                outcome: "interrupted",
                error: error,
                fromSeq: fromSeq,
                diagnostics: diagnostics
            )
            return (.interrupted, diagnostics.connectedAt)
        }
    }

    /// Consume a turn's SSE events, applying them to the assistant bubble and
    /// tracking the highest seq seen. Throws only on a mid-stream connection drop.
    private func consumeTurnStream(
        _ events: AsyncThrowingStream<ChatStreamEvent, Error>,
        turnID: String,
        assistantMessageID: String,
        lastSeq: inout Int?,
        diagnostics: inout ChatStreamDiagnostics
    ) async throws -> TurnSubscriptionOutcome {
        for try await event in events {
            // Connection-level counters reflect real socket activity (any frame,
            // including heartbeats and other turns), so they track whether bytes
            // were still flowing before the drop — the idle-timeout signal.
            diagnostics.eventCount += 1
            diagnostics.lastEventAt = Date()
            if Task.isCancelled {
                break
            }
            // The hub dropped this subscriber (queue overflow / shutdown). Bail so
            // the caller can resubscribe from the last applied seq. Carries no
            // seq/turn id, so handle it before the turn filter and seq tracking.
            if event.type == .streamDropped {
                return .dropped
            }
            // The conversation stream carries every turn's events. In this
            // send-and-watch flow only apply events for the turn we started;
            // ignore a turn started concurrently elsewhere in the conversation.
            if let eventTurnID = event.turnID, eventTurnID != turnID {
                continue
            }
            // Renderable-signal diagnostics are scoped to our turn (after the turn
            // filter) so a concurrent turn's tool call can't set `saw_tool_call`
            // for the send we're diagnosing.
            diagnostics.lastEventType = event.type
            if event.type == .toolCall {
                diagnostics.sawToolCall = true
            }
            // Advance the ack/resume cursor ONLY for our own turn's events
            // (`turn_id == turnID`). A seq-bearing event that isn't ours — a
            // no-turn_id `message` nudge published by non-streaming saves, or a
            // concurrent turn's frame — must not inflate `ack_seq`: the hub treats
            // any turn with `ended_seq <= ack_seq` as delivered, so acking past a
            // skipped turn's `turn_ended` would suppress its disconnect push.
            // Resuming from our own seq still can't miss our events — the server
            // replays all seqs >= from_seq, so interleaved frames are re-filtered.
            // Connection-control frames (heartbeat, no-turn_id message) carry no
            // renderable content; `apply` is a no-op for them.
            if event.turnID == turnID, let seq = event.seq {
                if let current = lastSeq {
                    lastSeq = max(current, seq)
                } else {
                    lastSeq = seq
                }
                diagnostics.lastSeq = lastSeq
                recordAppliedSeq(seq)
            }
            apply(streamEvent: event, assistantMessageID: assistantMessageID)
            if event.type == .turnEnded {
                // Mark this turn ended so a late, out-of-step copy of one of its
                // tokens arriving on the always-on follow stream after the send
                // finishes can't spawn a duplicate live bubble for it.
                markTurnEnded(turnID, status: event.status)
                // A failed turn carries its error on the terminal event; surface
                // it so the bubble shows the failure rather than an empty reply.
                if event.status != "cancelled",
                   let message = event.errorMessage,
                   !message.isEmpty
                {
                    presentInlineTurnFailure(message, assistantMessageID: assistantMessageID)
                }
                return .completed(status: event.status)
            }
        }
        // The loop only exits here when the stream closed (or was cancelled)
        // without a turn_ended or stream_dropped frame — i.e. interrupted.
        return .interrupted
    }

    /// Recover from an interrupted/already-complete/rotated-out turn by dropping
    /// the optimistic assistant placeholder and reloading persisted history, so
    /// the durably saved reply surfaces instead of a fabricated completion.
    ///
    /// Deliberately silent: it does not write to `errorMessage`, because a
    /// recovered disconnect is not a chat error and surfacing one would pop a
    /// spurious modal alert for a reply that actually succeeded.
    private func recoverByReloadingHistory(
        conversationID id: String,
        assistantMessageID: String,
        streamToken: UUID
    ) async {
        // A retried bubble can be a persisted `msg_` row (a failed send already merged
        // into history), not just a `local_` placeholder. The incremental merge below
        // keys off the newest loaded persisted message, so once newer messages exist
        // it would never refetch this older row we just removed — the bubble would
        // vanish. Reload the full window in that case so the persisted turn is
        // restored authoritatively with its final content.
        let wasPersistedBubble = assistantMessageID.hasPrefix("msg_")
        removeLocalAssistantPlaceholder(assistantMessageID)
        await refreshRecentConversations()
        if wasPersistedBubble {
            await loadMessages(conversationID: id, userInitiated: false)
        } else {
            await mergeNewMessages(
                conversationID: id,
                userInitiated: false,
                allowingStreamToken: streamToken
            )
        }
    }

    /// Reset shared streaming state, but only for the still-current send: a
    /// superseded task must not nil out the new turn's streamTask.
    private func finishStreaming(_ streamToken: UUID) {
        // A suspended send's transport task is terminating for a real-background
        // teardown, not a completion: the `ActiveTurnSession`, cursors, and
        // streaming flags are deliberately preserved for foreground reattach
        // (§4.3). `suspendActiveSend()` already cleared `streamTask`/`isStreaming`;
        // the suspend marker itself is retired by `runSendTurn`'s exit `defer`.
        if isSuspendCancelled(streamToken) {
            return
        }
        if currentStreamToken == streamToken {
            isStreaming = false
            streamTask = nil
            currentStreamToken = nil
            if let turnID = activeTurnSession?.turnID {
                registeredTurnIDs.remove(turnID)
                pendingStopTurnIDs.remove(turnID)
                stopAfterRegistrationByTurnID.removeValue(forKey: turnID)
                stopRequestedTurnIDs.remove(turnID)
                pendingSteersByTurnID[turnID] = nil
                nonSteerableTurnIDs.remove(turnID)
            }
            activeTurnSession = nil
            remotePendingSteers.removeAll()
            Task { [weak self] in
                await self?.sendNextQueuedFollowUpSteerIfReady()
            }
        }
    }

    func stopTurn() async {
        guard let activeTurn = activeTurnIdentity else {
            cancelStream()
            return
        }
        stopWarningMessage = nil
        stopRequestedTurnIDs.insert(activeTurn.turnID)
        guard registeredTurnIDs.contains(activeTurn.turnID) else {
            pendingStopTurnIDs.insert(activeTurn.turnID)
            stopAfterRegistrationByTurnID[activeTurn.turnID] = activeTurn.conversationID
            return
        }
        let secured: Bool
        do {
            secured = try await requestStopWithRetry(activeTurn)
        } catch {
            guard shouldSurfaceStopWarning(for: activeTurn) else {
                return
            }
            // A stop failure surfaces inline at the point of action — the
            // stop-warning line under the composer — never a modal (§4.5).
            let message = "Could not stop the assistant. \(error.localizedDescription)"
            stopWarningMessage = message
            recordInlineActionFailure(message, operation: .stopTurn)
            errorReporter.report(error, component: "Chat.stopTurn")
            return
        }
        if !secured {
            guard shouldSurfaceStopWarning(for: activeTurn) else {
                return
            }
            stopWarningMessage = "Stop could not be confirmed. Pending approvals from this turn may still be active."
        }
    }

    func sendSteerDraft() async {
        _ = await sendSteerDraftWithResult()
    }

    @discardableResult
    private func sendSteerDraftWithResult() async -> Bool {
        let prompt = draftText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !prompt.isEmpty else {
            return false
        }
        steerErrorMessage = nil
        // No turn is running, so there is nothing to steer: the composer text is
        // just a normal message. Send it as one (sendDraft consumes and clears
        // the composer).
        guard let activeTurn = activeTurnIdentity else {
            return await sendDraft(fallbackFromSteer: true)
        }
        return await submitSteerPrompt(prompt, activeTurn: activeTurn)
    }

    @discardableResult
    private func submitSteerPrompt(
        _ prompt: String,
        activeTurn: ActiveChatTurn,
        conflictSteerHopsUsed: Int = 0
    ) async -> Bool {
        guard conversationID == activeTurn.conversationID else {
            return false
        }
        if nonSteerableTurnIDs.contains(activeTurn.turnID) {
            recoverSteerAsDraft(prompt)
            steerErrorMessage = Self.nonSteerableTurnMessage
            return false
        }
        guard !hasPendingSteer(prompt) else {
            return true
        }
        inFlightSteers.append(prompt)
        guard registeredTurnIDs.contains(activeTurn.turnID) else {
            pendingSteersByTurnID[activeTurn.turnID, default: []].append(prompt)
            return true
        }
        do {
            let result = try await requestSteerWithRetry(activeTurn, prompt: prompt)
            await handleSteerSubmissionResult(
                result,
                prompt: prompt,
                activeTurn: activeTurn,
                conflictSteerHopsUsed: conflictSteerHopsUsed
            )
            switch result {
            case .error, .notSteerable:
                return false
            case .accepted, .finished:
                return true
            }
        } catch {
            errorReporter.report(error, component: "Chat.steerTurn")
            guard activeTurnIdentity == activeTurn
                || (conversationID == activeTurn.conversationID && activeTurnIdentity == nil)
            else {
                return false
            }
            removeInFlightSteer(prompt)
            removeAwaitingEchoSteer(prompt)
            steerErrorMessage = error.localizedDescription
            return false
        }
    }

    private func adoptRunningTurn(
        turnID: String,
        conversationID: String
    ) -> ActiveChatTurn? {
        guard self.conversationID == conversationID else {
            return nil
        }
        endedTurnIDs.remove(turnID)
        reattachedRunningTurnID = turnID
        isStreaming = true
        registeredTurnIDs.insert(turnID)
        if liveFollowBubbleByTurnID[turnID] == nil {
            _ = makeLiveFollowBubble(for: turnID)
        }
        startLiveEvents(reason: .manualReconnect)
        return ActiveChatTurn(turnID: turnID, conversationID: conversationID)
    }

    private func reportTurnHandleRecovery(source: String, turnID: String) {
        errorReporter.report(
            message: "Recovered running turn before sending",
            component: "Chat.turnHandleRecovered",
            errorType: .component,
            extraData: [
                "source": source,
                "conversation_id": conversationID ?? "none",
                "turn_id": turnID,
            ],
            bypassDedupe: true
        )
    }

    private func reportSteerDegradedToSend(reason: String) {
        errorReporter.report(
            message: "Steer degraded to a normal send",
            component: "Chat.steerDegradedToSend",
            errorType: .component,
            extraData: [
                "reason": reason,
                "conversation_id": conversationID ?? "none",
            ],
            bypassDedupe: true
        )
    }

    private func handleSteerSubmissionResult(
        _ result: SteerSubmissionResult,
        prompt: String,
        activeTurn: ActiveChatTurn,
        conflictSteerHopsUsed: Int = 0
    ) async {
        let isSameConversation = conversationID == activeTurn.conversationID
        guard isSameConversation else {
            switch result {
            case .accepted:
                clearComposerIfMatching(prompt, inConversation: activeTurn.conversationID)
            case .finished, .notSteerable:
                recoverSteerAsDraft(prompt, inConversation: activeTurn.conversationID)
            case .error:
                break
            }
            return
        }
        let isCurrentTurn = activeTurnIdentity == activeTurn
        let originalTurnEnded = endedTurnIDs.contains(activeTurn.turnID)
        let originalTurnEndedCleanly = canRecoverSteerAfterTurnEnded(activeTurn.turnID)
        // A newer turn may hold identical prompt text, so a superseded result
        // must not remove its entries from the shared steer arrays.
        guard isCurrentTurn || originalTurnEnded else {
            // A history snapshot can retire a reattached turn without an end
            // event. With no replacement turn, its request still owns these
            // entries; release them instead of leaving the composer pending.
            if isSameConversation, activeTurnIdentity == nil {
                guard removeInFlightSteer(prompt) else {
                    return
                }
                switch result {
                case .accepted:
                    clearComposerIfMatching(prompt)
                case .finished, .error:
                    recoverSteerAsDraft(prompt)
                case .notSteerable(let detail):
                    nonSteerableTurnIDs.insert(activeTurn.turnID)
                    recoverSteerAsDraft(prompt)
                    steerErrorMessage = (detail?.isEmpty == false ? detail : nil) ?? Self.nonSteerableTurnMessage
                }
            } else {
                clearComposerIfMatching(prompt)
            }
            return
        }
        switch result {
        case .accepted:
            guard removeInFlightSteer(prompt) else {
                return
            }
            if originalTurnEnded {
                guard originalTurnEndedCleanly, isCurrentTurn || isSameConversation else {
                    clearComposerIfMatching(prompt)
                    return
                }
                clearComposerIfMatching(prompt)
                enqueueFollowUpSteer(prompt, conflictSteerHopsUsed: conflictSteerHopsUsed)
                await sendNextQueuedFollowUpSteerIfReady()
            } else {
                // Clear the composer as soon as the steer is accepted (matching
                // the web composer), not when the echo later arrives. The
                // match-guarded clear preserves a fresh edit the user typed while
                // the steer was in flight; awaitingEchoSteers still tracks the
                // prompt independently for recovery if the stream drops.
                clearComposerIfMatching(prompt)
                awaitingEchoSteers.append(prompt)
            }
        case .finished:
            removeInFlightSteer(prompt)
            removeAwaitingEchoSteer(prompt)
            guard isCurrentTurn || (isSameConversation && originalTurnEnded) else {
                clearComposerIfMatching(prompt)
                return
            }
            if originalTurnEnded, !originalTurnEndedCleanly {
                clearComposerIfMatching(prompt)
                return
            }
            clearComposerIfMatching(prompt)
            enqueueFollowUpSteer(prompt, conflictSteerHopsUsed: conflictSteerHopsUsed)
            if reattachedRunningTurnID == activeTurn.turnID {
                clearReattachedSession()
            } else {
                await sendNextQueuedFollowUpSteerIfReady()
            }
        case .notSteerable(let detail):
            removeInFlightSteer(prompt)
            removeAwaitingEchoSteer(prompt)
            nonSteerableTurnIDs.insert(activeTurn.turnID)
            if isCurrentTurn || isSameConversation {
                recoverSteerAsDraft(prompt)
                steerErrorMessage = (detail?.isEmpty == false ? detail : nil) ?? Self.nonSteerableTurnMessage
            }
        case .error:
            removeInFlightSteer(prompt)
            removeAwaitingEchoSteer(prompt)
            if isCurrentTurn {
                steerErrorMessage = "Could not steer the assistant. Please try again."
            } else if originalTurnEnded,
                      canRecoverSteerAfterTurnEnded(activeTurn.turnID, defaultWhenUnknown: true),
                      isSameConversation {
                recoverSteerAsDraft(prompt)
            }
        }
    }

    private func enqueueFollowUpSteer(_ prompt: String, conflictSteerHopsUsed: Int) {
        if conflictSteerHopsUsed > 0 {
            followUpConflictHopsByPrompt[prompt] = max(
                followUpConflictHopsByPrompt[prompt] ?? 0,
                conflictSteerHopsUsed
            )
        }
        queuedFollowUpSteers.append(prompt)
    }

    private enum SteerSubmissionResult {
        case accepted
        case finished
        case notSteerable(String?)
        case error
    }

    private func requestStopWithRetry(_ activeTurn: ActiveChatTurn) async throws -> Bool {
        let attempts = 5
        for attempt in 0..<attempts {
            do {
                _ = try await apiClient.cancelTurn(
                    turnID: activeTurn.turnID,
                    conversationID: activeTurn.conversationID
                )
                return true
            } catch let error as ChatAPIError {
                if !Self.isRetryableTurnControlError(error) {
                    errorReporter.report(error, component: "Chat.stopTurn")
                    return false
                }
            } catch let error as URLError {
                guard Self.isRetryableTurnTransportError(error) else {
                    throw error
                }
            }
            await sleepBeforeTurnControlRetry(attempt: attempt, attempts: attempts)
        }
        return false
    }

    private func cancelStopQueuedBeforeRegistration(for turnID: String) async -> Bool {
        guard let conversationID = stopAfterRegistrationByTurnID.removeValue(forKey: turnID) else {
            return false
        }
        let pendingSteers = pendingSteersByTurnID.removeValue(forKey: turnID) ?? []
        if self.conversationID == conversationID {
            detachPendingSteers(pendingSteers, requeue: false)
        }
        let turnToCancel = ActiveChatTurn(turnID: turnID, conversationID: conversationID)
        let cancellationTask = Task { [weak self] in
            guard let self else {
                return false
            }
            do {
                return try await self.requestStopWithRetry(turnToCancel)
            } catch {
                if self.shouldSurfaceStopWarning(for: turnToCancel) {
                    // Surface inline on the stop-warning line, not a modal (§4.5).
                    let message = "Could not stop the assistant. \(error.localizedDescription)"
                    self.stopWarningMessage = message
                    self.recordInlineActionFailure(message, operation: .stopTurn)
                }
                self.errorReporter.report(error, component: "Chat.stopTurn")
                return false
            }
        }
        let secured = await cancellationTask.value
        if !secured, shouldSurfaceStopWarning(for: turnToCancel) {
            stopWarningMessage = "Stop could not be confirmed. Pending approvals from this turn may still be active."
        }
        return true
    }

    private func requestSteerWithRetry(
        _ activeTurn: ActiveChatTurn,
        prompt: String,
        inputID: String = UUID().uuidString
    ) async throws -> SteerSubmissionResult {
        let attempts = 5
        var lastWasNotFound = false
        var hadAmbiguousFailure = false
        for attempt in 0..<attempts {
            do {
                _ = try await apiClient.steerTurn(
                    turnID: activeTurn.turnID,
                    conversationID: activeTurn.conversationID,
                    prompt: prompt,
                    inputID: inputID
                )
                return .accepted
            } catch let error as ChatAPIError {
                switch error {
                case .turnNotSteerable(let detail):
                    return .notSteerable(detail)
                case .turnNotRunning:
                    return hadAmbiguousFailure ? .error : .finished
                case .server(let statusCode, _, _) where statusCode == 409:
                    return hadAmbiguousFailure ? .error : .finished
                case .server(let statusCode, _, _) where statusCode == 404:
                    lastWasNotFound = true
                case .server(let statusCode, _, _) where statusCode < 500:
                    errorReporter.report(error, component: "Chat.steerTurn")
                    return .error
                default:
                    hadAmbiguousFailure = true
                    lastWasNotFound = false
                }
            } catch let error as URLError {
                guard Self.isRetryableTurnTransportError(error) else {
                    throw error
                }
                hadAmbiguousFailure = true
                lastWasNotFound = false
            }
            await sleepBeforeTurnControlRetry(attempt: attempt, attempts: attempts)
        }
        return lastWasNotFound && !hadAmbiguousFailure ? .finished : .error
    }

    private static func isRetryableTurnControlError(_ error: ChatAPIError) -> Bool {
        if case .server(let statusCode, _, _) = error {
            return statusCode == 404 || statusCode >= 500
        }
        return false
    }

    private static func isRetryableTurnTransportError(_ error: URLError) -> Bool {
        switch error.code {
        case .timedOut, .networkConnectionLost, .notConnectedToInternet,
             .cannotConnectToHost, .cannotFindHost, .dnsLookupFailed,
             .badServerResponse, .resourceUnavailable:
            return true
        default:
            return false
        }
    }

    private func sleepBeforeTurnControlRetry(attempt: Int, attempts: Int) async {
        guard attempt < attempts - 1 else {
            return
        }
        try? await Task.sleep(for: .milliseconds(150 * (attempt + 1)))
    }

    private func recoverUnconsumedSteers() {
        guard !awaitingEchoSteers.isEmpty else {
            return
        }
        queuedFollowUpSteers.append(contentsOf: awaitingEchoSteers)
        awaitingEchoSteers.removeAll()
    }

    private func clearRecoverableSteers() {
        for prompt in inFlightSteers + awaitingEchoSteers + queuedFollowUpSteers {
            clearComposerIfMatching(prompt)
        }
        inFlightSteers.removeAll()
        awaitingEchoSteers.removeAll()
        queuedFollowUpSteers.removeAll()
        followUpConflictHopsByPrompt.removeAll()
        remotePendingSteers.removeAll()
    }

    private func dropAcceptedSteersAwaitingEcho() {
        for prompt in awaitingEchoSteers {
            clearComposerIfMatching(prompt)
        }
        awaitingEchoSteers.removeAll()
    }

    private func markTurnEnded(_ turnID: String, status: String?) {
        endedTurnIDs.insert(turnID)
        nonSteerableTurnIDs.remove(turnID)
        turnLifecycleEpoch += 1
        turnEndedEpochByTurnID[turnID] = turnLifecycleEpoch
        if let status {
            endedTurnStatusByTurnID[turnID] = status
        }
    }

    /// Whether a steer for a turn that has already ended can still be recovered
    /// (re-sent as a follow-up or restored to the draft). A turn that ended as
    /// `cancelled`/`failed` is never recoverable. `defaultWhenUnknown` is the
    /// answer when the turn ended without a recorded status (e.g. it was
    /// finalized off the always-on follow stream): an accepted steer treats an
    /// unknown status conservatively (false), a failed-steer recovery
    /// optimistically (true).
    private func canRecoverSteerAfterTurnEnded(
        _ turnID: String,
        defaultWhenUnknown: Bool = false
    ) -> Bool {
        guard let status = endedTurnStatusByTurnID[turnID] else {
            return defaultWhenUnknown
        }
        return status != "cancelled" && status != "failed"
    }

    private func shouldSurfaceStopWarning(for stoppedTurn: ActiveChatTurn) -> Bool {
        activeTurnIdentity == stoppedTurn
            || (activeTurnSession == nil && conversationID == stoppedTurn.conversationID)
    }

    /// Tear down steers that were queued before their turn registered: drop their
    /// in-flight/awaiting-echo tracking and clear a matching steer draft. With
    /// `requeue` true the prompt is re-queued as a normal follow-up (the turn
    /// finished durably before it could be steered); with false it is discarded
    /// (e.g. a stop superseded it).
    private func detachPendingSteers(_ prompts: [String], requeue: Bool) {
        for prompt in prompts {
            removeInFlightSteer(prompt)
            removeAwaitingEchoSteer(prompt)
            if requeue {
                queuedFollowUpSteers.append(prompt)
            }
            clearComposerIfMatching(prompt)
        }
    }

    private func hasPendingSteer(_ prompt: String) -> Bool {
        inFlightSteers.contains(prompt)
            || awaitingEchoSteers.contains(prompt)
            || queuedFollowUpSteers.contains(prompt)
            || pendingSteersByTurnID.values.contains { $0.contains(prompt) }
    }

    /// Ensure a steer prompt is present in the composer so the user can edit or
    /// resend it. The main composer doubles as the steer input, so "recovering a
    /// steer as a draft" just means making sure its text is in `draftText`;
    /// `appendPromptToDraft` is a no-op when the prompt is already there.
    private func recoverSteerAsDraft(_ prompt: String, inConversation targetConversationID: String? = nil) {
        appendPromptToDraft(prompt, inConversation: targetConversationID)
    }

    /// Clear the composer if it still holds exactly this (consumed) steer text.
    /// The match guard is what stops a fresh edit the user typed while a steer
    /// was in flight from being clobbered.
    private func clearComposerIfMatching(_ prompt: String, inConversation targetConversationID: String? = nil) {
        let targetID = targetConversationID ?? conversationID
        if targetID == conversationID {
            if draftText.trimmingCharacters(in: .whitespacesAndNewlines) == prompt {
                draftText = ""
            }
            return
        }
        guard let targetID, var saved = savedDrafts[targetID] else {
            return
        }
        if saved.text.trimmingCharacters(in: .whitespacesAndNewlines) == prompt {
            saved.text = ""
            savedDrafts[targetID] = saved.attachments.isEmpty ? nil : saved
        }
    }

    private func recoverPendingSteersAsDraft(for turnID: String) {
        let prompts = pendingSteersByTurnID.removeValue(forKey: turnID) ?? []
        guard !prompts.isEmpty else {
            return
        }
        for prompt in prompts {
            removeInFlightSteer(prompt)
            removeAwaitingEchoSteer(prompt)
            recoverSteerAsDraft(prompt)
        }
    }

    private func appendPromptToDraft(_ prompt: String, inConversation targetConversationID: String? = nil) {
        let targetID = targetConversationID ?? conversationID
        if targetID == conversationID {
            draftText = Self.appendingPrompt(prompt, to: draftText)
            return
        }
        guard let targetID else {
            return
        }
        var saved = savedDrafts[targetID] ?? ConversationDraft(text: "", attachments: [])
        saved.text = Self.appendingPrompt(prompt, to: saved.text)
        if !saved.text.isEmpty || !saved.attachments.isEmpty {
            savedDrafts[targetID] = saved
        }
    }

    private nonisolated static func appendingPrompt(_ prompt: String, to existing: String) -> String {
        let prompt = prompt.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !prompt.isEmpty else {
            return existing
        }
        let existingDraft = existing.trimmingCharacters(in: .whitespacesAndNewlines)
        if existingDraft.isEmpty {
            return prompt
        }
        if existingDraft == prompt {
            return existing
        }
        let existingLines = existingDraft
            .components(separatedBy: .newlines)
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
        let promptLines = prompt
            .components(separatedBy: .newlines)
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
        guard !containsLineSubsequence(promptLines, in: existingLines) else {
            return existing
        }
        return existing + (existing.hasSuffix("\n") ? prompt : "\n\(prompt)")
    }

    private nonisolated static func containsLineSubsequence(_ needle: [String], in haystack: [String]) -> Bool {
        guard !needle.isEmpty, needle.count <= haystack.count else {
            return false
        }
        for start in 0 ... (haystack.count - needle.count)
            where Array(haystack[start ..< (start + needle.count)]) == needle
        {
            return true
        }
        return false
    }

    @discardableResult
    private func removeInFlightSteer(_ prompt: String) -> Bool {
        if let index = inFlightSteers.firstIndex(of: prompt) {
            inFlightSteers.remove(at: index)
            return true
        }
        return false
    }

    private func removeAwaitingEchoSteer(_ prompt: String) {
        if let index = awaitingEchoSteers.firstIndex(of: prompt) {
            awaitingEchoSteers.remove(at: index)
        }
    }

    private func recordRemotePendingSteer(_ event: ChatStreamEvent) {
        guard let text = event.text?.trimmingCharacters(in: .whitespacesAndNewlines),
              !text.isEmpty
        else {
            return
        }
        if let inputID = event.inputID,
           remotePendingSteers.contains(where: { $0.inputID == inputID }) {
            return
        }
        if let seq = event.seq,
           remotePendingSteers.contains(where: { $0.turnID == event.turnID && $0.seq == seq }) {
            return
        }
        remotePendingSteers.append(
            RemotePendingSteer(
                content: text,
                inputID: event.inputID,
                turnID: event.turnID,
                seq: event.seq
            )
        )
    }

    private func removeRemotePendingSteer(inputID: String?, text: String) {
        if let inputID,
           let index = remotePendingSteers.firstIndex(where: { $0.inputID == inputID }) {
            remotePendingSteers.remove(at: index)
            return
        }
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if let index = remotePendingSteers.firstIndex(where: {
            $0.content.trimmingCharacters(in: .whitespacesAndNewlines) == trimmed
        }) {
            remotePendingSteers.remove(at: index)
        }
    }

    private func syncPendingSteers() {
        var next: [ChatPendingSteer] = []
        var localCounts: [String: Int] = [:]
        for (index, prompt) in awaitingEchoSteers.enumerated() {
            let trimmed = prompt.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !trimmed.isEmpty else { continue }
            localCounts[trimmed, default: 0] += 1
            next.append(
                ChatPendingSteer(
                    id: "awaiting_\(index)_\(trimmed.prefix(24))",
                    prompt: trimmed,
                    kind: .queued
                )
            )
        }
        for prompt in inFlightSteers {
            let trimmed = prompt.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty {
                localCounts[trimmed, default: 0] += 1
            }
        }
        for (index, steer) in remotePendingSteers.enumerated() {
            let trimmed = steer.content.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !trimmed.isEmpty else { continue }
            if let remaining = localCounts[trimmed], remaining > 0 {
                localCounts[trimmed] = remaining - 1
                continue
            }
            next.append(
                ChatPendingSteer(
                    id: steer.inputID ?? "remote_\(index)_\(trimmed.prefix(24))",
                    prompt: trimmed,
                    kind: .queued
                )
            )
        }
        for (index, prompt) in queuedFollowUpSteers.enumerated() {
            let trimmed = prompt.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !trimmed.isEmpty else { continue }
            next.append(
                ChatPendingSteer(
                    id: "followup_\(index)_\(trimmed.prefix(24))",
                    prompt: trimmed,
                    kind: .followUp
                )
            )
        }
        if pendingSteers != next {
            pendingSteers = next
        }
    }

    private func sendNextQueuedFollowUpSteerIfReady() async {
        guard !isStreaming, !isLoadingMessages, !queuedFollowUpSteers.isEmpty else {
            return
        }
        let sourceConversationID = conversationID
        let followUp = queuedFollowUpSteers.removeFirst()
        let conflictHops = followUpConflictHopsByPrompt.removeValue(forKey: followUp) ?? 0
        let remainingQueuedFollowUps = queuedFollowUpSteers
        queuedFollowUpSteers = []
        clearComposerIfMatching(followUp)
        let preservedDraftText = draftText
        let preservedDraftAttachments = draftAttachments
        draftText = followUp
        draftAttachments = []
        let submitted = await sendDraft(
            fallbackFromSteer: false,
            conflictSteerHopsUsed: conflictHops
        )
        guard sourceConversationID == nil || conversationID == sourceConversationID else {
            if let sourceConversationID {
                restoreSavedDraftAfterFollowUpSwitch(
                    preservedText: preservedDraftText,
                    preservedAttachments: preservedDraftAttachments,
                    followUp: followUp,
                    submitted: submitted,
                    inConversation: sourceConversationID
                )
            }
            return
        }
        if submitted, draftText.isEmpty, draftAttachments.isEmpty {
            draftText = preservedDraftText
            draftAttachments = preservedDraftAttachments
        } else if !submitted,
                  draftText.trimmingCharacters(in: .whitespacesAndNewlines) == followUp,
                  draftAttachments.isEmpty {
            draftText = preservedDraftText
            draftAttachments = preservedDraftAttachments
        } else {
            prependMissingDraftAttachments(preservedDraftAttachments)
        }
        if !submitted, conflictHops > 0 {
            followUpConflictHopsByPrompt[followUp] = conflictHops
        }
        let unsentFollowUps = submitted ? remainingQueuedFollowUps : [followUp] + remainingQueuedFollowUps
        queuedFollowUpSteers = unsentFollowUps + queuedFollowUpSteers
    }

    private func restoreSavedDraftAfterFollowUpSwitch(
        preservedText: String,
        preservedAttachments: [ChatAttachment],
        followUp: String,
        submitted: Bool,
        inConversation targetConversationID: String
    ) {
        var saved = savedDrafts[targetConversationID] ?? ConversationDraft(text: "", attachments: [])
        if submitted, saved.text.trimmingCharacters(in: .whitespacesAndNewlines) == followUp {
            saved.text = ""
        }
        restoreDraft(
            ChatDraft(text: preservedText, attachments: preservedAttachments),
            text: &saved.text,
            attachments: &saved.attachments
        )
        if !submitted {
            saved.text = Self.appendingPrompt(followUp, to: saved.text)
        }
        savedDrafts[targetConversationID] = (saved.text.isEmpty && saved.attachments.isEmpty) ? nil : saved
    }

    private func prependMissingDraftAttachments(_ attachments: [ChatAttachment]) {
        let currentAttachmentIDs = Set(draftAttachments.map(\.id))
        draftAttachments = attachments.filter { !currentAttachmentIDs.contains($0.id) }
            + draftAttachments
    }

    /// Tear down the in-flight send's transport task for a real background
    /// transition, deliberately WITHOUT the user-facing `cancelStream()`
    /// semantics: no "Response stopped." bubble text, no discard of
    /// `activeTurnSession` / `currentStreamToken` / the per-turn control
    /// dictionaries, and no queued stop-cancel POST. `runSendTurn`'s cancellation
    /// guards bail without side effects and `session.lastAppliedSeq` is durably
    /// mirrored, so the turn can be reattached on foreground resync (§4.3).
    ///
    /// `isStreaming = false` is required so `shouldSurfaceFollowDrop()` and
    /// `catchUpPersistedHistory` behave correctly once the follow stream resumes.
    func suspendActiveSend() {
        // Record the token BEFORE cancelling so `runSendTurn`'s cancellation
        // aftermath — which runs asynchronously after `cancel()` returns — sees the
        // suspend and takes the no-op exit paths instead of the user-cancel ones.
        if let currentStreamToken {
            suspendedStreamTokens.insert(currentStreamToken)
        }
        streamTask?.cancel()
        streamTask = nil
        isStreaming = false
        // A reattached turn re-suspending is no longer actively reattached-rendering:
        // clear the marker so a normal send started before foreground reconciliation
        // doesn't inherit a stale `reattachedRunningTurnID` (which would make
        // `isSendActivelyStreaming` false and let passive resync/follow handling drop
        // the new send's placeholder or duplicate its output). Foreground reconcile
        // re-establishes it if the turn is still running.
        reattachedRunningTurnID = nil
    }

    /// Whether this send's transport task was cancelled by `suspendActiveSend()`
    /// (a real-background teardown) rather than by the user. A suspended send must
    /// preserve its `ActiveTurnSession` for foreground reattach, so every
    /// cancellation/rollback exit path in `runSendTurn` checks this before running
    /// user-cancel semantics.
    private func isSuspendCancelled(_ streamToken: UUID) -> Bool {
        suspendedStreamTokens.contains(streamToken)
    }

    /// Drop a suspended token once its transport task has terminated, so a later
    /// send that happens to reuse the value (tokens are UUIDs, so this is
    /// defensive) is never mistaken for a suspended one.
    private func clearSuspendedToken(_ streamToken: UUID) {
        suspendedStreamTokens.remove(streamToken)
    }

    func cancelStream(sendQueuedStopCancel: Bool = true) {
        guard streamTask != nil || isStreaming else {
            return
        }
        streamTask?.cancel()
        streamTask = nil
        if sendQueuedStopCancel, let activeTurn = activeTurnIdentity,
           stopAfterRegistrationByTurnID[activeTurn.turnID] != nil {
            let turnID = activeTurn.turnID
            Task { [weak self] in
                await self?.cancelStopQueuedBeforeRegistration(for: turnID)
            }
        }
        isStreaming = false
        reattachedRunningTurnID = nil
        currentStreamToken = nil
        activeTurnSession = nil
        registeredTurnIDs.removeAll()
        pendingStopTurnIDs.removeAll()
        stopRequestedTurnIDs.removeAll()
        pendingSteersByTurnID.removeAll()
        nonSteerableTurnIDs.removeAll()
        followUpConflictHopsByPrompt.removeAll()
        clearRecoverableSteers()
        flushPendingTextNow()
        if let index = messages.lastIndex(where: { $0.role == .assistant && $0.status == .running }) {
            messages[index].isLoading = false
            messages[index].status = .complete
            if messages[index].text.isEmpty {
                messages[index].text = "Response stopped."
            }
        }
    }

    func addImageData(
        _ data: Data,
        filename: String = "\(UUID().uuidString).jpg",
        mimeType: String = "image/jpeg"
    ) async {
        do {
            let url = FileManager.default.temporaryDirectory.appendingPathComponent(filename)
            try data.write(to: url)
            await addAttachment(fileURL: url, mimeType: mimeType, displayName: filename)
        } catch {
            presentErrorAlert(
                error.localizedDescription,
                reason: .attachmentImportFailed,
                underlyingError: error
            )
            errorReporter.report(error, component: "Chat.importAttachment")
        }
    }

    func reportAttachmentImportError(_ message: String) {
        presentErrorAlert(message, reason: .attachmentImportFailed)
    }

    func addAttachment(fileURL: URL) async {
        await addAttachment(fileURL: fileURL, isTemporaryImport: false)
    }

    private func addAttachment(fileURL: URL, isTemporaryImport: Bool) async {
        let scoped = fileURL.startAccessingSecurityScopedResource()
        defer {
            if scoped {
                fileURL.stopAccessingSecurityScopedResource()
            }
        }
        let mimeType = apiClient.mimeType(for: fileURL)
        await addAttachment(
            fileURL: fileURL,
            mimeType: mimeType,
            displayName: fileURL.lastPathComponent,
            isTemporaryImport: isTemporaryImport
        )
    }

    func addSharedAttachments(_ batch: SharedAttachmentBatch) async {
        if !batch.importErrors.isEmpty {
            presentErrorAlert(
                (["Some shared files could not be imported."] + batch.importErrors).joined(separator: "\n"),
                reason: .attachmentImportFailed
            )
        }
        let targetConversationID = conversationID
        for (index, fileURL) in batch.fileURLs.enumerated() {
            guard conversationID == targetConversationID else {
                cleanupTemporaryImportFiles(Array(batch.fileURLs[index...]))
                return
            }
            await addAttachment(fileURL: fileURL, isTemporaryImport: true)
        }
        guard conversationID == targetConversationID else {
            return
        }
        composerFocusRequestID = UUID()
    }

    func removeDraftAttachment(_ attachment: ChatAttachment) async {
        guard attachment.uploadState != .uploading else {
            // Inline on the attachment chip, never a modal (§4.5).
            setDraftAttachmentError(attachment, "Wait for upload to finish before removing.")
            return
        }
        if let attachmentID = attachment.attachmentID {
            do {
                try await apiClient.deleteAttachment(attachmentID: attachmentID)
            } catch {
                let message = "Could not remove. \(error.localizedDescription)"
                setDraftAttachmentError(attachment, message)
                recordInlineActionFailure(message, operation: .attachmentOp)
                errorReporter.report(error, component: "Chat.removeAttachment")
                return
            }
        }
        cleanupTemporaryImport(for: attachment)
        withDraftAttachments(containing: attachment.id) { attachments in
            attachments.removeAll { $0.id == attachment.id }
        }
    }

    /// Set a draft attachment chip's inline error (the chip is the point-of-action
    /// anchor for a failed remove / not-yet-uploaded state), leaving the chip in
    /// place so the user can see and act on the failure without a modal.
    private func setDraftAttachmentError(_ attachment: ChatAttachment, _ message: String) {
        withDraftAttachments(containing: attachment.id) { attachments in
            guard let index = attachments.firstIndex(where: { $0.id == attachment.id }) else {
                return
            }
            attachments[index].errorMessage = message
        }
    }

    /// Change whichever draft holds the attachment: the composer's, or one set
    /// aside because the user switched conversations while an upload or removal
    /// of it was in flight.
    private func withDraftAttachments(
        containing attachmentID: String,
        _ change: (inout [ChatAttachment]) -> Void
    ) {
        if draftAttachments.contains(where: { $0.id == attachmentID }) {
            change(&draftAttachments)
            return
        }
        for (conversation, var draft) in savedDrafts
        where draft.attachments.contains(where: { $0.id == attachmentID }) {
            change(&draft.attachments)
            savedDrafts[conversation] = draft
            return
        }
    }

    func confirm(_ confirmation: ChatPendingConfirmation, approved: Bool) async {
        do {
            try await apiClient.confirmTool(
                requestID: confirmation.requestID,
                conversationID: conversationID,
                approved: approved
            )
            updateToolConfirmation(toolCallID: confirmation.toolCallID, approved: approved)
            pendingConfirmations.removeAll { $0.requestID == confirmation.requestID }
        } catch {
            // The confirmation card's own `errorMessage` is THE inline surface for
            // a failed confirm (§4.5); it never modals. Tag the inline breadcrumb so
            // its rate is measurable alongside the modal and send-failure rates.
            if let index = pendingConfirmations.firstIndex(where: { $0.requestID == confirmation.requestID }) {
                pendingConfirmations[index].errorMessage = error.localizedDescription
            }
            recordInlineActionFailure(error.localizedDescription, operation: .confirmTool)
            errorReporter.report(error, component: "Chat.confirmTool")
        }
    }

    func authenticatedAttachmentFileURL(for attachment: ChatAttachment) async throws -> URL {
        try await AttachmentFileCache.loadOrDownload(
            attachment: attachment,
            scope: attachmentCacheScope,
            download: { [apiClient] path in
                try await apiClient.downloadAttachment(path: path)
            }
        )
    }

    func downloadAttachment(_ attachment: ChatAttachment) async throws -> URL {
        try await authenticatedAttachmentFileURL(for: attachment)
    }

    func downloadAttachmentForSharing(_ attachment: ChatAttachment) async -> URL? {
        do {
            return try await downloadAttachment(attachment)
        } catch {
            presentErrorAlert(
                "Could not download attachment. \(error.localizedDescription)",
                reason: .attachmentDownloadFailed,
                underlyingError: error
            )
            errorReporter.report(error, component: "Chat.downloadAttachment")
            return nil
        }
    }

    /// Identifies the authenticated session an attachment's bytes came from, so
    /// cached images can never be served across servers *or* across a change of
    /// credentials on one server — a terminal 401 followed by signing in as
    /// someone else never unmounts the shell, and would otherwise leave the
    /// previous account's images reachable without a re-authorized download.
    /// Empty when no server is configured, which suppresses caching entirely.
    var attachmentCacheScope: String {
        guard let server = authManager.validatedServerURL()?.absoluteString else {
            return ""
        }
        return "\(server)#\(authManager.authEpoch)"
    }

    func authenticatedImageData(for attachment: ChatAttachment) async throws -> Data {
        guard let contentURL = attachment.contentURL else {
            throw ChatAPIError.validation("Attachment does not have an image URL.")
        }
        return try await apiClient.downloadAttachment(path: contentURL).0
    }

    private func addAttachment(
        fileURL: URL,
        mimeType: String,
        displayName: String,
        isTemporaryImport: Bool = false
    ) async {
        let attachment = ChatAttachment(
            id: UUID().uuidString,
            attachmentID: nil,
            type: ChatAttachmentType.from(mimeType: mimeType),
            name: displayName,
            contentURL: nil,
            mimeType: mimeType,
            size: (try? fileURL.resourceValues(forKeys: [.fileSizeKey]).fileSize),
            localFileURL: fileURL,
            uploadState: .uploading,
            errorMessage: nil
        )
        draftAttachments.append(attachment)
        if isTemporaryImport {
            importedDraftFileURLByAttachmentID[attachment.id] = fileURL
        }
        await uploadDraftAttachment(attachment, fileURL: fileURL, mimeType: mimeType)
    }

    /// Re-upload a failed draft attachment from the local file it was picked,
    /// captured or shared from, leaving the rest of the draft untouched.
    func retryDraftAttachment(_ attachment: ChatAttachment) async {
        guard let index = draftAttachments.firstIndex(where: { $0.id == attachment.id }),
              draftAttachments[index].uploadState == .failed else {
            return
        }
        var current = draftAttachments[index]
        guard let fileURL = current.localFileURL, let mimeType = current.mimeType else {
            setDraftAttachmentError(current, "The original file is no longer available. Remove it and attach it again.")
            return
        }
        current.uploadState = .uploading
        current.errorMessage = nil
        draftAttachments[index] = current
        // Files from the document picker are security-scoped; access has to be
        // reacquired for the re-read.
        let scoped = fileURL.startAccessingSecurityScopedResource()
        defer {
            if scoped {
                fileURL.stopAccessingSecurityScopedResource()
            }
        }
        await uploadDraftAttachment(current, fileURL: fileURL, mimeType: mimeType)
    }

    private func uploadDraftAttachment(_ pending: ChatAttachment, fileURL: URL, mimeType: String) async {
        var attachment = pending
        do {
            let upload = try await apiClient.uploadAttachment(fileURL: fileURL, mimeType: mimeType)
            attachment.attachmentID = upload.attachmentID
            attachment.contentURL = upload.url
            attachment.name = upload.filename
            attachment.mimeType = upload.contentType
            attachment.size = upload.size
            attachment.uploadState = .uploaded
        } catch {
            attachment.uploadState = .failed
            attachment.errorMessage = error.localizedDescription
        }
        withDraftAttachments(containing: attachment.id) { attachments in
            if let index = attachments.firstIndex(where: { $0.id == attachment.id }) {
                attachments[index] = attachment
            }
        }
    }

    /// Set the composer's contents aside under the conversation being left and
    /// put back whatever was set aside for the one being entered. A generated
    /// conversation that was never sent has no row to return to, so its draft
    /// is discarded rather than kept where nothing can reach it.
    private func swapDraft(leaving outgoingID: String?, entering incomingID: String?) {
        if let outgoingID, !opensGeneratedLaunchDraft {
            if draftText.isEmpty, draftAttachments.isEmpty {
                savedDrafts[outgoingID] = nil
            } else {
                savedDrafts[outgoingID] = ConversationDraft(text: draftText, attachments: draftAttachments)
            }
        } else {
            cleanupTemporaryImports(for: draftAttachments)
        }
        let incoming = incomingID.flatMap { savedDrafts.removeValue(forKey: $0) }
        draftText = incoming?.text ?? ""
        draftAttachments = incoming?.attachments ?? []
    }

    private func cleanupTemporaryImports(for attachments: [ChatAttachment]) {
        for attachment in attachments {
            cleanupTemporaryImport(for: attachment)
        }
    }

    private func cleanupTemporaryImport(for attachment: ChatAttachment) {
        guard let fileURL = importedDraftFileURLByAttachmentID.removeValue(forKey: attachment.id) else {
            return
        }
        cleanupTemporaryImportFile(fileURL)
    }

    private func cleanupTemporaryImportFiles(_ fileURLs: [URL]) {
        for fileURL in fileURLs {
            cleanupTemporaryImportFile(fileURL)
        }
    }

    private func cleanupTemporaryImportFile(_ fileURL: URL) {
        let importDirectory = fileURL.deletingLastPathComponent()
        try? FileManager.default.removeItem(at: fileURL)
        if importDirectory.deletingLastPathComponent().lastPathComponent == "SharedAttachmentImports" {
            try? FileManager.default.removeItem(at: importDirectory)
        }
    }

    private var isEligibleToPoll: Bool {
        isScreenVisible && !isCoveredByPushedConversation && syncCoordinator.lifecycle == .foreground
    }

    private func startPendingConfirmationsPollingIfEligible() {
        guard shouldPollPendingConfirmations, isEligibleToPoll else {
            return
        }
        guard pendingConfirmationsTask == nil else {
            return
        }
        pendingConfirmationsTask = Task { [weak self] in
            while !Task.isCancelled {
                await self?.loadPendingConfirmations()
                do {
                    try await Task.sleep(for: .seconds(15))
                } catch {
                    return
                }
            }
        }
    }

    private func startPendingDelegationsPollingIfEligible() {
        guard !pendingDelegations.isEmpty, isEligibleToPoll else {
            return
        }
        guard pendingDelegationsPollTask == nil else {
            return
        }
        pendingDelegationsPollTask = Task { [weak self] in
            while !Task.isCancelled {
                do {
                    try await Task.sleep(for: .seconds(15))
                } catch {
                    return
                }
                guard !Task.isCancelled else {
                    return
                }
                await self?.loadPendingDelegations()
            }
        }
    }

    private func pausePolling() {
        pendingConfirmationsTask?.cancel()
        pendingConfirmationsTask = nil
        pendingDelegationsPollTask?.cancel()
        pendingDelegationsPollTask = nil
    }

    private func resumePollingIfEligible() {
        startPendingConfirmationsPollingIfEligible()
        startPendingDelegationsPollingIfEligible()
    }

    private func loadPendingConfirmations() async {
        do {
            pendingConfirmations = try await apiClient.listPendingConfirmations()
            errorMessage = nil
            recordAdvisorySuccess(operation: .pendingApprovalsPoll)
        } catch {
            guard !Self.isCancellation(error) else {
                return
            }
            // The ~15s approvals poll is a background advisory read (prod cluster G):
            // its failure must NEVER modal (§4.5). A persistent run degrades
            // coordinator health instead; recovery clears it on the next good poll.
            handleAdvisoryReadFailure(
                operation: .pendingApprovalsPoll,
                error: error
            )
            errorReporter.report(error, component: "Chat.pendingApprovals")
        }
    }

    /// Refetch the open conversation's pending delegations. Handoff and delivery
    /// both reach the follow stream, which calls this; status changes and child
    /// progress in between do not, so ``setPendingDelegations`` polls while
    /// anything is pending.
    private func loadPendingDelegations() async {
        guard let conversationID = currentConversationID() else {
            setPendingDelegations([])
            return
        }
        do {
            let delegations = try await apiClient.listPendingDelegations(conversationID: conversationID)
            guard currentConversationID() == conversationID else {
                return
            }
            setPendingDelegations(delegations)
            recordAdvisorySuccess(operation: .pendingDelegationsPoll)
        } catch {
            guard !Self.isCancellation(error) else {
                return
            }
            // A progress hint; the result itself still arrives as a message, so
            // keep the last known list and never modal.
            handleAdvisoryReadFailure(operation: .pendingDelegationsPoll, error: error)
            errorReporter.report(error, component: "Chat.pendingDelegations")
        }
    }

    func subconversationPeekContext() -> (conversationID: String, authManager: AuthManager, apiClient: ChatAPIClient)? {
        guard let conversationID = currentConversationID() else {
            return nil
        }
        return (conversationID, authManager, apiClient)
    }

    private func setPendingDelegations(_ delegations: [ChatPendingDelegation]) {
        pendingDelegations = delegations
        if delegations.isEmpty {
            pendingDelegationsPollTask?.cancel()
            pendingDelegationsPollTask = nil
        } else {
            startPendingDelegationsPollingIfEligible()
        }
    }

    func reconnectLiveUpdates(
        trigger: SyncCoordinator.RestartReason = .manualReconnect
    ) async {
        // Drive the coalesced foreground resync (auth gate → authoritative
        // snapshots → restart streams). Snapshots reconcile the list (full
        // replacement) and the selected conversation's history + running turns —
        // closing any gap missed while backgrounded — before the streams are
        // handed back to the coordinator's reconnect loops. The follow connect is
        // not optimistically flipped to connected: the coordinator's reducer only
        // reports `followConnected` once the connect actually succeeds, so a
        // failing connect leaves the honest disconnected state.
        syncCoordinator.prepareResync(reason: trigger)
        await resyncOrchestrator.request(trigger: trigger).value
    }

    /// The toolbar's manual "reconnect" affordance. Unlike the foreground,
    /// reachability-recovery, and re-auth triggers — which bump BOTH channel
    /// generations in the reducer before requesting the resync — a direct manual
    /// reconnect has no lifecycle transition to bump for it. Without a bump the
    /// resync's replacement streams reuse the cancelled consumers' generation, so a
    /// late event from an old consumer would pass the fence. Bump both generations
    /// first so the fence rejects those stragglers, matching the other triggers.
    func requestManualReconnect() async {
        syncCoordinator.bumpFollowGeneration(reason: .manualReconnect)
        if syncCoordinator.requiresActivityStream {
            syncCoordinator.bumpActivityGeneration(reason: .manualReconnect)
        }
        await reconnectLiveUpdates(trigger: .manualReconnect)
    }

    /// Drive the app's existing sign-in flow from the toolbar's `.authRequired`
    /// affordance. The stored credentials were rejected; re-running `login()`
    /// presents the authentication session so the user can re-authenticate without
    /// a full logout. On success `AuthManager` clears `authRequired`, which the
    /// coordinator observes and returns the indicator to a connected state.
    func requestReauthentication() {
        authManager.login()
    }

    /// The hub buffer rotated past this client's resume cursor (a 410). Clear it so
    /// the follow loop tails from the head until a fresh frame advances it again,
    /// instead of re-requesting the gone seq every reconnect.
    private func markFollowBufferRotated() {
        highestAppliedSeq = nil
    }

    /// Feed a raw scene-phase transition to the coordinator's latched lifecycle.
    ///
    /// A normal iOS resume delivers two `onChange` firings —
    /// `.background → .inactive` then `.inactive → .active` — so the former
    /// single-transition predicate (`.background → .active`) never matched and the
    /// resync never ran on the common resume path. The coordinator latches
    /// `cameFromBackground` when it observes a background, then runs the resync on
    /// the next active, so every real resume is caught while transient
    /// `.inactive → .active` blips (never having backgrounded) are ignored.
    // MARK: - Read marker

    /// Whether this conversation's view is on screen, rather than covered by a
    /// view pushed over it, on another tab, or gone.
    func setOnScreen(_ onScreen: Bool) {
        isOnScreen = onScreen
        readPositionMayHaveChanged()
    }

    /// Whether this conversation is in front of the user: on screen, not
    /// covered by a sheet or a pushed conversation, with the app active.
    var isInFrontOfUser: Bool {
        isOnScreen && !isCoveredBySheet && !isCoveredByPushedConversation && isSceneActive
    }

    /// Whether a sheet over this conversation's view (the chat switcher)
    /// hides it. A sheet does not take the view off screen as a push does.
    func setCoveredBySheet(_ covered: Bool) {
        isCoveredBySheet = covered
        readPositionMayHaveChanged()
    }

    /// Whether the reader is at the bottom of the transcript.
    func setScrolledToLatest(_ atLatest: Bool) {
        isScrolledToLatest = atLatest
        readPositionMayHaveChanged()
    }

    private var readMarkerInputs: ReadMarkerGate.Inputs {
        ReadMarkerGate.Inputs(
            kind: conversationKind,
            isOnScreen: isOnScreen && !isCoveredBySheet && !isCoveredByPushedConversation,
            isSceneActive: isSceneActive,
            isAtLatest: isScrolledToLatest,
            latestPersistedMessageID: nil,
            markedThrough: [markedReadThrough, failedReadThrough].compactMap { $0 }.max()
        )
    }

    /// Schedules a check of the read position once it has settled for
    /// `markReadDelay`, so a burst of arrivals is one request, and drops a
    /// pending check as soon as the reader is no longer reading.
    private func readPositionMayHaveChanged() {
        guard ReadMarkerGate.isReading(readMarkerInputs) else {
            markReadTask?.cancel()
            markReadTask = nil
            return
        }
        guard markReadTask == nil else {
            return
        }
        let delay = markReadDelay
        markReadTask = Task { [weak self] in
            try? await Task.sleep(for: delay)
            guard !Task.isCancelled, let self else {
                return
            }
            let requested = await self.markReadIfReading()
            guard !Task.isCancelled else {
                return
            }
            self.markReadTask = nil
            // What arrived while the request was out is checked again, whether
            // or not it succeeded. A position already sent is not sent again,
            // so this ends once nothing newer has arrived.
            if requested {
                self.readPositionMayHaveChanged()
            }
        }
    }

    /// Whether a read-position check is scheduled or running.
    var hasPendingReadCheck: Bool {
        markReadTask != nil
    }

    /// Waits until no read-position check is scheduled or running.
    func settleReadMarker() async {
        while let task = markReadTask {
            await task.value
            if markReadTask == task {
                return
            }
        }
    }

    /// Records the read through the newest persisted message, if the reader
    /// can see it and it is past the marker. Returns whether a request was made.
    private func markReadIfReading() async -> Bool {
        guard let conversationID else {
            return false
        }
        var inputs = readMarkerInputs
        // The bottom of the rendered window is the newest message only when no
        // newer page is held back.
        inputs.isAtLatest = inputs.isAtLatest && !hasNewerMessages
        inputs.latestPersistedMessageID = messages.lazy
            .compactMap { ReadMarkerGate.persistedID(of: $0.id) }
            .max()
        guard let through = ReadMarkerGate.messageToMark(inputs) else {
            return false
        }
        do {
            let result = try await apiClient.markConversationRead(
                conversationID: conversationID,
                throughMessageID: through
            )
            guard self.conversationID == conversationID else {
                return false
            }
            markedReadThrough = max(markedReadThrough ?? through, through)
            onMarkedRead?(conversationID, result.unreadCount)
            return true
        } catch {
            guard !(error is CancellationError || (error as? URLError)?.code == .cancelled) else {
                return false
            }
            // Not retried for the same position, so a failing endpoint is not
            // called once a second while a reply streams; the next message
            // tries again.
            failedReadThrough = through
            errorReporter.report(error, component: "Chat.markRead")
            return true
        }
    }

    private func resetReadMarker() {
        markReadTask?.cancel()
        markReadTask = nil
        markedReadThrough = nil
        failedReadThrough = nil
    }

    func scenePhaseChanged(old: ScenePhase, new: ScenePhase) {
        errorReporter.report(
            message: "iOS chat scene phase changed",
            component: "Chat.scenePhase",
            errorType: .component,
            extraData: [
                "did_background": new == .background ? "true" : "false",
                "is_active": new == .active ? "true" : "false",
                "phase": String(describing: new),
            ],
            bypassDedupe: true
        )
        isSceneActive = new == .active
        readPositionMayHaveChanged()
        guard isScreenVisible else {
            return
        }
        let effects = syncCoordinator.scenePhaseChanged(
            didBackground: new == .background,
            isActive: new == .active
        )
        for effect in effects {
            execute(effect)
        }
        if new == .active {
            resumePollingIfEligible()
            // Skip the initial mount fire (`old == new`) so it does not race a
            // redundant `/api/v1/profiles` request against `bootstrap()`.
            if old != new {
                Task { [weak self] in await self?.ensureProfilesLoaded() }
            }
        }
    }

    /// Pause Home's per-conversation follow stream, message snapshots, and
    /// confirmation/delegation polls while a pushed conversation sits on top of
    /// it, keeping Home's account-level activity stream alive so the pushed view
    /// still gets thread title/state/action updates via `HomeThreadsStore`.
    func setCoveredByPushedConversation(_ covered: Bool) {
        guard covered != isCoveredByPushedConversation else {
            return
        }
        isCoveredByPushedConversation = covered
        readPositionMayHaveChanged()
        if covered {
            syncCoordinator.cancelFollowStream(reason: .coveredByPushed)
            pausePolling()
            syncCoordinator.noteConversationRelevanceChanged()
        } else {
            syncCoordinator.noteConversationRelevanceChanged()
            if isScreenVisible && syncCoordinator.lifecycle == .foreground {
                if !isLoadingMessages, currentConversationID() != nil {
                    startLiveEvents(reason: .coveredByPushed)
                }
                resumePollingIfEligible()
            }
        }
    }

    /// Whether this model's screen is on the navigation stack.
    ///
    /// A pushed screen that closes must give up its connections, exactly as the
    /// app does going to the background: a send's transport holds this model
    /// strongly for as long as it runs, and a model with no screen gets no
    /// scene-phase changes to tell it otherwise, so it would keep two streams open
    /// with nothing showing them. The turn is durable, so nothing is lost, and a
    /// screen that comes back resyncs the way the app does on foreground.
    func setScreenVisible(_ visible: Bool) {
        guard visible != isScreenVisible else {
            return
        }
        isScreenVisible = visible
        syncBreadcrumb("Chat.modelLifecycle", [
            "event": visible ? "screen_shown" : "screen_hidden",
            "conversation_id": conversationID ?? "none",
        ])
        if !visible {
            resyncOrchestrator.cancelInFlight()
            pausePolling()
        }
        for effect in syncCoordinator.scenePhaseChanged(didBackground: !visible, isActive: visible) {
            execute(effect)
        }
        if visible {
            resumePollingIfEligible()
        }
    }

    /// A push notification arrived. While foregrounded it is a low-latency hint to
    /// refresh the referenced conversation + recent list (§4.6); backgrounded it is
    /// a no-op (silent-push/background refresh is out of scope, §4.8). Plumbed from
    /// `AppDelegate.userNotificationCenter(_:willPresent:)` via `NotificationManager`
    /// and observed in `ContentView`.
    func pushHintReceived(conversationID: String?) {
        for effect in syncCoordinator.apply(.pushHintReceived(conversationID: conversationID)) {
            execute(effect)
        }
    }

    private func execute(_ effect: SyncCoordinator.SyncEffect) {
        switch effect {
        case .suspendSend:
            suspendActiveSend()
        case .cancelStreams:
            // `apply(.backgrounded)` already bumped channel generations once;
            // pass `bumpGenerations: false` to avoid a redundant double bump
            // while still emitting the `background` restart breadcrumb.
            syncCoordinator.cancelStreams(reason: .background, bumpGenerations: false)
            resyncOrchestrator.cancelInFlight()
            pausePolling()
            onBackground?()
        case .runResync:
            // Capture the model weakly: a discarded screen's queued effect must not
            // retain it and keep a resync (and its SSE sockets) alive past teardown.
            // If the model is gone the effect simply no-ops. Pairs with `deinit`'s
            // `cancelInFlight()`.
            Task { [weak self] in await self?.reconnectLiveUpdates(trigger: .foreground) }
        case let .targetedRefresh(conversationID):
            Task { [weak self] in await self?.targetedRefresh(conversationID: conversationID) }
        case .startFollowStream, .startActivityStream:
            break
        }
    }

    /// Refresh a specific conversation named by a push hint plus the recent list
    /// (§4.6). When the referenced conversation is the one currently selected, merge
    /// its new messages and reattach to any running turn the server reports;
    /// otherwise only the recent list is refreshed so the row's preview/order
    /// converges. Advisory: failures feed the coordinator/breadcrumb path (via the
    /// merge/list refresh helpers), never a modal.
    private func targetedRefresh(conversationID: String?) async {
        // A push hint is advisory: its refresh feeds breadcrumbs and health, never
        // a modal (§4.6). The user did not initiate this refresh.
        //
        // Skip the merge while a send is actively streaming: mergeNewMessages drops
        // every `local_` row, which would delete the in-flight assistant placeholder
        // the send transport is rendering into (same guard as applyMessagesSnapshot
        // and the other passive-refresh paths). The list refresh below is safe.
        if let conversationID, conversationID == self.conversationID, !isSendActivelyStreaming,
           !isCoveredByPushedConversation
        {
            await mergeNewMessages(conversationID: conversationID, userInitiated: false)
        }
        await refreshRecentConversations()
    }

    /// Whether the chat thread's message list should be realized into the view
    /// hierarchy for the current scene phase.
    ///
    /// An offscreen background *launch* (push / state restoration / snapshot)
    /// must keep the message stack out of the tree entirely: laying out a restored
    /// thread while inactive overruns the ~10 s `scene-update` watchdog
    /// (`docs/design/ios-chat-layout-watchdog-crash.md`).
    ///
    /// But once the thread has been realized while active, it must stay mounted
    /// across later background transitions. Tearing it down on every
    /// `.active → .background` swap runs a `LazyLayoutViewCache.updateItemPhases`
    /// teardown transaction at the exact moment iOS is trying to suspend the app,
    /// which overruns the tighter 5 s `process-exit` (suspend) watchdog and is
    /// killed with `0x8BADF00D` (the suspend-variant recurrence in build 21).
    /// Keeping it mounted means no fresh transaction is kicked at suspend time.
    ///
    /// Kept SwiftUI-agnostic (booleans) so the gating is unit-testable without
    /// importing the scene-phase type into the view model.
    func shouldRenderThread(isActive: Bool, hasMountedBefore: Bool) -> Bool {
        isActive || hasMountedBefore
    }

    /// The seq the follow loop should resume from on a (re)connect: just after the
    /// highest seq this client has applied, so a mid-turn reconnect replays the
    /// frames produced during the drop into the live bubble instead of tailing
    /// from the head and skipping them until `turn_ended`. Falls back to -1 (tail)
    /// before anything has been applied.
    private func followResumeFromSeq() -> Int {
        highestAppliedSeq.map { $0 + 1 } ?? -1
    }

    /// Start (or restart) the per-conversation follow stream through the
    /// coordinator, which owns the task and its reconnect loop. All per-event
    /// application stays in this view model behind ``SyncStreamDelegate``.
    private func startLiveEvents(reason: SyncCoordinator.RestartReason) {
        guard let conversationID else {
            syncCoordinator.cancelFollowStream(reason: reason)
            return
        }
        syncCoordinator.startFollowStream(conversationID: conversationID, reason: reason)
    }

    private func handleLiveReconnect(conversationID: String) async {
        // Reload on (re)connect: the stream tails from the live head, so a
        // reconnect after a drop resumes at the new head and misses events
        // published while offline. Message content always comes from persisted
        // history, so a reload closes that gap. Connection health is now published
        // by the coordinator's `followConnected` event, not a local boolean.
        await catchUpPersistedHistory(conversationID: conversationID)
    }

    /// Reconcile persisted history over plain HTTP, independent of the SSE follow
    /// stream's health. Called both on a successful (re)connect and on every
    /// involuntary disconnect, so a turn that finishes while the follow stream is
    /// unusable (a front door that buffers/severs long-lived SSE) still surfaces
    /// within one backoff interval instead of stranding until a manual refresh.
    /// Skipped while a send is actively streaming: the send path owns the ack
    /// cursor and the history merge then (see ``runSendTurn``).
    private func catchUpPersistedHistory(conversationID: String) async {
        await loadPendingDelegations()
        guard !isSendActivelyStreaming else {
            return
        }
        await mergeNewMessages(conversationID: conversationID, userInitiated: false)
        await refreshRecentConversations()
    }

    /// Handle one follow-stream event. Returns false when the loop should stop.
    private func handleLiveEvent(
        _ event: ChatStreamEvent,
        conversationID: String,
        client: ChatAPIClient
    ) async -> Bool {
        switch event.type {
        case .turnEnded, .message:
            // Finalize the live-rendered bubble FIRST (flush, mark complete,
            // unmap, record ended) so it stops spinning even when the merge below
            // is skipped (a turn that ends while our own send is streaming) or
            // returns an empty delta, and so the merge then sees an unmapped
            // `local_` bubble it can drop and replace with the persisted reply.
            if event.type == .turnEnded, let turnID = event.turnID {
                knownRunningTurnIDs.remove(turnID)
                if knownRunningTurnIDs.isEmpty {
                    remotePendingSteers.removeAll()
                }
                finalizeLiveFollowBubble(turnID: turnID, status: event.status)
                // A turn reattached on foreground has no send transport, so its end
                // is observed HERE on the follow stream rather than by
                // `finishStreaming`. Retire the restored steer/stop mode and its
                // session so the composer returns to a normal send.
                reconcileReattachedTurnEnded(turnID)
            }
            // Only surface and acknowledge while this device is NOT actively
            // streaming its own turn: during a send the send path owns the ack
            // cursor, and advancing it / acking here for a turn we don't surface
            // would let the hub treat that turn as delivered (ended_seq <=
            // ack_seq) and suppress its disconnect push.
            if !isSendActivelyStreaming {
                let merged = await mergeNewMessages(conversationID: conversationID, userInitiated: false)
                // Only advance `highestAppliedSeq` and acknowledge once the
                // history merge actually succeeded for this conversation, so a
                // transient fetch failure does not suppress server recovery or
                // advance past unmerged messages.
                if merged, self.conversationID == conversationID, let seq = event.seq {
                    recordAppliedSeq(seq)
                    if event.type == .turnEnded {
                        Task { try? await client.acknowledge(conversationID: conversationID, ackSeq: seq) }
                    }
                }
                await refreshRecentConversations()
            }
            // Outside the guard above: this device's own turn may have handed work
            // off, and a delivered result clears it.
            await loadPendingDelegations()
        case .browserFrame:
            if let frame = event.browserFrame {
                browserLiveView.apply(frame: frame)
            }
        case .userQuestionRequest, .userQuestionAnswered:
            if let question = event.userQuestion {
                upsertUserQuestion(question)
            }
        case .suggestedResponses:
            if let suggestions = event.suggestedResponses,
               !suggestions.isEmpty,
               let turnID = event.turnID,
               let idx = messages.lastIndex(where: { $0.turnID == turnID && $0.role == .assistant })
            {
                messages[idx].suggestedResponses = suggestions
            }
        case .steerQueued:
            // Only process on the follow stream when the send stream does not
            // own the active turn (mirroring `.userInput` below), so a steer
            // without an `input_id` is never recorded twice across both streams.
            if !isSendActivelyStreaming, let turnID = event.turnID, !endedTurnIDs.contains(turnID) {
                if let seq = event.seq {
                    recordAppliedSeq(seq)
                }
                recordRemotePendingSteer(event)
            }
        case .userInput:
            // Skip a late follow-stream echo for a turn that has already ended
            // (its persisted steering row is reconciled via history), mirroring
            // the token path's `endedTurnIDs` guard, so a lagging copy can't
            // append a duplicate local user bubble.
            if !isSendActivelyStreaming, let turnID = event.turnID, !endedTurnIDs.contains(turnID) {
                if let seq = event.seq {
                    recordAppliedSeq(seq)
                }
                // A steer means the turn continues past any reply saved so far.
                savedReplyTurnIDs.remove(turnID)
                appendUserInput(event)
            }
        case .text, .toolCall, .toolResult, .attachment:
            if let turnID = event.turnID, hasFinishedWithSavedReply(turnID) {
                break
            }
            if let turnID = event.turnID, !endedTurnIDs.contains(turnID), !knownRunningTurnIDs.contains(turnID) {
                knownRunningTurnIDs.insert(turnID)
            }
            // Render only visible reply content from the always-on follow stream.
            // `.error` and tool-confirmation frames are deliberately NOT applied
            // here: they drive global UI (a modal "Chat Error" alert, a tool
            // approval sheet) that must only fire for a turn THIS device is
            // actively driving — never for one observed passively on the follow
            // stream (started on another device or by a schedule). A failed
            // follow turn still surfaces via its `turn_ended` + history reload.
            applyLiveFollowToken(event)
        case .turnStarted:
            if let turnID = event.turnID, !endedTurnIDs.contains(turnID) {
                knownRunningTurnIDs.insert(turnID)
            }
        case .connected, .heartbeat, .streamDropped, .error,
             .toolConfirmationRequest, .toolConfirmationResult:
            // `.connected` is dead against this backend (the server never emits
            // it); connect health is inferred from the connect call succeeding and
            // published by the coordinator's `followConnected` event.
            break
        }
        return true
    }

    /// Render a token frame from the always-on follow stream into a per-turn
    /// assistant bubble, so a turn started elsewhere — another device, or one
    /// whose local send task already gave up to a history reload — streams live.
    ///
    /// Skipped while a local send is in flight (`isStreaming`): the send path owns
    /// rendering its own turn, and the follow stream carries the same tokens, so
    /// applying them here too would double-render. Also skipped once a turn has
    /// ended, so a late out-of-step token can't resurrect a finished turn.
    private func applyLiveFollowToken(_ event: ChatStreamEvent) {
        guard !isSendActivelyStreaming, let turnID = event.turnID, !endedTurnIDs.contains(turnID) else {
            return
        }
        // `makeLiveFollowBubble` is idempotent and recreates the bubble if a
        // history merge dropped it out from under a still-running turn: the cached
        // mapping alone would leave `apply` no-oping on a now-missing id and
        // silently discard every token after the drop.
        let bubbleID = makeLiveFollowBubble(for: turnID)
        if let seq = event.seq {
            recordAppliedSeq(seq)
        }
        apply(streamEvent: event, assistantMessageID: bubbleID)
    }

    /// Create (once) and map a local assistant placeholder bubble for a turn
    /// observed live on the follow stream. The `local_` prefix means the bubble is
    /// dropped and replaced by the persisted reply on the next history merge.
    private func makeLiveFollowBubble(for turnID: String) -> String {
        let bubbleID = "local_follow_\(turnID)"
        if !messages.contains(where: { $0.id == bubbleID }) {
            appendMessagePreservingPagedBackWindow(
                ChatMessage(
                    id: bubbleID,
                    role: .assistant,
                    text: "",
                    createdAt: Date(),
                    toolCalls: [],
                    attachments: [],
                    isLoading: true,
                    status: .running,
                    // No profile: a turn observed passively on the follow stream may
                    // have run under a different profile than this device currently
                    // has selected, so don't stamp `selectedProfileID` and mislabel
                    // it. The persisted reply carries the real profile on merge.
                    processingProfileID: nil,
                    errorTraceback: nil,
                    turnID: turnID
                )
            )
        }
        liveFollowBubbleByTurnID[turnID] = bubbleID
        return bubbleID
    }

    /// Finalize a live-rendered turn: flush its buffered text and mark its bubble
    /// complete (so it stops spinning), and record the turn ended. The bubble is
    /// left HELD (still mapped): it is reconciled — dropped and replaced by the
    /// canonical persisted row — only once that row arrives, matched by turn id
    /// (see ``reconcileLiveFollowBubbles``). Holding it means a turn whose
    /// persisted reply lags (an empty or unrelated delta at `turn_ended`) keeps
    /// showing its completed streamed text rather than vanishing or stranding as a
    /// stuck spinner.
    private func finalizeLiveFollowBubble(turnID: String, status: String?) {
        markTurnEnded(turnID, status: status)
        guard let bubbleID = liveFollowBubbleByTurnID[turnID],
              let index = messages.firstIndex(where: { $0.id == bubbleID })
        else {
            return
        }
        if let pending = pendingTextByMessageID.removeValue(forKey: bubbleID) {
            messages[index].text += pending
        }
        messages[index].isLoading = false
        if messages[index].status != .failed {
            messages[index].status = .complete
        }
        settleUnansweredToolCalls(at: index)
        // A turn stopped on another device finalizes here with no streamed text
        // if the persisted stopped row hasn't merged yet; show the same stopped
        // marker the send-stream path uses rather than an empty bubble.
        if status == "cancelled", messages[index].text.isEmpty {
            messages[index].text = "Response stopped."
        }
    }

    /// The captured state of a send that failed at the point of action, enough to
    /// retry it inline from the failed bubble (§4.5). Retry is dedupe-safe: the
    /// server is idempotent on `turnID` (chat_api.py POST /turns), so a
    /// before-accept retry re-POSTs the SAME id and can never double-send; an
    /// after-accept failure retries by RECONCILING (resubscribe / reload history)
    /// rather than re-POSTing, because the turn is already running server-side.
    struct FailedSend: Equatable {
        let turnID: String
        let conversationID: String
        let assistantMessageID: String
        let prompt: String
        let attachments: [ChatAttachment]
        let profileID: String
        /// The intelligence level the failed turn was sent at, so a retry
        /// reissues what the user asked for rather than the current selection.
        let modelTier: String?
        let previousSummary: ChatConversationSummary?
        /// Whether `POST /turns` was accepted before the failure. `false` ⇒ the
        /// prompt was never persisted, so retry re-POSTs the same turn id;
        /// `true` ⇒ the turn is durable, so retry reconciles without a re-POST.
        let postAccepted: Bool
        /// The highest applied seq at failure time, so an after-accept retry
        /// resubscribes from just past it rather than replaying the whole turn.
        let lastAppliedSeq: Int?
        /// The server said the turn failed, rather than the connection dropping.
        var reportedByServer = false
        /// Whether this failed send originated from a routed prompt (deep link,
        /// App Intent, or suggested response), preserved so retrying it keeps
        /// routed conflict-holding semantics instead of steering a running turn.
        var isRouted = false
    }

    /// The operation whose failure raised the shared "Chat Error" modal. Each
    /// case tags a `Chat.alertPresented` breadcrumb so the popup rate is directly
    /// measurable in production rather than inferred from transport breadcrumbs.
    enum ChatAlertReason: String {
        case conversationsRefresh = "conversations_refresh"
        case recentConversationsRefresh = "recent_conversations_refresh"
        case messagesLoad = "messages_load"
        case messagesMerge = "messages_merge"
        case profilesLoad = "profiles_load"
        case sendAttachmentsUploading = "send_attachments_uploading"
        case sendAttachmentFailed = "send_attachment_failed"
        case sendAttachmentNeedsMessage = "send_attachment_needs_message"
        case attachmentImportFailed = "attachment_import_failed"
        case attachmentDownloadFailed = "attachment_download_failed"
        case pendingApprovalsPoll = "pending_approvals_poll"
        case streamError = "stream_error"
    }

    /// The single choke point that raises the shared "Chat Error" modal. Setting
    /// `errorMessage` here — rather than at each failure site — guarantees exactly
    /// one reason-tagged `Chat.alertPresented` breadcrumb per modal presentation,
    /// so the popup rate is measurable from the backend error log. The breadcrumb
    /// fires only on the nil→non-nil transition (a failure while the modal is
    /// already open replaces its text without a new presentation) and bypasses
    /// the reporter's dedupe window (repeat presentations are the very thing
    /// being counted). When the caller holds the underlying `Error`, its domain
    /// and URL error code are attached the same way ``reportStreamOutcome``
    /// records them.
    func presentErrorAlert(
        _ message: String,
        reason: ChatAlertReason,
        underlyingError: Error? = nil
    ) {
        // A terminal auth failure (`authorizedRequest` throwing `noCredentials`
        // after a rejected refresh) already latched `AuthManager.authRequired`,
        // which drives the coordinator's dedicated `.authRequired` presentation.
        // It must NEVER also raise the generic error modal, so suppress it at this
        // single choke point rather than auditing every request catch site.
        if let underlyingError, case AuthError.noCredentials = underlyingError {
            return
        }
        // A cancelled operation is benign — the request was superseded or torn down
        // (streams cancelled when `authRequired` latches, a conversation switch
        // aborting an in-flight read, the model being discarded). Its `-999`
        // "cancelled" must never become a user-facing modal. Suppress at this single
        // choke point, like the terminal-auth case above.
        if let underlyingError, Self.isCancellation(underlyingError) {
            return
        }
        let newlyPresented = errorMessage == nil
        errorMessage = message
        guard newlyPresented else {
            return
        }
        var extra: [String: String] = ["reason": reason.rawValue]
        if let underlyingError {
            let (errorCode, errorDomain) = Self.describeStreamError(underlyingError)
            extra["url_error_code"] = errorCode
            extra["error_domain"] = errorDomain
        }
        errorReporter.report(
            message: message,
            component: "Chat.alertPresented",
            errorType: .component,
            extraData: extra,
            bypassDedupe: true
        )
    }

    /// Route an advisory (background) read failure through the central taxonomy
    /// (§4.5). Advisory reads NEVER modal: the classifier's verdict is silent or a
    /// per-conversation signal (403 access-changed / 404 gone) or a 429 retry, and a
    /// persistent run of failures degrades the coordinator's advisory health instead
    /// of ever popping a modal. The `retry` closure re-runs the same read after a
    /// 429 `Retry-After`. Returns after recording health/breadcrumb; the caller
    /// still emits its own per-operation transport breadcrumb.
    private func handleAdvisoryReadFailure(
        operation: ChatOperation,
        conversationID: String? = nil,
        error: Error,
        retry: (@MainActor () async -> Void)? = nil
    ) {
        let surface = ChatErrorClassifier.classify(
            ChatErrorContext(
                operation: operation,
                error: error,
                userInitiated: false,
                retryAfter: Self.retryAfterSeconds(from: error)
            )
        )
        switch surface {
        case .silent, .degradedHealth:
            recordAdvisoryFailure(operation: operation)
        case .authFlow:
            // The auth layer already latched `authRequired`; nothing to surface.
            break
        case let .inlineFeedback(reason):
            // 403 access-changed on a per-conversation read: inline on the thread,
            // never a modal. Still counts as an advisory failure for health.
            recordAdvisoryFailure(operation: operation)
            presentInlineThreadFeedback(inlineMessage(for: reason, error: error), reason: reason, operation: operation)
        case .conversationGone:
            recordAdvisoryFailure(operation: operation)
            if let conversationID {
                handleConversationGone(conversationID: conversationID)
            }
        case let .retryAfter(delay):
            // A 429: the advisory read is not failing health-wise, it is being
            // throttled. Schedule exactly one retry after the honored delay.
            scheduleAdvisoryRetry(after: delay, retry: retry)
        case .modal:
            // Advisory reads are classified to never modal; treat an unexpected
            // modal verdict as a silent advisory failure rather than popping one.
            recordAdvisoryFailure(operation: operation)
        }
    }

    /// Route a user-initiated read failure (pull-to-refresh, bootstrap) through the
    /// central taxonomy. The classifier keeps their existing modal/inline UX so this
    /// slice does not regress the surfaces users have today, while tagging the
    /// operation for measurement. A user read that resolves to `silent`/degraded
    /// still keeps the modal it had before (the classifier only routes a
    /// *background* read to silent).
    private func handleUserReadFailure(
        operation: ChatOperation,
        reason: ChatAlertReason,
        conversationID: String? = nil,
        error: Error
    ) {
        let surface = ChatErrorClassifier.classify(
            ChatErrorContext(
                operation: operation,
                error: error,
                userInitiated: true,
                retryAfter: Self.retryAfterSeconds(from: error)
            )
        )
        switch surface {
        case .authFlow:
            break
        case .conversationGone:
            if let conversationID {
                handleConversationGone(conversationID: conversationID)
            }
        case let .inlineFeedback(inlineReason):
            presentInlineThreadFeedback(
                inlineMessage(for: inlineReason, error: error),
                reason: inlineReason,
                operation: operation
            )
        case .modal, .silent, .degradedHealth, .retryAfter:
            presentErrorAlert(error.localizedDescription, reason: reason, underlyingError: error)
        }
    }

    /// Increment THIS operation's consecutive advisory-failure counter and, when any
    /// operation is now at/over the threshold, drive the coordinator's advisory
    /// health to degraded so a persistent background failure becomes visible (§4.5,
    /// finding F6).
    private func recordAdvisoryFailure(operation: ChatOperation) {
        advisoryFailureCounts[operation, default: 0] += 1
        syncAdvisoryHealth()
    }

    /// This operation's advisory read succeeded: clear ONLY its counter (recovery is
    /// per-endpoint) and drop degraded health if no operation is still failing, so a
    /// persistently-failing endpoint can't be masked by another endpoint's success
    /// (finding F6).
    private func recordAdvisorySuccess(operation: ChatOperation) {
        advisoryFailureCounts[operation] = 0
        syncAdvisoryHealth()
    }

    /// Reconcile the coordinator's advisory-health input with the per-operation
    /// counters: degraded iff ANY operation has crossed the threshold.
    private func syncAdvisoryHealth() {
        let degraded = advisoryFailureCounts.values.contains { $0 >= advisoryDegradedThreshold }
        if degraded, !syncCoordinator.advisoryHealthDegraded {
            syncCoordinator.apply(.advisoryReadsFailing(true))
        } else if !degraded, syncCoordinator.advisoryHealthDegraded {
            syncCoordinator.apply(.advisoryReadsFailing(false))
        }
    }

    /// Present non-modal inline feedback on the thread and emit the
    /// `Chat.inlineErrorPresented` breadcrumb so inline popup rates are measurable
    /// alongside modal rates (§4.5 / §7.4).
    private func presentInlineThreadFeedback(
        _ message: String,
        reason: ChatErrorSurface.InlineReason,
        operation: ChatOperation
    ) {
        threadInlineMessage = message
        errorReporter.report(
            message: message,
            component: "Chat.inlineErrorPresented",
            errorType: .component,
            extraData: ["reason": reason.rawValue, "operation": operation.rawValue],
            bypassDedupe: true
        )
    }

    /// Emit the `Chat.inlineErrorPresented` breadcrumb for a user-initiated action
    /// (stop / confirm / attachment op) whose failure is surfaced at its own
    /// point-of-action anchor (a warning line, the confirmation card's
    /// `errorMessage`, or an attachment chip) rather than the thread banner. Keeps
    /// those inline surfaces measurable alongside the modal and thread-banner rates
    /// without the classifier having to know each anchor.
    private func recordInlineActionFailure(_ message: String, operation: ChatOperation) {
        errorReporter.report(
            message: message,
            component: "Chat.inlineErrorPresented",
            errorType: .component,
            extraData: [
                "reason": ChatErrorSurface.InlineReason.actionFailed.rawValue,
                "operation": operation.rawValue,
            ],
            bypassDedupe: true
        )
    }

    /// A conversation the client read 403/404 for no longer exists or is no longer
    /// accessible: drop it from the held list and, when it is the selected thread,
    /// surface a gone-state inline rather than a transport error.
    private func handleConversationGone(conversationID: String) {
        conversations.removeAll { $0.conversationID == conversationID }
        if conversationID == self.conversationID {
            persistedMessagesConversationID = nil
            presentInlineThreadFeedback(
                "This conversation is no longer available.",
                reason: .accessChanged,
                operation: .messagesLoad
            )
        }
    }

    /// Schedule the single retry a 429 grants an advisory read after the honored
    /// `Retry-After` (or a default when the header was absent). Coalesces so a burst
    /// of throttled polls doesn't stack retries.
    private func scheduleAdvisoryRetry(
        after delay: TimeInterval?,
        retry: (@MainActor () async -> Void)?
    ) {
        guard let retry else {
            return
        }
        advisoryRetryTask?.cancel()
        let seconds = delay ?? Self.defaultRetryAfterSeconds
        advisoryRetryTask = Task { [weak self] in
            try? await Task.sleep(for: .seconds(seconds))
            guard !Task.isCancelled else {
                return
            }
            await retry()
        }
    }

    /// The human-readable inline message for an inline surface verdict.
    private func inlineMessage(for reason: ChatErrorSurface.InlineReason, error: Error) -> String {
        switch reason {
        case .accessChanged:
            "You no longer have access to this conversation."
        case .rateLimited:
            "Too many requests. Please try again in a moment."
        case .authWall:
            "Server requires sign-in or is unreachable (authentication wall detected)."
        case .userReadFailed:
            "Couldn't refresh. \(error.localizedDescription)"
        case .actionFailed:
            error.localizedDescription
        }
    }

    /// The default backoff applied to a 429 whose response omitted `Retry-After`.
    private static let defaultRetryAfterSeconds: TimeInterval = 5

    /// The `Retry-After` (seconds) a server attached to a 429, if present. Prefers
    /// the parsed `Retry-After` response header carried on `ChatAPIError.server`;
    /// falls back to a numeric detail body (e.g. `"30"`) for servers that report the
    /// backoff there instead. Nil ⇒ defer to the default backoff.
    static func retryAfterSeconds(from error: Error) -> TimeInterval? {
        guard case ChatAPIError.server(429, let detail, let retryAfter) = error else {
            return nil
        }
        if let retryAfter {
            return retryAfter
        }
        guard let detail,
              let seconds = TimeInterval(detail.trimmingCharacters(in: .whitespaces))
        else {
            return nil
        }
        return seconds
    }

    /// Emit a breadcrumb when a send-and-watch subscription ends without a clean
    /// `turn_ended`. Routed to both os.Logger (live, when tethered) and
    /// ErrorReporter (persisted to the backend error log / diagnostics export,
    /// survives the app being backgrounded). Diagnoses the reported "streaming
    /// stops after the first tool call": `url_error_code` distinguishes an idle
    /// timeout (proxy/buffering) from a connection loss (background/suspend) from
    /// an app-side cancel, and `saw_tool_call` confirms whether the drop landed
    /// right after a tool call.
    private func reportStreamOutcome(
        phase: String,
        outcome: String,
        error: Error?,
        fromSeq: Int,
        diagnostics: ChatStreamDiagnostics
    ) {
        let now = Date()
        let sinceConnect = diagnostics.connectedAt.map { now.timeIntervalSince($0) }
        let sinceLastEvent = diagnostics.lastEventAt.map { now.timeIntervalSince($0) }
        let (errorCode, errorDomain) = Self.describeStreamError(error)

        var extra: [String: String] = [
            "phase": phase,
            "outcome": outcome,
            "url_error_code": errorCode,
            "error_domain": errorDomain,
            "last_event_type": diagnostics.lastEventType?.rawValue ?? "none",
            "saw_tool_call": diagnostics.sawToolCall ? "true" : "false",
            "event_count": String(diagnostics.eventCount),
            "from_seq": String(fromSeq),
        ]
        if let last = diagnostics.lastSeq {
            extra["last_seq"] = String(last)
        }
        if let sinceConnect {
            extra["seconds_since_connect"] = String(format: "%.1f", sinceConnect)
        }
        if let sinceLastEvent {
            extra["seconds_since_last_event"] = String(format: "%.1f", sinceLastEvent)
        }

        streamLogger.error(
            """
            chat stream ended phase=\(phase, privacy: .public) \
            outcome=\(outcome, privacy: .public) error=\(errorCode, privacy: .public) \
            sawToolCall=\(diagnostics.sawToolCall, privacy: .public) \
            events=\(diagnostics.eventCount, privacy: .public) \
            sinceLastEvent=\(sinceLastEvent.map { String(format: "%.1f", $0) } ?? "n/a", privacy: .public)
            """
        )

        errorReporter.report(
            message: "Chat stream ended (\(outcome)) error=\(errorCode) sawToolCall=\(diagnostics.sawToolCall)",
            component: "Chat.streamDrop",
            errorType: .component,
            extraData: extra
        )
    }

    /// Breadcrumb a live-follow stream drop (the disconnected-indicator cause).
    private func reportLiveStreamDrop(conversationID: String, error: Error?) {
        // A clean EOF (the follow stream finished without throwing — an idle proxy
        // or server-side shutdown closing the socket) carries no error; record it
        // distinctly so it is not confused with a connect that never produced one.
        let (errorCode, errorDomain) = error == nil
            ? ("cleanEOF", "none")
            : Self.describeStreamError(error)
        streamLogger.error(
            """
            live follow stream dropped error=\(errorCode, privacy: .public) \
            isStreaming=\(self.isStreaming, privacy: .public)
            """
        )
        errorReporter.report(
            message: "Live follow stream dropped error=\(errorCode)",
            component: "Chat.liveStreamDrop",
            errorType: .component,
            extraData: [
                "phase": "live-follow",
                "url_error_code": errorCode,
                "error_domain": errorDomain,
                "is_streaming": isStreaming ? "true" : "false",
            ]
        )
    }

    private static func outcomeLabel(_ outcome: TurnSubscriptionOutcome) -> String {
        switch outcome {
        case .completed: "completed"
        case .dropped: "dropped"
        case .interrupted: "interrupted"
        case .reloadHistory: "reloadHistory"
        case .failed: "failed"
        }
    }

    /// A compact (code, domain) description of a stream error for telemetry. The
    /// URLError code is mapped to its symbolic name so the breadcrumb is readable
    /// at a glance (timedOut vs networkConnectionLost vs cancelled).
    /// Whether an error is a cancellation (a superseded/torn-down operation), which
    /// is benign and must never surface as a user-facing modal.
    private static func isCancellation(_ error: Error) -> Bool {
        if error is CancellationError {
            return true
        }
        if let urlError = error as? URLError, urlError.code == .cancelled {
            return true
        }
        return false
    }

    private static func describeStreamError(_ error: Error?) -> (code: String, domain: String) {
        guard let error else {
            return ("none", "none")
        }
        if error is CancellationError {
            return ("swiftCancellation", "Swift.CancellationError")
        }
        if let urlError = error as? URLError {
            return (urlErrorName(urlError.code), "URLError")
        }
        if let apiError = error as? ChatAPIError {
            if let statusCode = apiError.httpStatusCode {
                return ("http\(statusCode)", "ChatAPIError")
            }
            return ("validation", "ChatAPIError")
        }
        let nsError = error as NSError
        return (String(nsError.code), nsError.domain)
    }

    private static func urlErrorName(_ code: URLError.Code) -> String {
        switch code {
        case .timedOut: "timedOut"
        case .networkConnectionLost: "networkConnectionLost"
        case .cancelled: "cancelled"
        case .notConnectedToInternet: "notConnectedToInternet"
        case .cannotConnectToHost: "cannotConnectToHost"
        case .cannotFindHost: "cannotFindHost"
        case .dnsLookupFailed: "dnsLookupFailed"
        case .secureConnectionFailed: "secureConnectionFailed"
        case .dataNotAllowed: "dataNotAllowed"
        case .badServerResponse: "badServerResponse"
        case .resourceUnavailable: "resourceUnavailable"
        default: "urlCode\(code.rawValue)"
        }
    }

    private func apply(streamEvent event: ChatStreamEvent, assistantMessageID: String) {
        if event.type == .browserFrame {
            if let frame = event.browserFrame {
                browserLiveView.apply(frame: frame)
            }
            return
        }
        if event.type == .steerQueued {
            recordRemotePendingSteer(event)
            return
        }
        if event.type == .userInput {
            appendUserInput(event)
            return
        }
        guard let index = messages.firstIndex(where: { $0.id == assistantMessageID }) else {
            return
        }

        switch event.type {
        case .text:
            guard let delta = event.text, !delta.isEmpty else {
                messages[index].isLoading = false
                break
            }
            // Buffer the delta and flush on a timer rather than mutating `messages`
            // per token (see `pendingTextByMessageID`). `isLoading` flips off when
            // the buffered text is flushed.
            pendingTextByMessageID[assistantMessageID, default: ""] += delta
            scheduleTextFlush()
        case .toolCall:
            if let toolCall = event.toolCall {
                // Text still buffered for the flush timer was written before
                // this call, so it counts toward where the call sits.
                let textBefore = messages[index].text.utf16.count
                    + (pendingTextByMessageID[assistantMessageID]?.utf16.count ?? 0)
                messages[index].toolCalls.append(
                    ChatToolCall(
                        id: toolCall.id,
                        name: toolCall.displayName,
                        argumentsText: toolCall.argumentsText,
                        resultText: nil,
                        attachments: [],
                        status: .running,
                        display: toolCall.display,
                        textOffset: textBefore
                    )
                )
                messages[index].isLoading = false
            }
        case .toolResult:
            updateToolCall(
                toolCallID: event.toolCallID,
                resultText: event.toolResult,
                attachments: event.attachments,
                status: event.toolOutcome ?? .succeeded
            )
        case .attachment:
            // Only assistant-response attachments belong on this bubble. A
            // `trigger` attachment is the user's own upload republished onto the
            // stream; it already renders on the user message, so ignore it here.
            // Absent source defaults to `.response` (backend always sets it).
            if event.attachmentSource == .response {
                messages[index].attachments.append(contentsOf: event.attachments)
            }
        case .toolConfirmationRequest:
            if let confirmation = event.confirmation {
                upsertPendingConfirmation(confirmation)
                updateToolCall(
                    toolCallID: confirmation.toolCallID,
                    resultText: nil,
                    attachments: [],
                    status: .awaitingApproval
                )
            }
        case .toolConfirmationResult:
            if let result = event.confirmationResult {
                let toolCallID = pendingConfirmations.first { $0.requestID == result.requestID }?.toolCallID
                updateToolConfirmation(toolCallID: toolCallID, approved: result.approved)
                pendingConfirmations.removeAll { $0.requestID == result.requestID }
            }
        case .error:
            presentInlineTurnFailure(
                event.errorMessage ?? "An error occurred.",
                assistantMessageID: assistantMessageID
            )
        case .turnEnded:
            messages[index].isLoading = false
            messages[index].status = .complete
            settleUnansweredToolCalls(at: index)
            if event.status == "cancelled" && messages[index].text.isEmpty {
                messages[index].text = "Response stopped."
            }
        case .userQuestionRequest, .userQuestionAnswered:
            if let question = event.userQuestion {
                flushPendingTextNow()
                userQuestionsByID[question.requestID] = question
                messages[index].isLoading = false
                messages[index].userQuestionID = question.requestID
                messages[index].userQuestion = question
            }
        case .suggestedResponses:
            if let suggestions = event.suggestedResponses, !suggestions.isEmpty {
                messages[index].suggestedResponses = suggestions
            }
        case .turnStarted, .connected, .message, .heartbeat, .streamDropped, .steerQueued, .userInput, .browserFrame:
            break
        }
    }

    private func appendUserInput(_ event: ChatStreamEvent) {
        guard let text = event.text?.trimmingCharacters(in: .whitespacesAndNewlines),
              !text.isEmpty
        else {
            return
        }
        let id = "local_user_input_\(event.turnID ?? "turn")_\(event.seq.map(String.init) ?? UUID().uuidString)"
        guard !messages.contains(where: { $0.id == id }) else {
            return
        }
        if shouldRepresentWithPersistedUserInputEcho(turnID: event.turnID, text: text) {
            removeInFlightSteer(text)
            removeAwaitingEchoSteer(text)
            removeRemotePendingSteer(inputID: event.inputID, text: text)
            clearComposerIfMatching(text)
            steerErrorMessage = nil
            return
        }
        let message = ChatMessage(
            id: id,
            role: .user,
            text: text,
            createdAt: Date(),
            toolCalls: [],
            attachments: [],
            isLoading: false,
            status: .complete,
            processingProfileID: selectedProfileID,
            errorTraceback: nil,
            turnID: event.turnID
        )
        if let conversationID {
            localUserInputConversationIDByMessageID[id] = conversationID
        }
        if let index = messages.firstIndex(
            where: { $0.role == .assistant && $0.status == .running && $0.turnID == event.turnID }
        ) {
            insertMessagePreservingPagedBackWindow(message, at: index)
        } else {
            appendMessagePreservingPagedBackWindow(message)
        }
        removeInFlightSteer(text)
        removeAwaitingEchoSteer(text)
        removeRemotePendingSteer(inputID: event.inputID, text: text)
        clearComposerIfMatching(text)
        steerErrorMessage = nil
    }

    private func shouldRepresentWithPersistedUserInputEcho(turnID: String?, text: String) -> Bool {
        guard let key = userInputEchoKey(turnID: turnID, text: text) else {
            return false
        }
        let persistedCount = messages.filter { message in
            message.id.hasPrefix("msg_")
                && message.role == .user
                && userInputEchoKey(for: message) == key
        }.count
        let localEchoCount = messages.filter { message in
            isLocalUserInputEcho(message) && userInputEchoKey(for: message) == key
        }.count
        let representedCount = localEchoCount + (representedPersistedUserInputEchoCounts[key] ?? 0)
        guard persistedCount > representedCount else {
            return false
        }
        representedPersistedUserInputEchoCounts[key, default: 0] += 1
        return true
    }

    /// Schedule a deferred flush of buffered stream text. A single pending timer
    /// coalesces all deltas that arrive within `streamTextFlushInterval`.
    private func scheduleTextFlush() {
        guard textFlushTask == nil else {
            return
        }
        let interval = streamTextFlushInterval
        textFlushTask = Task { [weak self] in
            try? await Task.sleep(for: interval)
            guard let self, !Task.isCancelled else {
                return
            }
            self.textFlushTask = nil
            self.flushPendingText()
        }
    }

    /// Apply all buffered stream text to its target messages. A buffer whose
    /// message no longer exists (placeholder dropped on recovery/supersession) is
    /// discarded.
    private func flushPendingText() {
        guard !pendingTextByMessageID.isEmpty else {
            return
        }
        for (id, suffix) in pendingTextByMessageID {
            if let index = messages.firstIndex(where: { $0.id == id }) {
                messages[index].text += suffix
                messages[index].isLoading = false
            }
        }
        pendingTextByMessageID.removeAll()
    }

    /// Flush buffered text immediately, cancelling any pending timer. Called
    /// before a turn finalizes so finalizers see the fully assembled text.
    private func flushPendingTextNow() {
        textFlushTask?.cancel()
        textFlushTask = nil
        flushPendingText()
    }

    private func completeStream(assistantMessageID: String) {
        flushPendingTextNow()
        if let index = messages.firstIndex(where: { $0.id == assistantMessageID }) {
            messages[index].isLoading = false
            messages[index].status = messages[index].status == .failed ? .failed : .complete
            if messages[index].text.isEmpty && messages[index].toolCalls.isEmpty && messages[index].userQuestion == nil {
                messages[index].text = "Done."
            }
        }
    }

    private func markStreamStopped(assistantMessageID: String) {
        flushPendingTextNow()
        if let index = messages.firstIndex(where: { $0.id == assistantMessageID }) {
            messages[index].isLoading = false
            messages[index].status = .complete
            if messages[index].text.isEmpty {
                messages[index].text = "Response stopped."
            }
        }
    }

    private func appendStreamError(
        _ message: String,
        assistantMessageID: String,
        reason: ChatAlertReason = .streamError,
        underlyingError: Error? = nil
    ) {
        flushPendingTextNow()
        markAssistantBubbleFailed(assistantMessageID: assistantMessageID, message: message)
        // Thread the underlying error through so a pre-turn terminal auth failure
        // (`AuthError.noCredentials`) is suppressed by `presentErrorAlert` — the
        // dedicated `authRequired` presentation already covers that UX; a generic
        // error modal would be spurious (finding 7).
        presentErrorAlert(message, reason: reason, underlyingError: underlyingError)
        errorReporter.report(message: message, component: "Chat.stream")
    }

    /// Apply the shared failed-bubble styling: stop the loading spinner, flip the
    /// bubble to `.failed`, and append the error text. Reused by both the modal
    /// path (`appendStreamError`) and the inline send-failure path so the visual
    /// treatment is identical (§8.1 decision).
    private func markAssistantBubbleFailed(assistantMessageID: String, message: String) {
        guard let index = messages.firstIndex(where: { $0.id == assistantMessageID }) else {
            return
        }
        messages[index].isLoading = false
        messages[index].status = .failed
        if messages[index].text.isEmpty {
            messages[index].text = "Sorry, I encountered an error processing your message."
        }
        messages[index].text += "\n\n\(message)"
    }

    /// Finalize the optimistic assistant bubble after a stream 401/403 whose forced
    /// refresh was rejected (finding F3). The auth layer already latched
    /// `authRequired`, which drives the re-auth affordance, so the bubble is flipped
    /// to failed-non-running (no lingering spinner) but records NO Retry payload — a
    /// retry would just replay the unauthorized request. Once the user re-auths, a
    /// fresh send re-posts the same prompt from the composer.
    private func finalizeBubbleAuthRejected(_ message: String, assistantMessageID: String) {
        flushPendingTextNow()
        markAssistantBubbleFailed(assistantMessageID: assistantMessageID, message: message)
        clearFailedSend(forAssistantMessageID: assistantMessageID)
        errorReporter.report(message: message, component: "Chat.stream")
    }

    /// Surface a terminal send failure INLINE at the point of action (§4.5): the
    /// optimistic assistant bubble takes the existing failed styling and a retry
    /// affordance, and NO modal is raised. Records the retry payload keyed by the
    /// assistant bubble and emits the `Chat.inlineErrorPresented` breadcrumb so
    /// inline failure rates are measurable alongside modal rates. `postAccepted`
    /// selects the retry semantics: a never-accepted POST re-POSTs the same turn
    /// id; an accepted one reconciles (see ``retryFailedSend``).
    private func presentInlineSendFailure(
        _ message: String,
        session: ActiveTurnSession,
        postAccepted: Bool,
        lastAppliedSeq: Int?,
        underlyingError: Error? = nil
    ) {
        // A pre-turn terminal auth failure (`AuthError.noCredentials`, e.g. startTurn
        // failing on a rejected session) suppresses the retry/modal — the
        // `authRequired` presentation covers the UX, and an inline "retry" would just
        // re-POST into the same rejection (finding 7). But the optimistic assistant
        // bubble must NOT be left `.running`/loading forever behind the sign-in
        // screen: finalize it to failed-non-running (no spinner, no Retry). After
        // re-auth the user re-sends from the composer (finding F2).
        if let underlyingError, case AuthError.noCredentials = underlyingError {
            finalizeBubbleAuthRejected(message, assistantMessageID: session.assistantMessageID)
            return
        }
        flushPendingTextNow()
        markAssistantBubbleFailed(assistantMessageID: session.assistantMessageID, message: message)
        failedSends[session.turnID] = FailedSend(
            turnID: session.turnID,
            conversationID: session.conversationID,
            assistantMessageID: session.assistantMessageID,
            prompt: session.prompt,
            attachments: session.attachments,
            profileID: session.profileID,
            modelTier: session.modelTier,
            previousSummary: session.previousSummary,
            postAccepted: postAccepted,
            lastAppliedSeq: lastAppliedSeq,
            isRouted: session.isRouted
        )
        errorReporter.report(
            message: message,
            component: "Chat.inlineErrorPresented",
            errorType: .component,
            extraData: [
                "reason": ChatErrorSurface.InlineReason.actionFailed.rawValue,
                "operation": ChatOperation.sendTurn.rawValue,
            ],
            bypassDedupe: true
        )
        errorReporter.report(message: message, component: "Chat.stream")
    }

    /// Surface a turn that FAILED server-side (a `turn_ended`/`error` event
    /// carrying an error) inline on its bubble, never a modal (§4.5). The turn was
    /// accepted and is durable, so the retry affordance reconciles (reloads
    /// history) rather than re-POSTing. Falls back to marking the bubble failed
    /// with no retry when no active session matches the bubble.
    private func presentInlineTurnFailure(_ message: String, assistantMessageID: String) {
        flushPendingTextNow()
        markAssistantBubbleFailed(assistantMessageID: assistantMessageID, message: message)
        if let session = activeTurnSession, session.assistantMessageID == assistantMessageID {
            failedSends[session.turnID] = FailedSend(
                turnID: session.turnID,
                conversationID: session.conversationID,
                assistantMessageID: assistantMessageID,
                prompt: session.prompt,
                attachments: session.attachments,
                profileID: session.profileID,
                modelTier: session.modelTier,
                previousSummary: session.previousSummary,
                postAccepted: true,
                lastAppliedSeq: session.lastAppliedSeq,
                reportedByServer: true,
                isRouted: session.isRouted
            )
        }
        errorReporter.report(
            message: message,
            component: "Chat.inlineErrorPresented",
            errorType: .component,
            extraData: [
                "reason": ChatErrorSurface.InlineReason.actionFailed.rawValue,
                "operation": ChatOperation.sendTurn.rawValue,
            ],
            bypassDedupe: true
        )
        errorReporter.report(message: message, component: "Chat.stream")
    }

    /// Retry a send that failed inline. Idempotent and never double-sends: a
    /// never-accepted POST reissues the SAME turn id (the server dedupes on it),
    /// while an accepted-but-interrupted send reconciles by reloading history and
    /// reattaching to the durable turn rather than POSTing again (§4.5). Clears the
    /// failed state on success.
    func retryFailedSend(turnID: String) async {
        // Refuse while another turn is actively streaming: the retry tears down the
        // current transport (`cancelStream()` below), which would cancel that
        // unrelated in-flight reply. The Retry button is disabled in this state too;
        // this guard defends paths that bypass it (accessibility actions, a race
        // between render and tap).
        guard !isStreaming else {
            return
        }
        guard let failed = failedSends[turnID] else {
            return
        }
        failedSends.removeValue(forKey: turnID)
        // Render the retry into whichever ASSISTANT bubble currently represents this
        // turn — the original `local_` placeholder, or the persisted `msg_` row the
        // merge swapped it for (finding F4). Resolve by turn id, not the stored
        // (possibly-stale) assistant-bubble id. The role filter is required: the
        // user and assistant messages of a turn share the same `turnID`, so an
        // unfiltered lookup would select the user bubble (it is appended first) and
        // clear the prompt instead of the failed reply.
        let bubbleID = messages.first { $0.turnID == turnID && $0.role == .assistant }?.id
            ?? failed.assistantMessageID
        if let index = messages.firstIndex(where: { $0.id == bubbleID }) {
            messages[index].status = .running
            messages[index].isLoading = true
            messages[index].text = ""
        }
        cancelStream()
        let streamToken = UUID()
        currentStreamToken = streamToken
        let session = ActiveTurnSession(
            turnID: failed.turnID,
            conversationID: failed.conversationID,
            assistantMessageID: bubbleID,
            prompt: failed.prompt,
            attachments: failed.attachments,
            profileID: failed.profileID,
            modelTier: failed.modelTier,
            previousSummary: failed.previousSummary,
            streamToken: streamToken,
            lastAppliedSeq: failed.lastAppliedSeq,
            isRouted: failed.isRouted
        )
        activeTurnSession = session
        isStreaming = true
        if failed.postAccepted {
            // The turn is durable server-side: reconcile rather than re-POST.
            // Resubscribe from just past the last applied seq to reattach to a
            // turn still running, then reload persisted history for a settled one.
            optimisticPendingByTurnID[failed.turnID] = failed.conversationID
            streamTask = Task { [weak self] in
                guard let self else { return }
                await reconcileFailedSend(session)
            }
        } else {
            // The prompt was never accepted: reissue the SAME turn id. The server
            // dedupes on turn id, so this can never produce a second turn.
            optimisticPendingByTurnID[failed.turnID] = failed.conversationID
            streamTask = Task { [weak self] in
                guard let self else { return }
                await runSendTurn(session)
            }
        }
    }

    /// Reattach to (or reload) a durable turn a previously-accepted send lost the
    /// transport for. Resubscribes from just past the last applied seq and, exactly
    /// like ``runSendTurn``'s resume loop, keeps resuming across mid-turn drops
    /// (`.dropped`/`.interrupted`) with a bounded no-progress budget — the turn is
    /// still running server-side and the hub replays `seq >= from_seq`, so a dropped
    /// retry subscription must NOT immediately retire the turn (finding F1). The turn
    /// is only retired after a confirmed `turn_ended` (`.completed`) or an
    /// authoritative settled-history reload once the resumes are exhausted. Never
    /// re-POSTs the turn.
    private func reconcileFailedSend(_ session: ActiveTurnSession) async {
        defer { optimisticPendingByTurnID.removeValue(forKey: session.turnID) }
        defer { clearSuspendedToken(session.streamToken) }
        let id = session.conversationID
        let turnID = session.turnID
        let assistantMessageID = session.assistantMessageID
        let streamToken = session.streamToken
        let firstSeqFallback = (session.lastAppliedSeq ?? -1) + 1
        var lastSeq: Int? = session.lastAppliedSeq
        let firstSubscribeEpoch = authManager.authEpoch
        var outcome = await runTurnSubscription(
            conversationID: id,
            fromSeq: firstSeqFallback,
            ackSeq: session.lastAppliedSeq,
            turnID: turnID,
            assistantMessageID: assistantMessageID,
            lastSeq: &lastSeq
        ).outcome
        session.lastAppliedSeq = lastSeq

        var noProgressResumes = 0
        var resumeDelay = liveReconnectInitialDelaySeconds
        // A stream-GET 401/403 on the reconcile subscribe routes to one forced
        // credential refresh; on success the turn is resumable (finding F3).
        var authRefreshAttempted = false
        var authFailureIsTerminal = false
        if !authRefreshAttempted, Self.authStatusForFailure(outcome) != nil {
            authRefreshAttempted = true
            (outcome, authFailureIsTerminal) = await resolveAuthFailure(
                outcome,
                capturedEpoch: firstSubscribeEpoch
            )
            session.lastAppliedSeq = lastSeq
        }
        while outcome == .dropped || outcome == .interrupted {
            guard !Task.isCancelled, currentStreamToken == streamToken,
                  noProgressResumes < maxConsecutiveStreamResumes
            else {
                break
            }
            if noProgressResumes > 0 {
                try? await Task.sleep(for: .seconds(resumeDelay))
                guard !Task.isCancelled, currentStreamToken == streamToken else {
                    return
                }
            }
            let seqBeforeResume = lastSeq
            let resumeSubscribeEpoch = authManager.authEpoch
            let resumeAttempt = await runTurnSubscription(
                conversationID: id,
                fromSeq: lastSeq.map { $0 + 1 } ?? firstSeqFallback,
                ackSeq: lastSeq,
                turnID: turnID,
                assistantMessageID: assistantMessageID,
                lastSeq: &lastSeq
            )
            let resumeEndedAt = Date()
            outcome = resumeAttempt.outcome
            session.lastAppliedSeq = lastSeq
            if Self.authStatusForFailure(outcome) != nil {
                if !authRefreshAttempted {
                    authRefreshAttempted = true
                    (outcome, authFailureIsTerminal) = await resolveAuthFailure(
                        outcome,
                        capturedEpoch: resumeSubscribeEpoch
                    )
                } else {
                    let rejectedToken: String? = if case .failed(_, let error) = outcome {
                        (error as? ChatAPIError)?.rejectedAccessToken
                    } else {
                        nil
                    }
                    if await authManager.sessionEndedAfterRejection(
                        ownerEpoch: resumeSubscribeEpoch,
                        rejectedAccessToken: rejectedToken
                    ) {
                        authManager.markAuthRequiredIfCurrent(capturedEpoch: resumeSubscribeEpoch)
                        authFailureIsTerminal = true
                    }
                }
                session.lastAppliedSeq = lastSeq
                guard !Task.isCancelled, currentStreamToken == streamToken else {
                    return
                }
            }
            let heldOpen = resumeAttempt.connectedAt.map {
                resumeEndedAt.timeIntervalSince($0) >= streamResumeLivenessSeconds
            } ?? false
            if lastSeq != seqBeforeResume || heldOpen {
                noProgressResumes = 0
                resumeDelay = liveReconnectInitialDelaySeconds
            } else {
                noProgressResumes += 1
                resumeDelay = min(resumeDelay * 2, liveReconnectMaxDelaySeconds)
            }
        }

        guard !Task.isCancelled, currentStreamToken == streamToken else {
            return
        }

        switch outcome {
        case .completed:
            completeStream(assistantMessageID: assistantMessageID)
            await mergeNewMessages(
                conversationID: id,
                userInitiated: false,
                allowingStreamToken: streamToken
            )
        case .reloadHistory, .dropped, .interrupted:
            // The resumes are exhausted (or the hub rotated the turn out): the turn
            // has settled, so it is now safe to retire it for the follow loop and
            // surface the authoritative persisted reply.
            markTurnEnded(turnID, status: nil)
            await recoverByReloadingHistory(
                conversationID: id,
                assistantMessageID: assistantMessageID,
                streamToken: streamToken
            )
        case let .failed(message, error):
            if Self.authStatusForFailure(outcome) != nil && (authFailureIsTerminal || authManager.authRequired) {
                finalizeBubbleAuthRejected(message, assistantMessageID: assistantMessageID)
            } else {
                presentInlineSendFailure(
                    message,
                    session: session,
                    postAccepted: true,
                    lastAppliedSeq: lastSeq,
                    underlyingError: error
                )
            }
        }
        finishStreaming(streamToken)
    }

    private func updateToolCall(
        toolCallID: String?,
        resultText: String?,
        attachments: [ChatAttachment],
        status: ChatToolStatus
    ) {
        guard let toolCallID else {
            return
        }
        for messageIndex in messages.indices {
            if let toolIndex = messages[messageIndex].toolCalls.firstIndex(where: { $0.id == toolCallID }) {
                if let resultText {
                    messages[messageIndex].toolCalls[toolIndex].resultText = resultText
                }
                if !attachments.isEmpty {
                    messages[messageIndex].toolCalls[toolIndex].attachments = attachments
                }
                messages[messageIndex].toolCalls[toolIndex].status = status
            }
        }
    }

    private func updateToolConfirmation(toolCallID: String?, approved: Bool) {
        // Approval only lets the call run; its result decides how it ended.
        let status: ChatToolStatus = approved ? .running : .rejected
        updateToolCall(toolCallID: toolCallID, resultText: nil, attachments: [], status: status)
    }

    /// A turn that has ended answers no more of its calls, so one still pending
    /// was interrupted or its result never arrived.
    private func settleUnansweredToolCalls(at messageIndex: Int) {
        for toolIndex in messages[messageIndex].toolCalls.indices
            where messages[messageIndex].toolCalls[toolIndex].status.isPending
        {
            messages[messageIndex].toolCalls[toolIndex].status = .unknown
        }
    }

    private func upsertPendingConfirmation(_ confirmation: ChatPendingConfirmation) {
        if let index = pendingConfirmations.firstIndex(where: { $0.requestID == confirmation.requestID }) {
            pendingConfirmations[index] = confirmation
        } else {
            pendingConfirmations.append(confirmation)
        }
    }

    private func persistConversationID() {
        guard role == .standalone, let conversationID else {
            return
        }
        let defaults = UserDefaults.standard
        defaults.set(conversationID, forKey: Keys.lastConversationID)
        defaults.set(Date().timeIntervalSinceReferenceDate, forKey: Keys.lastConversationActiveAt)
    }

    /// The stored last conversation, but only if it was active within
    /// `conversationRestoreWindow`. Returns nil when nothing is stored, no
    /// activity time was recorded (e.g. an upgrade from before this was
    /// tracked), or the window has elapsed.
    private static func recentlyActiveConversationID() -> String? {
        let defaults = UserDefaults.standard
        guard let id = defaults.string(forKey: Keys.lastConversationID),
              let activeAt = defaults.object(forKey: Keys.lastConversationActiveAt) as? Double
        else {
            return nil
        }
        let elapsed = Date().timeIntervalSinceReferenceDate - activeAt
        guard (0...conversationRestoreWindow).contains(elapsed) else {
            return nil
        }
        return id
    }

    static func generateConversationID() -> String {
        ChatConstants.newConversationID()
    }

    private func shouldProcessInitialPrompt(_ prompt: String?) -> Bool {
        guard let prompt, !prompt.isEmpty else {
            return false
        }
        return prompt != lastProcessedInitialPrompt
    }

    nonisolated static func runningTurnIDs(in activeTurns: [ChatActiveTurnInfo]) -> Set<String> {
        Set(activeTurns.filter { $0.status == "running" }.map(\.turnID))
    }

    /// `runningTurnIDs` are the turns the server still reports as running: a
    /// call of theirs with no result yet is running, not unrecorded.
    nonisolated static func renderMessages(
        from backendMessages: [ChatBackendMessage],
        runningTurnIDs: Set<String> = []
    ) -> [ChatMessage] {
        var toolResults: [String: (text: String, attachments: [ChatAttachment], status: ChatToolStatus)] = [:]
        for message in backendMessages where message.role == .tool {
            if let toolCallID = message.toolCallID {
                toolResults[toolCallID] = (
                    message.text,
                    message.attachments.map(\.chatAttachment),
                    message.toolOutcome ?? (message.errorTraceback == nil ? .succeeded : .failed)
                )
            }
        }

        let rendered = backendMessages.compactMap { backend -> ChatMessage? in
            guard backend.role != .tool else {
                return nil
            }

            let role = backend.role == .error ? ChatMessageRole.assistant : backend.role
            let text = backend.role == .error && backend.text.isEmpty
                ? "An error occurred while processing this message."
                : backend.text
            // A persisted row's text was written before the calls it made.
            let textOffset = text.utf16.count
            let toolCalls = backend.toolCalls.map { toolCall in
                let result = toolResults[toolCall.id]
                return ChatToolCall(
                    id: toolCall.id,
                    name: toolCall.displayName,
                    argumentsText: toolCall.argumentsText,
                    resultText: result?.text,
                    attachments: result?.attachments ?? [],
                    // A call with no result is running only while its turn is.
                    status: result?.status
                        ?? (backend.turnID.map { runningTurnIDs.contains($0) } ?? false ? .running : .unknown),
                    display: toolCall.display,
                    textOffset: textOffset
                )
            }

            var attachments = backend.attachments.map(\.chatAttachment)
            if let metadataAttachments = metadataAttachments(from: backend.metadata) {
                attachments.append(contentsOf: metadataAttachments)
            }
            return ChatMessage(
                id: "msg_\(backend.internalID)",
                role: role,
                text: text,
                createdAt: backend.timestamp,
                toolCalls: toolCalls,
                attachments: attachments,
                isLoading: false,
                status: backend.errorTraceback == nil ? .complete : .failed,
                processingProfileID: backend.processingProfileID,
                errorTraceback: backend.errorTraceback,
                turnID: backend.turnID,
                modelTier: backend.reasoningInfo?.modelTier,
                modelTierSource: backend.reasoningInfo?.modelTierSource,
                modelTierRequested: backend.reasoningInfo?.modelTierRequested,
                servedModel: backend.reasoningInfo.flatMap { $0.resolvedModel ?? $0.model },
                servedProvider: backend.reasoningInfo?.provider,
                experimentID: backend.reasoningInfo?.experimentID,
                experimentArm: backend.reasoningInfo?.experimentArm,
                echoedFromThread: backend.echoedFromThread,
                movedToThread: backend.movedToThread,
                startedThread: backend.startedThread,
                reviewRejection: backend.reviewRejection,
                feedback: backend.feedback,
                suggestedResponses: backend.suggestedResponses,
                userQuestionID: backend.userQuestionID,
                userQuestion: backend.userQuestion
            )
        }
        return rendered
    }

    /// Refresh only `toolCalls` on an already-held persisted row from a fresh
    /// cross-page rendering, leaving client-mutated state (such as `feedback`
    /// and live-updated `userQuestion` answers) untouched.
    private nonisolated static func reconcilingToolCalls(
        in existing: ChatMessage,
        with rendered: ChatMessage?
    ) -> ChatMessage {
        guard let rendered, existing.toolCalls != rendered.toolCalls else {
            return existing
        }
        var updated = existing
        updated.toolCalls = rendered.toolCalls
        return updated
    }

    /// `held` with the rows of every turn `incoming` marks as moved taken out.
    /// A moved turn's rows are deleted from Home and a marker carrying the
    /// turn's id takes their place, but a delta fetch only brings what is new,
    /// so the marker's arrival is what retires the copies still held here.
    nonisolated static func removingMovedTurns(
        _ held: [ChatMessage],
        markedIn incoming: [ChatMessage]
    ) -> [ChatMessage] {
        let movedTurnIDs = Set(incoming.filter { $0.movedToThread != nil }.compactMap(\.turnID))
        guard !movedTurnIDs.isEmpty else {
            return held
        }
        return held.filter { message in
            message.movedToThread != nil || !(message.turnID.map(movedTurnIDs.contains) ?? false)
        }
    }

    /// The held thread with each agentic turn's tool calls collapsed into a
    /// single bubble, for display. `messages` stays one-to-one with persisted
    /// backend messages so the incremental delta-merge cursor and message
    /// identity are unaffected; grouping is derived here over the *whole* thread,
    /// so a turn whose steps arrived across separate merges still collapses into
    /// one group.
    var groupedMessages: [ChatMessage] {
        Self.groupToolCallTurns(messages)
    }

    /// The bounded window of `groupedMessages` actually rendered by the chat
    /// view. It starts as the newest suffix so streamed messages stay visible,
    /// then can page backward/forward in fixed chunks without ever realizing
    /// more than `displayedMessageWindowCount` bubbles into the eager stack.
    var visibleGroupedMessages: [ChatMessage] {
        let grouped = groupedMessages
        let range = visibleGroupedMessageRange(in: grouped)
        return Array(grouped[range])
    }

    /// Whether another older page can be shown (either already held locally
    /// outside the render window or still available from the server).
    var hasEarlierMessages: Bool {
        let grouped = groupedMessages
        return visibleGroupedMessageRange(in: grouped).lowerBound > grouped.startIndex
            || hasMoreEarlierMessagesOnServer
    }

    /// Whether the current bounded window is hiding newer bubbles below it.
    var hasNewerMessages: Bool {
        let grouped = groupedMessages
        return visibleGroupedMessageRange(in: grouped).upperBound < grouped.endIndex
    }

    /// Reveal another page of older bubbles by sliding the fixed render window
    /// backward. The window never grows because eager teardown and placement
    /// must also stay below the process-exit watchdog budget.
    func showEarlierMessages() {
        let groupedCount = groupedMessages.count
        let windowSize = min(Self.displayedMessageWindowCount, groupedCount)
        let maxOffset = max(0, groupedCount - windowSize)
        displayedMessageNewerOffset = min(
            displayedMessageNewerOffset + Self.displayedMessagePageSize,
            maxOffset
        )
    }

    /// Reveal an older page of messages, fetching an earlier server page via
    /// `before_id` when the locally loaded history is exhausted (or fewer than a
    /// display page of older bubbles remain locally).
    func loadEarlierMessages() async {
        let grouped = groupedMessages
        let currentRange = visibleGroupedMessageRange(in: grouped)
        let localEarlierCount = grouped.distance(from: grouped.startIndex, to: currentRange.lowerBound)
        if localEarlierCount >= Self.displayedMessagePageSize || !hasMoreEarlierMessagesOnServer {
            showEarlierMessages()
            return
        }
        guard let id = conversationID,
              let beforeID = oldestLoadedPersistedMessageID,
              !isLoadingEarlierMessages
        else {
            showEarlierMessages()
            return
        }

        let anchorID = currentRange.isEmpty ? nil : grouped[currentRange.lowerBound].id
        let epoch = messageLoadEpoch
        isLoadingEarlierMessages = true
        defer { isLoadingEarlierMessages = false }

        do {
            let page = try await apiClient.getMessagesPage(
                conversationID: id,
                beforeID: beforeID,
                after: nil,
                limit: ChatAPIClient.initialMessagePageSize
            )
            guard self.conversationID == id, self.messageLoadEpoch == epoch else {
                return
            }
            hasMoreEarlierMessagesOnServer = page.hasMoreBefore
            let existingBackendIDs = Set(persistedBackendMessages.map(\.internalID))
            let freshBackendOlder = page.messages.filter { !existingBackendIDs.contains($0.internalID) }
            if !freshBackendOlder.isEmpty {
                persistedBackendMessages = freshBackendOlder + persistedBackendMessages
            }
            if let firstID = persistedBackendMessages.compactMap({ Int($0.internalID) }).first {
                oldestLoadedPersistedMessageID = firstID
            }
            let renderedAll = Self.renderMessages(
                from: persistedBackendMessages,
                runningTurnIDs: knownRunningTurnIDs
            )
            let renderedByID = Dictionary(renderedAll.map { ($0.id, $0) }, uniquingKeysWith: { _, latest in latest })
            let existingIDs = Set(messages.map(\.id))
            let freshOlder = renderedAll.filter { !existingIDs.contains($0.id) }
            if !freshBackendOlder.isEmpty {
                reconcileUserQuestions(from: freshOlder, authoritative: freshOlder, replace: false)
                let updatedExisting = messages.map {
                    Self.reconcilingToolCalls(in: $0, with: renderedByID[$0.id])
                }
                messages = freshOlder + updatedExisting
            }
            let updatedGrouped = groupedMessages
            let windowSize = min(Self.displayedMessageWindowCount, updatedGrouped.count)
            let maxOffset = max(0, updatedGrouped.count - windowSize)
            if let anchorID,
               let anchorIndex = updatedGrouped.firstIndex(where: { $0.id == anchorID }),
               anchorIndex > updatedGrouped.startIndex
            {
                displayedMessageNewerOffset = min(updatedGrouped.count - anchorIndex, maxOffset)
            } else {
                showEarlierMessages()
            }
        } catch {
            guard self.conversationID == id, self.messageLoadEpoch == epoch else {
                return
            }
            if localEarlierCount > 0 {
                showEarlierMessages()
            }
            handleUserReadFailure(
                operation: .messagesLoad,
                reason: .messagesLoad,
                conversationID: id,
                error: error
            )
            errorReporter.report(error, component: "Chat.messages.loadEarlier")
        }
    }

    /// Reveal a newer page after the user has paged backward through history.
    func showNewerMessages() {
        displayedMessageNewerOffset = max(0, displayedMessageNewerOffset - Self.displayedMessagePageSize)
    }

    private func visibleGroupedMessageRange(in grouped: [ChatMessage]) -> Range<[ChatMessage].Index> {
        guard !grouped.isEmpty else {
            return grouped.startIndex..<grouped.endIndex
        }

        let windowSize = min(Self.displayedMessageWindowCount, grouped.count)
        let maxOffset = max(0, grouped.count - windowSize)
        let newerOffset = min(displayedMessageNewerOffset, maxOffset)
        let end = grouped.index(grouped.endIndex, offsetBy: -newerOffset)
        let start = grouped.index(end, offsetBy: -windowSize)
        return start..<end
    }

    func appendMessagePreservingPagedBackWindow(_ message: ChatMessage) {
        let oldGroupedCount = groupedCountForPagedBackPreservation()
        messages.append(message)
        preservePagedBackWindowAfterGroupedCountChange(from: oldGroupedCount)
    }

    private func insertMessagePreservingPagedBackWindow(_ message: ChatMessage, at index: Int) {
        let oldGroupedCount = groupedCountForPagedBackPreservation()
        messages.insert(message, at: index)
        preservePagedBackWindowAfterGroupedCountChange(from: oldGroupedCount)
    }

    private func replaceMessagesPreservingPagedBackWindow(_ newMessages: [ChatMessage]) {
        let oldGroupedCount = groupedCountForPagedBackPreservation()
        messages = newMessages
        preservePagedBackWindowAfterGroupedCountChange(from: oldGroupedCount)
    }

    private func groupedCountForPagedBackPreservation() -> Int? {
        guard displayedMessageNewerOffset > 0 else {
            return nil
        }
        return groupedMessages.count
    }

    private func preservePagedBackWindowAfterGroupedCountChange(from oldGroupedCount: Int?) {
        guard let oldGroupedCount else {
            return
        }

        let newGroupedCount = groupedMessages.count
        let appendedGroupedCount = max(0, newGroupedCount - oldGroupedCount)
        let windowSize = min(Self.displayedMessageWindowCount, newGroupedCount)
        let maxOffset = max(0, newGroupedCount - windowSize)
        displayedMessageNewerOffset = min(displayedMessageNewerOffset + appendedGroupedCount, maxOffset)
    }

    /// Bumped when the user takes an action that should scroll the thread to the
    /// newest message unconditionally (currently: sending a message). The chat
    /// view observes it as `StickyBottomScroll.forceFollowTrigger`.
    ///
    /// This is separate from the near-bottom auto-follow gate: a passive arrival
    /// (streamed reply, tool step, message synced from another device) only
    /// follows when the user is near the bottom, so a reply landing while they
    /// have scrolled up to read history never yanks them — the yank is also a
    /// layout-watchdog hazard, forcing the message stack into a non-settling
    /// bottom-anchored re-measure (0x8BADF00D,
    /// scratch/FamilyAssistant-2026-07-07-090155.ips). A local send, by contrast,
    /// must always pin to the bottom, and that intent is an event — it can't be
    /// inferred from the last bubble, which is the assistant loading placeholder
    /// right after a send. See docs/design/ios-chat-layout-watchdog-crash.md.
    private(set) var scrollToLatestRequestID = 0

    /// Request an unconditional scroll to the newest message on the next render.
    private func requestScrollToLatest() {
        displayedMessageNewerOffset = 0
        scrollToLatestRequestID += 1
    }

    /// Collapse the tool calls an agentic turn made across several backend
    /// assistant messages into a single bubble, so the thread shows one tool
    /// group per turn rather than one collapsible box per backend message. This
    /// mirrors the web client, where all of a turn's tool calls share one group.
    ///
    /// Consecutive assistant messages that each carry tool calls are merged.
    /// Assistant messages without tool calls (such as the final text answer),
    /// user/system messages, and errors are never merged and act as boundaries,
    /// matching the web behaviour where intervening text breaks a tool group.
    nonisolated static func groupToolCallTurns(_ messages: [ChatMessage]) -> [ChatMessage] {
        var grouped: [ChatMessage] = []
        for message in messages {
            if isToolGroupMember(message),
               let last = grouped.last,
               isToolGroupMember(last) {
                grouped[grouped.count - 1] = merging(last, with: message)
            } else {
                grouped.append(message)
            }
        }
        // When a turn's closing assistant bubble already carries an attachment,
        // suppress hoisting that same attachment from earlier tool-call bubbles
        // of the same turn so it renders once (on the closing reply).
        var ownAttachmentKeysByTurn: [String: Set<String>] = [:]
        for index in grouped.indices.reversed() {
            let message = grouped[index]
            guard message.role == .assistant, let turnID = message.turnID else {
                continue
            }
            if !message.toolCalls.isEmpty,
               let laterKeys = ownAttachmentKeysByTurn[turnID],
               !laterKeys.isEmpty {
                grouped[index].suppressedHoistedAttachmentKeys = laterKeys
            }
            if !message.attachments.isEmpty {
                ownAttachmentKeysByTurn[turnID, default: []].formUnion(
                    message.attachments.map(\.dedupeKey)
                )
            }
        }
        return grouped
    }

    private nonisolated static func isToolGroupMember(_ message: ChatMessage) -> Bool {
        message.role == .assistant && !message.toolCalls.isEmpty && message.errorTraceback == nil
    }

    private nonisolated static func merging(_ base: ChatMessage, with next: ChatMessage) -> ChatMessage {
        var result = base
        let separator = "\n\n"
        result.text = [base.text, next.text].filter { !$0.isEmpty }.joined(separator: separator)
        // Keep each call where it happened: the base's calls after the base's
        // text, the next step's calls after the next step's text.
        let baseLength = base.text.utf16.count
        let nextStart = base.text.isEmpty || next.text.isEmpty
            ? baseLength
            : baseLength + separator.utf16.count
        result.toolCalls = base.toolCalls.map { call in
            var call = call
            call.textOffset = call.textOffset ?? baseLength
            return call
        } + next.toolCalls.map { call in
            var call = call
            call.textOffset = nextStart + (call.textOffset ?? next.text.utf16.count)
            return call
        }
        result.attachments.append(contentsOf: next.attachments)
        // The grouped bubble represents the whole turn, so date it by its newest
        // folded-in step.
        result.createdAt = max(base.createdAt, next.createdAt)
        result.isLoading = base.isLoading || next.isLoading
        if next.status == .failed {
            result.status = .failed
        }
        return result
    }

    nonisolated private static func metadataAttachments(from metadata: [String: JSONValue]?) -> [ChatAttachment]? {
        guard let attachmentsValue = metadata?["attachments"],
              case .array(let values) = attachmentsValue
        else {
            return nil
        }
        return values.compactMap { value in
            guard let data = value.jsonString.data(using: .utf8),
                  let backend = try? JSONDecoder.chatDecoder.decode(ChatBackendAttachment.self, from: data)
            else {
                return nil
            }
            return backend.chatAttachment
        }
    }
}

// MARK: - SyncStreamDelegate

/// The coordinator owns the follow/activity `Task`s and their reconnect loops;
/// this conformance keeps every per-event application here. Each callback carries
/// the per-channel generation that owned the attempt, and events from a superseded
/// generation are dropped (`syncCoordinator.isCurrentFollow`/`isCurrentActivity`).
extension ChatViewModel: SyncStreamDelegate {
    func currentConversationID() -> String? {
        opensGeneratedLaunchDraft ? nil : conversationID
    }

    func shouldRunFollowStream() -> Bool {
        !isCoveredByPushedConversation
    }

    func openFollowStream(
        conversationID: String,
        generation _: Int
    ) async throws -> AsyncThrowingStream<ChatStreamEvent, Error> {
        // Re-read the cursor at each connect: `ackSeq` marks everything applied as
        // delivered (push suppression); `fromSeq` resumes the replay just past it
        // so a mid-turn reconnect doesn't skip frames produced during the drop. A
        // prior 410 cleared the cursor, so this tails the head until a fresh frame
        // advances it (no re-request of the gone seq).
        try await apiClient.connectEvents(
            conversationID: conversationID,
            fromSeq: followResumeFromSeq(),
            ackSeq: highestAppliedSeq ?? -1
            // No `event_types` filter: the always-on follow stream carries token
            // frames too, so a turn started elsewhere (or after our own send task
            // gave up) streams live into a bubble via `handleLiveEvent`.
        )
    }

    func followStreamDidConnect(conversationID: String, generation: Int) async {
        guard syncCoordinator.isCurrentFollow(generation) else {
            return
        }
        await handleLiveReconnect(conversationID: conversationID)
    }

    func handleFollowEvent(
        _ event: ChatStreamEvent,
        conversationID: String,
        generation: Int
    ) async -> Bool {
        guard syncCoordinator.isCurrentFollow(generation) else {
            // A superseded generation's event: drop it (don't apply, don't stop
            // the loop — the loop is already being torn down by cancellation).
            return true
        }
        return await handleLiveEvent(event, conversationID: conversationID, client: apiClient)
    }

    func followBufferRotated(generation: Int) {
        guard syncCoordinator.isCurrentFollow(generation) else {
            return
        }
        markFollowBufferRotated()
    }

    func reportFollowStreamDrop(conversationID: String, error: Error?, generation: Int) {
        guard syncCoordinator.isCurrentFollow(generation) else {
            return
        }
        reportLiveStreamDrop(conversationID: conversationID, error: error)
    }

    func shouldSurfaceFollowDrop() -> Bool {
        // Suppression parity with the former `markLiveUpdatesDisconnectedIfActive`:
        // a drop while a send is actively streaming is not a user-visible
        // disconnect (the send path owns the live connection then and resumes the
        // turn across drops on its own — see `runSendTurn`).
        !isSendActivelyStreaming
    }

    func catchUpFollowHistory(conversationID: String, generation: Int) async {
        guard syncCoordinator.isCurrentFollow(generation) else {
            return
        }
        await catchUpPersistedHistory(conversationID: conversationID)
    }

    func openActivityStream(
        generation _: Int
    ) async throws -> AsyncThrowingStream<ChatActivityStreamEvent, Error> {
        try await apiClient.connectActivityStream()
    }

    func activityStreamDidSignal(generation: Int) async {
        guard syncCoordinator.isCurrentActivity(generation) else {
            return
        }
        // Advisory (§4.5): an activity-ping-triggered list refresh is background
        // reconciliation, never user-initiated, so its failure must not modal — it
        // feeds the advisory-health classifier instead. This is also what makes a
        // buffered resync drain silent (finding 10): the drain routes through this
        // same handler.
        await refreshRecentConversations()
        await (onRecentListRefresh ?? onListRefresh)?()
    }

    func presentFollowStreamAuthWall(_ error: Error, generation: Int) {
        guard syncCoordinator.isCurrentFollow(generation) else {
            return
        }
        presentAuthWall(error)
    }

    func presentActivityStreamAuthWall(_ error: Error, generation: Int) {
        guard syncCoordinator.isCurrentActivity(generation) else {
            return
        }
        presentAuthWall(error)
    }

    func runCoalescedResync(reason: SyncCoordinator.RestartReason) {
        // Reachability recovery routes through the SAME coalesced resync foreground
        // uses (§4.4). `request()` joins any in-flight resync, so a burst of
        // recovery hints does the snapshot work once.
        syncCoordinator.prepareResync(reason: reason)
        resyncOrchestrator.request(trigger: reason)
    }
}

// MARK: - ResyncHost

/// The foreground resync's app-side steps. Every apply guards on the coordinator's
/// per-channel `resyncFollowGeneration`/`resyncActivityGeneration` and
/// `resyncSelectedConversationID` so a snapshot captured before a background bump
/// or a conversation switch is discarded.
extension ChatViewModel: ResyncHost {
    var resyncFollowGeneration: Int {
        syncCoordinator.followGeneration
    }

    var resyncActivityGeneration: Int {
        syncCoordinator.activityGeneration
    }

    var resyncSelectedConversationID: String? {
        // Mirror `currentConversationID()` and skip Home's own message snapshot
        // while a pushed conversation covers Home.
        (opensGeneratedLaunchDraft || isCoveredByPushedConversation) ? nil : conversationID
    }

    var resyncIncludesListSnapshot: Bool {
        role != .pushed
    }

    func awaitStreamTermination() async {
        // Forward to the coordinator, which owns the follow/activity tasks: cancel
        // and await them (bounded) so the old consumer is gone before the resync
        // establishes fresh streams (§4.3).
        await syncCoordinator.awaitStreamTermination()
    }

    func gateAuthIfNeeded(generation _: Int) async throws {
        // Reuse the existing single-flight near-expiry refresh: concurrent callers
        // (resync, in-flight requests) coalesce onto one refresh Task. A rejection
        // throws `AuthError.authRejected` after the auth layer latches
        // `authRequired`, which the orchestrator turns into a clean abort.
        try await authManager.refreshIfNeeded()
    }

    func presentResyncAuthWall(_ error: AuthError) {
        presentAuthWall(error)
    }

    private func presentAuthWall(_ error: Error) {
        let message = inlineMessage(for: .authWall, error: error)
        conversationsRefreshFailed = true
        conversationsRefreshFailureMessage = message
        presentInlineThreadFeedback(
            message,
            reason: .authWall,
            operation: .conversationsRefresh
        )
    }

    func applyListSnapshot() async -> Bool {
        // Advisory (§4.4 step 4): a failed resume-time snapshot degrades from
        // per-channel health and breadcrumbs, but must never modal.
        let refreshed = await refreshConversations()
        await onListRefresh?()
        return refreshed
    }

    func applyMessagesSnapshot(conversationID: String) async {
        // A send actively streaming owns its own rendering and reconciles its
        // history when the turn finishes; merging a persisted delta here would drop
        // its optimistic `local_` assistant placeholder (mergeNewMessages filters
        // out `local_` rows) and strand the in-flight tokens still targeting it.
        // This completes the passive-resync guard the other steps already apply
        // (reconcileSuspendedSession, handleFollowEvent, shouldSurfaceFollowDrop all
        // no-op while `isSendActivelyStreaming`); a foregrounded reachability/auth
        // recovery is the path that would otherwise reach this mid-send.
        guard !isSendActivelyStreaming, !isCoveredByPushedConversation else {
            return
        }
        await mergeNewMessages(conversationID: conversationID, userInitiated: false)
    }

    func restartStreams() {
        // Target the CURRENT selection at handover time, not the coordinator's
        // possibly-stale `followConversationID` (which only advances when
        // `startLiveEvents` runs, lagging a mid-resync selection switch). Reopening
        // the old conversation's follow stream here would strand the new thread.
        syncCoordinator.runResync()
    }

    func resyncPhaseDidStart() {
        syncCoordinator.apply(.syncStarted)
    }

    func resyncPhaseDidFinish() {
        syncCoordinator.apply(.syncFinished)
    }
}

/// Profile metadata seeded from Home into a newly pushed conversation model.
struct SeededChatProfiles: Equatable {
    let profiles: [ChatProfile]
    let defaultProfileID: String
    let householdContextProfileIDs: Set<String>?
}

/// A composer's contents, handed between models.
struct ChatDraft: Equatable {
    var text: String
    var attachments: [ChatAttachment]
}

/// What the composer held when the user left a conversation.
private struct ConversationDraft {
    var text: String
    var attachments: [ChatAttachment]
}

/// Per-subscription stream telemetry, accumulated while consuming a turn's SSE
/// events so a drop breadcrumb can report what had been seen before the stream
/// ended — notably whether a tool call had already arrived (the reported failure
/// mode) and how long the stream had been quiet before it died.
private struct ChatStreamDiagnostics {
    var connectedAt: Date?
    var lastEventAt: Date?
    var eventCount = 0
    var sawToolCall = false
    var lastEventType: ChatStreamEventType?
    var lastSeq: Int?
}
