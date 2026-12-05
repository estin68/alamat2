import { dispatchSurveyGoogle, readStreetFrame, requestAddress } from './addressApi.js';
import { abortable } from './addressStreetSearch.js';
import { getGoogleKey, loadGoogleMaps } from './googleMaps.js';
import { createStreetWalk } from './streetWalk.js';
import { browserSurveySignal, finishBrowserSurvey, withBrowserSurvey } from './surveyBrowserWork.js';

const PAUSE_REASONS = {
  google_budget: '本轮 Google 请求已达上限。', openai_budget: '本轮 OpenAI 请求已达上限。',
  google_denied: 'Google 拒绝了街景请求。', google_quota: 'Google 街景配额已用尽。',
  google_unavailable: 'Google 街景暂时无法连接。', google_invalid_image: 'Google 返回的街景图无法读取。',
  missing_configuration: '请在门牌服务中启用 Google 街景演示并配置 Google 和 OpenAI 密钥。',
  pilot_no_new_door: '两段试跑没有新增核对门口，全区尚未展开。', pilot_incomplete: '两侧试跑覆盖尚未完成。',
  pilot_conflict: '试跑中的门牌或位置存在冲突。', pilot_review_required: '试跑新增门口等待独立核对。',
  pilot_false_positive: '独立核对发现错户。', area_scope_required: '全区影像分析授权范围待确认。',
  user_paused: '调查已暂停。', global_hold: '自动找门牌已暂停。可在「调查进度」里开启。',
  parent_paused: '所属的全区调查已暂停。',
  engine_error: '调查执行失败，已保留上个检查点。',
  trial_google_budget: '本次试跑的 Google 请求额度已用完，已保留进度。',
  trial_openai_budget: '本次试跑的 OpenAI 请求额度已用完，已保留进度。',
};

export function pauseReason(reason) {
  return PAUSE_REASONS[reason] ?? '调查已暂停，进度已保留。';
}

function unconfirmedPause(jobId) {
  const error = new Error('后台尚未确认暂停，任务可能仍在发送请求。');
  error.pauseJobId = jobId ?? null;
  return error;
}

export async function pauseSurveyJob(jobId) {
  try {
    const snapshot = await requestAddress('investigate', { operation: 'pause', jobId }, AbortSignal.timeout(8000));
    if (snapshot.jobId === jobId && ['paused', 'complete'].includes(snapshot.status)) {
      globalThis.window?.dispatchEvent(new Event('alamat-survey-change'));
      return { entrances: [], ...snapshot.result, jobId, ...(snapshot.status === 'paused' && {
        status: 'paused', reason: snapshot.reason, budget: snapshot.budget, sourceEngine: 'google_survey',
      }) };
    }
  } catch { /* A lost response leaves the state of this job unknown. */ }
  throw unconfirmedPause(jobId);
}

