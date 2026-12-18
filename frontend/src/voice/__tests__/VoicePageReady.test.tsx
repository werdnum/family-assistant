import { render, screen, waitFor } from '@testing-library/react';
import { HttpResponse, http } from 'msw';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it } from 'vitest';
import { server } from '../../test/setup.js';
import VoicePage from '../VoicePage';

describe('VoicePage readiness signal', () => {
  it('marks the app ready while mounted and clears it on unmount', async () => {
    server.use(
      http.get('/api/gemini/status', () =>
        HttpResponse.json({
          available: true,
          model: 'gemini-live-1',
          api_mode: 'interactions',
          transport: 'webrtc',
          features: { live_interactions: true },
          limits: { session_duration_minutes: 15, token_validity_minutes: 30 },
          config: {},
        })
      )
    );

    const { unmount } = render(
      <MemoryRouter>
        <VoicePage />
      </MemoryRouter>
    );

    expect(document.documentElement.getAttribute('data-app-ready')).toBe('true');

    await waitFor(() => {
      expect((screen.getByLabelText('Voice mode') as HTMLSelectElement).value).toBe('live-1');
    });

    unmount();

    expect(document.documentElement.hasAttribute('data-app-ready')).toBe(false);
  });
});
