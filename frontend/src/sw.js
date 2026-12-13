/* eslint-disable no-undef */
import { precacheAndRoute } from 'workbox-precaching';

/**
 * Custom Service Worker for Family Assistant PWA
 *
 * This service worker handles:
 * - Precaching of app assets using Workbox
 * - Push event reception from backend with dynamic action buttons for
 *   AskUserQuestion and suggested response chips
 * - Notification click handling: direct background answer/reply submission
 *   when an action button is used, or app focus/navigation on body tap
 */

const QUESTION_CATEGORY = 'FAMILY_ASSISTANT_QUESTION';
const MESSAGE_CATEGORY = 'FAMILY_ASSISTANT_MESSAGE';
const QUESTION_OPTION_PREFIX = 'question_option:';
const QUESTION_REPLY_ACTION = 'question_reply';
const SUGGESTION_PREFIX = 'suggested_response:';
const MESSAGE_REPLY_ACTION = 'message_reply';
const MAX_NOTIFICATION_ACTIONS = 3;

// Precache assets injected by vite-plugin-pwa
precacheAndRoute(self.__WB_MANIFEST || []);

/**
 * Build Web Notification `actions` array from push payload metadata.
 * @param {Record<string, unknown>} customData
 */
export function buildNotificationActions(customData) {
  const actions = [];
  if (!customData || typeof customData !== 'object') {
    return actions;
  }
  const category = customData.category;

  if (category === QUESTION_CATEGORY) {
    if (Array.isArray(customData.questionOptions)) {
      customData.questionOptions.slice(0, MAX_NOTIFICATION_ACTIONS).forEach((label, index) => {
        if (typeof label === 'string' && label.trim()) {
          actions.push({
            action: `${QUESTION_OPTION_PREFIX}${index}`,
            title: label.trim().slice(0, 48),
          });
        }
      });
    }
    if (customData.allowFreeText !== false) {
      actions.push({
        action: QUESTION_REPLY_ACTION,
        type: 'text',
        title: 'Reply',
        placeholder: 'Type your answer…',
      });
    }
  } else if (
    category === MESSAGE_CATEGORY &&
    Array.isArray(customData.suggestedResponses) &&
    customData.suggestedResponses.length > 0
  ) {
    customData.suggestedResponses.slice(0, MAX_NOTIFICATION_ACTIONS).forEach((label, index) => {
      if (typeof label === 'string' && label.trim()) {
        actions.push({
          action: `${SUGGESTION_PREFIX}${index}`,
          title: label.trim().slice(0, 48),
        });
      }
    });
    if (customData.allowFreeText !== false) {
      actions.push({
        action: MESSAGE_REPLY_ACTION,
        type: 'text',
        title: 'Reply',
        placeholder: 'Reply…',
      });
    }
  }

  return actions;
}

function buildConversationUrl(data) {
  const conversationId = data?.conversationId;
  const requestId = data?.requestId;
  if (typeof data?.path === 'string' && data.path.startsWith('/')) {
    return data.path;
  }
  if (conversationId && requestId && data?.category === QUESTION_CATEGORY) {
    return `/chat?conversation_id=${encodeURIComponent(conversationId)}&question_id=${encodeURIComponent(requestId)}`;
  }
  return conversationId ? `/chat?conversation_id=${encodeURIComponent(conversationId)}` : '/chat';
}

async function openOrFocusChat(urlToOpen, conversationId) {
  const clientList = await clients.matchAll({ type: 'window', includeUncontrolled: true });
  for (const client of clientList) {
    if (client.url.includes('/chat') && 'focus' in client) {
      if (conversationId && !client.url.includes(`conversation_id=${conversationId}`)) {
        await client.navigate(urlToOpen);
      }
      return client.focus();
    }
  }
  if (clients.openWindow) {
    return clients.openWindow(urlToOpen);
  }
  return undefined;
}

/**
 * Submit an interactive notification action in the background; returns true if handled.
 * @param {string} action
 * @param {Record<string, unknown>} data
 * @param {string | undefined} replyText
 */