export async function investigateAddress(payload, signal, onProgress = () => {}) {
  let jobId = payload.jobId;
  let complete = false;
  let durable = Boolean(jobId?.startsWith('gs-'));
  let continuation;
  const survey = ['survey', 'survey-area', 'street-frontage'].includes(payload.operation);
  const streetWalk = createStreetWalk({ readFrame: (url, street, stepSignal, options) =>
    readStreetFrame(url, street, stepSignal, { ...options, jobId }) });
  try {
    signal.throwIfAborted();
    // Keep the handshake alive so a pause during startup still has a job to cancel.
    const started = await requestAddress('investigate', { ...payload, browserStreet: !survey && Boolean(getGoogleKey()) },
      AbortSignal.timeout(20_000));
    durable = started.durable === true || durable;
    jobId = started.jobId ?? jobId;
    if (jobId && payload.operation !== 'poll') globalThis.window?.dispatchEvent(new Event('alamat-survey-change'));
    function finished(status) {
      if (status.status === 'paused') {
        complete = true;
        return { entrances: [], ...status.result, status: 'paused', jobId, reason: status.reason, budget: status.budget,
          sourceEngine: 'google_survey' };
      }
      if (status.status !== 'complete') return null;
      complete = true;
      continuation = status.result.browserJobId;
      return { entrances: [], ...status.result, streetObservations: streetWalk.readings(status.result.streetWalk?.views ?? []) };
    }
    const available = finished(started);
    if (available) { signal.throwIfAborted(); return available; }
    if (started.status !== 'running') {
      signal.throwIfAborted();
      return { entrances: [], ...started };
    }
    jobId = started.jobId;
    signal.throwIfAborted();
    let reconnectDelay = 650;
    while (true) {
      let status;
      try {
        status = await requestAddress('investigate', { operation: 'poll', jobId }, signal);
        reconnectDelay = 650;
      } catch (err) {
        signal.throwIfAborted();
        if (!durable || err.status >= 400 && err.status < 500) throw err;
        onProgress('正在重新连接门牌服务，已查进度保存在本机。', []);
        await new Promise((resolve) => setTimeout(resolve, reconnectDelay));
        reconnectDelay = Math.min(4000, reconnectDelay * 2);
        continue;
      }
      const result = finished(status);
      if (result) return result;
      if (status.status !== 'running') throw new Error('调查已结束，请重试。');
      onProgress(status.progress, status.checkedViews ?? [], status.knownEntrances, status.surveyReports, status.surveyReport,
        status.frontageResult);
      if (status.action) {
        const stepSignal = AbortSignal.any([signal, AbortSignal.timeout(17_000)]);
        const observation = await browserSurveySignal(stepSignal, jobId).then(guarded => streetWalk.act(status.action, guarded))
          .catch(() => ({ status: 'frame_failed' }));
        signal.throwIfAborted();
        await requestAddress('investigate', { operation: 'observe', jobId, stepId: status.action.stepId, observation }, signal);
        continue;
      }
      await new Promise((resolve) => setTimeout(resolve, 650));
      signal.throwIfAborted();
    }
  } catch (error) {
    if (signal.reason === 'explicit-pause' && (durable || (survey && !jobId))) {
      if (!jobId) throw unconfirmedPause(null);
      return pauseSurveyJob(jobId);
    }
    throw error;
  } finally {
    if (continuation && signal.aborted) await finishBrowserSurvey(continuation, true);
    if (jobId && !complete && !durable) {
      try {
        await requestAddress('investigate', { operation: 'cancel', jobId }, AbortSignal.timeout(3000));
        if (signal.aborted && survey) {
          const finishing = AbortSignal.timeout(32_000);
          while (!finishing.aborted) {
            const status = await requestAddress('investigate', { operation: 'poll', jobId }, finishing);
            if (status.status !== 'running') break;
            await new Promise((resolve) => setTimeout(resolve, 650));
          }
        }
      } catch {
        // Keep the original error or cancellation when the local service has gone away.
      }
    }
  }
}

export async function googleInvestigationSeed(input, signal) {
  if (!getGoogleKey()) return null;
  const label = typeof input === 'string' ? input : '框选区域';
  return withBrowserSurvey(signal, label, async guarded => {
    try { return await abortable(guarded, () => resolveGoogleSeed(input, guarded)); }
    catch {
      guarded.throwIfAborted();
      return null;
    }
  });
}

async function resolveGoogleSeed(input, signal) {
  const key = getGoogleKey();
  if (!key) return null;
  const sdk = await loadGoogleMaps(key);
  signal.throwIfAborted();
  const { Geocoder } = await sdk.importLibrary('geocoding');
  signal.throwIfAborted();
  const request = typeof input === 'string'
    ? { address: input, region: 'my', componentRestrictions: { country: 'MY' } } : { location: input };
  const { results } = await dispatchSurveyGoogle(signal, () => new Geocoder().geocode(request));
  signal.throwIfAborted();
  for (const item of results) {
    const component = (type) => item.address_components.find(({ types }) => types.includes(type));
    const postcode = component('postal_code')?.long_name;
    const street = component('route')?.long_name;
    if (!postcode || !street || component('country')?.short_name !== 'MY') continue;
    const locality = ['neighborhood', 'sublocality_level_1', 'sublocality']
      .map((type) => component(type)?.long_name).find(Boolean) ?? '';
    const city = component('locality')?.long_name ?? '';
    const houseNumber = typeof input === 'string'
      ? input.trim().match(/^(?:(?:no\.?|nombor)\s*)?(\d{1,8}[a-z]?)\b/i)?.[1]?.toUpperCase() : undefined;
    return { country: 'MY', postcode, street, locality, city, houseNumber, point: item.geometry.location.toJSON() };
  }
  return null;
}
