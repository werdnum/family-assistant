import Foundation
import UserNotifications

enum NotificationCategoryID {
    static let confirmation = "FAMILY_ASSISTANT_CONFIRMATION"
    static let message = "FAMILY_ASSISTANT_MESSAGE"
    static let question = "FAMILY_ASSISTANT_QUESTION"
    static let questionDynamicPrefix = "FAMILY_ASSISTANT_QUESTION_"
    static let messageDynamicPrefix = "FAMILY_ASSISTANT_MESSAGE_"

    static func isQuestionCategory(_ identifier: String) -> Bool {
        identifier == question || identifier.hasPrefix(questionDynamicPrefix)
    }

    static func isDynamicCategory(_ identifier: String) -> Bool {
        identifier.hasPrefix(questionDynamicPrefix) || identifier.hasPrefix(messageDynamicPrefix)
    }
}

enum NotificationActionID {
    static let approve = "FAMILY_ASSISTANT_APPROVE"
    static let deny = "FAMILY_ASSISTANT_DENY"
    static let questionOptionPrefix = "FAMILY_ASSISTANT_QUESTION_OPTION_"
    static let questionReply = "FAMILY_ASSISTANT_QUESTION_REPLY"
    static let suggestionPrefix = "FAMILY_ASSISTANT_SUGGESTION_"
    static let messageReply = "FAMILY_ASSISTANT_MESSAGE_REPLY"
}

enum ParsedNotificationAction: Equatable {
    case questionOption(requestID: String, optionIndex: Int, conversationID: String?)
    case questionReply(requestID: String, text: String, conversationID: String?)
    case suggestedResponse(conversationID: String, prompt: String)
    case messageReply(conversationID: String, text: String)
}

enum NotificationActionBuilder {
    static let maxOptionButtons = 3
    static let maxDynamicCategories = 20

    /// Build the static baseline categories registered by the main app at launch.
    static func staticCategories() -> Set<UNNotificationCategory> {
        let approve = UNNotificationAction(
            identifier: NotificationActionID.approve,
            title: "Approve",
            options: [.authenticationRequired]
        )
        let deny = UNNotificationAction(
            identifier: NotificationActionID.deny,
            title: "Deny",
            options: [.authenticationRequired, .destructive]
        )
        let confirmation = UNNotificationCategory(
            identifier: NotificationCategoryID.confirmation,
            actions: [approve, deny],
            intentIdentifiers: [],
            options: []
        )

        let questionReply = UNTextInputNotificationAction(
            identifier: NotificationActionID.questionReply,
            title: "Reply",
            options: [.authenticationRequired],
            textInputButtonTitle: "Send",
            textInputPlaceholder: "Type your answer…"
        )
        let question = UNNotificationCategory(
            identifier: NotificationCategoryID.question,
            actions: [questionReply],
            intentIdentifiers: [],
            options: []
        )

        let messageReply = UNTextInputNotificationAction(
            identifier: NotificationActionID.messageReply,
            title: "Reply",
            options: [.authenticationRequired],
            textInputButtonTitle: "Send",
            textInputPlaceholder: "Reply…"
        )
        let message = UNNotificationCategory(
            identifier: NotificationCategoryID.message,
            actions: [messageReply],
            intentIdentifiers: [],
            options: []
        )

        return [confirmation, question, message]
    }

