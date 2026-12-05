import { areaFeature } from './area.js';

export const dashboardUrl = __ALEPH_DASHBOARD_ORIGIN__;
const unavailable = '无法连接本机 alamat 采集服务。请在项目目录运行 npm run capture:server。';
const streetImage = /^streetview\/photos\/[0-9]{6,}_[A-Za-z0-9_-]+\.(?:jpg|png)$/;
const waitForPoll = () => new Promise((resolve) => setTimeout(resolve, 750));

export class CaptureConnectionError extends Error {}

async function request(path, body, signal) {
  let response;
  const timeout = AbortSignal.timeout(30_000);
  try {
    response = await fetch(`/api/aleph/${path}`, {
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
      ...(body && {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      }),
    });
  } catch {
    signal?.throwIfAborted();
    throw new CaptureConnectionError(unavailable);
  }

  if (response.status === 409) {
    throw new Error('alamat 正在运行另一项采集任务。可在采集控制台查看进度。');
  }
  if (!response.ok) {
    const data = await response.json().catch(() => null);
    if (response.status >= 500) throw new CaptureConnectionError(data?.error || unavailable);
    throw new Error(data?.error || unavailable);
  }
  return response;
}

async function jobRequest(path, body, signal) {
  const response = await request(path, body, signal);
  if (!response.headers.get('content-type')?.includes('application/json')) {
    throw new Error('本机采集接口不可用。请通过 npm run dev 启动地图。');
  }
  try {
    return await response.json();
  } catch {
    signal?.throwIfAborted();
    throw new CaptureConnectionError('采集服务的响应未完整收到。');
  }
}

async function readJob(signal) {
  try {
    return await jobRequest('job', undefined, signal);
  } catch {
    signal?.throwIfAborted();
    await waitForPoll();
    return jobRequest('job', undefined, signal);
  }
}

function readCaptureForRequest(requestId, signal) {
  return jobRequest(`capture-request/${encodeURIComponent(requestId)}`, undefined, signal);
}

async function waitForJob(started, onProgress, signal) {
  let job = started;
  while (job && job.id === started.id && job.kind === started.kind && job.capture === started.capture
    && job.requestId === started.requestId) {
    onProgress(job);
    if (['done', 'stopped', 'failed'].includes(job.state)) return job;
    await waitForPoll();
    job = await readJob(signal);
  }
  if (started.kind === 'plan' && started.requestId) {
    if (job?.requestId === started.requestId && job.kind === 'capture') return job;
    const saved = await readCaptureForRequest(started.requestId, signal);
    if (saved?.capture) return saved;
  }
  // Completed downloads have a saved manifest even after a new job replaces them.
  if (started.kind === 'capture' && started.capture) return started;
  throw new Error('当前采集任务已变更。可在采集控制台查看记录。');
}

export function captureFile(captureId, filename) {
  return `/api/aleph/captures/${encodeURIComponent(captureId)}/files/${filename}`;
}

function captureOptions(sources, streetMode) {
  const fullSphere = streetMode === 'sphere';
  return {
    include: sources,
    ...(sources.includes('satellite') && { satellite_zoom: 20 }),
    ...(sources.includes('streetview') && { full_sphere: fullSphere, sphere_zoom: 2, step: 35, streetview_workers: 2 }),
  };
}

export function alephCommand(area, sources, streetMode) {
  const [ring] = areaFeature(area).geometry.coordinates;
  const coordinates = area.type === 'rectangle'
    ? [ring[0][1], ring[0][0], ring[2][1], ring[2][0]]
    : ring.slice(0, -1).flatMap(([longitude, latitude]) => [latitude, longitude]);
  const shape = area.type === 'rectangle' ? '--bbox' : '--polygon';
  const options = captureOptions(sources, streetMode);
  const street = sources.includes('streetview')
    ? ` --step ${options.step} --streetview-workers ${options.streetview_workers}${options.full_sphere ? ` --full-sphere --sphere-zoom ${options.sphere_zoom}` : ''}`
    : '';
  const satellite = options.satellite_zoom ? ` --satellite-zoom ${options.satellite_zoom}` : '';
  return `npm run capture -- ${shape} ${coordinates.join(' ')} --sources ${sources.join(' ')}${satellite}${street}`;
}

