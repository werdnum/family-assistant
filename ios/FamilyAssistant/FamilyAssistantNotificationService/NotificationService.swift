import UserNotifications

/// Notification Service Extension that dynamically registers per-notification
/// `UNNotificationCategory` actions carrying exact AskUserQuestion option labels
/// or suggested response chip labels directly on the lock-screen notification.
final class NotificationService: UNNotificationServiceExtension {
    private var contentHandler: ((UNNotificationContent) -> Void)?
    private var bestAttemptContent: UNMutableNotificationContent?

    override func didReceive(
        _ request: UNNotificationRequest,
        withContentHandler contentHandler: @escaping (UNNotificationContent) -> Void
    ) {
        self.contentHandler = contentHandler
        guard let mutable = request.content.mutableCopy() as? UNMutableNotificationContent else {
            contentHandler(request.content)
            return
        }
        bestAttemptContent = mutable

        let fallbackCategory = mutable.categoryIdentifier
        guard let dynamicCategory = NotificationActionBuilder.dynamicCategory(
            from: mutable.userInfo,
            fallbackCategory: fallbackCategory
        ) else {
            contentHandler(mutable)
            return
        }

        let center = UNUserNotificationCenter.current()
        center.getNotificationCategories { existing in
            let merged = NotificationActionBuilder.mergedCategories(
                existing: existing,
                adding: dynamicCategory
            )
            center.setNotificationCategories(merged)
            mutable.categoryIdentifier = dynamicCategory.identifier
            contentHandler(mutable)
        }
    }

    override func serviceExtensionTimeWillExpire() {
        if let contentHandler, let bestAttemptContent {
            contentHandler(bestAttemptContent)
        }
    }
}
