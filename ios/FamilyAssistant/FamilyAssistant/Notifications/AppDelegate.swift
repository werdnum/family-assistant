import CarPlay
import Intents
import UIKit
import UserNotifications

final class AppDelegate: NSObject, UIApplicationDelegate, UNUserNotificationCenterDelegate {
    weak var notificationManager: NotificationManager?

    func application(
        _ application: UIApplication,
        didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]? = nil
    ) -> Bool {
        let center = UNUserNotificationCenter.current()
        center.delegate = self
        NotificationManager.registerNotificationCategories()
        if let shortcutItem = launchOptions?[.shortcutItem] as? UIApplicationShortcutItem {
            return HomeScreenShortcutRouter.handle(shortcutItem)
        }
        return true
    }

    func application(
        _ application: UIApplication,
        configurationForConnecting connectingSceneSession: UISceneSession,
        options: UIScene.ConnectionOptions
    ) -> UISceneConfiguration {
        if connectingSceneSession.role == .carTemplateApplication {
            let configuration = UISceneConfiguration(
                name: "CarPlay",
                sessionRole: connectingSceneSession.role
            )
            configuration.sceneClass = CPTemplateApplicationScene.self
            configuration.delegateClass = CarPlaySceneDelegate.self
            return configuration
        }
        let configuration = UISceneConfiguration(
            name: connectingSceneSession.configuration.name,
            sessionRole: connectingSceneSession.role
        )
        configuration.delegateClass = HomeScreenShortcutSceneDelegate.self
        return configuration
    }

    func application(
        _ application: UIApplication,
        performActionFor shortcutItem: UIApplicationShortcutItem,
        completionHandler: @escaping (Bool) -> Void
    ) {
        completionHandler(HomeScreenShortcutRouter.handle(shortcutItem))
    }

    /// The cold and locked path for a Siri start-call intent: the system can
    /// launch the app into the background to deliver it, so this must not
    /// assume a scene exists.
    func application(
        _ application: UIApplication,
        continue userActivity: NSUserActivity,
        restorationHandler: @escaping ([UIUserActivityRestoring]?) -> Void
    ) -> Bool {
        HomeScreenShortcutSceneDelegate.forwardUserActivities([userActivity], from: .appDelegateContinue)
    }

    func application(
        _ application: UIApplication,
        didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data
    ) {
        Task { @MainActor in
            notificationManager?.handleAPNsRegistration(deviceToken: deviceToken)
        }
    }

    func application(
        _ application: UIApplication,
        didFailToRegisterForRemoteNotificationsWithError error: Error
    ) {
        Task { @MainActor in
            notificationManager?.handleAPNsRegistrationFailure(error)
        }
    }

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification
    ) async -> UNNotificationPresentationOptions {
        let userInfo = notification.request.content.userInfo
        await MainActor.run {
            notificationManager?.handleForegroundPushPresentation(
                userInfo: userInfo,
                deliveredAt: notification.date
            )
        }
        return [.banner, .list, .sound, .badge]
    }

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse
    ) async {
        // On a cold background launch (e.g. answering from a lock-screen notification
        // while the app is terminated), SwiftUI's .onAppear may not have mounted yet.
        // Fall back to a fresh NotificationManager which reads credentials from Keychain,
        // and await the submission so iOS holds the background execution window open.
        let manager = await MainActor.run {
            self.notificationManager ?? NotificationManager()
        }
        await manager.handleNotificationResponse(response)
    }
}

/// Which system hook delivered a user activity.
///
/// The hooks differ in what they imply — a scene already connected, a scene
/// connecting, or no scene at all — and a request delivered through none of
/// them is a request delivered through a hook this app does not implement. The
/// name is carried into the breadcrumb so the arrival says which it was.
enum UserActivityDelivery: String {
    /// `scene(_:continue:)`, with a scene already connected.
    case sceneContinue = "scene_continue"
    /// `scene(_:willConnectTo:options:)`, delivered with the scene's own
    /// connection options.
    case sceneWillConnect = "scene_will_connect"
    /// `application(_:continue:restorationHandler:)` — the cold and locked path,
    /// where the app may have been launched into the background with no scene.
    case appDelegateContinue = "app_delegate_continue"
}

/// Installed via `UISceneConfiguration.delegateClass`, which replaces SwiftUI's
/// internal scene delegate. That internal delegate is what feeds `.onOpenURL`,
/// so this class must forward every URL-open event (Universal Links,
/// custom-scheme deep links, and file "Open in Family Assistant" hand-offs)
/// into `OpenURLCenter`, from which `FamilyAssistantApp` dispatches them.
/// Dropping any hook silently breaks an external URL delivery path.
final class HomeScreenShortcutSceneDelegate: NSObject, UIWindowSceneDelegate {
    func scene(
        _ scene: UIScene,
        willConnectTo session: UISceneSession,
        options connectionOptions: UIScene.ConnectionOptions
    ) {
        if let shortcutItem = connectionOptions.shortcutItem {
            _ = HomeScreenShortcutRouter.handle(shortcutItem)
        }
        Self.forwardOpenedURLs(connectionOptions.urlContexts)
        Self.forwardUserActivities(Array(connectionOptions.userActivities), from: .sceneWillConnect)
    }

