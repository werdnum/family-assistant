/**
 * Voice mode page component.
 *
 * Provides a dedicated interface for voice conversations with the assistant
 * using the Gemini Live API.
 */

import { useEffect, useState } from 'react';
import {
  SESSION_CONFIG,
  type GeminiLiveStatusResponse,
  type GeminiLiveTransportMode,
  type LiveInteractionsModel,
  type VoiceConnectOptions,
} from './types';
import { StatusIndicator } from './StatusIndicator';
import { TranscriptPanel } from './TranscriptPanel';
import { useGeminiLive } from './useGeminiLive';
import { VoiceControls } from './VoiceControls';

/**
 * Format session duration for display.
 */
function formatDuration(seconds: number): string {
  const minutes = Math.floor(seconds / 60);
  const secs = seconds % 60;
  return `${minutes}:${secs.toString().padStart(2, '0')}`;
}

/**
 * Calculate remaining session time.
 */
function getRemainingTime(duration: number): number {
  return Math.max(0, SESSION_CONFIG.MAX_DURATION_MINUTES * 60 - duration);
}

export async function resolveVoiceProfileId(): Promise<string | undefined> {
  try {
    const response = await fetch('/api/v1/profiles');
    if (!response.ok) {
      return undefined;
    }
    const data: { profiles: Array<{ id: string }>; default_profile_id: string } =
      await response.json();
    const storedProfileId = localStorage.getItem('selectedProfileId');
    if (storedProfileId && data.profiles.some((profile) => profile.id === storedProfileId)) {
      return storedProfileId;
    }
    return data.default_profile_id || undefined;
  } catch {
    return undefined;
  }
}

/**
 * Session timer display component.
 */
function SessionTimer({ duration, isActive }: { duration: number; isActive: boolean }) {
  if (!isActive) {
    return null;
  }

  const remaining = getRemainingTime(duration);
  const isLowTime = remaining < 60; // Less than 1 minute

  return (
    <div
      className={`w-full sm:w-auto text-center text-sm font-mono ${
        isLowTime ? 'text-red-500 animate-pulse' : 'text-gray-500 dark:text-gray-400'
      }`}
    >
      Session: {formatDuration(duration)} / {SESSION_CONFIG.MAX_DURATION_MINUTES}:00
      {isLowTime && <span className="ml-2 text-xs">(ending soon)</span>}
    </div>
  );
}

/**
 * Error display component.
 */
function ErrorDisplay({ error, onDismiss }: { error: string; onDismiss: () => void }) {
  return (
    <div className="bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 rounded-lg p-4 mb-4">
      <div className="flex items-start gap-3">
        <svg
          className="w-5 h-5 text-red-500 mt-0.5"
          fill="none"
          viewBox="0 0 24 24"
          stroke="currentColor"
        >
          <path
            strokeLinecap="round"
            strokeLinejoin="round"
            strokeWidth={2}
            d="M12 8v4m0 4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z"
          />
        </svg>
        <div className="flex-1">
          <h4 className="text-sm font-medium text-red-800 dark:text-red-200">Connection Error</h4>
          <p className="text-sm text-red-600 dark:text-red-300 mt-1">{error}</p>
        </div>
        <button
          type="button"
          onClick={onDismiss}
          className="text-red-500 hover:text-red-700"
          aria-label="Dismiss error"
        >
          <svg className="w-5 h-5" fill="none" viewBox="0 0 24 24" stroke="currentColor">
            <path
              strokeLinecap="round"
              strokeLinejoin="round"
              strokeWidth={2}
              d="M6 18L18 6M6 6l12 12"
            />
          </svg>
        </button>
      </div>
    </div>
  );
}

/**
 * Main voice page component.
 */
type VoiceModeChoice = 'bidi' | 'live-1' | 'duplex-1';

