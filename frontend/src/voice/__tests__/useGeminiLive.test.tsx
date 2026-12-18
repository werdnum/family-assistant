import { InteractionStatus, type LiveServerMessage, type Session } from '@google/genai';
import { act, renderHook } from '@testing-library/react';
import { HttpResponse, http } from 'msw';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { server } from '../../test/setup.js';
import type { LiveInteractionsCallbacks } from '../liveInteractionsSession';
import type { EphemeralTokenResponse, LiveInteractionResponse } from '../types';
import { type GeminiLiveCallbacks, useGeminiLive } from '../useGeminiLive';

const setDuckingMock = vi.fn();

vi.mock('../useAudioCapture', () => ({
  useAudioCapture: () => ({
    isCapturing: false,
    error: null,
    audioLevel: 0,
    lastAudioFrameAt: null,
    startCapture: vi.fn().mockResolvedValue(undefined),
    stopCapture: vi.fn(),
    setDucking: setDuckingMock,
  }),
}));

vi.mock('../useAudioPlayback', () => ({
  useAudioPlayback: () => ({
    isPlaying: false,
    preparePlayback: vi.fn().mockResolvedValue(undefined),
    queueAudio: vi.fn(),
    clearQueue: vi.fn(),
    stopPlayback: vi.fn(),
  }),
}));

