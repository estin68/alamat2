import { useEffect, useState } from 'react';
import { requestAddress } from './addressApi.js';
import { feedbackPhoto, photoFeedbackText, photoPage, photoReader, photoReadingText, photoReadRate, streetDescription, summarizePhotos } from '../server/survey_photo_info.js';

function photoRole(photo) {
  if (photo.viewRole === 'retake') return photo.readingSource === 'ocr' ? ' · 用户重拍 · 本地 OCR' : ' · 用户重拍';
  if (photo.viewRole === 'step') return ' · 沿街移动 · 待识别';
  if (photo.viewRole === 'detail') return ' · 近景补拍';
  if (photo.viewRole === 'wide_retry') return photo.doorVisible === false
    ? ' · 换角度广角（未定位屋内门）' : ' · 换角度入口广角';
  if (photo.viewRole === 'wide') return photo.doorVisible === false
    ? ' · 广角尝试（未定位屋内门）' : ' · 房屋入口广角';
  return '';
}

export function batchPhotoHref(run, page) {
  const origin = run.photos?.[0]?.href ? new URL(run.photos[0].href).origin : 'http://127.0.0.1:8101';
  const url = new URL(run.batchHref ?? `${origin}/alamat/survey-photo-batch/${run.jobId}.html?from=1&count=16`);
  if (page) {
    url.searchParams.set('from', page.first);
    url.searchParams.set('count', page.count);
  }
  return url.href;
}

export function BatchPhotoLinks({ current, href, linked, counts, reviewedPlates = [] }) {
  const { first, count } = photoPage(new URL(href).searchParams);
  const photos = current?.photos.slice(first - 1, first - 1 + count) ?? [];
  const { readings, candidates, readFrames, reviewedFrames, confirmed, corrected } = summarizePhotos(photos);
  const totals = current && summarizePhotos(current.photos);
  const storedNumbers = reviewedPlates.filter((plate) => (plate.surveyStreet ?? plate.street) === current?.street
    && readings.has(plate.plateText)).map((plate) => plate.plateText);
  return <>
    <a className="selection-photos-batch" href={href} target="_blank" rel="noreferrer">
      查看{linked ? '本批' : '最近一批'}{photos?.length ? ` ${photos.length} 张` : ''}照片与反馈
    </a>
    {totals && current.photos.length > 0 && <p><strong>本次取景读出率 {photoReadRate(totals)}</strong></p>}
    {totals && totals.analyzedFrames !== totals.fresh.analyzedFrames && <p>扣除重复画面后 {photoReadRate(totals.fresh)}</p>}
    {photos.length > 0 && <p>本页 {photos.length} 张照片中，{readFrames} 张读到号码。已反馈 {reviewedFrames} 张。</p>}
    {readings.size > 0 && <>
      <div className="photo-readings"><span>原图机器读数</span>{[...readings].map(([number, photo]) =>
        <a key={number} href={photo.href} target="_blank" rel="noreferrer"
          aria-label={`查看${photoReader(photo.readingSource)}读到 ${number} 的原图 · 照片 ${photo.index}`}>{number}</a>)}</div>
      <div className="photo-readings"><span>照片反馈</span>{[...readings].map(([number, photo]) =>
        <a key={number} href={feedbackPhoto(photo).href} target="_blank" rel="noreferrer">{number} 反馈</a>)}</div>
      {storedNumbers.length > 0 ?
        <p>其中 {storedNumbers.join('、')} 已有数据库复核记录。</p>
        : counts?.counted > 0 && counts.verified === 0 && !confirmed.length && <p>这些读数还没确认属于哪一户。</p>}
    </>}
    {candidates.size > 0 && <div className="photo-readings"><span>机器候选</span>{[...candidates].map(([number, photo]) =>
      <a key={number} href={photo.href} target="_blank" rel="noreferrer">{photoReader(photo.candidateSource)}候选 {number}</a>)}</div>}
    {(confirmed.length > 0 || corrected.length > 0) && <div className="photo-readings"><span>照片反馈</span>
      {[...confirmed, ...corrected].map((photo) =>
        <a key={photo.href} href={photo.href} target="_blank" rel="noreferrer">照片 {photo.index} · {photoFeedbackText(photo)}</a>)}</div>}
  </>;
}

