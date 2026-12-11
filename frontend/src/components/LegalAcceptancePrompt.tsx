/**
 * Asks a signed-in person to accept the terms and the privacy policy when the
 * versions in force are newer than the ones they accepted. A banner, not a
 * dialog, so it never stands between a person and the page they opened.
 */

import { Button } from '@webbpulse/ui';
import { Link } from 'react-router-dom';
import {
  useMutationWithRefetch,
  usePolledQuery,
} from '@webbpulse/api-client/react';
import { useQueryAuth } from '@webbpulse/auth/react';

import { api } from '../api';
import {
  LEGAL_PATHS,
  LEGAL_TITLES,
  LEGAL_VERSIONS,
  type LegalDocument,
} from '../pages/legal/legalDocuments';
import { ErrorNotice } from './ErrorNotice';
import { contract } from '../api/contract';

/** The query key the acceptance status is cached under. */
export const LEGAL_ACCEPTANCE_KEY = 'legal-acceptance';

/**
 * Joins the outstanding documents into links, "A" or "A and B".
 *
 * @param documents - The documents still to accept.
 * @returns The links, ready to sit in a sentence.
 */
function documentLinks(documents: readonly LegalDocument[]): React.ReactNode {
  return documents.map((document, index) => (
    <span key={document}>
      {index === 0 ? null : ' and '}
      <Link
        to={LEGAL_PATHS[document]}
        target="_blank"
        className="font-medium text-accent hover:underline"
      >
        {LEGAL_TITLES[document]}
      </Link>
    </span>
  ));
}

/**
 * The re-acceptance banner. Renders nothing while the status loads, when it
 * fails to load, and once nothing is outstanding.
 *
 * @returns The banner, or nothing.
 */
export function LegalAcceptancePrompt(): React.ReactElement | null {
  const auth = useQueryAuth();
  const status = usePolledQuery(
    ({ signal }) => api.getLegalAcceptance({ signal }),
    {
      parse: contract('LegalAcceptanceStatus'),
      intervalMs: 15 * 60_000,
      queryKey: LEGAL_ACCEPTANCE_KEY,
      auth,
    }
  );
  const accept = useMutationWithRefetch(
    () => api.acceptLegalDocuments({ versions: { ...LEGAL_VERSIONS } }),
    LEGAL_ACCEPTANCE_KEY
  );

  const outstanding = status.data?.outstanding ?? [];
  if (outstanding.length === 0) {
    return null;
  }

  const submit = async (): Promise<void> => {
    try {
      await accept.mutate();
    } catch {
      return;
    }
  };

  return (
    <section
      aria-label="Updated terms"
      className="mb-6 space-y-3 rounded-md border border-line-strong bg-raised px-4 py-3 text-sm text-text-strong"
    >
      <p>
        The {documentLinks(outstanding)}{' '}
        {outstanding.length === 1 ? 'has' : 'have'} changed. Accept the current
        version to keep using WebbPulse Terraform.
      </p>
      <ErrorNotice error={accept.error} />
      <Button
        variant="primary"
        disabled={accept.isMutating}
        onClick={() => {
          void submit();
        }}
      >
        Accept
      </Button>
    </section>
  );
}
