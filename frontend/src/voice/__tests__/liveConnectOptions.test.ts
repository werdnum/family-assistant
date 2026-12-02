import { EndSensitivity, StartSensitivity, ThinkingLevel } from '@google/genai';
import { describe, expect, it } from 'vitest';
import { configuredLiveOptions, inputAudioTranscriptionConfig } from '../liveConnectOptions';
import type { GeminiLiveConfig } from '../types';

const defaultVad = {
  automatic: true,
  start_of_speech_sensitivity: 'DEFAULT',
  end_of_speech_sensitivity: 'DEFAULT',
  prefix_padding_ms: null,
  silence_duration_ms: null,
};

function liveConfig(overrides: Partial<GeminiLiveConfig> = {}): GeminiLiveConfig {
  return {
    model: 'gemini-4-live',
    voice: { name: 'Puck', language_code: null },
    session: { max_duration_minutes: 15 },
    transcription: { input_enabled: true, output_enabled: true, language_codes: [] },
    vad: defaultVad,
    car_audio_vad: defaultVad,
    affective_dialog: { enabled: false },
    proactivity: { enabled: false, proactive_audio: false },
    thinking: { include_thoughts: false },
    ...overrides,
  };
}

describe('configuredLiveOptions', () => {
  it('sends nothing for settings left at their defaults', () => {
    expect(configuredLiveOptions(liveConfig())).toEqual({});
  });

  it('sends affective dialog, proactivity, thinking level and thought summaries when configured', () => {
    const options = configuredLiveOptions(
      liveConfig({
        affective_dialog: { enabled: true },
        proactivity: { enabled: true, proactive_audio: true },
        thinking: { include_thoughts: true, thinking_level: 'LOW' },
      })
    );

    expect(options).toEqual({
      enableAffectiveDialog: true,
      proactivity: { proactiveAudio: true },
      thinkingConfig: { includeThoughts: true, thinkingLevel: ThinkingLevel.LOW },
    });
  });

  it('sends thinking level without includeThoughts when only thinking_level is set', () => {
    const options = configuredLiveOptions(
      liveConfig({
        thinking: { include_thoughts: false, thinking_level: 'MEDIUM' },
      })
    );

    expect(options).toEqual({
      thinkingConfig: { thinkingLevel: ThinkingLevel.MEDIUM },
    });
  });

  it('sends configured activity detection in the SDK enum spelling', () => {
    const options = configuredLiveOptions(
      liveConfig({
        vad: {
          automatic: true,
          start_of_speech_sensitivity: 'HIGH',
          end_of_speech_sensitivity: 'END_SENSITIVITY_LOW',
          prefix_padding_ms: 300,
          silence_duration_ms: 800,
        },
      })
    );

    expect(options.realtimeInputConfig).toEqual({
      automaticActivityDetection: {
        startOfSpeechSensitivity: StartSensitivity.START_SENSITIVITY_HIGH,
        endOfSpeechSensitivity: EndSensitivity.END_SENSITIVITY_LOW,
        prefixPaddingMs: 300,
        silenceDurationMs: 800,
      },
    });
  });
});

describe('inputAudioTranscriptionConfig', () => {
  it('omits unset language codes and custom vocabulary', () => {
    expect(
      inputAudioTranscriptionConfig({
        input_enabled: true,
        output_enabled: true,
        language_codes: [],
        custom_vocabulary: [],
      })
    ).toEqual({});
  });

  it('forwards configured language codes and custom vocabulary', () => {
    expect(
      inputAudioTranscriptionConfig({
        input_enabled: true,
        output_enabled: true,
        language_codes: ['en-AU'],
        custom_vocabulary: ['Teija', 'Parramatta'],
      })
    ).toEqual({
      languageCodes: ['en-AU'],
      customVocabulary: ['Teija', 'Parramatta'],
    });
  });
});
