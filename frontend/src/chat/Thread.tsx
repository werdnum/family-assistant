import {
  ActionBarPrimitive,
  ComposerPrimitive,
  MessagePrimitive,
  ThreadPrimitive,
  useAui,
  useAuiState,
  useThreadViewport,
} from '@assistant-ui/react';
import {
  ArrowDownIcon,
  ArrowUpIcon,
  BotIcon,
  CalendarIcon,
  CheckCircle2Icon,
  CheckIcon,
  ChevronRightIcon,
  ChevronUpIcon,
  ClockIcon,
  CopyIcon,
  EyeIcon,
  EyeOffIcon,
  FileSearchIcon,
  FolderInputIcon,
  GitBranchPlusIcon,
  Loader2Icon,
  Share2Icon,
  ShieldAlertIcon,
  StickyNoteIcon,
  SquareIcon,
  ThumbsDownIcon,
  ThumbsUpIcon,
  ReplyIcon,
  XIcon,
} from 'lucide-react';
import React, { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  ComposerAddAttachment,
  ComposerAttachments,
  UserMessageAttachments,
} from '@/components/assistant-ui/attachment';
import { Avatar, AvatarFallback } from '@/components/ui/avatar';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { AssistantResponseImages } from './AssistantResponseImages';
import {
  type ConversationLoadStatus,
  type SendAsThreadProfile,
  useChatControls,
} from './chatControls';
import { LOADING_MARKER } from './constants';
import { DynamicToolUI } from './DynamicToolUI';
import { useHomeTurnActions } from './homeTurnActions';
import { MarkdownText } from './MarkdownText';
import { PendingDelegationsChip } from './PendingDelegationsChip';
import { ThreadEchoHeader } from './ThreadEchoHeader';
import { QuickAnswerCard } from './QuickAnswerCard';
import { ThreadCard } from './StartThreadCard';
import { useThreadsContext } from './threadsContext';
import { offersIntelligenceChoice, useProfiles } from './profilesContext';
import { ToolGroup } from './ToolGroup';
import { TooltipIconButton } from './TooltipIconButton';
import { useTurnFeedback } from './turnFeedback';
import { AskUserQuestionCard } from './AskUserQuestionCard';
import { SuggestedResponseChips } from './SuggestedResponseChips';
import { useUserQuestionContext } from './UserQuestionContext';
import {
  type MessageReasoningInfo,
  type ReviewRejectionNotice,
  threadDisplayTitle,
  type TurnRating,
  type UserQuestion,
} from './types';

const messageContentComponents = {
  Text: MarkdownText,
  ToolGroup, // ToolGroup should be at root level, not nested under tools
  tools: {
    // Use DynamicToolUI as the fallback which will handle all tools
    Fallback: DynamicToolUI,
    // Don't specify by_name since we want all tools to go through DynamicToolUI
  },
};

export interface ThreadProps {
  readOnly?: boolean;
  emptyState?: React.ReactNode;
  readOnlyFooter?: React.ReactNode;
}

export const Thread: React.FC<ThreadProps> = ({ readOnly = false, emptyState, readOnlyFooter }) => {
  return (
    <ThreadContent readOnly={readOnly} emptyState={emptyState} readOnlyFooter={readOnlyFooter} />
  );
};

const ThreadContent: React.FC<ThreadProps> = ({ readOnly = false, emptyState, readOnlyFooter }) => {
  const viewportRef = useRef<HTMLDivElement>(null);
  const conversationLoadStatus = useChatControls()?.conversationLoadStatus ?? null;
  return (
    <ThreadPrimitive.Root className="flex flex-1 flex-col min-h-0">
      <div className="relative flex min-h-0 flex-1 flex-col">
        <ThreadPrimitive.Viewport
          ref={viewportRef}
          data-testid={readOnly ? 'readonly-thread-viewport' : 'thread-viewport'}
          className="flex-1 overflow-y-auto overflow-x-hidden scrollbar-thin scrollbar-thumb-muted-foreground/20 min-h-0"
        >
          <div className="pb-6">
            {conversationLoadStatus ? (
              <ThreadConversationLoad status={conversationLoadStatus} />
            ) : readOnly ? (
              <ThreadPrimitive.Empty>{emptyState ?? null}</ThreadPrimitive.Empty>
            ) : (
              <ThreadWelcome />
            )}

            <ThreadLoadOlderMessages viewportRef={viewportRef} />

            <ThreadPrimitive.Messages
              components={{
                UserMessage: UserMessage,
                EditComposer: EditComposer,
                AssistantMessage: AssistantMessage,
              }}
            />

            <ThreadPrimitive.If empty={false}>
              <div className="h-4" />
            </ThreadPrimitive.If>
          </div>
        </ThreadPrimitive.Viewport>
        <ThreadScrollToBottom />
        {!readOnly && <ReportViewportAtBottom />}
      </div>

      {readOnly ? (
        <div
          className="flex-shrink-0 border-t border-border/50 bg-background/80 backdrop-blur-sm px-4 py-3 md:px-6"
          data-testid="readonly-thread-footer"
        >
          <ThreadPendingDelegations />
          {readOnlyFooter}
        </div>
      ) : (
        <div
          className="flex-shrink-0 border-t border-border/50 bg-background/80 backdrop-blur-sm px-4 py-3 md:px-6 md:py-4"
          data-testid="composer-container"
        >
          <ThreadPendingDelegations />
          <Composer />
        </div>
      )}
    </ThreadPrimitive.Root>
  );
};

