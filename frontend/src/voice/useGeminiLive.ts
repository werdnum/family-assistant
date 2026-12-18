/**
 * React hook for managing Gemini Live API connection.
 *
 * Handles:
 * - Ephemeral token fetching from backend
 * - WebSocket connection to Gemini Live API
 * - Audio streaming (send/receive)
 * - Transcription handling
 * - Tool call routing to backend
 */

import { GoogleGenAI, Modality, type LiveServerMessage, type Session } from '@google/genai';
import { useCallback, useEffect, useRef, useState } from 'react';
import { arrayBufferToBase64, base64ToArrayBuffer, generateTranscriptId } from './audioUtils';
import { configuredLiveOptions, inputAudioTranscriptionConfig } from './liveConnectOptions';
import {
  connectLiveInteraction,
  type LiveInteractionsSessionHandle,
} from './liveInteractionsSession';
import { RollingTranscriptAccumulator, type LiveTranscriptEvent } from './rollingCaptions';
import type {
  EphemeralTokenResponse,
  GeminiLiveState,
  GeminiToolCall,
  GeminiToolResponse,
  LiveInteractionResponse,
  TaintMetadata,
  TranscriptEntry,
  VoiceActivityState,
  VoiceConnectOptions,
  VoiceConnectionState,
  VoiceSessionState,
} from './types';
import { SESSION_CONFIG } from './types';
import { useAudioCapture } from './useAudioCapture';
import { useAudioPlayback } from './useAudioPlayback';
import { generateConversationId } from '../utils/uuid';

const GEMINI_API_HOST = 'generativelanguage.googleapis.com';

function reportVoiceToolEvent(
  event: string,
  fields: Record<string, string | number | boolean | null>
): void {
  void fetch('/api/errors/', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    keepalive: true,
    body: JSON.stringify({
      message: `Voice tool ${event}`,
      url: window.location.pathname,
      component_name: 'Voice.tools',
      error_type: 'component_error',
      severity: 'info',
      extra_data: { event, occurred_at: new Date().toISOString(), ...fields },
    }),
  }).catch(() => {});
}

/**
 * Callbacks for handling messages from Gemini Live session.
 * Used by both real SDK and test mocks.
 */
export interface GeminiLiveCallbacks {
  onMessage: (message: LiveServerMessage) => void;
  onError: (error: Error) => void;
  onClose: () => void;
}

/**
 * Test seam: allows injecting a mock session factory for integration tests.
 * When set, this factory is called instead of using the real GoogleGenAI SDK.
 *
 * The factory receives the token data and callbacks, and should return a mock Session object.
 * The mock should call the callbacks to simulate Gemini messages.
 *
 * @example
 * // In Playwright test:
 * await page.addInitScript(() => {
 *   window.__TEST_GEMINI_SESSION_FACTORY__ = async (tokenData, callbacks) => {
 *     // Simulate a tool call after 500ms
 *     setTimeout(() => {
 *       callbacks.onMessage({ toolCall: { functionCalls: [...] } });
 *     }, 500);
 *     return mockSession;
 *   };
 * });
 */
declare global {
  interface Window {
    __TEST_GEMINI_SESSION_FACTORY__?: (
      tokenData: EphemeralTokenResponse,
      callbacks: GeminiLiveCallbacks
    ) => Promise<Session>;
  }
}

/**
 * Hook for managing Gemini Live API connection and voice interaction.
 *
 * @returns Gemini Live state and control functions
 */
