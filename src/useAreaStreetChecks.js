import { useEffect, useEffectEvent, useState } from 'react';
import { withBrowserSurvey } from './surveyBrowserWork.js';

const NO_RESULTS = new Map();

export function useAreaStreetChecks({ scope, street, targets, enabled, timeout, search }) {
  const [attempt, setAttempt] = useState(0);
  const [state, setState] = useState(null);
  const current = state?.scope === scope ? state : null;
  const results = current?.results ?? NO_RESULTS;
  const start = useEffectEvent((controller) => {
    const remaining = targets.filter(({ number }) => !results.has(number));
    if (!remaining.length) return;
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(timeout)]);
    const run = { scope, targets, results, attempt };
    setState({ ...run, running: true });
    withBrowserSurvey(signal, street || '框选门面', guarded => search(remaining, guarded)).catch(() => NO_RESULTS).then((completed) => {
      if (!controller.signal.aborted) {
        setState({ ...run, results: completed.size ? new Map([...results, ...completed]) : results, running: false });
      }
    });
  });

  useEffect(() => {
    if (!enabled || !targets.length) return;
    const controller = new AbortController();
    start(controller);
    return () => controller.abort();
  }, [enabled, scope, targets, timeout, attempt]);

  const pending = enabled && targets.some(({ number }) => !results.has(number));
  const running = pending && (current?.targets !== targets || current.attempt !== attempt || current.running);
  return { results, running, failed: pending && !running, retry: () => setAttempt((value) => value + 1) };
}