const ThreadLoadOlderMessages: React.FC<{
  viewportRef: React.RefObject<HTMLDivElement | null>;
}> = ({ viewportRef }) => {
  const controls = useChatControls();
  const isRunning = useAuiState((s) => s.thread.isRunning);
  const messageCount = useAuiState((s) => s.thread.messages.length);
  // Older messages arrive above the reader, which would push what they were
  // looking at down the page. Remember the distance from the bottom when they
  // ask, and restore it once the longer thread renders.
  const pendingAnchorRef = useRef<{
    messageCount: number;
    fromBottom: number;
  } | null>(null);
  const status = controls?.olderMessagesStatus;

  useLayoutEffect(() => {
    const anchor = pendingAnchorRef.current;
    const viewport = viewportRef.current;
    if (!anchor || !viewport) {
      return;
    }
    if (messageCount !== anchor.messageCount) {
      pendingAnchorRef.current = null;
      viewport.scrollTop = viewport.scrollHeight - anchor.fromBottom;
    } else if (status === 'failed') {
      pendingAnchorRef.current = null;
    }
  }, [messageCount, status, viewportRef]);

  if (!controls?.hasOlderMessages) {
    return null;
  }

  const handleClick = () => {
    const viewport = viewportRef.current;
    if (viewport) {
      pendingAnchorRef.current = {
        messageCount,
        fromBottom: viewport.scrollHeight - viewport.scrollTop,
      };
    }
    controls.loadOlderMessages();
  };

  return (
    <div className="flex justify-center pt-4">
      <Button
        variant="outline"
        size="sm"
        className="rounded-full text-muted-foreground"
        onClick={handleClick}
        disabled={isRunning || status === 'loading'}
      >
        {status === 'loading' ? (
          <Loader2Icon size={14} className="animate-spin" />
        ) : (
          <ArrowUpIcon size={14} />
        )}
        {status === 'failed'
          ? "Couldn't load earlier messages. Try again"
          : 'Load earlier messages'}
      </Button>
    </div>
  );
};

// Stands in for the transcript while the open conversation's history is not
// there to show, so the reader is never left looking at nothing — or at the
// welcome screen of a conversation that has history.
const ThreadConversationLoad: React.FC<{ status: ConversationLoadStatus }> = ({ status }) => {
  const controls = useChatControls();
  if (status === 'loading') {
    return (
      <div
        className="flex min-h-[50vh] items-center justify-center gap-2 text-sm text-muted-foreground"
        role="status"
        data-testid="conversation-loading"
      >
        <Loader2Icon size={16} className="animate-spin" />
        Loading conversation…
      </div>
    );
  }
  return (
    <div
      className="flex min-h-[50vh] flex-col items-center justify-center gap-3 px-6 text-center"
      role="alert"
      data-testid="conversation-load-error"
    >
      <p className="text-sm text-muted-foreground">Couldn't load this conversation.</p>
      <Button variant="outline" size="sm" onClick={() => controls?.retryConversationLoad()}>
        Retry
      </Button>
    </div>
  );
};

/** Tells a Home or thread whether its newest message is scrolled into view. */
const ReportViewportAtBottom: React.FC = () => {
  const isAtBottom = useThreadViewport((state) => state.isAtBottom);
  const setViewportAtBottom = useThreadsContext()?.setViewportAtBottom;
  useEffect(() => {
    setViewportAtBottom?.(isAtBottom);
  }, [isAtBottom, setViewportAtBottom]);
  return null;
};

const ThreadScrollToBottom: React.FC = () => {
  return (
    <ThreadPrimitive.ScrollToBottom asChild>
      {/* @ts-expect-error - TooltipIconButton JSX component */}
      <TooltipIconButton
        tooltip="Scroll to bottom"
        variant="outline"
        className="absolute bottom-2 right-4 md:right-8 z-10 rounded-full shadow-md bg-background/90 backdrop-blur-sm border-border/50 opacity-0 [&:disabled]:opacity-0 scale-75 transition-all duration-200 data-[enabled]:opacity-100 data-[enabled]:scale-100 h-8 w-8"
      >
        <ArrowDownIcon size={16} />
      </TooltipIconButton>
    </ThreadPrimitive.ScrollToBottom>
  );
};

const ThreadWelcome: React.FC = () => {
  return (
    <ThreadPrimitive.Empty>
      <div className="flex min-h-[50vh] md:min-h-[65vh] flex-col items-center justify-center px-6 py-12 animate-in fade-in duration-500">
        <div className="text-center mb-10 animate-in slide-in-from-bottom-4 duration-500">
          <div className="inline-flex items-center justify-center w-16 h-16 rounded-2xl bg-primary/10 mb-6">
            <BotIcon size={32} strokeWidth={1.5} className="text-primary" />
          </div>
          <h2 className="text-2xl md:text-3xl font-semibold tracking-tight mb-2">
            How can I help you?
          </h2>
          <p className="text-muted-foreground text-base">
            Ask me anything about your calendar, notes, documents, or tasks.
          </p>
        </div>
        <ThreadWelcomeSuggestions />
      </div>
    </ThreadPrimitive.Empty>
  );
};

const ThreadWelcomeSuggestions: React.FC = () => {
  const suggestions = [
    {
      prompt: "What's on my calendar today?",
      label: 'Calendar',
      icon: CalendarIcon,
      color: 'text-blue-500',
      bgColor: 'bg-blue-500/10',
    },
    {
      prompt: 'Add a note about groceries',
      label: 'Notes',
      icon: StickyNoteIcon,
      color: 'text-amber-500',
      bgColor: 'bg-amber-500/10',
    },
    {
      prompt: 'Search my documents for recipes',
      label: 'Documents',
      icon: FileSearchIcon,
      color: 'text-purple-500',
      bgColor: 'bg-purple-500/10',
    },
    {
      prompt: 'What tasks do I have pending?',
      label: 'Tasks',
      icon: CheckCircle2Icon,
      color: 'text-emerald-500',
      bgColor: 'bg-emerald-500/10',
    },
  ];

  return (
    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 w-full max-w-xl animate-in slide-in-from-bottom-6 duration-600 delay-200">
      {suggestions.map((suggestion, index) => {
        const Icon = suggestion.icon;
        return (
          <ThreadPrimitive.Suggestion
            key={index}
            className="flex items-center gap-3 px-4 py-3.5 text-left rounded-xl border border-border/60 bg-card hover:bg-accent/50 hover:border-border transition-all duration-200 hover:shadow-xs cursor-pointer group"
            prompt={suggestion.prompt}
            method="replace"
            autoSend
          >
            <div
              className={`flex items-center justify-center w-9 h-9 rounded-lg ${suggestion.bgColor} shrink-0`}
            >
              <Icon size={18} className={suggestion.color} />
            </div>
            <div className="min-w-0">
              <div className="text-xs font-medium text-muted-foreground mb-0.5">
                {suggestion.label}
              </div>
              <div className="text-sm font-medium">{suggestion.prompt}</div>
            </div>
          </ThreadPrimitive.Suggestion>
        );
      })}
    </div>
  );
};

// A steer that failed or could not be confirmed, shown just above the composer
// (which keeps its text so the user can retry). Deliberately NOT gated on the
// turn still running: a turn whose stream gave up reports back here with the
// text it could not confirm, and that has to stay readable after the turn ends.
const ThreadPendingDelegations: React.FC = () => {
  const controls = useChatControls();
  const delegations = controls?.pendingDelegations ?? [];
  if (delegations.length === 0) {
    return null;
  }
  return (
    <div className="pb-2">
      <PendingDelegationsChip
        delegations={delegations}
        onSelectDelegation={controls?.onPeekDelegation}
      />
    </div>
  );
};

