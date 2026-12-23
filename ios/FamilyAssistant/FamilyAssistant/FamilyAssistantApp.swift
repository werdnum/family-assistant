import SwiftUI
import UIKit

@main
struct FamilyAssistantApp: App {
    @UIApplicationDelegateAdaptor(AppDelegate.self) private var appDelegate
    @State private var authManager: AuthManager
    @State private var notificationManager: NotificationManager
    @State private var watchAuthentication: WatchAuthentication
    @State private var sharedAttachmentInbox = SharedAttachmentInbox()
    @State private var voiceCallStarter: VoiceCallStarter
    @State private var carPlayCoordinator: CarPlayVoiceCoordinator
    @State private var callDonor = AssistantCallDonor()

    init() {
        #if DEBUG
        UITestConfiguration.applyIfNeeded()
        let authManager = UITestConfiguration.isEnabled
            ? AuthManager(websiteDataCleaner: {})
            : AuthManager()
        #else
        let authManager = AuthManager()
        #endif
        _authManager = State(initialValue: authManager)
        _watchAuthentication = State(initialValue: WatchAuthentication(auth: authManager))
        _notificationManager = State(initialValue: NotificationManager())

        ErrorReporter.shared.configure(
            baseURLProvider: { [weak authManager] in authManager?.validatedServerURL() },
            authTokenProvider: { [weak authManager] in
                try await authManager?.validAccessTokenIfPresent()
            }
        )
        ErrorReporter.shared.installGlobalHandlers()
        #if DEBUG
        if !UITestConfiguration.isHostingUnitTests {
            SendOutbox.shared.start(authManager: authManager)
        }
        #else
        SendOutbox.shared.start(authManager: authManager)
        #endif

        // Siri's start-call intent is delivered before any scene connects, and
        // on a background launch from a locked phone no scene connects at all,
        // so the thing that turns a request into a call is installed here
        // rather than driven from the view layer. It reaches the view layer
        // through the environment, because the Voice tab has to know whether a
        // call already owns the audio session.
        let voiceCallStarter = VoiceCallStarter(authManager: authManager)
        let carPlayCoordinator = CarPlayVoiceCoordinator.system(
            authManager: authManager,
            voiceCallStarter: voiceCallStarter
        )
        voiceCallStarter.onBeforeStartCall = { [weak carPlayCoordinator] in
            carPlayCoordinator?.yieldToCall()
        }
        _voiceCallStarter = State(initialValue: voiceCallStarter)
        _carPlayCoordinator = State(initialValue: carPlayCoordinator)
        #if DEBUG
        if !UITestConfiguration.isEnabled, !UITestConfiguration.isHostingUnitTests {
            voiceCallStarter.install(into: .shared)
            CarPlayRuntime.shared.coordinator = carPlayCoordinator
        }
        #else
        voiceCallStarter.install(into: .shared)
        CarPlayRuntime.shared.coordinator = carPlayCoordinator
        #endif
    }

    var body: some Scene {
        WindowGroup {
            #if DEBUG
            if UITestConfiguration.isHostingUnitTests {
                // App-hosted unit tests: render nothing. Booting the real UI here
                // would run AuthManager bootstrap and the chat live-events stream
                // against the tests' shared URL mock, leaking requests into
                // unrelated tests. See `UITestConfiguration.isHostingUnitTests`.
                Color.clear
            } else {
                appContent
            }
            #else
            appContent
            #endif
        }
    }

    private var appContent: some View {
        ContentView()
            .environment(authManager)
            .environment(notificationManager)
            .environment(sharedAttachmentInbox)
            .environment(voiceCallStarter)
            .environment(carPlayCoordinator)
            .onAppear {
                watchAuthentication.activate()
                appDelegate.notificationManager = notificationManager
                notificationManager.bind(authManager: authManager)
                donateAssistantCallHandle()
            }
            .onReceive(NotificationCenter.default.publisher(for: UIApplication.didBecomeActiveNotification)) { _ in
                SendOutbox.shared.flushNow()
            }
            .onChange(of: authManager.watchPairingIdentity) {
                watchAuthentication.publishPhoneState()
            }
            // Signing in is the only prerequisite for "Hey Siri, call Family
            // Assistant", so the handle Siri resolves is donated here rather
            // than from the Voice tab, on a launch that is already signed in
            // and on a sign-in that happens later. Signing out is where a call
            // running at process scope has to be ended.
            .onChange(of: authManager.isAuthenticated) {
                donateAssistantCallHandle()
                voiceCallStarter.signedInStateChanged(to: authManager.isAuthenticated)
                carPlayCoordinator.signedInStateChanged(
                    to: authManager.isAuthenticated && !authManager.authRequired
                )
            }
            .onChange(of: authManager.authRequired) {
                carPlayCoordinator.signedInStateChanged(
                    to: authManager.isAuthenticated && !authManager.authRequired
                )
            }
            .task {
                await ErrorReporter.shared.flushPersisted()
            }
            // URL opens arrive via OpenURLCenter, not `.onOpenURL`: the custom
            // scene delegate installed for home-screen quick actions
            // (`HomeScreenShortcutSceneDelegate`) replaces SwiftUI's internal
            // scene delegate, so `.onOpenURL` never fires. The `.task` drains
            // URLs delivered before the first render (cold launches); the
            // `.onChange` drains later arrivals.
            .task {
                await dispatchOpenedURLs()
            }
            .onChange(of: OpenURLCenter.shared.pendingURLs) {
                Task { @MainActor in
                    await dispatchOpenedURLs()
                }
            }
    }

    private func donateAssistantCallHandle() {
        #if DEBUG
        guard !UITestConfiguration.isEnabled else { return }
        #endif
        callDonor.signedInStateChanged(to: authManager.isAuthenticated)
    }

    private func dispatchOpenedURLs() async {
        for url in OpenURLCenter.shared.consumePendingURLs() {
            if SharedAttachmentInbox.canReceive(url) {
                sharedAttachmentInbox.receive(urls: [url])
                continue
            }
            if URLComponents(url: url, resolvingAgainstBaseURL: false)?
                .queryItems?
                .contains(where: { $0.name == "code" }) == true
            {
                await authManager.handleCallback(url: url)
            } else {
                _ = notificationManager.handleDeepLink(url)
            }
        }
    }
}
