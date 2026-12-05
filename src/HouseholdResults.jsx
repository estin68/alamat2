import { useCallback, useEffect, useEffectEvent, useState } from 'react';
import { requestAddress } from './addressApi.js';
import { evidencePhotoLabel, householdNumberingNote, householdProgress, householdScopeMessage, streetDescription } from '../server/survey_photo_info.js';

const reasons = {
  needs_anchors: '缺少能夹住这户的实读锚点', uncounted: '分户线仍需核对',
  duplicate_number: '多个户位出现相同号码', competing_evidence: '门牌归属有冲突',
  operator_photo_feedback: '照片已人工确认',
  paired_frontage: '两个独立机位定位到同一户', google_independent_views: '独立街景已核对',
  doorway_wall_photo: '门牌固定在屋门或紧邻的外墙。OCR 与视觉复读一致，广角中的屋门和特写中的门牌都对应这户。',
};
const visibility = {
  not_surveyed: '尚未单独取景', no_coverage: '此处缺可用街景', service_failed: '识别服务待重试',
  streetview_missing: '街景未拍到入口', unreadable: '未辨出门牌', entrance_unseen: '画面未确认屋门',
  unassigned: '照片有读数，归属待核', read: '实读已归户',
};

export function useHouseholdReport(geometry, street, visible, polling, jobId) {
  const [snapshot, setSnapshot] = useState(null);
  const [version, setVersion] = useState(0);
  const refresh = useCallback(() => setVersion((v) => v + 1), []);
  useEffect(() => {
    if (!visible) return;
    const controller = new AbortController();
    const scope = jobId ? { jobId } : { geometry, street };
    requestAddress('investigate', { operation: 'survey-households', ...scope }, controller.signal)
      .then((report) => { if (!controller.signal.aborted) setSnapshot({ geometry, street, jobId, report }); })
      .catch(() => { if (!controller.signal.aborted) setSnapshot({ geometry, street, jobId, failed: true }); });
    return () => controller.abort();
  }, [geometry, street, visible, version, jobId, polling]);
  useEffect(() => {
    if (!visible) return;
    window.addEventListener('focus', refresh);
    const timer = polling ? setInterval(refresh, 8000) : undefined;
    return () => { window.removeEventListener('focus', refresh); clearInterval(timer); };
  }, [visible, polling, refresh]);
  const current = snapshot && snapshot.geometry === geometry && snapshot.street === street && snapshot.jobId === jobId ? snapshot : {};
  return { ...current, refresh };
}

function photoLink(p, text) {
  const source = { ocr: '本地 OCR', openai: 'OpenAI 视觉', operator: '人工复核' }[p.source];
  return <a key={p.href} href={p.href} target="_blank" rel="noreferrer">{text}{source && ` · ${source}`}</a>;
}

export function revealResultRow(row) {
  if (!row) return;
  for (let details = row.closest('details'); details; details = details.parentElement?.closest('details')) {
    details.open = true;
  }
  row.scrollIntoView({ block: 'nearest' });
}

export function HouseholdSummary({ report, scope, refresh }) {
  const c = report.counts;
  const scopeMessage = householdScopeMessage(report);
  return <section className="household-summary" aria-label={`${scope}门牌进度`}>
    <div className="household-scope"><strong>{scope}{report.street && ` · ${streetDescription(report)}`}</strong>
      <button type="button" className="text-button" onClick={refresh} aria-label="刷新户位结果">刷新</button></div>
    {scopeMessage ? <p className="household-gap">{scopeMessage}</p> : <>
      <p className="household-total"><b>{c.counted}</b> 户中，<b>{c.verified}</b> 户已对上门牌</p>
      <p className="household-statuses"><span>按邻户推测 {c.inferred} 户</span><span>待查 {c.pending} 户</span>
        {c.conflict > 0 && <span className="household-conflict">归属冲突 {c.conflict} 户</span>}</p>
    </>}
    {report.households?.some((s) => s.suggestion) && <p className="household-gap">待查户位中有待核算式，展开「逐户查看」可核对两端照片。</p>}
    {c.gap > 0 && <p className="household-gap">另有 {c.gap} 段尚未分清户数。</p>}
    {report.missingImagery.length > 0 && <p className="household-gap">{scope}有 {report.missingImagery.length} 处缺少卫星影像。</p>}
  </section>;
}

