import { CheckIcon, CopyIcon, MoreHorizontalIcon, Share2Icon } from 'lucide-react';
import React, { useEffect, useState } from 'react';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { Input } from '@/components/ui/input';
import { cn } from '@/lib/utils';
import { conversationShareEndpoint, ShareDialog } from './ShareConversationButton';
import { type ConversationShareLink, useConversationShareLink } from './useConversationShareLink';

const COPIED_RESET_MS = 2000;

interface ThreadActionsMenuProps {
  threadId: string;
  canShare?: boolean;
  /** Owned by the open pane so a created URL survives responsive header switches. */
  shareLink?: ConversationShareLink;
  triggerClassName?: string;
  triggerSize?: 'sm' | 'icon';
  iconSize?: number;
  triggerAriaLabel?: string;
  triggerTitle?: string;
  triggerTestId?: string;
}

/**
 * Thread actions menu: Share thread (when shareable) and Copy thread ID.
 * Used in the open thread header, Home thread cards, and sidebar thread rows.
 */
export const ThreadActionsMenu: React.FC<ThreadActionsMenuProps> = ({
  threadId,
  canShare = false,
  shareLink,
  triggerClassName,
  triggerSize = 'sm',
  iconSize = 16,
  triggerAriaLabel = 'Thread actions',
  triggerTitle = 'Thread actions',
  triggerTestId = 'thread-actions-menu',
}) => {
  const [shareOpenForId, setShareOpenForId] = useState<string | null>(null);
  const [copiedThreadId, setCopiedThreadId] = useState<string | null>(null);
  const [copyFailedForId, setCopyFailedForId] = useState<string | null>(null);
  const localShareLink = useConversationShareLink(shareLink ? null : threadId);
  const resolvedShareLink = shareLink ?? localShareLink;

  const shareOpen = shareOpenForId === threadId;
  const copied = copiedThreadId === threadId;
  const copyFailed = copyFailedForId === threadId;

  useEffect(() => {
    if (!copied) {
      return;
    }
    const timer = window.setTimeout(() => setCopiedThreadId(null), COPIED_RESET_MS);
    return () => window.clearTimeout(timer);
  }, [copied]);

  const handleCopyThreadId = async () => {
    setCopiedThreadId(null);
    setCopyFailedForId(null);
    try {
      await navigator.clipboard.writeText(threadId);
      setCopiedThreadId(threadId);
    } catch (error) {
      console.error('Failed to copy thread ID:', error);
      setCopyFailedForId(threadId);
    }
  };

  return (
    <>
      <span role="status" className="sr-only">
        {copied ? 'Thread ID copied to clipboard.' : ''}
      </span>
      <DropdownMenu modal={false}>
        <DropdownMenuTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            size={triggerSize}
            className={cn(triggerClassName, copied && 'opacity-100 md:opacity-100')}
            aria-label={triggerAriaLabel}
            title={copied ? 'Thread ID copied' : triggerTitle}
            data-testid={triggerTestId}
          >
            {copied ? (
              <CheckIcon size={iconSize} aria-hidden="true" />
            ) : (
              <MoreHorizontalIcon size={iconSize} aria-hidden="true" />
            )}
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end">
          {canShare && (
            <DropdownMenuItem
              onSelect={() => setShareOpenForId(threadId)}
              data-testid="thread-share"
            >
              <Share2Icon size={14} aria-hidden="true" />
              Share thread…
            </DropdownMenuItem>
          )}
          <DropdownMenuItem onSelect={() => void handleCopyThreadId()} data-testid="thread-copy-id">
            <CopyIcon size={14} aria-hidden="true" />
            Copy thread ID
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
      {canShare && shareOpen && (
        <ShareDialog
          key={threadId}
          endpoint={conversationShareEndpoint(threadId)}
          kind="thread"
          shareLink={resolvedShareLink}
          open
          onOpenChange={(open) => setShareOpenForId(open ? threadId : null)}
        />
      )}
      {copyFailed && (
        <Dialog open onOpenChange={(open) => setCopyFailedForId(open ? threadId : null)}>
          <DialogContent>
            <DialogHeader>
              <DialogTitle>Copy thread ID</DialogTitle>
              <DialogDescription role="alert">
                Couldn&apos;t copy the thread ID automatically. Copy it manually below.
              </DialogDescription>
            </DialogHeader>
            <Input
              readOnly
              value={threadId}
              aria-label="Thread ID"
              autoFocus
              onFocus={(event) => event.currentTarget.select()}
            />
          </DialogContent>
        </Dialog>
      )}
    </>
  );
};
