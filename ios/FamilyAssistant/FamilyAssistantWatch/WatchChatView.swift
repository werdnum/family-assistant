import SwiftUI

struct WatchChatView: View {
    @Bindable var viewModel: WatchChatViewModel
    var speaker: WatchSpeechSpeaker
    var onOpenVoice: () -> Void

    @State private var showConversations = false
    @State private var showKeyboard = false

    private let bottomAnchorID = "watch-chat-bottom"

    var body: some View {
        ScrollViewReader { proxy in
            ScrollView {
                VStack(alignment: .leading, spacing: 8) {
                    if viewModel.isLoading && viewModel.messages.isEmpty {
                        HStack(spacing: 8) {
                            ProgressView()
                            Text("Loading…")
                                .font(.footnote)
                                .foregroundStyle(.secondary)
                        }
                        .frame(maxWidth: .infinity, alignment: .center)
                        .padding(.vertical, 16)
                    } else if viewModel.messages.isEmpty {
                        emptyState
                    } else {
                        ForEach(viewModel.messages) { message in
                            messageRow(message)
                                .id(message.id)
                        }
                    }

                    if let toolLabel = viewModel.activeToolLabel {
                        HStack(spacing: 6) {
                            ProgressView()
                                .controlSize(.mini)
                            Text(toolLabel)
                                .font(.caption2)
                                .foregroundStyle(.secondary)
                        }
                        .padding(.horizontal, 4)
                    }

                    ForEach(viewModel.pendingConfirmations) { confirmation in
                        confirmationCard(confirmation)
                    }

                    if let errorMessage = viewModel.errorMessage {
                        errorBanner(errorMessage)
                    }

                    composerBar
                        .id(bottomAnchorID)
                }
                .padding(.horizontal, 4)
                .padding(.bottom, 6)
            }
            .onChange(of: viewModel.messages.count) { _, _ in
                scrollToBottom(proxy)
            }
            .onChange(of: viewModel.messages.last?.text) { _, _ in
                scrollToBottom(proxy)
            }
            .onChange(of: viewModel.pendingConfirmations.count) { _, _ in
                scrollToBottom(proxy)
            }
        }
        .navigationTitle(viewModel.activeTitle)
        .toolbar {
            ToolbarItem(placement: .topBarLeading) {
                Button {
                    showConversations = true
                } label: {
                    Image(systemName: "list.bullet")
                }
                .accessibilityLabel(
                    viewModel.waitingThreadCount > 0
                        ? "Chats, \(viewModel.waitingThreadCount) waiting"
                        : "Chats"
                )
            }
            ToolbarItem(placement: .topBarTrailing) {
                Button {
                    speaker.stop()
                    onOpenVoice()
                } label: {
                    Image(systemName: "mic.fill")
                }
                .accessibilityLabel("Start Voice")
            }
        }
        .sheet(isPresented: $showConversations) {
            WatchConversationsView(viewModel: viewModel, speaker: speaker)
        }
        .fullScreenCover(isPresented: $showKeyboard) {
            WatchKeyboardView(
                text: $viewModel.draft,
                vocabulary: viewModel.threads.map(\.displayTitle),
                onSend: { Task { await viewModel.sendDraft() } }
            )
        }
        .task {
            viewModel.onCompletedReply = { [weak speaker] reply in
                guard let speaker, speaker.autoSpeak else { return }
                speaker.speak(markdown: reply, messageID: "auto-\(UUID().uuidString)")
            }
            await viewModel.loadIfNeeded()
        }
        .onDisappear {
            speaker.stop()
        }
    }

    private var emptyState: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Ask Family Assistant")
                .font(.headline)
            Text("Type or dictate below, or tap Voice to talk.")
                .font(.caption2)
                .foregroundStyle(.secondary)

