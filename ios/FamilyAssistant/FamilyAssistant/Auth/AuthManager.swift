import AuthenticationServices
import CryptoKit
import Foundation
import os
#if os(iOS)
import WebKit
#endif

@Observable
final class AuthManager {
    var serverURL: String = ""
    var isAuthenticated = false
    /// True between app launch and the first completion of `bootstrapSession()`
    /// when stored credentials exist. Consumers should render a loading state
    /// (not the web view) while this is true so the WKWebView's first request
    /// happens after `establishSession` has bridged the session cookie.
    var isBootstrapping = false
    var isLoading = false
    var errorMessage: String?
    private(set) var isLoggingOut = false
    private(set) var companionSessionID = UserDefaults.standard.string(forKey: "fa_companion_session_id") ?? UUID().uuidString

    @MainActor var watchPairingIdentity: String {
        isAuthenticated && !authRequired && !isBootstrapping && !isLoggingOut ? companionSessionID : ""
    }

    /// Wall-clock budget for each sign-in and sign-out step that waits on WebKit:
    /// ``bootstrapSession()``, the session bridge after a login, the embedded web
    /// views' bridge and ``logout()``'s website-data cleanup. WebKit's stores can
    /// stall (first access spins up its networking process) and their calls
    /// cannot be cancelled, so the watchdog abandons a step that exceeds this and
    /// the app carries on rather than pinning a spinner indefinitely. `var` so
    /// tests can shorten it.
    var bootstrapWatchdogSeconds: Double = 15

    /// Per-request timeout for the bootstrap auth calls, kept below the watchdog so
    /// a dead network surfaces as a transient failure before the watchdog trips.
    private let authRequestTimeoutSeconds: TimeInterval = 10

    /// Monotonic counter bumped on every auth-invalidating transition (logout,
    /// credential clear, new login). A session bridge captures it on entry and
    /// only writes its cookie if it is still current — so a bridge abandoned by
    /// the ``bootstrapSession()`` watchdog cannot resurrect a stale session cookie
    /// after a later logout/re-login has superseded it. Callers capture this epoch
    /// at the start of network operations and compare it at terminal latch points
    /// to prevent a stale rejection from deleting a freshly re-authenticated session.
    @MainActor private(set) var authEpoch = 0

    /// Terminal auth state: the server has rejected the stored credentials (or they
    /// are missing where required) and the user must re-authenticate. Distinct from
    /// a transient refresh failure, which keeps the existing credentials. Consumers
    /// surface this as a dedicated re-auth affordance — it must NEVER be routed
    /// through the generic error modal. Cleared on any successful (re)auth/login.
    @MainActor private(set) var authRequired = false

    /// A coarse auth-state transition observers (the sync coordinator) can react to
    /// without depending on `AuthManager`'s internals. Fires on `refreshIfNeeded`
    /// entering its network refresh (`.refreshing`), on that refresh (or a login)
    /// succeeding (`.ok`), and on a rejection latching `authRequired` (`.authRequired`).
    enum AuthStateSignal {
        case ok
        case refreshing
        case authRequired
    }

    /// Live auth-state observers, keyed by an opaque token returned at
    /// registration. Every observer receives every transition — SwiftUI can
    /// construct a fresh `ChatViewModel` (and its coordinator) while `@State`
    /// retains the original, so a single rebindable callback would leave the
    /// on-screen model's coordinator without auth signals. Each view model
    /// registers its own entry and removes it on `deinit`.
    @ObservationIgnored @MainActor private var authStateObservers:
        [UUID: (AuthStateSignal) -> Void] = [:]

    /// Register `observer` for auth-state transitions. Returns a token the caller
    /// passes to ``removeAuthStateObserver(_:)`` on teardown so a discarded view
    /// model's closure does not linger and drive a dead coordinator.
    @MainActor
    @discardableResult
    func addAuthStateObserver(_ observer: @escaping (AuthStateSignal) -> Void) -> UUID {
        let token = UUID()
        authStateObservers[token] = observer
        // Deliver the current stable state immediately: an observer registered
        // after `authRequired` latched (a fresh ChatViewModel whose coordinator
        // is built post-rejection) would otherwise stay at its default `.ok` and
        // never learn re-auth is required until the next transition.
        observer(authRequired ? .authRequired : .ok)
        return token
    }

    @MainActor
    func removeAuthStateObserver(_ token: UUID) {
        authStateObservers.removeValue(forKey: token)
    }

    @MainActor
    private func emitAuthStateSignal(_ signal: AuthStateSignal) {
        for observer in authStateObservers.values {
            observer(signal)
        }
    }

    /// Coalesces concurrent ``refreshIfNeeded(force:)`` callers onto one
    /// in-flight refresh so a resume that fans out several requests cannot race
    /// token rotation. The task clears this on completion; every caller awaits the
    /// same task rather than blocking the main actor.
    @ObservationIgnored @MainActor private var inFlightRefresh: (epoch: Int, task: Task<Void, Error>)?

    @ObservationIgnored private let websiteDataCleaner: @MainActor () async -> Void

    #if os(iOS)
    /// Where ``establishSession(apiToken:)`` puts the session cookies: WebKit's
    /// default store, which the embedded web views read. `var` so tests can use
    /// an in-memory jar, as every call on WebKit's goes to its networking process.
    @ObservationIgnored var webCookieStore: @MainActor () -> any WebCookieStoring = {
        WKWebsiteDataStore.default().httpCookieStore
    }
    #endif

