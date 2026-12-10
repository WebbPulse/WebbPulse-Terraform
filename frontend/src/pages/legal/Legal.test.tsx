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
    'serves %s with its title, version and placeholder notice',
    (path, title, version) => {
      renderAt(path);

      expect(
        screen.getByRole('heading', { level: 1, name: title })
      ).toBeInTheDocument();
      expect(screen.getByText(`Version ${version}.`)).toBeInTheDocument();
      expect(screen.getByRole('note')).toHaveTextContent('Placeholder text');
      expect(document.title).toBe(`${title} | WebbPulse Terraform`);
    }
  );

  it('links the contact address from the page it sits on', () => {
    renderAt('/privacy');

    const contact = screen.getByRole('link', { name: LEGAL_CONTACT_EMAIL });
    expect(contact).toHaveAttribute('href', `mailto:${LEGAL_CONTACT_EMAIL}`);
  });

  it('anchors each section by its heading', () => {
    renderAt('/terms');

    const section = screen.getByRole('region', {
      name: '3. Your infrastructure and state',
    });
    expect(section).toHaveAttribute('id', '3-your-infrastructure-and-state');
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
