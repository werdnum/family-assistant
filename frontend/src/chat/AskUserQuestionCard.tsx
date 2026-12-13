import { CheckCircle2Icon, HelpCircleIcon, Loader2Icon, SendIcon } from 'lucide-react';
import type React from 'react';
import { useState } from 'react';
import { Badge } from '../components/ui/badge';
import { Button } from '../components/ui/button';
import { Card } from '../components/ui/card';
import type { UserQuestion, UserQuestionItem } from './types';
import { useUserQuestionContext } from './UserQuestionContext';

interface AskUserQuestionCardProps {
  question: UserQuestion;
}

/**
 * Interactive card for structured AskUserQuestion prompts.
 *
 * - Single-question single-select: clicking an option submits immediately.
 * - Multi-select or multi-question: tracks selections per question and submits
 *   once via the Submit button.
 * - Answered/superseded/cancelled: renders a compact read-only summary.
 */
export const AskUserQuestionCard: React.FC<AskUserQuestionCardProps> = ({ question }) => {
  const ctx = useUserQuestionContext();
  const liveQuestion = ctx?.questionsById.get(question.request_id) ?? question;

  const isSingleQuickSelect =
    liveQuestion.questions.length === 1 && !liveQuestion.questions[0].multi_select;

  const [selectedByQ, setSelectedByQ] = useState<Record<string, string[]>>({});
  const [otherOpenByQ, setOtherOpenByQ] = useState<Record<string, boolean>>({});
  const [otherTextByQ, setOtherTextByQ] = useState<Record<string, string>>({});
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const isPending = liveQuestion.status === 'pending';

  const submitPayload = async (
    payload: Parameters<NonNullable<typeof ctx>['answerQuestion']>[1]
  ) => {
    if (!ctx || submitting) {
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      await ctx.answerQuestion(liveQuestion.request_id, payload);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to submit answer');
    } finally {
      setSubmitting(false);
    }
  };

  const handleOptionToggle = (item: UserQuestionItem, label: string, optionIndex: number) => {
    if (!isPending || submitting) {
      return;
    }
    if (isSingleQuickSelect) {
      void submitPayload({ option_index: optionIndex, interface: 'web' });
      return;
    }
    setSelectedByQ((prev) => {
      const existing = prev[item.id] ?? [];
      if (item.multi_select) {
        const next = existing.includes(label)
          ? existing.filter((value) => value !== label)
          : [...existing, label];
        return { ...prev, [item.id]: next };
      }
      return { ...prev, [item.id]: [label] };
    });
    if (!item.multi_select) {
      setOtherOpenByQ((prev) => ({ ...prev, [item.id]: false }));
      setOtherTextByQ((prev) => ({ ...prev, [item.id]: '' }));
    }
  };

  const handleSubmitForm = (e: React.FormEvent) => {
    e.preventDefault();
    if (!isPending || submitting) {
      return;
    }
    if (isSingleQuickSelect) {
      const q = liveQuestion.questions[0];
      const text = (otherTextByQ[q.id] ?? '').trim();
      if (!text) {
        return;
      }
      void submitPayload({ free_text: text, interface: 'web' });
      return;
    }

    const answers: Record<string, string[]> = {};
    for (const q of liveQuestion.questions) {
      const chosen = [...(selectedByQ[q.id] ?? [])];
      const custom = otherOpenByQ[q.id] ? (otherTextByQ[q.id] ?? '').trim() : '';
      if (custom) {
        if (q.multi_select) {
          chosen.push(custom);
        } else {
          chosen.splice(0, chosen.length, custom);
        }
      }
      if (chosen.length > 0) {
        answers[q.id] = chosen;
      }
    }
    if (Object.keys(answers).length !== liveQuestion.questions.length) {
      return;
    }
    void submitPayload({ answers, interface: 'web' });
  };

  const allQuestionsAnswered =
    liveQuestion.questions.length > 0 &&
    liveQuestion.questions.every((q) => {
      const chosen = selectedByQ[q.id] ?? [];
      const custom = otherOpenByQ[q.id] ? (otherTextByQ[q.id] ?? '').trim() : '';
      return chosen.length > 0 || custom.length > 0;
    });

  if (!isPending) {
    return (
      <Card
        className="my-2 border-border/70 bg-muted/25 p-3.5 gap-2"
        data-testid="ask-user-question-card"
        data-question-id={liveQuestion.request_id}
        data-question-status={liveQuestion.status}
      >
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
            <CheckCircle2Icon size={14} className="text-emerald-600 shrink-0" aria-hidden="true" />
            <span>{liveQuestion.title || liveQuestion.questions[0]?.question || 'Question'}</span>
          </div>
          <Badge variant="secondary" className="text-[10px] capitalize">
            {liveQuestion.status}
          </Badge>
        </div>
        {liveQuestion.answer_text && (
          <p
            className="text-sm text-foreground/90 whitespace-pre-wrap"
            data-testid="question-answer-summary"
          >
            {liveQuestion.answer_text}
          </p>
        )}
      </Card>
    );
  }

  return (
    <Card
      className="my-2 border-primary/25 bg-card p-4 gap-3 shadow-xs"
      data-testid="ask-user-question-card"
      data-question-id={liveQuestion.request_id}
      data-question-status="pending"
    >
      <div className="flex items-center gap-2">
        <HelpCircleIcon size={16} className="text-primary shrink-0" aria-hidden="true" />
        <span className="text-sm font-semibold text-foreground">
          {liveQuestion.title || 'Question'}
        </span>
      </div>

      <form onSubmit={handleSubmitForm} className="space-y-4">
        {liveQuestion.questions.map((item) => {
          const chosen = selectedByQ[item.id] ?? [];
          const otherOpen = Boolean(otherOpenByQ[item.id]);
          const otherText = otherTextByQ[item.id] ?? '';
          return (
            <div key={item.id} className="space-y-2" data-testid={`question-item-${item.id}`}>
              <div className="flex items-center gap-2 flex-wrap">
                {item.header && (
                  <Badge variant="outline" className="text-[10px] font-medium">
                    {item.header}
                  </Badge>
                )}
                {item.multi_select && (
                  <span className="text-[11px] text-muted-foreground">Select all that apply</span>
                )}
              </div>
              <p className="text-sm font-medium text-foreground">{item.question}</p>

              <div className="flex flex-wrap gap-2">
                {item.options.map((opt, optIdx) => {
                  const isSelected = chosen.includes(opt.label);
                  return (
                    <button
                      key={opt.label}
                      type="button"
                      disabled={submitting}
                      onClick={() => handleOptionToggle(item, opt.label, optIdx)}
                      data-testid={`question-option-${item.id}-${optIdx}`}
                      aria-pressed={isSelected}
                      className={`text-left rounded-xl border px-3 py-2 text-sm transition-colors focus:outline-hidden focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50 ${
                        isSelected
                          ? 'border-primary bg-primary/10 text-foreground'
                          : 'border-border/80 bg-background hover:border-primary/50 hover:bg-muted/40 text-foreground'
                      }`}
                    >
                      <div className="font-medium leading-snug">{opt.label}</div>
                      {opt.description && (
                        <div className="text-xs text-muted-foreground mt-0.5 leading-snug">
                          {opt.description}
                        </div>
                      )}
                    </button>
                  );
                })}

                {item.allow_other && !otherOpen && (
                  <button
                    type="button"
                    disabled={submitting}
                    onClick={() => {
                      setOtherOpenByQ((prev) => ({ ...prev, [item.id]: true }));
                      if (!item.multi_select) {
                        setSelectedByQ((prev) => ({ ...prev, [item.id]: [] }));
                      }
                    }}
                    data-testid={`question-other-toggle-${item.id}`}
                    className="rounded-xl border border-dashed border-border/80 px-3 py-2 text-sm text-muted-foreground hover:border-primary/50 hover:text-foreground transition-colors"
                  >
                    Other…
                  </button>
                )}
              </div>

              {item.allow_other && otherOpen && (
                <div className="flex items-center gap-2 pt-1">
                  <input
                    type="text"
                    value={otherText}
                    disabled={submitting}
                    onChange={(e) =>
                      setOtherTextByQ((prev) => ({ ...prev, [item.id]: e.target.value }))
                    }
                    placeholder="Type your answer…"
                    data-testid={`question-other-input-${item.id}`}
                    className="flex-1 rounded-lg border border-border bg-background px-3 py-1.5 text-sm focus:outline-hidden focus:ring-2 focus:ring-primary/30"
                  />
                  {isSingleQuickSelect && (
                    <Button
                      type="submit"
                      size="sm"
                      disabled={submitting || !otherText.trim()}
                      data-testid="question-submit-button"
                    >
                      {submitting ? (
                        <Loader2Icon size={14} className="animate-spin" />
                      ) : (
                        <SendIcon size={14} />
                      )}
                      <span className="ml-1">Send</span>
                    </Button>
                  )}
                </div>
              )}
            </div>
          );
        })}

        {!isSingleQuickSelect && (
          <div className="flex items-center justify-end pt-1">
            <Button
              type="submit"
              size="sm"
              disabled={submitting || !allQuestionsAnswered}
              data-testid="question-submit-button"
            >
              {submitting && <Loader2Icon size={14} className="animate-spin mr-1.5" />}
              Submit answers
            </Button>
          </div>
        )}

        {error && (
          <p className="text-xs text-destructive" role="alert" data-testid="question-error">
            {error}
          </p>
        )}
      </form>
    </Card>
  );
};
