import SwiftUI

/// Horizontally wrapping flow layout for tactile option buttons and suggested response chips.
struct ChipFlowLayout: Layout {
    var horizontalSpacing: CGFloat = 8
    var verticalSpacing: CGFloat = 8

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        let maxWidth = proposal.width ?? .infinity
        var currentX: CGFloat = 0
        var currentY: CGFloat = 0
        var rowHeight: CGFloat = 0
        var usedWidth: CGFloat = 0

        for subview in subviews {
            let size = subview.sizeThatFits(ProposedViewSize(width: maxWidth, height: nil))
            if currentX > 0 && currentX + size.width > maxWidth {
                currentX = 0
                currentY += rowHeight + verticalSpacing
                rowHeight = 0
            }
            usedWidth = max(usedWidth, currentX + size.width)
            rowHeight = max(rowHeight, size.height)
            currentX += size.width + horizontalSpacing
        }

        return CGSize(width: usedWidth, height: currentY + rowHeight)
    }

    func placeSubviews(
        in bounds: CGRect,
        proposal: ProposedViewSize,
        subviews: Subviews,
        cache: inout ()
    ) {
        let maxWidth = bounds.width
        var currentX = bounds.minX
        var currentY = bounds.minY
        var rowHeight: CGFloat = 0

        for subview in subviews {
            let size = subview.sizeThatFits(ProposedViewSize(width: maxWidth, height: nil))
            if currentX > bounds.minX && currentX + size.width > bounds.maxX {
                currentX = bounds.minX
                currentY += rowHeight + verticalSpacing
                rowHeight = 0
            }
            subview.place(
                at: CGPoint(x: currentX, y: currentY),
                proposal: ProposedViewSize(width: size.width, height: size.height)
            )
            rowHeight = max(rowHeight, size.height)
            currentX += size.width + horizontalSpacing
        }
    }
}

/// Interactive AskUserQuestion card rendered inline in chat and inside QuestionModalView.
struct AskUserQuestionCardView: View {
    let question: ChatUserQuestion
    let onAnswer: (
        _ answers: [String: [String]]?,
        _ freeText: String?,
        _ optionIndex: Int?
    ) async throws -> Void

    @State private var selectedByQ: [String: [String]] = [:]
    @State private var otherOpenByQ: [String: Bool] = [:]
    @State private var otherTextByQ: [String: String] = [:]
    @State private var isSubmitting = false
    @State private var errorMessage: String?

    private var isSingleQuickSelect: Bool {
        question.questions.count == 1 && !(question.questions.first?.multiSelect ?? false)
    }

    private var allQuestionsAnswered: Bool {
        Self.areAllQuestionsAnswered(
            questions: question.questions,
            selectedByQ: selectedByQ,
            otherOpenByQ: otherOpenByQ,
            otherTextByQ: otherTextByQ
        )
    }

    /// Suppress a message's text segments only when it is the persisted terminal
    /// fallback row written solely to carry the plain-text question for non-rich
    /// clients. Live-streamed / live-follow bubbles hold real prose and tool calls
    /// written before `ask_user_question` and must stay visible above the card.
    static func shouldSuppressFallbackSegments(
        for message: ChatMessage,
        hasLiveQuestion: Bool
    ) -> Bool {
        hasLiveQuestion && message.id.hasPrefix("msg_") && message.toolCalls.isEmpty
    }

