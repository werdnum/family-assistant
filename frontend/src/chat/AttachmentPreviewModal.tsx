import { DialogContent as DialogPrimitiveContent } from '@radix-ui/react-dialog';
import {
  CheckIcon,
  CopyIcon,
  DownloadIcon,
  ExternalLinkIcon,
  FileCodeIcon,
  FileSpreadsheetIcon,
  FileTextIcon,
  Loader2Icon,
  XIcon,
} from 'lucide-react';
import React, { useEffect, useMemo, useState } from 'react';
import { Button } from '@/components/ui/button';
import { Dialog, DialogOverlay, DialogPortal, DialogTitle } from '@/components/ui/dialog';
import {
  type AttachmentPreviewKind,
  formatFileSize,
  isTsvAttachment,
  parseDelimitedText,
  previewKindLabel,
} from './attachmentPreviewKind';
import { MarkdownText } from './MarkdownText';

export interface PreviewableAttachment {
  key: string;
  url: string;
  name: string;
  mimeType: string;
  size?: number;
  kind: AttachmentPreviewKind;
}

export interface AttachmentPreviewModalProps {
  attachment: PreviewableAttachment | null;
  onClose: () => void;
}

const MAX_TEXT_PREVIEW_BYTES = 512 * 1024;

function HeaderIcon({ kind }: { kind: AttachmentPreviewKind }) {
  switch (kind) {
    case 'csv':
      return <FileSpreadsheetIcon size={18} className="shrink-0 text-muted-foreground" />;
    case 'json':
    case 'text':
      return <FileCodeIcon size={18} className="shrink-0 text-muted-foreground" />;
    default:
      return <FileTextIcon size={18} className="shrink-0 text-muted-foreground" />;
  }
}

