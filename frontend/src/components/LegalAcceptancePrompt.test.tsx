import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import type { LegalAcceptanceStatus } from '../api/types';
import { LEGAL_VERSIONS } from '../pages/legal/legalDocuments';
import {
  apiClientModuleMock,
  apiMock,
  resetApiMock,
} from '../test-helpers/apiMock';
import {
  renderWithAuth,
  signedInAuthClient,
} from '../test-helpers/renderWithAuth';

vi.mock('../api/client', () => apiClientModuleMock());

const { LegalAcceptancePrompt } = await import('./LegalAcceptancePrompt');

/** A status owing `outstanding`, with every other document accepted. */
function statusOwing(
  outstanding: LegalAcceptanceStatus['outstanding']
): LegalAcceptanceStatus {
  return {
    documents: (['terms', 'privacy'] as const).map((document) => ({
      document,
      current_version: LEGAL_VERSIONS[document],
      accepted_version: outstanding.includes(document)
        ? null
        : LEGAL_VERSIONS[document],
      accepted_at: outstanding.includes(document)
        ? null
        : '2026-12-09T00:00:00Z',
    })),
    outstanding,
  };
}

describe('LegalAcceptancePrompt', () => {
  beforeEach(() => {
    resetApiMock();
  });

  it('asks for acceptance of what is outstanding, and goes once accepted', async () => {
    apiMock.getLegalAcceptance
      .mockResolvedValueOnce(statusOwing(['terms', 'privacy']))
      .mockResolvedValue(statusOwing([]));
    apiMock.acceptLegalDocuments.mockResolvedValue(statusOwing([]));
    renderWithAuth(<LegalAcceptancePrompt />, signedInAuthClient());

    const banner = await screen.findByRole('region', { name: 'Updated terms' });
    expect(banner).toHaveTextContent(
      'The Terms of Service and Privacy Policy have changed.'
    );

    await userEvent.click(screen.getByRole('button', { name: 'Accept' }));

    expect(apiMock.acceptLegalDocuments).toHaveBeenCalledWith({
      versions: { ...LEGAL_VERSIONS },
    });
    await waitFor(() => {
      expect(
        screen.queryByRole('region', { name: 'Updated terms' })
      ).not.toBeInTheDocument();
    });
  });

  it('names a single changed document in the singular', async () => {
    apiMock.getLegalAcceptance.mockResolvedValue(statusOwing(['privacy']));
    renderWithAuth(<LegalAcceptancePrompt />, signedInAuthClient());

    expect(
      await screen.findByRole('region', { name: 'Updated terms' })
    ).toHaveTextContent('The Privacy Policy has changed.');
  });

  it('shows nothing when everything is accepted', async () => {
    apiMock.getLegalAcceptance.mockResolvedValue(statusOwing([]));
    renderWithAuth(<LegalAcceptancePrompt />, signedInAuthClient());

    await waitFor(() => {
      expect(apiMock.getLegalAcceptance).toHaveBeenCalled();
    });
    expect(
      screen.queryByRole('region', { name: 'Updated terms' })
    ).not.toBeInTheDocument();
  });

  it('shows nothing when the status cannot be read', async () => {
    apiMock.getLegalAcceptance.mockRejectedValue(new Error('offline'));
    renderWithAuth(<LegalAcceptancePrompt />, signedInAuthClient());

    await waitFor(() => {
      expect(apiMock.getLegalAcceptance).toHaveBeenCalled();
    });
    expect(
      screen.queryByRole('region', { name: 'Updated terms' })
    ).not.toBeInTheDocument();
  });

  it('keeps the banner and shows the failure when accepting is refused', async () => {
    apiMock.getLegalAcceptance.mockResolvedValue(statusOwing(['terms']));
    apiMock.acceptLegalDocuments.mockRejectedValue(new Error('refused'));
    renderWithAuth(<LegalAcceptancePrompt />, signedInAuthClient());

    await userEvent.click(
      await screen.findByRole('button', { name: 'Accept' })
    );

    expect(await screen.findByRole('alert')).toBeInTheDocument();
    expect(
      screen.getByRole('region', { name: 'Updated terms' })
    ).toBeInTheDocument();
  });
});
