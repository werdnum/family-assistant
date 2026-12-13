import Foundation
import Observation
import os
import UIKit
@preconcurrency import UserNotifications

@MainActor
@Observable
final class NotificationManager {
    enum RegistrationState: String {
        case disabled
        case registering
        case registered
        case failed
    }

    var authorizationStatus: UNAuthorizationStatus = .notDetermined
    var registrationState: RegistrationState = .disabled
    var notificationsEnabled: Bool {
        didSet {
            UserDefaults.standard.set(notificationsEnabled, forKey: Keys.notificationsEnabled)
        }
    }
    var errorMessage: String?
    var pendingNavigationPath: String?
    var pendingConfirmationModal: PendingConfirmationModal?
    var pendingQuestionModal: PendingQuestionModal?
    // A push that arrived while the app is foregrounded. Mirrors
    // `pendingNavigationPath`: an @Observable hint `ContentView` observes and hands
    // to the chat view model for a targeted conversation + list refresh (§4.6).
    // Carries a fresh id so a repeat push for the same conversation still fires the
    // `onChange`.
    var pendingPushHint: PushHint?

    @ObservationIgnored private weak var authManager: AuthManager?
    @ObservationIgnored private let pushGapTracker: PushGapTracker
    @ObservationIgnored private let logger = Logger(
        subsystem: "com.familyassistant.app",
        category: "notifications"
    )

    private enum Keys {
        static let notificationsEnabled = "fa_notifications_enabled"
        static let deviceToken = "fa_apns_device_token"
        static let installationID = "fa_installation_id"
    }

    private enum Actions {
        static let approve = NotificationActionID.approve
        static let deny = NotificationActionID.deny
    }

    private enum Categories {
        static let confirmation = NotificationCategoryID.confirmation
        static let message = NotificationCategoryID.message
        static let question = NotificationCategoryID.question
    }

    init(pushGapTracker: PushGapTracker = .shared) {
        self.pushGapTracker = pushGapTracker
        notificationsEnabled = UserDefaults.standard.bool(forKey: Keys.notificationsEnabled)
        registrationState = notificationsEnabled ? .registering : .disabled
        #if DEBUG
        pendingNavigationPath = UITestConfiguration.initialNavigationPath
        #endif
    }

    static func registerNotificationCategories() {
        let center = UNUserNotificationCenter.current()
        let baseline = NotificationActionBuilder.staticCategories()
        center.getNotificationCategories { existing in
            let dynamicExisting = existing.filter {
                NotificationCategoryID.isDynamicCategory($0.identifier)
            }
            center.setNotificationCategories(baseline.union(dynamicExisting))
        }
    }

    func bind(authManager: AuthManager) {
        self.authManager = authManager
    }

    func refreshAuthorizationStatus() async {
        let settings = await UNUserNotificationCenter.current().notificationSettings()
        authorizationStatus = settings.authorizationStatus
        if authorizationStatus == .denied {
            registrationState = .failed
        } else if !notificationsEnabled {
            registrationState = .disabled
        }
    }

    func syncRegistrationIfNeeded() async {
        await refreshAuthorizationStatus()
        guard notificationsEnabled else {
            registrationState = .disabled
            return
        }
        guard canRegisterForRemoteNotifications else {
            return
        }

        registrationState = .registering
        UIApplication.shared.registerForRemoteNotifications()

        if let token = storedDeviceToken {
            await syncDeviceTokenWithServer(token)
        }
    }

    func enableNotifications(authManager: AuthManager) async {
        bind(authManager: authManager)
        notificationsEnabled = true
        errorMessage = nil
        registrationState = .registering

        do {
            let granted = try await UNUserNotificationCenter.current().requestAuthorization(
                options: [.alert, .badge, .sound]
            )
            await refreshAuthorizationStatus()
            guard granted else {
                notificationsEnabled = false
                registrationState = .failed
                errorMessage = "Notification permission was not granted."
                return
            }
            UIApplication.shared.registerForRemoteNotifications()
            if let token = storedDeviceToken {
                await syncDeviceTokenWithServer(token)
            }
        } catch {
            notificationsEnabled = false
            registrationState = .failed
            errorMessage = error.localizedDescription
            ErrorReporter.shared.report(error, component: "Notifications.enable")
        }
    }

