import { useAuiState } from '@assistant-ui/react';
import {
  DownloadIcon,
  EyeIcon,
  FileAudioIcon,
  FileCodeIcon,
  FileIcon,
  FileSpreadsheetIcon,
  FileTextIcon,
  FileVideoIcon,
  ImageOffIcon,
} from 'lucide-react';
import React, { useMemo, useState } from 'react';
import { ImageLightbox } from '@/components/ui/image-lightbox';
import { AttachmentPreviewModal, type PreviewableAttachment } from './AttachmentPreviewModal';
import {
  type AttachmentPreviewKind,
  classifyAttachmentPreview,
  formatFileSize,
  isModalPreviewable,
  previewKindLabel,
  videoThumbnailUrl,
} from './attachmentPreviewKind';
import {
  collectResponseFiles,
  collectResponseImages,
  type ResponseFile,
  type ResponseImage,
} from './responseImages';

function FileKindIcon({ kind }: { kind: AttachmentPreviewKind }) {
  switch (kind) {
    case 'video':
      return <FileVideoIcon size={16} className="shrink-0 text-muted-foreground" />;
    case 'audio':
      return <FileAudioIcon size={16} className="shrink-0 text-muted-foreground" />;
    case 'pdf':
      return <FileTextIcon size={16} className="shrink-0 text-red-500 dark:text-red-400" />;
    case 'csv':
      return (
        <FileSpreadsheetIcon
          size={16}
          className="shrink-0 text-emerald-600 dark:text-emerald-400"
        />
      );
    case 'json':
    case 'text':
      return <FileCodeIcon size={16} className="shrink-0 text-sky-600 dark:text-sky-400" />;
    case 'markdown':
      return <FileTextIcon size={16} className="shrink-0 text-violet-600 dark:text-violet-400" />;
    default:
      return <FileIcon size={16} className="shrink-0 text-muted-foreground" />;
  }
}

export const ResponseVideoCard: React.FC<{ video: ResponseFile }> = ({ video }) => {
  const poster = videoThumbnailUrl(video.url);
  return (
    <div
      className="w-full max-w-xl overflow-hidden rounded-lg border border-border/60 bg-muted/20"
      data-testid="response-video-card"
    >
      <video
        controls
        playsInline
        preload="metadata"
        poster={poster}
        src={video.url}
        className="max-h-96 w-full bg-black object-contain"
        data-testid="response-video"
      >
        <track kind="captions" />
      </video>
      <div className="flex items-center justify-between gap-2 border-t border-border/50 bg-muted/30 px-3 py-2 text-xs">
        <div className="flex min-w-0 items-center gap-2">
          <FileVideoIcon size={14} className="shrink-0 text-muted-foreground" />
          <span className="truncate font-medium text-foreground" title={video.name}>
            {video.name}
          </span>
          {video.size !== undefined && (
            <span className="shrink-0 text-muted-foreground">{formatFileSize(video.size)}</span>
          )}
        </div>
        <a
          href={video.url}
          target="_blank"
          rel="noopener noreferrer"
          download={video.name}
          className="inline-flex shrink-0 items-center gap-1 rounded px-1.5 py-0.5 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
          aria-label={`Download ${video.name}`}
          data-testid="response-file-download"
        >
          <DownloadIcon size={14} aria-hidden="true" />
          <span>Download</span>
        </a>
      </div>
    </div>
  );
};

export const ResponseAudioCard: React.FC<{ audio: ResponseFile }> = ({ audio }) => (
  <div
    className="w-full max-w-md rounded-lg border border-border/60 bg-muted/30 p-3 text-sm"
    data-testid="response-audio-card"
  >
    <div className="mb-2 flex items-center justify-between gap-2">
      <div className="flex min-w-0 items-center gap-2">
        <FileAudioIcon size={16} className="shrink-0 text-muted-foreground" />
        <span className="truncate font-medium text-foreground" title={audio.name}>
          {audio.name}
        </span>
        {audio.size !== undefined && (
          <span className="shrink-0 text-xs text-muted-foreground">
            {formatFileSize(audio.size)}
          </span>
        )}
      </div>
      <a
        href={audio.url}
        target="_blank"
        rel="noopener noreferrer"
        download={audio.name}
        className="shrink-0 rounded p-1 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
        aria-label={`Download ${audio.name}`}
        data-testid="response-file-download"
      >
        <DownloadIcon size={14} aria-hidden="true" />
      </a>
    </div>
    <audio
      controls
      preload="metadata"
      src={audio.url}
      className="h-9 w-full"
      data-testid="response-audio"
    >
      <track kind="captions" />
    </audio>
  </div>
);

