/**
 * Gemini Live Interactions API client for the web voice UI.
 *
 * Supports both transports exposed by the Live Interactions API (`v1beta`):
 * - WebRTC (`InteractionWebRTCTransport` + `"events"` DataChannel) — recommended for
 *   browsers, with native Opus RTP echo cancellation, jitter buffering, and silence framing.
 * - WebSocket (`transport: "websocket"`) — streams 16 kHz PCM in / 24 kHz PCM out,
 *   including Duplex 1's continuous zero-PCM keepalive loop while muted/idle.
 */

import {
  GoogleGenAI,
  InteractionWebRTCTransport,
  type InteractionWebRTCConnection,
  type InteractionWebSocketConnection,
} from '@google/genai';
import { arrayBufferToBase64 } from './audioUtils';
import type { LiveTranscriptEvent } from './rollingCaptions';
import type { GeminiToolCall, LiveInteractionResponse } from './types';

export type LiveInteractionConnection =
  | InteractionWebRTCConnection
  | InteractionWebSocketConnection;

export interface LiveInteractionServerEvent {
  event_type: string;
  transcript_id?: string;
  source?: string;
  transcription_type?: string;
  text?: string;
  data?: string;
  status?: string;
  call_id?: string;
  name?: string;
  arguments?: Record<string, unknown>;
  error?: { code?: string; message?: string };
}

export interface LiveInteractionsCallbacks {
  onConnected: () => void;
  onAudio: (base64Pcm24k: string) => void;
  onAudioStop: () => void;
  onInterrupted: () => void;
  onTranscriptEvent: (event: LiveTranscriptEvent) => void;
  onStatusUpdate: (status: string) => void;
  onFunctionCall: (toolCall: GeminiToolCall) => void;
  onAudioLevel?: (level: number, timestamp: number) => void;
  onError: (error: Error) => void;
  onClose: () => void;
}

export interface LiveInteractionsSessionHandle {
  sendAudio: (pcm16: ArrayBuffer) => void;
  setMuted: (muted: boolean) => void;
  sendFunctionResult: (payload: {
    call_id: string;
    name: string;
    is_error: boolean;
    result: unknown;
  }) => Promise<void>;
  close: () => Promise<void>;
}

declare global {
  interface Window {
    __TEST_LIVE_INTERACTION_FACTORY__?: (
      sessionData: LiveInteractionResponse,
      callbacks: LiveInteractionsCallbacks
    ) => Promise<LiveInteractionsSessionHandle>;
  }
}

// 100 ms of 16 kHz, 16-bit mono PCM silence (3,200 zero bytes) for Duplex WebSocket keepalive.
const DUPLEX_SILENCE_CHUNK_BYTES = 3200;
const DUPLEX_KEEPALIVE_INTERVAL_MS = 100;
const DUPLEX_SILENCE_BASE64 = arrayBufferToBase64(new ArrayBuffer(DUPLEX_SILENCE_CHUNK_BYTES));

function createMicLevelMonitor(
  stream: MediaStream,
  onLevel: (level: number, timestamp: number) => void
): () => void {
  if (typeof AudioContext === 'undefined') {
    return () => {};
  }
  let ctx: AudioContext | null = null;
  let timer: ReturnType<typeof setInterval> | null = null;
  try {
    ctx = new AudioContext();
    const source = ctx.createMediaStreamSource(stream);
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 256;
    source.connect(analyser);
    const buffer = new Float32Array(analyser.fftSize);
    timer = setInterval(() => {
      analyser.getFloatTimeDomainData(buffer);
      let sum = 0;
      for (let i = 0; i < buffer.length; i++) {
        sum += buffer[i] * buffer[i];
      }
      const rms = Math.sqrt(sum / buffer.length);
      onLevel(Math.min(1, rms * 4), Date.now());
    }, 100);
  } catch {
    // Non-fatal: UI still works without the visual level meter.
  }
  return () => {
    if (timer) {
      clearInterval(timer);
    }
    if (ctx) {
      void ctx.close().catch(() => {});
    }
  };
}

/**
 * Connect to a pre-created Gemini Live Interaction using either WebRTC or WebSocket.
 */