    func disableNotifications(authManager: AuthManager) async {
        bind(authManager: authManager)
        notificationsEnabled = false
        registrationState = .disabled
        errorMessage = nil
        UIApplication.shared.unregisterForRemoteNotifications()

        if let token = storedDeviceToken {
            do {
                try await unregisterDeviceTokenFromServer(token)
            } catch {
                logger.warning(
                    "Failed to unregister APNs token: \(error.localizedDescription, privacy: .public)"
                )
                errorMessage = "Notifications were disabled locally, but the server could not be updated."
                ErrorReporter.shared.report(error, component: "Notifications.disable")
            }
        }

        storedDeviceToken = nil
    }

    func openSystemNotificationSettings() {
        guard let url = URL(string: UIApplication.openSettingsURLString) else { return }
        UIApplication.shared.open(url)
    }

    func handleAPNsRegistration(deviceToken: Data) {
        let token = deviceToken.map { String(format: "%02.2hhx", $0) }.joined()
        storedDeviceToken = token
        guard notificationsEnabled else { return }

        Task {
            await syncDeviceTokenWithServer(token)
        }
    }

    func handleAPNsRegistrationFailure(_ error: Error) {
        registrationState = .failed
        errorMessage = error.localizedDescription
        ErrorReporter.shared.report(error, component: "Notifications.apnsRegistration")
        logger.error("APNs registration failed: \(error.localizedDescription, privacy: .public)")
    }

    /// Publish a foreground push hint from `AppDelegate`'s `willPresent`. The OS
    /// still presents the banner; this only mirrors the payload's `conversation_id`
    /// into an @Observable value so the chat view model can do a targeted refresh
    /// (§4.6). Silent-push/background refresh stays out of scope (§4.8).
    func handleForegroundPushPresentation(userInfo: [AnyHashable: Any], deliveredAt: Date = Date()) {
        pendingPushHint = PushHint(conversationID: stringValue(userInfo["conversation_id"]))
        if let turnID = stringValue(userInfo["turn_id"]) {
            pushGapTracker.pushDelivered(turnID: turnID, deliveredAt: deliveredAt, delivery: .foreground)
        }
    }

    func clearPendingPushHint() {
        pendingPushHint = nil
    }

    func handleNotificationResponse(_ response: UNNotificationResponse) async {
        let content = response.notification.request.content
        if response.actionIdentifier == UNNotificationDefaultActionIdentifier,
           let turnID = stringValue(content.userInfo["turn_id"])
        {
            pushGapTracker.pushDelivered(
                turnID: turnID,
                deliveredAt: response.notification.date,
                delivery: .tapped
            )
        }
        let userText = (response as? UNTextInputNotificationResponse)?.userText
        await handleNotificationActionAsync(
            actionIdentifier: response.actionIdentifier,
            categoryIdentifier: content.categoryIdentifier,
            title: content.title,
            body: content.body,
            userInfo: content.userInfo,
            userText: userText
        )
    }

    /// Synchronous convenience entry point for tests and non-async callers.
    func handleNotificationAction(
        actionIdentifier: String,
        categoryIdentifier: String,
        title: String,
        body: String,
        userInfo: [AnyHashable: Any],
        userText: String? = nil
    ) {
        if let backgroundWork = routeNotificationAction(
            actionIdentifier: actionIdentifier,
            categoryIdentifier: categoryIdentifier,
            title: title,
            body: body,
            userInfo: userInfo,
            userText: userText
        ) {
            Task {
                await backgroundWork()
            }
        }
    }

    /// Async entry point used by `AppDelegate.userNotificationCenter(_:didReceive:) async`
    /// so iOS holds the background execution window open until background submissions complete.
    func handleNotificationActionAsync(
        actionIdentifier: String,
        categoryIdentifier: String,
        title: String,
        body: String,
        userInfo: [AnyHashable: Any],
        userText: String? = nil
    ) async {
        if let backgroundWork = routeNotificationAction(
            actionIdentifier: actionIdentifier,
            categoryIdentifier: categoryIdentifier,
            title: title,
            body: body,
            userInfo: userInfo,
            userText: userText
        ) {
            await backgroundWork()
        }
    }

