/**
 * The privacy policy, version 2026-12-09. The wording mirrors the Standupless
 * document drafted under TF-262; a change to it is a new version in
 * `legalDocuments.ts` and `backend/app/common/legal.py`.
 */

import { ContactLink, LegalList } from '@webbpulse/app-shell/legal';
import { Link } from 'react-router-dom';

import { DocumentSection, LegalDocumentPage } from './LegalDocumentPage';
import { LEGAL_PATHS } from './legalDocuments';

/** Classes for every link in the body, so they read alike. */
const LINK_CLASS = 'text-accent hover:underline';

/**
 * A link to the terms of service, as the policy names them in running text.
 *
 * @returns The link.
 */
function TermsLink(): React.ReactElement {
  return (
    <Link to={LEGAL_PATHS.terms} className={LINK_CLASS}>
      Terms of Service
    </Link>
  );
}

/**
 * The contact address, linked, as the policy names it in running text.
 *
 * @returns The link.
 */
function Contact(): React.ReactElement {
  return <ContactLink className={LINK_CLASS} />;
}

/**
 * The privacy policy page.
 *
 * @returns The page.
 */
export function Privacy(): React.ReactElement {
  return (
    <LegalDocumentPage
      document="privacy"
      summary="What WebbPulse Terraform collects, why, where it is kept, who else handles it, how long it is kept, and how to get it exported or deleted."
    >
      <DocumentSection heading="1. Who runs WebbPulse Terraform">
        <p>
          WebbPulse Terraform is operated by Tyler Webb, an individual doing
          business as WebbPulse, in California, United States. This policy has
          not been reviewed by a lawyer; it is an honest description of how the
          service handles data. Questions go to <Contact />.
        </p>
      </DocumentSection>
      <DocumentSection heading="2. What we collect">
        <LegalList className="list-disc space-y-2 pl-5">
          <li>
            <strong>Account details:</strong> your email address, an optional
            display name, and a hash of your password. If you add a passkey, a
            second factor or an API token, the passkey&rsquo;s public key, the
            encrypted second factor secret or a hash of the token is stored with
            your account. We also record which version of these terms and this
            policy you accepted, and when.
          </li>
          <li>
            <strong>Billing details:</strong> when your organization subscribes,
            we send Stripe the organization name and the buyer&rsquo;s email
            address. Stripe takes the card details directly; we never see or
            store card numbers. We keep only the plan, the seat count, the
            Stripe customer and subscription ids, and your organization&rsquo;s
            metered usage (resources under management, runs and run minutes).
          </li>
          <li>
            <strong>Your Terraform content:</strong> organizations, projects and
            workspaces; configuration versions you upload or that come from a
            connected repository; workspace variables; Terraform state; plans,
            plan artifacts and run logs; private modules and providers you
            publish to the registry; and notification settings, including the
            Slack, Discord or webhook addresses you enter.
          </li>
          <li>
            <strong>Secrets you give us:</strong> sensitive workspace variables
            are encrypted with a dedicated key before they are stored, and are
            never shown again after you save them. State can contain secrets
            too, because Terraform writes them there; state is stored encrypted,
            as section 4 describes.
          </li>
          <li>
            <strong>Cloud connections:</strong> the role and account details you
            configure so runs can reach your AWS, Google Cloud or Azure
            accounts. For workload identity, each run receives a short-lived
            token; we do not keep long-lived cloud keys unless you put them in a
            workspace variable yourself.
          </li>
          <li>
            <strong>The audit trail:</strong> who signed in, and who created,
            changed, ran or deleted what, and when.
          </li>
          <li>
            <strong>Operational logs:</strong> request logs, error reports and
            traces, which include IP addresses and account identifiers, used to
            keep the service running and secure.
          </li>
        </LegalList>
        <p>
          We do not use analytics, advertising or tracking tools, and we do not
          sell or share your data for marketing. We do not use your content to
          train models.
        </p>
      </DocumentSection>
      <DocumentSection heading="3. How we use it">
        <p>
          Only to run the service you signed up for: storing your content,
          running your plans and applies, showing results to the people you
          share them with, billing your subscription, sending the notifications
          and account emails you need, keeping the service secure, and enforcing
          the <TermsLink />. We read your content only when you ask us to help,
          or when we must to investigate abuse or keep the service running.
        </p>
      </DocumentSection>
      <DocumentSection heading="4. Where it lives and who else touches it">
        <p>
          WebbPulse Terraform runs on Amazon Web Services in the US West
          (Oregon) region, us-west-2. Data is encrypted in transit and at rest;
          state and run artifacts are encrypted with their own keys. The
          services involved are:
        </p>
        <LegalList className="list-disc space-y-2 pl-5">
          <li>
            <strong>Amazon Web Services:</strong> hosting, the database, storage
            of state, configuration and run artifacts in Amazon S3, the hosted
            runners, logs, and email through Amazon SES for verification,
            password reset and account messages.
          </li>
          <li>
            <strong>Stripe:</strong> payments and subscriptions, as section 2
            describes.
          </li>
          <li>
            <strong>GitHub:</strong> only when you connect the GitHub App to a
            repository. It sends us events for the repositories you choose and
            lets us read their contents to start runs, and we post commit
            statuses and checks back.
          </li>
          <li>
            <strong>AWS Price List API:</strong> to estimate the cost of a plan,
            the service looks up public AWS list prices for the resource types
            and regions in the plan. The lookup sends only resource types, sizes
            and regions: never state, variables, credentials or anything that
            identifies you. AWS is the only party involved.
          </li>
          <li>
            <strong>The services you connect:</strong> your cloud providers, the
            Terraform registry and provider sources your configuration downloads
            from, and the Slack, Discord or webhook endpoints you set up. They
            receive what your runs and notifications send them, under their own
            terms.
          </li>
        </LegalList>
        <p>No other third party receives your data.</p>
      </DocumentSection>
      <DocumentSection heading="5. Cookies and browser storage">
        <p>
          The service shows no cookie banner, because everything it stores in
          your browser is strictly necessary or remembers a choice you made:
        </p>
        <LegalList className="list-disc space-y-2 pl-5">
          <li>
            A sign-in cookie keeps you signed in. It is HttpOnly and Secure, and
            is removed when you sign out. While the service is in early access,
            the access gate sets its own sign-in cookies for the same purpose.
          </li>
          <li>
            Local storage remembers your light or dark theme and the kind of
            second factor you last used to confirm a sensitive action.
          </li>
        </LegalList>
        <p>There are no analytics, advertising or third-party cookies.</p>
      </DocumentSection>
      <DocumentSection heading="6. How long we keep it">
        <LegalList className="list-disc space-y-2 pl-5">
          <li>
            <strong>
              Account, organization and workspace records, variables and the
              current state:
            </strong>{' '}
            until you or an admin delete them.
          </li>
          <li>
            <strong>Older state versions:</strong> the 10 most recent superseded
            versions of each workspace&rsquo;s state are kept; older ones are
            deleted after 365 days.
          </li>
          <li>
            <strong>
              Configuration versions, plan artifacts and run logs:
            </strong>{' '}
            90 days.
          </li>
          <li>
            <strong>
              Repository snapshots fetched from a connected repository:
            </strong>{' '}
            3 days.
          </li>
          <li>
            <strong>Runner and run-orchestration logs:</strong> 30 days.{' '}
            <strong>Application logs:</strong> 7 to 14 days.{' '}
            <strong>Request logs and traces:</strong> 7 days.
          </li>
          <li>
            <strong>Database backups:</strong> up to 35 days.
          </li>
          <li>
            <strong>Billing records:</strong> kept by Stripe, and by us for as
            long as tax and accounting law requires.
          </li>
        </LegalList>
      </DocumentSection>
      <DocumentSection heading="7. Exporting and deleting your data">
        <LegalList className="list-disc space-y-2 pl-5">
          <li>
            An organization owner or admin can export the organization&rsquo;s
            workspaces, state, variables, runs and audit trail as a downloadable
            archive.
          </li>
          <li>
            An owner or admin can delete a workspace, or the whole organization.
            Deleting the organization removes its records and stored objects and
            destroys the key that encrypts its state, so the state cannot be
            recovered.
          </li>
          <li>
            You can delete your account. Changes you made stay in the audit
            trail and in your organization&rsquo;s run history, shown as made by
            a deleted user.
          </li>
          <li>
            When a subscription ends, the organization is deleted 30 days later
            unless it is resubscribed, as the <TermsLink /> describe.
          </li>
        </LegalList>
        <p>
          You can also email <Contact /> from the address on the account and we
          will do any of this for you. Deleted data leaves the backups as they
          age out.
        </p>
      </DocumentSection>
      <DocumentSection heading="8. Your rights">
        <p>
          You can ask for a copy of your data, a correction, or deletion at any
          time, wherever you live. Email <Contact /> and expect a reply within
          30 days. When an organization manages other people&rsquo;s data with
          the service, that organization decides what happens to it; we help it
          respond.
        </p>
      </DocumentSection>
      <DocumentSection heading="9. Children">
        <p>
          WebbPulse Terraform is not meant for anyone under 16, and we do not
          knowingly collect data from them.
        </p>
      </DocumentSection>
      <DocumentSection heading="10. Security">
        <p>
          If you find a security issue, please report it privately to{' '}
          <Contact /> with enough detail to reproduce it, and give us a
          reasonable chance to fix it before sharing it. Please do not access
          other people&rsquo;s data, run abusive workloads, or disrupt the
          service while testing. If a breach affects your data, we will tell you
          without undue delay.
        </p>
      </DocumentSection>
      <DocumentSection heading="11. Changes">
        <p>
          When this policy changes, the version above changes with it, and you
          are asked to accept the new version the next time you sign in. See
          also the <TermsLink />.
        </p>
      </DocumentSection>
    </LegalDocumentPage>
  );
}