export const FileAttachmentCard: React.FC<{
  file: ResponseFile;
  onPreview?: (attachment: PreviewableAttachment) => void;
}> = ({ file, onPreview }) => {
  const kind = classifyAttachmentPreview(file.mimeType, file.name);
  const canPreview = Boolean(onPreview) && isModalPreviewable(kind);

  if (!canPreview) {
    return (
      <a
        href={file.url}
        target="_blank"
        rel="noopener noreferrer"
        download={file.name}
        className="flex max-w-full items-center gap-2.5 rounded-lg border border-border/60 bg-muted/30 px-3 py-2 text-sm transition-colors hover:bg-accent/50"
        data-testid="response-file-download"
      >
        <FileKindIcon kind={kind} />
        <div className="min-w-0 flex-1">
          <div className="truncate font-medium text-foreground">{file.name}</div>
          {file.size !== undefined && (
            <div className="text-xs text-muted-foreground">{formatFileSize(file.size)}</div>
          )}
        </div>
        <DownloadIcon size={14} className="shrink-0 text-muted-foreground" aria-hidden="true" />
      </a>
    );
  }

  return (
    <div
      className="flex max-w-full items-center gap-1 rounded-lg border border-border/60 bg-muted/30 pr-1.5 text-sm transition-colors hover:bg-accent/40"
      data-testid="response-previewable-file"
    >
      <button
        type="button"
        onClick={() => onPreview?.({ ...file, kind })}
        className="flex min-w-0 flex-1 items-center gap-2.5 rounded-l-lg px-3 py-2 text-left focus:outline-hidden focus-visible:ring-2 focus-visible:ring-ring"
        aria-label={`Preview ${file.name}`}
        data-testid="response-file-preview-trigger"
      >
        <FileKindIcon kind={kind} />
        <div className="min-w-0 flex-1">
          <div className="truncate font-medium text-foreground">{file.name}</div>
          <div className="flex items-center gap-1.5 text-xs text-muted-foreground">
            <span>{previewKindLabel(kind)}</span>
            {file.size !== undefined && (
              <>
                <span>·</span>
                <span>{formatFileSize(file.size)}</span>
              </>
            )}
          </div>
        </div>
        <span className="inline-flex shrink-0 items-center gap-1 rounded-md bg-background/70 px-2 py-0.5 text-xs font-medium text-foreground">
          <EyeIcon size={12} aria-hidden="true" />
          Preview
        </span>
      </button>
      <a
        href={file.url}
        target="_blank"
        rel="noopener noreferrer"
        download={file.name}
        className="inline-flex shrink-0 items-center justify-center rounded-md p-1.5 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
        title={`Download ${file.name}`}
        data-testid="response-file-download"
      >
        <DownloadIcon size={14} aria-hidden="true" />
        <span className="sr-only">{file.name}</span>
      </a>
    </div>
  );
};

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
 * Images, videos, audio, and previewable/downloadable files the assistant
 * attached to its reply, rendered directly in the response rather than hidden
 * inside a collapsed tool group.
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
  const [previewFile, setPreviewFile] = useState<PreviewableAttachment | null>(null);

  const { videos, audios, otherFiles } = useMemo(() => {
    const v: ResponseFile[] = [];
    const a: ResponseFile[] = [];
    const rest: ResponseFile[] = [];
    for (const file of files) {
      const kind = classifyAttachmentPreview(file.mimeType, file.name);
      if (kind === 'video') {
        v.push(file);
      } else if (kind === 'audio') {
        a.push(file);
      } else {
        rest.push(file);
      }
    }
    return { videos: v, audios: a, otherFiles: rest };
  }, [files]);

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
      {videos.length > 0 && (
        <div className="mt-2 flex flex-col gap-3" data-testid="assistant-response-videos">
          {videos.map((video) => (
            <ResponseVideoCard key={video.key} video={video} />
          ))}
        </div>
      )}
      {audios.length > 0 && (
        <div className="mt-2 flex flex-col gap-2" data-testid="assistant-response-audios">
          {audios.map((audio) => (
            <ResponseAudioCard key={audio.key} audio={audio} />
          ))}
        </div>
      )}
      {otherFiles.length > 0 && (
        <div className="mt-2 flex flex-wrap gap-2" data-testid="assistant-response-files">
          {otherFiles.map((file) => (
            <FileAttachmentCard key={file.key} file={file} onPreview={setPreviewFile} />
          ))}
        </div>
      )}
      <AttachmentPreviewModal attachment={previewFile} onClose={() => setPreviewFile(null)} />
    </>
  );
};
