/**
 * Rolling captions / overlapping transcript accumulator for Gemini Live Interactions.
 *
 * In full-duplex dialogue (`gemini-live-duplex-1`), user backchannels and model speech
 * can overlap in real time, each arriving on its own `transcript_id` stream. Keying
 * active streams by `transcript_id` (and continuing an open speaker entry within a
 * short silence window) keeps overlapping speech legible instead of fragmenting it
 * into one-word chat bubbles.
 */

import { generateTranscriptId } from './audioUtils';
import type { TranscriptEntry } from './types';

export interface LiveTranscriptEvent {
  event_type: 'output.transcript.start' | 'output.transcript.delta' | 'output.transcript.stop';
  transcript_id?: string;
  source?: 'user' | 'model' | string;
  transcription_type?: 'interim' | 'final' | string;
  text?: string;
}

interface ActiveStream {
  role: 'user' | 'assistant';
  entryId: string | null;
}

const DEFAULT_MERGE_GAP_MS = 1500;

export class RollingTranscriptAccumulator {
  private readonly openStreams = new Map<string, ActiveStream>();
  private readonly lastByRole = new Map<
    'user' | 'assistant',
    { entryId: string; timestamp: number }
  >();
  private readonly mergeGapMs: number;
  private entries: TranscriptEntry[] = [];

  constructor(mergeGapMs: number = DEFAULT_MERGE_GAP_MS) {
    this.mergeGapMs = mergeGapMs;
  }

  getEntries(): TranscriptEntry[] {
    return this.entries;
  }

  reset(): void {
    this.openStreams.clear();
    this.lastByRole.clear();
    this.entries = [];
  }

  /**
   * Break speaker continuity when a tool call is inserted into the timeline so
   * subsequent speech starts a fresh bubble after the tool card.
   */
  breakSpeakerContinuity(): void {
    this.lastByRole.clear();
    for (const stream of this.openStreams.values()) {
      stream.entryId = null;
    }
  }

  /**
   * Append non-transcript entries (e.g. tool call cards) into the shared list.
   */
  appendEntries(newEntries: TranscriptEntry[]): TranscriptEntry[] {
    this.entries = [...this.entries, ...newEntries];
    return this.entries;
  }

  /**
   * Update an existing entry by ID (e.g. when a tool call completes).
   */
  updateEntry(id: string, updater: (entry: TranscriptEntry) => TranscriptEntry): TranscriptEntry[] {
    this.entries = this.entries.map((entry) => (entry.id === id ? updater(entry) : entry));
    return this.entries;
  }

  /**
   * Apply a Live Interactions `output.transcript.*` event and return the updated
   * immutable entries array (or null if the event produced no visible change).
   */
  handleEvent(event: LiveTranscriptEvent, now: number = Date.now()): TranscriptEntry[] | null {
    const transcriptId = event.transcript_id ?? '__default__';

    if (event.event_type === 'output.transcript.start') {
      const role: 'user' | 'assistant' = event.source === 'user' ? 'user' : 'assistant';
      this.openStreams.set(transcriptId, { role, entryId: null });
      return null;
    }

    if (event.event_type === 'output.transcript.stop') {
      const stream = this.openStreams.get(transcriptId);
      this.openStreams.delete(transcriptId);
      if (stream?.entryId) {
        let changed = false;
        this.entries = this.entries.map((entry) => {
          if (entry.id === stream.entryId && !entry.isFinal) {
            changed = true;
            return { ...entry, isFinal: true };
          }
          return entry;
        });
        return changed ? this.entries : null;
      }
      return null;
    }

    // output.transcript.delta
    if (event.transcription_type === 'interim' || !event.text) {
      return null;
    }

    let stream = this.openStreams.get(transcriptId);
    if (!stream) {
      const role: 'user' | 'assistant' = event.source === 'user' ? 'user' : 'assistant';
      stream = { role, entryId: null };
      this.openStreams.set(transcriptId, stream);
    }

    // Prefer appending to the entry already bound to this transcript_id (even if the
    // other speaker interjected concurrently), then fall back to a very recent entry
    // from the same speaker.
    let targetEntryId = stream.entryId;
    if (!targetEntryId) {
      const last = this.lastByRole.get(stream.role);
      if (last && now - last.timestamp < this.mergeGapMs) {
        targetEntryId = last.entryId;
        stream.entryId = targetEntryId;
      }
    }

    if (targetEntryId) {
      const index = this.entries.findIndex((e) => e.id === targetEntryId);
      if (index >= 0) {
        const updated = [...this.entries];
        updated[index] = {
          ...updated[index],
          text: updated[index].text + event.text,
          isFinal: true,
        };
        this.entries = updated;
        this.lastByRole.set(stream.role, { entryId: targetEntryId, timestamp: now });
        return this.entries;
      }
    }

    const newId = generateTranscriptId();
    const newEntry: TranscriptEntry = {
      id: newId,
      role: stream.role,
      text: event.text.trimStart(),
      timestamp: new Date(now),
      isFinal: true,
    };
    stream.entryId = newId;
    this.entries = [...this.entries, newEntry];
    this.lastByRole.set(stream.role, { entryId: newId, timestamp: now });
    return this.entries;
  }
}