            HStack(spacing: 6) {
                if viewModel.homeEnabled {
                    Button {
                        Task { await viewModel.openHome() }
                    } label: {
                        Label("Home", systemImage: "house")
                            .font(.caption2)
                            .lineLimit(1)
                    }
                    .buttonStyle(.bordered)
                }

                if viewModel.waitingThreadCount > 0 || !viewModel.threads.isEmpty || !viewModel.recentConversations.isEmpty {
                    Button {
                        showConversations = true
                    } label: {
                        if viewModel.waitingThreadCount > 0 {
                            Label("\(viewModel.waitingThreadCount) open", systemImage: "bubble.left.and.bubble.right")
                                .font(.caption2)
                                .lineLimit(1)
                        } else {
                            Label("Recent", systemImage: "clock")
                                .font(.caption2)
                                .lineLimit(1)
                        }
                    }
                    .buttonStyle(.bordered)
                }
            }
        }
        .padding(.vertical, 8)
    }

    @ViewBuilder
    private func messageRow(_ message: WatchChatMessage) -> some View {
        switch message.role {
        case .user:
            HStack {
                Spacer(minLength: 16)
                Text(message.text)
                    .font(.footnote)
                    .foregroundStyle(.white)
                    .padding(.horizontal, 10)
                    .padding(.vertical, 7)
                    .background(Color.blue, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
            }

        case .assistant:
            VStack(alignment: .leading, spacing: 4) {
                if message.echoedFromThread != nil {
                    Text("From thread")
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }

                if message.isStreaming && message.text.isEmpty {
                    HStack(spacing: 6) {
                        ProgressView()
                            .controlSize(.mini)
                        Text("Thinking…")
                            .font(.caption2)
                            .foregroundStyle(.secondary)
                    }
                    .padding(.horizontal, 10)
                    .padding(.vertical, 8)
                    .background(Color.gray.opacity(0.24), in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                } else {
                    VStack(alignment: .leading, spacing: 4) {
                        markdownText(message.text)
                            .font(.footnote)
                            .frame(maxWidth: .infinity, alignment: .leading)

                        if !message.isStreaming {
                            HStack {
                                Spacer()
                                Button {
                                    speaker.toggleSpeak(markdown: message.text, messageID: message.id)
                                } label: {
                                    Image(systemName: speaker.speakingMessageID == message.id ? "stop.fill" : "speaker.wave.2")
                                        .font(.caption2)
                                        .foregroundStyle(.secondary)
                                }
                                .buttonStyle(.plain)
                                .accessibilityLabel(speaker.speakingMessageID == message.id ? "Stop speaking" : "Speak reply")
                            }
                        }
                    }
                    .padding(.horizontal, 10)
                    .padding(.vertical, 7)
                    .background(Color.gray.opacity(0.24), in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                }
            }

        case .error:
            Text(message.text)
                .font(.caption2)
                .foregroundStyle(.red)
                .padding(.horizontal, 10)
                .padding(.vertical, 7)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(Color.red.opacity(0.16), in: RoundedRectangle(cornerRadius: 12, style: .continuous))

        case let .threadCard(conversationID, title, state, preview):
            Button {
                Task { await viewModel.openThread(byID: conversationID, fallbackTitle: title) }
            } label: {
                VStack(alignment: .leading, spacing: 3) {
                    HStack(spacing: 4) {
                        Image(systemName: "bubble.left.and.text.bubble.right")
                            .font(.caption2)
                            .foregroundStyle(.tint)
                        Text(title)
                            .font(.caption.weight(.semibold))
                            .lineLimit(2)
                    }
                    Text(ThreadPresentationState.label(for: state))
                        .font(.caption2)
                        .foregroundStyle(stateTint(state))
                    if let preview, !preview.isEmpty {
                        Text(preview)
                            .font(.caption2)
                            .foregroundStyle(.secondary)
                            .lineLimit(2)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.horizontal, 10)
                .padding(.vertical, 7)
                .background(Color.gray.opacity(0.22), in: RoundedRectangle(cornerRadius: 12, style: .continuous))
            }
            .buttonStyle(.plain)
        }
    }

    private func confirmationCard(_ confirmation: ChatPendingConfirmation) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Label("Confirm \(confirmation.toolName)", systemImage: "exclamationmark.shield")
                .font(.caption.weight(.semibold))
                .foregroundStyle(.orange)
            Text(confirmation.confirmationPrompt)
                .font(.caption2)
            HStack(spacing: 6) {
                Button("Approve") {
                    Task { await viewModel.respondToConfirmation(confirmation, approved: true) }
                }
                .buttonStyle(.borderedProminent)
                .tint(.green)
                .font(.caption2)

                Button("Reject", role: .destructive) {
                    Task { await viewModel.respondToConfirmation(confirmation, approved: false) }
                }
                .buttonStyle(.bordered)
                .font(.caption2)
            }
        }
        .padding(8)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.orange.opacity(0.16), in: RoundedRectangle(cornerRadius: 12, style: .continuous))
    }

    private func errorBanner(_ error: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(error)
                .font(.caption2)
                .foregroundStyle(.red)
            Button("Dismiss") {
                viewModel.dismissError()
            }
            .font(.caption2)
        }
        .padding(8)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.red.opacity(0.14), in: RoundedRectangle(cornerRadius: 10, style: .continuous))
    }

    private var composerBar: some View {
        HStack(spacing: 4) {
            TextField("Message…", text: $viewModel.draft)
                .submitLabel(.send)
                .onSubmit {
                    Task { await viewModel.sendDraft() }
                }

            Button {
                showKeyboard = true
            } label: {
                Image(systemName: "keyboard")
                    .font(.footnote)
                    .foregroundStyle(.white)
                    .frame(width: 28, height: 28)
                    .background(Color.gray.opacity(0.32), in: Circle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Type with watch keyboard")

            if viewModel.isStreaming {
                Button {
                    Task { await viewModel.cancelActiveTurn() }
                } label: {
                    Image(systemName: "stop.circle.fill")
                        .font(.title3)
                        .foregroundStyle(.red)
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Stop generating")
            } else {
                let canSend = !viewModel.draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && !viewModel.isSending
                Button {
                    Task { await viewModel.sendDraft() }
                } label: {
                    Image(systemName: "arrow.up.circle.fill")
                        .font(.title3)
                        .foregroundStyle(canSend ? Color.blue : Color.secondary)
                }
                .buttonStyle(.plain)
                .disabled(!canSend)
                .accessibilityLabel("Send")
            }
        }
        .padding(.top, 4)
    }

    private func markdownText(_ source: String) -> Text {
        if let attributed = try? AttributedString(
            markdown: source,
            options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace)
        ) {
            return Text(attributed)
        }
        return Text(source)
    }

    private func stateTint(_ state: ThreadPresentationState) -> Color {
        switch state {
        case .waiting: .orange
        case .working: .blue
        case .failed: .red
        case .done: .green
        case .quiet: .secondary
        }
    }

    private func scrollToBottom(_ proxy: ScrollViewProxy) {
        withAnimation(.easeOut(duration: 0.15)) {
            proxy.scrollTo(bottomAnchorID, anchor: .bottom)
        }
    }
}
