import type React from 'react';
import { useState } from 'react';
import { useUserQuestionContext } from './UserQuestionContext';

interface SuggestedResponseChipsProps {
  suggestions: string[];
  anchorMessageId?: number;
  disabled?: boolean;
}

/**
 * One-tap follow-up reply chips rendered beneath the latest assistant message.
 */
export const SuggestedResponseChips: React.FC<SuggestedResponseChipsProps> = ({
  suggestions,
  anchorMessageId,
  disabled = false,
}) => {
  const ctx = useUserQuestionContext();
  const [sendingIndex, setSendingIndex] = useState<number | null>(null);

  if (!suggestions.length || !ctx) {
    return null;
  }

  const handleClick = async (text: string, index: number) => {
    if (disabled || sendingIndex !== null) {
      return;
    }
    setSendingIndex(index);
    try {
      await ctx.sendSuggestedResponse(text, anchorMessageId);
    } finally {
      setSendingIndex(null);
    }
  };

  return (
    <div
      className="flex flex-wrap gap-1.5 mt-2.5"
      role="group"
      aria-label="Suggested responses"
      data-testid="suggested-response-chips"
    >
      {suggestions.map((label, index) => (
        <button
          key={`${index}-${label}`}
          type="button"
          disabled={disabled || sendingIndex !== null}
          onClick={() => void handleClick(label, index)}
          data-testid={`suggested-response-chip-${index}`}
          className="rounded-full border border-border/80 bg-muted/40 px-3 py-1 text-xs font-medium text-foreground/90 hover:border-primary/50 hover:bg-primary/10 hover:text-foreground transition-colors focus:outline-hidden focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50"
        >
          {label}
        </button>
      ))}
    </div>
  );
};