function PhotoArchive({ run, href = batchPhotoHref(run) }) {
  return <details>
    <summary>{streetDescription(run)} · {run.photos.length} 张</summary>
    <a href={href} target="_blank" rel="noreferrer">批量复核与反馈</a>
    <ol>{run.photos.map((photo) => <li key={photo.id}>
      <a href={photo.href} target="_blank" rel="noreferrer">
        照片 {photo.index}{photoRole(photo)} · 朝向 {photo.heading}° · 视角 {photo.fov}° · {photoReadingText(photo)} · {photoFeedbackText(photo)}
      </a>
      {feedbackPhoto(photo) !== photo && <a href={feedbackPhoto(photo).href} target="_blank" rel="noreferrer">同角度复核图与反馈</a>}
      <code>{feedbackPhoto(photo).href}</code>
    </li>)}</ol>
  </details>;
}

export default function SelectionPhotos({ geometry, polling, preferredJobId, batchPage, counts, reviewedPlates, archiveOnly, children }) {
  const [version, setVersion] = useState(0);
  const [snapshot, setSnapshot] = useState(null);
  const [archive, setArchive] = useState(null);
  const result = snapshot?.geometry === geometry ? snapshot.result : null;
  const runs = result?.runs ?? [];
  const recent = preferredJobId ? runs.find((run) => run.jobId === preferredJobId) : runs[0];
  const needsArchive = Boolean(preferredJobId && (archiveOnly || (result && !recent)));

  useEffect(() => {
    if (archiveOnly) return;
    const controller = new AbortController();
    requestAddress('investigate', { operation: 'selection-photos', geometry }, controller.signal)
      .then((result) => { if (!controller.signal.aborted) setSnapshot({ geometry, result }); })
      .catch(() => { if (!controller.signal.aborted) setSnapshot({ geometry, result: { status: 'unavailable', runs: [] } }); });
    return () => controller.abort();
  }, [geometry, version, polling, archiveOnly]);

  useEffect(() => {
    if (!needsArchive) return;
    const controller = new AbortController();
    requestAddress('investigate', { operation: 'survey-photo-batch', jobId: preferredJobId }, controller.signal)
      .then((run) => { if (!controller.signal.aborted) setArchive({ jobId: preferredJobId, run }); })
      .catch(() => { if (!controller.signal.aborted) setArchive({ jobId: preferredJobId, failed: true }); });
    return () => controller.abort();
  }, [needsArchive, preferredJobId, version, polling]);

  useEffect(() => {
    const refresh = () => setVersion((value) => value + 1);
    window.addEventListener('focus', refresh);
    const timer = polling ? setInterval(refresh, 6000) : undefined;
    return () => { window.removeEventListener('focus', refresh); clearInterval(timer); };
  }, [polling]);

  const archived = needsArchive && archive?.jobId === preferredJobId ? archive : null;
  const current = recent ?? archived?.run;
  const run = current ?? (preferredJobId ? { jobId: preferredJobId } : null);
  const href = run && batchPhotoHref(run, batchPage);
  const history = runs.filter((run) => run.jobId !== current?.jobId);
  return <section className="selection-photos" aria-label="街景照片与反馈">
    <div className="selection-photos-heading"><strong>街景照片</strong>
      <button type="button" className="text-button" onClick={() => setVersion((v) => v + 1)}>刷新照片</button></div>
    {href && <BatchPhotoLinks current={current} href={href} linked={Boolean(preferredJobId)} counts={counts} reviewedPlates={reviewedPlates} />}
    {children}
    {(!result && !archiveOnly) || (needsArchive && !archived) ? <p role="status">正在读取照片记录…</p>
      : archived?.failed || (!current && result?.status === 'unavailable') ? <p role="status">照片记录暂时无法读取。</p>
        : !current?.photos.length && <p>这次选区还没有已拍照片。</p>}
    {current && !preferredJobId && <p>最近一次与选区重叠的取景 · {streetDescription(current)}</p>}
    {current?.photos.length > 0 && <details className="photo-archive">
      <summary>全部取景记录与单张链接</summary>
      <PhotoArchive run={current} href={href} />
      {history.length > 0 && <><p>与选区重叠的其他取景</p>
        {history.map((run) => <PhotoArchive key={run.jobId} run={run} />)}</>}
    </details>}
    {!current?.photos.length && history.length > 0 && <details className="photo-archive">
      <summary>与选区重叠的其他取景</summary>{history.map((run) => <PhotoArchive key={run.jobId} run={run} />)}
    </details>}
  </section>;
}
