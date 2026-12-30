@testable import FamilyAssistant
import Foundation
import XCTest

@MainActor
final class AuthManagerTests: XCTestCase {
    private let serverURL = "https://assistant.example.test"
    #if os(iOS)
    private var webCookies: FakeWebCookieStore!
    #endif

    override func setUp() {
        super.setUp()
        #if os(iOS)
        webCookies = FakeWebCookieStore()
        #endif
        resetStoredAuth()
        URLProtocol.registerClass(AuthBackendURLProtocol.self)
        AuthBackendURLProtocol.reset()
    }

    override func tearDown() {
        AuthBackendURLProtocol.reset()
        URLProtocol.unregisterClass(AuthBackendURLProtocol.self)
        resetStoredAuth()
        super.tearDown()
    }

    func testWebSessionRevalidatesTheNativeTokenOnEveryMaintenancePass() async throws {
        seedStoredAuth(apiToken: "native-token", refreshToken: "refresh", expiresIn: 7200)
        let auth = makeAuthManager()
        var bridges = 0
        AuthBackendURLProtocol.respond { request in
            XCTAssertEqual(request.url?.path, "/api/auth/token-session")
            bridges += 1
            return .json("{}")
        }
        try await auth.prepareWebSession()
        try await auth.prepareWebSession()
        XCTAssertEqual(bridges, 2)
        KeychainHelper.save(key: "fa_api_token", string: "rotated-token")
        try await auth.prepareWebSession()
        XCTAssertEqual(bridges, 3)
    }

