import SwiftUI

struct WatchConversationsView: View {
    @Bindable var viewModel: WatchChatViewModel
    @Bindable var speaker: WatchSpeechSpeaker
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            List {
                Section {
                    Button {
                        speaker.stop()
                        viewModel.startNewChat()
                        dismiss()
                    } label: {
                        Label("New Chat", systemImage: "square.and.pencil")
                    }

                    if viewModel.homeEnabled {
                        Button {
                            speaker.stop()
                            dismiss()
                            Task { await viewModel.openHome() }
                        } label: {
                            HStack {
                                Label("Home", systemImage: "house")
                                Spacer()
                                if viewModel.isViewingHome {
                                    Image(systemName: "checkmark")
                                        .foregroundStyle(.tint)
                                }
                            }
                        }
                    }
                }

                let sections = viewModel.switcherSections
                ForEach(sections.groups) { group in
                    Section(group.title) {
                        ForEach(group.threads) { thread in
                            threadRow(thread)
                        }
                    }
                }

                if !sections.quickQuestions.isEmpty {
                    Section("Quick Questions") {
                        ForEach(sections.quickQuestions.prefix(5)) { thread in
                            threadRow(thread)
                        }
                    }
                }

                if !sections.earlier.isEmpty {
                    Section(viewModel.homeEnabled ? "Earlier" : "Recent") {
                        ForEach(sections.earlier.prefix(10)) { conversation in
                            Button {
                                speaker.stop()
                                dismiss()
                                Task { await viewModel.openConversation(conversation) }
                            } label: {
                                VStack(alignment: .leading, spacing: 2) {
                                    Text(conversation.displayTitle)
                                        .font(.footnote)
                                        .lineLimit(2)
                                    Text("\(conversation.messageCount) msgs")
                                        .font(.caption2)
                                        .foregroundStyle(.secondary)
                                }
                            }
                        }
                    }
                }

                Section("Options") {
                    Toggle(isOn: $speaker.autoSpeak) {
                        Label("Speak replies", systemImage: "speaker.wave.2")
                    }

                    Button {
                        Task { await viewModel.refresh() }
                    } label: {
                        HStack {
                            Label("Refresh", systemImage: "arrow.clockwise")
                            Spacer()
                            if viewModel.isLoading {
                                ProgressView()
                            }
                        }
                    }
                    .disabled(viewModel.isLoading)
                }
            }
            .navigationTitle("Chats")
            .task {
                await viewModel.refreshLists()
            }
        }
    }

    private func threadRow(_ thread: ChatThreadSummary) -> some View {
        Button {
            speaker.stop()
            dismiss()
            Task { await viewModel.openThread(thread) }
        } label: {
            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 4) {
                    Text(thread.displayTitle)
                        .font(.footnote.weight(thread.unreadCount > 0 ? .semibold : .regular))
                        .lineLimit(2)
                    Spacer()
                    if thread.unreadCount > 0 {
                        Text("\(thread.unreadCount)")
                            .font(.caption2.weight(.semibold))
                            .foregroundStyle(.white)
                            .padding(.horizontal, 5)
                            .padding(.vertical, 1)
                            .background(Color.accentColor, in: Capsule())
                    }
                }
                if let preview = thread.quickAnswer ?? thread.preview, !preview.isEmpty {
                    Text(preview)
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
            }
        }
    }
}
