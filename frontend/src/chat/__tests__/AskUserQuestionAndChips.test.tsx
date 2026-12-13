import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { AskUserQuestionCard } from '../AskUserQuestionCard';
import { SuggestedResponseChips } from '../SuggestedResponseChips';
import { shouldSuppressQuestionFallbackContent } from '../Thread';
import type { UserQuestion } from '../types';
import { UserQuestionProvider } from '../UserQuestionContext';

const makeSingleQuestion = (overrides: Partial<UserQuestion> = {}): UserQuestion => ({
  request_id: 'q_single_1',
  status: 'pending',
  conversation_id: 'conv_1',
  turn_id: 'turn_1',
  title: 'Pick a day',
  questions: [
    {
      id: 'day',
      header: 'Day',
      question: 'Which day works best?',
      options: [
        { label: 'Saturday', description: 'Morning' },
        { label: 'Sunday', description: 'Afternoon' },
      ],
      multi_select: false,
      allow_other: true,
    },
  ],
  created_at: '2026-12-13T00:00:00Z',
  updated_at: '2026-12-13T00:00:00Z',
  ...overrides,
});

describe('AskUserQuestionCard', () => {
  it('submits immediately on option click for single-question single-select', async () => {
    const user = userEvent.setup();
    const answerQuestion = vi.fn().mockResolvedValue(undefined);
    const question = makeSingleQuestion();

    render(
      <UserQuestionProvider
        value={{
          questionsById: new Map([[question.request_id, question]]),
          answerQuestion,
          sendSuggestedResponse: vi.fn(),
        }}
      >
        <AskUserQuestionCard question={question} />
      </UserQuestionProvider>
    );

    expect(screen.getByText('Which day works best?')).toBeInTheDocument();
    await user.click(screen.getByTestId('question-option-day-1'));

    await waitFor(() => {
      expect(answerQuestion).toHaveBeenCalledWith('q_single_1', {
        option_index: 1,
        interface: 'web',
      });
    });
  });

  it('supports free-text Other input on single-question prompts', async () => {
    const user = userEvent.setup();
    const answerQuestion = vi.fn().mockResolvedValue(undefined);
    const question = makeSingleQuestion();

    render(
      <UserQuestionProvider
        value={{
          questionsById: new Map([[question.request_id, question]]),
          answerQuestion,
          sendSuggestedResponse: vi.fn(),
        }}
      >
        <AskUserQuestionCard question={question} />
      </UserQuestionProvider>
    );

    await user.click(screen.getByTestId('question-other-toggle-day'));
    await user.type(screen.getByTestId('question-other-input-day'), 'Friday evening');
    await user.click(screen.getByTestId('question-submit-button'));

    await waitFor(() => {
      expect(answerQuestion).toHaveBeenCalledWith('q_single_1', {
        free_text: 'Friday evening',
        interface: 'web',
      });
    });
  });

  it('submits structured answers for multi-select questions', async () => {
    const user = userEvent.setup();
    const answerQuestion = vi.fn().mockResolvedValue(undefined);
    const question = makeSingleQuestion({
      request_id: 'q_multi_1',
      questions: [
        {
          id: 'channels',
          header: 'Notify via',
          question: 'Which channels should I notify?',
          options: [{ label: 'Email' }, { label: 'Calendar' }, { label: 'SMS' }],
          multi_select: true,
          allow_other: false,
        },
      ],
    });

    render(
      <UserQuestionProvider
        value={{
          questionsById: new Map([[question.request_id, question]]),
          answerQuestion,
          sendSuggestedResponse: vi.fn(),
        }}
      >
        <AskUserQuestionCard question={question} />
      </UserQuestionProvider>
    );

    const submitButton = screen.getByTestId('question-submit-button');
    expect(submitButton).toBeDisabled();

    await user.click(screen.getByTestId('question-option-channels-0'));
    await user.click(screen.getByTestId('question-option-channels-2'));
    expect(submitButton).toBeEnabled();

    await user.click(submitButton);
    await waitFor(() => {
      expect(answerQuestion).toHaveBeenCalledWith('q_multi_1', {
        answers: { channels: ['Email', 'SMS'] },
        interface: 'web',
      });
    });
  });

  it('renders a compact read-only summary once answered', () => {
    const answered = makeSingleQuestion({
      status: 'answered',
      answer_text: 'Sunday',
      answers: { day: ['Sunday'] },
    });

    render(
      <UserQuestionProvider
        value={{
          questionsById: new Map([[answered.request_id, answered]]),
          answerQuestion: vi.fn(),
          sendSuggestedResponse: vi.fn(),
        }}
      >
        <AskUserQuestionCard question={answered} />
      </UserQuestionProvider>
    );

    expect(screen.getByTestId('question-answer-summary')).toHaveTextContent('Sunday');
    expect(screen.queryByTestId('question-option-day-0')).not.toBeInTheDocument();
  });

  it('clears hidden Other text when switching back to a predefined option on multi-question single-select', async () => {
    const user = userEvent.setup();
    const answerQuestion = vi.fn().mockResolvedValue(undefined);
    const question = makeSingleQuestion({
      request_id: 'q_multi_q_1',
      questions: [
        {
          id: 'day',
          header: 'Day',
          question: 'Which day?',
          options: [{ label: 'Saturday' }, { label: 'Sunday' }],
          multi_select: false,
          allow_other: true,
        },
        {
          id: 'time',
          header: 'Time',
          question: 'Which time?',
          options: [{ label: 'Morning' }, { label: 'Evening' }],
          multi_select: false,
          allow_other: true,
        },
      ],
    });

    render(
      <UserQuestionProvider
        value={{
          questionsById: new Map([[question.request_id, question]]),
          answerQuestion,
          sendSuggestedResponse: vi.fn(),
        }}
      >
        <AskUserQuestionCard question={question} />
      </UserQuestionProvider>
    );

    await user.click(screen.getByTestId('question-other-toggle-day'));
    await user.type(screen.getByTestId('question-other-input-day'), 'Friday');
    // Switch back to a predefined option — the hidden Other text must not override it.
    await user.click(screen.getByTestId('question-option-day-1'));
    // Second question is still unanswered, so Submit must remain disabled.
    const submitButton = screen.getByTestId('question-submit-button');
    expect(submitButton).toBeDisabled();
    await user.click(screen.getByTestId('question-option-time-0'));
    expect(submitButton).toBeEnabled();
    await user.click(submitButton);

    await waitFor(() => {
      expect(answerQuestion).toHaveBeenCalledWith('q_multi_q_1', {
        answers: { day: ['Sunday'], time: ['Morning'] },
        interface: 'web',
      });
    });
  });
});