    private func routeNotificationAction(
        actionIdentifier: String,
        categoryIdentifier: String,
        title: String,
        body: String,
        userInfo: [AnyHashable: Any],
        userText: String?
    ) -> (() async -> Void)? {
        switch actionIdentifier {
        case Actions.approve:
            return { await self.performConfirmationSubmission(from: userInfo, approved: true) }
        case Actions.deny:
            return { await self.performConfirmationSubmission(from: userInfo, approved: false) }
        case UNNotificationDefaultActionIdentifier:
            if categoryIdentifier == Categories.confirmation,
               let requestID = stringValue(userInfo["request_id"])
            {
                pendingConfirmationModal = PendingConfirmationModal(
                    requestID: requestID,
                    conversationID: stringValue(userInfo["conversation_id"]),
                    title: title,
                    body: body
                )
            } else if NotificationCategoryID.isQuestionCategory(categoryIdentifier),
                      let requestID = stringValue(userInfo["request_id"])
            {
                pendingQuestionModal = PendingQuestionModal(
                    requestID: requestID,
                    conversationID: stringValue(userInfo["conversation_id"]),
                    title: title,
                    body: body
                )
            } else if let actionURL = directActionURL(from: userInfo) {
                pendingNavigationPath = actionURL.absoluteString
            } else if let path = navigationPath(from: userInfo) {
                pendingNavigationPath = path
            }
            return nil
        default:
            if let parsed = NotificationActionBuilder.parseAction(
                actionIdentifier: actionIdentifier,
                userInfo: userInfo,
                userText: userText
            ) {
                return { await self.performParsedAction(parsed, userInfo: userInfo) }
            }
            return nil
        }
    }

    func handleDeepLink(_ url: URL) -> Bool {
        if let components = URLComponents(url: url, resolvingAgainstBaseURL: false),
           let path = components.queryItems?.first(where: { $0.name == "path" })?.value,
           let normalized = normalizeNavigationPath(path)
        {
            pendingNavigationPath = normalized
            return true
        }

        if url.scheme == "familyassistant", let host = url.host {
            let rawPath = "/\(host)\(url.path)"
            var components = URLComponents()
            components.path = rawPath
            // `url.query` is already percent-encoded; assigning it to `query`
            // (which expects an unencoded string) double-encodes it, turning
            // familyassistant://chat?q=fix%20this into the literal prompt
            // "fix%20this".
            components.percentEncodedQuery = url.query
            if let path = normalizeNavigationPath(components.string ?? rawPath) {
                pendingNavigationPath = path
                return true
            }
        }

        // A Universal Link carries its destination in the query too
        // (`/chat?conversation_id=…`), so keep everything but the origin.
        let isWebURL = url.scheme == "https" || url.scheme == "http"
        if let path = normalizeNavigationPath(isWebURL ? url.absoluteString : url.path) {
            pendingNavigationPath = path
            return true
        }

        return false
    }

    func clearPendingNavigationPath() {
        pendingNavigationPath = nil
    }

    func clearPendingConfirmationModal() {
        pendingConfirmationModal = nil
    }

    func clearPendingQuestionModal() {
        pendingQuestionModal = nil
    }

    var statusLabel: String {
        switch authorizationStatus {
        case .authorized, .ephemeral, .provisional:
            switch registrationState {
            case .disabled:
                return "Off"
            case .registering:
                return "Registering"
            case .registered:
                return "On"
            case .failed:
                return "Needs attention"
            }
        case .denied:
            return "Denied"
        case .notDetermined:
            return notificationsEnabled ? "Permission needed" : "Off"
        @unknown default:
            return "Unknown"
        }
    }

    private var canRegisterForRemoteNotifications: Bool {
        switch authorizationStatus {
        case .authorized, .ephemeral, .provisional:
            return true
        case .denied, .notDetermined:
            return false
        @unknown default:
            return false
        }
    }

    private var storedDeviceToken: String? {
        get {
            UserDefaults.standard.string(forKey: Keys.deviceToken)
        }
        set {
            UserDefaults.standard.set(newValue, forKey: Keys.deviceToken)
        }
    }