    var codeVerifier: String?
    private var authSession: ASWebAuthenticationSession?
    #if os(iOS)
    private var contextProvider: PresentationContextProvider?
    #endif
    private let logger = Logger(subsystem: "com.familyassistant.app", category: "auth")

    private enum Keys {
        static let serverURL = "fa_server_url"
        static let apiToken = "fa_api_token"
        static let refreshToken = "fa_refresh_token"
        static let tokenExpiry = "fa_token_expiry"
        static let tokenLifetime = "fa_token_lifetime"
    }

    init(websiteDataCleaner: (@MainActor () async -> Void)? = nil) {
        self.websiteDataCleaner = websiteDataCleaner ?? Self.clearWebsiteData
        UserDefaults.standard.set(companionSessionID, forKey: "fa_companion_session_id")
        serverURL = UserDefaults.standard.string(forKey: Keys.serverURL) ?? ""
        if KeychainHelper.readString(key: Keys.apiToken) != nil {
            isAuthenticated = true
            isBootstrapping = true
        }
    }

    // MARK: - PKCE

    private func generateCodeVerifier() -> String {
        var bytes = [UInt8](repeating: 0, count: 32)
        _ = SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes)
        return Data(bytes).base64URLEncoded
    }

    private func codeChallenge(for verifier: String) -> String {
        let data = Data(verifier.utf8)
        let hash = SHA256.hash(data: data)
        return Data(hash).base64URLEncoded
    }

    // MARK: - Login

    @MainActor
    func login() {
        guard let baseURL = validatedServerURL() else {
            errorMessage = "Please enter a valid server URL"
            return
        }

        isLoading = true
        errorMessage = nil

        let verifier = generateCodeVerifier()
        codeVerifier = verifier
        let challenge = codeChallenge(for: verifier)
        let entryEpoch = authEpoch

        var components = URLComponents(url: baseURL.appendingPathComponent("app-auth"), resolvingAgainstBaseURL: false)!
        components.queryItems = [
            URLQueryItem(name: "code_challenge", value: challenge),
            URLQueryItem(name: "code_challenge_method", value: "S256"),
        ]

        guard let authURL = components.url else {
            errorMessage = "Failed to construct auth URL"
            isLoading = false
            return
        }

        let callbackScheme = "familyassistant"

        // Cancel any existing session before creating a new one
        authSession?.cancel()
        authSession = nil

        authSession = ASWebAuthenticationSession(url: authURL, callbackURLScheme: callbackScheme) { [weak self] callbackURL, error in
            Task { @MainActor in
                guard let self,
                      self.codeVerifier == verifier,
                      self.isCurrentAuthEpoch(entryEpoch),
                      !self.isLoggingOut
                else { return }
                if let error {
                    if (error as NSError).code == ASWebAuthenticationSessionError.canceledLogin.rawValue {
                        self.isLoading = false
                        return
                    }
                    self.errorMessage = error.localizedDescription
                    ErrorReporter.shared.report(error, component: "Auth.login")
                    self.isLoading = false
                    return
                }
                if let callbackURL {
                    await self.handleCallback(url: callbackURL)
                }
            }
        }

        authSession?.prefersEphemeralWebBrowserSession = false
        #if os(iOS)
        // Must retain the context provider — ASWebAuthenticationSession holds a weak reference
        contextProvider = PresentationContextProvider()
        authSession?.presentationContextProvider = contextProvider
        #endif

        if authSession?.start() != true {
            logger.error("ASWebAuthenticationSession failed to start")
            errorMessage = "Failed to start authentication"
            isLoading = false
        }
    }

    // MARK: - Callback Handling

    @MainActor
    func handleCallback(url: URL) async {
        guard !isLoggingOut else {
            isLoading = false
            return
        }
        guard let components = URLComponents(url: url, resolvingAgainstBaseURL: false),
              let code = components.queryItems?.first(where: { $0.name == "code" })?.value,
              let verifier = codeVerifier
        else {
            errorMessage = "Invalid callback URL"
            isLoading = false
            return
        }

        codeVerifier = nil
        let entryEpoch = authEpoch
        var loginEpoch: Int?

        defer {
            if isCurrentAuthEpoch(loginEpoch ?? entryEpoch) {
                isLoading = false
            }
        }

        do {
            let tokens = try await exchangeCode(code: code, codeVerifier: verifier)
            guard isCurrentAuthEpoch(entryEpoch), !isLoggingOut else { return }
            saveTokens(tokens)
            // Supersede any abandoned bootstrap bridge so it cannot clobber this
            // fresh login's cookie; this login's own bridge captures the new epoch.
            bumpAuthEpoch()
            let currentLoginEpoch = authEpoch
            loginEpoch = currentLoginEpoch
            var bridgeError: Error?
            let bridged = await runWithWatchdog(seconds: bootstrapWatchdogSeconds) { [weak self] in
                do {
                    try await self?.establishSession(apiToken: tokens.apiToken)
                } catch {
                    bridgeError = error
                }
            }
            if !bridged {
                reportWatchdogTrip("Sign-in session bridge", outcome: "signed in without it", component: "Auth.callback")
            } else if let bridgeError {
                throw bridgeError
            }
            guard isCurrentAuthEpoch(currentLoginEpoch), !isLoggingOut else { return }
            isAuthenticated = true
            setAuthRequired(false)
        } catch {
            guard isCurrentAuthEpoch(loginEpoch ?? entryEpoch), !isLoggingOut else { return }
            errorMessage = "Authentication failed: \(error.localizedDescription)"
            ErrorReporter.shared.report(error, component: "Auth.callback")
        }
    }

    // MARK: - Token Exchange

    private func exchangeCode(code: String, codeVerifier: String) async throws -> TokenResponse {
        guard let baseURL = validatedServerURL() else {
            throw AuthError.invalidServerURL
        }

        let url = baseURL.appendingPathComponent("api/auth/exchange")
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode([
            "code": code,
            "code_verifier": codeVerifier,
        ])

        let (data, response) = try await URLSession.shared.dataExpectingJSON(for: request, authWallError: AuthError.authWall)
        guard let httpResponse = response as? HTTPURLResponse, httpResponse.statusCode == 200 else {
            throw AuthError.exchangeFailed
        }

        return try JSONDecoder().decode(TokenResponse.self, from: data)
    }

    // MARK: - Session Bootstrap

    @MainActor
    func bootstrapSession() async {
        defer { isBootstrapping = false }

        guard KeychainHelper.readString(key: Keys.apiToken) != nil else {
            if !isLoggingOut { clearLocalAuthState() }
            return
        }

        let completed = await runWithWatchdog(seconds: bootstrapWatchdogSeconds) { [weak self] in
            await self?.performBootstrap()
        }

        if !completed {
            reportWatchdogTrip("Sign-in bootstrap", outcome: "proceeded with stored credentials", component: "Auth.bootstrap")
        }
    }

    /// The refresh + session-bridge work run under ``bootstrapSession()``'s watchdog.
    /// Handles its own errors so the watchdog only needs to observe completion.
    @MainActor
    private func performBootstrap() async {
        // Ownership token: if the watchdog abandons this task and a logout/re-login
        // bumps the epoch, a late resume must not mutate the now-current auth state.
        let epoch = authEpoch

        guard let token = KeychainHelper.readString(key: Keys.apiToken) else {
            clearLocalAuthState()
            return
        }

        do {
            try await refreshIfNeeded(ownerEpoch: epoch, force: false)
        } catch AuthError.authRejected, AuthError.noCredentials {
            if isCurrentAuthEpoch(epoch) { clearLocalAuthState() }
            return
        } catch is CancellationError {
            return
        } catch {
            logger.warning(
                "Token refresh failed transiently; will attempt session bridge with existing token: \(error.localizedDescription, privacy: .public)"
            )
        }

        // Superseded while refreshing? Stop before the bridge mutates auth state.
        guard isCurrentAuthEpoch(epoch) else { return }

        let activeToken = KeychainHelper.readString(key: Keys.apiToken) ?? token

        do {
            try await establishSession(apiToken: activeToken)
        } catch AuthError.authRejected {
            guard isCurrentAuthEpoch(epoch) else { return }
            if await sessionEndedAfterRejection(ownerEpoch: epoch, rejectedAccessToken: activeToken) {
                if isCurrentAuthEpoch(epoch) { clearLocalAuthState() }
            } else {
                logger.warning("Session bridge rejected, but the refresh endpoint still honours the credentials; keeping local auth state")
            }
        } catch is CancellationError {
            return
        } catch {
            logger.warning(
                "Session bridge failed transiently; keeping local auth state: \(error.localizedDescription, privacy: .public)"
            )
        }
    }

    /// Runs `operation`, returning `true` when it finishes, or `false` if it does
    /// not complete within `seconds`. On timeout the operation is cancelled and
    /// abandoned (not awaited), so a non-cancellable stall (e.g. a stuck
    /// `WKWebsiteDataStore`) cannot pin the caller. Both children run on the main
    /// actor, matching the isolation of `operation` and the auth state it mutates.
    @MainActor
    func runWithWatchdog(
        seconds: Double,
        operation: @escaping @MainActor () async -> Void
    ) async -> Bool {
        let race = WatchdogRaceState()
        return await withCheckedContinuation { continuation in
            let work = Task { @MainActor in
                await operation()
                if race.tryFinish() { continuation.resume(returning: true) }
            }
            Task { @MainActor in
                try? await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000))
                if race.tryFinish() {
                    work.cancel()
                    continuation.resume(returning: false)
                }
            }
        }
    }

    /// Logs a ``runWithWatchdog(seconds:operation:)`` trip and reports it on the
    /// telemetry lane, so a stalled WebKit call shows up in diagnostics.
    @MainActor
    private func reportWatchdogTrip(_ step: String, outcome: String, component: String) {
        let seconds = Int(bootstrapWatchdogSeconds)
        let message = "\(step) exceeded \(seconds)s watchdog; \(outcome)"
        logger.error("\(message, privacy: .public)")
        ErrorReporter.shared.report(
            message: message,
            component: component,
            errorType: .component,
            extraData: ["watchdog_seconds": String(seconds)]
        )
    }

    @MainActor
    private func clearLocalAuthState() {
        bumpAuthEpoch()
        KeychainHelper.delete(key: Keys.apiToken)
        KeychainHelper.delete(key: Keys.refreshToken)
        UserDefaults.standard.removeObject(forKey: Keys.tokenExpiry)
        UserDefaults.standard.removeObject(forKey: Keys.tokenLifetime)
        isAuthenticated = false
    }

    /// Invalidate any in-flight (possibly watchdog-abandoned) session bridge so it
    /// cannot mutate auth state after this transition. See ``authEpoch``.
    @MainActor
    private func bumpAuthEpoch() {
        authEpoch += 1
        inFlightRefresh = nil
        companionSessionID = UUID().uuidString
        UserDefaults.standard.set(companionSessionID, forKey: "fa_companion_session_id")
        // Every auth transition passes through here — logout, a terminal 401's
        // re-auth latch, and a fresh login (which may be a different account on
        // the same deployment, without the shell ever unmounting). Decoded
        // attachment images belong to the session that was authorized to fetch
        // them, so they go with it. Views keyed on the epoch re-fetch rather
        // than keep showing what they already decoded.
        #if os(iOS)
        AttachmentImageCache.clear()
        AttachmentFileCache.clear()
        #endif
    }

    /// Mutate ``authRequired`` and, on an actual change, emit the matching
    /// transition signal (`.authRequired` / `.ok`) so the sync coordinator's
    /// presentation follows. Clearing it also emits `.ok`, since a successful
    /// (re)auth is exactly the transition observers surface as "connected again".
    @MainActor
    private func setAuthRequired(_ required: Bool) {
        guard authRequired != required else { return }
        authRequired = required
        emitAuthStateSignal(required ? .authRequired : .ok)
    }

    /// Atomically clear rejected credentials and latch the terminal
    /// ``authRequired`` state. The authenticated shell remains mounted so its
    /// in-place sign-in affordance can recover the session.
    @MainActor
    func markAuthRequired() {
        guard !isLoggingOut else { return }
        if !authRequired {
            bumpAuthEpoch()
        }
        clearAuthCredentialsOnly()
        setAuthRequired(true)
    }

    /// Atomically clear rejected credentials and latch the terminal ``authRequired``
    /// state, but only if the provided epoch still owns the current auth state.
    /// Called from callers (operation start-to-terminal-latch paths) that captured
    /// their epoch and bearer token at the start of a network operation. A stale
    /// rejection from a superseded epoch or token must not delete freshly rotated
    /// or re-authenticated credentials.
    @MainActor
    @discardableResult
    func markAuthRequiredIfCurrent(
        capturedEpoch: Int,
        rejectedAccessToken: String? = nil
    ) -> Bool {
        guard isCurrentAuthEpoch(capturedEpoch) else { return false }
        if let rejectedAccessToken,
           KeychainHelper.readString(key: Keys.apiToken) != rejectedAccessToken
        {
            return false
        }
        markAuthRequired()
        return true
    }

    /// Clear only the stored credentials (keychain/defaults). Used for in-place
    /// re-auth where the shell stays mounted.
    @MainActor
    private func clearAuthCredentialsOnly() {
        KeychainHelper.delete(key: Keys.apiToken)
        KeychainHelper.delete(key: Keys.refreshToken)
        UserDefaults.standard.removeObject(forKey: Keys.tokenExpiry)
        UserDefaults.standard.removeObject(forKey: Keys.tokenLifetime)
    }

    /// Whether the bridge that captured `epoch` still owns the current auth state.
    /// False once an auth-invalidating transition (logout / credential clear / new
    /// login) has bumped ``authEpoch``. A watchdog-abandoned bridge that resumes
    /// after such a transition must not mutate auth state (cookies or keychain).
    @MainActor
    private func isCurrentAuthEpoch(_ epoch: Int) -> Bool {
        epoch == authEpoch
    }

    /// Of the cookies a bridge `written`, the subset still present in `live` with
    /// the exact value we wrote — i.e. ours, not overwritten by a newer login. Used
    /// to undo a stalled-then-superseded bridge's writes without ever deleting a
    /// fresh login's same-named cookie (which carries a different value).
    static func staleCookiesToDelete(
        written: [HTTPCookie],
        live: [HTTPCookie]
    ) -> [HTTPCookie] {
        written.filter { ours in
            live.contains {
                $0.name == ours.name
                    && $0.domain == ours.domain
                    && $0.path == ours.path
                    && $0.value == ours.value
            }
        }
    }

    // MARK: - Token Refresh

    /// Force a token refresh after a response-time 401, or refresh only when the
    /// stored token is due. Concurrent callers share the same in-flight operation.
    @MainActor
    func refreshIfNeeded(
        force: Bool = false,
        ownerEpoch: Int? = nil,
        rejectedAccessToken: String? = nil
    ) async throws {
        // A forced refresh is triggered by a specific operation (a stream connect,
        // turn start, or GET) that captured its auth epoch when it began. If the
        // session has since advanced (logout/re-login), that operation is stale: it
        // must NOT refresh or clear the *new* session's credentials, and its caller
        // must not retry under the new session. Abort here so the stale operation
        // stops without touching auth state.
        if let ownerEpoch, ownerEpoch != authEpoch {
            throw AuthError.noCredentials
        }
        // The ordinary near-expiry refresh (from `authorizedRequest`) has no
        // originating operation, so it fences on the current epoch; a forced
        // refresh fences on its operation's captured epoch. Either way a
        // logout/re-login completing while the refresh suspends on the network
        // drops the superseded result rather than clobbering the newer session.
        try await refreshIfNeeded(
            ownerEpoch: ownerEpoch ?? authEpoch,
            force: force,
            rejectedAccessToken: rejectedAccessToken
        )
    }

    /// - Parameter ownerEpoch: when set by the private bootstrap path, rotated tokens are
    ///   persisted only if this epoch is still current. A watchdog-abandoned
    ///   bootstrap whose refresh returns late after a logout/re-login must not
    ///   overwrite the current session's credentials. The lazy `authorizedRequest`
    ///   path passes `nil` and always persists.
    ///
    /// Concurrent callers are single-flighted: the first caller that finds the
    /// token due for refresh performs the network refresh and every other caller
    /// awaits that same in-flight `Task` rather than issuing its own refresh POST,
    /// so a resume that fans out several requests cannot race token rotation. Each
    /// caller awaits the shared task (never blocks the main actor).
    ///
    /// - Parameter force: skip the clock-based freshness check and always refresh
    ///   (still single-flighted). The response-time-401 retry path uses this: the
    ///   server rejected a token the client still believes is unexpired, so a
    ///   freshness check would no-op and the retry would resend the same rejected
    ///   token.
    @MainActor
    private func refreshIfNeeded(
        ownerEpoch: Int?,
        force: Bool,
        rejectedAccessToken: String? = nil
    ) async throws {
        // Capture the current epoch before awaiting any in-flight refresh, so we
        // can detect if a concurrent auth-state change happened and reject adopting
        // a stale refresh result.
        let currentEpoch = authEpoch

        if let ownerEpoch, ownerEpoch != currentEpoch {
            throw AuthError.noCredentials
        }

        // Await any in-flight refresh BEFORE the freshness short-circuit. A forced
        // refresh (response-time 401 path) can be running while the stored expiry
        // still looks fresh; a non-forced caller that returned at the freshness
        // check here would send the token the server just rejected. Awaiting the
        // in-flight refresh first ensures such callers observe the rotated token.
        // Only coalesce onto an in-flight refresh belonging to the same auth epoch.
        if let inFlight = inFlightRefresh, inFlight.epoch == currentEpoch {
            try await inFlight.task.value
            // If the epoch changed while we were awaiting the in-flight refresh,
            // the refresh's result is stale and we must not return success. Either
            // the previous owner was superseded or we were, and either way adopting
            // the stale result would corrupt the auth state.
            if authEpoch != currentEpoch {
                throw AuthError.noCredentials
            }
            return
        }

        // A sibling request may have received the same rejected token but reached
        // this method only after the first forced refresh completed. The request's
        // token identifies that rejection as already recovered, avoiding a second
        // refresh POST without requiring the 401 responses to arrive simultaneously.
        if force,
           let rejectedAccessToken,
           let currentAccessToken = KeychainHelper.readString(key: Keys.apiToken),
           currentAccessToken != rejectedAccessToken
        {
            return
        }

        if !force {
            guard let expiryString = UserDefaults.standard.string(forKey: Keys.tokenExpiry),
                  let expiry = ISO8601DateFormatter().date(from: expiryString)
            else {
                throw AuthError.noCredentials
            }

            let storedLifetime = UserDefaults.standard.object(forKey: Keys.tokenLifetime) as? TimeInterval
            if !Self.shouldRefresh(
                remaining: expiry.timeIntervalSinceNow,
                ttl: storedLifetime
            ) {
                return
            }
        }

        let refresh = Task { @MainActor [weak self] in
            defer {
                if self?.inFlightRefresh?.epoch == currentEpoch {
                    self?.inFlightRefresh = nil
                }
            }
            try await self?.performRefresh(ownerEpoch: ownerEpoch)
        }
        inFlightRefresh = (epoch: currentEpoch, task: refresh)
        try await refresh.value
        // If the session advanced while our refresh was in flight, `performRefresh`
        // dropped the (now stale) rotation and returned normally. Do not report
        // success — otherwise a forced caller would retry its operation under the
        // newly authenticated session. Mirrors the in-flight-refresh branch above.
        if authEpoch != currentEpoch {
            throw AuthError.noCredentials
        }
    }

    /// The network refresh coalesced by ``refreshIfNeeded(ownerEpoch:)``. Emits the
    /// `.refreshing` transition on entry, latches ``authRequired`` on a rejection,
    /// and clears it on success.
    @MainActor
    private func performRefresh(ownerEpoch: Int?) async throws {
        if let ownerEpoch, !isCurrentAuthEpoch(ownerEpoch) {
            throw AuthError.noCredentials
        }
        guard let refreshToken = KeychainHelper.readString(key: Keys.refreshToken),
              let baseURL = validatedServerURL()
        else {
            // No refresh token to present (or no server URL): re-auth is required.
            // Latch it here so EVERY no-credential refresh attempt is terminal,
            // including the forced response-time-401 retry path that reaches
            // `performRefresh` directly rather than through `authorizedRequest`.
            markAuthRequired()
            throw AuthError.noCredentials
        }

        emitAuthStateSignal(.refreshing)

        let url = baseURL.appendingPathComponent("api/auth/refresh")
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.timeoutInterval = authRequestTimeoutSeconds
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(["refresh_token": refreshToken])

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await URLSession.shared.dataExpectingJSON(for: request, authWallError: AuthError.authWall)
        } catch AuthError.authWall {
            throw AuthError.authWall
        } catch {
            throw AuthError.transient(underlying: error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw AuthError.transient(underlying: nil)
        }

        switch httpResponse.statusCode {
        case 200:
            do {
                let tokenResponse = try JSONDecoder().decode(TokenResponse.self, from: data)
                if let ownerEpoch, !isCurrentAuthEpoch(ownerEpoch) {
                    // Superseded while refreshing; drop the rotation rather than
                    // clobber the current session's credentials.
                    return
                }
                saveTokens(tokenResponse)
                if authRequired {
                    setAuthRequired(false)
                } else {
                    // `authRequired` is already false, so `setAuthRequired(false)` will
                    // not emit a signal. Emit `.ok` explicitly so observers (including
                    // the sync coordinator) learn the refresh completed successfully
                    // rather than remaining in `.refreshing` state.
                    emitAuthStateSignal(.ok)
                }
            } catch {
                throw AuthError.transient(underlying: error)
            }
        case 401, 403:
            // Only latch authRequired if this refresh still owns the current auth state.
            // A stale rejection from a superseded epoch (logout/re-login happened while
            // the refresh was in flight) must not mark a freshly re-authenticated session
            // as needing sign-in, and must not clear the new credentials.
            if let ownerEpoch, !isCurrentAuthEpoch(ownerEpoch) {
                throw AuthError.authRejected
            }
            markAuthRequired()
            throw AuthError.authRejected
        default:
            throw AuthError.transient(underlying: nil)
        }
    }

    /// Whether a 401/403 on a gateway-gated request means the session is over.
    ///
    /// A rejection alone proves nothing: the edge gateway verifies JWTs against
    /// the backend's JWKS and answers 401 whenever it cannot fetch it, which is
    /// every request while the backend restarts. Only the refresh endpoint, which
    /// the gateway does not gate, can say the credentials are dead, so this forces
    /// one coalesced refresh. A rejected refresh latches ``authRequired`` inside
    /// ``performRefresh(ownerEpoch:)``; a successful or transiently failed one
    /// means the caller should report a transient failure, not ask for sign-in.
    @MainActor
    func sessionEndedAfterRejection(ownerEpoch: Int, rejectedAccessToken: String?) async -> Bool {
        do {
            try await refreshIfNeeded(
                force: true,
                ownerEpoch: ownerEpoch,
                rejectedAccessToken: rejectedAccessToken
            )
            return false
        } catch AuthError.authRejected, AuthError.noCredentials {
            return true
        } catch {
            return false
        }
    }

    // MARK: - Session Establishment

    /// Renew embedded-browser credentials only from the native token flow.
    @MainActor
    func prepareWebSession() async throws {
        let epoch = authEpoch
        let token = try await validAccessToken()
        guard isCurrentAuthEpoch(epoch), !authRequired else { throw AuthError.noCredentials }
        do {
            try await establishSession(apiToken: token)
        } catch AuthError.authRejected {
            if await sessionEndedAfterRejection(ownerEpoch: epoch, rejectedAccessToken: token) {
                throw AuthError.authRejected
            }
            throw AuthError.transient(underlying: AuthError.authRejected)
        }
        guard isCurrentAuthEpoch(epoch) else { throw AuthError.noCredentials }
    }

    func establishSession(apiToken: String) async throws {
        guard let baseURL = validatedServerURL() else {
            throw AuthError.invalidServerURL
        }

        let capturedEpoch = await authEpoch

        let url = baseURL.appendingPathComponent("api/auth/token-session")
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.timeoutInterval = authRequestTimeoutSeconds
        request.setValue("Bearer \(apiToken)", forHTTPHeaderField: "Authorization")

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await URLSession.shared.dataExpectingJSON(for: request, authWallError: AuthError.authWall)
        } catch AuthError.authWall {
            throw AuthError.authWall
        } catch {
            throw AuthError.transient(underlying: error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw AuthError.transient(underlying: nil)
        }

        switch httpResponse.statusCode {
        case 200:
            break
        case 401, 403:
            throw AuthError.authRejected
        default:
            throw AuthError.transient(underlying: nil)
        }

        // Fence: if an auth-invalidating transition (logout / re-login) happened
        // while this bridge was in flight — e.g. it was abandoned by the bootstrap
        // watchdog and only now resumed — do not write the now-stale session cookie.
        guard await isCurrentAuthEpoch(capturedEpoch) else {
            return
        }

        #if os(iOS)
        if let headerFields = httpResponse.allHeaderFields as? [String: String],
           let responseURL = httpResponse.url
        {
            let cookies = HTTPCookie.cookies(withResponseHeaderFields: headerFields, for: responseURL)
            let cookieStore = await webCookieStore()
            for cookie in cookies {
                await cookieStore.setCookie(cookie)
            }

            // The setCookie awaits above are themselves where the non-cancellable
            // WebKit stall can occur. If auth was invalidated while we were
            // suspended there, undo our writes — but only the cookies whose live
            // value is still exactly what we wrote, so a fresh login's same-named
            // cookie (a different value) is never collateral. Failing safe to a
            // re-bridge beats persisting a stale/cross-session cookie.
            if await !isCurrentAuthEpoch(capturedEpoch) {
                let stale = Self.staleCookiesToDelete(
                    written: cookies,
                    live: await cookieStore.allCookies()
                )
                for cookie in stale {
                    await cookieStore.deleteCookie(cookie)
                }
            }
        }
        #endif
    }

    // MARK: - Logout

    @MainActor
    private func invalidatePendingLogin() {
        authSession?.cancel()
        authSession = nil
        codeVerifier = nil
        isLoading = false
    }

    @MainActor
    func logout() async {
        isLoggingOut = true
        defer { isLoggingOut = false }
        // Supersede any in-flight login, refresh, or session bridge before clearing
        // credentials and WebKit data, so late completions cannot resurrect state.
        invalidatePendingLogin()
        bumpAuthEpoch()
        let logoutEpoch = authEpoch

        // Revoke token server-side (best effort), clearing local credentials first.
        let apiTokenToRevoke = KeychainHelper.readString(key: Keys.apiToken)
        clearAuthCredentialsOnly()

        if let apiToken = apiTokenToRevoke,
           let baseURL = validatedServerURL()
        {
            let url = baseURL.appendingPathComponent("api/auth/logout")
            var request = URLRequest(url: url)
            request.httpMethod = "POST"
            request.setValue("Bearer \(apiToken)", forHTTPHeaderField: "Authorization")
            // auth-wall-exempt: logout is a best-effort request with no response payload.
            _ = try? await URLSession.shared.data(for: request)
        }

        // Clear WKWebView data before flipping the auth state, so a fast
        // re-login's fresh session cookie cannot be wiped by this cleanup. The
        // wait is bounded because WebKit can stop answering; a cleanup abandoned
        // that way can still finish after a re-login, and the web views' next
        // session bridge then restores the cookies it removed.
        let cleaned = await runWithWatchdog(seconds: bootstrapWatchdogSeconds) { [weak self] in
            await self?.websiteDataCleaner()
        }
        if !cleaned {
            reportWatchdogTrip("Sign-out website data cleanup", outcome: "signed out without it", component: "Auth.logout")
        }

        guard isCurrentAuthEpoch(logoutEpoch) else { return }
        isAuthenticated = false
        authRequired = false
    }

    @MainActor
    private static func clearWebsiteData() async {
        #if os(iOS)
        let dataStore = WKWebsiteDataStore.default()
        let types = WKWebsiteDataStore.allWebsiteDataTypes()
        let records = await dataStore.dataRecords(ofTypes: types)
        await dataStore.removeData(ofTypes: types, for: records)
        #endif
    }

    // MARK: - Helpers

    @MainActor
    func provisionWatchCredentials() async throws -> WatchCredentials {
        guard !watchPairingIdentity.isEmpty else { throw AuthError.noCredentials }
        let epoch = authEpoch
        guard let baseURL = validatedServerURL() else { throw AuthError.invalidServerURL }
        var request = try await authorizedRequest(
            url: baseURL.appendingPathComponent("api/auth/watch-credentials"), method: "POST"
        )
        guard isCurrentAuthEpoch(epoch), !isLoggingOut,
              let refresh = KeychainHelper.readString(key: Keys.refreshToken)
        else { throw AuthError.noCredentials }
        request.timeoutInterval = authRequestTimeoutSeconds
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(["refresh_token": refresh])
        let (data, response) = try await URLSession.shared.dataExpectingJSON(for: request, authWallError: AuthError.authWall)
        guard let http = response as? HTTPURLResponse, http.statusCode == 200 else {
            throw AuthError.authRejected
        }
        guard isCurrentAuthEpoch(epoch), !watchPairingIdentity.isEmpty else { throw AuthError.noCredentials }
        return try WatchCredentials(serverURL: baseURL.absoluteString, phoneSessionID: companionSessionID,
                                    tokens: JSONDecoder().decode(TokenResponse.self, from: data))
    }

    @MainActor
    func installWatchCredentials(_ credentials: WatchCredentials) throws {
        guard let url = URL(string: credentials.serverURL),
              ["https", "http"].contains(url.scheme), url.host != nil,
              !credentials.phoneSessionID.isEmpty, !credentials.tokens.apiToken.isEmpty,
              let refresh = credentials.tokens.refreshToken, !refresh.isEmpty,
              let ttl = credentials.tokens.expiresIn, ttl > 0
        else { throw AuthError.noCredentials }
        invalidatePendingLogin()
        clearLocalAuthState()
        guard KeychainHelper.save(key: Keys.apiToken, string: credentials.tokens.apiToken),
              KeychainHelper.save(key: Keys.refreshToken, string: refresh)
        else {
            clearLocalAuthState()
            throw AuthError.noCredentials
        }
        serverURL = credentials.serverURL
        saveServerURL()
        UserDefaults.standard.set(ISO8601DateFormatter().string(from: Date().addingTimeInterval(Double(ttl))), forKey: Keys.tokenExpiry)
        UserDefaults.standard.set(ttl, forKey: Keys.tokenLifetime)
        isBootstrapping = false
        isAuthenticated = true
        setAuthRequired(false)
    }

    /// Return a usable access token, refreshing first when it is due. Components
    /// that send outside ``authorizedRequest`` (such as error reporting) use this
    /// so launch-time work cannot race bootstrap and attach an expired token.
    @MainActor
    func validAccessToken() async throws -> String {
        guard !isLoggingOut else {
            throw AuthError.noCredentials
        }
        let capturedEpoch = authEpoch
        do {
            try await refreshIfNeeded()
        } catch AuthError.authRejected, AuthError.noCredentials {
            if isCurrentAuthEpoch(capturedEpoch) {
                markAuthRequired()
            }
            throw AuthError.noCredentials
        }

        guard isCurrentAuthEpoch(capturedEpoch) else {
            throw AuthError.noCredentials
        }

        guard let apiToken = KeychainHelper.readString(key: Keys.apiToken) else {
            markAuthRequired()
            throw AuthError.noCredentials
        }
        return apiToken
    }

    /// Return a usable access token only when an authenticated session already
    /// exists. Best-effort callers such as error reporting must not turn the
    /// absence of credentials during onboarding into an auth-required state.
    @MainActor
    func validAccessTokenIfPresent() async throws -> String? {
        guard KeychainHelper.readString(key: Keys.apiToken) != nil else {
            return nil
        }
        return try await validAccessToken()
    }

    func validatedServerURL() -> URL? {
        var urlString = serverURL.trimmingCharacters(in: .whitespacesAndNewlines)
        if !urlString.hasPrefix("http://") && !urlString.hasPrefix("https://") {
            urlString = "https://\(urlString)"
        }
        if urlString.hasSuffix("/") {
            urlString = String(urlString.dropLast())
        }
        return URL(string: urlString)
    }

    /// Identifies the authenticated session an attachment's bytes came from, so
    /// cached attachments can never be served across servers or across a change
    /// of credentials on one server. Empty when no valid server is configured,
    /// which suppresses caching entirely.
    @MainActor
    var attachmentCacheScope: String {
        guard let server = validatedServerURL()?.absoluteString else {
            return ""
        }
        return "\(server)#\(authEpoch)"
    }

    func saveServerURL() {
        UserDefaults.standard.set(serverURL, forKey: Keys.serverURL)
    }

    @MainActor
    func authorizedRequest(url: URL, method: String) async throws -> URLRequest {
        let apiToken = try await validAccessToken()
        var request = URLRequest(url: url)
        request.httpMethod = method
        request.setValue("Bearer \(apiToken)", forHTTPHeaderField: "Authorization")
        return request
    }

    private func saveTokens(_ tokens: TokenResponse) {
        KeychainHelper.save(key: Keys.apiToken, string: tokens.apiToken)
        if let refresh = tokens.refreshToken {
            KeychainHelper.save(key: Keys.refreshToken, string: refresh)
        }
        if let expiresIn = tokens.expiresIn {
            let expiry = Date().addingTimeInterval(TimeInterval(expiresIn))
            UserDefaults.standard.set(ISO8601DateFormatter().string(from: expiry), forKey: Keys.tokenExpiry)
            UserDefaults.standard.set(expiresIn, forKey: Keys.tokenLifetime)
        }
    }

    /// The freshness threshold for a token with issued lifetime `ttl`: half the
    /// lifetime, capped at an hour. A missing (or non-positive) lifetime — tokens
    /// issued before the server reported `expires_in`, or tests that seed only an
    /// expiry — falls back to the historical fixed one-hour threshold.
    static func refreshThreshold(tokenTTL ttl: TimeInterval?) -> TimeInterval {
        guard let ttl, ttl > 0 else { return 3600 }
        return min(3600, ttl / 2)
    }

    /// Whether a token with `remaining` seconds left and issued lifetime `ttl` is
    /// due for a proactive refresh. Mirrors the pre-proportional behaviour at the
    /// fallback boundary (refresh when remaining ≤ threshold).
    static func shouldRefresh(remaining: TimeInterval, ttl: TimeInterval?) -> Bool {
        remaining <= refreshThreshold(tokenTTL: ttl)
    }
}

