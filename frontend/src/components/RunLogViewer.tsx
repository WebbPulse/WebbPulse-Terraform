/** The log viewer, tailing one phase of a run's CloudWatch stream. */

import { Button, Spinner } from '@webbpulse/ui';
import { useCallback, useEffect, useRef, useState } from 'react';

import { api, type RunLogLine, type RunPhase } from '../api';
import { CopyButton } from './CopyButton';
import { ErrorNotice } from './ErrorNotice';
import { TARGET_PAGE_LIMIT, logLineId, type LogLineTarget } from './logLines';

/** Props for {@link RunLogViewer}. */
export interface RunLogViewerProps {
  runId: string;
  phase: RunPhase;
  /** Whether to keep polling. False once the run's phase has finished. */
  live: boolean;
  /** Milliseconds between polls. Defaults to 3000. */
  intervalMs?: number;
  /** Controls to show in the bar beside the viewer's own, such as phase tabs. */
  controls?: React.ReactNode;
  /** A line to load, scroll to and highlight, such as an error's `Error:` line. */
  target?: LogLineTarget | null;
}

/**
 * Tails one phase of a run's logs.
 *
 * Its own poll loop rather than `usePolledQuery`, because the route is a cursor
 * feed: each page carries `next_after` and the lines append, so a hook that
 * replaces `data` on every tick would throw away the transcript. The cursor
 * lives in a ref so advancing it cannot re-arm the timer.
 *
 * The viewer follows the tail while `live`, and stops following the moment the
 * person scrolls up, so reading an earlier line is not fought by the poll.
 *
 * Given a `target`, it stops following, keeps reading pages until that line
 * has loaded or {@link TARGET_PAGE_LIMIT} more pages came back without it, then
 * scrolls the line into view and highlights it.
 *
 * @returns One phase of a run's logs.
 */