export function RegistryPlateResults({ plates, map, Marker, visible }) {
  useEffect(() => {
    if (!map || !Marker || !visible) return;
    const markers = plates.flatMap((plate) => {
      const point = plate.frontageEstimate?.point;
      if (!point || !plate.reviewHref) return [];
      const link = document.createElement('a');
      link.className = 'address-marker registry-plate-marker';
      link.textContent = `已存 ${plate.plateText}`;
      link.title = `数据库已核对 ${plate.plateText}，位置为估算。查看原复核记录`;
      link.setAttribute('aria-label', link.title);
      link.href = plate.reviewHref;
      link.target = '_blank';
      link.rel = 'noreferrer';
      link.addEventListener('click', (event) => event.stopPropagation());
      return [new Marker({ element: link }).setLngLat(point).addTo(map)];
    });
    return () => markers.forEach((marker) => marker.remove());
  }, [plates, map, Marker, visible]);
  if (!plates.length) return null;
  return <section className="registry-plates" aria-label="数据库已复核的门牌">
    <strong>数据库已复核 {plates.length} 个门牌号码</strong>
    <p>照片上的号码已确认，具体属于哪一户还需核对。</p>
    <div className="photo-readings"><span>查看原复核记录</span>{plates.map((p) => p.reviewHref
      ? <a key={p.id} href={p.reviewHref} target="_blank" rel="noreferrer" aria-label={`查看已存 ${p.plateText} 的复核记录`}>{p.plateText}</a>
      : <b key={p.id}>{p.plateText}</b>)}</div>
  </section>;
}

export function HouseholdSurveyDetails({ report, includeStreet = true }) {
  const street = includeStreet && report?.streetCounts;
  const blind = report?.blindCheck ?? [];
  return <>
    {street && <details><summary>整条街的进度 · {street.counted} 户</summary>
      <p>{streetDescription(report)} 全街已确认 {street.verified} 户，按邻户推测 {street.inferred} 户，
        待查 {street.pending} 户，归属冲突 {street.conflict} 户。另有 {street.gap} 段尚未分户。</p></details>}
    {blind.length > 0 && <details><summary>补号盲测结果</summary>
      {blind.map((m) => <p key={m.hidden}>遮住 {m.hidden} 户 · {m.eligible
        ? `可测 ${m.eligible} 户，给出 ${m.predicted} 个号码，号码与户位都正确 ${m.correct} 个。`
        : '连续实读样本不足。'}</p>)}</details>}
  </>;
}

export function UnlocatedReadings({ readings }) {
  if (!readings?.length) return null;
  return <section className="registry-plates" aria-label="户位待定位的照片读数">
    <strong>照片读到号码，户位待定位</strong>
    <p>入口尚无法对应到唯一户位。可打开原图查看或反馈。</p>
    {readings.map((reading) => <div key={reading.photos[0]?.href ?? reading.number} className="photo-readings">
      <span>读数 {reading.literal ?? reading.number}</span>
      {reading.photos.map((photo, i) => <a key={photo.href} href={photo.href} target="_blank" rel="noreferrer"
        aria-label={`${reading.literal ?? reading.number} 号 · ${evidencePhotoLabel(photo, i)}与反馈`}>{evidencePhotoLabel(photo, i)}</a>)}
    </div>)}
  </section>;
}