describe('SuggestedResponseChips', () => {
  it('renders chips and sends the selected suggestion on click', async () => {
    const user = userEvent.setup();
    const sendSuggestedResponse = vi.fn().mockResolvedValue(undefined);

    render(
      <UserQuestionProvider
        value={{
          questionsById: new Map(),
          answerQuestion: vi.fn(),
          sendSuggestedResponse,
        }}
      >
        <SuggestedResponseChips
          suggestions={['Track package', 'Add reminder']}
          anchorMessageId={42}
        />
      </UserQuestionProvider>
    );

    await user.click(screen.getByTestId('suggested-response-chip-1'));
    expect(sendSuggestedResponse).toHaveBeenCalledWith('Add reminder', 42);
  });
});

describe('shouldSuppressQuestionFallbackContent', () => {
  it('preserves streamed prose and tool calls while suppressing persisted fallback rows', () => {
    // Live-streamed message (no persisted internal_id) keeps its prose and tool calls visible.
    expect(
      shouldSuppressQuestionFallbackContent(true, undefined, [
        { type: 'text', text: 'I found two open slots this weekend.' },
        { type: 'tool-call', toolName: 'ask_user_question' },
      ])
    ).toBe(false);

    // Persisted fallback row (internal_id set, no tool calls) suppresses redundant plain text.
    expect(
      shouldSuppressQuestionFallbackContent(true, 101, [
        { type: 'text', text: 'Which day works best?\n  1. Saturday\n  2. Sunday' },
      ])
    ).toBe(true);

    // Any persisted row that carries tool calls still renders them.
    expect(
      shouldSuppressQuestionFallbackContent(true, 100, [
        { type: 'text', text: 'Checking calendar…' },
        { type: 'tool-call', toolName: 'ask_user_question' },
      ])
    ).toBe(false);
  });
});
