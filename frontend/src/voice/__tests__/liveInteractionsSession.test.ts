import { afterEach, describe, expect, it, vi } from 'vitest';
import type { LiveInteractionResponse } from '../types';

const { connectMock } = vi.hoisted(() => ({
  connectMock: vi.fn(),
}));

vi.mock('@google/genai', () => ({
  GoogleGenAI: class {
    interactions = {
      connect: connectMock,
    };
  },
  InteractionWebRTCTransport: class {},
}));

import { connectLiveInteraction, type LiveInteractionsCallbacks } from '../liveInteractionsSession';

const sampleSession: LiveInteractionResponse = {
  interaction_id: 'v1_test',
  auth_token: 'auth_tokens/test',
  expires_at: '2026-12-18T05:30:00Z',
  model: 'gemini-live-1',
  api_version: 'v1beta',
  transport: 'websocket',
  is_duplex: false,
  config: {
    model: 'gemini-live-1',
    api_mode: 'interactions',
    transport: 'websocket',
    voice: { name: 'Leda', language_code: 'en-AU' },
    session: { max_duration_minutes: 15 },
    transcription: { input_enabled: true, output_enabled: true, language_codes: ['en'] },
    vad: {
      automatic: true,
      start_of_speech_sensitivity: 'DEFAULT',
      end_of_speech_sensitivity: 'DEFAULT',
      prefix_padding_ms: null,
      silence_duration_ms: null,
    },
    car_audio_vad: {
      automatic: true,
      start_of_speech_sensitivity: 'START_SENSITIVITY_LOW',
      end_of_speech_sensitivity: 'DEFAULT',
      prefix_padding_ms: 300,
      silence_duration_ms: null,
    },
    affective_dialog: { enabled: false },
    proactivity: { enabled: true, proactive_audio: true },
    thinking: { include_thoughts: false, thinking_level: 'LOW' },
  },
  voice_session_id: 'sess-1',
  profile_id: 'default_assistant',
};

function makeCallbacks(): LiveInteractionsCallbacks {
  return {
    onConnected: vi.fn(),
    onAudio: vi.fn(),
    onAudioStop: vi.fn(),
    onInterrupted: vi.fn(),
    onTranscriptEvent: vi.fn(),
    onStatusUpdate: vi.fn(),
    onFunctionCall: vi.fn(),
    onError: vi.fn(),
    onClose: vi.fn(),
  };
}

describe('connectLiveInteraction lifecycle edge cases', () => {
  afterEach(() => {
    connectMock.mockReset();
    vi.useRealTimers();
  });

  it('notifies onClose when the server sends interaction.completed, but suppresses onClose for local close()', async () => {
    const queue: Array<Record<string, unknown> | null> = [];
    let waiter: (() => void) | null = null;
    const pushEvent = (ev: Record<string, unknown> | null) => {
      queue.push(ev);
      waiter?.();
      waiter = null;
    };

    connectMock.mockResolvedValue({
      send: vi.fn().mockResolvedValue(undefined),
      complete: vi.fn().mockResolvedValue(undefined),
      detach: vi.fn(),
      async *receive() {
        while (true) {
          if (queue.length === 0) {
            await new Promise<void>((resolve) => {
              waiter = resolve;
            });
          }
          const next = queue.shift();
          if (next === null || next === undefined) {
            return;
          }
          yield next;
        }
      },
    });

    const callbacks = makeCallbacks();
    pushEvent({ event_type: 'interaction.connected' });
    await connectLiveInteraction(sampleSession, callbacks);

    expect(callbacks.onConnected).toHaveBeenCalledTimes(1);
    expect(callbacks.onClose).not.toHaveBeenCalled();

    // Server-initiated completion should notify onClose so the hook disconnects and saves transcripts.
    pushEvent({ event_type: 'interaction.completed' });
    await vi.waitFor(() => {
      expect(callbacks.onClose).toHaveBeenCalledTimes(1);
    });
  });

  it('rejects if the receive stream closes before interaction.connected', async () => {
    const detach = vi.fn();
    connectMock.mockResolvedValue({
      send: vi.fn().mockResolvedValue(undefined),
      complete: vi.fn().mockResolvedValue(undefined),
      detach,
      receive: () => ({
        [Symbol.asyncIterator]: () => ({
          next: async () => ({ done: true, value: undefined }),
        }),
      }),
    });

    const callbacks = makeCallbacks();
    await expect(connectLiveInteraction(sampleSession, callbacks)).rejects.toThrow(
      'Live interaction closed before handshake completed'
    );
    expect(callbacks.onConnected).not.toHaveBeenCalled();
    expect(callbacks.onClose).not.toHaveBeenCalled();
    expect(detach).toHaveBeenCalledTimes(1);
  });

  it('rejects if the handshake times out without interaction.connected', async () => {
    vi.useFakeTimers();
    const detach = vi.fn();
    let releaseStream!: () => void;
    connectMock.mockResolvedValue({
      send: vi.fn().mockResolvedValue(undefined),
      complete: vi.fn().mockResolvedValue(undefined),
      detach,
      receive: () => ({
        [Symbol.asyncIterator]: () => ({
          next: async () => {
            await new Promise<void>((resolve) => {
              releaseStream = resolve;
            });
            return { done: true, value: undefined };
          },
        }),
      }),
    });

    const callbacks = makeCallbacks();
    const pending = connectLiveInteraction(sampleSession, callbacks);
    const assertion = expect(pending).rejects.toThrow(
      'Timed out waiting for live interaction handshake'
    );
    await vi.advanceTimersByTimeAsync(15_000);
    await assertion;
    releaseStream();

    expect(callbacks.onConnected).not.toHaveBeenCalled();
    expect(detach).toHaveBeenCalledTimes(1);
  });
});
