import SwiftUI

struct WatchRootView: View {
    @Environment(AuthManager.self) private var auth
    @Environment(WatchAuthentication.self) private var watchAuthentication

    @State private var chatViewModel: WatchChatViewModel?
    @State private var speaker = WatchSpeechSpeaker()
    @State private var showVoice = false
    @State private var voiceStartRequested = false

    var body: some View {
        Group {
            if auth.isBootstrapping {
                ProgressView("Signing in…")
            } else if !auth.isAuthenticated || auth.authRequired {
                NavigationStack {
                    WatchSetupView()
                }
            } else {
                NavigationStack {
                    Group {
                        if let chatViewModel {
                            WatchChatView(
                                viewModel: chatViewModel,
                                speaker: speaker,
                                onOpenVoice: { showVoice = true }
                            )
                        } else {
                            ProgressView()
                        }
                    }
                    .navigationDestination(isPresented: $showVoice) {
                        WatchVoiceView(startRequested: $voiceStartRequested)
                    }
                }
                .task {
                    if chatViewModel == nil {
                        chatViewModel = WatchChatViewModel(api: ChatAPIClient(authManager: auth))
                    }
                }
            }
        }
        .onOpenURL { url in
            if WatchVoiceLaunch.opensVoice(url) {
                speaker.stop()
                voiceStartRequested = true
                showVoice = true
            }
        }
        .onChange(of: auth.authRequired) { _, required in
            if required {
                speaker.stop()
                showVoice = false
                voiceStartRequested = false
                chatViewModel = nil
            }
        }
    }
}

struct WatchSetupView: View {
    @Environment(WatchAuthentication.self) private var watchAuthentication

    var body: some View {
        ScrollView {
            VStack(spacing: 12) {
                Image(systemName: "iphone.and.arrow.forward").font(.title)
                Text("Sign in to Family Assistant on your paired iPhone.")
                    .font(.footnote)
                Button("Set up with iPhone") { watchAuthentication.connect() }
                    .disabled(watchAuthentication.isConnecting)
                if watchAuthentication.isConnecting {
                    ProgressView("Connecting to iPhone…")
                }
                if let message = watchAuthentication.message {
                    Text(message).font(.footnote)
                }
            }
            .padding(.horizontal)
        }
        .navigationTitle("Assistant")
    }
}
