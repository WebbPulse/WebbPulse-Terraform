/** The links to the terms and the privacy policy that close every page. */

import { Link } from 'react-router-dom';

import { LEGAL_PATHS, LEGAL_TITLES } from '../pages/legal/legalDocuments';

/** Props for {@link LegalFooter}. */
export interface LegalFooterProps {
  /** Classes for the `<footer>`, added to its defaults. */
  className?: string;
}

/**
 * A footer linking the terms of service and the privacy policy.
 *
 * @param props - Optional extra classes.
 * @returns The footer.
 */
export function LegalFooter({
  className = '',
}: LegalFooterProps): React.ReactElement {
  return (
    <footer
      className={`flex flex-wrap items-center justify-center gap-x-4 gap-y-1 py-4 text-xs text-text-faint ${className}`}
    >
      <span>WebbPulse Terraform</span>
      <nav aria-label="Legal" className="flex gap-4">
        <Link to={LEGAL_PATHS.terms} className="hover:text-text-muted">
          {LEGAL_TITLES.terms}
        </Link>
        <Link to={LEGAL_PATHS.privacy} className="hover:text-text-muted">
          {LEGAL_TITLES.privacy}
        </Link>
      </nav>
    </footer>
  );
}
