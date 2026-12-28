import { render, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import { LegalFooter } from '../../components/LegalFooter';
import { Privacy } from './Privacy';
import { Terms } from './Terms';
import { LEGAL_CONTACT_EMAIL, LEGAL_VERSIONS } from './legalDocuments';

/** The character the copy rules forbid. */
const EM_DASH = String.fromCharCode(0x2014);

/** Mounts the legal routes, signed out, at `path`. */
function renderAt(path: string): void {
  render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/terms" element={<Terms />} />
        <Route path="/privacy" element={<Privacy />} />
      </Routes>
    </MemoryRouter>
  );
}

describe('legal pages', () => {
  it.each([
    ['/terms', 'Terms of Service', LEGAL_VERSIONS.terms],
    ['/privacy', 'Privacy Policy', LEGAL_VERSIONS.privacy],
  ])(
    'serves %s with its title, version and final text',
    (path, title, version) => {
      renderAt(path);

      expect(
        screen.getByRole('heading', { level: 1, name: title })
      ).toBeInTheDocument();
      expect(screen.getByText(`Version ${version}.`)).toBeInTheDocument();
      expect(screen.queryByRole('note')).not.toBeInTheDocument();
      expect(document.body.textContent).not.toMatch(/placeholder|\[CONFIRM\]/i);
      expect(document.title).toBe(`${title} | WebbPulse Terraform`);
    }
  );

  it('links the contact address from the page it sits on', () => {
    renderAt('/privacy');

    const contacts = screen.getAllByRole('link', { name: LEGAL_CONTACT_EMAIL });
    expect(contacts.length).toBeGreaterThan(0);
    for (const contact of contacts) {
      expect(contact).toHaveAttribute('href', `mailto:${LEGAL_CONTACT_EMAIL}`);
    }
  });

  it.each([
    [
      '/terms',
      'Who we are',
      'operated by WebbPulse, in California',
    ],
    [
      '/terms',
      'Governing law',
      'governed by the laws of the State of California',
    ],
    [
      '/privacy',
      'Who runs WebbPulse Terraform',
      'operated by WebbPulse, in California',
    ],
    ['/privacy', 'Where it lives', 'AWS Price List API'],
  ])(
    'states on %s, under %s, the settled wording',
    (path, heading, wording) => {
      renderAt(path);

      const section = screen.getByRole('region', { name: new RegExp(heading) });
      expect(section).toHaveTextContent(wording);
    }
  );

  it('links each document to the other from its body', () => {
    renderAt('/terms');
    const main = screen.getByRole('main');
    expect(
      within(main).getAllByRole('link', { name: 'Privacy Policy' })[0]
    ).toHaveAttribute('href', '/privacy');
  });

  it('anchors each section by its heading', () => {
    renderAt('/terms');

    const section = screen.getByRole('region', {
      name: '5. Your cloud accounts, credentials and costs',
    });
    expect(section).toHaveAttribute(
      'id',
      '5-your-cloud-accounts-credentials-and-costs'
    );
  });

  it('ends with the legal footer', () => {
    renderAt('/terms');

    const footer = screen.getByRole('contentinfo');
    expect(
      within(footer).getByRole('link', { name: 'Privacy Policy' })
    ).toHaveAttribute('href', '/privacy');
  });

  it('writes no em dashes in the copy', () => {
    renderAt('/terms');
    expect(document.body.textContent).not.toContain(EM_DASH);
    renderAt('/privacy');
    expect(document.body.textContent).not.toContain(EM_DASH);
  });
});

describe('LegalFooter', () => {
  it('links both documents', () => {
    render(
      <MemoryRouter>
        <LegalFooter />
      </MemoryRouter>
    );

    const nav = screen.getByRole('navigation', { name: 'Legal' });
    expect(
      within(nav).getByRole('link', { name: 'Terms of Service' })
    ).toHaveAttribute('href', '/terms');
    expect(
      within(nav).getByRole('link', { name: 'Privacy Policy' })
    ).toHaveAttribute('href', '/privacy');
  });
});

describe('operator naming', () => {
  it.each(['/terms', '/privacy'])(
    'names only WebbPulse on %s, never a person',
    (path) => {
      renderAt(path);

      const text = document.body.textContent ?? '';
      expect(text).not.toMatch(/tyler/i);
      expect(document.body.innerHTML).not.toMatch(/tyler@/i);
    }
  );

  it('names no person in the footer', () => {
    render(
      <MemoryRouter>
        <LegalFooter />
      </MemoryRouter>
    );

    expect(document.body.innerHTML).not.toMatch(/tyler/i);
  });
});
