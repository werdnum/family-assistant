import { conversationStreamUrl } from './conversationStream';

/**
 * Wait, without showing it, for a turn running in a conversation nobody has
 * open: a question asked from Home, answered in its own thread. When the turn
 * ends, call `onEnded` so the caller can read what the turn left behind, and
 * acknowledge the turn if `answerOnScreen` says the user is looking at where
 * its answer shows, so the server doesn't push it to them as well. Otherwise
 * the push goes out as it would for any turn nobody watched. `onEnded` is also called if the stream fails, since the
 * stored record is then the only way to learn the outcome.
 *
 * Returns a function that stops watching.
 */
export function watchTurnEnd(
  conversationId: string,
  turn: { turnId: string; firstSeq: number },
  onEnded: () => void,
  answerOnScreen: () => boolean
): () => void {
  if (typeof EventSource === 'undefined') {
    return () => undefined;
  }
  const source = new EventSource(
    conversationStreamUrl(conversationId, {
      fromSeq: turn.firstSeq,
      follow: false,
      eventTypes: 'turn_ended',
    })
  );
  let done = false;
  const finish = () => {
    if (done) {
      return;
    }
    done = true;
    source.close();
    onEnded();
  };
  source.addEventListener('turn_ended', (event) => {
    let data: { seq?: unknown; turn_id?: unknown } = {};
    try {
      data = JSON.parse((event as MessageEvent).data) as typeof data;
    } catch {
      // An unreadable frame still means a turn ended; the stored record says which.
    }
    if (typeof data.turn_id === 'string' && data.turn_id !== turn.turnId) {
      return;
    }
    if (typeof data.seq === 'number' && answerOnScreen()) {
      void fetch('/api/v1/chat/ack', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ conversation_id: conversationId, ack_seq: data.seq }),
      }).catch((error) => console.warn('Ack of a Home answer failed:', error));
    }
    finish();
  });
  // EventSource reconnects on its own, replaying from the start position; a
  // closed connection after the turn ended would only replay what was seen.
  source.addEventListener('error', () => {
    if (source.readyState === EventSource.CLOSED) {
      finish();
    }
  });
  return () => {
    done = true;
    source.close();
  };
}