    static func areAllQuestionsAnswered(
        questions: [ChatUserQuestionItem],
        selectedByQ: [String: [String]],
        otherOpenByQ: [String: Bool],
        otherTextByQ: [String: String]
    ) -> Bool {
        guard !questions.isEmpty else { return false }
        return questions.allSatisfy { item in
            let chosen = selectedByQ[item.id] ?? []
            let custom =
                (otherOpenByQ[item.id] ?? false)
                ? (otherTextByQ[item.id] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                : ""
            return !chosen.isEmpty || !custom.isEmpty
        }
    }

    var body: some View {
        if question.status != .pending {
            resolvedView
        } else {
            pendingView
        }
    }

    private var resolvedView: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 6) {
                Image(systemName: "checkmark.circle.fill")
                    .foregroundStyle(.green)
                    .font(.caption)
                Text(question.title ?? question.questions.first?.question ?? "Question")
                    .font(.caption.weight(.medium))
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
                Spacer()
                Text(question.status.rawValue.capitalized)
                    .font(.caption2.weight(.medium))
                    .padding(.horizontal, 8)
                    .padding(.vertical, 2)
                    .background(.thinMaterial, in: Capsule())
            }
            if let summary = question.answerText, !summary.isEmpty {
                Text(summary)
                    .font(.subheadline)
                    .foregroundStyle(.primary)
            }
        }
        .padding(12)
        .background(Color(.secondarySystemBackground), in: RoundedRectangle(cornerRadius: 12))
        .accessibilityIdentifier("ask-user-question-card-\(question.requestID)")
    }

    private var pendingView: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 6) {
                Image(systemName: "questionmark.circle.fill")
                    .foregroundStyle(Color.accentColor)
                Text(question.title ?? "Question")
                    .font(.subheadline.weight(.semibold))
            }

            ForEach(question.questions) { item in
                questionItemView(item)
            }

            if !isSingleQuickSelect {
                HStack {
                    Spacer()
                    Button {
                        submitStructuredAnswers()
                    } label: {
                        if isSubmitting {
                            ProgressView()
                                .controlSize(.small)
                        } else {
                            Text("Submit answers")
                                .font(.subheadline.weight(.semibold))
                        }
                    }
                    .buttonStyle(.borderedProminent)
                    .disabled(isSubmitting || !allQuestionsAnswered)
                    .accessibilityIdentifier("question-submit-button")
                }
            }

            if let errorMessage {
                Text(errorMessage)
                    .font(.caption)
                    .foregroundStyle(.red)
            }
        }
        .padding(14)
        .background(Color(.secondarySystemBackground), in: RoundedRectangle(cornerRadius: 14))
        .overlay(
            RoundedRectangle(cornerRadius: 14)
                .stroke(Color.accentColor.opacity(0.25), lineWidth: 1)
        )
        .accessibilityIdentifier("ask-user-question-card-\(question.requestID)")
    }

    @ViewBuilder
    private func questionItemView(_ item: ChatUserQuestionItem) -> some View {
        let chosen = selectedByQ[item.id] ?? []
        let otherOpen = otherOpenByQ[item.id] ?? false

        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 6) {
                if !item.header.isEmpty {
                    Text(item.header)
                        .font(.caption2.weight(.semibold))
                        .padding(.horizontal, 8)
                        .padding(.vertical, 2)
                        .background(Color.accentColor.opacity(0.12), in: Capsule())
                        .foregroundStyle(Color.accentColor)
                }
                if item.multiSelect {
                    Text("Select all that apply")
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
            }

            Text(item.question)
                .font(.subheadline.weight(.medium))
                .fixedSize(horizontal: false, vertical: true)

            VStack(alignment: .leading, spacing: 6) {
                ForEach(Array(item.options.enumerated()), id: \.offset) { idx, option in
                    let isSelected = chosen.contains(option.label)
                    Button {
                        handleOptionTap(item: item, label: option.label, index: idx)
                    } label: {
                        HStack(alignment: .top, spacing: 8) {
                            if !isSingleQuickSelect {
                                Image(systemName: iconName(multiSelect: item.multiSelect, selected: isSelected))
                                    .foregroundStyle(isSelected ? Color.accentColor : .secondary)
                                    .font(.subheadline)
                                    .padding(.top, 1)
                            }
                            VStack(alignment: .leading, spacing: 2) {
                                Text(option.label)
                                    .font(.subheadline.weight(.medium))
                                    .foregroundStyle(.primary)
                                if let description = option.description, !description.isEmpty {
                                    Text(description)
                                        .font(.caption)
                                        .foregroundStyle(.secondary)
                                }
                            }
                            Spacer(minLength: 0)
                        }
                        .padding(.horizontal, 12)
                        .padding(.vertical, 9)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(
                            isSelected ? Color.accentColor.opacity(0.12) : Color(.systemBackground),
                            in: RoundedRectangle(cornerRadius: 10)
                        )
                        .overlay(
                            RoundedRectangle(cornerRadius: 10)
                                .stroke(
                                    isSelected ? Color.accentColor : Color(.separator),
                                    lineWidth: isSelected ? 1.5 : 0.75
                                )
                        )
                    }
                    .buttonStyle(.plain)
                    .disabled(isSubmitting)
                    .accessibilityIdentifier("question-option-\(item.id)-\(idx)")
                }

                if item.allowOther && !otherOpen {
                    Button {
                        otherOpenByQ[item.id] = true
                        if !item.multiSelect {
                            selectedByQ[item.id] = []
                        }
                    } label: {
                        Text("Other…")
                            .font(.subheadline)
                            .foregroundStyle(.secondary)
                            .padding(.horizontal, 12)
                            .padding(.vertical, 8)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .background(
                                RoundedRectangle(cornerRadius: 10)
                                    .strokeBorder(style: StrokeStyle(lineWidth: 1, dash: [5, 3]))
                                    .foregroundStyle(Color(.separator))
                            )
                    }
                    .buttonStyle(.plain)
                    .disabled(isSubmitting)
                    .accessibilityIdentifier("question-other-toggle-\(item.id)")
                }

                if item.allowOther && otherOpen {
                    HStack(spacing: 8) {
                        TextField(
                            "Type your answer…",
                            text: Binding(
                                get: { otherTextByQ[item.id] ?? "" },
                                set: { otherTextByQ[item.id] = $0 }
                            )
                        )
                        .textFieldStyle(.roundedBorder)
                        .disabled(isSubmitting)
                        .accessibilityIdentifier("question-other-input-\(item.id)")

                        if isSingleQuickSelect {
                            Button("Send") {
                                submitFreeText(for: item)
                            }
                            .buttonStyle(.borderedProminent)
                            .disabled(
                                isSubmitting
                                    || (otherTextByQ[item.id] ?? "")
                                        .trimmingCharacters(in: .whitespacesAndNewlines)
                                        .isEmpty
                            )
                            .accessibilityIdentifier("question-submit-button")
                        }
                    }
                }
            }
        }
    }

    private func iconName(multiSelect: Bool, selected: Bool) -> String {
        if multiSelect {
            return selected ? "checkmark.square.fill" : "square"
        }
        return selected ? "largecircle.fill.circle" : "circle"
    }

    private func handleOptionTap(item: ChatUserQuestionItem, label: String, index: Int) {
        guard !isSubmitting else { return }
        if isSingleQuickSelect {
            submit(answers: nil, freeText: nil, optionIndex: index)
            return
        }
        var current = selectedByQ[item.id] ?? []
        if item.multiSelect {
            if let existingIdx = current.firstIndex(of: label) {
                current.remove(at: existingIdx)
            } else {
                current.append(label)
            }
        } else {
            current = [label]
            otherOpenByQ[item.id] = false
            otherTextByQ[item.id] = ""
        }
        selectedByQ[item.id] = current
    }

    private func submitFreeText(for item: ChatUserQuestionItem) {
        let trimmed = (otherTextByQ[item.id] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        submit(answers: nil, freeText: trimmed, optionIndex: nil)
    }

    static func collectStructuredAnswers(
        questions: [ChatUserQuestionItem],
        selectedByQ: [String: [String]],
        otherOpenByQ: [String: Bool],
        otherTextByQ: [String: String]
    ) -> [String: [String]] {
        var collected: [String: [String]] = [:]
        for item in questions {
            var vals = selectedByQ[item.id] ?? []
            let custom =
                (otherOpenByQ[item.id] ?? false)
                ? (otherTextByQ[item.id] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                : ""
            if !custom.isEmpty {
                if item.multiSelect {
                    vals.append(custom)
                } else {
                    vals = [custom]
                }
            }
            if !vals.isEmpty {
                collected[item.id] = vals
            }
        }
        return collected
    }

    private func submitStructuredAnswers() {
        let collected = Self.collectStructuredAnswers(
            questions: question.questions,
            selectedByQ: selectedByQ,
            otherOpenByQ: otherOpenByQ,
            otherTextByQ: otherTextByQ
        )
        guard collected.count == question.questions.count else { return }
        submit(answers: collected, freeText: nil, optionIndex: nil)
    }

    private func submit(
        answers: [String: [String]]?,
        freeText: String?,
        optionIndex: Int?
    ) {
        guard !isSubmitting else { return }
        isSubmitting = true
        errorMessage = nil
        Task {
            defer { isSubmitting = false }
            do {
                try await onAnswer(answers, freeText, optionIndex)
            } catch {
                errorMessage = error.localizedDescription
            }
        }
    }
}

/// One-tap suggested response chips rendered beneath the latest assistant message.
struct SuggestedResponseChipsView: View {
    let suggestions: [String]
    let disabled: Bool
    let onSelect: (String) -> Void

    var body: some View {
        ChipFlowLayout(horizontalSpacing: 8, verticalSpacing: 8) {
            ForEach(Array(suggestions.enumerated()), id: \.offset) { idx, label in
                Button {
                    onSelect(label)
                } label: {
                    Text(label)
                        .font(.footnote.weight(.medium))
                        .foregroundStyle(.primary)
                        .padding(.horizontal, 12)
                        .padding(.vertical, 7)
                        .background(Color(.secondarySystemBackground), in: Capsule())
                        .overlay(
                            Capsule()
                                .stroke(Color(.separator), lineWidth: 0.75)
                        )
                }
                .buttonStyle(.plain)
                .disabled(disabled)
                .accessibilityIdentifier("suggested-response-chip-\(idx)")
            }
        }
        .accessibilityIdentifier("suggested-response-chips")
    }
}
