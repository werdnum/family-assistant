import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { useState } from 'react';
import { server } from '../../test/setup.js';
import {
  FileAttachmentCard,
  ResponseAudioCard,
  ResponseVideoCard,
} from '../AssistantResponseImages';
import { AttachmentPreviewModal, type PreviewableAttachment } from '../AttachmentPreviewModal';
import {
  classifyAttachmentPreview,
  parseDelimitedText,
  videoThumbnailUrl,
} from '../attachmentPreviewKind';

describe('attachmentPreviewKind helpers', () => {
  it('classifies MIME types and falls back to filename extensions', () => {
    expect(classifyAttachmentPreview('video/mp4', 'Generated video: elf')).toBe('video');
    expect(classifyAttachmentPreview('audio/mpeg', 'voice.mp3')).toBe('audio');
    expect(classifyAttachmentPreview('application/pdf', 'invoice')).toBe('pdf');
    expect(classifyAttachmentPreview('text/markdown; charset=utf-8', 'notes.md')).toBe('markdown');
    expect(classifyAttachmentPreview('text/csv', 'expenses.csv')).toBe('csv');
    expect(classifyAttachmentPreview('application/json', 'data.json')).toBe('json');
    expect(classifyAttachmentPreview('text/plain', 'report.md')).toBe('markdown');
    expect(classifyAttachmentPreview('text/plain', 'table.csv')).toBe('csv');
    expect(classifyAttachmentPreview('text/html', 'page.html')).toBe('text');
    expect(classifyAttachmentPreview('application/octet-stream', 'script.py')).toBe('text');
    expect(classifyAttachmentPreview('application/octet-stream', 'archive.zip')).toBe('file');
  });

  it('derives video thumbnail URLs only for backend attachment routes', () => {
    expect(videoThumbnailUrl('/api/attachments/123e4567')).toBe(
      '/api/attachments/123e4567/thumbnail'
    );
    expect(videoThumbnailUrl('/api/v1/shared-conversations/tok/attachments/123e4567')).toBe(
      '/api/v1/shared-conversations/tok/attachments/123e4567/thumbnail'
    );
    expect(videoThumbnailUrl('blob:https://example.com/abc')).toBeUndefined();
    expect(videoThumbnailUrl('https://cdn.example.com/video.mp4')).toBeUndefined();
  });

  it('parses quoted CSV fields and reports row and column truncation separately', () => {
    const csv = 'Name,Note\n"Alice, A.","Says ""hi"""\nBob,Plain\nCharlie,Third\n';
    const parsed = parseDelimitedText(csv, ',', 3);
    expect(parsed.truncated).toBe(true);
    expect(parsed.truncatedColumns).toBe(false);
    expect(parsed.rows).toEqual([
      ['Name', 'Note'],
      ['Alice, A.', 'Says "hi"'],
      ['Bob', 'Plain'],
    ]);

    const wide = 'c1,c2,c3\nv1,v2,v3\n';
    const wideParsed = parseDelimitedText(wide, ',', 200, 2);
    expect(wideParsed.truncated).toBe(false);
    expect(wideParsed.truncatedColumns).toBe(true);
    expect(wideParsed.rows).toEqual([
      ['c1', 'c2'],
      ['v1', 'v2'],
    ]);
  });
});

describe('ResponseVideoCard and ResponseAudioCard', () => {
  it('renders an inline video player with poster thumbnail and download link', () => {
    render(
      <ResponseVideoCard
        video={{
          key: 'vid-1',
          url: '/api/attachments/vid-1',
          name: 'Generated video: elf jump',
          mimeType: 'video/mp4',
          size: 2 * 1024 * 1024,
        }}
      />
    );

    const video = screen.getByTestId('response-video');
    expect(video.tagName).toBe('VIDEO');
    expect(video).toHaveAttribute('src', '/api/attachments/vid-1');
    expect(video).toHaveAttribute('poster', '/api/attachments/vid-1/thumbnail');
    expect(video).toHaveAttribute('controls');

    const download = screen.getByTestId('response-file-download');
    expect(download).toHaveAttribute('href', '/api/attachments/vid-1');
  });

  it('renders an inline audio player and download link', () => {
    render(
      <ResponseAudioCard
        audio={{
          key: 'aud-1',
          url: '/api/attachments/aud-1',
          name: 'memo.mp3',
          mimeType: 'audio/mpeg',
          size: 51200,
        }}
      />
    );

    const audio = screen.getByTestId('response-audio');
    expect(audio.tagName).toBe('AUDIO');
    expect(audio).toHaveAttribute('src', '/api/attachments/aud-1');
    expect(audio).toHaveAttribute('controls');
    expect(screen.getByTestId('response-file-download')).toHaveAttribute(
      'href',
      '/api/attachments/aud-1'
    );
  });
});