export async function connectLiveInteraction(
  sessionData: LiveInteractionResponse,
  callbacks: LiveInteractionsCallbacks
): Promise<LiveInteractionsSessionHandle> {
  if (typeof window !== 'undefined' && window.__TEST_LIVE_INTERACTION_FACTORY__) {
    return window.__TEST_LIVE_INTERACTION_FACTORY__(sessionData, callbacks);
  }

  const client = new GoogleGenAI({
    apiKey: sessionData.auth_token,
    apiVersion: sessionData.api_version,
  });

  let closed = false;
  let localCloseRequested = false;
  let notifiedClose = false;
  let muted = false;
  let lastAudioSentAt = 0;
  let currentConnection: LiveInteractionConnection | null = null;
  let webrtcTransport: InteractionWebRTCTransport | null = null;
  let mediaStream: MediaStream | null = null;
  let audioElement: HTMLAudioElement | null = null;
  let stopLevelMonitor: (() => void) | null = null;
  let keepaliveTimer: ReturnType<typeof setInterval> | null = null;

  if (sessionData.transport === 'webrtc') {
    mediaStream = await navigator.mediaDevices.getUserMedia({
      audio: {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
      video: false,
    });
    audioElement = document.createElement('audio');
    audioElement.autoplay = true;
    audioElement.setAttribute('playsinline', 'true');
    if (callbacks.onAudioLevel) {
      stopLevelMonitor = createMicLevelMonitor(mediaStream, callbacks.onAudioLevel);
    }
    webrtcTransport = new InteractionWebRTCTransport({
      mediaStream,
      audioElement,
    });
  }

  const openConnection = async (): Promise<LiveInteractionConnection> => {
    if (sessionData.transport === 'webrtc' && webrtcTransport) {
      return client.interactions.connect(
        sessionData.interaction_id,
        {
          transport: webrtcTransport,
          api_version: sessionData.api_version,
        },
        { timeout: 30_000 }
      );
    }
    return client.interactions.connect(sessionData.interaction_id, {
      transport: 'websocket',
      api_version: sessionData.api_version,
    });
  };

  const HANDSHAKE_TIMEOUT_MS = 15_000;
  let resolveConnected: () => void = () => {};
  let rejectConnected: (err: Error) => void = () => {};
  const connectedPromise = new Promise<void>((resolve, reject) => {
    resolveConnected = resolve;
    rejectConnected = reject;
  });
  let handshakeSettled = false;
  let handshakeTimer: ReturnType<typeof setTimeout> | null = null;

  const clearHandshakeTimer = () => {
    if (handshakeTimer) {
      clearTimeout(handshakeTimer);
      handshakeTimer = null;
    }
  };

  const markConnected = () => {
    if (!handshakeSettled) {
      handshakeSettled = true;
      clearHandshakeTimer();
      resolveConnected();
      callbacks.onConnected();
    }
  };

  const failHandshake = (err: Error) => {
    if (!handshakeSettled) {
      handshakeSettled = true;
      clearHandshakeTimer();
      rejectConnected(err);
    }
  };

  const startDuplexKeepaliveIfNeeded = () => {
    if (sessionData.transport !== 'websocket' || !sessionData.is_duplex || keepaliveTimer) {
      return;
    }
    keepaliveTimer = setInterval(() => {
      if (closed || !currentConnection) {
        return;
      }
      const elapsed = Date.now() - lastAudioSentAt;
      if (muted || elapsed >= DUPLEX_KEEPALIVE_INTERVAL_MS) {
        lastAudioSentAt = Date.now();
        void currentConnection
          .send({
            event_type: 'input.audio.append',
            data: DUPLEX_SILENCE_BASE64,
          })
          .catch(() => {});
      }
    }, DUPLEX_KEEPALIVE_INTERVAL_MS);
  };

  const cleanupMedia = () => {
    if (keepaliveTimer) {
      clearInterval(keepaliveTimer);
      keepaliveTimer = null;
    }
    if (stopLevelMonitor) {
      stopLevelMonitor();
      stopLevelMonitor = null;
    }
    if (mediaStream) {
      for (const track of mediaStream.getTracks()) {
        track.stop();
      }
      mediaStream = null;
    }
    if (audioElement) {
      audioElement.srcObject = null;
      audioElement = null;
    }
  };

  const runReceiveLoop = async (initialConn: LiveInteractionConnection) => {
    let conn: LiveInteractionConnection | null = initialConn;
    while (conn && !closed) {
      let shouldReconnect = false;
      try {
        for await (const rawEvent of conn.receive()) {
          if (closed) {
            break;
          }
          const event = rawEvent as unknown as LiveInteractionServerEvent;
          switch (event.event_type) {
            case 'interaction.connected':
              markConnected();
              startDuplexKeepaliveIfNeeded();
              break;
            case 'output.audio.append':
              if (event.data) {
                callbacks.onAudio(event.data);
              }
              break;
            case 'output.audio.stop':
              callbacks.onAudioStop();
              break;
            case 'output.interrupted':
              callbacks.onInterrupted();
              break;
            case 'output.transcript.start':
            case 'output.transcript.delta':
            case 'output.transcript.stop':
              callbacks.onTranscriptEvent(event as LiveTranscriptEvent);
              break;
            case 'interaction.status_update':
              if (event.status) {
                callbacks.onStatusUpdate(event.status);
              }
              break;
            case 'function_call':
              if (event.name) {
                callbacks.onFunctionCall({
                  id: event.call_id ?? `${event.name}-${Date.now()}`,
                  name: event.name,
                  args: event.arguments ?? {},
                });
              }
              break;
            case 'interaction.requires_reconnection':
              shouldReconnect = true;
              break;
            case 'interaction.completed':
            case 'interaction.cancelled':
              closed = true;
              break;
            case 'error': {
              const message = event.error?.message || event.error?.code || 'Live interaction error';
              const err = new Error(message);
              const failedBeforeConnect = !handshakeSettled;
              failHandshake(err);
              if (!failedBeforeConnect) {
                callbacks.onError(err);
              }
              closed = true;
              break;
            }
            default:
              // Safely ignore informational step.*, usage_update, and empty WebRTC wrappers.
              break;
          }
          if (closed) {
            break;
          }
        }
      } catch (err) {
        if (!closed && !localCloseRequested) {
          const error = err instanceof Error ? err : new Error(String(err));
          const failedBeforeConnect = !handshakeSettled;
          failHandshake(error);
          if (!failedBeforeConnect) {
            callbacks.onError(error);
          }
        }
        break;
      }

      if (shouldReconnect && !closed) {
        try {
          conn.detach();
          conn = await openConnection();
          currentConnection = conn;
          continue;
        } catch (err) {
          const error = err instanceof Error ? err : new Error(String(err));
          callbacks.onError(error);
          break;
        }
      }
      break;
    }

    const endedBeforeConnect = !handshakeSettled;
    if (endedBeforeConnect) {
      failHandshake(new Error('Live interaction closed before handshake completed'));
    }
    closed = true;
    cleanupMedia();
    if (!localCloseRequested && !notifiedClose && !endedBeforeConnect) {
      notifiedClose = true;
      callbacks.onClose();
    }
  };

  try {
    currentConnection = await openConnection();
    void runReceiveLoop(currentConnection);
    handshakeTimer = setTimeout(() => {
      failHandshake(new Error('Timed out waiting for live interaction handshake'));
    }, HANDSHAKE_TIMEOUT_MS);
    await connectedPromise;
  } catch (err) {
    localCloseRequested = true;
    closed = true;
    clearHandshakeTimer();
    if (currentConnection) {
      try {
        currentConnection.detach();
      } catch {
        // Ignore detach errors during failed startup.
      }
      currentConnection = null;
    }
    cleanupMedia();
    throw err;
  }

  return {
    sendAudio: (pcm16: ArrayBuffer) => {
      if (closed || muted || !currentConnection || sessionData.transport !== 'websocket') {
        return;
      }
      lastAudioSentAt = Date.now();
      const base64 = arrayBufferToBase64(pcm16);
      void currentConnection
        .send({
          event_type: 'input.audio.append',
          data: base64,
        })
        .catch((err: unknown) => {
          console.error('Error sending Live Interaction audio:', err);
        });
    },
    setMuted: (nextMuted: boolean) => {
      muted = nextMuted;
      if (sessionData.transport === 'webrtc' && webrtcTransport) {
        webrtcTransport.setAudioEnabled(!nextMuted);
      } else if (
        sessionData.transport === 'websocket' &&
        !sessionData.is_duplex &&
        nextMuted &&
        currentConnection &&
        !closed
      ) {
        void currentConnection.send({ event_type: 'input.audio.stop' }).catch(() => {});
      }
    },
    sendFunctionResult: async (payload) => {
      if (closed || !currentConnection) {
        return;
      }
      await currentConnection.send({
        event_type: 'function_result',
        call_id: payload.call_id,
        name: payload.name,
        is_error: payload.is_error,
        result: payload.result,
      });
    },
    close: async () => {
      if (localCloseRequested) {
        return;
      }
      localCloseRequested = true;
      closed = true;
      clearHandshakeTimer();
      const conn = currentConnection;
      currentConnection = null;
      if (conn) {
        try {
          await Promise.race([
            conn.complete(),
            new Promise<void>((resolve) => setTimeout(resolve, 1500)),
          ]);
        } catch {
          // Best-effort completion before detaching.
        }
        try {
          conn.detach();
        } catch {
          // Ignore detach errors during teardown.
        }
      }
      cleanupMedia();
    },
  };
}