export function RunLogViewer({
  runId,
  phase,
  live,
  intervalMs = 3000,
  controls,
  target = null,
}: RunLogViewerProps): React.ReactElement {
  const [lines, setLines] = useState<RunLogLine[]>([]);
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(true);
  const [follow, setFollow] = useState(true);
  const [wrap, setWrap] = useState(false);
  const [exhausted, setExhausted] = useState(false);
  const [extraPages, setExtraPages] = useState(0);
  const after = useRef<string | null>(null);
  const inFlight = useRef(false);
  const scroller = useRef<HTMLDivElement>(null);
  const targetLine = target?.line ?? null;
  const targetSeq = target?.seq ?? null;

  useEffect(() => {
    setLines([]);
    setLoading(true);
    setFollow(true);
    setExhausted(false);
    after.current = null;
  }, [runId, phase]);

  useEffect(() => {
    if (targetSeq !== null) {
      setFollow(false);
      setExtraPages(0);
    }
  }, [targetSeq]);

  const poll = useCallback(async (): Promise<void> => {
    if (inFlight.current) {
      return;
    }
    inFlight.current = true;
    try {
      const page = await api.getRunLogs(runId, {
        phase,
        after: after.current,
      });
      const previous = after.current;
      after.current = page.next_after ?? after.current;
      if (page.events.length > 0) {
        setLines((earlier) => [...earlier, ...page.events]);
      }
      setExhausted(
        page.events.length === 0 &&
          (page.next_after === null ||
            page.next_after === undefined ||
            page.next_after === previous)
      );
      setError(null);
    } catch (thrown) {
      setError(thrown);
    } finally {
      inFlight.current = false;
      setLoading(false);
    }
  }, [runId, phase]);

  useEffect(() => {
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;

    const tick = async (): Promise<void> => {
      await poll();
      if (cancelled || !live) {
        return;
      }
      timer = setTimeout(() => {
        void tick();
      }, intervalMs);
    };
    void tick();

    return () => {
      cancelled = true;
      if (timer !== undefined) {
        clearTimeout(timer);
      }
    };
  }, [poll, live, intervalMs]);

  const targetLoaded = targetLine !== null && lines.length >= targetLine;

  useEffect(() => {
    if (
      targetLine === null ||
      targetLoaded ||
      loading ||
      exhausted ||
      inFlight.current ||
      extraPages >= TARGET_PAGE_LIMIT
    ) {
      return;
    }
    setExtraPages((count) => count + 1);
    void poll();
  }, [targetLine, targetLoaded, loading, exhausted, extraPages, poll]);

  useEffect(() => {
    if (!targetLoaded || targetLine === null || scroller.current === null) {
      return;
    }
    const element = document.getElementById(logLineId(phase, targetLine));
    if (element !== null) {
      scroller.current.scrollTop = Math.max(
        0,
        element.offsetTop - scroller.current.clientHeight / 3
      );
    }
  }, [targetLoaded, targetLine, targetSeq, phase]);

  useEffect(() => {
    if (follow && scroller.current !== null) {
      scroller.current.scrollTop = scroller.current.scrollHeight;
    }
  }, [lines, follow]);

  const onScroll = (): void => {
    const element = scroller.current;
    if (element === null) {
      return;
    }
    const atBottom =
      element.scrollHeight - element.scrollTop - element.clientHeight < 8;
    if (atBottom !== follow) {
      setFollow(atBottom);
    }
  };

  const text = lines.map((line) => line.message).join('\n');

  return (
    <div className="overflow-hidden rounded-lg border border-line">
      <div className="sticky top-0 z-10 flex flex-wrap items-center justify-between gap-2 border-b border-line bg-panel px-2 py-1.5">
        <div className="flex items-center gap-2">{controls}</div>
        <div className="flex items-center gap-1 text-xs text-text-faint">
          <span className="px-1 tabular-nums">
            {lines.length} {lines.length === 1 ? 'line' : 'lines'}
          </span>
          {live ? (
            <span className="inline-flex items-center gap-1 px-1 text-running">
              <span
                aria-hidden="true"
                className="size-1.5 animate-pulse rounded-full bg-running"
              />
              Live
            </span>
          ) : null}
          <Button
            size="sm"
            variant="ghost"
            aria-pressed={wrap}
            onClick={() => {
              setWrap((value) => !value);
            }}
          >
            Wrap
          </Button>
          <Button
            size="sm"
            variant="ghost"
            aria-pressed={follow}
            onClick={() => {
              setFollow(true);
              if (scroller.current !== null) {
                scroller.current.scrollTop = scroller.current.scrollHeight;
              }
            }}
          >
            Follow
          </Button>
          <CopyButton value={text} subject="log" disabled={text === ''} />
        </div>
      </div>
      <ErrorNotice error={error} className="m-2" />
      <div
        ref={scroller}
        onScroll={onScroll}
        className="max-h-[60vh] min-h-48 overflow-auto bg-code"
      >
        <pre
          data-testid="run-logs"
          className={`p-3 font-mono text-xs leading-relaxed text-code-text ${
            wrap ? 'whitespace-pre-wrap' : ''
          }`}
          style={{ counterReset: 'log' }}
        >
          {lines.map((line, index) => (
            <span
              key={`${String(line.timestamp)}-${String(index)}`}
              id={logLineId(phase, index + 1)}
              data-highlighted={index + 1 === targetLine ? 'true' : undefined}
              className={`log-line block ${
                index + 1 === targetLine
                  ? 'bg-danger-soft/20 outline outline-1 outline-danger-line'
                  : ''
              }`}
            >
              {line.message}
              {'\n'}
            </span>
          ))}
        </pre>
        {loading ? (
          <div className="flex items-center gap-2 px-3 pb-3 text-xs text-code-muted">
            <Spinner
              label="Loading the logs"
              size="sm"
              className="text-code-text [--wp-color-border:var(--color-code-line)]"
            />
            Loading the logs
          </div>
        ) : lines.length === 0 ? (
          <p className="px-3 pb-3 text-xs text-code-muted">
            {live ? 'Waiting for output.' : 'No output was recorded.'}
          </p>
        ) : null}
      </div>
    </div>
  );
}
