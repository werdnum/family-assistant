import { HttpResponse, http } from 'msw';
import { vi } from 'vitest';
import { server } from '../../test/setup.js';
import { watchTurnEnd } from '../watchTurnEnd';

/** An EventSource that delivers what a test dispatches to it. */
class FakeEventSource extends EventTarget {
  static instances: FakeEventSource[] = [];
  static readonly CLOSED = 2;
  readyState = 1;
  constructor(readonly url: string) {
    super();
    FakeEventSource.instances.push(this);
  }
  close() {
    this.readyState = FakeEventSource.CLOSED;
  }
  turnEnded(data: Record<string, unknown>) {
    this.dispatchEvent(new MessageEvent('turn_ended', { data: JSON.stringify(data) }));
  }
}

describe('watchTurnEnd', () => {
  let acks: unknown[];

  beforeEach(() => {
    FakeEventSource.instances = [];
    vi.stubGlobal('EventSource', FakeEventSource);
    acks = [];
    server.use(
      http.post('/api/v1/chat/ack', async ({ request }) => {
        acks.push(await request.json());
        return HttpResponse.json({ ok: true });
      })
    );
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('follows the turn from where it began and acks it while its answer is on screen', async () => {
    const onEnded = vi.fn();
    watchTurnEnd('web_conv_q', { turnId: 'turn-1', firstSeq: 4 }, onEnded, () => true);
    const [source] = FakeEventSource.instances;
    expect(source.url).toContain('from_seq=4');

    source.turnEnded({ turn_id: 'turn-other', seq: 5 });
    expect(onEnded).not.toHaveBeenCalled();
    source.turnEnded({ turn_id: 'turn-1', seq: 9 });

    expect(onEnded).toHaveBeenCalledTimes(1);
    expect(source.readyState).toBe(FakeEventSource.CLOSED);
    await vi.waitFor(() => expect(acks).toEqual([{ conversation_id: 'web_conv_q', ack_seq: 9 }]));
  });

  it('leaves the push to go out when the answer is not on screen', async () => {
    const onEnded = vi.fn();
    watchTurnEnd('web_conv_q', { turnId: 'turn-1', firstSeq: 4 }, onEnded, () => false);
    FakeEventSource.instances[0].turnEnded({ turn_id: 'turn-1', seq: 9 });

    expect(onEnded).toHaveBeenCalledTimes(1);
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(acks).toEqual([]);
  });
});