export function useGeminiLive(): GeminiLiveState {
  // Session state
  const [connectionState, setConnectionState] = useState<VoiceConnectionState>('disconnected');
  const [activityState, setActivityState] = useState<VoiceActivityState>('idle');
  const [error, setError] = useState<string | null>(null);
  const [sessionStartTime, setSessionStartTime] = useState<number | null>(null);
  const [sessionDuration, setSessionDuration] = useState(0);
  const [transcripts, setTranscripts] = useState<TranscriptEntry[]>([]);
  const transcriptsRef = useRef<TranscriptEntry[]>([]);
  const conversationIdRef = useRef<string | null>(null);
  const savedConversationIdRef = useRef<string | null>(null);
  const attemptIdRef = useRef<string | null>(null);
  const [connectingStatus, setConnectingStatus] = useState<string | undefined>(undefined);
  const [isMuted, setIsMutedState] = useState(false);
  const [webrtcAudioLevel, setWebrtcAudioLevel] = useState(0);
  const [webrtcLastAudioFrameAt, setWebrtcLastAudioFrameAt] = useState<number | null>(null);
  const [isWebrtcCapturing, setIsWebrtcCapturing] = useState(false);

  // Refs for mutable state
  const sessionRef = useRef<Session | null>(null);
  const interactionSessionRef = useRef<LiveInteractionsSessionHandle | null>(null);
  const rollingCaptionsRef = useRef<RollingTranscriptAccumulator>(
    new RollingTranscriptAccumulator()
  );
  const clientRef = useRef<GoogleGenAI | null>(null);
  const isMutedRef = useRef(false);
  const canSendRealtimeInputRef = useRef(false);
  const sessionTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const duckingTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const toolProfileIdRef = useRef<string | undefined>(undefined);
  const toolTaintMetadataRef = useRef<TaintMetadata>({
    version: 'runtime_v1',
    max_tier: 'trusted_user',
    history_high_taint_present: false,
    fresh_high_taint_seen_at_sequence: null,
    sources: [],
  });
  // Store max duration from backend config (in minutes)
  const maxDurationMinutesRef = useRef<number>(SESSION_CONFIG.MAX_DURATION_MINUTES);
  // Track last transcription for accumulation (speaker, timestamp, entry ID)
  const lastTranscriptRef = useRef<{
    role: 'user' | 'assistant';
    timestamp: number;
    entryId: string;
  } | null>(null);
  // Gap threshold in ms - start new entry if gap exceeds this
  const TRANSCRIPTION_GAP_MS = 2000;
  // The model has no clock of its own, so the system instruction tells it not to
  // guess when another spoken update is due and to wait to be told. These refs
  // are how it gets told: the timestamp of the last thing that broke the silence
  // (assistant audio, the user speaking, or a reminder already sent), and the key
  // and threshold the backend serves alongside the token.
  const silenceBrokenAtRef = useRef<number>(Date.now());
  const voiceReminderRef = useRef<{ key: string; afterMs: number } | null>(null);
  // Serialize overlapping NON_BLOCKING tool call batches so taint metadata
  // updates remain ordered, and track cancellations from toolCallCancellation.
  const toolExecutionTailRef = useRef<Promise<void>>(Promise.resolve());
  const cancelledToolCallIdsRef = useRef<Set<string>>(new Set());
  const activeToolCallCountRef = useRef<number>(0);

  // Audio hooks
  const audioPlayback = useAudioPlayback();

  // Store audio control functions in refs to avoid dependency issues with disconnect
  const stopCaptureRef = useRef<() => void>(() => {});
  const stopPlaybackRef = useRef<() => void>(() => {});
  const disconnectRef = useRef<() => void>(() => {});
  const setDuckingRef = useRef<(isDucked: boolean) => void>(() => {});

  /**
   * Handle incoming audio data from Gemini.
   */
  const handleAudioResponse = useCallback(
    (audioData: string) => {
      const pcmData = base64ToArrayBuffer(audioData);
      audioPlayback.queueAudio(pcmData);
      silenceBrokenAtRef.current = Date.now();
      setActivityState('speaking');
    },
    [audioPlayback]
  );

  /**
   * Handle transcription updates from Gemini.
   * Accumulates text for the same speaker, creates new entry on speaker change or time gap.
   */
  const handleTranscription = useCallback((text: string, role: 'user' | 'assistant') => {
    if (!text) {
      return;
    }

    const now = Date.now();
    const last = lastTranscriptRef.current;

    // While the user is talking there is no dead air to apologise for, so their
    // speech restarts the clock just as the assistant's own does.
    if (role === 'user') {
      silenceBrokenAtRef.current = now;
    }

    // Check if we should append to existing entry or create new one
    const shouldAppend =
      last !== null && last.role === role && now - last.timestamp < TRANSCRIPTION_GAP_MS;

    if (shouldAppend && last) {
      // Append to existing entry
      const updated = [...transcriptsRef.current];
      const lastIndex = updated.findIndex((t) => t.id === last.entryId);
      if (lastIndex >= 0) {
        updated[lastIndex] = {
          ...updated[lastIndex],
          text: updated[lastIndex].text + text,
        };
      }
      transcriptsRef.current = updated;
      setTranscripts(updated);
      lastTranscriptRef.current = { role, timestamp: now, entryId: last.entryId };
    } else {
      // Create new entry
      const newId = generateTranscriptId();
      const newEntry: TranscriptEntry = {
        id: newId,
        role,
        text: text,
        timestamp: new Date(),
        isFinal: true,
      };
      transcriptsRef.current = [...transcriptsRef.current, newEntry];
      setTranscripts(transcriptsRef.current);
      lastTranscriptRef.current = { role, timestamp: now, entryId: newId };
    }
  }, []);

  /**
   * Execute a tool call via the backend.
   */
  const executeToolCall = useCallback(
    async (toolCall: GeminiToolCall): Promise<GeminiToolResponse> => {
      const fields = {
        attempt_id: attemptIdRef.current,
        conversation_id: conversationIdRef.current,
        call_id: toolCall.id.slice(0, 100),
        tool_name: toolCall.name.slice(0, 64),
        target_tool:
          toolCall.name === 'call_tool' && typeof toolCall.args.name === 'string'
            ? toolCall.args.name.slice(0, 64)
            : null,
      };
      reportVoiceToolEvent('execution_started', fields);
      const startedAt = Date.now();
      try {
        const response = await fetch(`/api/tools/execute/${toolCall.name}`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({
            arguments: toolCall.args,
            taint_metadata: toolTaintMetadataRef.current,
            profile_id: toolProfileIdRef.current,
            voice_conversation_id: conversationIdRef.current,
          }),
        });

        if (!response.ok) {
          const errorData = await response.json().catch(() => ({}));
          if (errorData.taint_metadata) {
            toolTaintMetadataRef.current = errorData.taint_metadata as TaintMetadata;
          }
          reportVoiceToolEvent('failed', {
            ...fields,
            status_code: response.status,
            duration_ms: Date.now() - startedAt,
          });
          return {
            id: toolCall.id,
            name: toolCall.name,
            response: {
              error: errorData.detail || `Tool execution failed with status ${response.status}`,
            },
          };
        }

        const result = await response.json();
        if (result.taint_metadata) {
          toolTaintMetadataRef.current = result.taint_metadata as TaintMetadata;
        }
        reportVoiceToolEvent('succeeded', {
          ...fields,
          status_code: response.status,
          duration_ms: Date.now() - startedAt,
        });
        return {
          id: toolCall.id,
          name: toolCall.name,
          response: { result: result.result },
        };
      } catch (err) {
        reportVoiceToolEvent('failed', {
          ...fields,
          status_code: null,
          duration_ms: Date.now() - startedAt,
        });
        return {
          id: toolCall.id,
          name: toolCall.name,
          response: {
            error: err instanceof Error ? err.message : 'Unknown error executing tool',
          },
        };
      }
    },
    []
  );

  /**
   * Handle tool calls from Gemini.
   * Creates transcript entries for each tool call to show in the UI.
   */
  const handleToolCalls = useCallback(
    async (toolCalls: GeminiToolCall[]) => {
      const session = sessionRef.current;
      if (!session) {
        return;
      }

      setActivityState('processing');

      lastTranscriptRef.current = null;

      // Create transcript entries for each tool call with 'running' status (batched)
      const toolEntryIds: Record<string, string> = {};
      const newToolEntries: TranscriptEntry[] = toolCalls.map((toolCall) => {
        reportVoiceToolEvent('proposed', {
          attempt_id: attemptIdRef.current,
          conversation_id: conversationIdRef.current,
          call_id: toolCall.id.slice(0, 100),
          tool_name: toolCall.name.slice(0, 64),
          target_tool:
            toolCall.name === 'call_tool' && typeof toolCall.args.name === 'string'
              ? toolCall.args.name.slice(0, 64)
              : null,
        });
        const entryId = generateTranscriptId();
        toolEntryIds[toolCall.id] = entryId;
        return {
          id: entryId,
          role: 'tool' as const,
          text: toolCall.name,
          timestamp: new Date(),
          isFinal: true,
          toolName: toolCall.name,
          toolArgs: toolCall.args,
          toolStatus: 'running' as const,
        };
      });
      transcriptsRef.current = [...transcriptsRef.current, ...newToolEntries];
      setTranscripts(transcriptsRef.current);
      activeToolCallCountRef.current += toolCalls.length;

      const runBatch = async () => {
        const responses: GeminiToolResponse[] = [];
        try {
          for (const toolCall of toolCalls) {
            if (sessionRef.current !== session) {
              break;
            }
            if (cancelledToolCallIdsRef.current.has(toolCall.id)) {
              cancelledToolCallIdsRef.current.delete(toolCall.id);
              transcriptsRef.current = transcriptsRef.current.map((entry) =>
                entry.id === toolEntryIds[toolCall.id]
                  ? {
                      ...entry,
                      toolStatus: 'error',
                      toolResult: 'Cancelled',
                      toolCompletedAt: new Date(),
                    }
                  : entry
              );
              setTranscripts(transcriptsRef.current);
              continue;
            }
            const response = await executeToolCall(toolCall);
            const wasCancelled = cancelledToolCallIdsRef.current.delete(toolCall.id);
            transcriptsRef.current = transcriptsRef.current.map((entry) =>
              entry.id === toolEntryIds[response.id]
                ? {
                    ...entry,
                    toolStatus: wasCancelled
                      ? 'error'
                      : response.response.error
                        ? 'error'
                        : 'complete',
                    toolResult: wasCancelled
                      ? 'Cancelled'
                      : response.response.error || response.response.result,
                    toolCompletedAt: new Date(),
                  }
                : entry
            );
            setTranscripts(transcriptsRef.current);
            if (!wasCancelled) {
              responses.push(response);
            }
          }
        } finally {
          activeToolCallCountRef.current = Math.max(
            0,
            activeToolCallCountRef.current - toolCalls.length
          );
        }

        // Check if session was closed while awaiting tool calls
        if (sessionRef.current !== session || responses.length === 0) {
          return;
        }

        // Send tool responses back to Gemini
        try {
          // A tool result is the only thing that reaches a model waiting on one, so
          // this is where the silence is reported. A single slow call therefore gets
          // no update until it returns; the acknowledgement before the lookup starts
          // is what covers that, and a sequence of calls is reminded between them.
          const reminder = voiceReminderRef.current;
          const silentFor = Date.now() - silenceBrokenAtRef.current;
          const remindNow = reminder !== null && silentFor >= reminder.afterMs;
          if (remindNow) {
            // Re-arm from here rather than from the assistant's next word: if it
            // ignores the reminder, the user is owed another one an interval later.
            silenceBrokenAtRef.current = Date.now();
          }

          const functionResponses = responses.map((r, index) => ({
            id: r.id,
            name: r.name,
            // One reminder per round trip, on the first result, so a batch of tool
            // calls does not repeat it once per call.
            response:
              remindNow && reminder !== null && index === 0
                ? {
                    ...r.response,
                    [reminder.key]:
                      `You have been silent for about ${Math.round(silentFor / 1000)} ` +
                      'seconds. Say a few words to the user so they know you are still ' +
                      'working, then carry on.',
                  }
                : r.response,
          }));

          await session.sendToolResponse({ functionResponses });
          reportVoiceToolEvent('responses_sent', {
            attempt_id: attemptIdRef.current,
            conversation_id: conversationIdRef.current,
            call_count: responses.length,
          });
        } catch (err) {
          reportVoiceToolEvent('responses_send_failed', {
            attempt_id: attemptIdRef.current,
            conversation_id: conversationIdRef.current,
            call_count: responses.length,
          });
          console.error('Error sending tool responses:', err);
        }
      };

      const next = toolExecutionTailRef.current.then(runBatch, runBatch);
      toolExecutionTailRef.current = next;
      await next;
    },
    [executeToolCall]
  );

  const setMuted = useCallback((muted: boolean) => {
    isMutedRef.current = muted;
    setIsMutedState(muted);
    interactionSessionRef.current?.setMuted(muted);
  }, []);

  /**
   * Handle a single async function_call from the Live Interactions API.
   */
  const handleInteractionFunctionCall = useCallback(
    async (toolCall: GeminiToolCall) => {
      const handle = interactionSessionRef.current;
      if (!handle) {
        return;
      }

      const runOne = async () => {
        if (interactionSessionRef.current !== handle) {
          return;
        }
        setActivityState('processing');
        rollingCaptionsRef.current.breakSpeakerContinuity();
        activeToolCallCountRef.current += 1;

        reportVoiceToolEvent('proposed', {
          attempt_id: attemptIdRef.current,
          conversation_id: conversationIdRef.current,
          call_id: toolCall.id.slice(0, 100),
          tool_name: toolCall.name.slice(0, 64),
          target_tool:
            toolCall.name === 'call_tool' && typeof toolCall.args.name === 'string'
              ? toolCall.args.name.slice(0, 64)
              : null,
        });

        const entryId = generateTranscriptId();
        const updatedWithRunning = rollingCaptionsRef.current.appendEntries([
          {
            id: entryId,
            role: 'tool',
            text: toolCall.name,
            timestamp: new Date(),
            isFinal: true,
            toolName: toolCall.name,
            toolArgs: toolCall.args,
            toolStatus: 'running',
          },
        ]);
        transcriptsRef.current = updatedWithRunning;
        setTranscripts(updatedWithRunning);

        try {
          const response = await executeToolCall(toolCall);
          const updatedWithResult = rollingCaptionsRef.current.updateEntry(entryId, (entry) => ({
            ...entry,
            toolStatus: response.response.error ? 'error' : 'complete',
            toolResult: response.response.error || response.response.result,
            toolCompletedAt: new Date(),
          }));
          transcriptsRef.current = updatedWithResult;
          setTranscripts(updatedWithResult);

          if (interactionSessionRef.current !== handle) {
            return;
          }

          const reminder = voiceReminderRef.current;
          const silentFor = Date.now() - silenceBrokenAtRef.current;
          const remindNow = reminder !== null && silentFor >= reminder.afterMs;
          if (remindNow) {
            silenceBrokenAtRef.current = Date.now();
          }
          const resultPayload =
            remindNow && reminder !== null
              ? {
                  ...response.response,
                  [reminder.key]:
                    `You have been silent for about ${Math.round(silentFor / 1000)} ` +
                    'seconds. Say a few words to the user so they know you are still ' +
                    'working, then carry on.',
                }
              : response.response;

          await handle.sendFunctionResult({
            call_id: response.id,
            name: response.name,
            is_error: Boolean(response.response.error),
            result: resultPayload,
          });
          reportVoiceToolEvent('responses_sent', {
            attempt_id: attemptIdRef.current,
            conversation_id: conversationIdRef.current,
            call_count: 1,
          });
        } catch (err) {
          reportVoiceToolEvent('responses_send_failed', {
            attempt_id: attemptIdRef.current,
            conversation_id: conversationIdRef.current,
            call_count: 1,
          });
          console.error('Error handling Live Interaction function_call:', err);
        } finally {
          activeToolCallCountRef.current = Math.max(0, activeToolCallCountRef.current - 1);
        }
      };

      const next = toolExecutionTailRef.current.then(runOne, runOne);
      toolExecutionTailRef.current = next;
      await next;
    },
    [executeToolCall]
  );

  /**
   * Send audio data to Gemini.
   */
  const sendAudio = useCallback((audioData: ArrayBuffer) => {
    if (!canSendRealtimeInputRef.current || isMutedRef.current) {
      return;
    }

    if (interactionSessionRef.current) {
      interactionSessionRef.current.sendAudio(audioData);
      return;
    }

    if (!sessionRef.current) {
      return;
    }

    try {
      const base64Audio = arrayBufferToBase64(audioData);
      sessionRef.current.sendRealtimeInput({
        audio: {
          data: base64Audio,
          mimeType: 'audio/pcm;rate=16000',
        },
      });
    } catch (err) {
      console.error('Error sending audio:', err);
    }
  }, []);

  // Audio capture with callback to send to Gemini
  const audioCapture = useAudioCapture({
    onAudioData: sendAudio,
    onError: (err) => setError(err),
  });

  // Keep refs up to date for stable disconnect function
  stopCaptureRef.current = audioCapture.stopCapture;
  stopPlaybackRef.current = audioPlayback.stopPlayback;
  setDuckingRef.current = audioCapture.setDucking;

  /**
   * Handle incoming messages from the Gemini session (callback-based API).
   */
  const handleSessionMessage = useCallback(
    (message: LiveServerMessage) => {
      // Handle different message types
      if (message.serverContent) {
        const content = message.serverContent;

        // Handle model turn (assistant speaking)
        if (content.modelTurn?.parts) {
          for (const part of content.modelTurn.parts) {
            if (part.inlineData?.data) {
              handleAudioResponse(part.inlineData.data);
            }
            // Thought summaries (thinking.include_thoughts) are not speech.
            if (part.text && !part.thought) {
              handleTranscription(part.text, 'assistant');
            }
          }
        }

        // Handle turn completion and interaction status.
        // With NON_BLOCKING background thinking, turnComplete fires after a
        // spoken filler with interactionStatus === 'IN_PROGRESS' (or
        // 'REQUIRES_ACTION'); stay in 'processing' until IDLE arrives.
        const interactionStatus = content.interactionStatus;
        if (interactionStatus === 'IN_PROGRESS' || interactionStatus === 'REQUIRES_ACTION') {
          setActivityState('processing');
        } else if (interactionStatus === 'IDLE' || content.turnComplete) {
          setActivityState(activeToolCallCountRef.current > 0 ? 'processing' : 'listening');
        }

        // Handle interruption
        if (content.interrupted) {
          audioPlayback.stopPlayback();
          setActivityState('listening');
        }

        // Handle input transcription (user speech) - append in real-time
        if (content.inputTranscription?.text) {
          handleTranscription(content.inputTranscription.text, 'user');
        }

        // Handle output transcription (assistant speech) - append in real-time
        if (content.outputTranscription?.text) {
          handleTranscription(content.outputTranscription.text, 'assistant');
        }
      }

      // Handle tool calls
      if (message.toolCall?.functionCalls) {
        const toolCalls: GeminiToolCall[] = message.toolCall.functionCalls.map((fc) => ({
          id: fc.id || generateTranscriptId(),
          name: fc.name || '',
          args: (fc.args as Record<string, unknown>) || {},
        }));
        // Handle tool calls asynchronously
        handleToolCalls(toolCalls).catch((err) => {
          console.error('Error handling tool calls:', err);
        });
      }

      // Handle tool call cancellations (relevant for NON_BLOCKING tool calls)
      if (message.toolCallCancellation?.ids) {
        for (const id of message.toolCallCancellation.ids) {
          cancelledToolCallIdsRef.current.add(id);
        }
        reportVoiceToolEvent('cancelled', {
          attempt_id: attemptIdRef.current,
          conversation_id: conversationIdRef.current,
          call_count: message.toolCallCancellation.ids.length,
        });
      }

      // Handle go away (session ending)
      if (message.goAway) {
        console.warn('Received GoAway from Gemini, session ending');
        // Could implement reconnection here
      }
    },
    [handleAudioResponse, handleTranscription, handleToolCalls, audioPlayback]
  );

  /**
   * Handle session errors (callback-based API).
   */
  const handleSessionError = useCallback((err: Error) => {
    console.error('Gemini session error:', err);
    if (sessionRef.current || interactionSessionRef.current) {
      disconnectRef.current();
    }
    setError(err.message);
    setConnectionState('error');
  }, []);

  /**
   * Handle session close (callback-based API).
   */
  const handleSessionClose = useCallback(() => {
    if (!sessionRef.current && !interactionSessionRef.current) {
      return;
    }
    console.warn('Gemini session closed unexpectedly');
    disconnectRef.current();
  }, []);

  /**
   * Connect to Gemini Live API (either BidiGenerateContent or Live Interactions API).
   */
  const connect = useCallback(
    async (profileIdOrOptions?: string | VoiceConnectOptions) => {
      if (connectionState === 'connecting' || connectionState === 'connected') {
        return;
      }

      const options: VoiceConnectOptions =
        typeof profileIdOrOptions === 'string'
          ? { profileId: profileIdOrOptions }
          : (profileIdOrOptions ?? {});
      const profileId = options.profileId;
      const useLiveInteractions =
        options.apiMode === 'interactions' ||
        options.model === 'gemini-live-duplex-1' ||
        (options.apiMode !== 'bidi' && options.model === 'gemini-live-1');

      try {
        setConnectionState('connecting');
        setConnectingStatus(
          useLiveInteractions ? 'Creating live session...' : 'Starting microphone...'
        );
        setError(null);
        setTranscripts([]);
        transcriptsRef.current = [];
        rollingCaptionsRef.current.reset();
        conversationIdRef.current = generateConversationId();
        savedConversationIdRef.current = null;
        attemptIdRef.current = crypto.randomUUID();
        const attemptId = attemptIdRef.current;
        setSessionDuration(0);
        setIsMutedState(false);
        isMutedRef.current = false;
        setWebrtcAudioLevel(0);
        setWebrtcLastAudioFrameAt(null);
        setIsWebrtcCapturing(false);
        lastTranscriptRef.current = null;
        toolProfileIdRef.current = profileId;
        toolTaintMetadataRef.current = {
          version: 'runtime_v1',
          max_tier: 'trusted_user',
          history_high_taint_present: false,
          fresh_high_taint_seen_at_sequence: null,
          sources: [],
        };
        canSendRealtimeInputRef.current = false;
        toolExecutionTailRef.current = Promise.resolve();
        cancelledToolCallIdsRef.current.clear();
        activeToolCallCountRef.current = 0;

        if (useLiveInteractions) {
          const interactionResponse = await fetch('/api/gemini/live-interaction', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
            },
            body: JSON.stringify({
              profile_id: profileId,
              ...(options.model ? { model: options.model } : {}),
            }),
          });

          if (!interactionResponse.ok) {
            const errorData = await interactionResponse.json().catch(() => ({}));
            throw new Error(errorData.detail || 'Failed to create live voice interaction');
          }

          const rawSessionData: LiveInteractionResponse = await interactionResponse.json();
          const sessionData: LiveInteractionResponse = options.transport
            ? { ...rawSessionData, transport: options.transport }
            : rawSessionData;
          toolProfileIdRef.current = sessionData.profile_id;
          voiceReminderRef.current =
            sessionData.voice_reminder_key &&
            typeof sessionData.voice_reminder_after_seconds === 'number'
              ? {
                  key: sessionData.voice_reminder_key,
                  afterMs: sessionData.voice_reminder_after_seconds * 1000,
                }
              : null;
          silenceBrokenAtRef.current = Date.now();

          if (sessionData.transport === 'websocket') {
            setConnectingStatus('Starting microphone...');
            await audioPlayback.preparePlayback();
            await audioCapture.startCapture();
          }

          setConnectingStatus(
            sessionData.transport === 'webrtc'
              ? 'Connecting over WebRTC...'
              : 'Connecting to Gemini...'
          );

          const handle = await connectLiveInteraction(sessionData, {
            onConnected: () => {
              if (attemptIdRef.current === attemptId) {
                setActivityState('listening');
              }
            },
            onAudio: (base64Pcm24k) => {
              if (attemptIdRef.current === attemptId) {
                handleAudioResponse(base64Pcm24k);
              }
            },
            onAudioStop: () => {
              if (attemptIdRef.current === attemptId && activeToolCallCountRef.current === 0) {
                setActivityState('listening');
              }
            },
            onInterrupted: () => {
              if (attemptIdRef.current === attemptId) {
                audioPlayback.stopPlayback();
                setActivityState('listening');
              }
            },
            onTranscriptEvent: (event: LiveTranscriptEvent) => {
              if (attemptIdRef.current !== attemptId) {
                return;
              }
              if (event.source === 'user' && event.text) {
                silenceBrokenAtRef.current = Date.now();
              } else if (event.source === 'model' && event.text) {
                silenceBrokenAtRef.current = Date.now();
              }
              const nextEntries = rollingCaptionsRef.current.handleEvent(event);
              if (nextEntries) {
                transcriptsRef.current = nextEntries;
                setTranscripts(nextEntries);
              }
            },
            onStatusUpdate: (status) => {
              if (attemptIdRef.current !== attemptId) {
                return;
              }
              if (status === 'in_progress' || status === 'requires_action') {
                setActivityState('processing');
              } else if (status === 'idle') {
                setActivityState(activeToolCallCountRef.current > 0 ? 'processing' : 'listening');
              }
            },
            onFunctionCall: (toolCall) => {
              if (attemptIdRef.current === attemptId) {
                handleInteractionFunctionCall(toolCall).catch((err) => {
                  console.error('Error handling interaction function call:', err);
                });
              }
            },
            onAudioLevel: (level, ts) => {
              if (attemptIdRef.current === attemptId) {
                setWebrtcAudioLevel(level);
                setWebrtcLastAudioFrameAt(ts);
              }
            },
            onError: (err) => {
              if (attemptIdRef.current === attemptId) {
                handleSessionError(err);
              }
            },
            onClose: () => {
              if (attemptIdRef.current === attemptId) {
                handleSessionClose();
              }
            },
          });

          interactionSessionRef.current = handle;
          canSendRealtimeInputRef.current = true;
          if (sessionData.transport === 'webrtc') {
            setIsWebrtcCapturing(true);
          }

          setConnectionState('connected');
          reportVoiceToolEvent('session_connected', {
            attempt_id: attemptIdRef.current,
            conversation_id: conversationIdRef.current,
            api_mode: 'interactions',
            transport: sessionData.transport,
            model: sessionData.model,
          });
          setActivityState('listening');
          setSessionStartTime(Date.now());
          setConnectingStatus(undefined);

          maxDurationMinutesRef.current = sessionData.config.session.max_duration_minutes;
          sessionTimerRef.current = setInterval(() => {
            setSessionDuration((prev) => {
              const newDuration = prev + 1;
              if (newDuration >= maxDurationMinutesRef.current * 60) {
                disconnect();
              }
              return newDuration;
            });
          }, 1000);
          return;
        }

        await audioPlayback.preparePlayback();
        await audioCapture.startCapture();

        // Fetch ephemeral token from backend
        setConnectingStatus('Fetching token...');
        const tokenResponse = await fetch('/api/gemini/ephemeral-token', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({
            profile_id: profileId,
            api_version: 'v1beta',
            supports_non_blocking_tools: true,
          }),
        });

        if (!tokenResponse.ok) {
          const errorData = await tokenResponse.json().catch(() => ({}));
          throw new Error(errorData.detail || 'Failed to get ephemeral token');
        }

        const tokenData: EphemeralTokenResponse = await tokenResponse.json();
        toolProfileIdRef.current = tokenData.profile_id;
        voiceReminderRef.current =
          tokenData.voice_reminder_key && typeof tokenData.voice_reminder_after_seconds === 'number'
            ? {
                key: tokenData.voice_reminder_key,
                afterMs: tokenData.voice_reminder_after_seconds * 1000,
              }
            : null;
        silenceBrokenAtRef.current = Date.now();

        setConnectingStatus('Connecting to Gemini...');

        // Create callbacks object for the session
        const callbacks: GeminiLiveCallbacks = {
          onMessage: (message) => {
            if (attemptIdRef.current === attemptId) {
              handleSessionMessage(message);
            }
          },
          onError: (error) => {
            if (attemptIdRef.current === attemptId) {
              handleSessionError(error);
            }
          },
          onClose: () => {
            if (attemptIdRef.current === attemptId) {
              handleSessionClose();
            }
          },
        };

        let session: Session;

        // Create a promise that resolves when WebSocket is actually open
        // This is necessary because live.connect() returns before the WebSocket is ready
        let resolveOpen: () => void;
        let rejectOpen: (error: Error) => void;
        const openPromise = new Promise<void>((resolve, reject) => {
          resolveOpen = resolve;
          rejectOpen = reject;
        });

        // Check for test seam - allows injecting mock session for integration tests
        if (typeof window !== 'undefined' && window.__TEST_GEMINI_SESSION_FACTORY__) {
          session = await window.__TEST_GEMINI_SESSION_FACTORY__(tokenData, callbacks);
          // For tests, resolve immediately since there's no real WebSocket
          resolveOpen!();
        } else {
          // Create Gemini client with ephemeral token
          const client = new GoogleGenAI({
            apiKey: tokenData.token,
            httpOptions: {
              apiVersion: tokenData.api_version ?? 'v1alpha',
              baseUrl: `https://${GEMINI_API_HOST}`,
            },
          });
          clientRef.current = client;

          // Create live session with callback-based message handling
          session = await client.live.connect({
            model: tokenData.model,
            callbacks: {
              onopen: () => {
                resolveOpen!();
              },
              onmessage: callbacks.onMessage,
              onerror: (e: ErrorEvent) => {
                const error = new Error(e.message || 'WebSocket error');
                rejectOpen!(error);
                callbacks.onError(error);
              },
              onclose: (e: CloseEvent) => {
                // Reject openPromise if connection closes before opening
                rejectOpen!(new Error(e.reason || 'Connection closed before opening'));
                callbacks.onClose();
              },
            },
            config: {
              responseModalities: [Modality.AUDIO],
              systemInstruction: {
                parts: [{ text: tokenData.system_instruction }],
              },
              tools: tokenData.tools,
              speechConfig: {
                voiceConfig: {
                  prebuiltVoiceConfig: {
                    voiceName: tokenData.config.voice.name,
                  },
                },
                ...(tokenData.config.voice.language_code
                  ? { languageCode: tokenData.config.voice.language_code }
                  : {}),
              },
              // Enable transcription for UI display (always on for frontend)
              inputAudioTranscription: inputAudioTranscriptionConfig(
                tokenData.config.transcription
              ),
              outputAudioTranscription: {},
              ...configuredLiveOptions(tokenData.config),
            },
          });
        }
        sessionRef.current = session;

        // Wait for WebSocket to actually be open before starting audio capture
        // This prevents "WebSocket is already in CLOSING or CLOSED state" errors
        setConnectingStatus('Waiting for connection...');
        await openPromise;
        canSendRealtimeInputRef.current = true;

        // Set up session state
        setConnectionState('connected');
        reportVoiceToolEvent('session_connected', {
          attempt_id: attemptIdRef.current,
          conversation_id: conversationIdRef.current,
          function_count: tokenData.tools.reduce(
            (count, tool) => count + (tool.functionDeclarations?.length ?? 0),
            0
          ),
        });
        setActivityState('listening');
        setSessionStartTime(Date.now());
        setConnectingStatus(undefined); // Clear connecting status

        // Store max duration from backend config
        maxDurationMinutesRef.current = tokenData.config.session.max_duration_minutes;

        // Start session timer
        sessionTimerRef.current = setInterval(() => {
          setSessionDuration((prev) => {
            const newDuration = prev + 1;
            // Auto-disconnect at max duration (using backend config value)
            if (newDuration >= maxDurationMinutesRef.current * 60) {
              disconnect();
            }
            return newDuration;
          });
        }, 1000);
      } catch (err) {
        console.error('Error connecting to Gemini:', err);
        stopCaptureRef.current();
        stopPlaybackRef.current();
        canSendRealtimeInputRef.current = false;
        toolExecutionTailRef.current = Promise.resolve();
        cancelledToolCallIdsRef.current.clear();
        activeToolCallCountRef.current = 0;
        if (interactionSessionRef.current) {
          const handle = interactionSessionRef.current;
          interactionSessionRef.current = null;
          void handle.close().catch(() => {});
        }
        setIsWebrtcCapturing(false);
        if (sessionRef.current) {
          const session = sessionRef.current;
          sessionRef.current = null;
          try {
            session.close();
          } catch {
            // Ignore close errors during failed startup
          }
        }
        setError(err instanceof Error ? err.message : 'Failed to connect');
        setConnectionState('error');
        setConnectingStatus(undefined); // Clear connecting status on error
      }
    },
    [
      connectionState,
      audioCapture,
      audioPlayback,
      handleAudioResponse,
      handleInteractionFunctionCall,
      handleSessionMessage,
      handleSessionError,
      handleSessionClose,
    ]
  );

  /**
   * Disconnect from Gemini Live API.
   * Uses refs for audio stop functions to avoid dependency on objects that change on state updates.
   */
  const disconnect = useCallback(() => {
    const turns = transcriptsRef.current;
    const conversationId = conversationIdRef.current;
    if (conversationId && turns.length > 0 && savedConversationIdRef.current !== conversationId) {
      savedConversationIdRef.current = conversationId;
      const body = JSON.stringify({
        conversation_id: conversationId,
        profile_id: toolProfileIdRef.current,
        client_saved_at: new Date().toISOString(),
        turns: turns
          .map((entry) => ({
            role: entry.role === 'tool' ? 'tool_call' : entry.role,
            text: entry.role === 'tool' ? '' : entry.text,
            timestamp: entry.timestamp.toISOString(),
            ...(entry.role === 'tool'
              ? {
                  tool_call_id: entry.id,
                  tool_name: entry.toolName || entry.text,
                  tool_arguments: entry.toolArgs || {},
                }
              : {}),
          }))
          .flatMap((turn, index) => {
            const entry = turns[index];
            if (entry.role !== 'tool' || entry.toolStatus === 'running') {
              return [turn];
            }
            return [
              turn,
              {
                role: 'tool',
                text: JSON.stringify(
                  entry.toolStatus === 'error'
                    ? { error: entry.toolResult }
                    : (entry.toolResult ?? null)
                ),
                timestamp: (entry.toolCompletedAt ?? new Date()).toISOString(),
                tool_call_id: entry.id,
                tool_name: entry.toolName || entry.text,
              },
            ];
          })
          .sort((a, b) => a.timestamp.localeCompare(b.timestamp)),
      });
      void fetch('/api/v1/chat/voice-sessions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        keepalive: new TextEncoder().encode(body).length <= 60 * 1024,
        body,
      })
        .then((response) => {
          if (!response.ok) {
            throw new Error(`Failed to save voice session: ${response.status}`);
          }
        })
        .catch((saveError) => {
          console.error('Error saving voice transcript:', saveError);
          setError('Could not save the voice transcript.');
        });
    }
    // Stop session timer
    if (sessionTimerRef.current) {
      clearInterval(sessionTimerRef.current);
      sessionTimerRef.current = null;
    }

    // Stop audio capture (using ref for stable reference)
    stopCaptureRef.current();

    // Stop audio playback (using ref for stable reference)
    stopPlaybackRef.current();

    // Close session
    canSendRealtimeInputRef.current = false;
    toolExecutionTailRef.current = Promise.resolve();
    cancelledToolCallIdsRef.current.clear();
    activeToolCallCountRef.current = 0;
    if (interactionSessionRef.current) {
      const handle = interactionSessionRef.current;
      interactionSessionRef.current = null;
      void handle.close().catch(() => {});
    }
    setIsWebrtcCapturing(false);
    setWebrtcAudioLevel(0);
    setWebrtcLastAudioFrameAt(null);
    setIsMutedState(false);
    isMutedRef.current = false;
    if (sessionRef.current) {
      const session = sessionRef.current;
      sessionRef.current = null;
      try {
        session.close();
      } catch {
        // Ignore close errors
      }
    }

    clientRef.current = null;

    // Reset state
    setConnectionState('disconnected');
    setActivityState('idle');
    setSessionStartTime(null);
    setSessionDuration(0);
  }, []); // No dependencies - uses refs for stable behavior
  disconnectRef.current = disconnect;

  // Cleanup on unmount
  useEffect(() => {
    return () => {
      disconnect();
    };
  }, [disconnect]);

  // Toggle mic ducking based on activity state to suppress echo while AI is speaking
  // Uses 200ms delay after AI stops to let room echo die down
  useEffect(() => {
    if (activityState === 'speaking') {
      // AI is speaking - duck mic immediately
      if (duckingTimeoutRef.current) {
        clearTimeout(duckingTimeoutRef.current);
        duckingTimeoutRef.current = null;
      }
      setDuckingRef.current(true);
    } else if (activityState === 'listening' || activityState === 'processing') {
      // AI stopped speaking (including after a spoken filler while working) -
      // wait 200ms for room echo to die down before restoring mic so the user
      // can speak or interrupt.
      duckingTimeoutRef.current = setTimeout(() => {
        setDuckingRef.current(false);
        duckingTimeoutRef.current = null;
      }, 200);
    }

    // Cleanup timeout on unmount or state change
    return () => {
      if (duckingTimeoutRef.current) {
        clearTimeout(duckingTimeoutRef.current);
        duckingTimeoutRef.current = null;
      }
    };
  }, [activityState]);

  // Build session state object
  const sessionState: VoiceSessionState = {
    connection: connectionState,
    activity: activityState,
    error,
    sessionStartTime,
    sessionDuration,
    connectingStatus,
    isCapturingAudio: isWebrtcCapturing || audioCapture.isCapturing,
    audioLevel: isWebrtcCapturing ? webrtcAudioLevel : audioCapture.audioLevel,
    lastAudioFrameAt: isWebrtcCapturing ? webrtcLastAudioFrameAt : audioCapture.lastAudioFrameAt,
  };

  return {
    sessionState,
    transcripts,
    isMuted,
    setMuted,
    connect,
    disconnect,
    sendAudio,
  };
}