const sampleTokenResponse: EphemeralTokenResponse = {
  profile_id: 'default_assistant',
  token: 'auth_tokens/test',
  expires_at: '2026-12-02T22:00:00Z',
  tools: [],
  system_instruction: 'Be helpful.',
  model: 'gemini-4-live',
  api_version: 'v1beta',
  config: {
    model: 'gemini-4-live',
    voice: { name: 'Leda', language_code: 'en-AU' },
    session: { max_duration_minutes: 15 },
    transcription: {
      input_enabled: true,
      output_enabled: true,
      language_codes: ['en'],
      custom_vocabulary: [],
    },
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
};

function liveMessage(partial: Partial<LiveServerMessage>): LiveServerMessage {
  return partial as LiveServerMessage;
}

describe('useGeminiLive non-blocking thinking lifecycle', () => {
  afterEach(() => {
    delete window.__TEST_GEMINI_SESSION_FACTORY__;
    delete window.__TEST_LIVE_INTERACTION_FACTORY__;
    setDuckingMock.mockClear();
  });

  it('requests v1beta and supports_non_blocking_tools and tracks interactionStatus', async () => {
    let tokenBody: Record<string, unknown> = {};
    server.use(
      http.post('/api/gemini/ephemeral-token', async ({ request }) => {
        tokenBody = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json(sampleTokenResponse);
      }),
      http.post('/api/errors/', () => HttpResponse.json({ status: 'ok' }))
    );

    let capturedCallbacks: GeminiLiveCallbacks | undefined;
    window.__TEST_GEMINI_SESSION_FACTORY__ = async (_tokenData, callbacks) => {
      capturedCallbacks = callbacks;
      return {
        sendRealtimeInput: vi.fn(),
        sendToolResponse: vi.fn().mockResolvedValue(undefined),
        close: vi.fn(),
      } as unknown as Session;
    };

    const { result, unmount } = renderHook(() => useGeminiLive());
    await act(async () => {
      await result.current.connect('default_assistant');
    });

    expect(tokenBody).toEqual({
      profile_id: 'default_assistant',
      api_version: 'v1beta',
      supports_non_blocking_tools: true,
    });
    expect(result.current.sessionState.activity).toBe('listening');

    // Spoken filler finishes with turnComplete + interactionStatus: IN_PROGRESS -> stays processing.
    act(() => {
      capturedCallbacks?.onMessage(
        liveMessage({
          serverContent: {
            turnComplete: true,
            interactionStatus: InteractionStatus.IN_PROGRESS,
          },
        })
      );
    });
    expect(result.current.sessionState.activity).toBe('processing');

    // Final turn completes with IDLE -> returns to listening.
    act(() => {
      capturedCallbacks?.onMessage(
        liveMessage({
          serverContent: {
            turnComplete: true,
            interactionStatus: InteractionStatus.IDLE,
          },
        })
      );
    });
    expect(result.current.sessionState.activity).toBe('listening');

    unmount();
  });

  it('skips sending tool responses for cancelled non-blocking tool calls', async () => {
    let resolveFirstTool!: () => void;
    let markFirstToolStarted!: () => void;
    const firstToolGate = new Promise<void>((resolve) => {
      resolveFirstTool = resolve;
    });
    const firstToolStarted = new Promise<void>((resolve) => {
      markFirstToolStarted = resolve;
    });
    const executedTools: string[] = [];

    server.use(
      http.post('/api/gemini/ephemeral-token', () => HttpResponse.json(sampleTokenResponse)),
      http.post('/api/errors/', () => HttpResponse.json({ status: 'ok' })),
      http.post('/api/v1/chat/voice-sessions', () =>
        HttpResponse.json({ conversation_id: 'conv-1', message_count: 1 })
      ),
      http.post('/api/tools/execute/:name', async ({ params }) => {
        const name = String(params.name);
        executedTools.push(name);
        if (name === 'slow_tool') {
          markFirstToolStarted();
          await firstToolGate;
        }
        return HttpResponse.json({ result: `${name}-done` });
      })
    );

    const sendToolResponse = vi.fn().mockResolvedValue(undefined);
    let capturedCallbacks: GeminiLiveCallbacks | undefined;
    window.__TEST_GEMINI_SESSION_FACTORY__ = async (_tokenData, callbacks) => {
      capturedCallbacks = callbacks;
      return {
        sendRealtimeInput: vi.fn(),
        sendToolResponse,
        close: vi.fn(),
      } as unknown as Session;
    };

    const { result, unmount } = renderHook(() => useGeminiLive());
    await act(async () => {
      await result.current.connect();
    });

    // Trigger a slow tool call and wait until it is in flight, then cancel it.
    act(() => {
      capturedCallbacks?.onMessage(
        liveMessage({
          toolCall: {
            functionCalls: [{ id: 'call-1', name: 'slow_tool', args: {} }],
          },
        })
      );
    });
    await firstToolStarted;

    act(() => {
      capturedCallbacks?.onMessage(
        liveMessage({
          toolCallCancellation: { ids: ['call-1'] },
        })
      );
    });

    await act(async () => {
      resolveFirstTool();
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(executedTools).toEqual(['slow_tool']);
    expect(sendToolResponse).not.toHaveBeenCalled();

    unmount();
  });

  it('connects via Live Interactions, handles overlapping transcripts, async function calls, mute, and clean close', async () => {
    const liveInteractionResponse: LiveInteractionResponse = {
      interaction_id: 'v1_test_duplex',
      auth_token: 'auth_tokens/test_duplex',
      expires_at: '2026-12-18T05:30:00Z',
      model: 'gemini-live-duplex-1',
      api_version: 'v1beta',
      transport: 'webrtc',
      is_duplex: true,
      config: {
        ...sampleTokenResponse.config,
        model: 'gemini-live-duplex-1',
        api_mode: 'interactions',
        transport: 'webrtc',
      },
      voice_reminder_key: 'voice_mode_reminder',
      voice_reminder_after_seconds: 20,
      voice_session_id: 'sess-duplex-1',
      profile_id: 'default_assistant',
    };

    let interactionBody: Record<string, unknown> | undefined;
    server.use(
      http.post('/api/gemini/live-interaction', async ({ request }) => {
        interactionBody = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json(liveInteractionResponse);
      }),
      http.post('/api/errors/', () => HttpResponse.json({ status: 'ok' })),
      http.post('/api/v1/chat/voice-sessions', () =>
        HttpResponse.json({ conversation_id: 'conv-duplex', message_count: 2 })
      ),
      http.post('/api/tools/execute/:name', async ({ params }) =>
        HttpResponse.json({ result: { city: 'Sydney', temp_c: 24, tool: String(params.name) } })
      )
    );

    const setMutedMock = vi.fn();
    const sendFunctionResultMock = vi.fn().mockResolvedValue(undefined);
    const closeMock = vi.fn().mockResolvedValue(undefined);
    let capturedCallbacks: LiveInteractionsCallbacks | undefined;

    window.__TEST_LIVE_INTERACTION_FACTORY__ = async (_sessionData, callbacks) => {
      capturedCallbacks = callbacks;
      callbacks.onConnected();
      return {
        sendAudio: vi.fn(),
        setMuted: setMutedMock,
        sendFunctionResult: sendFunctionResultMock,
        close: closeMock,
      };
    };

    const { result, unmount } = renderHook(() => useGeminiLive());
    await act(async () => {
      await result.current.connect({
        profileId: 'default_assistant',
        apiMode: 'interactions',
        model: 'gemini-live-duplex-1',
        transport: 'webrtc',
      });
    });

    expect(interactionBody).toEqual({
      profile_id: 'default_assistant',
      model: 'gemini-live-duplex-1',
    });
    expect(result.current.sessionState.connection).toBe('connected');

    act(() => {
      capturedCallbacks?.onTranscriptEvent({
        event_type: 'output.transcript.start',
        transcript_id: 'm1',
        source: 'model',
      });
      capturedCallbacks?.onTranscriptEvent({
        event_type: 'output.transcript.delta',
        transcript_id: 'm1',
        source: 'model',
        transcription_type: 'final',
        text: 'Checking Sydney ',
      });
      capturedCallbacks?.onTranscriptEvent({
        event_type: 'output.transcript.start',
        transcript_id: 'u1',
        source: 'user',
      });
      capturedCallbacks?.onTranscriptEvent({
        event_type: 'output.transcript.delta',
        transcript_id: 'u1',
        source: 'user',
        transcription_type: 'final',
        text: 'thanks',
      });
      capturedCallbacks?.onTranscriptEvent({
        event_type: 'output.transcript.delta',
        transcript_id: 'm1',
        source: 'model',
        transcription_type: 'final',
        text: 'weather now.',
      });
    });

    expect(result.current.transcripts).toHaveLength(2);
    expect(result.current.transcripts[0].text).toBe('Checking Sydney weather now.');
    expect(result.current.transcripts[1].text).toBe('thanks');

    await act(async () => {
      capturedCallbacks?.onFunctionCall({
        id: 'fc-1',
        name: 'get_weather',
        args: { city: 'Sydney' },
      });
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(sendFunctionResultMock).toHaveBeenCalledWith({
      call_id: 'fc-1',
      name: 'get_weather',
      is_error: false,
      result: { result: { city: 'Sydney', temp_c: 24, tool: 'get_weather' } },
    });

    act(() => {
      result.current.setMuted(true);
    });
    expect(result.current.isMuted).toBe(true);
    expect(setMutedMock).toHaveBeenCalledWith(true);

    act(() => {
      result.current.disconnect();
    });
    expect(closeMock).toHaveBeenCalledTimes(1);

    unmount();
  });
});