    /// Build a dynamic `UNNotificationCategory` with exact option/chip button titles from an APNs payload.
    /// Returns `nil` if the notification needs no dynamic per-message actions.
    static func dynamicCategory(
        from userInfo: [AnyHashable: Any],
        fallbackCategory: String
    ) -> UNNotificationCategory? {
        let allowFreeText = (userInfo["allow_free_text"] as? Bool) ?? true

        if NotificationCategoryID.isQuestionCategory(fallbackCategory),
           let requestID = userInfo["request_id"] as? String,
           !requestID.isEmpty
        {
            let rawOptions = (userInfo["question_options"] as? [String]) ?? []
            let trimmedOptions = rawOptions
                .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
                .filter { !$0.isEmpty }
                .prefix(maxOptionButtons)

            guard !trimmedOptions.isEmpty else {
                return nil
            }

            var actions: [UNNotificationAction] = trimmedOptions.enumerated().map { idx, label in
                UNNotificationAction(
                    identifier: "\(NotificationActionID.questionOptionPrefix)\(idx)",
                    title: String(label.prefix(48)),
                    options: [.authenticationRequired]
                )
            }
            if allowFreeText {
                actions.append(
                    UNTextInputNotificationAction(
                        identifier: NotificationActionID.questionReply,
                        title: "Reply",
                        options: [.authenticationRequired],
                        textInputButtonTitle: "Send",
                        textInputPlaceholder: "Type your answer…"
                    )
                )
            }
            return UNNotificationCategory(
                identifier: "\(NotificationCategoryID.questionDynamicPrefix)\(requestID)",
                actions: actions,
                intentIdentifiers: [],
                options: []
            )
        }

        if fallbackCategory == NotificationCategoryID.message,
           let rawSuggestions = userInfo["suggested_responses"] as? [String]
        {
            let trimmed = rawSuggestions
                .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
                .filter { !$0.isEmpty }
                .prefix(maxOptionButtons)
            guard !trimmed.isEmpty else {
                return nil
            }
            let suffix = (userInfo["turn_id"] as? String)
                ?? (userInfo["conversation_id"] as? String)
                ?? UUID().uuidString
            var actions: [UNNotificationAction] = trimmed.enumerated().map { idx, label in
                UNNotificationAction(
                    identifier: "\(NotificationActionID.suggestionPrefix)\(idx)",
                    title: String(label.prefix(48)),
                    options: [.authenticationRequired]
                )
            }
            if allowFreeText {
                actions.append(
                    UNTextInputNotificationAction(
                        identifier: NotificationActionID.messageReply,
                        title: "Reply",
                        options: [.authenticationRequired],
                        textInputButtonTitle: "Send",
                        textInputPlaceholder: "Reply…"
                    )
                )
            }
            return UNNotificationCategory(
                identifier: "\(NotificationCategoryID.messageDynamicPrefix)\(suffix)",
                actions: actions,
                intentIdentifiers: [],
                options: []
            )
        }

        return nil
    }

    /// Merge a newly built dynamic category into existing categories while capping dynamic count.
    static func mergedCategories(
        existing: Set<UNNotificationCategory>,
        adding dynamicCategory: UNNotificationCategory,
        maxDynamic: Int = maxDynamicCategories
    ) -> Set<UNNotificationCategory> {
        let baseline = staticCategories()
        let staticExisting = existing.filter { !NotificationCategoryID.isDynamicCategory($0.identifier) }
        var dynamicExisting = existing
            .filter {
                NotificationCategoryID.isDynamicCategory($0.identifier)
                    && $0.identifier != dynamicCategory.identifier
            }
            .sorted { $0.identifier < $1.identifier }

        let cap = max(0, maxDynamic - 1)
        if dynamicExisting.count > cap {
            dynamicExisting = Array(dynamicExisting.suffix(cap))
        }

        var result = baseline.union(staticExisting)
        for cat in dynamicExisting {
            result.insert(cat)
        }
        result.insert(dynamicCategory)
        return result
    }

    /// Parse an incoming interactive notification action into a strongly typed command.
    static func parseAction(
        actionIdentifier: String,
        userInfo: [AnyHashable: Any],
        userText: String? = nil
    ) -> ParsedNotificationAction? {
        let conversationID = userInfo["conversation_id"] as? String

        if actionIdentifier.hasPrefix(NotificationActionID.questionOptionPrefix),
           let requestID = userInfo["request_id"] as? String,
           !requestID.isEmpty
        {
            let suffix = String(actionIdentifier.dropFirst(NotificationActionID.questionOptionPrefix.count))
            if let optionIndex = Int(suffix), optionIndex >= 0 {
                return .questionOption(
                    requestID: requestID,
                    optionIndex: optionIndex,
                    conversationID: conversationID
                )
            }
        }

        if actionIdentifier == NotificationActionID.questionReply,
           let requestID = userInfo["request_id"] as? String,
           !requestID.isEmpty,
           let trimmed = userText?.trimmingCharacters(in: .whitespacesAndNewlines),
           !trimmed.isEmpty
        {
            return .questionReply(
                requestID: requestID,
                text: trimmed,
                conversationID: conversationID
            )
        }

        if actionIdentifier.hasPrefix(NotificationActionID.suggestionPrefix),
           let conversationID,
           !conversationID.isEmpty,
           let suggestions = userInfo["suggested_responses"] as? [String]
        {
            let suffix = String(actionIdentifier.dropFirst(NotificationActionID.suggestionPrefix.count))
            if let idx = Int(suffix), suggestions.indices.contains(idx) {
                let prompt = suggestions[idx].trimmingCharacters(in: .whitespacesAndNewlines)
                if !prompt.isEmpty {
                    return .suggestedResponse(conversationID: conversationID, prompt: prompt)
                }
            }
        }

        if actionIdentifier == NotificationActionID.messageReply,
           let conversationID,
           !conversationID.isEmpty,
           let trimmed = userText?.trimmingCharacters(in: .whitespacesAndNewlines),
           !trimmed.isEmpty
        {
            return .messageReply(conversationID: conversationID, text: trimmed)
        }

        return nil
    }
}