// Cleared when the user sends, steers again, or switches conversation.
const SteerError: React.FC = () => {
  const controls = useChatControls();
  if (!controls?.steerError) {
    return null;
  }
  return (
    <p className="px-2 text-xs text-destructive" data-testid="steer-error">
      {controls.steerError}
    </p>
  );
};

// Accepted steers waiting for the running turn to drain them (or queued to run
// next once the turn finishes), shown right above the composer so the user sees
// their queued guidance after the input clears.
const PendingSteers: React.FC = () => {
  const controls = useChatControls();
  const pendingSteers = controls?.pendingSteers ?? [];
  if (pendingSteers.length === 0) {
    return null;
  }
  return (
    <ul
      className="flex flex-col gap-1.5"
      role="status"
      aria-label="Queued messages"
      data-testid="pending-steers"
    >
      {pendingSteers.map((steer) => (
        <li
          key={steer.id}
          className="flex items-start gap-2 rounded-xl border border-primary/25 bg-primary/5 px-3 py-1.5 text-xs"
          data-testid="pending-steer"
          data-steer-kind={steer.kind}
        >
          <span className="mt-0.5 inline-flex shrink-0 items-center gap-1 font-medium text-primary">
            <ClockIcon size={12} aria-hidden="true" />
            {steer.kind === 'followup' ? 'Next' : 'Queued'}
          </span>
          <span className="min-w-0 flex-1 whitespace-pre-wrap break-words text-foreground/90 line-clamp-3">
            {steer.prompt}
          </span>
        </li>
      ))}
    </ul>
  );
};

const Composer: React.FC = () => {
  const aui = useAui();
  const isRunning = useAuiState((s) => s.thread.isRunning);
  const controls = useChatControls();
  const replyTarget = controls?.sendAsThread?.replyTarget ?? null;
  const [steering, setSteering] = useState(false);

  // While a turn is running the main composer doubles as the steer input: the
  // typed message is injected mid-turn and the model adapts without restarting.
  // Cleared on accept/finished; kept on error so the user can retry.
  const submitSteer = async () => {
    if (!controls || steering) {
      return;
    }
    const text = aui.composer.getState().text.trim();
    if (!text) {
      return;
    }
    setSteering(true);
    try {
      const result = await controls.submitSteer(text);
      // Clear on success, but only if the user hasn't typed something new while
      // the steer was in flight (don't clobber a fresh edit).
      if (result !== 'error' && aui.composer.getState().text.trim() === text) {
        aui.composer.setText('');
      }
    } finally {
      setSteering(false);
    }
  };

  // While running, Enter steers the turn instead of starting a new one; when
  // idle, fall through to the composer's default submit-on-enter. Skip while an
  // IME composition is active so committing composing text with Enter doesn't
  // steer mid-composition (mirrors assistant-ui's own default Enter handler).
  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (!isRunning || e.key !== 'Enter' || e.shiftKey || e.nativeEvent.isComposing) {
      return;
    }
    e.preventDefault();
    void submitSteer();
  };

  return (
    <ComposerPrimitive.Root className="flex flex-col gap-3 max-w-3xl mx-auto w-full">
      <SteerError />
      <PendingSteers />
      {controls?.sendAsThread?.error && (
        <p
          role="alert"
          className="px-2 text-xs text-destructive"
          data-testid="send-as-thread-error"
        >
          {controls.sendAsThread.error}
        </p>
      )}
      {replyTarget && (
        <div
          className="flex items-center gap-2 rounded-lg border border-primary/30 bg-primary/5 px-3 py-1.5 text-xs"
          data-testid="reply-target"
        >
          <ReplyIcon size={12} className="shrink-0 text-primary" aria-hidden="true" />
          <span className="min-w-0 flex-1 truncate">
            Replying to <span className="font-medium">{threadDisplayTitle(replyTarget)}</span>
          </span>
          <button
            type="button"
            onClick={() => controls?.sendAsThread?.cancelReply()}
            className="shrink-0 rounded p-0.5 text-muted-foreground hover:text-foreground focus:outline-hidden focus-visible:ring-2 focus-visible:ring-ring"
            aria-label="Stop replying and ask something new"
            data-testid="reply-target-cancel"
          >
            <XIcon size={12} aria-hidden="true" />
          </button>
        </div>
      )}
      {/* Steering sends text only, so attachments can't ride along on a steer.
          Hide the attachment UI while a turn runs to avoid a picked file being
          silently ignored by the steer and then sent with the next message. */}
      {!isRunning && <ComposerAttachments />}
      <div className="flex gap-2 items-end">
        {!isRunning && <ComposerAddAttachment />}
        <div className="flex-1 relative">
          <ComposerPrimitive.Input
            rows={1}
            autoFocus
            placeholder={
              isRunning
                ? 'Steer the assistant while it works…'
                : replyTarget
                  ? 'Reply…'
                  : 'Message Family Assistant...'
            }
            onKeyDown={handleKeyDown}
            className="w-full min-h-11 max-h-48 pl-4 pr-4 py-2.5 text-sm border rounded-2xl bg-muted/40 border-border/60 resize-none focus:outline-hidden focus:ring-2 focus:ring-primary/20 focus:border-primary/40 transition-all duration-200 placeholder:text-muted-foreground/60"
            data-testid="chat-input"
          />
        </div>
        <ComposerAction steering={steering} onSteer={submitSteer} />
        {controls?.sendAsThread && !replyTarget && controls.sendAsThread.profiles.length > 0 && (
          <ThreadPrimitive.If running={false}>
            <SendAsThreadMenu
              profiles={controls.sendAsThread.profiles}
              onSend={(profileId, tierId) => {
                controls.sendAsThread?.prepare(profileId, tierId);
                void aui.composer.send();
              }}
            />
          </ThreadPrimitive.If>
        )}
      </div>
    </ComposerPrimitive.Root>
  );
};

/**
 * Sends what the composer holds to an assistant other than Home's own. An
 * assistant that offers a choice of model opens a submenu of them; `tierId` is
 * left out for one that doesn't, so Home's choice carries over where it can.
 */