function FilePreviewHarness({
  file,
}: {
  file: { key: string; url: string; name: string; mimeType: string; size?: number };
}) {
  const [preview, setPreview] = useState<PreviewableAttachment | null>(null);
  return (
    <>
      <FileAttachmentCard file={file} onPreview={setPreview} />
      <AttachmentPreviewModal attachment={preview} onClose={() => setPreview(null)} />
    </>
  );
}

describe('FileAttachmentCard and AttachmentPreviewModal', () => {
  it('previews a PDF attachment via an application/pdf Blob URL', async () => {
    const user = userEvent.setup();
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;
    const createObjectURL = vi.fn((_obj: Blob | MediaSource) => 'blob:mock-pdf');
    const revokeObjectURL = vi.fn((_url: string) => undefined);
    URL.createObjectURL = createObjectURL;
    URL.revokeObjectURL = revokeObjectURL;

    server.use(
      http.get('/api/attachments/pdf-1', () => {
        return new HttpResponse(new Uint8Array([0x25, 0x50, 0x44, 0x46]), {
          headers: { 'Content-Type': 'application/pdf' },
        });
      })
    );

    try {
      render(
        <FilePreviewHarness
          file={{
            key: 'pdf-1',
            url: '/api/attachments/pdf-1',
            name: 'quarterly-report.pdf',
            mimeType: 'application/pdf',
            size: 102400,
          }}
        />
      );

      expect(screen.getByTestId('response-file-download')).toHaveAttribute(
        'href',
        '/api/attachments/pdf-1'
      );

      await user.click(screen.getByTestId('response-file-preview-trigger'));

      const iframe = await screen.findByTestId('attachment-preview-pdf');
      expect(iframe).toHaveAttribute('src', 'blob:mock-pdf');
      expect(createObjectURL).toHaveBeenCalledTimes(1);
      const blobArg = createObjectURL.mock.calls[0]?.[0] as Blob;
      expect(blobArg.type).toBe('application/pdf');

      await user.click(screen.getByTestId('attachment-preview-close'));
      await waitFor(() => {
        expect(revokeObjectURL).toHaveBeenCalledWith('blob:mock-pdf');
      });
    } finally {
      URL.createObjectURL = origCreate;
      URL.revokeObjectURL = origRevoke;
    }
  });

  it('previews CSV attachments as a structured table', async () => {
    const user = userEvent.setup();
    server.use(
      http.get('/api/attachments/csv-1', () => {
        return HttpResponse.text('Item,Qty\nApples,4\nBananas,6\n', {
          headers: { 'Content-Type': 'text/csv' },
        });
      })
    );

    render(
      <FilePreviewHarness
        file={{
          key: 'csv-1',
          url: '/api/attachments/csv-1',
          name: 'groceries.csv',
          mimeType: 'text/csv',
        }}
      />
    );

    await user.click(screen.getByTestId('response-file-preview-trigger'));

    const csvView = await screen.findByTestId('attachment-preview-csv');
    expect(csvView).toHaveTextContent('Apples');
    expect(csvView).toHaveTextContent('Bananas');
  });

  it('pretty-prints JSON attachments in the preview modal', async () => {
    const user = userEvent.setup();
    server.use(
      http.get('/api/attachments/json-1', () => {
        return HttpResponse.text('{"hello":"world","count":2}', {
          headers: { 'Content-Type': 'application/json' },
        });
      })
    );

    render(
      <FilePreviewHarness
        file={{
          key: 'json-1',
          url: '/api/attachments/json-1',
          name: 'config.json',
          mimeType: 'application/json',
        }}
      />
    );

    await user.click(screen.getByTestId('response-file-preview-trigger'));

    const textView = await screen.findByTestId('attachment-preview-text');
    expect(textView).toHaveTextContent('"hello": "world"');
  });

  it('renders Markdown attachments with sanitized markdown formatting', async () => {
    const user = userEvent.setup();
    server.use(
      http.get('/api/attachments/md-1', () => {
        return HttpResponse.text('# Trip Plan\n\n- Pack bags\n', {
          headers: { 'Content-Type': 'text/markdown' },
        });
      })
    );

    render(
      <FilePreviewHarness
        file={{
          key: 'md-1',
          url: '/api/attachments/md-1',
          name: 'trip.md',
          mimeType: 'text/markdown',
        }}
      />
    );

    await user.click(screen.getByTestId('response-file-preview-trigger'));

    const mdView = await screen.findByTestId('attachment-preview-markdown');
    expect(mdView.querySelector('h1')).toHaveTextContent('Trip Plan');
    expect(mdView).toHaveTextContent('Pack bags');
  });

  it('keeps non-previewable binary files as direct download cards', () => {
    render(
      <FilePreviewHarness
        file={{
          key: 'zip-1',
          url: '/api/attachments/zip-1',
          name: 'backup.zip',
          mimeType: 'application/zip',
          size: 4096,
        }}
      />
    );

    expect(screen.queryByTestId('response-file-preview-trigger')).not.toBeInTheDocument();
    expect(screen.getByTestId('response-file-download')).toHaveAttribute(
      'href',
      '/api/attachments/zip-1'
    );
  });
});
