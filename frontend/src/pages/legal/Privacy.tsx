/**
 * The privacy policy. Placeholder text: the sections show the shape the final
 * policy takes, and the wording is replaced when the owner supplies it.
 */

import { ContactLink, LegalList } from '@webbpulse/app-shell/legal';

import { DocumentSection, LegalDocumentPage } from './LegalDocumentPage';

/**
 * The privacy policy page.
 *
 * @returns The page.
 */
export function Privacy(): React.ReactElement {
  return (
    <LegalDocumentPage
      document="privacy"
      summary="What WebbPulse Terraform collects, why, and what you can do about it. Placeholder text."
    >
      <DocumentSection heading="1. What we collect">
        <LegalList className="list-disc space-y-2 pl-5">
          <li>[Placeholder] Your email address and display name.</li>
          <li>
            [Placeholder] The workspaces, variables, configuration and state you
            store, and the logs of the runs you start.
          </li>
          <li>
            [Placeholder] Sign-in records and the audit trail of changes made
            under your account.
          </li>
        </LegalList>
      </DocumentSection>
      <DocumentSection heading="2. How we use it">
        <p>[Placeholder] Only to run the service you signed up for.</p>
      </DocumentSection>
      <DocumentSection heading="3. Where it is stored">
        <p>[Placeholder] Where your data lives and who processes it.</p>
      </DocumentSection>
      <DocumentSection heading="4. How long we keep it">
        <p>[Placeholder] Retention for each kind of data.</p>
      </DocumentSection>
      <DocumentSection heading="5. Your choices">
        <p>
          [Placeholder] How to export or delete your data. Ask at{' '}
          <ContactLink className="text-accent hover:underline" />.
        </p>
      </DocumentSection>
      <DocumentSection heading="6. Changes to this policy">
        <p>
          When this policy changes, the version above changes with it, and you
          are asked to accept the new version the next time you sign in.
        </p>
      </DocumentSection>
    </LegalDocumentPage>
  );
}