const SendAsThreadMenu: React.FC<{
  profiles: SendAsThreadProfile[];
  onSend: (profileId: string, tierId?: string | null) => void;
}> = ({ profiles, onSend }) => {
  const canSend = useAuiState((s) => s.composer.canSend);
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          type="button"
          variant="outline"
          className="h-11 shrink-0 gap-1 rounded-full px-3"
          disabled={!canSend}
          aria-label="Send to another assistant"
          title="Send to another assistant"
          data-testid="send-as-thread-button"
        >
          <ChevronUpIcon size={16} aria-hidden="true" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" side="top">
        <DropdownMenuLabel>Send to</DropdownMenuLabel>
        {profiles.map((profile) =>
          offersIntelligenceChoice(profile.tiers, profile.presets) ? (
            <DropdownMenuSub key={profile.id}>
              <DropdownMenuSubTrigger data-testid={`send-as-thread-${profile.id}`}>
                {profile.label}
              </DropdownMenuSubTrigger>
              <DropdownMenuSubContent className="max-h-[60vh] overflow-y-auto">
                {profile.tiers.map((tier) => (
                  <DropdownMenuItem
                    key={tier.id}
                    // Named even when it is the default: a start naming no tier
                    // is Auto's to decide on a profile that routes.
                    onSelect={() => onSend(profile.id, tier.id)}
                    data-testid={`send-as-thread-${profile.id}-${tier.id}`}
                  >
                    <span>{tier.label}</span>
                    {tier.id === profile.defaultTierId && (
                      <span className="ml-auto text-xs text-muted-foreground">Default</span>
                    )}
                  </DropdownMenuItem>
                ))}
                {profile.presets.length > 0 && (
                  <>
                    {profile.tiers.length > 0 && <DropdownMenuSeparator />}
                    <DropdownMenuLabel className="text-xs font-normal text-muted-foreground">
                      Specific model
                    </DropdownMenuLabel>
                    {profile.presets.map((preset) => (
                      <DropdownMenuItem
                        key={preset.id}
                        onSelect={() => onSend(profile.id, preset.id)}
                        data-testid={`send-as-thread-${profile.id}-${preset.id}`}
                      >
                        {preset.label}
                      </DropdownMenuItem>
                    ))}
                  </>
                )}
              </DropdownMenuSubContent>
            </DropdownMenuSub>
          ) : (
            <DropdownMenuItem
              key={profile.id}
              onSelect={() => onSend(profile.id)}
              data-testid={`send-as-thread-${profile.id}`}
            >
              {profile.label}
            </DropdownMenuItem>
          )
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  );
};

interface ComposerActionProps {
  steering: boolean;
  onSteer: () => void;
}

const ComposerAction: React.FC<ComposerActionProps> = ({ steering, onSteer }) => {
  // A send waits as the composer's submission while its attachments upload.
  // Sending is also refused while the open conversation's history loads.
  const conversationLoading = (useChatControls()?.conversationLoadStatus ?? null) !== null;
  const isSending = useAuiState((s) => s.composer.submission !== undefined);
  // While running, the single action button steers when there's text to send
  // and stops the turn when the composer is empty.
  const hasText = useAuiState((s) => s.composer.text.trim().length > 0);

  return (
    <>
      <ThreadPrimitive.If running={false}>
        <ComposerPrimitive.Send asChild>
          {/* @ts-expect-error - TooltipIconButton JSX component */}
          <TooltipIconButton
            tooltip={isSending ? 'Sending...' : 'Send message'}
            aria-label="Send message"
            variant="default"
            side="top"
            className="h-11 w-11 shrink-0 rounded-full"
            data-testid="send-button"
            disabled={isSending || conversationLoading}
          >
            {isSending ? (
              <Loader2Icon size={16} className="animate-spin" />
            ) : (
              <ArrowUpIcon size={16} />
            )}
          </TooltipIconButton>
        </ComposerPrimitive.Send>
      </ThreadPrimitive.If>
      <ThreadPrimitive.If running>
        {hasText ? (
          /* @ts-expect-error - TooltipIconButton JSX component */
          <TooltipIconButton
            type="button"
            tooltip="Steer the assistant"
            variant="default"
            side="top"
            className="h-11 w-11 shrink-0 rounded-full"
            data-testid="steer-button"
            disabled={steering}
            onClick={onSteer}
          >
            {steering ? (
              <Loader2Icon size={16} className="animate-spin" />
            ) : (
              <ArrowUpIcon size={16} />
            )}
          </TooltipIconButton>
        ) : (
          <ComposerPrimitive.Cancel asChild>
            {/* @ts-expect-error - TooltipIconButton JSX component */}
            <TooltipIconButton
              tooltip="Stop generating"
              variant="default"
              side="top"
              className="h-11 w-11 shrink-0 rounded-full"
              data-testid="stop-button"
            >
              <SquareIcon size={14} />
            </TooltipIconButton>
          </ComposerPrimitive.Cancel>
        )}
      </ThreadPrimitive.If>
    </>
  );
};

const UserMessage: React.FC = () => {
  const message = useAuiState((s) => s.message);
  const hasVisibleContent =
    Array.isArray(message?.content) &&
    message.content.some((part) => {
      if (!part || typeof part !== 'object') {
        return false;
      }
      if (part.type !== 'text') {
        return true;
      }
      return typeof part.text === 'string' && part.text.trim().length > 0;
    });
  const hasAttachments = Array.isArray(message?.attachments) && message.attachments.length > 0;
  return (
    <MessagePrimitive.Root
      className="px-4 py-2 md:px-6 animate-in slide-in-from-bottom-2 duration-200 group"
      data-testid="user-message"
    >
      <div className="max-w-3xl mx-auto relative">
        <UserMessageAttachments />
        {(hasVisibleContent || !hasAttachments) && (
          <div className="flex items-end gap-2.5 justify-end min-w-0">
            <div
              className="max-w-full md:max-w-[75%] min-w-0 px-4 py-2.5 bg-primary text-primary-foreground rounded-2xl rounded-br-md shadow-xs overflow-x-auto"
              data-testid="user-message-content"
            >
              <MessagePrimitive.Parts />
            </div>
          </div>
        )}
      </div>
    </MessagePrimitive.Root>
  );
};

const EditComposer: React.FC = () => {
  return (
    <Card className="p-4 m-2">
      <ComposerPrimitive.Root className="space-y-3">
        <ComposerPrimitive.Input
          className="w-full p-3 border rounded-lg bg-background min-h-[60px] resize-y focus:outline-hidden focus:ring-2 focus:ring-ring focus:border-transparent"
          autoFocus
        />
        <div className="flex gap-2 justify-end">
          <ComposerPrimitive.Cancel asChild>
            <Button variant="outline" size="sm">
              Cancel
            </Button>
          </ComposerPrimitive.Cancel>
          <ComposerPrimitive.Send asChild>
            <Button size="sm">Save</Button>
          </ComposerPrimitive.Send>
        </div>
      </ComposerPrimitive.Root>
    </Card>
  );
};

export function hasCopyableAssistantContent(content: unknown): boolean {
  if (typeof content === 'string') {
    return content.trim().length > 0 && content !== LOADING_MARKER;
  }

  if (!Array.isArray(content)) {
    return false;
  }

  return content.some((part: unknown) => {
    if (typeof part !== 'object' || part === null) {
      return false;
    }

    const typedPart = part as Record<string, unknown>;
    return (
      typedPart.type === 'text' &&
      typeof typedPart.text === 'string' &&
      typedPart.text.trim().length > 0 &&
      typedPart.text !== LOADING_MARKER
    );
  });
}

/**
 * Whether a message's text content is solely the backend's plain-text fallback
 * for an AskUserQuestion card (persisted terminal row with no tool calls) and
 * should therefore be hidden when the interactive card is rendered.
 *
 * Live-streamed messages (which lack a persisted `internal_id`) accumulate the
 * assistant's preceding prose and tool calls before `user_question_request`
 * arrives and never receive the fallback text over SSE, so their content must
 * stay visible above the card.
 */
export function shouldSuppressQuestionFallbackContent(
  hasResolvedQuestion: boolean,
  internalId: number | undefined,
  content: unknown
): boolean {
  if (!hasResolvedQuestion || internalId === undefined) {
    return false;
  }
  if (
    Array.isArray(content) &&
    content.some((part) => typeof part === 'object' && part !== null && part.type === 'tool-call')
  ) {
    return false;
  }
  return true;
}

const AssistantMessage: React.FC = () => {
  const message = useAuiState((s) => s.message);
  const { profilesById, tierLabels, error } = useProfiles();

  // Check if message is loading by checking for our special marker
  // The assistant-ui library might not pass through our custom isLoading property
  const isLoading =
    Array.isArray(message?.content) &&
    message.content.length > 0 &&
    message.content[0]?.text === LOADING_MARKER;

  // Which profile answered and what served the turn. assistant-ui reconstructs
  // each message from the fields it knows, so ours arrive in metadata.custom.
  const custom = (message?.metadata?.custom ?? {}) as {
    processing_profile_id?: string;
    reasoning_info?: MessageReasoningInfo;
    echoed_from_thread?: string;
    moved_to_thread?: string;
    started_thread?: string;
    review_rejection?: ReviewRejectionNotice;
    internal_id?: number;
    has_own_attachments?: boolean;
    turn_id?: string;
    feedback?: TurnRating;
    unrateable?: boolean;
    suggested_responses?: string[];
    user_question_id?: string;
    user_question?: UserQuestion;
  };
  const isLastMessage = useAuiState((s) => s.message.isLast);
  const isThreadRunning = useAuiState((s) => s.thread.isRunning);
  const userQuestionCtx = useUserQuestionContext();
  const resolvedQuestion =
    (custom.user_question_id
      ? userQuestionCtx?.questionsById.get(custom.user_question_id)
      : undefined) ?? custom.user_question;
  if (custom.moved_to_thread) {
    return <MovedTurnMarker threadConversationId={custom.moved_to_thread} />;
  }
  if (custom.started_thread) {
    return <StartedThreadMarker threadConversationId={custom.started_thread} />;
  }
  if (custom.review_rejection) {
    return <ReviewRejectionCard notice={custom.review_rejection} />;
  }
  // An echo of a thread's outcome is attributed to the thread rather than to
  // the Home profile and turn its copy was stored under.
  const echoedFromThread = custom.echoed_from_thread;
  const profileId = echoedFromThread ? undefined : custom.processing_profile_id;
  const profile = profileId ? profilesById[profileId] : null;
  const reasoningInfo = echoedFromThread ? undefined : custom.reasoning_info;
  const tierId = reasoningInfo?.model_tier;
  // A live experiment's arm stays hidden so the user's rating is blind.
  const isExperiment = reasoningInfo?.model_tier_source === 'experiment';
  // The label comes from the configured tiers; an id with no configured label
  // (a tier removed since the turn ran) still names what served the turn.
  const tierLabel = isExperiment ? 'Experiment' : tierId ? (tierLabels[tierId] ?? tierId) : null;
  const hasCopyableContent = hasCopyableAssistantContent(message?.content);
  const showLoadingDots = isLoading && !resolvedQuestion;
  const suppressFallbackContent = shouldSuppressQuestionFallbackContent(
    Boolean(resolvedQuestion),
    custom.internal_id,
    message?.content
  );
  const hasVisibleMessageContent = Array.isArray(message?.content)
    ? message.content.some(
        (part) => part.type !== 'text' || (Boolean(part.text) && part.text !== LOADING_MARKER)
      )
    : typeof message?.content === 'string'
      ? Boolean(message.content) && message.content !== LOADING_MARKER
      : Boolean(message?.content);

  return (
    <MessagePrimitive.Root
      className="px-4 py-2 md:px-6 animate-in slide-in-from-bottom-2 duration-200 group"
      data-testid="assistant-message"
      data-echoed-from-thread={echoedFromThread}
    >
      <div className="max-w-3xl mx-auto relative">
        <div className="flex items-start gap-2.5">
          <Avatar className="h-8 w-8 shrink-0 mt-0.5">
            <AvatarFallback className="bg-primary/10 border border-primary/20">
              <BotIcon size={16} className="text-primary" />
            </AvatarFallback>
          </Avatar>
          <div
            className={
              echoedFromThread
                ? 'flex-1 min-w-0 rounded-r-lg border-l-2 border-emerald-500/60 bg-muted/30 py-1.5 pl-3 pr-2'
                : 'flex-1 min-w-0'
            }
          >
            {echoedFromThread && <ThreadEchoHeader threadConversationId={echoedFromThread} />}
            {profile && (
              <Badge
                variant="secondary"
                className="text-[10px] px-1.5 py-0 mb-1 font-normal"
                title={`Generated by ${profile.description}`}
              >
                {profile.description}
              </Badge>
            )}
            {profileId && !profile && !error && (
              <Badge
                variant="outline"
                className="text-[10px] px-1.5 py-0 mb-1 opacity-50"
                title="Profile information loading..."
              >
                Loading...
              </Badge>
            )}
            {profileId && !profile && error && (
              <Badge
                variant="destructive"
                className="text-[10px] px-1.5 py-0 mb-1 opacity-70"
                title={`Profile unavailable: ${error}`}
              >
                Profile Error
              </Badge>
            )}
            {tierLabel && (
              <Badge
                variant="secondary"
                className="text-[10px] px-1.5 py-0 mb-1 ml-1 font-normal"
                data-testid="model-tier-badge"
                title={
                  isExperiment
                    ? 'Part of a model comparison; which model answered is hidden'
                    : reasoningInfo?.model
                      ? `${tierLabel} · ${reasoningInfo.model}`
                      : `${tierLabel}`
                }
              >
                {tierLabel}
                {reasoningInfo?.model_tier_source === 'user' && (
                  <span className="ml-1 opacity-60">chosen</span>
                )}
              </Badge>
            )}
            <div className="relative">
              <div className="prose-sm overflow-x-auto" data-testid="assistant-message-content">
                {showLoadingDots ? (
                  <div className="flex items-center gap-1.5 py-2">
                    <div className="w-1.5 h-1.5 bg-primary/40 rounded-full animate-bounce [animation-delay:-0.32s]"></div>
                    <div className="w-1.5 h-1.5 bg-primary/40 rounded-full animate-bounce [animation-delay:-0.16s]"></div>
                    <div className="w-1.5 h-1.5 bg-primary/40 rounded-full animate-bounce"></div>
                  </div>
                ) : (
                  <>
                    {!suppressFallbackContent &&
                      (hasVisibleMessageContent ? (
                        Array.isArray(message.content) ? (
                          // @ts-expect-error - assistant-ui tool type mismatch
                          <MessagePrimitive.Parts components={messageContentComponents} />
                        ) : typeof message.content === 'string' ? (
                          <MarkdownText text={message.content} />
                        ) : (
                          <MarkdownText text={String(message.content)} />
                        )
                      ) : resolvedQuestion ? null : (
                        <div className="text-muted-foreground italic">No content</div>
                      ))}
                    {resolvedQuestion && <AskUserQuestionCard question={resolvedQuestion} />}
                  </>
                )}
              </div>
              {!isLoading &&
                isLastMessage &&
                !isThreadRunning &&
                Array.isArray(custom.suggested_responses) &&
                custom.suggested_responses.length > 0 && (
                  <SuggestedResponseChips
                    suggestions={custom.suggested_responses}
                    anchorMessageId={custom.internal_id}
                  />
                )}
              {/* Images the assistant attached, shown inline rather than only
                  behind the collapsed attachments tool group. */}
              <AssistantResponseImages />
              <AssistantActionBar
                internalId={custom.internal_id}
                turnId={custom.turn_id}
                isEcho={Boolean(echoedFromThread)}
                feedback={custom.feedback}
                unrateable={Boolean(custom.unrateable)}
                canCopy={hasCopyableContent}
                canShare={hasCopyableContent || Boolean(custom.has_own_attachments)}
                servedBy={
                  reasoningInfo
                    ? {
                        reasoningInfo,
                        profileLabel: profile?.description ?? profileId,
                        tierLabels,
                      }
                    : undefined
                }
              />
            </div>
          </div>
        </div>
      </div>
    </MessagePrimitive.Root>
  );
};

/** Where a Home turn the user moved went: a link to the thread that holds it now. */
const MovedTurnMarker: React.FC<{ threadConversationId: string }> = ({ threadConversationId }) => {
  const threads = useThreadsContext();
  const thread = threads?.threadsByConversationId.get(threadConversationId);
  const displayTitle = thread ? threadDisplayTitle(thread) : null;
  const label = displayTitle ? (
    <>
      Moved to <span className="font-medium text-foreground/90">{displayTitle}</span>
    </>
  ) : (
    'Moved to a thread'
  );
  return (
    <MessagePrimitive.Root
      className="px-4 py-1 md:px-6"
      data-testid="moved-turn-marker"
      data-moved-to-thread={threadConversationId}
    >
      <div className="max-w-3xl mx-auto flex justify-center">
        {threads ? (
          <button
            type="button"
            onClick={() => threads.openConversation(threadConversationId)}
            className="flex min-w-0 items-center gap-1.5 rounded-full border border-dashed border-border/70 px-3 py-1 text-xs text-muted-foreground hover:text-foreground focus:outline-hidden focus-visible:ring-2 focus-visible:ring-ring"
            aria-label={
              displayTitle ? `Open thread: ${displayTitle}` : 'Open the thread it moved to'
            }
            data-testid="moved-turn-link"
          >
            <FolderInputIcon size={12} className="shrink-0" aria-hidden="true" />
            <span className="min-w-0 truncate">{label}</span>
            <ChevronRightIcon size={12} className="shrink-0" aria-hidden="true" />
          </button>
        ) : (
          <span className="text-xs text-muted-foreground">{label}</span>
        )}
      </div>
    </MessagePrimitive.Root>
  );
};

interface ServedBy {
  reasoningInfo: MessageReasoningInfo;
  profileLabel?: string;
  tierLabels: Record<string, string>;
}

const TIER_SOURCE_LABELS: Record<string, string> = {
  user: 'chosen by you',
  model: 'chosen by the assistant',
  auto: 'chosen by Auto',
  experiment: 'assigned by an experiment',
  default: 'profile default',
};

/** What served a reply, spelled out: the profile, tier, model and any experiment arm. */
const ServedByDetails: React.FC<{ servedBy: ServedBy }> = ({ servedBy }) => {
  const { reasoningInfo: info, profileLabel, tierLabels } = servedBy;
  const tierName = (tier: string) => tierLabels[tier] ?? tier;
  const model = info.resolved_model ?? info.model;
  const source = info.model_tier_source ? TIER_SOURCE_LABELS[info.model_tier_source] : undefined;
  const rows: [string, string][] = [];
  if (profileLabel) {
    rows.push(['Profile', profileLabel]);
  }
  if (info.model_tier) {
    rows.push([
      'Intelligence',
      source ? `${tierName(info.model_tier)} (${source})` : tierName(info.model_tier),
    ]);
  }
  if (info.model_tier_requested && info.model_tier_requested !== info.model_tier) {
    rows.push(['Requested', tierName(info.model_tier_requested)]);
  }
  if (model) {
    rows.push(['Model', info.provider ? `${model} via ${info.provider}` : model]);
  }
  if (info.experiment_id) {
    rows.push(['Experiment', info.experiment_id]);
    if (info.experiment_arm) {
      rows.push(['Arm', tierName(info.experiment_arm)]);
    }
  }
  return (
    <dl
      className="mt-2 grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 rounded-md border border-border/60 bg-muted/30 px-3 py-2 text-xs"
      data-testid="served-by-details"
    >
      {rows.length === 0 ? (
        <dd className="col-span-2 text-muted-foreground">No model details were recorded.</dd>
      ) : (
        rows.map(([label, value]) => (
          <React.Fragment key={label}>
            <dt className="text-muted-foreground">{label}</dt>
            <dd className="min-w-0 break-words">{value}</dd>
          </React.Fragment>
        ))
      )}
    </dl>
  );
};

/** A thread the user started from Home: its card, where it was started. */
const StartedThreadMarker: React.FC<{ threadConversationId: string }> = ({
  threadConversationId,
}) => {
  const thread = useThreadsContext()?.threadsByConversationId.get(threadConversationId);
  if (!thread) {
    return null;
  }
  return (
    <MessagePrimitive.Root className="px-4 py-1 md:px-6" data-testid="started-thread-marker">
      <div className="max-w-3xl mx-auto">
        {thread.one_shot ? <QuickAnswerCard thread={thread} /> : <ThreadCard thread={thread} />}
      </div>
    </MessagePrimitive.Root>
  );
};

const reviewRejectionHeadline = (notice: ReviewRejectionNotice): string =>
  notice.stage === 'admission'
    ? `Script review didn’t approve “${notice.automation_name}” when it was saved`
    : `Script review stopped “${notice.automation_name}” from running`;

/** Script review would not vouch for an automation: why, and where to review it. */
const ReviewRejectionCard: React.FC<{ notice: ReviewRejectionNotice }> = ({ notice }) => (
  <MessagePrimitive.Root className="px-4 py-1 md:px-6" data-testid="review-rejection-card">
    <div className="max-w-3xl mx-auto">
      <Card className="border-destructive/40 bg-destructive/5 p-4 gap-2">
        <div className="flex items-start gap-2">
          <ShieldAlertIcon className="mt-0.5 size-4 shrink-0 text-destructive" aria-hidden />
          <div className="min-w-0 space-y-1">
            <p className="text-sm font-medium break-words">{reviewRejectionHeadline(notice)}</p>
            {notice.reason && (
              <p className="text-xs text-muted-foreground break-words">{notice.reason}</p>
            )}
          </div>
        </div>
        {notice.artifacts.length > 0 ? (
          <div className="flex flex-wrap gap-2 pl-6">
            {notice.artifacts.map((artifact) => (
              <Button key={`${artifact.kind}:${artifact.id}`} variant="outline" size="sm" asChild>
                <Link to={artifact.review_url}>Review “{artifact.name}”</Link>
              </Button>
            ))}
          </div>
        ) : (
          <p className="pl-6 text-xs text-muted-foreground">
            Nothing here can be reviewed, so it will not run as it is.
          </p>
        )}
      </Card>
    </div>
  </MessagePrimitive.Root>
);

const AssistantActionBar: React.FC<{
  internalId?: number;
  turnId?: string;
  isEcho: boolean;
  feedback?: TurnRating;
  unrateable: boolean;
  canCopy: boolean;
  /** Text to read or an attachment of its own, unlike a turn's tool-only step. */
  canShare: boolean;
  servedBy?: ServedBy;
}> = ({ internalId, turnId, isEcho, feedback, unrateable, canCopy, canShare, servedBy }) => {
  const aui = useAui();
  const homeActions = useHomeTurnActions();
  const turnFeedback = useTurnFeedback();
  // An echo's turn belongs to the thread it came from; it is rated there.
  const canRate = turnFeedback !== null && turnId !== undefined && !isEcho && !unrateable;
  const [askingWhy, setAskingWhy] = useState(false);
  const [feedbackComment, setFeedbackComment] = useState('');
  const [feedbackError, setFeedbackError] = useState(false);
  const [showServedBy, setShowServedBy] = useState(false);
  // An experiment reply stays blind until it is rated, so the reveal cannot
  // bias the rating. A reply that cannot be rated has nothing to protect.
  const canReveal =
    servedBy !== undefined &&
    !isEcho &&
    (servedBy.reasoningInfo.model_tier_source !== 'experiment' ||
      !canRate ||
      feedback !== undefined);
  const servedByShown = showServedBy && canReveal;

  // A slower earlier request must not reopen or close the form after a newer
  // press has settled what the user sees.
  const rateRequestRef = useRef(0);
  const rate = async (
    rating: TurnRating | null,
    comment?: string
  ): Promise<'saved' | 'failed' | 'superseded'> => {
    if (!turnFeedback || !turnId) {
      return 'failed';
    }
    const request = ++rateRequestRef.current;
    setFeedbackError(false);
    try {
      await turnFeedback.rate(turnId, rating, comment);
    } catch {
      if (request !== rateRequestRef.current) {
        return 'superseded';
      }
      setFeedbackError(true);
      return 'failed';
    }
    return request === rateRequestRef.current ? 'saved' : 'superseded';
  };

  const toggleRating = async (rating: TurnRating) => {
    if (feedback === rating) {
      setAskingWhy(false);
      await rate(null);
      return;
    }
    const outcome = await rate(rating);
    if (outcome === 'superseded') {
      return;
    }
    setAskingWhy(outcome === 'saved' && rating === 'down');
    setFeedbackComment('');
  };

  const sendFeedbackComment = async () => {
    if ((await rate('down', feedbackComment.trim())) === 'saved') {
      setAskingWhy(false);
    }
  };
  // Only an exchange the user started moves; an echo stays in Home.
  const canMove = homeActions !== null && !isEcho && homeActions.turnHasUserMessage(turnId);
  const target = () => ({
    internalId,
    turnId,
    quote: aui.message().getCopyText(),
  });
  const [copied, setCopied] = useState(false);
  const [copyError, setCopyError] = useState(false);

  useEffect(() => {
    if (!copied) {
      return;
    }
    const timer = window.setTimeout(() => setCopied(false), 3000);
    return () => window.clearTimeout(timer);
  }, [copied]);

  const copyResponse = async () => {
    setCopied(false);
    setCopyError(false);
    const text = aui.message().getCopyText();
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      setCopyError(true);
      return;
    }
    setCopied(true);
  };

  // A reply of only images or tool results has nothing to copy but can still
  // be rated.
  if (!canCopy && !canRate && !canReveal && !(homeActions && canShare)) {
    return null;
  }

  return (
    <>
      {copyError && (
        <p role="alert" className="mt-2 text-sm text-destructive">
          Couldn't copy response. Select the text and copy it manually.
        </p>
      )}
      {feedbackError && (
        <p role="alert" className="mt-2 text-sm text-destructive">
          Couldn't save your feedback. Try again.
        </p>
      )}
      {askingWhy && (
        <form
          className="mt-2 flex items-center gap-2"
          data-testid="feedback-comment-form"
          onSubmit={(event) => {
            event.preventDefault();
            void sendFeedbackComment();
          }}
        >
          <input
            type="text"
            value={feedbackComment}
            onChange={(event) => setFeedbackComment(event.target.value)}
            placeholder="What was wrong? (optional)"
            aria-label="What was wrong with this response"
            maxLength={2000}
            className="h-8 min-w-0 flex-1 rounded-md border border-input bg-background px-2 text-sm focus:outline-hidden focus-visible:ring-2 focus-visible:ring-ring"
          />
          <Button type="submit" size="sm" variant="secondary" className="h-8">
            Send
          </Button>
          <Button
            type="button"
            size="sm"
            variant="ghost"
            className="h-8"
            onClick={() => setAskingWhy(false)}
          >
            Skip
          </Button>
        </form>
      )}
      {servedByShown && servedBy && <ServedByDetails servedBy={servedBy} />}
      <span role="status" className="sr-only">
        {copied ? 'Response copied to clipboard.' : ''}
      </span>
      {/* CSS hiding keeps older replies in the Tab order; primitive autohide unmounts them. */}
      <ActionBarPrimitive.Root
        hideWhenRunning
        autohide="never"
        data-testid="assistant-action-bar"
        className="absolute left-0 top-full z-10 mt-1 flex items-center gap-1 rounded-lg border border-border/50 bg-background/95 p-1 opacity-0 shadow-xs backdrop-blur-sm pointer-events-none transition-opacity duration-200 group-hover:opacity-100 group-hover:pointer-events-auto focus-within:opacity-100 focus-within:pointer-events-auto"
      >
        {canCopy && (
          <>
            {/* @ts-expect-error - TooltipIconButton JSX component */}
            <TooltipIconButton
              tooltip={copied ? 'Copied' : 'Copy'}
              aria-label="Copy response"
              size="icon"
              variant="ghost"
              className="h-7 w-7 rounded-lg"
              onClick={copyResponse}
            >
              {copied ? (
                <CheckIcon size={12} aria-hidden="true" />
              ) : (
                <CopyIcon size={12} aria-hidden="true" />
              )}
            </TooltipIconButton>
          </>
        )}
        {canRate && (
          <>
            {/* @ts-expect-error - TooltipIconButton JSX component */}
            <TooltipIconButton
              tooltip={feedback === 'up' ? 'Rated good' : 'Good response'}
              aria-label="Good response"
              aria-pressed={feedback === 'up'}
              size="icon"
              variant="ghost"
              className={`h-7 w-7 rounded-lg ${feedback === 'up' ? 'text-primary' : ''}`}
              onClick={() => void toggleRating('up')}
              data-testid="feedback-up"
            >
              <ThumbsUpIcon
                size={12}
                aria-hidden="true"
                fill={feedback === 'up' ? 'currentColor' : 'none'}
              />
            </TooltipIconButton>
            {/* @ts-expect-error - TooltipIconButton JSX component */}
            <TooltipIconButton
              tooltip={feedback === 'down' ? 'Rated bad' : 'Bad response'}
              aria-label="Bad response"
              aria-pressed={feedback === 'down'}
              size="icon"
              variant="ghost"
              className={`h-7 w-7 rounded-lg ${feedback === 'down' ? 'text-destructive' : ''}`}
              onClick={() => void toggleRating('down')}
              data-testid="feedback-down"
            >
              <ThumbsDownIcon
                size={12}
                aria-hidden="true"
                fill={feedback === 'down' ? 'currentColor' : 'none'}
              />
            </TooltipIconButton>
          </>
        )}
        {canReveal && (
          /* @ts-expect-error - TooltipIconButton JSX component */
          <TooltipIconButton
            tooltip={servedByShown ? 'Hide model details' : 'Which model answered?'}
            aria-label="Which model answered"
            aria-expanded={servedByShown}
            size="icon"
            variant="ghost"
            className={`h-7 w-7 rounded-lg ${servedByShown ? 'text-primary' : ''}`}
            onClick={() => setShowServedBy((shown) => !shown)}
            data-testid="reveal-served-by"
          >
            {servedByShown ? (
              <EyeOffIcon size={12} aria-hidden="true" />
            ) : (
              <EyeIcon size={12} aria-hidden="true" />
            )}
          </TooltipIconButton>
        )}
        {homeActions && (internalId !== undefined || turnId) && (
          <>
            {/* @ts-expect-error - TooltipIconButton JSX component */}
            <TooltipIconButton
              tooltip="Continue in a thread"
              aria-label="Continue in a thread"
              size="icon"
              variant="ghost"
              className="h-7 w-7 rounded-lg"
              onClick={() => homeActions.continueInThread(target())}
              data-testid="continue-in-thread"
            >
              <GitBranchPlusIcon size={12} aria-hidden="true" />
            </TooltipIconButton>
            {canMove && (
              /* @ts-expect-error - TooltipIconButton JSX component */
              <TooltipIconButton
                tooltip="Move to thread…"
                aria-label="Move to thread"
                size="icon"
                variant="ghost"
                className="h-7 w-7 rounded-lg"
                onClick={() => homeActions.moveToThread(target())}
                data-testid="move-to-thread"
              >
                <FolderInputIcon size={12} aria-hidden="true" />
              </TooltipIconButton>
            )}
            {canShare && (
              /* @ts-expect-error - TooltipIconButton JSX component */
              <TooltipIconButton
                tooltip="Share message"
                aria-label="Share message"
                size="icon"
                variant="ghost"
                className="h-7 w-7 rounded-lg"
                onClick={() => homeActions.shareMessage(target())}
                data-testid="share-message"
              >
                <Share2Icon size={12} aria-hidden="true" />
              </TooltipIconButton>
            )}
          </>
        )}
      </ActionBarPrimitive.Root>
    </>
  );
};
