// A read can request the next poll while work is active. Settled reads refresh
// on return to the tab or reconnection, without repeatedly loading old photos.
export function watchSurveyRead(read, onError) {
  const control = new AbortController();
  let timer, inFlight = false, failures = 0;

  async function refresh() {
    if (inFlight || control.signal.aborted) return;
    clearTimeout(timer);
    inFlight = true;
    let delay;
    try {
      delay = await read(control.signal);
      failures = 0;
    } catch (error) {
      if (control.signal.aborted) return;
      onError(error);
      if (!error.status || error.status >= 500) delay = Math.min(5000, 1000 * ++failures);
    } finally {
      inFlight = false;
      if (delay && !control.signal.aborted) timer = setTimeout(revisit, delay);
    }
  }

  function revisit() {
    if (!document.hidden) refresh();
  }
  window.addEventListener('focus', revisit);
  window.addEventListener('online', revisit);
  document.addEventListener('visibilitychange', revisit);
  refresh();
  return () => {
    control.abort();
    clearTimeout(timer);
    window.removeEventListener('focus', revisit);
    window.removeEventListener('online', revisit);
    document.removeEventListener('visibilitychange', revisit);
  };
}
