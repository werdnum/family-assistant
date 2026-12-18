/**
 * Voice mode TypeScript types for Gemini Live API integration.
 */

import type { Tool } from '@google/genai';

/**
 * Connection states for the voice session.
 */
export type VoiceConnectionState = 'disconnected' | 'connecting' | 'connected' | 'error';

/**
 * Activity states for the voice session.
 */
export type VoiceActivityState = 'idle' | 'listening' | 'processing' | 'speaking';

/**
 * Combined state for the voice session.
 */
export interface VoiceSessionState {
  connection: VoiceConnectionState;
  activity: VoiceActivityState;
  error: string | null;
  sessionStartTime: number | null;
  /** Session duration in seconds */
  sessionDuration: number;
  /** Detailed status message during connection (e.g., "Fetching token...", "Connecting to Gemini...") */
  connectingStatus?: string;
  /** Whether the browser microphone capture pipeline is active */
  isCapturingAudio: boolean;
  /** Latest microphone level from 0 to 1 */
  audioLevel: number;
  /** Timestamp of the latest microphone frame received from the worklet */
  lastAudioFrameAt: number | null;
}

/**
 * Transcript entry for voice conversation.
 */
export interface TranscriptEntry {
  id: string;
  role: 'user' | 'assistant' | 'tool';
  text: string;
  timestamp: Date;
  /** Whether this is a final or interim transcript */
  isFinal: boolean;
  /** Tool-specific fields (only present when role === 'tool') */
  toolName?: string;
  toolArgs?: Record<string, unknown>;
  toolStatus?: 'running' | 'complete' | 'error';
  toolResult?: unknown;
  toolCompletedAt?: Date;
}

/**
 * Tool call received from Gemini.
 */
export interface GeminiToolCall {
  id: string;
  name: string;
  args: Record<string, unknown>;
}

/**
 * Tool response to send back to Gemini.
 */
export interface GeminiToolResponse {
  id: string;
  name: string;
  response: {
    result?: unknown;
    error?: string;
  };
}

export interface TaintMetadata {
  version: string;
  max_tier: string;
  history_high_taint_present: boolean;
  fresh_high_taint_seen_at_sequence: number | null;
  sources: Array<{
    source_type: string;
    source_id: string | null;
    tier: string;
    labels: string[];
    reason: string;
  }>;
}

/**
 * Gemini Live voice configuration from backend.
 */
export interface GeminiLiveVoiceConfig {
  name: string;
  language_code: string | null;
}

/**
 * Gemini Live session configuration from backend.
 */
export interface GeminiLiveSessionConfig {
  max_duration_minutes: number;
}

/**
 * Gemini Live transcription configuration from backend.
 */
export interface GeminiLiveTranscriptionConfig {
  input_enabled: boolean;
  output_enabled: boolean;
  language_codes: string[];
  custom_vocabulary?: string[];
}

/**
 * Gemini Live VAD configuration from backend.
 */
export interface GeminiLiveVADConfig {
  automatic: boolean;
  start_of_speech_sensitivity: string;
  end_of_speech_sensitivity: string;
  prefix_padding_ms: number | null;
  silence_duration_ms: number | null;
}

/**
 * Gemini Live affective dialog configuration from backend.
 */
export interface GeminiLiveAffectiveDialogConfig {
  enabled: boolean;
}

/**
 * Gemini Live proactivity configuration from backend.
 */
export interface GeminiLiveProactivityConfig {
  enabled: boolean;
  proactive_audio: boolean;
}

export type GeminiLiveThinkingLevel = 'LOW' | 'MEDIUM' | 'HIGH';

/**
 * Gemini Live thinking configuration from backend.
 */
export interface GeminiLiveThinkingConfig {
  include_thoughts: boolean;
  thinking_level?: GeminiLiveThinkingLevel | null;
}

export type GeminiLiveApiMode = 'auto' | 'bidi' | 'interactions';
export type GeminiLiveTransportMode = 'webrtc' | 'websocket';
export type LiveInteractionsModel = 'gemini-live-1' | 'gemini-live-duplex-1';

/**
 * Full Gemini Live configuration from backend.
 */
export interface GeminiLiveConfig {
  model: string;
  api_mode?: GeminiLiveApiMode;
  transport?: GeminiLiveTransportMode;
  voice: GeminiLiveVoiceConfig;
  session: GeminiLiveSessionConfig;
  transcription: GeminiLiveTranscriptionConfig;
  vad: GeminiLiveVADConfig;
  car_audio_vad: GeminiLiveVADConfig;
  affective_dialog: GeminiLiveAffectiveDialogConfig;
  proactivity: GeminiLiveProactivityConfig;
  thinking: GeminiLiveThinkingConfig;
}