    private func syncDeviceTokenWithServer(_ token: String) async {
        do {
            try await registerDeviceTokenWithServer(token)
            registrationState = .registered
            errorMessage = nil
        } catch {
            registrationState = .failed
            errorMessage = error.localizedDescription
            ErrorReporter.shared.report(error, component: "Notifications.tokenSync")
            logger.warning(
                "Failed to sync APNs token: \(error.localizedDescription, privacy: .public)"
            )
        }
    }

    private func registerDeviceTokenWithServer(_ token: String) async throws {
        guard let authManager else { throw NotificationError.notAuthenticated }
        guard let baseURL = authManager.validatedServerURL() else {
            throw NotificationError.invalidServerURL
        }
        var request = try await authManager.authorizedRequest(
            url: baseURL.appendingPathComponent("api/ios/push-tokens"),
            method: "POST"
        )

        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(
            PushTokenRegistrationRequest(
                token: token,
                environment: apnsEnvironment,
                bundleID: Bundle.main.bundleIdentifier ?? "",
                installationID: installationID,
                deviceName: UIDevice.current.name
            )
        )

        try await performRequest(request)
    }

    private func unregisterDeviceTokenFromServer(_ token: String) async throws {
        guard let authManager else { throw NotificationError.notAuthenticated }
        guard let baseURL = authManager.validatedServerURL() else {
            throw NotificationError.invalidServerURL
        }
        var request = try await authManager.authorizedRequest(
            url: baseURL
                .appendingPathComponent("api/ios/push-tokens")
                .appendingPathComponent(token),
            method: "DELETE"
        )

        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        try await performRequest(request)
    }

    private func resolvedAuthManager() -> AuthManager? {
        if let authManager {
            return authManager
        }
        // Cold background launch fallback: SwiftUI's .onAppear may not have run,
        // so construct an AuthManager directly from persisted Keychain state.
        let fallback = AuthManager()
        guard fallback.isAuthenticated else {
            return nil
        }
        return fallback
    }

    private func performConfirmationSubmission(from userInfo: [AnyHashable: Any], approved: Bool) async {
        guard let requestID = stringValue(userInfo["request_id"]) else {
            if let path = navigationPath(from: userInfo) {
                pendingNavigationPath = path
            }
            return
        }

        let conversationID = stringValue(userInfo["conversation_id"])
        do {
            try await submitConfirmation(
                requestID: requestID,
                conversationID: conversationID,
                approved: approved
            )
            if let path = navigationPath(from: userInfo) {
                pendingNavigationPath = path
            }
        } catch {
            errorMessage = error.localizedDescription
            ErrorReporter.shared.report(error, component: "Notifications.confirm")
            if let path = navigationPath(from: userInfo) {
                pendingNavigationPath = path
            }
        }
    }

    private func performParsedAction(
        _ action: ParsedNotificationAction,
        userInfo: [AnyHashable: Any]
    ) async {
        do {
            guard let auth = resolvedAuthManager() else {
                throw NotificationError.notAuthenticated
            }
            let apiClient = ChatAPIClient(authManager: auth)
            switch action {
            case .questionOption(let requestID, let optionIndex, _):
                _ = try await apiClient.answerUserQuestion(
                    requestID: requestID,
                    optionIndex: optionIndex,
                    interface: "ios_notification"
                )
            case .questionReply(let requestID, let text, _):
                _ = try await apiClient.answerUserQuestion(
                    requestID: requestID,
                    freeText: text,
                    interface: "ios_notification"
                )
            case .suggestedResponse(let conversationID, let prompt),
                 .messageReply(let conversationID, let prompt):
                _ = try await apiClient.startTurn(
                    turnID: UUID().uuidString,
                    prompt: prompt,
                    conversationID: conversationID,
                    profileID: nil,
                    attachments: [],
                    modelTier: nil
                )
            }
            errorMessage = nil
        } catch {
            errorMessage = error.localizedDescription
            ErrorReporter.shared.report(error, component: "Notifications.answer")
            if let path = navigationPath(from: userInfo) {
                pendingNavigationPath = path
            }
        }
    }

    private func submitConfirmation(
        requestID: String,
        conversationID: String?,
        approved: Bool
    ) async throws {
        guard let authManager = resolvedAuthManager() else { throw NotificationError.notAuthenticated }
        guard let baseURL = authManager.validatedServerURL() else {
            throw NotificationError.invalidServerURL
        }
        var request = try await authManager.authorizedRequest(
            url: baseURL.appendingPathComponent("api/v1/chat/confirm_tool"),
            method: "POST"
        )

        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(
            ConfirmationActionRequest(
                requestID: requestID,
                approved: approved,
                conversationID: conversationID,
                approvingInterface: "ios"
            )
        )

        try await performRequest(request)
    }