// MARK: - Supporting Types

struct TokenResponse: Codable {
    let apiToken: String
    let refreshToken: String?
    let expiresIn: Int?

    enum CodingKeys: String, CodingKey {
        case apiToken = "api_token"
        case refreshToken = "refresh_token"
        case expiresIn = "expires_in"
    }
}

/// One-shot, thread-safe "who finished first" flag shared by the two racers in
/// ``AuthManager/runWithWatchdog(seconds:operation:)`` so the continuation is
/// resumed exactly once.
private final class WatchdogRaceState: @unchecked Sendable {
    private let lock = NSLock()
    private var finished = false

    func tryFinish() -> Bool {
        lock.withLock {
            if finished { return false }
            finished = true
            return true
        }
    }
}

enum AuthError: LocalizedError {
    case invalidServerURL
    case exchangeFailed
    case authRejected
    case noCredentials
    case authWall
    case transient(underlying: Error?)

    var errorDescription: String? {
        switch self {
        case .invalidServerURL: "Invalid server URL"
        case .exchangeFailed: "Failed to exchange authorization code"
        case .authRejected: "Server rejected stored credentials"
        case .noCredentials: "No stored credentials"
        case .authWall:
            "Server requires sign-in or is unreachable (authentication wall detected)."
        case .transient(let underlying):
            if let underlying { "Temporary failure: \(underlying.localizedDescription)" }
            else { "Temporary network or server error" }
        }
    }
}

// MARK: - Embedded Browser Cookies

#if os(iOS)
/// The embedded browser's cookie jar, as much of `WKHTTPCookieStore` as the
/// session bridge uses.
@MainActor
protocol WebCookieStoring: AnyObject {
    func setCookie(_ cookie: HTTPCookie) async
    func allCookies() async -> [HTTPCookie]
    func deleteCookie(_ cookie: HTTPCookie) async
}

extension WKHTTPCookieStore: WebCookieStoring {}
#endif

// MARK: - ASWebAuthenticationSession Presentation

#if os(iOS)
private final class PresentationContextProvider: NSObject, ASWebAuthenticationPresentationContextProviding {
    func presentationAnchor(for session: ASWebAuthenticationSession) -> ASPresentationAnchor {
        let windowScenes = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }
        let allWindows = windowScenes.flatMap { $0.windows }
        return allWindows.first { $0.isKeyWindow } ?? allWindows.first ?? UIWindow()
    }
}

#endif

// MARK: - Base64URL Encoding

extension Data {
    var base64URLEncoded: String {
        base64EncodedString()
            .replacingOccurrences(of: "+", with: "-")
            .replacingOccurrences(of: "/", with: "_")
            .replacingOccurrences(of: "=", with: "")
    }
}