export const AttachmentPreviewModal: React.FC<AttachmentPreviewModalProps> = ({
  attachment,
  onClose,
}) => {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pdfBlobUrl, setPdfBlobUrl] = useState<string | null>(null);
  const [textContent, setTextContent] = useState<string | null>(null);
  const [wasTruncated, setWasTruncated] = useState(false);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    if (!attachment) {
      setPdfBlobUrl(null);
      setTextContent(null);
      setError(null);
      setLoading(false);
      setWasTruncated(false);
      setCopied(false);
      return;
    }

    const controller = new AbortController();
    let createdObjectUrl: string | null = null;

    setLoading(true);
    setError(null);
    setPdfBlobUrl(null);
    setTextContent(null);
    setWasTruncated(false);
    setCopied(false);

    const load = async () => {
      try {
        const response = await fetch(attachment.url, { signal: controller.signal });
        if (!response.ok) {
          throw new Error(`Could not load attachment (HTTP ${response.status})`);
        }

        if (attachment.kind === 'pdf') {
          const buffer = await response.arrayBuffer();
          if (controller.signal.aborted) {
            return;
          }
          // Pin the Blob MIME type explicitly to application/pdf so browsers
          // invoke their native PDF viewer without ever executing HTML/SVG.
          const blob = new Blob([buffer], { type: 'application/pdf' });
          createdObjectUrl = URL.createObjectURL(blob);
          setPdfBlobUrl(createdObjectUrl);
        } else {
          const buffer = await response.arrayBuffer();
          if (controller.signal.aborted) {
            return;
          }
          const truncated = buffer.byteLength > MAX_TEXT_PREVIEW_BYTES;
          const slice = truncated ? buffer.slice(0, MAX_TEXT_PREVIEW_BYTES) : buffer;
          const decoded = new TextDecoder('utf-8', { fatal: false }).decode(slice);
          setTextContent(decoded);
          setWasTruncated(truncated);
        }
      } catch (err) {
        if (controller.signal.aborted) {
          return;
        }
        setError(err instanceof Error ? err.message : 'Failed to load attachment preview');
      } finally {
        if (!controller.signal.aborted) {
          setLoading(false);
        }
      }
    };

    void load();

    return () => {
      controller.abort();
      if (createdObjectUrl) {
        URL.revokeObjectURL(createdObjectUrl);
      }
    };
  }, [attachment]);

  const formattedJson = useMemo(() => {
    if (!attachment || attachment.kind !== 'json' || textContent === null || wasTruncated) {
      return textContent;
    }
    try {
      return JSON.stringify(JSON.parse(textContent), null, 2);
    } catch {
      return textContent;
    }
  }, [attachment, textContent, wasTruncated]);

  const parsedCsv = useMemo(() => {
    if (!attachment || attachment.kind !== 'csv' || textContent === null) {
      return null;
    }
    const delimiter = isTsvAttachment(attachment.mimeType, attachment.name) ? '\t' : ',';
    return parseDelimitedText(textContent, delimiter);
  }, [attachment, textContent]);

  if (!attachment) {
    return null;
  }

  const handleCopy = async () => {
    const payload = attachment.kind === 'json' ? formattedJson : textContent;
    if (!payload) {
      return;
    }
    try {
      await navigator.clipboard.writeText(payload);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      // Clipboard API may be unavailable in non-secure test contexts.
    }
  };

  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) {
          onClose();
        }
      }}
    >
      <DialogPortal>
        <DialogOverlay className="bg-black/75" />
        <DialogPrimitiveContent
          className="fixed inset-4 z-50 mx-auto flex max-w-5xl flex-col overflow-hidden rounded-xl border border-border bg-background shadow-2xl focus:outline-hidden md:inset-8"
          aria-describedby={undefined}
          data-testid="attachment-preview-modal"
        >
          <div className="flex items-center justify-between gap-3 border-b border-border px-4 py-3">
            <div className="flex min-w-0 items-center gap-2.5">
              <HeaderIcon kind={attachment.kind} />
              <div className="min-w-0">
                <DialogTitle className="truncate text-sm font-semibold text-foreground">
                  {attachment.name}
                </DialogTitle>
                <div className="flex items-center gap-2 text-xs text-muted-foreground">
                  <span>{previewKindLabel(attachment.kind)}</span>
                  {attachment.size !== undefined && (
                    <>
                      <span>·</span>
                      <span>{formatFileSize(attachment.size)}</span>
                    </>
                  )}
                </div>
              </div>
            </div>

            <div className="flex shrink-0 items-center gap-1.5">
              {textContent !== null && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={handleCopy}
                  data-testid="attachment-preview-copy"
                >
                  {copied ? <CheckIcon size={15} /> : <CopyIcon size={15} />}
                  <span className="ml-1.5 hidden sm:inline">{copied ? 'Copied' : 'Copy'}</span>
                </Button>
              )}
              {pdfBlobUrl && (
                <Button type="button" variant="ghost" size="sm" asChild>
                  <a href={pdfBlobUrl} target="_blank" rel="noopener noreferrer">
                    <ExternalLinkIcon size={15} />
                    <span className="ml-1.5 hidden sm:inline">Open</span>
                  </a>
                </Button>
              )}
              <Button type="button" variant="ghost" size="sm" asChild>
                <a
                  href={attachment.url}
                  download={attachment.name}
                  target="_blank"
                  rel="noopener noreferrer"
                  data-testid="attachment-preview-download"
                >
                  <DownloadIcon size={15} />
                  <span className="ml-1.5 hidden sm:inline">Download</span>
                </a>
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                onClick={onClose}
                aria-label="Close preview"
                data-testid="attachment-preview-close"
              >
                <XIcon size={16} />
              </Button>
            </div>
          </div>

          <div className="min-h-0 flex-1 overflow-auto bg-muted/20">
            {loading && (
              <div
                className="flex h-full min-h-48 items-center justify-center gap-2 text-sm text-muted-foreground"
                data-testid="attachment-preview-loading"
              >
                <Loader2Icon size={18} className="animate-spin" />
                <span>Loading preview…</span>
              </div>
            )}

            {!loading && error && (
              <div
                className="flex h-full min-h-48 flex-col items-center justify-center gap-3 p-6 text-center"
                data-testid="attachment-preview-error"
              >
                <p className="text-sm text-muted-foreground">{error}</p>
                <Button variant="outline" size="sm" asChild>
                  <a
                    href={attachment.url}
                    download={attachment.name}
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    <DownloadIcon size={14} className="mr-1.5" />
                    Download file
                  </a>
                </Button>
              </div>
            )}

            {!loading && !error && attachment.kind === 'pdf' && pdfBlobUrl && (
              <iframe
                src={pdfBlobUrl}
                title={attachment.name}
                className="h-full min-h-[65vh] w-full border-0 bg-white"
                data-testid="attachment-preview-pdf"
              />
            )}

            {!loading && !error && attachment.kind === 'markdown' && textContent !== null && (
              <div
                className="mx-auto max-w-3xl p-6 text-sm"
                data-testid="attachment-preview-markdown"
              >
                {wasTruncated && (
                  <div className="mb-4 rounded-md border border-border bg-muted/50 px-3 py-2 text-xs text-muted-foreground">
                    Showing the first 512 KB. Download the file to view it in full.
                  </div>
                )}
                <MarkdownText text={textContent} />
              </div>
            )}

            {!loading && !error && attachment.kind === 'csv' && parsedCsv && (
              <div className="p-4" data-testid="attachment-preview-csv">
                {(wasTruncated || parsedCsv.truncated || parsedCsv.truncatedColumns) && (
                  <div
                    className="mb-3 rounded-md border border-border bg-muted/50 px-3 py-2 text-xs text-muted-foreground"
                    data-testid="attachment-preview-csv-truncated"
                  >
                    {parsedCsv.truncatedColumns && !(wasTruncated || parsedCsv.truncated)
                      ? `Showing the first ${parsedCsv.rows[0]?.length ?? 50} columns. Download the file for the full table.`
                      : parsedCsv.truncatedColumns
                        ? `Showing a preview of the first ${parsedCsv.rows.length} rows and ${parsedCsv.rows[0]?.length ?? 50} columns. Download the file for the full table.`
                        : `Showing a preview of the first ${parsedCsv.rows.length} rows. Download the file for the full table.`}
                  </div>
                )}
                {parsedCsv.rows.length === 0 ? (
                  <p className="text-sm text-muted-foreground">Empty file.</p>
                ) : (
                  <div className="overflow-x-auto rounded-lg border border-border bg-background">
                    <table className="w-full border-collapse text-left text-xs">
                      <thead className="sticky top-0 bg-muted/80 font-semibold">
                        <tr>
                          {parsedCsv.rows[0].map((header, colIdx) => (
                            <th
                              key={`h-${colIdx}`}
                              className="border-b border-r border-border/60 px-3 py-2 last:border-r-0"
                            >
                              {header}
                            </th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {parsedCsv.rows.slice(1).map((row, rowIdx) => (
                          <tr
                            key={`r-${rowIdx}`}
                            className="border-b border-border/40 odd:bg-muted/15 last:border-b-0"
                          >
                            {row.map((cell, colIdx) => (
                              <td
                                key={`c-${rowIdx}-${colIdx}`}
                                className="max-w-xs truncate border-r border-border/40 px-3 py-1.5 font-mono last:border-r-0"
                                title={cell}
                              >
                                {cell}
                              </td>
                            ))}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            )}

            {!loading &&
              !error &&
              (attachment.kind === 'json' || attachment.kind === 'text') &&
              textContent !== null && (
                <div className="p-4" data-testid="attachment-preview-text">
                  {wasTruncated && (
                    <div className="mb-3 rounded-md border border-border bg-muted/50 px-3 py-2 text-xs text-muted-foreground">
                      Showing the first 512 KB. Download the file to view it in full.
                    </div>
                  )}
                  <pre className="overflow-x-auto whitespace-pre-wrap break-words rounded-lg border border-border bg-background p-4 font-mono text-xs leading-relaxed text-foreground">
                    <code>{attachment.kind === 'json' ? formattedJson : textContent}</code>
                  </pre>
                </div>
              )}
          </div>
        </DialogPrimitiveContent>
      </DialogPortal>
    </Dialog>
  );
};
