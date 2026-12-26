import SwiftUI
import WebKit

@Observable
final class WebViewState {
    var title: String = ""

    fileprivate var webView: WKWebView?
}

struct WebViewContainer: UIViewRepresentable {
    let url: URL
    let serverBaseURL: URL
    let webViewState: WebViewState
    let onInternalNavigation: (URL) -> Bool

    func makeUIView(context: Context) -> WKWebView {
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .default()
        config.allowsInlineMediaPlayback = true
        config.userContentController.addUserScript(Self.nativeNavigationScript)
        config.userContentController.add(context.coordinator, name: Self.nativeNavigationMessageName)

        let webView = WKWebView(frame: .zero, configuration: config)
        webView.navigationDelegate = context.coordinator
        webView.allowsBackForwardNavigationGestures = true

        // Pull-to-refresh
        let refreshControl = UIRefreshControl()
        refreshControl.addTarget(
            context.coordinator,
            action: #selector(Coordinator.handleRefresh(_:)),
            for: .valueChanged
        )
        webView.scrollView.refreshControl = refreshControl

        webViewState.webView = webView
        webView.load(URLRequest(url: url))

        return webView
    }

    func updateUIView(_ webView: WKWebView, context: Context) {
        context.coordinator.serverBaseURL = serverBaseURL
        context.coordinator.onInternalNavigation = onInternalNavigation
    }

    static func dismantleUIView(_ uiView: WKWebView, coordinator: Coordinator) {
        uiView.configuration.userContentController.removeScriptMessageHandler(
            forName: Self.nativeNavigationMessageName
        )
        if coordinator.state.webView === uiView {
            coordinator.state.webView = nil
        }
    }

    func makeCoordinator() -> Coordinator {
        Coordinator(
            state: webViewState,
            serverBaseURL: serverBaseURL,
            onInternalNavigation: onInternalNavigation
        )
    }

    private static let nativeNavigationMessageName = "familyAssistantNativeNavigation"

    private static let nativeNavigationScript = WKUserScript(
        source: """
        (() => {
          if (window.__familyAssistantNativeNavigationInstalled) {
            return;
          }
          window.__familyAssistantNativeNavigationInstalled = true;

          const postLocation = () => {
            try {
              window.webkit.messageHandlers.familyAssistantNativeNavigation.postMessage(window.location.href);
            } catch (_) {
              // WebKit may not expose the bridge in every loading context.
            }
          };

          const postSoon = () => window.setTimeout(postLocation, 0);
          const originalPushState = window.history.pushState;
          const originalReplaceState = window.history.replaceState;

          window.history.pushState = function() {
            const result = originalPushState.apply(this, arguments);
            postSoon();
            return result;
          };

          window.history.replaceState = function() {
            const result = originalReplaceState.apply(this, arguments);
            postSoon();
            return result;
          };

          window.addEventListener("popstate", postSoon);
        })();
        """,
        injectionTime: .atDocumentEnd,
        forMainFrameOnly: true
    )

    final class Coordinator: NSObject, WKNavigationDelegate, WKScriptMessageHandler {
        let state: WebViewState
        var serverBaseURL: URL
        var onInternalNavigation: (URL) -> Bool
        private let openExternalURL: (URL) -> Void

        init(
            state: WebViewState,
            serverBaseURL: URL,
            onInternalNavigation: @escaping (URL) -> Bool,
            openExternalURL: @escaping (URL) -> Void = { UIApplication.shared.open($0) }
        ) {
            self.state = state
            self.serverBaseURL = serverBaseURL
            self.onInternalNavigation = onInternalNavigation
            self.openExternalURL = openExternalURL
        }

        @objc func handleRefresh(_ refreshControl: UIRefreshControl) {
            state.webView?.reload()
            // End refreshing after a short delay to let the page start loading
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
                refreshControl.endRefreshing()
            }
        }

        // Update navigation state when pages load
        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
            updateState(webView)
        }

        func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) {
            updateState(webView)
        }

        func webView(
            _ webView: WKWebView,
            decidePolicyFor navigationAction: WKNavigationAction,
            decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
        ) {
            decisionHandler(
                navigationPolicy(
                    for: navigationAction.request.url,
                    navigationType: navigationAction.navigationType,
                    isMainFrame: navigationAction.targetFrame?.isMainFrame == true,
                    loadURL: { webView.load(URLRequest(url: $0)) }
                )
            )
        }

        func navigationPolicy(
            for url: URL?,
            navigationType: WKNavigationType,
            isMainFrame: Bool,
            loadURL: (URL) -> Void
        ) -> WKNavigationActionPolicy {
            if navigationType == .linkActivated, let url {
                let isHTTP = url.scheme == "http" || url.scheme == "https"
                guard isHTTP, url.matchesOrigin(of: serverBaseURL) else {
                    openExternalURL(url)
                    return .cancel
                }

                let appURL = EmbeddedWebRoute.appURL(url, relativeTo: serverBaseURL)
                if onInternalNavigation(appURL) {
                    return .cancel
                }
            }
            if let url, isMainFrame {
                let embeddedURL = EmbeddedWebRoute.pageURL(url, relativeTo: serverBaseURL)
                if embeddedURL != url {
                    loadURL(embeddedURL)
                    return .cancel
                }
            }
            return .allow
        }

        func userContentController(
            _ userContentController: WKUserContentController,
            didReceive message: WKScriptMessage
        ) {
            guard message.name == WebViewContainer.nativeNavigationMessageName,
                  let value = message.body as? String,
                  let url = URL(string: value)
            else {
                return
            }

            if handleInternalNavigation(url) {
                // The location change reached us via the SPA's history.pushState,
                // which already navigated *this* (source) web view before the
                // native router took over (e.g. switched tabs). Undo that history
                // entry so the source tab is left showing the page it had, not
                // the destination we routed to natively.
                let webView = state.webView
                webView?.stopLoading()
                if webView?.canGoBack == true {
                    webView?.goBack()
                }
            }
        }

        private func updateState(_ webView: WKWebView) {
            state.title = webView.title ?? ""
        }

        private func handleInternalNavigation(_ url: URL) -> Bool {
            guard url.scheme == "http" || url.scheme == "https",
                  url.matchesOrigin(of: serverBaseURL)
            else {
                return false
            }
            return onInternalNavigation(EmbeddedWebRoute.appURL(url, relativeTo: serverBaseURL))
        }
    }
}
