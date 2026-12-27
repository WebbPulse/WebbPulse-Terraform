import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { aListedWorkspace, aRun } from '../test-helpers/fixtures';
import {
  renderWithAuth,
  signedInAuthClient,
} from '../test-helpers/renderWithAuth';
import {
  apiClientModuleMock,
  apiMock,
  resetApiMock,
} from '../test-helpers/apiMock';
import { stubListEnd, type ListEndControl } from '../test-helpers/listEnd';

vi.mock('../api/client', () => apiClientModuleMock());

const { Runs } = await import('./Runs');

describe('Runs', () => {
  let listEnd: ListEndControl;

  beforeEach(() => {
    listEnd = stubListEnd();
    resetApiMock();
    apiMock.listWorkspaces.mockResolvedValue({ items: [aListedWorkspace()] });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('lists every run with its state and plan counts', async () => {
    apiMock.listRuns.mockResolvedValue({
      items: [
        aRun('applied'),
        aRun('errored', { run_id: 'run-2', changes: null }),
      ],
    });

    renderWithAuth(<Runs />, signedInAuthClient());

    const badges = await screen.findAllByTestId('run-state-badge');
    expect(badges[0]).toHaveAttribute('data-state', 'applied');
    expect(badges[1]).toHaveAttribute('data-state', 'errored');
    expect(apiMock.listRuns).toHaveBeenCalledTimes(1);
    expect(apiMock.listRuns.mock.calls[0]?.[0]).not.toHaveProperty(
      'workspace_id'
    );
    expect(
      screen.getAllByLabelText('3 to add, 1 to change, 0 to destroy').length
    ).toBeGreaterThan(0);
  });

  it('marks a destroy run in the list', async () => {
    apiMock.listRuns.mockResolvedValue({
      items: [
        aRun('awaiting_confirmation', { is_destroy: true }),
        aRun('applied', { run_id: 'run-2' }),
      ],
    });

    renderWithAuth(<Runs />, signedInAuthClient());

    const rows = await screen.findAllByRole('listitem');
    expect(
      within(rows[0] as HTMLElement).getByTestId('destroy-badge')
    ).toBeInTheDocument();
    expect(rows[0]).toHaveTextContent('destroy run');
    expect(
      within(rows[1] as HTMLElement).queryByTestId('destroy-badge')
    ).not.toBeInTheDocument();
    expect(rows[1]).toHaveTextContent('plan and apply run');
  });

  it('says so when there are no runs', async () => {
    apiMock.listRuns.mockResolvedValue({ items: [] });

    renderWithAuth(<Runs />, signedInAuthClient());

    expect(await screen.findByText('No runs yet.')).toBeInTheDocument();
  });

  it('shows the trigger, the short sha and the pull request of a VCS run', async () => {
    apiMock.listRuns.mockResolvedValue({
      items: [
        aRun('planned_and_finished', {
          message: '',
          source: 'vcs_pr',
          vcs: {
            repo: 'WebbPulse/infra',
            repository_id: '42',
            ref: 'refs/pull/91/merge',
            sha: 'merge00000000000000000000000000000000000',
            head_sha: '1234567aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
            pr_number: 91,
            commit_message: 'Add the logs bucket',
          },
        }),
      ],
    });

    renderWithAuth(<Runs />, signedInAuthClient());

    const source = await screen.findByTestId('run-source');
    expect(source).toHaveTextContent(
      'Triggered via GitHub from pull request #91'
    );
    expect(
      within(source).getByRole('link', { name: 'Commit 1234567 on GitHub' })
    ).toHaveAttribute(
      'href',
      'https://github.com/WebbPulse/infra/commit/1234567aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
    );
    expect(
      within(source).getByRole('link', { name: 'PR #91' })
    ).toHaveAttribute('href', 'https://github.com/WebbPulse/infra/pull/91');
    expect(
      screen.getByRole('link', { name: 'Add the logs bucket' })
    ).toBeInTheDocument();
  });

  it('titles a push run by its commit and links the pull request it merged', async () => {
    apiMock.listRuns.mockResolvedValue({
      items: [
        aRun('applied', {
          message: 'Push of abcdef1 to main',
          source: 'vcs_push',
          vcs: {
            repo: 'WebbPulse/infra',
            repository_id: '42',
            ref: 'refs/heads/main',
            branch: 'main',
            sha: 'abcdef1234567890abcdef1234567890abcdef12',
            commit_message: 'Lengthen the pet (#12)\n\nBody.',
            pull_request: {
              number: 12,
              url: 'https://github.com/WebbPulse/infra/pull/12',
            },
          },
        }),
      ],
    });

    renderWithAuth(<Runs />, signedInAuthClient());

    expect(
      await screen.findByRole('link', { name: 'Lengthen the pet (#12)' })
    ).toBeInTheDocument();
    expect(
      screen.queryByText('Push of abcdef1 to main')
    ).not.toBeInTheDocument();
    const source = screen.getByTestId('run-source');
    expect(source).toHaveTextContent(
      'Triggered via GitHub from a push to main'
    );
    expect(
      within(source).getByRole('link', { name: 'PR #12' })
    ).toHaveAttribute('href', 'https://github.com/WebbPulse/infra/pull/12');
  });

  it('hides superseded pull request plans until asked, then shows them dimmed with their successor', async () => {
    apiMock.listRuns.mockResolvedValue({
      items: [
        aRun('planning', { run_id: 'run-new', plan_only: true }),
        aRun('cancelled', {
          run_id: 'run-old',
          plan_only: true,
          message: 'The older commit',
          superseded_by: {
            run_id: 'run-new',
            sha: '9876543aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
          },
        }),
      ],
    });

    renderWithAuth(<Runs />, signedInAuthClient());

    const toggle = await screen.findByRole('button', {
      name: 'Show superseded runs (1)',
    });
    expect(screen.getAllByRole('listitem')).toHaveLength(1);
    expect(screen.queryByText('The older commit')).not.toBeInTheDocument();

    await userEvent.click(toggle);

    expect(
      screen.getByRole('button', { name: 'Hide superseded runs (1)' })
    ).toHaveAttribute('aria-pressed', 'true');
    const rows = screen.getAllByRole('listitem');
    expect(rows).toHaveLength(2);
    expect(rows[1]).toHaveAttribute('data-superseded', 'true');
    expect(rows[1]).toHaveClass('opacity-60');
    expect(
      within(rows[1] as HTMLElement).getByRole('link', {
        name: 'superseded by 9876543',
      })
    ).toHaveAttribute(
      'href',
      '/workspaces/ws-01J000000000000000000000/runs/run-new'
    );
  });

  it('draws the first page after one request and reads the next as the end of the list nears', async () => {
    apiMock.listRuns
      .mockResolvedValueOnce({
        items: [aRun('applied', { run_id: 'run-2', message: 'Newest run' })],
        next_cursor: 'run-2',
      })
      .mockResolvedValueOnce({
        items: [aRun('errored', { run_id: 'run-1', message: 'Older run' })],
        next_cursor: null,
      });

    renderWithAuth(<Runs />, signedInAuthClient());

    expect(await screen.findByText('Newest run')).toBeInTheDocument();
    expect(apiMock.listRuns).toHaveBeenCalledTimes(1);
    expect(screen.queryByText('Older run')).not.toBeInTheDocument();
    expect(screen.getByText('1+ runs')).toBeInTheDocument();

    listEnd.setInView(true);

    expect(await screen.findByText('Older run')).toBeInTheDocument();
    expect(screen.getByText('Newest run')).toBeInTheDocument();
    expect(apiMock.listRuns).toHaveBeenCalledTimes(2);
    expect(apiMock.listRuns.mock.calls[1]?.[0]).toMatchObject({
      cursor: 'run-2',
    });
    expect(screen.getByText('2 runs')).toBeInTheDocument();
    expect(listEnd.watchedCount()).toBe(0);
  });

  it('keeps the rows after a failed page and reads it again only when asked', async () => {
    apiMock.listRuns
      .mockResolvedValueOnce({
        items: [aRun('applied', { run_id: 'run-2', message: 'Newest run' })],
        next_cursor: 'run-2',
      })
      .mockRejectedValueOnce(new Error('The page did not load.'))
      .mockResolvedValueOnce({
        items: [aRun('errored', { run_id: 'run-1', message: 'Older run' })],
        next_cursor: null,
      });

    renderWithAuth(<Runs />, signedInAuthClient());
    expect(await screen.findByText('Newest run')).toBeInTheDocument();
    listEnd.setInView(true);

    expect(await screen.findByRole('alert')).toBeInTheDocument();
    expect(screen.getByText('Newest run')).toBeInTheDocument();
    expect(apiMock.listRuns).toHaveBeenCalledTimes(2);

    await userEvent.click(screen.getByRole('button', { name: 'Try again' }));

    expect(await screen.findByText('Older run')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(apiMock.listRuns.mock.calls[2]?.[0]).toMatchObject({
      cursor: 'run-2',
    });
  });

  it('does not claim there are no runs when the first page fails', async () => {
    apiMock.listRuns.mockRejectedValue(new Error('The page did not load.'));

    renderWithAuth(<Runs />, signedInAuthClient());

    expect(await screen.findByRole('alert')).toBeInTheDocument();
    expect(screen.queryByText('No runs yet.')).not.toBeInTheDocument();
  });

  it('counts superseded runs as a lower bound while older runs are unread', async () => {
    apiMock.listRuns.mockResolvedValue({
      items: [
        aRun('cancelled', {
          run_id: 'run-old',
          plan_only: true,
          superseded_by: {
            run_id: 'run-new',
            sha: '9876543aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
          },
        }),
      ],
      next_cursor: 'run-old',
    });

    renderWithAuth(<Runs />, signedInAuthClient());

    expect(
      await screen.findByRole('button', { name: 'Show superseded runs (1+)' })
    ).toBeInTheDocument();
  });

  describe('refresh', () => {
    beforeEach(() => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
    });

    afterEach(() => {
      vi.useRealTimers();
    });

    it('re-reads page one every ten seconds, puts new runs on top and keeps the loaded pages', async () => {
      apiMock.listRuns
        .mockResolvedValueOnce({
          items: [aRun('planning', { run_id: 'run-2', message: 'Newest run' })],
          next_cursor: 'run-2',
        })
        .mockResolvedValueOnce({
          items: [aRun('errored', { run_id: 'run-1', message: 'Older run' })],
          next_cursor: 'run-1',
        })
        .mockResolvedValue({
          items: [
            aRun('planning', { run_id: 'run-3', message: 'Brand new run' }),
            aRun('applied', { run_id: 'run-2', message: 'Newest run' }),
          ],
          next_cursor: 'run-2',
        });

      renderWithAuth(<Runs />, signedInAuthClient());
      expect(await screen.findByText('Newest run')).toBeInTheDocument();
      listEnd.setInView(true);
      listEnd.setInView(false);
      expect(await screen.findByText('Older run')).toBeInTheDocument();
      expect(apiMock.listRuns).toHaveBeenCalledTimes(2);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(10_000);
      });

      await waitFor(() => {
        expect(screen.getByText('Brand new run')).toBeInTheDocument();
      });
      const rows = screen.getAllByRole('listitem');
      expect(rows).toHaveLength(3);
      expect(rows[0]).toHaveTextContent('Brand new run');
      expect(rows[1]).toHaveTextContent('Newest run');
      expect(
        within(rows[1] as HTMLElement).getByTestId('run-state-badge')
      ).toHaveAttribute('data-state', 'applied');
      expect(rows[2]).toHaveTextContent('Older run');
      const refreshCall = apiMock.listRuns.mock.calls[2]?.[0];
      expect(refreshCall).not.toHaveProperty('cursor');
      expect(screen.getByText('3+ runs')).toBeInTheDocument();
    });
  });

  it('watches for no further page when the first is the last', async () => {
    apiMock.listRuns.mockResolvedValue({
      items: [aRun('applied')],
      next_cursor: null,
    });

    renderWithAuth(<Runs />, signedInAuthClient());

    await screen.findAllByRole('listitem');
    expect(listEnd.watchedCount()).toBe(0);
    expect(screen.getByText('1 run')).toBeInTheDocument();
  });

  it('offers no superseded toggle when nothing was superseded', async () => {
    apiMock.listRuns.mockResolvedValue({ items: [aRun('applied')] });

    renderWithAuth(<Runs />, signedInAuthClient());

    await screen.findAllByRole('listitem');
    expect(
      screen.queryByRole('button', { name: /superseded runs/ })
    ).not.toBeInTheDocument();
  });
});
