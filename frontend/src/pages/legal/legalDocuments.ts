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

/** The version of each document in force. Placeholders until the real text lands. */
export const LEGAL_VERSIONS = {
  terms: '2026-12-09-placeholder',
  privacy: '2026-12-09-placeholder',
} as const satisfies Record<LegalDocument, string>;

/** Whether the documents still carry placeholder text rather than the real wording. */
export const LEGAL_TEXT_IS_PLACEHOLDER = true;

/** The address for legal, privacy and account questions. */
export const LEGAL_CONTACT_EMAIL = 'tyler@webbpulse.com';

/** The day the current wording took effect, as a page shows it. */
export const LEGAL_EFFECTIVE_DATE = 'Not yet in effect';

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
