import { useEffect, useEffectEvent, useRef, useState } from 'react';
import { CaptureConnectionError, captureArea, readCapture, readCapturedOsm, readCapturedStreet, stopCapture, watchPendingCapture, watchSavedCapture } from './aleph.js';
import { rememberPendingCapture } from './mapSession.js';
import { readOsm } from './osm.js';

function captureProgress(job) {
  if (job.stopping) return '正在停止采集…';
  const count = job.total ? ` · ${job.done} / ${job.total}` : '';
  if (['Finding frontage road', 'Indexing OSM roads', 'Reading roads'].includes(job.phase)) return '正在查找选区旁的道路…';
  if (job.phase === 'Finding panoramas' || job.phase === 'Matching panoramas') return '正在查找沿路的街景点…';
  if (job.phase === 'Finding 3D mesh nodes') return '正在查找选区的 Google Earth 3D 模型…';
  if (job.phase === 'Street View') return `正在采集街景${count}`;
  if (job.phase === 'Satellite') return `正在下载卫星瓦片${count}`;
  if (job.phase === '3D mesh') return `正在下载 3D 模型${count}`;
  if (job.phase?.startsWith('Building satellite.')) return `正在拼接卫星图${count}`;
  if (job.phase === 'Saving satellite.tif') return '正在保存卫星 GeoTIFF…';
  if (job.phase === 'Building mesh.glb') return `正在生成 mesh.glb${count}`;
  if (job.kind === 'plan') return '正在准备采集…';
  if (job.phase === 'Downloading terrain tiles') {
    return `正在下载地形瓦片${count}`;
  }
  if (job.phase === 'Building terrain.tif') return '正在生成地形 GeoTIFF…';
  if (job.unit === 'bytes') {
    const downloaded = (job.done / 1_000_000).toFixed(1);
    const total = job.total ? ` / ${(job.total / 1_000_000).toFixed(1)}` : '';
    return `正在下载地区 OSM 数据 · ${downloaded}${total} MB`;
  }
  return job.phase === 'Finding Geofabrik region' ? '正在查找地区 OSM 数据…' : '正在提取选区内的 OSM 数据…';
}

function resultMessage(result) {
  switch (result.state) {
    case 'complete': return '采集完成。';
    case 'stopped': return '已停止采集。';
    case 'planned': return '规划已保存。可在采集控制台开始下载。';
    case 'interrupted': return '采集已中断。可在采集控制台继续未完成的任务。';
    case 'running': return '正在采集。可打开采集控制台查看进度。';
    default: return result.error || '采集失败。';
  }
}