export default function HouseholdResults({ report, failed, refresh, map, Marker, visible, onExpand, selection = false, renderActions }) {
  const expandPanel = useEffectEvent(() => onExpand?.());
  useEffect(() => {
    if (!map || !Marker || !visible || !report) return;
    const markers = report.households.map((s) => {
      const el = document.createElement('button');
      el.type = 'button';
      el.className = 'household-marker';
      el.dataset.state = s.status;
      const ordinal = s.order ? `第 ${s.order} 户` : '待分户';
      el.title = `${s.order ? ordinal : '分户范围'} · ${householdProgress(s, report.scopeStatus).label}`;
      el.setAttribute('aria-label', el.title);
      const badge = s.order ? `户 ${s.order}` : '待分户';
      el.textContent = s.status === 'conflict' ? `${badge} !`
        : s.number ? (s.status === 'inferred' ? `推 ${s.number}` : s.number)
          : s.suggestion ? `待核 ${s.suggestion.number}` : badge;
      el.addEventListener('click', (e) => {
        e.stopPropagation();
        expandPanel();
        requestAnimationFrame(() => revealResultRow(document.getElementById(`household-${s.slotId}`)));
      });
      return new Marker({ element: el }).setLngLat(s.point).addTo(map);
    });
    return () => markers.forEach((m) => m.remove());
  }, [map, Marker, visible, report]);
  if (!report) return <div className="address-notices" role="status">{failed
    ? <>户位结果暂时无法读取。<button type="button" className="text-button" onClick={refresh}>重试户位查询</button></>
    : '正在核对分户和门牌依据…'}</div>;
  const rowKey = (s) => [s.street, s.rowId, s.branch, s.side, s.section].join('/');
  const rows = [...new Set(report.households.filter((s) => s.order).map(rowKey))];
  return <>
    {!selection && <HouseholdSummary report={report} scope="整条街" refresh={refresh} />}
    <UnlocatedReadings readings={report.unlocatedReadings} />
    {report.households.length > 0 && <details className="household-list">
      <summary>逐户查看 <span>{report.counts.counted} 户</span></summary>
      <div className="household-results" aria-label="逐户门牌结果">
        {report.households.map((s) => {
          const progress = householdProgress(s, report.scopeStatus);
          const note = s.captureNotes?.[0];
          const numbering = householdNumberingNote(s);
          return <details id={`household-${s.slotId}`} key={s.slotId}>
          <summary><span>{s.order && rows.length > 1 ? `第 ${rows.indexOf(rowKey(s)) + 1} 排 · ` : ''}{s.order ? `第 ${s.order} 户` : '待分户范围'}</span>
            <b data-state={s.status}>{progress.label}</b></summary>
          <div className="household-proof">
            <p>{progress.text}</p>
            {note && note.text !== progress.text && <p>{note.text}</p>}
            {numbering && <p>{numbering}</p>}
            {s.recordHref && <a className="household-record-link" href={s.recordHref} target="_blank" rel="noreferrer">本户调查记录与照片</a>}
            {note && <a href={note.reportPath} target="_blank" rel="noreferrer">查看本户取景对照</a>}
            {reasons[s.reason] && !['needs_anchors', 'uncounted'].includes(s.reason) && <p>{reasons[s.reason]}</p>}
            {s.reviewedNumbers?.length > 0 && <p>这个户位附近有已存门牌 {s.reviewedNumbers.join('、')}，位置来自街边估算。</p>}
            {s.suggestion && <div><p>两端照片读到 {s.suggestion.anchors.map((a) => a.number).join(' 和 ')}，中间有 {s.suggestion.between} 户。若两端归户正确，这户应为 {s.suggestion.number}。</p>
              {s.suggestion.anchors.map((a) => photoLink(a.photos[0], `${a.number} · ${a.verified ? '户位已核对' : '户位待核对'}`))}</div>}
            {s.anchors?.map((a) => <div key={a.slotId}>{a.photos.map((p, i) => photoLink(p, `${a.number} 号锚点 · 照片 ${i + 1}`))}</div>)}
            {s.photos.map((p, i) => photoLink(p, `本户实读照片 ${i + 1}`))}
            {s.attempts.length > 0 && <details><summary>查看对准此处的 {s.attempts.length} 张照片</summary>
              {s.attempts.map((p, i) => photoLink(p, `照片 ${i + 1} · ${visibility[p.visibility]}`))}</details>}
            {renderActions?.(s)}
          </div>
        </details>; })}
      </div>
    </details>}
    {!selection && <HouseholdSurveyDetails report={report} includeStreet={false} />}
  </>;
}