/**
 * Response from POST /api/gemini/live-interaction.
 */
export interface LiveInteractionResponse {
  interaction_id: string;
  auth_token: string;
  expires_at: string;
  model: string;
  api_version: 'v1beta';
  transport: GeminiLiveTransportMode;
  is_duplex: boolean;
  config: GeminiLiveConfig;
  voice_reminder_key?: string;
  voice_reminder_after_seconds?: number;
  voice_session_id: string;
  profile_id: string;
}

/**
 * Response from GET /api/gemini/status.
 */
export interface GeminiLiveStatusResponse {
  available: boolean;
  model: string;
  api_mode?: 'bidi' | 'interactions';
  transport?: GeminiLiveTransportMode;
  features: Record<string, boolean>;
  limits: Record<string, number>;
  config: GeminiLiveConfig;
}

/**
 * Options passed when initiating a voice session from the UI.
 */
export interface VoiceConnectOptions {
  profileId?: string;
  apiMode?: 'bidi' | 'interactions';
  model?: LiveInteractionsModel;
  transport?: GeminiLiveTransportMode;
}

/**
 * Ephemeral token response from backend.
 * Uses SDK's Tool type directly to ensure type compatibility.
 */
export interface EphemeralTokenResponse {
  profile_id: string;
  token: string;
  expires_at: string;
  tools: Tool[];
  system_instruction: string;
  model: string;
  config: GeminiLiveConfig;
  /**
   * Gemini Live API version the ephemeral token was minted against. Absent
   * against an older backend, which always minted v1alpha tokens.
   */
  api_version?: 'v1alpha' | 'v1beta';
  /**
   * Key to attach to a tool result when the assistant has been silent too long.
   * Served by the backend so it always matches the key the system instruction
   * names.
   */
  voice_reminder_key?: string;
  /** How long the assistant may stay silent, in seconds, before that reminder. */
  voice_reminder_after_seconds?: number;
}

/**
 * Audio capture hook return type.
 */
export interface AudioCaptureState {
  isCapturing: boolean;
  error: string | null;
  /** Latest microphone level from 0 to 1 */
  audioLevel: number;
  /** Timestamp of the latest microphone frame received from the worklet */
  lastAudioFrameAt: number | null;
  startCapture: () => Promise<void>;
  stopCapture: () => void;
  /** Set ducking level (true = 10% volume to suppress echo while AI speaks) */
  setDucking: (isDucked: boolean) => void;
}

/**
 * Audio playback hook return type.
 */
export interface AudioPlaybackState {
  isPlaying: boolean;
  /** Create/resume the playback context from a user gesture before remote audio arrives */
  preparePlayback: () => Promise<void>;
  queueAudio: (audioData: ArrayBuffer) => void;
  clearQueue: () => void;
  stopPlayback: () => void;
}

/**
 * Gemini Live connection hook return type.
 */
export interface GeminiLiveState {
  sessionState: VoiceSessionState;
  transcripts: TranscriptEntry[];
  isMuted: boolean;
  setMuted: (muted: boolean) => void;
  connect: (profileIdOrOptions?: string | VoiceConnectOptions) => Promise<void>;
  disconnect: () => void;
  sendAudio: (audioData: ArrayBuffer) => void;
}

/**
 * Audio configuration constants.
 */
export const AUDIO_CONFIG = {
  /** Input sample rate for microphone (Gemini requires 16kHz) */
  INPUT_SAMPLE_RATE: 16000,
  /** Output sample rate from Gemini (24kHz) */
  OUTPUT_SAMPLE_RATE: 24000,
  /** Bits per sample for PCM audio */
  BITS_PER_SAMPLE: 16,
  /** Number of audio channels (mono) */
  CHANNELS: 1,
  /** Chunk size in samples for audio processing */
  CHUNK_SIZE: 4096,
} as const;

/**
 * Session configuration constants.
 */
export const SESSION_CONFIG = {
  /** Maximum session duration in minutes */
  MAX_DURATION_MINUTES: 15,
  /** Token validity in minutes */
  TOKEN_VALIDITY_MINUTES: 30,
  /** Reconnect attempt delay in ms */
  RECONNECT_DELAY_MS: 1000,
  /** Maximum reconnect attempts */
  MAX_RECONNECT_ATTEMPTS: 3,
} as const;