export function useAlephCapture({ captureId: initialCaptureId, pendingCapture, showOsm: restoreOsm }, onLayer) {
  const [latestCaptureId, setLatestCaptureId] = useState(initialCaptureId);
  const [capture, setCapture] = useState(initialCaptureId || pendingCapture ? {
    state: 'running', message: '正在恢复采集结果…',
  } : null);
  const activeCapture = useRef(null);
  const pendingRequest = useRef(pendingCapture);

  function savePending(request) {
    pendingRequest.current = request;
    rememberPendingCapture(request);
  }

  async function runCapture(task, { initialId, area, pending, signal, showOsm = true }) {
    if (activeCapture.current) return;
    const run = { signal, pending: pending ? { ...pending } : null, cancelPlan: pending?.cancelPlan ?? false,
      stopRequested: false, stopError: '', stopJobId: null };
    activeCapture.current = run;
    let captureId = initialId;
    let disconnected = false;
    if (initialId) setLatestCaptureId(initialId);
    setCapture({ state: 'running', message: initialId || signal ? '正在恢复采集结果…' : '正在连接 alamat 采集服务…', area });

    function rememberFolder(id) {
      if (!id || id === captureId) return;
      captureId = id;
      if (run.pending) {
        run.pending.captureId = id;
        savePending(run.pending);
      }
      setLatestCaptureId(id);
    }

    try {
      const finished = await task((job) => {
        if (signal?.aborted) return;
        rememberFolder(job.capture);
        const running = job.state === 'running' && !job.stopping;
        if (running && run.cancelPlan && run.stopJobId !== job.id) {
          run.stopRequested = true;
          run.stopError = '';
        }
        if (running && run.stopRequested) void requestStop(run, job.id, job.capture);
        setCapture({
          state: 'running', captureId, area,
          message: run.stopRequested ? '正在停止采集…' : captureProgress(job),
          jobId: running && !run.stopRequested ? job.id : null,
          stopError: run.stopError,
        });
      }, () => run.cancelPlan);
      if (signal?.aborted) return;
      rememberFolder(finished?.capture);
      if (!captureId) {
        setCapture({ state: 'stopped', message: '已停止采集。', area });
        return;
      }
      const result = await readCapture(captureId, signal);
      if (signal?.aborted) return;
      setLatestCaptureId(captureId);
      const hasOsm = result.files['map.osm'];
      const hasStreet = Boolean(result.stages?.streetview);
      if (hasOsm || hasStreet) setCapture({ state: 'running', message: '正在加载采集结果…', captureId, area });
      const [osm, street] = await Promise.allSettled([
        hasOsm ? readCapturedOsm(captureId, signal).then((data) => readOsm(data, 'alamat · OSM 采集')) : null,
        hasStreet ? readCapturedStreet(captureId, signal) : null,
      ]);
      if (signal?.aborted) return;
      if (osm.status === 'fulfilled' && osm.value) onLayer(osm.value, captureId, showOsm);
      const points = street.status === 'fulfilled' ? street.value ?? [] : [];
      setCapture({
        state: result.state === 'running' ? 'detached' : result.state,
        message: resultMessage(result),
        captureId, files: result.files, stages: result.stages, area,
        overlayError: osm.status === 'rejected' ? osm.reason?.message || '无法在地图上打开这份 OSM 数据。' : '',
        streetview: hasStreet ? {
          points,
          error: street.status === 'rejected' ? '无法读取采集的街景点。请从采集记录重新打开。' : '',
        } : null,
        terrain: result.files['terrain.tif'] && result.stages?.terrain
          ? { captureId, bounds: result.bounds, ...result.stages.terrain } : null,
        satellite: result.stages?.satellite?.done
          ? { captureId, bounds: result.bounds, hasPng: Boolean(result.files['satellite.png']), ...result.stages.satellite } : null,
      });
    } catch (error) {
      if (!signal?.aborted) {
        disconnected = Boolean(pending) && error instanceof CaptureConnectionError;
        const message = error.message || '采集失败。';
        setCapture({ state: disconnected ? 'detached' : 'failed', captureId, area, canReconnect: disconnected, message });
      }
    } finally {
      if (activeCapture.current === run) {
        if (pending && !disconnected && !signal?.aborted) savePending(null);
        activeCapture.current = null;
      }
    }
  }

  function resumePending(signal, showOsm = true) {
    const pending = pendingRequest.current;
    if (!pending) return;
    return runCapture((onProgress, stopRequested) => watchPendingCapture(pending, onProgress, stopRequested, signal),
      { initialId: pending.captureId, area: pending.area, pending, signal, showOsm });
  }

  const restoreCapture = useEffectEvent((signal) => {
    if (pendingCapture) return resumePending(signal, restoreOsm);
    return runCapture((onProgress) => watchSavedCapture(initialCaptureId, onProgress, signal),
      { initialId: initialCaptureId, signal, showOsm: restoreOsm });
  });

  useEffect(() => {
    if (!initialCaptureId && !pendingCapture) return;
    const controller = new AbortController();
    restoreCapture(controller.signal);
    return () => {
      controller.abort();
      if (activeCapture.current?.signal === controller.signal) activeCapture.current = null;
    };
  }, [initialCaptureId, pendingCapture]);

  function start(area, sources, streetMode = 'sphere', frontagePath) {
    if (!area || !sources.length || activeCapture.current) return;
    const unresolved = pendingRequest.current;
    if (unresolved) {
      setCapture({ state: 'detached', area: unresolved.area, captureId: unresolved.captureId, canReconnect: true,
        message: '上一次采集尚待恢复。请点「重新连接采集」查看进度。' });
      return;
    }
    const pending = { requestId: crypto.randomUUID(), area };
    savePending(pending);
    runCapture((onProgress, stopRequested) => captureArea(area, sources, streetMode, onProgress, {
      frontagePath, requestId: pending.requestId, stopRequested,
    }), { area, pending });
  }

  function openSaved(captureId, area) {
    runCapture((onProgress) => watchSavedCapture(captureId, onProgress), { initialId: captureId, area });
  }

  async function requestStop(run, jobId, captureId) {
    if (run.stopJobId === jobId) return;
    run.stopJobId = jobId;
    try {
      await stopCapture(jobId, captureId, run.pending?.requestId);
    } catch (error) {
      if (activeCapture.current === run && run.stopJobId === jobId) {
        run.stopRequested = false;
        run.stopError = error.message;
      }
    }
  }

  function stop() {
    const run = activeCapture.current;
    if (!capture?.jobId || !run || run.stopRequested) return;
    if (!capture.captureId) {
      run.cancelPlan = true;
      if (run.pending) {
        run.pending.cancelPlan = true;
        savePending(run.pending);
      }
    }
    run.stopRequested = true;
    run.stopError = '';
    run.stopJobId = null;
    setCapture((current) => ({ ...current, jobId: null, message: '正在请求停止…' }));
    void requestStop(run, capture.jobId, capture.captureId);
  }

  return { capture, latestCaptureId, start, openSaved, stop, reconnect: () => resumePending() };
}