export async function submitNotificationAction(action, data, replyText) {
  if (!action || !data) {
    return false;
  }

  if (action.startsWith(QUESTION_OPTION_PREFIX) && typeof data.requestId === 'string') {
    const optionIndex = Number.parseInt(action.slice(QUESTION_OPTION_PREFIX.length), 10);
    if (Number.isNaN(optionIndex)) {
      return false;
    }
    const resp = await fetch(
      `/api/v1/chat/questions/${encodeURIComponent(data.requestId)}/answer`,
      {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ option_index: optionIndex, interface: 'web_push' }),
      }
    );
    return resp.ok;
  }

  if (action === QUESTION_REPLY_ACTION && typeof data.requestId === 'string') {
    const trimmed = typeof replyText === 'string' ? replyText.trim() : '';
    if (!trimmed) {
      return false;
    }
    const resp = await fetch(
      `/api/v1/chat/questions/${encodeURIComponent(data.requestId)}/answer`,
      {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ free_text: trimmed, interface: 'web_push' }),
      }
    );
    return resp.ok;
  }

  if (action.startsWith(SUGGESTION_PREFIX) && typeof data.conversationId === 'string') {
    const idx = Number.parseInt(action.slice(SUGGESTION_PREFIX.length), 10);
    const suggestions = Array.isArray(data.suggestedResponses) ? data.suggestedResponses : [];
    const prompt = typeof suggestions[idx] === 'string' ? suggestions[idx].trim() : '';
    if (!prompt) {
      return false;
    }
    const resp = await fetch('/api/v1/chat/turns', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        conversation_id: data.conversationId,
        prompt,
        turn_id: crypto.randomUUID(),
        interface_type: 'web',
      }),
    });
    return resp.ok;
  }

  if (action === MESSAGE_REPLY_ACTION && typeof data.conversationId === 'string') {
    const trimmed = typeof replyText === 'string' ? replyText.trim() : '';
    if (!trimmed) {
      return false;
    }
    const resp = await fetch('/api/v1/chat/turns', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        conversation_id: data.conversationId,
        prompt: trimmed,
        turn_id: crypto.randomUUID(),
        interface_type: 'web',
      }),
    });
    return resp.ok;
  }

  return false;
}

// Handle push events from the backend
self.addEventListener('push', (event) => {
  try {
    const data = event.data ? event.data.json() : {};
    const title = data.title || 'Family Assistant';
    const customData = data.data || {};
    const actions = buildNotificationActions(customData);
    const options = {
      body: data.body || 'You have a new notification.',
      icon: '/static/dist/pwa-192x192.png',
      badge: '/static/dist/badge.png',
      tag: data.tag || customData.requestId || customData.conversationId || 'general',
      data: customData,
      requireInteraction: customData.category === QUESTION_CATEGORY,
      vibrate: [200, 100, 200],
      timestamp: data.timestamp || Date.now(),
    };
    if (actions.length > 0) {
      options.actions = actions;
    }

    event.waitUntil(self.registration.showNotification(title, options));
  } catch (error) {
    console.error('Error handling push event:', error);
    event.waitUntil(
      self.registration.showNotification('Family Assistant', {
        body: 'You have a new message',
        icon: '/static/dist/pwa-192x192.png',
      })
    );
  }
});

// Handle notification clicks (and action button clicks / inline replies)
self.addEventListener('notificationclick', (event) => {
  event.notification.close();

  const data = event.notification.data || {};
  const conversationId = data.conversationId;
  const urlToOpen = buildConversationUrl(data);

  if (event.action) {
    event.waitUntil(
      submitNotificationAction(event.action, data, event.reply)
        .then((handled) => {
          if (!handled) {
            return openOrFocusChat(urlToOpen, conversationId);
          }
          return undefined;
        })
        .catch(() => openOrFocusChat(urlToOpen, conversationId))
    );
    return;
  }

  if (data.actionKind === 'open_url' && typeof data.actionUrl === 'string') {
    try {
      const actionUrl = new URL(data.actionUrl);
      if (actionUrl.protocol === 'https:' && !actionUrl.username && !actionUrl.password) {
        event.waitUntil(
          clients.openWindow(actionUrl.href).catch(() => clients.openWindow(urlToOpen))
        );
        return;
      }
    } catch {
      // An invalid action falls back to its saved conversation.
    }
  }

  event.waitUntil(openOrFocusChat(urlToOpen, conversationId));
});

// Handle notification close events (optional)
self.addEventListener('notificationclose', (_event) => {
  // Currently unused
});
