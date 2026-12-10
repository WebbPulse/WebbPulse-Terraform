/**
 * The control plane's frame around the shared legal page: the public header,
 * a placeholder notice while the real text is pending, the product's type
 * scale and the legal footer.
 */

import { useEffect } from 'react';
import { Link } from 'react-router-dom';
import { LegalPage, LegalSection } from '@webbpulse/app-shell/legal';

import { LegalFooter } from '../../components/LegalFooter';
import { Mark } from '../../components/Layout';
import {
  LEGAL_CONTACT_EMAIL,
  LEGAL_EFFECTIVE_DATE,
  LEGAL_TEXT_IS_PLACEHOLDER,
  LEGAL_TITLES,
  LEGAL_VERSIONS,
  type LegalDocument,
} from './legalDocuments';

/** Classes for a section, so every page's sections read alike. */
const SECTION_CLASSES = {
  className: 'space-y-3',
  headingClassName: 'text-base font-semibold text-text-strong',
  bodyClassName: 'space-y-3',
} as const;

/** Props for {@link LegalDocumentPage}. */
export interface LegalDocumentPageProps {
  /** Which document this page shows, naming its title and version. */
  document: LegalDocument;
  /** A sentence under the title saying what the page covers. */
  summary: string;
  /** The page's sections, usually {@link DocumentSection} elements. */
  children: React.ReactNode;
}

/**
 * A notice that the text is a placeholder, shown until the real text lands.
 *
 * @returns The notice, or nothing once the text is real.
 */
function PlaceholderNotice(): React.ReactElement | null {
  if (!LEGAL_TEXT_IS_PLACEHOLDER) {
    return null;
  }
  return (
    <p
      role="note"
      className="rounded-md border border-line-strong bg-raised px-3 py-2 text-sm text-text-strong"
    >
      Placeholder text. This page shows the structure of the final document and
      is not the agreement that will govern the service.
    </p>
  );
}

/**
 * Wraps a finished legal article in the public page: the mark linking home
 * above it and the legal footer below.
 *
 * @param article - The article the shared frame rendered.
 * @returns The whole page.
 */
function publicShell(article: React.ReactNode): React.ReactNode {
  return (
    <div className="flex min-h-screen flex-col px-4">
      <header className="mx-auto flex w-full max-w-2xl items-center gap-2.5 py-6">
        <Link to="/" className="flex items-center gap-2.5">
          <Mark className="size-7 text-xs" />
          <span className="text-base font-semibold text-text-strong">
            WebbPulse Terraform
          </span>
        </Link>
      </header>
      <main id="main" className="mx-auto w-full max-w-2xl flex-1 pb-16">
        {article}
      </main>
      <LegalFooter className="border-t border-line" />
    </div>
  );
}

/**
 * Renders one legal document on the shared frame, titled in the tab as well
 * as on the page.
 *
 * @param props - The document, its summary and its sections.
 * @returns The page.
 */
export function LegalDocumentPage({
  document: which,
  summary,
  children,
}: LegalDocumentPageProps): React.ReactElement {
  const title = LEGAL_TITLES[which];

  useEffect(() => {
    const previous = window.document.title;
    window.document.title = `${title} | WebbPulse Terraform`;
    return () => {
      window.document.title = previous;
    };
  }, [title]);

  return (
    <LegalPage
      title={title}
      summary={summary}
      effectiveDate={LEGAL_EFFECTIVE_DATE}
      effectiveDateLabel={`Version ${LEGAL_VERSIONS[which]}.`}
      contactEmail={LEGAL_CONTACT_EMAIL}
      kicker={<PlaceholderNotice />}
      shell={publicShell}
      classNames={{
        article: 'space-y-10',
        header: 'space-y-3',
        title:
          'text-2xl font-semibold tracking-tight text-text-strong md:text-3xl',
        summary: 'text-sm text-text-muted',
        effectiveDate: 'text-xs text-text-faint',
        body: 'space-y-8 text-sm leading-relaxed text-text-muted',
      }}
    >
      {children}
    </LegalPage>
  );
}

/** Props for {@link DocumentSection}. */
export interface DocumentSectionProps {
  /** The section heading, which also names its anchor. */
  heading: string;
  /** The section's paragraphs and lists. */
  children: React.ReactNode;
}

/**
 * One anchored section of a legal document, styled like its siblings.
 *
 * @param props - The heading and body.
 * @returns The section.
 */
export function DocumentSection({
  heading,
  children,
}: DocumentSectionProps): React.ReactElement {
  return (
    <LegalSection heading={heading} {...SECTION_CLASSES}>
      {children}
    </LegalSection>
  );
}
