import { bindSurveyJob, requestAddress } from './addressApi.js';

let globalPause = new AbortController();
let version = 0;
let lastStop = 0;
let latest;
const jobs = new Map();

export function syncBrowserSurveys(snapshot) {
  if (snapshot.version < version || (snapshot.version === latest?.version && snapshot.sampledAt < latest?.sampledAt)) return false;
  latest = snapshot;
  version = snapshot.version ?? version;
  if (snapshot.held || snapshot.lastStop > lastStop) globalPause.abort('global_hold');
  lastStop = snapshot.lastStop ?? lastStop;
  if (!snapshot.held && globalPause.signal.aborted) globalPause = new AbortController();
  for (const [id, controller] of jobs) {
    const state = snapshot.jobs.find(job => job.jobId === id)?.state;
    if (state !== 'running' && (state || !snapshot.sampledAt || snapshot.sampledAt >= controller.since)) {
      controller.abort('survey_stopped');
      jobs.delete(id);
    }
  }
  return true;
}

// Legacy browser-driven camera work shares the stop switch with durable server jobs.
export async function browserSurveySignal(signal, jobId) {
  const previous = globalPause.signal;
  const alreadyHeld = previous.aborted;
  const previousJob = jobs.get(jobId)?.signal;
  let snapshot = await requestAddress('investigate', { operation: 'survey-activity' }, signal);
  if (typeof snapshot.held !== 'boolean' || !Array.isArray(snapshot.jobs)) throw new Error('无法确认调查开关状态。');
  if (!alreadyHeld) previous.throwIfAborted();
  previousJob?.throwIfAborted();
  if (!syncBrowserSurveys(snapshot)) snapshot = latest;
  if (!alreadyHeld) previous.throwIfAborted();
  const signals = [signal, globalPause.signal];
  globalPause.signal.throwIfAborted();
  if (jobId) {
    if (!snapshot.jobs.some(job => job.jobId === jobId && job.state === 'running')) throw new DOMException('调查已停止。', 'AbortError');
    if (!jobs.has(jobId)) {
      const controller = new AbortController();
      controller.since = snapshot.sampledAt ?? 0;
      jobs.set(jobId, controller);
    }
    signals.push(jobs.get(jobId).signal);
  }
  const combined = AbortSignal.any(signals);
  combined.throwIfAborted();
  const owner = jobs.get(jobId);
  return owner ? bindSurveyJob(combined, { id: jobId, stop: reason => owner.abort(reason) }) : combined;
}

export async function finishBrowserSurvey(jobId, stopped) {
  if (!jobId) return;
  try {
    await requestAddress('investigate', { operation: 'browser-finish', jobId, stopped }, AbortSignal.timeout(3000));
  } catch {
    // The server expires a disconnected browser task. Its next dispatch still requires a live reservation.
  } finally {
    jobs.delete(jobId);
    globalThis.window?.dispatchEvent(new Event('alamat-survey-change'));
  }
}

export async function beginBrowserSurvey(signal, label, ownerId) {
  let jobId = ownerId;
  try {
    if (!jobId) {
      signal = await browserSurveySignal(signal);
      const start = await requestAddress('investigate', { operation: 'browser-start', label, lastStop },
        AbortSignal.timeout(8000));
      if (start.status !== 'running' || !start.jobId) throw new Error(start.reason || '调查未能启动。');
      jobId = start.jobId;
      globalThis.window?.dispatchEvent(new Event('alamat-survey-change'));
    }
    signal.throwIfAborted();
    const guarded = await browserSurveySignal(signal, jobId);
    return { signal: guarded, jobId };
  } catch (error) {
    await finishBrowserSurvey(jobId, true);
    throw error;
  }
}

export async function withBrowserSurvey(signal, label, work) {
  const session = await beginBrowserSurvey(signal, label);
  try {
    return await work(session.signal);
  } finally {
    await finishBrowserSurvey(session.jobId, session.signal.aborted);
  }
}
