import type { Message, MessageContent } from './types';

export interface ResponseImage {
  /** Attachment id when known; falls back to the URL so keys stay stable. */
  key: string;
  url: string;
  name: string;
  mimeType: string;
}

export interface ResponseFile {
  /** Attachment id when known; falls back to the URL so keys stay stable. */
  key: string;
  url: string;
  name: string;
  mimeType: string;
  size?: number;
}

function readString(source: Record<string, unknown>, key: string): string | undefined {
  const value = source[key];
  return typeof value === 'string' && value ? value : undefined;
}

/**
 * Stable identity for an attachment blob across stream events, tool results,
 * and persisted assistant rows.
 */
export function responseAttachmentKey(raw: unknown): string | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const attachment = raw as Record<string, unknown>;
  const attachmentId = readString(attachment, 'attachment_id') ?? readString(attachment, 'id');
  if (attachmentId) {
    return attachmentId;
  }
  return readString(attachment, 'content_url') ?? readString(attachment, 'url') ?? null;
}

/**
 * Normalize one attachment blob from a tool-call part.
 *
 * The same attachment reaches the UI through several producers (per-file
 * `attachment` stream events, enriched `attach_to_response` tool results, and
 * synthesized history parts), and they disagree on which keys are populated:
 * `content_url` vs `url`, `mime_type` vs `content_type`, and sometimes only an
 * `attachment_id`. Resolve all of those to one shape here.
 */
function normalizeImageAttachment(raw: unknown): ResponseImage | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const attachment = raw as Record<string, unknown>;

  const mimeType =
    readString(attachment, 'mime_type') ?? readString(attachment, 'content_type') ?? '';
  if (!mimeType.startsWith('image/')) {
    return null;
  }

  const attachmentId = readString(attachment, 'attachment_id') ?? readString(attachment, 'id');
  const url =
    readString(attachment, 'content_url') ??
    readString(attachment, 'url') ??
    (attachmentId ? `/api/attachments/${encodeURIComponent(attachmentId)}` : undefined);
  if (!url) {
    return null;
  }

  const name =
    readString(attachment, 'description') ??
    readString(attachment, 'filename') ??
    readString(attachment, 'name') ??
    'Attachment';

  return { key: attachmentId ?? url, url, name, mimeType };
}

function normalizeFileAttachment(raw: unknown): ResponseFile | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const attachment = raw as Record<string, unknown>;

  const mimeType =
    readString(attachment, 'mime_type') ??
    readString(attachment, 'content_type') ??
    'application/octet-stream';
  if (mimeType.startsWith('image/')) {
    return null;
  }

  const attachmentId = readString(attachment, 'attachment_id') ?? readString(attachment, 'id');
  const url =
    readString(attachment, 'content_url') ??
    readString(attachment, 'url') ??
    (attachmentId ? `/api/attachments/${encodeURIComponent(attachmentId)}` : undefined);
  if (!url) {
    return null;
  }

  const name =
    readString(attachment, 'description') ??
    readString(attachment, 'filename') ??
    readString(attachment, 'name') ??
    'Attachment';
  const rawSize = attachment.size;
  const size = typeof rawSize === 'number' && rawSize > 0 ? rawSize : undefined;

  return { key: attachmentId ?? url, url, name, mimeType, size };
}

/**
 * Collect the image attachments carried by an assistant message so they can be
 * shown inline in the response instead of only inside the collapsed tool group.
 */
export function collectResponseImages(
  content: unknown,
  suppressedKeys?: ReadonlySet<string>
): ResponseImage[] {
  if (!Array.isArray(content)) {
    return [];
  }

  const images: ResponseImage[] = [];
  const seen = new Set<string>();

  for (const part of content as MessageContent[]) {
    if (!part || part.type !== 'tool-call') {
      continue;
    }
    const attachments = part.attachments ?? part.artifact?.attachments;
    if (!Array.isArray(attachments)) {
      continue;
    }
    for (const raw of attachments) {
      const image = normalizeImageAttachment(raw);
      if (image && !suppressedKeys?.has(image.key) && !seen.has(image.key)) {
        seen.add(image.key);
        images.push(image);
      }
    }
  }

  return images;
}

/**
 * Collect the non-image file attachments carried by an assistant message so
 * they can be downloaded directly from the reply instead of staying hidden
 * inside a collapsed tool group.
 */
export function collectResponseFiles(
  content: unknown,
  suppressedKeys?: ReadonlySet<string>
): ResponseFile[] {
  if (!Array.isArray(content)) {
    return [];
  }

  const files: ResponseFile[] = [];
  const seen = new Set<string>();

  for (const part of content as MessageContent[]) {
    if (!part || part.type !== 'tool-call') {
      continue;
    }
    const attachments = part.attachments ?? part.artifact?.attachments;
    if (!Array.isArray(attachments)) {
      continue;
    }
    for (const raw of attachments) {
      const file = normalizeFileAttachment(raw);
      if (file && !suppressedKeys?.has(file.key) && !seen.has(file.key)) {
        seen.add(file.key);
        files.push(file);
      }
    }
  }

  return files;
}

/**
 * When a turn's closing assistant row carries the delivered attachments itself,
 * suppress hoisting those same attachments from earlier tool-call bubbles of
 * the same turn so each file or image renders once — on the closing reply.
 */
export function suppressDuplicateTurnAttachments(messages: Message[]): Message[] {
  const laterOwnKeysByTurn = new Map<string, Set<string>>();
  const result = [...messages];
  for (let i = result.length - 1; i >= 0; i--) {
    const msg = result[i];
    if (msg.role !== 'assistant' || !msg.turnId) {
      continue;
    }
    const laterKeys = laterOwnKeysByTurn.get(msg.turnId);
    if (laterKeys && laterKeys.size > 0) {
      result[i] = {
        ...msg,
        suppressedResponseAttachmentKeys: [...laterKeys],
      };
    }
    if (msg.ownAttachmentKeys && msg.ownAttachmentKeys.length > 0) {
      let set = laterOwnKeysByTurn.get(msg.turnId);
      if (!set) {
        set = new Set<string>();
        laterOwnKeysByTurn.set(msg.turnId, set);
      }
      for (const key of msg.ownAttachmentKeys) {
        set.add(key);
      }
    }
  }
  return result;
}
