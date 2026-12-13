import Observation
import SwiftUI

/// A pending AskUserQuestion surfaced by tapping a question push notification.
struct PendingQuestionModal: Identifiable, Equatable {
    let requestID: String
    let conversationID: String?
    let title: String
    let body: String

    var id: String { requestID }
}

@MainActor
@Observable
final class QuestionModalModel {
    enum LoadState: Equatable {
        case loading
        case loaded(ChatUserQuestion)
        case failed(String)
    }

    let request: PendingQuestionModal
    private(set) var loadState: LoadState = .loading
    var errorMessage: String?
    private(set) var didSubmit = false

    @ObservationIgnored private let apiClient: ChatAPIClient

    init(request: PendingQuestionModal, authManager: AuthManager) {
        self.request = request
        self.apiClient = ChatAPIClient(authManager: authManager)
    }

    var question: ChatUserQuestion? {
        if case .loaded(let question) = loadState {
            return question
        }
        return nil
    }

    func load() async {
        loadState = .loading
        errorMessage = nil
        do {
            let loaded = try await apiClient.fetchUserQuestion(requestID: request.requestID)
            loadState = .loaded(loaded)
        } catch {
            loadState = .failed(error.localizedDescription)
        }
    }

    func submitAnswer(
        answers: [String: [String]]?,
        freeText: String?,
        optionIndex: Int?
    ) async throws -> ChatAnswerQuestionResponse {
        let response = try await apiClient.answerUserQuestion(
            requestID: request.requestID,
            answers: answers,
            freeText: freeText,
            optionIndex: optionIndex,
            interface: "ios"
        )
        loadState = .loaded(response.question)
        didSubmit = true
        return response
    }
}

struct QuestionModalView: View {
    @State private var model: QuestionModalModel
    let onFinished: (_ conversationID: String?) -> Void

    init(
        request: PendingQuestionModal,
        authManager: AuthManager,
        onFinished: @escaping (_ conversationID: String?) -> Void
    ) {
        _model = State(initialValue: QuestionModalModel(request: request, authManager: authManager))
        self.onFinished = onFinished
    }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    switch model.loadState {
                    case .loading:
                        HStack(spacing: 10) {
                            ProgressView()
                            Text("Loading question…")
                                .font(.subheadline)
                                .foregroundStyle(.secondary)
                        }
                        .frame(maxWidth: .infinity, alignment: .center)
                        .padding(.top, 32)

                    case .loaded(let question):
                        AskUserQuestionCardView(question: question) { answers, freeText, optionIndex in
                            let resp = try await model.submitAnswer(
                                answers: answers,
                                freeText: freeText,
                                optionIndex: optionIndex
                            )
                            onFinished(resp.conversationID)
                        }

                    case .failed(let message):
                        VStack(alignment: .leading, spacing: 12) {
                            Text(model.request.title)
                                .font(.headline)
                            Text(model.request.body)
                                .font(.body)
                            Text("Could not load full options: \(message)")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                            Button("Open Conversation") {
                                onFinished(model.request.conversationID)
                            }
                            .buttonStyle(.borderedProminent)
                        }
                    }
                }
                .padding()
            }
            .navigationTitle(model.question?.title ?? model.request.title)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Close") {
                        onFinished(nil)
                    }
                }
            }
        }
        .task {
            await model.load()
        }
    }
}
