export type AttachmentPreviewKind =
  | 'image'
  | 'video'
  | 'audio'
  | 'pdf'
  | 'markdown'
  | 'csv'
  | 'json'
  | 'text'
  | 'file';

const MARKDOWN_EXTENSIONS = new Set(['md', 'markdown', 'mdx']);
const CSV_EXTENSIONS = new Set(['csv', 'tsv']);
const JSON_EXTENSIONS = new Set(['json', 'jsonl', 'ndjson']);
const TEXT_EXTENSIONS = new Set([
  'txt',
  'log',
  'py',
  'ts',
  'tsx',
  'js',
  'jsx',
  'mjs',
  'cjs',
  'swift',
  'rs',
  'go',
  'java',
  'kt',
  'c',
  'cc',
  'cpp',
  'h',
  'hpp',
  'sh',
  'bash',
  'zsh',
  'fish',
  'yaml',
  'yml',
  'toml',
  'ini',
  'cfg',
  'conf',
  'xml',
  'html',
  'htm',
  'css',
  'scss',
  'sql',
  'diff',
  'patch',
  'dockerfile',
  'makefile',
  'env',
  'ics',
]);

const TEXT_MIME_TYPES = new Set([
  'application/xml',
  'application/xhtml+xml',
  'application/javascript',
  'application/x-javascript',
  'application/typescript',
  'application/x-yaml',
  'application/yaml',
  'application/toml',
  'application/sql',
  'application/x-sh',
  'application/x-python-code',
]);

function normalizeMimeType(mimeType: string | undefined): string {
  if (!mimeType) {
    return '';
  }
  return mimeType.split(';', 1)[0]?.trim().toLowerCase() ?? '';
}

function fileExtension(name: string | undefined): string {
  if (!name) {
    return '';
  }
  const clean = name.split(/[?#]/, 1)[0] ?? '';
  const dot = clean.lastIndexOf('.');
  if (dot <= 0 || dot === clean.length - 1) {
    return '';
  }
  return clean.slice(dot + 1).toLowerCase();
}

export function classifyAttachmentPreview(
  mimeType: string | undefined,
  name: string | undefined
): AttachmentPreviewKind {
  const mime = normalizeMimeType(mimeType);
  const ext = fileExtension(name);

  if (mime.startsWith('image/')) {
    return 'image';
  }
  if (mime.startsWith('video/')) {
    return 'video';
  }
  if (mime.startsWith('audio/')) {
    return 'audio';
  }
  if (mime === 'application/pdf') {
    return 'pdf';
  }
  if (mime === 'text/markdown' || mime === 'text/x-markdown') {
    return 'markdown';
  }
  if (mime === 'text/csv' || mime === 'text/tab-separated-values') {
    return 'csv';
  }
  if (mime === 'application/json' || mime.endsWith('+json')) {
    return 'json';
  }
  if (mime.startsWith('text/') || mime.endsWith('+xml') || TEXT_MIME_TYPES.has(mime)) {
    // Refine generic text/plain by extension when a richer preview applies.
    if (MARKDOWN_EXTENSIONS.has(ext)) {
      return 'markdown';
    }
    if (CSV_EXTENSIONS.has(ext)) {
      return 'csv';
    }
    if (JSON_EXTENSIONS.has(ext)) {
      return 'json';
    }
    return 'text';
  }

  // Fallback to filename extension when the MIME type is missing or generic.
  if (ext === 'pdf') {
    return 'pdf';
  }
  if (MARKDOWN_EXTENSIONS.has(ext)) {
    return 'markdown';
  }
  if (CSV_EXTENSIONS.has(ext)) {
    return 'csv';
  }
  if (JSON_EXTENSIONS.has(ext)) {
    return 'json';
  }
  if (TEXT_EXTENSIONS.has(ext)) {
    return 'text';
  }
  if (ext === 'mp4' || ext === 'webm' || ext === 'mov' || ext === 'm4v') {
    return 'video';
  }
  if (ext === 'mp3' || ext === 'wav' || ext === 'm4a' || ext === 'ogg' || ext === 'aac') {
    return 'audio';
  }
  return 'file';
}

export function isModalPreviewable(kind: AttachmentPreviewKind): boolean {
  return (
    kind === 'pdf' || kind === 'markdown' || kind === 'csv' || kind === 'json' || kind === 'text'
  );
}

export function previewKindLabel(kind: AttachmentPreviewKind): string {
  switch (kind) {
    case 'image':
      return 'Image';
    case 'video':
      return 'Video';
    case 'audio':
      return 'Audio';
    case 'pdf':
      return 'PDF';
    case 'markdown':
      return 'Markdown';
    case 'csv':
      return 'CSV';
    case 'json':
      return 'JSON';
    case 'text':
      return 'Text';
    case 'file':
      return 'File';
  }
}

export function formatFileSize(bytes: number): string {
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  if (bytes < 1024 * 1024) {
    return `${(bytes / 1024).toFixed(1)} KB`;
  }
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

const ATTACHMENT_URL_PATTERN =
  /^(\/api\/attachments\/[^/?#]+|\/api\/v1\/shared-conversations\/[^/?#]+\/attachments\/[^/?#]+)(?:[?#].*)?$/;

export function videoThumbnailUrl(contentUrl: string): string | undefined {
  const match = ATTACHMENT_URL_PATTERN.exec(contentUrl);
  if (!match?.[1]) {
    return undefined;
  }
  return `${match[1]}/thumbnail`;
}

export function isTsvAttachment(mimeType: string | undefined, name: string | undefined): boolean {
  const mime = normalizeMimeType(mimeType);
  return mime === 'text/tab-separated-values' || fileExtension(name) === 'tsv';
}

export interface ParsedDelimitedTable {
  rows: string[][];
  truncated: boolean;
  truncatedColumns: boolean;
}

/**
 * Lightweight RFC 4180 delimited text parser bounded to keep large files
 * responsive in the preview modal.
 */
export function parseDelimitedText(
  text: string,
  delimiter: ',' | '\t' = ',',
  maxRows = 200,
  maxCols = 50
): ParsedDelimitedTable {
  const rows: string[][] = [];
  let row: string[] = [];
  let field = '';
  let inQuotes = false;
  let truncated = false;
  let truncatedColumns = false;

  const pushRow = () => {
    if (row.length < maxCols) {
      row.push(field);
    } else {
      truncatedColumns = true;
    }
    field = '';
    // Skip trailing empty line at EOF
    if (row.length === 1 && row[0] === '' && rows.length > 0) {
      row = [];
      return;
    }
    rows.push(row);
    row = [];
  };

  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (inQuotes) {
      if (ch === '"') {
        if (text[i + 1] === '"') {
          field += '"';
          i++;
        } else {
          inQuotes = false;
        }
      } else {
        field += ch;
      }
      continue;
    }

    if (ch === '"') {
      inQuotes = true;
    } else if (ch === delimiter) {
      if (row.length < maxCols) {
        row.push(field);
      } else {
        truncatedColumns = true;
      }
      field = '';
    } else if (ch === '\r' || ch === '\n') {
      if (ch === '\r' && text[i + 1] === '\n') {
        i++;
      }
      if (rows.length >= maxRows) {
        truncated = true;
        break;
      }
      pushRow();
    } else {
      field += ch;
    }
  }

  if (!truncated && (field.length > 0 || row.length > 0)) {
    if (rows.length >= maxRows) {
      truncated = true;
    } else {
      pushRow();
    }
  }

  return { rows, truncated, truncatedColumns };
}
