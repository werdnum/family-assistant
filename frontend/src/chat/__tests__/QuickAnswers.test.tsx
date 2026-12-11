import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { HttpResponse, http } from 'msw';
import { vi } from 'vitest';
import { resetLocalStorageMock } from '../../test/mocks/localStorageMock';
import { server } from '../../test/setup.js';
import { renderChatApp } from '../../test/utils/renderChatApp';
import type { ThreadSummary } from '../types';

const HOME = 'web_conv_home';
const BINS = 'web_conv_bins';
const QUOTES = 'web_conv_quotes';

function thread(overrides: Partial<ThreadSummary> & { conversation_id: string }): ThreadSummary {
  return {
    home_conversation_id: HOME,
    title: 'When is bin night?',
    profile_id: 'default_assistant',
    state: 'waiting',
    source_tool_call_id: null,
    seed_request: null,
    preview: 'Tuesday night, recycling this week.',
    preview_role: 'assistant',
    one_shot: true,
    question: 'When is bin night?',
    unread_count: 1,
    created_at: '2026-12-11T09:00:00Z',
    updated_at: '2026-12-11T09:00:05Z',
    ...overrides,
  };
}

const GROWN = thread({
  conversation_id: QUOTES,
  title: 'Hot water system quotes',
  question: null,
  one_shot: false,
  preview: 'Gas or heat pump?',
  unread_count: 0,
  quiet: true,
});

function marker(internalId: number, conversationId: string) {
  return {
    internal_id: internalId,
    role: 'assistant',
    content: '(The user started a thread from here.)',
    timestamp: '2026-12-11T09:00:00Z',
    started_thread: conversationId,
  };
}

interface QuickServer {
  threads: ThreadSummary[];
  turns: Record<string, unknown>[];
  reads: string[];
}

function serveHome(threads: ThreadSummary[]): QuickServer {
  const state: QuickServer = { threads, turns: [], reads: [] };
  server.use(
    http.get('/api/v1/chat/home', () =>
      HttpResponse.json({ enabled: true, conversation_id: HOME })
    ),
    http.get('/api/v1/chat/home/threads', () =>
      HttpResponse.json({ home_conversation_id: HOME, threads: state.threads })
    ),
    http.get('/api/v1/chat/conversations', () =>
      HttpResponse.json({ conversations: [], count: 0 })
    ),
    http.post('/api/v1/chat/conversations/:conversationId/read', ({ params }) => {
      state.reads.push(String(params.conversationId));
      return HttpResponse.json({
        conversation_id: String(params.conversationId),
        unread_count: 0,
      });
    }),
    http.get('/api/v1/chat/conversations/:conversationId/messages', ({ params }) => {
      const conversationId = String(params.conversationId);
      if (conversationId === HOME) {
        return HttpResponse.json({
          conversation_kind: 'home',
          latest_user_profile_id: 'default_assistant',
          messages: state.threads.map((entry, index) => marker(index + 1, entry.conversation_id)),
        });
      }
      const opened = state.threads.find((entry) => entry.conversation_id === conversationId);
      return HttpResponse.json({
        conversation_kind: 'thread',
        thread: opened,
        latest_user_profile_id: opened?.profile_id,
        messages: [
          {
            internal_id: 10,
            role: 'assistant',
            content: `Earlier in ${conversationId}`,
            timestamp: '2026-12-11T09:00:05Z',
          },
        ],
      });
    }),
    http.post('/api/v1/chat/turns', async ({ request }) => {
      const body = (await request.json()) as Record<string, unknown>;
      state.turns.push(body);
      state.threads = state.threads.map((entry) =>
        entry.conversation_id === body.conversation_id
          ? { ...entry, state: 'working', one_shot: false, question: null }
          : entry
      );
      return HttpResponse.json({
        turn_id: body.turn_id,
        conversation_id: body.conversation_id,
        first_seq: 3,
      });
    })
  );
  return state;
}

function paneFor(conversationId: string): HTMLElement | null {
  return (
    screen
      .queryAllByTestId('conversation-pane')
      .find((pane) => pane.getAttribute('data-pane-conversation-id') === conversationId) ?? null
  );
}

