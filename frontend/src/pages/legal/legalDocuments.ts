/**
 * The facts every legal page states, and the version of each document a person
 * accepts. The versions are the ones the backend holds an acceptance to, and
 * `backend/tests/common/test_legal.py` reads them from this file, so changing
 * the text means changing the version here and in `backend/app/common/legal.py`
 * together.
 *
 * @packageDocumentation
 */

/** A document a person accepts. */
export type LegalDocument = 'terms' | 'privacy';

/** The version of each document in force. */
export const LEGAL_VERSIONS = {
  terms: '2026-12-28',
  privacy: '2026-12-28',
} as const satisfies Record<LegalDocument, string>;

/** The address for legal, privacy and account questions. */
export const LEGAL_CONTACT_EMAIL = 'support@terraform.webbpulse.com';

/** The day the current wording took effect, as a page shows it. */
export const LEGAL_EFFECTIVE_DATE = 'December 28, 2026';

/** The day the current wording took effect, as `YYYY-MM-DD` for machines. */
export const LEGAL_EFFECTIVE_DATE_TIME = '2026-12-28';

/** Where each document is served. */
export const LEGAL_PATHS = {
  terms: '/terms',
  privacy: '/privacy',
} as const satisfies Record<LegalDocument, string>;

/** Each document's title, as links and headings name it. */
export const LEGAL_TITLES = {
  terms: 'Terms of Service',
  privacy: 'Privacy Policy',
} as const satisfies Record<LegalDocument, string>;
