import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';

import { StateBadge } from './StateBadge';

describe('StateBadge', () => {
  it('shows the label and the shared badge tint for the state', () => {
    render(<StateBadge state="errored" />);
    const badge = screen.getByTestId('run-state-badge');
    expect(badge).toHaveTextContent('Errored');
    expect(badge).toHaveAttribute('data-state', 'errored');
    expect(badge).toHaveClass('wp-badge', 'wp-badge--destructive');
  });

  it('pulses its dot only while the run is moving', () => {
    const { rerender } = render(<StateBadge state="planning" />);
    const dot = (): Element | null =>
      screen.getByTestId('run-state-badge').querySelector('[aria-hidden]');
    expect(screen.getByTestId('run-state-badge')).toHaveClass('wp-badge--info');
    expect(dot()).toHaveClass('animate-pulse');
    rerender(<StateBadge state="applied" />);
    expect(screen.getByTestId('run-state-badge')).toHaveClass(
      'wp-badge--success'
    );
    expect(dot()).not.toHaveClass('animate-pulse');
  });
});