    func testWebSessionRefreshesBeforeBridgingAnExpiredToken() async throws {
        seedStoredAuth(apiToken: "expired", refreshToken: "refresh", expiresIn: -60)
        let auth = makeAuthManager()
        var bridgedToken: String?
        AuthBackendURLProtocol.respond { request in
            if request.url?.path == "/api/auth/refresh" {
                return .json(#"{"api_token":"fresh","refresh_token":"new-refresh","expires_in":3600}"#)
            }
            XCTAssertEqual(request.url?.path, "/api/auth/token-session")
            bridgedToken = request.value(forHTTPHeaderField: "Authorization")
            return .json("{}")
        }
        try await auth.prepareWebSession()
        XCTAssertEqual(bridgedToken, "Bearer fresh")
    }

    func testRejectedWebBridgeRequiresNativeSignIn() async {
        seedStoredAuth(apiToken: "revoked", refreshToken: "refresh", expiresIn: 7200)
        let auth = makeAuthManager()
        var bridges = 0
        AuthBackendURLProtocol.respond { _ in
            bridges += 1
            return .json("{}", statusCode: bridges == 1 ? 200 : 401)
        }
        do {
            try await auth.prepareWebSession()
            try await auth.prepareWebSession()
            XCTFail("Rejected bridge must fail")
        } catch {
            XCTAssertTrue(auth.authRequired)
        }
    }

    func testWebBridgeRejectedByGatewayWithHonouredRefreshIsTransient() async {
        // While the backend restarts the edge gateway cannot fetch its JWKS and
        // answers 401; the ungated refresh endpoint still honours the credentials.
        seedStoredAuth(apiToken: "valid", refreshToken: "refresh", expiresIn: 7200)
        let auth = makeAuthManager()
        AuthBackendURLProtocol.respond { request in
            if request.url?.path == "/api/auth/refresh" {
                return .json(#"{"api_token":"rotated","refresh_token":"refresh","expires_in":7200}"#)
            }
            return .json("Jwks remote fetch is failed", statusCode: 401, headers: ["Content-Type": "text/plain"])
        }
        do {
            try await auth.prepareWebSession()
            XCTFail("Rejected bridge must fail")
        } catch AuthError.transient {
            XCTAssertFalse(auth.authRequired)
            XCTAssertEqual(KeychainHelper.readString(key: "fa_api_token"), "rotated")
        } catch {
            XCTFail("Expected a transient failure, got \(error)")
        }
    }

    #if os(iOS)
    func testSessionBridgeInstallsBothJWTAndApplicationCookies() async throws {
        let auth = makeAuthManager()
        AuthBackendURLProtocol.respond { _ in
            .json("{}", headers: ["Set-Cookie":
                "fa_access_token=signed-jwt; Path=/api; HttpOnly; Secure; SameSite=Lax, fa_access_token=signed-jwt; Path=/app; HttpOnly; Secure; SameSite=Lax, session=embedded-session; Path=/; HttpOnly; Secure; SameSite=Lax"])
        }
        try await auth.establishSession(apiToken: "signed-jwt")
        let cookies = webCookies.cookies.filter { $0.domain == "assistant.example.test" }
        XCTAssertTrue(cookies.contains { $0.name == "fa_access_token" && $0.value == "signed-jwt" && $0.path == "/api" && $0.isSecure && $0.isHTTPOnly })
        XCTAssertTrue(cookies.contains { $0.name == "fa_access_token" && $0.value == "signed-jwt" && $0.path == "/app" && $0.isSecure && $0.isHTTPOnly })
        XCTAssertTrue(cookies.contains { $0.name == "session" && $0.value == "embedded-session" && $0.path == "/" })
    }
    #endif

    func testValidatedServerURLAddsSchemeAndTrimsTrailingSlash() {
        let authManager = AuthManager()
        authManager.serverURL = " assistant.example.test/ "

        XCTAssertEqual(authManager.validatedServerURL()?.absoluteString, serverURL)
    }

    func testInstallWatchCredentialsReplacesServerAndOldTokens() throws {
        seedStoredAuth(apiToken: "old", refreshToken: "old-refresh", expiresIn: 7200)
        let auth = makeAuthManager()
        let epoch = auth.authEpoch
        try auth.installWatchCredentials(WatchCredentials(
            serverURL: "https://new.example.test", phoneSessionID: "phone-session",
            tokens: TokenResponse(apiToken: "watch-token", refreshToken: "watch-refresh", expiresIn: 1800)
        ))
        XCTAssertEqual(auth.serverURL, "https://new.example.test")
        XCTAssertEqual(KeychainHelper.readString(key: "fa_api_token"), "watch-token")
        XCTAssertEqual(KeychainHelper.readString(key: "fa_refresh_token"), "watch-refresh")
        XCTAssertTrue(auth.isAuthenticated)
        XCTAssertFalse(auth.authRequired)
        XCTAssertFalse(auth.isBootstrapping)
        XCTAssertGreaterThan(auth.authEpoch, epoch)
        XCTAssertEqual(UserDefaults.standard.integer(forKey: "fa_token_lifetime"), 1800)
    }

    func testInstallWatchCredentialsRejectsIncompleteReplyWithoutClearingAuth() {
        seedStoredAuth(apiToken: "old", refreshToken: "old-refresh", expiresIn: 7200)
        let auth = makeAuthManager()
        XCTAssertThrowsError(try auth.installWatchCredentials(WatchCredentials(
            serverURL: serverURL, phoneSessionID: "phone-session",
            tokens: TokenResponse(apiToken: "watch-token", refreshToken: nil, expiresIn: 1800)
        )))
        XCTAssertEqual(KeychainHelper.readString(key: "fa_api_token"), "old")
    }

    func testProvisionWatchUsesPhoneAuthButDoesNotReplaceIt() async throws {
        seedStoredAuth(apiToken: "phone-token", refreshToken: "phone-refresh", expiresIn: 7200)
        let auth = makeAuthManager()
        auth.isBootstrapping = false
        AuthBackendURLProtocol.respond { request in
            XCTAssertEqual(request.url?.path, "/api/auth/watch-credentials")
            XCTAssertEqual(request.httpMethod, "POST")
            XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer phone-token")
            let payload = try XCTUnwrap(Self.jsonObject(from: request) as? [String: String])
            XCTAssertEqual(payload["refresh_token"], "phone-refresh")
            return .json(#"{"api_token":"watch-token","refresh_token":"watch-refresh","expires_in":1800}"#)
        }
        let credentials = try await auth.provisionWatchCredentials()
        XCTAssertEqual(credentials.tokens.apiToken, "watch-token")
        XCTAssertEqual(credentials.phoneSessionID, auth.companionSessionID)
        XCTAssertEqual(KeychainHelper.readString(key: "fa_api_token"), "phone-token")
        XCTAssertEqual(KeychainHelper.readString(key: "fa_refresh_token"), "phone-refresh")
    }

    func testProvisionWatchSurfacesAuthWallBeforeStatusHandling() async throws {
        seedStoredAuth(apiToken: "phone-token", refreshToken: "phone-refresh", expiresIn: 7200)
        let auth = makeAuthManager()
        auth.isBootstrapping = false
        AuthBackendURLProtocol.respond { request in
            XCTAssertEqual(request.url?.path, "/api/auth/watch-credentials")
            return .json("<html><body>Sign in</body></html>", statusCode: 403)
        }

        do {
            _ = try await auth.provisionWatchCredentials()
            XCTFail("Expected watch credentials markup to surface as an authentication wall")
        } catch AuthError.authWall {}

        XCTAssertEqual(KeychainHelper.readString(key: "fa_api_token"), "phone-token")
        XCTAssertEqual(KeychainHelper.readString(key: "fa_refresh_token"), "phone-refresh")
    }

    func testWatchPairingIdentityIsStableAcrossLaunchButInvalidatedByReauth() {
        seedStoredAuth(apiToken: "phone-token", refreshToken: "phone-refresh", expiresIn: 7200)
        let auth = makeAuthManager()
        auth.isBootstrapping = false
        XCTAssertFalse(auth.watchPairingIdentity.isEmpty)
        XCTAssertEqual(AuthManager().companionSessionID, auth.companionSessionID)
        let identity = auth.companionSessionID
        auth.markAuthRequired()
        XCTAssertTrue(auth.watchPairingIdentity.isEmpty)
        XCTAssertNotEqual(auth.companionSessionID, identity)
    }

    func testWatchSetupInstallsInteractiveReply() throws {
        let auth = makeAuthManager()
        let data = try watchReply()
        let pairing = WatchAuthentication(auth: auth, session: nil, requestCredentials: { reply in
            reply(data, nil)
        })
        pairing.connect()
        XCTAssertTrue(auth.isAuthenticated)
        XCTAssertFalse(pairing.isConnecting)
        XCTAssertNil(pairing.message)
        XCTAssertEqual(UserDefaults.standard.string(forKey: "fa_paired_phone_session"), "phone-session")
    }

    func testWatchSetupUnavailablePhoneShowsActionableMessage() {
        let pairing = WatchAuthentication(auth: makeAuthManager(), session: nil)
        pairing.connect()
        XCTAssertFalse(pairing.isConnecting)
        XCTAssertTrue(pairing.message?.contains("paired iPhone") == true)
    }

    func testWatchSetupAcceptsLiveReplyAfterCachedSignedOutContext() throws {
        let auth = makeAuthManager()
        let data = try watchReply()
        let pairing = WatchAuthentication(auth: auth, session: nil, requestCredentials: { reply in
            reply(data, nil)
        })
        pairing.receivePhoneState("")
        pairing.connect()
        XCTAssertTrue(auth.isAuthenticated)
        XCTAssertNil(pairing.message)
    }

    func testPhoneSignOutClearsWatchAndIgnoresPendingReply() throws {
        let auth = makeAuthManager()
        try auth.installWatchCredentials(JSONDecoder().decode(WatchCredentials.self, from: watchReply()))
        UserDefaults.standard.set("phone-session", forKey: "fa_paired_phone_session")
        var completion: (@MainActor (Data?, String?) -> Void)?
        let pairing = WatchAuthentication(auth: auth, session: nil, requestCredentials: { reply in
            completion = reply
        })
        pairing.connect()
        pairing.receivePhoneState("")
        try completion?(watchReply(), nil)
        XCTAssertTrue(auth.authRequired)
        XCTAssertNil(KeychainHelper.readString(key: "fa_api_token"))
        XCTAssertFalse(pairing.isConnecting)
    }

    func testPhoneAccountChangeDuringFirstSetupRejectsOldReply() throws {
        let auth = makeAuthManager()
        var completion: (@MainActor (Data?, String?) -> Void)?
        let pairing = WatchAuthentication(auth: auth, session: nil, requestCredentials: { reply in
            completion = reply
        })
        pairing.connect()
        pairing.receivePhoneState("different-phone-session")
        try completion?(watchReply(), nil)
        XCTAssertFalse(auth.isAuthenticated)
        XCTAssertNil(KeychainHelper.readString(key: "fa_api_token"))
        XCTAssertNotNil(pairing.message)
    }

    func testSamePhoneSessionUpdateDoesNotClearWatch() throws {
        let auth = makeAuthManager()
        try auth.installWatchCredentials(JSONDecoder().decode(WatchCredentials.self, from: watchReply()))
        UserDefaults.standard.set("phone-session", forKey: "fa_paired_phone_session")
        let pairing = WatchAuthentication(auth: auth, session: nil)
        pairing.receivePhoneState("phone-session")
        XCTAssertFalse(auth.authRequired)
        XCTAssertEqual(KeychainHelper.readString(key: "fa_api_token"), "watch-token")
    }

    private func watchReply() throws -> Data {
        try JSONEncoder().encode(WatchCredentials(
            serverURL: serverURL, phoneSessionID: "phone-session",
            tokens: TokenResponse(apiToken: "watch-token", refreshToken: "watch-refresh", expiresIn: 1800)
        ))
    }

    func testSaveServerURLPersistsForNextManager() {
        let authManager = AuthManager()
        authManager.serverURL = serverURL

        authManager.saveServerURL()

        XCTAssertEqual(AuthManager().serverURL, serverURL)
    }

    func testAuthorizedRequestUsesFreshStoredTokenWithoutRefreshing() async throws {
        seedStoredAuth(apiToken: "fresh-api-token", refreshToken: "refresh-token", expiresIn: 7200)
        let authManager = makeAuthManager()
        let url = try XCTUnwrap(URL(string: "\(serverURL)/api/notes"))

        let request = try await authManager.authorizedRequest(url: url, method: "GET")

        XCTAssertEqual(request.httpMethod, "GET")
        XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer fresh-api-token")
        XCTAssertTrue(AuthBackendURLProtocol.requests.isEmpty)
    }

    func testRefreshIfNeededPostsRefreshTokenAndStoresReturnedCredentials() async throws {
        seedStoredAuth(apiToken: "expired-api-token", refreshToken: "stored-refresh-token", expiresIn: -60)
        UserDefaults.standard.set(1800, forKey: "fa_token_lifetime")
        let authManager = makeAuthManager()
        AuthBackendURLProtocol.respond { request in
            XCTAssertEqual(request.httpMethod, "POST")
            XCTAssertEqual(request.url?.path, "/api/auth/refresh")
            XCTAssertEqual(request.value(forHTTPHeaderField: "Content-Type"), "application/json")

            let payload = try XCTUnwrap(Self.jsonObject(from: request) as? [String: String])
            XCTAssertEqual(payload["refresh_token"], "stored-refresh-token")
            return .json(
                """
                {
                  "api_token": "new-api-token",
                  "refresh_token": "new-refresh-token",
                  "expires_in": 3600
                }
                """
            )
        }

        try await authManager.refreshIfNeeded()

        XCTAssertEqual(AuthBackendURLProtocol.requests.count, 1)
        XCTAssertEqual(KeychainHelper.readString(key: "fa_api_token"), "new-api-token")
        XCTAssertEqual(KeychainHelper.readString(key: "fa_refresh_token"), "new-refresh-token")
        XCTAssertNotNil(UserDefaults.standard.string(forKey: "fa_token_expiry"))
        XCTAssertEqual(UserDefaults.standard.object(forKey: "fa_token_lifetime") as? Int, 3600)
    }

    func testValidAccessTokenRefreshesExpiredStoredToken() async throws {
        seedStoredAuth(apiToken: "expired-api-token", refreshToken: "stored-refresh-token", expiresIn: -60)
        let authManager = makeAuthManager()
        AuthBackendURLProtocol.respond { _ in
            .json(#"{"api_token":"fresh-api-token","refresh_token":"fresh-refresh","expires_in":3600}"#)
        }

        let token = try await authManager.validAccessToken()

        XCTAssertEqual(token, "fresh-api-token")
        XCTAssertEqual(AuthBackendURLProtocol.requests.count, 1)
        XCTAssertEqual(AuthBackendURLProtocol.requests.first?.url?.path, "/api/auth/refresh")
    }

    func testValidAccessTokenSurfacesRefreshAuthWallWithoutClearingCredentials() async throws {
        seedStoredAuth(apiToken: "expired-api-token", refreshToken: "stored-refresh-token", expiresIn: -60)
        let authManager = makeAuthManager()
        AuthBackendURLProtocol.respond { _ in
            .json("<html><body>Sign in</body></html>")
        }

        do {
            _ = try await authManager.validAccessToken()
            XCTFail("Expected refresh markup to surface as an authentication wall")
        } catch AuthError.authWall {}

        XCTAssertEqual(KeychainHelper.readString(key: "fa_api_token"), "expired-api-token")
        XCTAssertEqual(KeychainHelper.readString(key: "fa_refresh_token"), "stored-refresh-token")
        XCTAssertFalse(authManager.authRequired)
    }

    func testValidAccessTokenIfPresentDoesNotLatchAuthRequiredWithoutCredentials() async throws {
        let authManager = makeAuthManager()
        let initialEpoch = authManager.authEpoch

        let token = try await authManager.validAccessTokenIfPresent()

        XCTAssertNil(token)
        XCTAssertFalse(authManager.authRequired)
        XCTAssertEqual(authManager.authEpoch, initialEpoch)
        XCTAssertTrue(AuthBackendURLProtocol.requests.isEmpty)
    }

    func testAuthorizedRequestClearsCredentialsWhenRefreshCredentialsAreMissing() async throws {
        KeychainHelper.save(key: "fa_api_token", string: "api-token-without-refresh")
        let authManager = makeAuthManager()
        let url = try XCTUnwrap(URL(string: "\(serverURL)/api/notes"))

        do {
            _ = try await authManager.authorizedRequest(url: url, method: "GET")
            XCTFail("Expected authorizedRequest to throw")
        } catch AuthError.noCredentials {
            XCTAssertNil(KeychainHelper.readString(key: "fa_api_token"))
            XCTAssertTrue(
                authManager.isAuthenticated,
                "shell must stay mounted so in-place sign-in can recover the session"
            )
            XCTAssertTrue(
                authManager.authRequired,
                "missing credentials on the required path must latch authRequired"
            )
        }
    }

    func testConcurrentRefreshIsSingleFlighted() async throws {
        seedStoredAuth(apiToken: "expiring", refreshToken: "the-refresh-token", expiresIn: -60)
        let authManager = makeAuthManager()
        AuthBackendURLProtocol.respond { _ in
            .json(#"{"api_token":"rotated","refresh_token":"rotated-refresh","expires_in":7200}"#)
        }

        // Both callers reach `refreshIfNeeded` while the token is due: the first
        // starts the network refresh and suspends; the second coalesces onto it.
        async let first: Void = authManager.refreshIfNeeded()
        async let second: Void = authManager.refreshIfNeeded()
        _ = try await (first, second)

        let refreshPosts = AuthBackendURLProtocol.requests.filter { $0.url?.path == "/api/auth/refresh" }
        XCTAssertEqual(refreshPosts.count, 1, "two concurrent callers must share exactly one refresh POST")
        XCTAssertEqual(KeychainHelper.readString(key: "fa_api_token"), "rotated")
    }

    func testForcedRefreshSkipsRejectionForAlreadyRotatedToken() async throws {
        seedStoredAuth(apiToken: "rotated", refreshToken: "rotated-refresh", expiresIn: 7200)
        let authManager = makeAuthManager()
        AuthBackendURLProtocol.respond { _ in
            XCTFail("An already-recovered rejection must not issue another refresh")
            return .json("{}")
        }

        try await authManager.refreshIfNeeded(
            force: true,
            rejectedAccessToken: "rejected-token"
        )

        XCTAssertTrue(AuthBackendURLProtocol.requests.isEmpty)
        XCTAssertEqual(KeychainHelper.readString(key: "fa_api_token"), "rotated")
    }

    func testLogoutUsesInjectedWebsiteDataCleaner() async {
        seedStoredAuth(apiToken: "stored", refreshToken: "stored-refresh", expiresIn: 7200)
        var cleanedWebsiteData = false
        let authManager = AuthManager(websiteDataCleaner: {
            cleanedWebsiteData = true
        })
        authManager.serverURL = serverURL
        AuthBackendURLProtocol.respond { _ in .json("{}") }

        await authManager.logout()

        XCTAssertTrue(cleanedWebsiteData)
        XCTAssertFalse(authManager.isAuthenticated)
        XCTAssertNil(KeychainHelper.readString(key: "fa_api_token"))
        XCTAssertNil(KeychainHelper.readString(key: "fa_refresh_token"))
    }

    func testNonForcedRefreshAwaitsInFlightForcedRefresh() async throws {
        // A forced refresh (the response-time-401 path) rotates the token even
        // though the stored expiry still looks fresh. A concurrent non-forced
        // caller must NOT short-circuit at the freshness check and send the token
        // the server just rejected — it must await the in-flight forced refresh and
        // observe the rotated credentials.
        seedStoredAuth(apiToken: "rejected-but-unexpired", refreshToken: "the-refresh", expiresIn: 7200)
        let authManager = makeAuthManager()
        AuthBackendURLProtocol.respond { _ in
            .json(#"{"api_token":"rotated","refresh_token":"rotated-refresh","expires_in":7200}"#)
        }
        let gate = AuthBackendURLProtocol.installResponseGate()

        // Start the forced refresh and let it reach the (gated) network POST so
        // `inFlightRefresh` is latched before the non-forced caller runs.
        async let forced: Void = authManager.refreshIfNeeded(force: true)
        try await waitUntil(timeout: 2) { !AuthBackendURLProtocol.requests.isEmpty }

        async let concurrent: Void = authManager.refreshIfNeeded()
        // The concurrent caller must be parked on the in-flight task; signal the
        // gate to allow the forced refresh to complete and return.
        gate.signal()

        _ = try await (forced, concurrent)

        let refreshPosts = AuthBackendURLProtocol.requests.filter { $0.url?.path == "/api/auth/refresh" }
        XCTAssertEqual(
            refreshPosts.count,
            1,
            "the non-forced caller must coalesce onto the in-flight forced refresh, not issue its own"
        )
        XCTAssertEqual(
            KeychainHelper.readString(key: "fa_api_token"),
            "rotated",
            "the non-forced caller must return only after observing the rotated token"
        )
    }

    func testRefreshRejectionLatchesAuthRequired() async {
        seedStoredAuth(apiToken: "expiring", refreshToken: "stale-refresh", expiresIn: -60)
        let authManager = makeAuthManager()
        AuthBackendURLProtocol.respond { _ in
            .json("{}", statusCode: 401)
        }

        do {
            try await authManager.refreshIfNeeded()
            XCTFail("Expected refreshIfNeeded to throw on rejection")
        } catch AuthError.authRejected {
            XCTAssertTrue(authManager.authRequired)
        } catch {
            XCTFail("Unexpected error: \(error)")
        }
    }

    func testForcedRefreshWithNoRefreshTokenLatchesAuthRequired() async {
        // An api token exists but no refresh token: the forced response-time-401
        // retry path reaches `performRefresh` directly (bypassing
        // `authorizedRequest`) and hits the no-credentials branch. That branch
        // must latch the terminal auth state and emit the `.authRequired` signal so
        // the coordinator surfaces the re-auth affordance rather than nothing.
        KeychainHelper.save(key: "fa_api_token", string: "api-token-without-refresh")
        let authManager = makeAuthManager()
        var signals: [AuthManager.AuthStateSignal] = []
        authManager.addAuthStateObserver { signals.append($0) }

        do {
            try await authManager.refreshIfNeeded(force: true)
            XCTFail("Expected refreshIfNeeded to throw with no refresh token")
        } catch AuthError.noCredentials {
            XCTAssertTrue(
                authManager.authRequired,
                "a forced refresh with no refresh token must latch the terminal auth state"
            )
            // The observer receives the current state (`.ok`) immediately on
            // registration, then the `.authRequired` latch.
            XCTAssertEqual(signals, [.ok, .authRequired])
        } catch {
            XCTFail("Unexpected error: \(error)")
        }
    }

    func testAuthRequiredSignalsReachObserver() async {
        seedStoredAuth(apiToken: "expiring", refreshToken: "stale-refresh", expiresIn: -60)
        let authManager = makeAuthManager()
        var signals: [AuthManager.AuthStateSignal] = []
        authManager.addAuthStateObserver { signals.append($0) }
        AuthBackendURLProtocol.respond { _ in .json("{}", statusCode: 401) }

        try? await authManager.refreshIfNeeded()

        XCTAssertEqual(signals, [.ok, .refreshing, .authRequired])
    }

    func testObserverRegisteredAfterLatchLearnsAuthRequiredImmediately() async {
        // SwiftUI can build a fresh ChatViewModel (and its coordinator) after
        // `authRequired` has already latched. Its observer, registered post-latch,
        // must be told the current state at once rather than defaulting to `.ok`
        // and never learning re-auth is required until the next transition.
        seedStoredAuth(apiToken: "expiring", refreshToken: "stale-refresh", expiresIn: -60)
        let authManager = makeAuthManager()
        AuthBackendURLProtocol.respond { _ in .json("{}", statusCode: 401) }
        try? await authManager.refreshIfNeeded()
        XCTAssertTrue(authManager.authRequired)

        var lateSignals: [AuthManager.AuthStateSignal] = []
        authManager.addAuthStateObserver { lateSignals.append($0) }

        XCTAssertEqual(lateSignals, [.authRequired])
    }

    func testSuccessfulReAuthClearsAuthRequired() async {
        seedStoredAuth(apiToken: "expiring", refreshToken: "stale-refresh", expiresIn: -60)
        let authManager = makeAuthManager()
        AuthBackendURLProtocol.respond { _ in .json("{}", statusCode: 401) }
        try? await authManager.refreshIfNeeded()
        XCTAssertTrue(authManager.authRequired)

        // A successful refresh (token still valid) clears the terminal state.
        seedStoredAuth(apiToken: "expiring-again", refreshToken: "good-refresh", expiresIn: -60)
        var signals: [AuthManager.AuthStateSignal] = []
        authManager.addAuthStateObserver { signals.append($0) }
        AuthBackendURLProtocol.respond { _ in
            .json(#"{"api_token":"fresh","refresh_token":"fresh-refresh","expires_in":7200}"#)
        }

        try? await authManager.refreshIfNeeded()

        XCTAssertFalse(authManager.authRequired)
        // Registered while `authRequired` was already latched, so the observer
        // first learns the current `.authRequired` state, then the re-auth's
        // `.refreshing`/`.ok`.
        XCTAssertEqual(signals, [.authRequired, .refreshing, .ok])
    }

    func testMultipleAuthStateObserversAllReceiveSignals() async {
        // SwiftUI can construct a fresh ChatViewModel (and coordinator) while
        // @State retains the original, so a single rebindable callback would leave
        // the on-screen model's coordinator without auth signals. Every live
        // observer must receive every transition.
        seedStoredAuth(apiToken: "expiring", refreshToken: "stale-refresh", expiresIn: -60)
        let authManager = makeAuthManager()
        var firstSignals: [AuthManager.AuthStateSignal] = []
        var secondSignals: [AuthManager.AuthStateSignal] = []
        authManager.addAuthStateObserver { firstSignals.append($0) }
        authManager.addAuthStateObserver { secondSignals.append($0) }
        AuthBackendURLProtocol.respond { _ in .json("{}", statusCode: 401) }

        try? await authManager.refreshIfNeeded()

        XCTAssertEqual(firstSignals, [.ok, .refreshing, .authRequired])
        XCTAssertEqual(secondSignals, [.ok, .refreshing, .authRequired])
    }

    func testRemovedAuthStateObserverStopsReceivingSignalsWhileOthersContinue() async {
        // Deallocating one view model (which removes its observer by token) must not
        // break signal delivery to the still-live model.
        seedStoredAuth(apiToken: "expiring", refreshToken: "stale-refresh", expiresIn: -60)
        let authManager = makeAuthManager()
        var survivorSignals: [AuthManager.AuthStateSignal] = []
        var removedSignals: [AuthManager.AuthStateSignal] = []
        authManager.addAuthStateObserver { survivorSignals.append($0) }
        let removedToken = authManager.addAuthStateObserver { removedSignals.append($0) }
        authManager.removeAuthStateObserver(removedToken)
        AuthBackendURLProtocol.respond { _ in .json("{}", statusCode: 401) }

        try? await authManager.refreshIfNeeded()

        XCTAssertEqual(survivorSignals, [.ok, .refreshing, .authRequired])
        // The removed observer still received the immediate current-state (`.ok`)
        // delivered synchronously at registration, but nothing after removal.
        XCTAssertEqual(removedSignals, [.ok], "a removed observer must receive no signals after removal")
    }

    func testEstablishSessionPostsBearerTokenAndAcceptsCookieResponse() async throws {
        let authManager = makeAuthManager()
        AuthBackendURLProtocol.respond { request in
            XCTAssertEqual(request.httpMethod, "POST")
            XCTAssertEqual(request.url?.path, "/api/auth/token-session")
            XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer bridge-token")
            return .json("{}", headers: ["Set-Cookie": "session=abc123; Path=/; HttpOnly"])
        }

        try await authManager.establishSession(apiToken: "bridge-token")

        XCTAssertEqual(AuthBackendURLProtocol.requests.count, 1)
    }

    func testEstablishSessionMapsRejectedResponseToAuthRejected() async throws {
        let authManager = makeAuthManager()
        AuthBackendURLProtocol.respond { _ in
            .json("{}", statusCode: 403)
        }

        do {
            try await authManager.establishSession(apiToken: "bad-token")
            XCTFail("Expected establishSession to throw")
        } catch AuthError.authRejected {
            XCTAssertEqual(AuthBackendURLProtocol.requests.count, 1)
        }
    }

    func testEstablishSessionSurfacesAuthWallBeforeStatusHandling() async throws {
        let authManager = makeAuthManager()
        AuthBackendURLProtocol.respond { _ in
            .json("<html><body>Sign in</body></html>", statusCode: 403)
        }

        do {
            try await authManager.establishSession(apiToken: "valid-token")
            XCTFail("Expected session bridge markup to surface as an authentication wall")
        } catch AuthError.authWall {}
    }

    func testHandleCallbackSurfacesExchangeAuthWallBeforeStatusHandling() async throws {
        let authManager = makeAuthManager(websiteDataCleaner: {})
        authManager.codeVerifier = "pkce-verifier"
        AuthBackendURLProtocol.respond { request in
            XCTAssertEqual(request.url?.path, "/api/auth/exchange")
            return .json("<html><body>Sign in</body></html>", statusCode: 403)
        }

        let callbackURL = try XCTUnwrap(URL(string: "familyassistant://callback?code=auth-code"))
        await authManager.handleCallback(url: callbackURL)

        XCTAssertFalse(authManager.isAuthenticated)
        XCTAssertTrue(authManager.errorMessage?.contains("authentication wall detected") == true)
    }

    func testBootstrapSessionClearsLocalStateWhenRefreshIsRejected() async {
        seedStoredAuth(apiToken: "expired-api-token", refreshToken: "stored-refresh-token", expiresIn: -60)
        let authManager = makeAuthManager()
        AuthBackendURLProtocol.respond { request in
            XCTAssertEqual(request.url?.path, "/api/auth/refresh")
            return .json("{}", statusCode: 401)
        }

        await authManager.bootstrapSession()

        XCTAssertTrue(
            authManager.isAuthenticated,
            "shell must stay mounted so in-place sign-in can recover the session"
        )
        XCTAssertFalse(authManager.isBootstrapping)
        XCTAssertNil(KeychainHelper.readString(key: "fa_api_token"))
        XCTAssertNil(KeychainHelper.readString(key: "fa_refresh_token"))
        XCTAssertNil(UserDefaults.standard.string(forKey: "fa_token_expiry"))
        XCTAssertTrue(
            authManager.authRequired,
            "authRequired must be latched so in-place sign-in is presented"
        )
    }

    func testBootstrapKeepsSessionWhenGatewayRejectsBridgeButRefreshIsHonoured() async {
        seedStoredAuth(apiToken: "valid-api-token", refreshToken: "refresh-token", expiresIn: 7200)
        let authManager = makeAuthManager()
        AuthBackendURLProtocol.respond { request in
            if request.url?.path == "/api/auth/refresh" {
                return .json(#"{"api_token":"rotated","refresh_token":"refresh-token","expires_in":7200}"#)
            }
            XCTAssertEqual(request.url?.path, "/api/auth/token-session")
            return .json("Jwks remote fetch is failed", statusCode: 401, headers: ["Content-Type": "text/plain"])
        }

        await authManager.bootstrapSession()

        XCTAssertTrue(authManager.isAuthenticated)
        XCTAssertFalse(authManager.authRequired)
        XCTAssertEqual(KeychainHelper.readString(key: "fa_api_token"), "rotated")
        XCTAssertEqual(KeychainHelper.readString(key: "fa_refresh_token"), "refresh-token")
    }

    func testBootstrapSessionCompletesNormallyWhenSessionBridgeSucceeds() async {
        seedStoredAuth(apiToken: "valid-api-token", refreshToken: "refresh-token", expiresIn: 7200)
        let authManager = makeAuthManager()
        AuthBackendURLProtocol.respond { request in
            XCTAssertEqual(request.url?.path, "/api/auth/token-session")
            return .json("{}", headers: ["Set-Cookie": "session=abc123; Path=/; HttpOnly"])
        }

        await authManager.bootstrapSession()

        XCTAssertFalse(authManager.isBootstrapping)
        XCTAssertTrue(authManager.isAuthenticated)
        XCTAssertEqual(KeychainHelper.readString(key: "fa_api_token"), "valid-api-token")
    }

    func testWatchdogAbandonsAStallAndReturnsPromptly() async {
        let authManager = makeAuthManager()

        let start = Date()
        let completed = await authManager.runWithWatchdog(seconds: 0.2) {
            // A non-cancellable stall — a dispatch timer cannot be unstuck by task
            // cancellation, standing in for the WKWebsiteDataStore hand-off this
            // watchdog exists to survive. It resumes far past the watchdog budget,
            // so the test passes ONLY if runWithWatchdog abandons (does not await)
            // the operation; a cancel-then-await regression would wait the full
            // delay and fail the elapsed assertion. (It does eventually resume, to
            // avoid leaking the continuation.)
            await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
                DispatchQueue.global().asyncAfter(deadline: .now() + 5) {
                    continuation.resume()
                }
            }
        }
        let elapsed = Date().timeIntervalSince(start)

        XCTAssertFalse(completed, "watchdog should report the operation did not finish")
        XCTAssertLessThan(elapsed, 2, "watchdog should return shortly after its budget, not wait for the stall")
    }

    func testWatchdogReturnsTrueWhenOperationFinishesInTime() async {
        let authManager = makeAuthManager()

        let completed = await authManager.runWithWatchdog(seconds: 5) {
            try? await Task.sleep(nanoseconds: 10_000_000)
        }

        XCTAssertTrue(completed)
    }

    #if os(iOS)
    func testLoginSignsInWhenWebKitNeverTakesTheSessionCookies() async throws {
        let authManager = makeAuthManager(websiteDataCleaner: {})
        authManager.bootstrapWatchdogSeconds = 0.5
        webCookies.stallsWrites = true
        AuthBackendURLProtocol.respond { request in
            if request.url?.path == "/api/auth/exchange" {
                return .json(#"{"api_token":"login-token","refresh_token":"login-refresh","expires_in":3600}"#)
            }
            XCTAssertEqual(request.url?.path, "/api/auth/token-session")
            return .json("{}", headers: ["Set-Cookie": "session=login-cookie; Path=/; HttpOnly"])
        }
        authManager.codeVerifier = "pkce-verifier"
        authManager.isLoading = true
        let callbackURL = try XCTUnwrap(URL(string: "familyassistant://callback?code=login-code"))
        let callbackTask = Task { await authManager.handleCallback(url: callbackURL) }

        try await waitUntil(timeout: 5) { !authManager.isLoading }

        XCTAssertTrue(webCookies.hasStalledWrite, "the bridge must still be waiting on the cookie store")
        XCTAssertTrue(authManager.isAuthenticated)
        XCTAssertFalse(authManager.authRequired)
        XCTAssertNil(authManager.errorMessage)
        XCTAssertEqual(KeychainHelper.readString(key: "fa_api_token"), "login-token")
        webCookies.answerStalledWrites()
        await callbackTask.value
    }
    #endif

    func testLoginFailsWhenTheSessionBridgeIsRejected() async throws {
        let authManager = makeAuthManager(websiteDataCleaner: {})
        AuthBackendURLProtocol.respond { request in
            if request.url?.path == "/api/auth/exchange" {
                return .json(#"{"api_token":"login-token","refresh_token":"login-refresh","expires_in":3600}"#)
            }
            return .json("{}", statusCode: 401)
        }
        authManager.codeVerifier = "pkce-verifier"
        authManager.isLoading = true
        let callbackURL = try XCTUnwrap(URL(string: "familyassistant://callback?code=login-code"))

        await authManager.handleCallback(url: callbackURL)

        XCTAssertFalse(authManager.isAuthenticated)
        XCTAssertFalse(authManager.isLoading)
        XCTAssertEqual(authManager.errorMessage, "Authentication failed: \(AuthError.authRejected.localizedDescription)")
    }

    func testLogoutSignsOutWhenWebKitNeverFinishesClearingWebsiteData() async throws {
        seedStoredAuth(apiToken: "stored", refreshToken: "stored-refresh", expiresIn: 7200)
        AuthBackendURLProtocol.respond { _ in .json("{}") }
        var stalledCleanup: CheckedContinuation<Void, Never>?
        let authManager = makeAuthManager(websiteDataCleaner: {
            await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
                stalledCleanup = continuation
            }
        })
        authManager.bootstrapWatchdogSeconds = 0.5
        XCTAssertTrue(authManager.isAuthenticated)
        let logoutTask = Task { await authManager.logout() }

        try await waitUntil(timeout: 5) { !authManager.isAuthenticated }

        XCTAssertNotNil(stalledCleanup, "the cleanup must still be waiting on WebKit")
        XCTAssertFalse(authManager.isLoggingOut)
        XCTAssertFalse(authManager.authRequired)
        XCTAssertNil(KeychainHelper.readString(key: "fa_api_token"))
        XCTAssertNil(KeychainHelper.readString(key: "fa_refresh_token"))
        stalledCleanup?.resume()
        await logoutTask.value
    }

    func testStaleCookieSelectionDeletesOnlyOurOwnUnreplacedWrites() {
        let session = "session"
        let domain = "assistant.example.test"
        let path = "/"
        func cookie(_ value: String) -> HTTPCookie {
            HTTPCookie(properties: [
                .name: session, .value: value, .domain: domain, .path: path,
            ])!
        }
        let written = [cookie("OLD")]

        // Our write is still the live value -> delete it (stale, superseded).
        XCTAssertEqual(
            AuthManager.staleCookiesToDelete(written: written, live: [cookie("OLD")]).map(\.value),
            ["OLD"]
        )
        // A fresh login overwrote it with a new value -> never delete the new one.
        XCTAssertTrue(
            AuthManager.staleCookiesToDelete(written: written, live: [cookie("NEW")]).isEmpty
        )
        // Already gone (e.g. logout cleared the store) -> nothing to delete.
        XCTAssertTrue(
            AuthManager.staleCookiesToDelete(written: written, live: []).isEmpty
        )
    }

    func testAuthSupportTypesExposeExpectedUserFacingValues() {
        XCTAssertEqual(AuthError.invalidServerURL.errorDescription, "Invalid server URL")
        XCTAssertEqual(AuthError.exchangeFailed.errorDescription, "Failed to exchange authorization code")
        XCTAssertEqual(AuthError.authRejected.errorDescription, "Server rejected stored credentials")
        XCTAssertEqual(AuthError.noCredentials.errorDescription, "No stored credentials")
        XCTAssertTrue(AuthError.authWall.errorDescription?.contains("authentication wall detected") == true)
        XCTAssertEqual(
            AuthError.transient(underlying: nil).errorDescription,
            "Temporary network or server error"
        )
        XCTAssertTrue(
            AuthError.transient(underlying: URLError(.timedOut)).errorDescription?
                .contains("Temporary failure") == true
        )
        XCTAssertEqual(Data([0xFB, 0xFF]).base64URLEncoded, "-_8")
    }

    func testRefreshThresholdIsProportionalToTokenLifetime() {
        XCTAssertEqual(AuthManager.refreshThreshold(tokenTTL: nil), 3600)
        XCTAssertEqual(AuthManager.refreshThreshold(tokenTTL: 0), 3600)
        XCTAssertEqual(AuthManager.refreshThreshold(tokenTTL: 7200), 3600, "a long-lived token caps at the historical hour")
        XCTAssertEqual(AuthManager.refreshThreshold(tokenTTL: 1800), 900)

        XCTAssertTrue(AuthManager.shouldRefresh(remaining: 900, ttl: 1800))
        XCTAssertTrue(AuthManager.shouldRefresh(remaining: 899, ttl: 1800))
        XCTAssertFalse(AuthManager.shouldRefresh(remaining: 901, ttl: 1800))
    }

    func testShortLivedTokenRefreshesAtHalfLifetimeNotFixedHour() async throws {
        // A one-hour token with 45 minutes left is fresh under a proportional
        // half-lifetime threshold, though the old fixed check would have
        // refreshed it on nearly every call.
        seedStoredAuth(apiToken: "short-lived", refreshToken: "the-refresh", expiresIn: 2700)
        UserDefaults.standard.set(3600, forKey: "fa_token_lifetime")
        let authManager = makeAuthManager()
        AuthBackendURLProtocol.respond { _ in
            XCTFail("A token past its proportional threshold must not be refreshed early")
            return .json("{}")
        }

        try await authManager.refreshIfNeeded()

        XCTAssertTrue(AuthBackendURLProtocol.requests.isEmpty)
    }

    func testShortLivedTokenPastHalfLifetimeStillRefreshes() async throws {
        // Half of the one-hour lifetime has elapsed: the token is due even
        // though it still has ~29 minutes left.
        seedStoredAuth(apiToken: "short-lived", refreshToken: "the-refresh", expiresIn: 1740)
        UserDefaults.standard.set(3600, forKey: "fa_token_lifetime")
        let authManager = makeAuthManager()
        AuthBackendURLProtocol.respond { _ in
            .json(#"{"api_token":"rotated","refresh_token":"rotated-refresh","expires_in":3600}"#)
        }

        try await authManager.refreshIfNeeded()

        let refreshPosts = AuthBackendURLProtocol.requests.filter { $0.url?.path == "/api/auth/refresh" }
        XCTAssertEqual(refreshPosts.count, 1)
        XCTAssertEqual(KeychainHelper.readString(key: "fa_api_token"), "rotated")
    }

    func testMissingLifetimeFallsBackToHistoricalHourThreshold() async throws {
        // No stored lifetime (pre-proportional credentials): remaining time above
        // an hour must skip the refresh exactly as before.
        seedStoredAuth(apiToken: "legacy", refreshToken: "the-refresh", expiresIn: 5400)
        let authManager = makeAuthManager()
        AuthBackendURLProtocol.respond { _ in
            XCTFail("A legacy token over an hour from expiry must not be refreshed")
            return .json("{}")
        }

        try await authManager.refreshIfNeeded()

        XCTAssertTrue(AuthBackendURLProtocol.requests.isEmpty)
    }

    func testStaleRefreshRejectionDoesNotClearOrPoisonReplacementSession() async throws {
        // Session A starts a refresh and holds it on a bounded one-shot gate.
        seedStoredAuth(apiToken: "session-a-expired", refreshToken: "session-a-refresh", expiresIn: -60)
        let authManager = makeAuthManager(websiteDataCleaner: {})
        let refreshGate = AuthBackendURLProtocol.installOneShotGate(forPath: "/api/auth/refresh")

        AuthBackendURLProtocol.respond { request in
            switch request.url?.path {
            case "/api/auth/refresh":
                return .json("{}", statusCode: 401)
            case "/api/auth/exchange":
                return .json(#"{"api_token":"session-b-token","refresh_token":"session-b-refresh","expires_in":3600}"#)
            case "/api/auth/token-session":
                return .json("{}")
            default:
                XCTFail("Unexpected path: \(request.url?.path ?? "<nil>")")
                return .json("{}", statusCode: 404)
            }
        }

        let staleRefreshTask = Task<Error?, Never> {
            do {
                _ = try await authManager.validAccessToken()
                return nil
            } catch {
                return error
            }
        }
        try await waitUntil(timeout: 2) { refreshGate.hasEntered }

        // Start replacement session B via login callback while A's refresh is still in flight.
        authManager.codeVerifier = "pkce-verifier"
        let callbackURL = try XCTUnwrap(URL(string: "familyassistant://callback?code=auth-code-b"))
        await authManager.handleCallback(url: callbackURL)
        XCTAssertTrue(authManager.isAuthenticated)
        XCTAssertFalse(authManager.authRequired)

        // Request B's token BEFORE releasing A: B must not coalesce onto A's in-flight refresh.
        let tokenBeforeRelease = try await authManager.validAccessToken()
        XCTAssertEqual(tokenBeforeRelease, "session-b-token")

        // Now release A's held refresh with 401.
        refreshGate.signal()
        let staleError = await staleRefreshTask.value
        XCTAssertFalse(refreshGate.didTimeOut)
        XCTAssertNotNil(staleError)

        // Session B must stay authenticated and retain its credentials.
        XCTAssertTrue(authManager.isAuthenticated)
        XCTAssertFalse(authManager.authRequired)
        XCTAssertEqual(KeychainHelper.readString(key: "fa_api_token"), "session-b-token")
        XCTAssertEqual(KeychainHelper.readString(key: "fa_refresh_token"), "session-b-refresh")
        let tokenAfterRelease = try await authManager.validAccessToken()
        XCTAssertEqual(tokenAfterRelease, "session-b-token")
    }

    func testReplacementSessionRefreshesIndependentlyAndIgnoresStaleSuccess() async throws {
        seedStoredAuth(apiToken: "session-a-expired", refreshToken: "session-a-refresh", expiresIn: -60)
        let authManager = makeAuthManager(websiteDataCleaner: {})
        let staleGate = AuthBackendURLProtocol.installOneShotGate(forPath: "/api/auth/refresh")

        AuthBackendURLProtocol.respond { request in
            XCTAssertEqual(request.url?.path, "/api/auth/refresh")
            let payload = try XCTUnwrap(Self.jsonObject(from: request) as? [String: String])
            if payload["refresh_token"] == "session-a-refresh" {
                return .json(#"{"api_token":"stale-a-rotated","refresh_token":"stale-a-refresh","expires_in":7200}"#)
            }
            XCTAssertEqual(payload["refresh_token"], "session-b-refresh")
            return .json(#"{"api_token":"session-b-rotated","refresh_token":"session-b-refresh-2","expires_in":7200}"#)
        }

        let staleRefreshTask = Task<Error?, Never> {
            do {
                try await authManager.refreshIfNeeded()
                return nil
            } catch {
                return error
            }
        }
        try await waitUntil(timeout: 2) { staleGate.hasEntered }

        // Start session B and mark its token already due, then request B's token
        // before releasing A. Because the gate is one-shot, B's refresh proceeds immediately.
        try authManager.installWatchCredentials(WatchCredentials(
            serverURL: serverURL,
            phoneSessionID: "phone-session-b",
            tokens: TokenResponse(apiToken: "session-b-due", refreshToken: "session-b-refresh", expiresIn: 3600)
        ))
        UserDefaults.standard.set(
            ISO8601DateFormatter().string(from: Date().addingTimeInterval(-60)),
            forKey: "fa_token_expiry"
        )

        let tokenB = try await authManager.validAccessToken()
        XCTAssertEqual(tokenB, "session-b-rotated")

        staleGate.signal()
        let staleError = await staleRefreshTask.value
        XCTAssertFalse(staleGate.didTimeOut)
        guard case AuthError.noCredentials? = staleError else {
            return XCTFail("Expected AuthError.noCredentials for superseded refresh, got \(String(describing: staleError))")
        }

        XCTAssertTrue(authManager.isAuthenticated)
        XCTAssertFalse(authManager.authRequired)
        XCTAssertEqual(KeychainHelper.readString(key: "fa_api_token"), "session-b-rotated")
        XCTAssertEqual(KeychainHelper.readString(key: "fa_refresh_token"), "session-b-refresh-2")
    }

    private func assertLogoutWinsOverSuspendedCallback(
        gatePath: String,
        preseedReauth: Bool = false,
        respond: @escaping AuthBackendURLProtocol.Handler
    ) async throws {
        if preseedReauth {
            seedStoredAuth(apiToken: "expired-token", refreshToken: "expired-refresh", expiresIn: -60)
        } else {
            for key in ["fa_api_token", "fa_refresh_token"] {
                KeychainHelper.delete(key: key)
            }
            for key in ["fa_token_expiry", "fa_server_url"] {
                UserDefaults.standard.removeObject(forKey: key)
            }
        }

        let authManager = makeAuthManager(websiteDataCleaner: {})
        if preseedReauth {
            authManager.markAuthRequired()
            XCTAssertTrue(authManager.isAuthenticated)
            XCTAssertTrue(authManager.authRequired)
        }

        let gate = AuthBackendURLProtocol.installOneShotGate(forPath: gatePath)
        AuthBackendURLProtocol.respond(with: respond)

        authManager.codeVerifier = "pkce-verifier"
        authManager.isLoading = true
        let callbackURL = try XCTUnwrap(URL(string: "familyassistant://callback?code=login-code"))
        let callbackTask = Task {
            await authManager.handleCallback(url: callbackURL)
        }

        try await waitUntil(timeout: 2) { gate.hasEntered }
        await authManager.logout()
        XCTAssertFalse(authManager.isAuthenticated)
        XCTAssertFalse(authManager.authRequired)

        gate.signal()
        await callbackTask.value
        XCTAssertFalse(gate.didTimeOut)

        XCTAssertFalse(authManager.isAuthenticated)
        XCTAssertFalse(authManager.authRequired)
        XCTAssertFalse(authManager.isLoading)
        XCTAssertNil(authManager.errorMessage)
        XCTAssertNil(KeychainHelper.readString(key: "fa_api_token"))
        XCTAssertNil(KeychainHelper.readString(key: "fa_refresh_token"))
    }

    func testLogoutWinsOverSuspendedLoginBridge() async throws {
        for (preseedReauth, bridgeResponse) in [
            (true, AuthMockResponse.json("{}", headers: ["Set-Cookie": "session=stale-login-cookie; Path=/; HttpOnly"])),
            (false, AuthMockResponse.json("{}", statusCode: 401)),
        ] {
            try await assertLogoutWinsOverSuspendedCallback(
                gatePath: "/api/auth/token-session",
                preseedReauth: preseedReauth
            ) { request in
                switch request.url?.path {
                case "/api/auth/exchange":
                    return .json(#"{"api_token":"login-token","refresh_token":"login-refresh","expires_in":3600}"#)
                case "/api/auth/token-session":
                    return bridgeResponse
                case "/api/auth/logout":
                    return .json("{}")
                default:
                    XCTFail("Unexpected path: \(request.url?.path ?? "<nil>")")
                    return .json("{}", statusCode: 404)
                }
            }
        }

        #if os(iOS)
        let staleCookies = webCookies.cookies.filter {
            $0.domain == "assistant.example.test" && $0.value == "stale-login-cookie"
        }
        XCTAssertTrue(staleCookies.isEmpty, "superseded login bridge must not persist session cookies")
        #endif
    }

    func testLogoutWinsOverSuspendedCodeExchange() async throws {
        try await assertLogoutWinsOverSuspendedCallback(gatePath: "/api/auth/exchange") { request in
            switch request.url?.path {
            case "/api/auth/exchange":
                return .json(#"{"api_token":"stale-exchange-token","refresh_token":"stale-exchange-refresh","expires_in":3600}"#)
            case "/api/auth/token-session":
                XCTFail("Superseded login must not run token-session bridge")
                return .json("{}")
            default:
                return .json("{}")
            }
        }
        XCTAssertFalse(AuthBackendURLProtocol.requests.contains { $0.url?.path == "/api/auth/token-session" })
    }

    func testLogoutCompletesWhenValidAccessTokenRunsMidLogout() async {
        seedStoredAuth(apiToken: "active-token", refreshToken: "active-refresh", expiresIn: 7200)
        AuthBackendURLProtocol.respond { _ in .json("{}") }
        weak var weakAuth: AuthManager?
        let authManager = makeAuthManager(websiteDataCleaner: {
            // Simulate a background activity-stream ping calling validAccessToken() (or
            // markAuthRequired()) after logout deleted credentials, while logout is still
            // awaiting WebKit cleanup.
            _ = try? await weakAuth?.validAccessToken()
            weakAuth?.markAuthRequired()
        })
        weakAuth = authManager
        XCTAssertTrue(authManager.isAuthenticated)

        await authManager.logout()

        XCTAssertFalse(authManager.isAuthenticated, "missing-credentials check mid-logout must not keep shell authenticated")
        XCTAssertFalse(authManager.authRequired, "logout must finish without leaving user at re-auth cover")
        XCTAssertNil(KeychainHelper.readString(key: "fa_api_token"))
        XCTAssertNil(KeychainHelper.readString(key: "fa_refresh_token"))
    }

    func testInstallWatchCredentialsMidLogoutIsNotClearedWhenLogoutFinishes() async throws {
        seedStoredAuth(apiToken: "old-token", refreshToken: "old-refresh", expiresIn: 7200)
        AuthBackendURLProtocol.respond { _ in .json("{}") }
        weak var weakAuth: AuthManager?
        let authManager = makeAuthManager(websiteDataCleaner: {
            try? weakAuth?.installWatchCredentials(WatchCredentials(
                serverURL: "https://assistant.example.test",
                phoneSessionID: "replacement-phone",
                tokens: TokenResponse(apiToken: "replacement-token", refreshToken: "replacement-refresh", expiresIn: 3600)
            ))
        })
        weakAuth = authManager

        await authManager.logout()

        XCTAssertTrue(authManager.isAuthenticated)
        XCTAssertFalse(authManager.authRequired)
        XCTAssertEqual(KeychainHelper.readString(key: "fa_api_token"), "replacement-token")
    }

    private func waitUntil(
        timeout: TimeInterval = 2,
        predicate: @escaping () -> Bool
    ) async throws {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if predicate() {
                return
            }
            try await Task.sleep(nanoseconds: 20_000_000)
        }
        XCTFail("Timed out waiting for predicate")
    }

    private func makeAuthManager(
        websiteDataCleaner: (@MainActor () async -> Void)? = nil
    ) -> AuthManager {
        let authManager = AuthManager(websiteDataCleaner: websiteDataCleaner)
        authManager.serverURL = serverURL
        #if os(iOS)
        let cookieStore: FakeWebCookieStore = webCookies
        authManager.webCookieStore = { cookieStore }
        #endif
        return authManager
    }

    private func seedStoredAuth(apiToken: String, refreshToken: String, expiresIn: TimeInterval) {
        KeychainHelper.save(key: "fa_api_token", string: apiToken)
        KeychainHelper.save(key: "fa_refresh_token", string: refreshToken)
        UserDefaults.standard.set(
            ISO8601DateFormatter().string(from: Date().addingTimeInterval(expiresIn)),
            forKey: "fa_token_expiry"
        )
    }

    private func resetStoredAuth() {
        UserDefaults.standard.removeObject(forKey: "fa_paired_phone_session")
        UserDefaults.standard.removeObject(forKey: "fa_companion_session_id")
        KeychainHelper.delete(key: "fa_api_token")
        KeychainHelper.delete(key: "fa_refresh_token")
        UserDefaults.standard.removeObject(forKey: "fa_token_expiry")
        UserDefaults.standard.removeObject(forKey: "fa_token_lifetime")
        UserDefaults.standard.removeObject(forKey: "fa_server_url")
    }

    private static func jsonObject(from request: URLRequest) throws -> Any {
        let bodyData = try XCTUnwrap(request.httpBody ?? Data(reading: request.httpBodyStream))
        return try JSONSerialization.jsonObject(with: bodyData)
    }
}

#if os(iOS)
/// An in-memory stand-in for WebKit's cookie store. Like WebKit's, it keeps one
/// cookie per name, domain and path.
@MainActor
private final class FakeWebCookieStore: WebCookieStoring {
    private(set) var cookies: [HTTPCookie] = []
    /// While set, writes wait for ``answerStalledWrites()`` and ignore task
    /// cancellation, as WebKit's do when its networking process does not answer.
    var stallsWrites = false
    private var stalledWrites: [CheckedContinuation<Void, Never>] = []

    var hasStalledWrite: Bool {
        !stalledWrites.isEmpty
    }

    func setCookie(_ cookie: HTTPCookie) async {
        if stallsWrites {
            await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
                stalledWrites.append(continuation)
            }
        }
        cookies.removeAll { Self.sameSlot($0, cookie) }
        cookies.append(cookie)
    }

    func answerStalledWrites() {
        stallsWrites = false
        let writes = stalledWrites
        stalledWrites = []
        for write in writes {
            write.resume()
        }
    }

    func allCookies() async -> [HTTPCookie] {
        cookies
    }

    func deleteCookie(_ cookie: HTTPCookie) async {
        cookies.removeAll { Self.sameSlot($0, cookie) }
    }

    private static func sameSlot(_ lhs: HTTPCookie, _ rhs: HTTPCookie) -> Bool {
        lhs.name == rhs.name && lhs.domain == rhs.domain && lhs.path == rhs.path
    }
}
#endif

private final class BoundedResponseGate: @unchecked Sendable {
    private let lock = NSLock()
    private var entered = false
    private var released = false
    private var timedOut = false
    private var completion: (() -> Void)?

    var hasEntered: Bool {
        lock.withLock { entered }
    }

    var didTimeOut: Bool {
        lock.withLock { timedOut }
    }

    func signal() {
        let action: (() -> Void)? = lock.withLock {
            guard !released else { return nil }
            released = true
            let cb = completion
            completion = nil
            return cb
        }
        if let action {
            DispatchQueue.global().async { action() }
        }
    }

    func park(timeout: TimeInterval = 5, action: @escaping () -> Void) {
        let runImmediately: Bool = lock.withLock {
            entered = true
            if released {
                return true
            }
            completion = action
            return false
        }
        if runImmediately {
            DispatchQueue.global().async { action() }
            return
        }
        DispatchQueue.global().asyncAfter(deadline: .now() + timeout) { [weak self] in
            guard let self else { return }
            let timedOutAction: (() -> Void)? = self.lock.withLock {
                guard !self.released else { return nil }
                self.released = true
                self.timedOut = true
                let cb = self.completion
                self.completion = nil
                return cb
            }
            timedOutAction?()
        }
    }
}

private final class AuthBackendURLProtocol: URLProtocol {
    typealias Handler = (URLRequest) throws -> AuthMockResponse

    private static let lock = NSLock()
    private static var handler: Handler?
    private static var recordedRequests: [URLRequest] = []
    /// When set, the next matching request parks on this bounded one-shot gate
    /// before producing a response (without blocking CFNetwork's custom-protocol queue),
    /// so a test can hold a request in flight while concurrent requests proceed.
    private static var responseGate: BoundedResponseGate?
    private static var oneShotGates: [(path: String, gate: BoundedResponseGate)] = []

    private let stateLock = NSLock()
    private var cancelled = false

    static var requests: [URLRequest] {
        lock.withLock { recordedRequests }
    }

    static func respond(with handler: @escaping Handler) {
        lock.withLock {
            self.handler = handler
        }
    }

    static func installResponseGate() -> BoundedResponseGate {
        let gate = BoundedResponseGate()
        lock.withLock { self.responseGate = gate }
        return gate
    }

    static func installOneShotGate(forPath path: String) -> BoundedResponseGate {
        let gate = BoundedResponseGate()
        lock.withLock { self.oneShotGates.append((path: path, gate: gate)) }
        return gate
    }

    static func reset() {
        let pendingGates: [BoundedResponseGate] = lock.withLock {
            let gates = (responseGate.map { [$0] } ?? []) + oneShotGates.map(\.gate)
            self.handler = nil
            self.recordedRequests = []
            self.responseGate = nil
            self.oneShotGates = []
            return gates
        }
        for gate in pendingGates {
            gate.signal()
        }
    }

    override class func canInit(with request: URLRequest) -> Bool {
        request.url?.host == "assistant.example.test"
    }

    override class func canonicalRequest(for request: URLRequest) -> URLRequest {
        request
    }

    override func startLoading() {
        let (handler, gate): (Handler?, BoundedResponseGate?) = Self.lock.withLock {
            Self.recordedRequests.append(request)
            let path = request.url?.path ?? ""
            let matchedGate: BoundedResponseGate?
            if let index = Self.oneShotGates.firstIndex(where: { $0.path == path }) {
                matchedGate = Self.oneShotGates.remove(at: index).gate
            } else if let legacyGate = Self.responseGate {
                Self.responseGate = nil
                matchedGate = legacyGate
            } else {
                matchedGate = nil
            }
            return (Self.handler, matchedGate)
        }

        let deliver = { [self] in
            let isCancelled = self.stateLock.withLock { self.cancelled }
            guard !isCancelled else { return }

            guard let handler else {
                self.client?.urlProtocol(self, didFailWithError: URLError(.badServerResponse))
                return
            }

            do {
                let response = try handler(self.request)
                self.client?.urlProtocol(self, didReceive: response.urlResponse(for: self.request), cacheStoragePolicy: .notAllowed)
                self.client?.urlProtocol(self, didLoad: response.data)
                self.client?.urlProtocolDidFinishLoading(self)
            } catch {
                self.client?.urlProtocol(self, didFailWithError: error)
            }
        }

        if let gate {
            gate.park(timeout: 5, action: deliver)
        } else {
            deliver()
        }
    }

    override func stopLoading() {
        stateLock.withLock { cancelled = true }
    }
}

private struct AuthMockResponse {
    let statusCode: Int
    let data: Data
    let headers: [String: String]

    static func json(
        _ json: String,
        statusCode: Int = 200,
        headers: [String: String] = [:]
    ) -> AuthMockResponse {
        AuthMockResponse(statusCode: statusCode, data: Data(json.utf8), headers: headers)
    }

    func urlResponse(for request: URLRequest) -> HTTPURLResponse {
        var headerFields = headers
        headerFields["Content-Type"] = headerFields["Content-Type"] ?? "application/json"
        return HTTPURLResponse(
            url: request.url!,
            statusCode: statusCode,
            httpVersion: "HTTP/1.1",
            headerFields: headerFields
        )!
    }
}