async function finishPlan(planned, onProgress, stopRequested, signal) {
  const plan = await waitForJob(planned, onProgress, signal);
  if (plan.kind === 'capture') return waitForJob(plan, onProgress, signal);
  if (plan.capture) return plan;
  if (plan.state === 'stopped' || plan.stopping || stopRequested()) return null;
  if (/No mapped roads/.test(plan.error ?? '')) throw new Error('选区内没有匹配到可用于采集的道路。可以用「在线街景」查看附近道路。');
  if (plan.state === 'failed') throw new Error(plan.error || '无法准备采集。');

  const body = { plan: plan.id, ...(plan.requestId && { requestId: plan.requestId }) };
  let started;
  for (let attempt = 0; ; attempt += 1) {
    try {
      started = await jobRequest('capture', body, signal);
      break;
    } catch (error) {
      if (!plan.requestId) throw error;
      // A stale plan or missing response can still have a matching live job or saved capture.
      const current = await readJob(signal).catch((failure) => {
        signal?.throwIfAborted();
        throw new CaptureConnectionError(failure.message);
      });
      if (current?.requestId === plan.requestId) {
        if (current.kind === 'capture') {
          started = current;
          break;
        }
        if (stopRequested() || current.stopping || current.state === 'stopped') return null;
        if (attempt === 0 && error instanceof CaptureConnectionError && current.id === plan.id && current.state === 'done') continue;
      }
      const saved = await readCaptureForRequest(plan.requestId, signal);
      if (saved?.capture) return saved;
      throw error;
    }
  }
  return waitForJob(started, onProgress, signal);
}

export async function captureArea(area, sources, streetMode, onProgress, { frontagePath, requestId, stopRequested = () => false } = {}) {
  const [ring] = areaFeature(area).geometry.coordinates;
  const options = captureOptions(sources, streetMode);
  const frontage = sources.includes('streetview');
  const planned = await jobRequest('plan', {
    polygon: ring.slice(0, -1), options, frontage,
    ...(frontage && frontagePath && { frontagePath }),
    ...(requestId && { requestId }),
  });
  return finishPlan(planned, onProgress, stopRequested);
}

export async function watchPendingCapture({ requestId, captureId }, onProgress, stopRequested, signal) {
  const job = await readJob(signal);
  if (!job || job.requestId !== requestId) {
    if (captureId) return { capture: captureId };
    const saved = await readCaptureForRequest(requestId, signal);
    if (saved?.capture) return saved;
    throw new Error('原采集任务已不在运行。可从「采集记录」查看已保存的结果。');
  }
  if (job.kind === 'capture') return waitForJob(job, onProgress, signal);
  return finishPlan(job, onProgress, stopRequested, signal);
}

export async function watchSavedCapture(captureId, onProgress, signal) {
  const job = await readJob(signal);
  if (job?.capture === captureId && job.state === 'running') await waitForJob(job, onProgress, signal);
}

export function listCaptures(signal) {
  return jobRequest('captures', undefined, signal);
}

export function readCapture(captureId, signal) {
  return jobRequest(`captures/${encodeURIComponent(captureId)}`, undefined, signal);
}

export async function readCapturedOsm(captureId, signal) {
  const response = await request(`captures/${encodeURIComponent(captureId)}/files/map.osm`, undefined, signal);
  return response.text();
}

export async function readCapturedStreet(captureId, signal) {
  const { features } = await jobRequest(`captures/${encodeURIComponent(captureId)}/photos`, undefined, signal);
  return features.flatMap(({ geometry, properties }) => {
    const [lng, lat] = geometry?.coordinates ?? [];
    const { filename, sequence, path_name: road, imagery_date: date, side, pano_id: panoId } = properties ?? {};
    if (geometry?.type !== 'Point' || ![lng, lat].every(Number.isFinite) || Math.abs(lng) > 180 || Math.abs(lat) > 90
      || !Number.isSafeInteger(sequence) || sequence < 1 || !streetImage.test(filename)) return [];
    return [{ sequence, coordinates: [lng, lat], road, date, side, panoId, sphere: /_sphere\.(?:jpg|png)$/.test(filename), url: captureFile(captureId, filename) }];
  }).sort((a, b) => a.sequence - b.sequence);
}

export function stopCapture(id, captureId, requestId) {
  return jobRequest('stop', { job: id, capture: captureId ?? null, ...(requestId && { requestId }) });
}
