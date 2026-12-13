import { http, HttpResponse } from 'msw';
import { describe, expect, it, vi } from 'vitest';
import { server } from '../test/setup.js';

vi.mock('workbox-precaching', () => ({
  precacheAndRoute: vi.fn(),
}));

describe('Service Worker notification actions', () => {
  it('builds dynamic question option buttons and reply action', async () => {
    const { buildNotificationActions } = await import('../sw.js');

    const actions = buildNotificationActions({
      category: 'FAMILY_ASSISTANT_QUESTION',
      requestId: 'q_1',
      questionOptions: ['Saturday', 'Sunday', 'Next week', 'Overflow'],
      allowFreeText: true,
    });

    expect(actions).toEqual([
      { action: 'question_option:0', title: 'Saturday' },
      { action: 'question_option:1', title: 'Sunday' },
      { action: 'question_option:2', title: 'Next week' },
      { action: 'question_reply', type: 'text', title: 'Reply', placeholder: 'Type your answer…' },
    ]);
  });

  it('builds dynamic suggested response actions on message notifications', async () => {
    const { buildNotificationActions } = await import('../sw.js');

    const actions = buildNotificationActions({
      category: 'FAMILY_ASSISTANT_MESSAGE',
      conversationId: 'conv_1',
      suggestedResponses: ['Track package', 'Add reminder'],
      allowFreeText: true,
    });

    expect(actions).toEqual([
      { action: 'suggested_response:0', title: 'Track package' },
      { action: 'suggested_response:1', title: 'Add reminder' },
      { action: 'message_reply', type: 'text', title: 'Reply', placeholder: 'Reply…' },
    ]);
  });

  it('submits question option and inline reply actions directly to backend', async () => {
    const { submitNotificationAction } = await import('../sw.js');
    const captured: Array<{ url: string; body: unknown }> = [];

    server.use(
      http.post('/api/v1/chat/questions/:id/answer', async ({ request, params }) => {
        captured.push({
          url: `/api/v1/chat/questions/${params.id}/answer`,
          body: await request.json(),
        });
        return HttpResponse.json({ status: 'answered' });
      }),
      http.post('/api/v1/chat/turns', async ({ request }) => {
        captured.push({ url: '/api/v1/chat/turns', body: await request.json() });
        return HttpResponse.json({ turn_id: 't_1', conversation_id: 'conv_1', first_seq: 0 });
      })
    );

    const optOk = await submitNotificationAction(
      'question_option:1',
      { requestId: 'q_42', conversationId: 'conv_1' },
      undefined
    );
    expect(optOk).toBe(true);

    const replyOk = await submitNotificationAction(
      'question_reply',
      { requestId: 'q_42', conversationId: 'conv_1' },
      'Friday please'
    );
    expect(replyOk).toBe(true);

    const chipOk = await submitNotificationAction(
      'suggested_response:0',
      { conversationId: 'conv_1', suggestedResponses: ['Track package'] },
      undefined
    );
    expect(chipOk).toBe(true);

    expect(captured[0]).toEqual({
      url: '/api/v1/chat/questions/q_42/answer',
      body: { option_index: 1, interface: 'web_push' },
    });
    expect(captured[1]).toEqual({
      url: '/api/v1/chat/questions/q_42/answer',
      body: { free_text: 'Friday please', interface: 'web_push' },
    });
    expect(captured[2].url).toBe('/api/v1/chat/turns');
    expect((captured[2].body as Record<string, unknown>).prompt).toBe('Track package');
  });
});
