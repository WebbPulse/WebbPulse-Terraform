/**
 * The terms of service. Placeholder text: the sections show the shape the
 * final terms take, and the wording is replaced when the owner supplies it.
 */

import { ContactLink, LegalList } from '@webbpulse/app-shell/legal';
import { Link } from 'react-router-dom';

import { DocumentSection, LegalDocumentPage } from './LegalDocumentPage';
import { LEGAL_PATHS } from './legalDocuments';

/**
 * The terms of service page.
 *
 * @returns The page.
 */
export function Terms(): React.ReactElement {
  return (
    <LegalDocumentPage
      document="terms"
      summary="The rules for using WebbPulse Terraform. Placeholder text."
    >
      <DocumentSection heading="1. Who runs the service">
        <p>
          [Placeholder] WebbPulse Terraform is run by WebbPulse. Questions about
          these terms go to{' '}
          <ContactLink className="text-accent hover:underline" />.
        </p>
      </DocumentSection>
      <DocumentSection heading="2. Your account">
        <LegalList className="list-disc space-y-2 pl-5">
          <li>
            [Placeholder] Keep your password, passkeys and API keys to yourself.
            You are responsible for what happens under your account.
          </li>
          <li>[Placeholder] Tell us if you think someone else has access.</li>
        </LegalList>
      </DocumentSection>
      <DocumentSection heading="3. Your infrastructure and state">
        <p>
          [Placeholder] You own your configuration, variables and state. The
          service stores and processes them only to plan and apply the runs you
          ask for.
        </p>
      </DocumentSection>
      <DocumentSection heading="4. Acceptable use">
        <p>[Placeholder] What you may and may not run through the service.</p>
      </DocumentSection>
      <DocumentSection heading="5. Paid plans and billing">
        <p>[Placeholder] How paid plans are billed, renewed and cancelled.</p>
      </DocumentSection>
      <DocumentSection heading="6. No warranty and limits of liability">
        <p>[Placeholder] What the service does and does not promise.</p>
      </DocumentSection>
      <DocumentSection heading="7. Privacy">
        <p>
          How your information is handled is set out in the{' '}
          <Link
            to={LEGAL_PATHS.privacy}
            className="text-accent hover:underline"
          >
            Privacy Policy
          </Link>
          .
        </p>
      </DocumentSection>
      <DocumentSection heading="8. Changes to these terms">
        <p>
          When these terms change, the version above changes with them, and you
          are asked to accept the new version the next time you sign in.
        </p>
      </DocumentSection>
    </LegalDocumentPage>
  );
}
