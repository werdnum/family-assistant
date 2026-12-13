"""Protocol and value types describing a user notification channel."""

from typing import Protocol

from pydantic import BaseModel, ConfigDict

from family_assistant.storage.database import Database

# APNs notification categories the iOS client registers actions/handling for.
CONFIRMATION_CATEGORY = "FAMILY_ASSISTANT_CONFIRMATION"
MESSAGE_CATEGORY = "FAMILY_ASSISTANT_MESSAGE"
QUESTION_CATEGORY = "FAMILY_ASSISTANT_QUESTION"


class NotificationMetadata(BaseModel):
    """Structured metadata attached to a notification for interactive clients.

    ``category`` maps to the APNs ``aps.category`` (and is mirrored into Web Push data) so the
    iOS client can attach action buttons. The remaining fields are delivered as custom payload
    keys (APNs ``userInfo`` / Web Push ``data``) so taps can deep-link instead of falling back to
    the default view.
    """

    model_config = ConfigDict(extra="forbid")

    category: str | None = None
    request_id: str | None = None
    conversation_id: str | None = None
    # The turn whose reply this notification announces, so a client can tell
    # whether it is already showing that reply (see the push-gap telemetry in
    # docs/design/mobile-state-sync.md).
    turn_id: str | None = None
    path: str | None = None
    url: str | None = None
    action_kind: str | None = None
    action_url: str | None = None
    # Dynamic notification action payloads for AskUserQuestion and suggested response chips.
    question_options: list[str] | None = None
    allow_free_text: bool | None = None
    question_count: int | None = None
    suggested_responses: list[str] | None = None
    # Sets APNs aps["mutable-content"] = 1 so the Notification Service Extension runs.
    mutable_content: bool | None = None

    def web_push_data(self) -> dict[str, object]:
        """Return the set fields keyed for the Web Push service worker (camelCase).

        The PWA service worker reads ``data.conversationId``; mirror its naming so notification
        taps deep-link instead of falling back to the default view.
        """
        mapping: dict[str, object] = {
            "category": self.category,
            "conversationId": self.conversation_id,
            "turnId": self.turn_id,
            "requestId": self.request_id,
            "path": self.path,
            "url": self.url,
            "actionKind": self.action_kind,
            "actionUrl": self.action_url,
            "questionOptions": self.question_options,
            "allowFreeText": self.allow_free_text,
            "questionCount": self.question_count,
            "suggestedResponses": self.suggested_responses,
        }
        return {key: value for key, value in mapping.items() if value is not None}


class Notifier(Protocol):
    """A channel that can deliver notifications to a user.

    Implemented by :class:`PushNotificationService` (Web Push), :class:`APNsService` (iOS), and
    :class:`NotificationDispatcher` (fan-out across channels). Consumers depend on this protocol
    rather than a concrete service so notification delivery is an explicit, type-checked contract.
    """

    @property
    def enabled(self) -> bool:
        """Whether this channel is configured and able to deliver notifications."""
        ...

    async def send_notification(
        self,
        user_identifier: str,
        title: str,
        body: str,
        db_context: Database,
        *,
        metadata: NotificationMetadata | None = None,
    ) -> None:
        """Deliver a notification to all of the user's registrations on this channel."""
        ...
