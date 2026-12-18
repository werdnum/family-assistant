import { describe, expect, it } from 'vitest';
import { RollingTranscriptAccumulator } from '../rollingCaptions';

describe('RollingTranscriptAccumulator', () => {
  it('keeps concurrent overlapping user and model streams in separate coherent entries', () => {
    const acc = new RollingTranscriptAccumulator(1500);

    acc.handleEvent(
      { event_type: 'output.transcript.start', transcript_id: 'm1', source: 'model' },
      1000
    );
    acc.handleEvent(
      {
        event_type: 'output.transcript.delta',
        transcript_id: 'm1',
        source: 'model',
        transcription_type: 'final',
        text: 'Sure, let me check ',
      },
      1050
    );

    // User backchannels while the model stream is still open.
    acc.handleEvent(
      { event_type: 'output.transcript.start', transcript_id: 'u1', source: 'user' },
      1100
    );
    acc.handleEvent(
      {
        event_type: 'output.transcript.delta',
        transcript_id: 'u1',
        source: 'user',
        transcription_type: 'final',
        text: 'yeah',
      },
      1150
    );
    acc.handleEvent({ event_type: 'output.transcript.stop', transcript_id: 'u1' }, 1200);

    // Model continues on m1 — should append to the original model bubble, not split it.
    const entries = acc.handleEvent(
      {
        event_type: 'output.transcript.delta',
        transcript_id: 'm1',
        source: 'model',
        transcription_type: 'final',
        text: 'your calendar now.',
      },
      1300
    );
    acc.handleEvent({ event_type: 'output.transcript.stop', transcript_id: 'm1' }, 1400);

    expect(entries).toHaveLength(2);
    expect(entries?.[0].role).toBe('assistant');
    expect(entries?.[0].text).toBe('Sure, let me check your calendar now.');
    expect(entries?.[1].role).toBe('user');
    expect(entries?.[1].text).toBe('yeah');
  });

  it('ignores interim deltas and splits after a long silence gap', () => {
    const acc = new RollingTranscriptAccumulator(1000);

    acc.handleEvent(
      { event_type: 'output.transcript.start', transcript_id: 'u1', source: 'user' },
      1000
    );
    expect(
      acc.handleEvent(
        {
          event_type: 'output.transcript.delta',
          transcript_id: 'u1',
          source: 'user',
          transcription_type: 'interim',
          text: 'hel',
        },
        1050
      )
    ).toBeNull();
    acc.handleEvent(
      {
        event_type: 'output.transcript.delta',
        transcript_id: 'u1',
        source: 'user',
        transcription_type: 'final',
        text: 'Hello',
      },
      1100
    );
    acc.handleEvent({ event_type: 'output.transcript.stop', transcript_id: 'u1' }, 1200);

    acc.handleEvent(
      { event_type: 'output.transcript.start', transcript_id: 'u2', source: 'user' },
      5000
    );
    const entries = acc.handleEvent(
      {
        event_type: 'output.transcript.delta',
        transcript_id: 'u2',
        source: 'user',
        transcription_type: 'final',
        text: 'Second thought.',
      },
      5100
    );

    expect(entries).toHaveLength(2);
    expect(entries?.[0].text).toBe('Hello');
    expect(entries?.[1].text).toBe('Second thought.');
  });
});
