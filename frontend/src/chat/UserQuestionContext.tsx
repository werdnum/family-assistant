import React, { createContext, useContext } from 'react';
import type { UserQuestion } from './types';

export interface AnswerUserQuestionPayload {
  answers?: Record<string, string[] | string>;
  free_text?: string;
  option_index?: number;
  interface?: string;
}

export interface UserQuestionContextValue {
  /** Live updates for questions in this conversation keyed by request_id. */
  questionsById: Map<string, UserQuestion>;
  /** Submit an answer to a pending AskUserQuestion and follow the continuation turn. */
  answerQuestion: (requestId: string, payload: AnswerUserQuestionPayload) => Promise<void>;
  /** Send a one-tap suggested follow-up chip as the user's next message. */
  sendSuggestedResponse: (text: string, anchorMessageId?: number) => Promise<void>;
}

const UserQuestionContext = createContext<UserQuestionContextValue | null>(null);

export const UserQuestionProvider: React.FC<{
  value: UserQuestionContextValue;
  children: React.ReactNode;
}> = ({ value, children }) => (
  <UserQuestionContext.Provider value={value}>{children}</UserQuestionContext.Provider>
);

export const useUserQuestionContext = (): UserQuestionContextValue | null =>
  useContext(UserQuestionContext);