    private func performRequest(_ request: URLRequest) async throws {
        let (data, response) = try await URLSession.shared.dataExpectingJSON(for: request, authWallError: NotificationError.authWall)
        guard let httpResponse = response as? HTTPURLResponse else {
            throw NotificationError.invalidResponse
        }
        try AuthWallDetection.rejectIfLikely(
            response: httpResponse,
            data: data,
            throwing: NotificationError.authWall
        )
        guard 200..<300 ~= httpResponse.statusCode else {
            let body = String(data: data, encoding: .utf8)
            throw NotificationError.server(statusCode: httpResponse.statusCode, body: body)
        }
    }

    private func navigationPath(from userInfo: [AnyHashable: Any]) -> String? {
        if let path = stringValue(userInfo["path"]), let normalized = normalizeNavigationPath(path) {
            return normalized
        }

        if let url = stringValue(userInfo["url"]),
           let normalized = normalizeNavigationPath(url)
        {
            return normalized
        }

        if let conversationID = stringValue(userInfo["conversation_id"]) {
            return "/chat?conversation_id=\(conversationID)"
        }

        return "/chat"
    }

    private func directActionURL(from userInfo: [AnyHashable: Any]) -> URL? {
        guard stringValue(userInfo["action_kind"]) == "open_url",
              let rawURL = stringValue(userInfo["action_url"]),
              let url = URL(string: rawURL),
              url.scheme == "https",
              url.host != nil,
              url.user == nil,
              url.password == nil
        else {
            return nil
        }
        return url
    }

    private func normalizeNavigationPath(_ rawValue: String) -> String? {
        if rawValue.hasPrefix("//") {
            return nil
        }

        if rawValue.hasPrefix("/") {
            return rawValue
        }

        if let url = URL(string: rawValue), url.scheme != nil {
            var components = URLComponents(url: url, resolvingAgainstBaseURL: false)
            components?.scheme = nil
            components?.host = nil
            components?.port = nil
            components?.user = nil
            components?.password = nil
            let path = components?.string ?? url.path
            return path.hasPrefix("/") ? path : "/\(path)"
        }

        return nil
    }

    private func stringValue(_ value: Any?) -> String? {
        value as? String
    }

    private var installationID: String {
        if let stored = UserDefaults.standard.string(forKey: Keys.installationID) {
            return stored
        }
        let generated = UUID().uuidString
        UserDefaults.standard.set(generated, forKey: Keys.installationID)
        return generated
    }

    private var apnsEnvironment: String {
        #if DEBUG
        "sandbox"
        #else
        "production"
        #endif
    }
}

/// A foreground push hint carrying the payload's `conversation_id`. `Identifiable`
/// with a fresh id per push so a repeat notification for the same conversation
/// still triggers the `ContentView` `onChange` that drives the targeted refresh.
struct PushHint: Identifiable, Equatable {
    let id = UUID()
    let conversationID: String?
}

private struct PushTokenRegistrationRequest: Encodable {
    let token: String
    let environment: String
    let bundleID: String
    let installationID: String
    let deviceName: String

    enum CodingKeys: String, CodingKey {
        case token
        case environment
        case bundleID = "bundle_id"
        case installationID = "installation_id"
        case deviceName = "device_name"
    }
}

private struct ConfirmationActionRequest: Encodable {
    let requestID: String
    let approved: Bool
    let conversationID: String?
    let approvingInterface: String

    enum CodingKeys: String, CodingKey {
        case requestID = "request_id"
        case approved
        case conversationID = "conversation_id"
        case approvingInterface = "approving_interface"
    }
}

private enum NotificationError: LocalizedError {
    case invalidServerURL
    case invalidResponse
    case notAuthenticated
    case authWall
    case server(statusCode: Int, body: String?)

