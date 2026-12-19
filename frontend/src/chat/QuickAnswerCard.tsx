import { AlertCircleIcon, ChevronRightIcon, ReplyIcon } from 'lucide-react';
import React, { useContext, useEffect, useRef, useState } from 'react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { useChatControls } from './chatControls';
import { ChatShellContext } from './chatShell';
import { MarkdownText } from './MarkdownText';
import { getProfileDisplayName } from './profileNames';
import { markConversationRead } from './threadsApi';
import { useThreadsContext } from './threadsContext';
import { type ThreadSummary, threadDisplayTitle } from './types';

/**
 * A question asked from Home that is still one exchange: the question, then
 * the answer once there is one, with Reply to follow it up from Home and Open
 * to go to its thread. The thread's card takes its place once the server says
 * it has grown.
 */
export const QuickAnswerCard: React.FC<{ thread: ThreadSummary }> = ({ thread }) => {
  const threads = useThreadsContext();
  const controls = useChatControls();
  const shell = useContext(ChatShellContext);
  const isWorking = thread.state === 'working';
  const isFailed = thread.state === 'failed';
  const answer = thread.preview_role === 'assistant' ? thread.preview : null;
  const question = thread.question ?? thread.title;
  const isReplyTarget =
    controls?.sendAsThread?.replyTarget?.conversation_id === thread.conversation_id;
  const unread = thread.unread_count ?? 0;

  // The answer is read once it is on screen, so the thread doesn't wait on the
  // user for something they have seen, and an answer scrolled out of view
  // keeps its unread count.
  const cardRef = useRef<HTMLDivElement>(null);
  const [onScreen, setOnScreen] = useState(false);
  useEffect(() => {
    const element = cardRef.current;
    if (!element || typeof IntersectionObserver === 'undefined') {
      setOnScreen(true);
      return undefined;
    }
    const observer = new IntersectionObserver((entries) => {
      setOnScreen(entries.some((entry) => entry.isIntersecting));
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  const updateHomeThread = shell?.updateHomeThread;
  useEffect(() => {
    if (isWorking || unread === 0 || !onScreen || !updateHomeThread) {
      return;
    }
    let cancelled = false;
    void markConversationRead(thread.conversation_id)
      .then((remaining) => {
        if (!cancelled) {
          updateHomeThread(thread.conversation_id, { unread_count: remaining });
        }
      })
      .catch((error) => console.warn('Marking a Home answer read failed:', error));
    return () => {
      cancelled = true;
    };
  }, [isWorking, unread, onScreen, thread.conversation_id, updateHomeThread]);

  const reply = () => {
    controls?.sendAsThread?.startReply(thread);
    document.querySelector<HTMLTextAreaElement>('[data-testid="chat-input"]')?.focus();
  };

  return (
    <div
      ref={cardRef}
      className="my-1 flex flex-col gap-2"
      data-testid="quick-answer"
      data-thread-state={thread.state}
      data-conversation-id={thread.conversation_id}
    >
      <div className="flex justify-end">
        <div
          className="max-w-[85%] whitespace-pre-wrap break-words rounded-2xl bg-primary px-4 py-2 text-sm text-primary-foreground"
          data-testid="quick-answer-question"
        >
          {question}
        </div>
      </div>
      <div
        className={
          isReplyTarget
            ? 'rounded-xl border border-primary/50 bg-primary/5 px-4 py-3'
            : 'rounded-xl border border-border/60 bg-background px-4 py-3'
        }
      >
        <div className="mb-1 flex items-center gap-2">
          <Badge variant="secondary" className="text-[10px] font-normal">
            {getProfileDisplayName(thread.profile_id)}
          </Badge>
        </div>
        {isWorking ? (
          <div
            className="flex items-center gap-2 py-1 text-sm text-muted-foreground"
            role="status"
            data-testid="quick-answer-running"
          >
            <span className="flex items-center gap-1" aria-hidden="true">
              <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-primary/40 [animation-delay:-0.32s]" />
              <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-primary/40 [animation-delay:-0.16s]" />
              <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-primary/40" />
            </span>
            Working on it…
          </div>
        ) : isFailed ? (
          <p
            className="flex items-center gap-1.5 text-sm text-destructive"
            data-testid="quick-answer-failed"
          >
            <AlertCircleIcon size={14} aria-hidden="true" />
            This couldn't be answered. Open it to see what happened.
          </p>
        ) : answer ? (
          <div className="prose-sm overflow-x-auto" data-testid="quick-answer-text">
            <MarkdownText text={answer} />
          </div>
        ) : (
          <p className="text-sm italic text-muted-foreground" data-testid="quick-answer-empty">
            No answer was written. Open it to see what was done.
          </p>
        )}
        <div className="mt-2 flex items-center justify-end gap-1">
          {controls?.sendAsThread && !isWorking && !isFailed && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-7 gap-1 px-2 text-xs"
              onClick={reply}
              aria-pressed={isReplyTarget}
              data-testid="quick-answer-reply"
            >
              <ReplyIcon size={12} aria-hidden="true" />
              Reply
            </Button>
          )}
          {threads && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-7 gap-1 px-2 text-xs"
              onClick={() => threads.openConversation(thread.conversation_id)}
              aria-label={`Open thread: ${threadDisplayTitle(thread)}`}
              data-testid="quick-answer-open"
            >
              Open
              <ChevronRightIcon size={12} aria-hidden="true" />
            </Button>
          )}
        </div>
      </div>
    </div>
  );
};