    func windowScene(
        _ windowScene: UIWindowScene,
        performActionFor shortcutItem: UIApplicationShortcutItem,
        completionHandler: @escaping (Bool) -> Void
    ) {
        completionHandler(HomeScreenShortcutRouter.handle(shortcutItem))
    }

    func scene(_ scene: UIScene, openURLContexts URLContexts: Set<UIOpenURLContext>) {
        Self.forwardOpenedURLs(URLContexts)
    }

    func scene(_ scene: UIScene, continue userActivity: NSUserActivity) {
        Self.forwardUserActivities([userActivity], from: .sceneContinue)
    }

    private static func forwardOpenedURLs(_ contexts: Set<UIOpenURLContext>) {
        forwardOpenedURLs(contexts.map(\.url))
    }

    /// Routes each activity to the buffer that owns it: Universal Links to
    /// `OpenURLCenter`, Siri's start-call intent to `VoiceCallRequestCenter`.
    /// Returns whether any activity was recognized, so a start-call intent
    /// addressed to somebody else is reported back as unhandled rather than
    /// answered with an assistant call.
    ///
    /// Every activity is recorded on arrival, before anything about it is
    /// judged. What the call path most needs to tell apart is an activity that
    /// never came from one that came under a type or a payload we did not
    /// expect, and only a record made before the match can do that.
    @discardableResult
    static func forwardUserActivities(
        _ activities: [NSUserActivity],
        from delivery: UserActivityDelivery,
        telemetry: VoiceCallTelemetryRecording = VoiceCallTelemetry.shared
    ) -> Bool {
        var webpageURLs: [URL] = []
        var startCallRequests = 0
        for activity in activities {
            let intent = activity.interaction?.intent
            telemetry.record(
                "iOS received a user activity",
                component: VoiceCallTelemetryComponent.activity,
                extraData: [
                    "activity_type": activity.activityType,
                    "delivery": delivery.rawValue,
                    "has_interaction": String(activity.interaction != nil),
                    "has_start_call_intent": String(intent is INStartCallIntent),
                    "intent_type": intent.map { String(describing: type(of: $0)) } ?? "none",
                ]
            )

            if let destination = AssistantCallHandle.startCallDestination(in: activity) {
                telemetry.record(
                    "iOS resolved a start-call destination",
                    component: VoiceCallTelemetryComponent.destination,
                    extraData: [
                        "decision": destination.telemetryName,
                        "contact_count": String((intent as? INStartCallIntent)?.contacts?.count ?? 0),
                        "delivery": delivery.rawValue,
                    ]
                )
                if destination.isAddressedToAssistant {
                    startCallRequests += 1
                }
            } else if activity.activityType == NSUserActivityTypeBrowsingWeb,
                      let url = activity.webpageURL {
                webpageURLs.append(url)
            }
        }

        forwardOpenedURLs(webpageURLs)
        if startCallRequests > 0 {
            onMainActor {
                for _ in 0 ..< startCallRequests {
                    VoiceCallRequestCenter.shared.receiveStartCallRequest()
                }
            }
        }
        return !webpageURLs.isEmpty || startCallRequests > 0
    }

    static func forwardOpenedURLs(_ urls: [URL]) {
        guard !urls.isEmpty else { return }
        onMainActor {
            OpenURLCenter.shared.receive(urls)
        }
    }

    /// Delivery hooks run on the main thread, but the application-delegate
    /// launch path can reach here before the main actor is the current
    /// executor, so hop when it is not.
    private static func onMainActor(_ work: @escaping @MainActor () -> Void) {
        if Thread.isMainThread {
            MainActor.assumeIsolated {
                work()
            }
        } else {
            Task { @MainActor in
                work()
            }
        }
    }
}

enum HomeScreenShortcutRouter {
    static let newChatType = "com.familyassistant.app.new-chat"
    static let voiceType = "com.familyassistant.app.voice"

    static func handle(_ shortcutItem: UIApplicationShortcutItem) -> Bool {
        let action: @MainActor () -> Void
        switch shortcutItem.type {
        case newChatType:
            action = { IntentNavigationCenter.shared.requestNewChat() }
        case voiceType:
            action = { IntentNavigationCenter.shared.requestVoice() }
        default:
            return false
        }

        if Thread.isMainThread {
            MainActor.assumeIsolated {
                action()
            }
        } else {
            Task { @MainActor in
                action()
            }
        }
        return true
    }
}