    var errorDescription: String? {
        switch self {
        case .invalidServerURL:
            "Invalid server URL."
        case .invalidResponse:
            "The server returned an invalid response."
        case .notAuthenticated:
            "Sign in before enabling notifications."
        case .authWall:
            "Server requires sign-in or is unreachable (authentication wall detected)."
        case .server(let statusCode, let body):
            if let body, !body.isEmpty {
                "Notification server request failed with status \(statusCode): \(body)"
            } else {
                "Notification server request failed with status \(statusCode)."
            }
        }
    }
}

/// Measures how far the app lags the notification that announces a reply.
///
/// A push for a finished turn carries the turn's `turn_id`. The gap is the moment the reply
/// became visible in the app minus the moment the push was delivered: positive means the banner
/// beat the app, zero or negative means the app was already showing the reply. A tapped push also
/// records how long the reply took to appear after the tap. "Visible" means a completed assistant
/// reply for that turn is in a chat view model's messages, which is what the screen renders.
/// See docs/design/mobile-state-sync.md, "Production telemetry".
@MainActor
final class PushGapTracker {
    enum Delivery: String {
        case foreground
        case tapped
    }

    static let shared = PushGapTracker { extraData in
        ErrorReporter.shared.report(
            message: "iOS chat sync breadcrumb",
            component: "Sync.pushGap",
            errorType: .component,
            extraData: extraData,
            bypassDedupe: true
        )
    }

    /// How many trailing messages a scan inspects. A reply becomes visible at the end of the
    /// transcript, so a short tail is enough and keeps the per-change cost flat.
    static let scanDepth = 12

    private struct PendingPush {
        let deliveredAt: Date
        let delivery: Delivery
        let openedAt: Date?
    }

    private let report: ([String: String]) -> Void
    private let now: () -> Date
    private let capacity: Int
    private var visibleAt: [String: Date] = [:]
    private var visibleOrder: [String] = []
    private var pending: [String: PendingPush] = [:]
    private var reported: [String] = []

    init(
        capacity: Int = 200,
        now: @escaping () -> Date = Date.init,
        report: @escaping ([String: String]) -> Void
    ) {
        self.capacity = capacity
        self.now = now
        self.report = report
    }

    /// Record every completed assistant reply near the end of `messages` as visible.
    func noteVisibleReplies(in messages: [ChatMessage]) {
        for message in messages.suffix(Self.scanDepth)
        where message.role == .assistant
            && message.status == .complete
            && !message.isLoading
            && !message.text.isEmpty
        {
            if let turnID = message.turnID {
                replyVisible(turnID: turnID)
            }
        }
    }

    func replyVisible(turnID: String) {
        guard visibleAt[turnID] == nil else {
            return
        }
        let at = now()
        visibleAt[turnID] = at
        visibleOrder.append(turnID)
        if visibleOrder.count > capacity {
            visibleAt.removeValue(forKey: visibleOrder.removeFirst())
        }
        if let push = pending.removeValue(forKey: turnID) {
            emit(turnID: turnID, push: push, visibleAt: at)
        }
    }

    func pushDelivered(turnID: String, deliveredAt: Date, delivery: Delivery) {
        guard !reported.contains(turnID), pending[turnID] == nil else {
            return
        }
        let push = PendingPush(
            deliveredAt: deliveredAt,
            delivery: delivery,
            openedAt: delivery == .tapped ? now() : nil
        )
        if let visible = visibleAt[turnID] {
            emit(turnID: turnID, push: push, visibleAt: visible)
            return
        }
        if pending.count >= capacity, let oldest = pending.min(by: { $0.value.deliveredAt < $1.value.deliveredAt }) {
            pending.removeValue(forKey: oldest.key)
        }
        pending[turnID] = push
    }

    private func emit(turnID: String, push: PendingPush, visibleAt: Date) {
        reported.append(turnID)
        if reported.count > capacity {
            reported.removeFirst()
        }
        var extraData = [
            "turn_id": turnID,
            "delivery": push.delivery.rawValue,
            "gap_ms": Self.milliseconds(visibleAt.timeIntervalSince(push.deliveredAt)),
        ]
        if let openedAt = push.openedAt {
            extraData["open_to_visible_ms"] = Self.milliseconds(max(0, visibleAt.timeIntervalSince(openedAt)))
        }
        report(extraData)
    }

    private static func milliseconds(_ interval: TimeInterval) -> String {
        String(Int((interval * 1000).rounded()))
    }
}