async function findPane(conversationId: string): Promise<HTMLElement> {
  return waitFor(() => {
    const pane = paneFor(conversationId);
    expect(pane).not.toBeNull();
    return pane as HTMLElement;
  });
}

function setWindowWidth(width: number): void {
  Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: width });
  act(() => {
    window.dispatchEvent(new Event('resize'));
  });
}

// Radix menus ask the DOM for pointer capture and scrolling, which jsdom lacks.
const POINTER_METHODS = ['hasPointerCapture', 'releasePointerCapture', 'scrollIntoView'];
const stubbedPointerMethods: string[] = [];

describe('Quick questions answered in Home', () => {
  let originalWidth: number;

  beforeAll(() => {
    const proto = window.HTMLElement.prototype as unknown as Record<string, unknown>;
    for (const method of POINTER_METHODS) {
      if (!(method in proto)) {
        proto[method] = vi.fn();
        stubbedPointerMethods.push(method);
      }
    }
  });

  afterAll(() => {
    const proto = window.HTMLElement.prototype as unknown as Record<string, unknown>;
    for (const method of stubbedPointerMethods) {
      delete proto[method];
    }
  });

  beforeEach(() => {
    resetLocalStorageMock();
    window.history.replaceState({}, '', '/');
    document.documentElement.removeAttribute('data-app-ready');
    originalWidth = window.innerWidth;
    setWindowWidth(1600);
  });

  afterEach(() => {
    setWindowWidth(originalWidth);
  });

  it('shows an answered question in Home, with Reply and Open, and marks it read', async () => {
    const home = serveHome([thread({ conversation_id: BINS })]);
    await renderChatApp({ waitForReady: true });
    const homePane = await findPane(HOME);

    const card = await within(homePane).findByTestId('quick-answer');
    expect(within(card).getByTestId('quick-answer-question')).toHaveTextContent(
      'When is bin night?'
    );
    expect(within(card).getByTestId('quick-answer-text')).toHaveTextContent(
      'Tuesday night, recycling this week.'
    );
    expect(within(card).getByTestId('quick-answer-reply')).toBeInTheDocument();
    expect(within(card).getByTestId('quick-answer-open')).toBeInTheDocument();
    expect(within(homePane).queryByTestId('thread-card')).toBeNull();
    await waitFor(() => expect(home.reads).toContain(BINS));
  });

  it('leaves an answer scrolled out of view unread', async () => {
    class OffScreenObserver {
      constructor(private readonly callback: IntersectionObserverCallback) {}
      observe(target: Element) {
        this.callback(
          [{ isIntersecting: false, target } as IntersectionObserverEntry],
          this as unknown as IntersectionObserver
        );
      }
      disconnect() {}
      unobserve() {}
    }
    vi.stubGlobal('IntersectionObserver', OffScreenObserver);
    try {
      const home = serveHome([thread({ conversation_id: BINS })]);
      await renderChatApp({ waitForReady: true });
      const homePane = await findPane(HOME);

      expect(await within(homePane).findByTestId('quick-answer-text')).toBeInTheDocument();
      expect(home.reads).not.toContain(BINS);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('shows a question still being answered as running, with no Reply yet', async () => {
    serveHome([
      thread({
        conversation_id: BINS,
        state: 'working',
        preview: 'When is bin night?',
        preview_role: 'user',
        unread_count: 0,
      }),
    ]);
    await renderChatApp({ waitForReady: true });
    const homePane = await findPane(HOME);

    const card = await within(homePane).findByTestId('quick-answer');
    expect(within(card).getByTestId('quick-answer-running')).toBeInTheDocument();
    expect(within(card).queryByTestId('quick-answer-text')).toBeNull();
    expect(within(card).queryByTestId('quick-answer-reply')).toBeNull();
    expect(within(card).getByTestId('quick-answer-open')).toBeInTheDocument();
  });

  it('shows a thread that has grown as its card', async () => {
    serveHome([GROWN]);
    await renderChatApp({ waitForReady: true });
    const homePane = await findPane(HOME);

    expect(await within(homePane).findByTestId('thread-card')).toBeInTheDocument();
    expect(within(homePane).queryByTestId('quick-answer')).toBeNull();
  });

  it('opens the thread from Open', async () => {
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    serveHome([thread({ conversation_id: BINS })]);
    await renderChatApp({ waitForReady: true });
    const homePane = await findPane(HOME);

    await user.click(await within(homePane).findByTestId('quick-answer-open'));

    expect(await findPane(BINS)).toBeInTheDocument();
  });

  it('sends a Reply into the question’s thread and stays in Home', async () => {
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    const home = serveHome([thread({ conversation_id: BINS })]);
    await renderChatApp({ waitForReady: true });
    const homePane = await findPane(HOME);

    await user.click(await within(homePane).findByTestId('quick-answer-reply'));
    expect(within(homePane).getByTestId('reply-target')).toHaveTextContent('When is bin night?');
    expect(within(homePane).queryByTestId('send-as-thread-button')).toBeNull();
    await user.type(within(homePane).getByTestId('chat-input'), 'And green waste?');
    await user.click(within(homePane).getByTestId('send-button'));

    await waitFor(() => expect(home.turns).toHaveLength(1));
    expect(home.turns[0]).toMatchObject({
      conversation_id: BINS,
      profile_id: 'default_assistant',
      prompt: 'And green waste?',
      interface_type: 'web',
    });
    expect(paneFor(BINS)).toBeNull();
    await waitFor(() => expect(within(homePane).queryByTestId('reply-target')).toBeNull());
    expect(within(homePane).getByTestId('chat-input')).toHaveValue('');
    // Grown by the reply, it shows as a thread card now.
    expect(await within(homePane).findByTestId('thread-card')).toBeInTheDocument();
  });

  it('sends a Reply at the intelligence picked for it', async () => {
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    const home = serveHome([thread({ conversation_id: BINS })]);
    await renderChatApp({ waitForReady: true });
    const homePane = await findPane(HOME);

    await user.click(await within(homePane).findByTestId('quick-answer-reply'));
    await user.click(within(homePane).getByRole('button', { name: 'Intelligence' }));
    await user.click(await screen.findByRole('menuitemradio', { name: /Deep/ }));
    await user.type(within(homePane).getByTestId('chat-input'), 'And green waste?');
    await user.click(within(homePane).getByTestId('send-button'));

    await waitFor(() => expect(home.turns).toHaveLength(1));
    expect(home.turns[0]).toMatchObject({ conversation_id: BINS, model_tier: 'deep' });
  });

  it('goes back to asking something new when a reply is cancelled', async () => {
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    serveHome([thread({ conversation_id: BINS })]);
    await renderChatApp({ waitForReady: true });
    const homePane = await findPane(HOME);

    await user.click(await within(homePane).findByTestId('quick-answer-reply'));
    await user.click(within(homePane).getByTestId('reply-target-cancel'));

    expect(within(homePane).queryByTestId('reply-target')).toBeNull();
    expect(within(homePane).getByTestId('send-as-thread-button')).toBeInTheDocument();
  });

  it('keeps settled quick questions collapsed in the sidebar, apart from the open one', async () => {
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    const other = thread({
      conversation_id: 'web_conv_other',
      title: 'How long to boil an egg?',
      unread_count: 0,
    });
    serveHome([thread({ conversation_id: BINS, unread_count: 0 }), other, GROWN]);
    await renderChatApp({ waitForReady: true });

    const group = await screen.findByTestId('thread-group-quick');
    expect(within(group).getByTestId(`thread-item-${BINS}`)).not.toBeVisible();
    expect(screen.getByTestId(`thread-item-${QUOTES}`)).toBeVisible();
    expect(screen.queryByTestId('home-waiting-count')).toBeNull();

    await user.click(within(group).getByTestId('thread-group-quick-toggle'));
    expect(within(group).getByTestId(`thread-item-${BINS}`)).toBeVisible();

    await user.click(within(group).getByTestId(`thread-item-${BINS}`));
    await findPane(BINS);
    await waitFor(() =>
      expect(
        within(screen.getByTestId('thread-group-quick')).queryByTestId(`thread-item-${BINS}`)
      ).toBeNull()
    );
    expect(screen.getByTestId(`thread-item-${BINS}`)).toBeInTheDocument();
  });
});