export function VoicePage() {
  const { sessionState, transcripts, isMuted, setMuted, connect, disconnect } = useGeminiLive();
  const [modeChoice, setModeChoice] = useState<VoiceModeChoice>('bidi');
  const [transportChoice, setTransportChoice] = useState<GeminiLiveTransportMode>('webrtc');

  // The page needs no data to render, so it is ready once mounted.
  useEffect(() => {
    document.documentElement.setAttribute('data-app-ready', 'true');
    return () => {
      document.documentElement.removeAttribute('data-app-ready');
    };
  }, []);

  // Load server defaults for Live API mode, model, and transport.
  useEffect(() => {
    let cancelled = false;
    void fetch('/api/gemini/status')
      .then((res) => (res.ok ? (res.json() as Promise<GeminiLiveStatusResponse>) : null))
      .then((status) => {
        if (cancelled || !status) {
          return;
        }
        if (status.api_mode === 'interactions' || status.model === 'gemini-live-duplex-1') {
          setModeChoice(status.model === 'gemini-live-duplex-1' ? 'duplex-1' : 'live-1');
        } else {
          setModeChoice('bidi');
        }
        if (status.transport === 'webrtc' || status.transport === 'websocket') {
          setTransportChoice(status.transport);
        }
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, []);

  const handleStartCall = () => {
    void resolveVoiceProfileId().then((profileId) => {
      if (modeChoice === 'bidi') {
        void connect(profileId);
        return;
      }
      const model: LiveInteractionsModel =
        modeChoice === 'duplex-1' ? 'gemini-live-duplex-1' : 'gemini-live-1';
      const opts: VoiceConnectOptions = {
        profileId,
        apiMode: 'interactions',
        model,
        transport: transportChoice,
      };
      void connect(opts);
    });
  };

  const handleEndCall = () => {
    disconnect();
  };

  const handleDismissError = () => {
    // Trigger reconnect attempt which will clear the error
    disconnect();
  };

  const isSessionActive = sessionState.connection === 'connected';
  const isLocked =
    sessionState.connection === 'connecting' || sessionState.connection === 'connected';

  return (
    <div
      data-testid="voice-page"
      className="min-h-[calc(100dvh-3.5rem)] bg-gradient-to-b from-gray-50 to-gray-100 md:min-h-dvh dark:from-gray-900 dark:to-gray-800"
    >
      <div className="max-w-4xl mx-auto p-4">
        <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 pb-2">
          <h1 className="text-2xl font-semibold text-gray-800 dark:text-white">Voice Mode</h1>
          <div className="flex flex-wrap items-center gap-3">
            <label className="flex items-center gap-1.5 text-sm text-gray-600 dark:text-gray-300">
              <span>Mode</span>
              <select
                aria-label="Voice mode"
                value={modeChoice}
                disabled={isLocked}
                onChange={(e) => setModeChoice(e.target.value as VoiceModeChoice)}
                className="rounded-md border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-800 px-2 py-1 text-sm text-gray-800 dark:text-gray-100 disabled:opacity-50"
              >
                <option value="bidi">Gemini Live 1 (Classic WS)</option>
                <option value="live-1">Gemini Live 1 (Live Interactions)</option>
                <option value="duplex-1">Gemini Live Duplex 1 (Full-Duplex)</option>
              </select>
            </label>
            {modeChoice !== 'bidi' && (
              <label className="flex items-center gap-1.5 text-sm text-gray-600 dark:text-gray-300">
                <span>Transport</span>
                <select
                  aria-label="Voice transport"
                  value={transportChoice}
                  disabled={isLocked}
                  onChange={(e) => setTransportChoice(e.target.value as GeminiLiveTransportMode)}
                  className="rounded-md border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-800 px-2 py-1 text-sm text-gray-800 dark:text-gray-100 disabled:opacity-50"
                >
                  <option value="webrtc">WebRTC</option>
                  <option value="websocket">WebSocket</option>
                </select>
              </label>
            )}
            <SessionTimer duration={sessionState.sessionDuration} isActive={isSessionActive} />
          </div>
        </div>

        {/* Error display */}
        {sessionState.error && (
          <ErrorDisplay error={sessionState.error} onDismiss={handleDismissError} />
        )}

        {/* Status indicator */}
        <div className="flex justify-center py-12">
          <StatusIndicator
            connectionState={sessionState.connection}
            activityState={sessionState.activity}
            connectingStatus={sessionState.connectingStatus}
            isCapturingAudio={sessionState.isCapturingAudio}
            audioLevel={sessionState.audioLevel}
            lastAudioFrameAt={sessionState.lastAudioFrameAt}
          />
        </div>

        {/* Transcript panel */}
        <div className="bg-white dark:bg-gray-900 rounded-lg shadow-md border border-gray-200 dark:border-gray-700 mb-8">
          <TranscriptPanel transcripts={transcripts} />
        </div>

        {/* Controls */}
        <div className="flex justify-center pb-8">
          <VoiceControls
            connectionState={sessionState.connection}
            onStartCall={handleStartCall}
            onEndCall={handleEndCall}
            isMuted={isMuted}
            onToggleMute={() => setMuted(!isMuted)}
          />
        </div>

        {/* Info section */}
        <div className="text-center text-sm text-gray-500 dark:text-gray-400 space-y-1">
          <p>Voice sessions are limited to {SESSION_CONFIG.MAX_DURATION_MINUTES} minutes.</p>
          <p>Your transcript is saved to Chat when the call ends.</p>
          <p className="flex items-center justify-center gap-1.5">
            <svg className="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke="currentColor">
              <path
                strokeLinecap="round"
                strokeLinejoin="round"
                strokeWidth={2}
                d="M12 3a9 9 0 00-9 9v4a2 2 0 002 2h1a2 2 0 002-2v-3a2 2 0 00-2-2H5a7 7 0 0114 0h-1a2 2 0 00-2 2v3a2 2 0 002 2h1a2 2 0 002-2v-4a9 9 0 00-9-9z"
              />
            </svg>
            For best results, use headphones
          </p>
        </div>
      </div>
    </div>
  );
}

export default VoicePage;
