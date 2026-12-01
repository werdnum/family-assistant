import { useAuiState } from '@assistant-ui/react';
import { DownloadIcon, FileIcon, ImageOffIcon } from 'lucide-react';
import React, { useMemo, useState } from 'react';
import { ImageLightbox } from '@/components/ui/image-lightbox';
import {
  collectResponseFiles,
  collectResponseImages,
  type ResponseFile,
  type ResponseImage,
} from './responseImages';

function formatFileSize(bytes: number): string {
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  if (bytes < 1024 * 1024) {
    return `${(bytes / 1024).toFixed(1)} KB`;
  }
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

const FileAttachmentCard: React.FC<{ file: ResponseFile }> = ({ file }) => (
  <a
    href={file.url}
    target="_blank"
    rel="noopener noreferrer"
    download={file.name}
    className="flex max-w-full items-center gap-2.5 rounded-lg border border-border/60 bg-muted/30 px-3 py-2 text-sm transition-colors hover:bg-accent/50"
    data-testid="response-file-download"
  >
    <FileIcon size={16} className="shrink-0 text-muted-foreground" />
    <div className="min-w-0 flex-1">
      <div className="truncate font-medium text-foreground">{file.name}</div>
      {file.size !== undefined && (
        <div className="text-xs text-muted-foreground">{formatFileSize(file.size)}</div>
      )}
    </div>
    <DownloadIcon size={14} className="shrink-0 text-muted-foreground" aria-hidden="true" />
  </a>
);

const ImageTile: React.FC<{ image: ResponseImage; onOpen: () => void }> = ({ image, onOpen }) => {
  const [failed, setFailed] = useState(false);

  // A broken image must not vanish silently: fall back to a labelled link so the
  // attachment is still reachable.
  if (failed) {
    return (
      <a
        href={image.url}
        target="_blank"
        rel="noopener noreferrer"
        className="flex items-center gap-2 rounded-lg border border-border/60 px-3 py-2 text-xs text-muted-foreground hover:bg-accent/50"
        data-testid="response-image-unavailable"
      >
        <ImageOffIcon size={14} />
        <span className="truncate">{image.name} (preview unavailable)</span>
      </a>
    );
  }

  return (
    <button
      type="button"
      onClick={onOpen}
      className="block cursor-zoom-in rounded-lg focus:outline-hidden focus-visible:ring-2 focus-visible:ring-ring"
      title={image.name}
      aria-label={`View ${image.name}`}
      data-testid="response-image-trigger"
    >
      <img
        src={image.url}
        alt={image.name}
        className="max-h-80 max-w-full rounded-lg border border-border/60 object-contain transition-opacity hover:opacity-90"
        onError={() => setFailed(true)}
        data-testid="response-image"
      />
    </button>
  );
};

/**
 * Images and downloadable files the assistant attached to its reply, rendered
 * directly in the response rather than hidden inside a collapsed tool group.
 */
export const AssistantResponseImages: React.FC = () => {
  // Serialize inside the selector so a fresh array on every store read doesn't
  // retrigger a render (same reason ToolGroup does this).
  const serialized = useAuiState((s) => {
    const message = s.optional.message;
    if (!message) {
      return undefined;
    }
    const rawSuppressed = (
      message.metadata?.custom as { suppressed_response_attachment_keys?: unknown } | undefined
    )?.suppressed_response_attachment_keys;
    const suppressedKeys = Array.isArray(rawSuppressed)
      ? new Set(rawSuppressed.filter((key): key is string => typeof key === 'string'))
      : undefined;
    return JSON.stringify({
      images: collectResponseImages(message.content, suppressedKeys),
      files: collectResponseFiles(message.content, suppressedKeys),
    });
  });
  const { images, files } = useMemo<{ images: ResponseImage[]; files: ResponseFile[] }>(
    () =>
      serialized
        ? (JSON.parse(serialized) as { images: ResponseImage[]; files: ResponseFile[] })
        : { images: [], files: [] },
    [serialized]
  );

  const [openIndex, setOpenIndex] = useState<number | null>(null);

  if (images.length === 0 && files.length === 0) {
    return null;
  }

  return (
    <>
      {images.length > 0 && (
        <div className="mt-2 flex flex-wrap gap-3" data-testid="assistant-response-images">
          {images.map((image, index) => (
            <ImageTile key={image.key} image={image} onOpen={() => setOpenIndex(index)} />
          ))}
          <ImageLightbox
            images={images}
            index={openIndex}
            onIndexChange={setOpenIndex}
            onClose={() => setOpenIndex(null)}
          />
        </div>
      )}
      {files.length > 0 && (
        <div className="mt-2 flex flex-wrap gap-2" data-testid="assistant-response-files">
          {files.map((file) => (
            <FileAttachmentCard key={file.key} file={file} />
          ))}
        </div>
      )}
    </>
  );
};
