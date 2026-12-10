/**
 * The terms of service, version 2026-12-09. The wording mirrors the
 * Standupless document drafted under TF-262; a change to it is a new version
 * in `legalDocuments.ts` and `backend/app/common/legal.py`.
 */

import { ContactLink, LegalList } from '@webbpulse/app-shell/legal';
import { Link } from 'react-router-dom';

import { DocumentSection, LegalDocumentPage } from './LegalDocumentPage';
import { LEGAL_PATHS } from './legalDocuments';

/** Classes for every link in the body, so they read alike. */
const LINK_CLASS = 'text-accent hover:underline';

/**
 * A link to the privacy policy, as the terms name it in running text.
 *
 * @returns The link.
 */
function PrivacyLink(): React.ReactElement {
  return (
    <Link to={LEGAL_PATHS.privacy} className={LINK_CLASS}>
      Privacy Policy
    </Link>
  );
}

/**
 * The contact address, linked, as the terms name it in running text.
 *
 * @returns The link.
 */
function Contact(): React.ReactElement {
  return <ContactLink className={LINK_CLASS} />;
}

/**
 * The terms of service page.
 *
 * @returns The page.
 */
export function Terms(): React.ReactElement {
  return (
    <LegalDocumentPage
      document="terms"
      summary="The contract for using WebbPulse Terraform: what the service does, what you are responsible for, and how billing, cancellation and your data work."
    >
      <p>
        These terms are a contract between you and the operator of WebbPulse
        Terraform. They cover the hosted Terraform control plane at
        terraform.webbpulse.com, its API at api.terraform.webbpulse.com, its
        private registry and its hosted runners (together, &ldquo;the
        service&rdquo;). By creating an account, starting a trial or using the
        service, you agree to them. If you accept them for an organization, you
        confirm that you can bind it, and &ldquo;you&rdquo; means that
        organization as well as you.
      </p>
      <DocumentSection heading="1. Who we are">
        <p>
          WebbPulse Terraform is operated by Tyler Webb, an individual doing
          business as WebbPulse, in California, United States
          (&ldquo;WebbPulse&rdquo;, &ldquo;we&rdquo;, &ldquo;us&rdquo;).
          WebbPulse is not a company. These terms have not been reviewed by a
          lawyer. Questions go to <Contact />.
        </p>
      </DocumentSection>
      <DocumentSection heading="2. What the service does">
        <p>
          WebbPulse Terraform stores your Terraform configuration, variables and
          state, and runs <code>terraform plan</code> and{' '}
          <code>terraform apply</code> for you on runners we host. Those runs
          act on infrastructure in your own cloud accounts, using credentials
          and roles you give the service. You decide what runs and when. An
          apply changes real infrastructure, and you are responsible for
          reviewing a plan before you confirm it.
        </p>
      </DocumentSection>
      <DocumentSection heading="3. Your account">
        <LegalList className="list-disc space-y-2 pl-5">
          <li>
            You must be at least 16, and old enough to make a binding contract
            where you live.
          </li>
          <li>
            Give a real email address. Keep your password, passkeys, second
            factors and API tokens to yourself. You are responsible for
            everything done under your account and with your tokens.
          </li>
          <li>
            Tell us at <Contact /> straight away if you think someone else has
            access to your account or a token.
          </li>
        </LegalList>
      </DocumentSection>
      <DocumentSection heading="4. Running your code on our runners">
        <LegalList className="list-disc space-y-2 pl-5">
          <li>
            <strong>Your code runs as you.</strong> Every hosted run executes
            the Terraform configuration, providers and modules you choose,
            inside an isolated container we operate. You are responsible for
            that code and anything it pulls in.
          </li>
          <li>
            <strong>We do not review your code or your plans.</strong> We do not
            check whether a change is safe, correct or what you meant.
          </li>
          <li>
            <strong>Runs have limits.</strong> A run may be stopped when it
            exceeds the duration, CPU, memory, disk or upload limits of your
            plan, or when it breaks section 7. A stopped run can leave your
            infrastructure or state partly changed. Recovering from that is
            yours to do, with the state history the service keeps.
          </li>
          <li>
            <strong>Runner network access is limited.</strong> Hosted runners
            may reach only the public internet on standard web ports.
            Infrastructure on a private network needs to be reachable from
            there.
          </li>
        </LegalList>
      </DocumentSection>
      <DocumentSection heading="5. Your cloud accounts, credentials and costs">
        <LegalList className="list-disc space-y-2 pl-5">
          <li>
            You connect your cloud accounts by granting the service a role, a
            workload identity or credentials you store as workspace variables.
            You decide what that access allows. Grant the least access your runs
            need.
          </li>
          <li>
            <strong>Cloud costs are yours.</strong> Everything a run creates,
            changes or keeps running in your cloud accounts is billed to you by
            your cloud provider, not by us. Our fees never include them. That
            holds even when a run was mistaken, stopped partway, or started by
            someone using your account or tokens.
          </li>
          <li>
            You are responsible for following your cloud providers&rsquo; terms
            in what you deploy.
          </li>
          <li>
            Remove the service&rsquo;s access in your cloud accounts if you stop
            using it. Deleting your account here does not remove roles or trust
            policies you created elsewhere.
          </li>
          <li>
            Cost estimates the service shows are estimates. They are not a
            quote, and they do not limit what your provider bills.
          </li>
        </LegalList>
      </DocumentSection>
      <DocumentSection heading="6. Your content">
        <p>
          You own what you put into the service: configuration, variables,
          state, plans, logs, modules, providers and everything else
          (&ldquo;your content&rdquo;). You give us permission only to store,
          process, run and show it to the people you share it with, which is
          what running the service takes. We do not use your content for
          anything else, and we do not use it to train models.
        </p>
      </DocumentSection>
      <DocumentSection heading="7. Acceptable use">
        <p>Do not use the service, or its runners, to:</p>
        <LegalList className="list-disc space-y-2 pl-5">
          <li>
            mine cryptocurrency, or run any workload that is not Terraform
            managing infrastructure;
          </li>
          <li>
            scan, probe or attack any network, host or service, including ours,
            other than reporting a vulnerability as the <PrivacyLink />{' '}
            describes;
          </li>
          <li>
            send spam, host phishing or malware, or run a proxy, VPN or relay;
          </li>
          <li>
            break the law, infringe someone&rsquo;s rights, or manage
            infrastructure you are not authorised to manage;
          </li>
          <li>
            get around the limits, metering, billing or isolation of the
            service, or reach another organization&rsquo;s data;
          </li>
          <li>
            resell the service or share one subscription between unrelated
            organizations.
          </li>
        </LegalList>
        <p>
          We may stop runs, suspend an organization, or close an account that
          does any of these, and we will tell you why when we can. Where the
          risk to the service or to others is serious, such as mining, scanning
          or abuse, we may suspend first without notice. Suspension stops new
          runs and refuses API calls; your content stays as it was until the
          matter is settled or the account is closed under section 10.
        </p>
      </DocumentSection>
      <DocumentSection heading="8. Plans, the trial and payment">
        <LegalList className="list-disc space-y-2 pl-5">
          <li>
            <strong>WebbPulse Terraform is a paid service.</strong> There is no
            free plan. Prices, included usage and limits are on the pricing
            page, and usage beyond what a plan includes is billed as the pricing
            page says.
          </li>
          <li>
            <strong>Trial.</strong> A new organization can start a 14-day free
            trial. A payment card is required to start it. If you do not cancel
            before the trial ends, the subscription starts and your card is
            charged for the first period. One trial per organization.
          </li>
          <li>
            Subscriptions are paid in advance by card through Stripe, and renew
            at the end of each period until cancelled. Metered usage is billed
            in arrears on the next invoice. Seat changes partway through a
            period are prorated on the next invoice.
          </li>
          <li>
            Prices do not include taxes. Where tax applies, it is added to the
            invoice.
          </li>
          <li>
            A price change applies from your next billing period, and you will
            be told before it does.
          </li>
          <li>
            If a payment fails, runs may be refused until it goes through. Your
            content is kept while that is sorted out, subject to section 10.
          </li>
        </LegalList>
      </DocumentSection>
      <DocumentSection heading="9. Cancellation and refunds">
        <LegalList className="list-disc space-y-2 pl-5">
          <li>
            An organization owner or admin can cancel at any time from the
            billing portal. There is no notice period and no cancellation fee.
          </li>
          <li>
            After cancelling, the subscription keeps working until the end of
            the period already paid for. Cancelling during the trial stops it
            straight away and nothing is charged.
          </li>
          <li>
            When a subscription ends, runs are refused. Your content stays
            readable and exportable for 30 days, then the organization may be
            deleted as section 10 describes.
          </li>
          <li>
            <strong>Payments are not refunded</strong>, in full or in part,
            including for the unused part of a period, seats removed partway
            through a period, or a subscription cancelled early. If you were
            charged by mistake, such as a duplicate charge, write to <Contact />{' '}
            and it will be corrected.
          </li>
        </LegalList>
      </DocumentSection>
      <DocumentSection heading="10. Your data at the end">
        <LegalList className="list-disc space-y-2 pl-5">
          <li>
            <strong>Export.</strong> While your organization exists, an owner or
            admin can export its workspaces, state, variables, runs and audit
            trail. We will also help on request: write to <Contact />.
          </li>
          <li>
            <strong>Deletion on request.</strong> An owner or admin can delete
            the organization, or ask us to. Deletion removes its records and
            stored objects and destroys the key that encrypts its state, so the
            state cannot be recovered. Deleted data leaves our backups as they
            age out, as the <PrivacyLink /> describes.
          </li>
          <li>
            <strong>At closure.</strong> When a subscription ends, or when we
            close an account under section 7, the organization is deleted 30
            days later unless it is resubscribed first. Export what you need in
            that time.
          </li>
          <li>
            <strong>If we wind the service down</strong>, we will give at least
            30 days&rsquo; notice and keep export working until it closes.
          </li>
        </LegalList>
      </DocumentSection>
      <DocumentSection heading="11. Availability and support">
        <p>
          There is <strong>no service level agreement</strong>. We aim to keep
          the service running and to publish its status, but it may be
          unavailable, slow or changed at times, and features may change. It is
          offered as is and as available, without any warranty, express or
          implied, including fitness for a particular purpose and
          non-infringement. Keep your own copy of anything you cannot afford to
          lose, including state. Support is by email to <Contact />, on a
          best-effort basis.
        </p>
      </DocumentSection>
      <DocumentSection heading="12. Third-party services">
        <p>
          The service works with services we do not run: your cloud providers,
          GitHub, the Terraform registry and provider sources, and the Slack,
          Discord or webhook endpoints you send notifications to. Your use of
          them stays under their own terms, and we are not responsible for them.
        </p>
      </DocumentSection>
      <DocumentSection heading="13. Limits on liability">
        <p>To the extent the law allows:</p>
        <LegalList className="list-disc space-y-2 pl-5">
          <li>
            WebbPulse is not liable for indirect, incidental, special or
            consequential losses, or for lost profits, revenue, data or
            business, arising from the service.
          </li>
          <li>
            WebbPulse is not liable for anything a run does in your cloud
            accounts, for the costs your cloud providers bill, or for changes,
            outages or data loss in infrastructure the service manages for you.
          </li>
          <li>
            WebbPulse&rsquo;s total liability for all claims about the service
            is limited to the fees you paid us in the 12 months before the event
            that caused the claim.
          </li>
        </LegalList>
        <p>
          Some places do not allow some of these limits, and there they apply
          only as far as the law allows.
        </p>
      </DocumentSection>
      <DocumentSection heading="14. Indemnity">
        <p>
          You will cover WebbPulse against claims by others arising from your
          content, the infrastructure you manage with the service, or your
          breach of these terms.
        </p>
      </DocumentSection>
      <DocumentSection heading="15. Governing law">
        <p>
          These terms are governed by the laws of the State of California,
          United States, without regard to its conflict-of-law rules. Disputes
          go to the state or federal courts in California.
        </p>
      </DocumentSection>
      <DocumentSection heading="16. Changes">
        <p>
          We may change these terms. When we do, the version above changes, we
          tell you by email or in the app before a material change takes effect,
          and you are asked to accept the new version the next time you sign in.
          If you do not accept it, you can cancel under section 9.
        </p>
      </DocumentSection>
    </LegalDocumentPage>
  );
}
