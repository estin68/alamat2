import { useEffect, useState } from 'react';
import { FacadePhoto, hasFacadePhoto } from './AddressEvidence.jsx';
import { requestAddress } from './addressApi.js';
import { pauseReason } from './addressInvestigation.js';
import HouseholdResults, { useHouseholdReport } from './HouseholdResults.jsx';

const LABELS = {
  pending: '门牌待核', read: '实读 · 入口待核', paired: '双机位已对上 · 待入库', verified: '入口已核对',
  reused: '已登记', conflict: '归属待核',
};
const PHOTO_LABELS = {
  first: '正面', confirm: '独立机位', first_detail: '正面补拍', confirm_detail: '独立机位补拍',
  first_reframe: '正面调整取景', confirm_reframe: '独立机位调整取景',
  alternate: '另一侧机位', alternate_detail: '另一侧机位补拍', alternate_reframe: '另一侧调整取景',
  alternate_centered: '另一侧 · 门牌居中', confirm_centered: '独立机位 · 门牌居中',
};

function HousePhotos({ jobId, candidateId, evidenceId, literal }) {
  const [result, setResult] = useState(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    const payload = { operation: 'survey-evidence', jobId, candidateId, evidenceId };
    requestAddress('investigate', payload, controller.signal).then(
      (data) => { if (!controller.signal.aborted) setResult(data); },
      () => { if (!controller.signal.aborted) setResult({ status: 'unavailable' }); },
    );
    return () => controller.abort();
  }, [jobId, candidateId, evidenceId, attempt]);
  if (!result) return <p role="status">正在打开门牌照片…</p>;
  if (!hasFacadePhoto(result.facade)) return <>
    <p role="status">{result.status === 'imagery_changed' ? '原机位影像已更新，照片待复核。' :
      result.status === 'paused' ? pauseReason(result.reason) : '暂时无法打开门牌照片。'}</p>
    {result.status === 'paused' && <button type="button" className="button compact"
      onClick={() => { setResult(null); setAttempt(value => value + 1); }}>重新加载照片</button>}
  </>;
  return result.facade.photos.map((photo, index) => <figure key={index} className="street-frontage-photo">
    {photo.opening && <img src={photo.opening} alt={`${literal} 临街入口 · 机位 ${index + 1}`} />}
    <FacadePhoto photo={photo} alt={`${literal} 门面 · 机位 ${index + 1}`} />
    {photo.detail && <FacadePhoto photo={photo} closeup alt={`${literal} 门牌特写 · 照片 ${index + 1}`} />}
    <figcaption>{PHOTO_LABELS[photo.attempt] ?? `机位 ${index + 1}`}
      {photo.attempt && ` · ${photo.literal || '未读清'}`}
      {photo.reason === 'unreadable_plaque' && ' · 原图中已找到牌面，字迹模糊'}
      {photo.reason === 'opening_clipped' && ' · 上一张只拍到了部分入口'}
      {photo.reason === 'projected_plate' && ' · 按第一机位的牌面视线放大复核'}
      {photo.reason === 'unreadable_second_camera' && ' · 前一个独立机位未能读清，换另一侧复查'}
      {photo.reason === 'off_axis_detail' && ' · 放大后在画面边缘找到了牌面，重新对准这块牌'}
      {photo.cropReread && ' · 已用同张照片的彩色和增强裁图复读'}
      {' · '}{photo.capturedAt || '拍摄日期未记录'} · {photo.credit ?? result.facade.source}</figcaption>
  </figure>);
}

function CluePhotos({ row, jobId, selected }) {
  const [expanded, setExpanded] = useState(selected);
  return <details open={selected || undefined} onToggle={(event) => setExpanded(event.currentTarget.open)}>
    <summary>{row.literal} · {row.status === 'verified' ? '入口已核对 · 分界待核' : '实读 · 户位待核'}</summary>
    {expanded && row.evidenceId && <HousePhotos key={row.evidenceId} jobId={jobId}
      candidateId={row.candidateId} evidenceId={row.evidenceId} literal={row.literal} />}
  </details>;
}

export default function StreetFrontageResults({ range, result, progress, selectedId, onSelect, onStreet, onResume }) {
  const household = useHouseholdReport(undefined, range.street, true, !result || result.status === 'running');
  const houses = range.geometry.features.filter(({ properties }) => properties.candidateId);
  const readings = new Map(result?.houses?.map((house) => [house.candidateId, house]));
  const requests = result?.requests ?? {};
  const clues = result?.clues ?? [];
  const allRows = [...(result?.houses ?? []), ...clues];
  const checked = allRows.filter(({ status }) => status === 'verified').length;
  const read = allRows.filter(({ status, readThisRun }) => readThisRun || ['read', 'paired', 'verified'].includes(status)).length;
  const reused = result?.houses?.filter(({ status }) => status === 'reused').length ?? 0;
  return <section className="range-summary street-frontage-results" aria-label="逐户门牌调查">
    <p><strong>{houses.length} 个候选户位</strong> · {range.totals.unresolved} 段待分户</p>
    <p>本轮实读 {read} 户 · 新核对 {checked} 户 · 已登记 {reused} 户</p>
    <p role="status">{result?.status === 'paused' ? pauseReason(result.reason) : progress}</p>
    <details><summary>查看整条街的户位与补号依据</summary>
      <HouseholdResults report={household.report} failed={household.failed} refresh={household.refresh} /></details>
    {result?.status === 'paused' || result?.status === 'error'
      ? <button type="button" className="button compact" onClick={onResume}>继续调查</button> : null}
    {result?.requests && <details><summary>请求用量</summary>
      <p>Google · 机位 {requests.metadata ?? 0} · 取图 {requests.static ?? 0} · 回看 {requests.preview ?? 0}</p>
      <p>OpenAI · 视觉 {requests.vision ?? 0} · Agent {requests.agent ?? 0}</p>
    </details>}
    {clues.map((row) => <CluePhotos key={row.candidateId} row={row} jobId={result.jobId}
      selected={selectedId === row.candidateId} />)}
    {result?.unassigned?.some((number) => !clues.some((row) => row.number === number)) &&
      <p>门牌归属待核 · {result.unassigned.filter((number) => !clues.some((row) => row.number === number)).join('、')}</p>}
    <ul className="address-list">
      {houses.map(({ properties, geometry }) => {
        const id = properties.candidateId;
        const row = readings.get(id);
        const selected = selectedId === id;
        const verified = ['verified', 'reused'].includes(row?.status);
        const label = row?.literal ?? `候选户位 ${properties.ordinal}`;
        const observed = [...new Set((row?.attempts ?? []).map((shot) => shot.literal).filter(Boolean))];
        const point = row?.point ?? row?.displayPoint;
        return <li key={id}>
          <button type="button" className="address-row" aria-expanded={selected} aria-pressed={selected}
            onClick={() => onSelect(id)}>
            <strong>{label}</strong><span>{!row?.literal && observed.length ? `镜头实读 ${observed.join('、')} · 户位待核` :
              row?.readThisRun ? '已登记 · 本轮实读' : LABELS[row?.status ?? 'pending']}</span>
          </button>
          {selected && <div className="street-frontage-evidence">
            {row?.viewpoint && point && <button type="button" className="button compact" onClick={() => onStreet({
              houseNumber: row.number, point, footprint: geometry, verified, preferStreet: true,
              viewpoint: row.viewpoint, approachStreet: range.street,
            })}>打开此户街景</button>}
            {row?.evidenceId ? <HousePhotos key={`${result.jobId}:${id}:${row.evidenceId}`} jobId={result.jobId}
              candidateId={id} evidenceId={row.evidenceId} literal={label} />
              : <p>{row?.reason === 'conflicting_readings' ? '同一户位有不同读数，等待核对。' : '门牌照片待核对。'}</p>}
          </div>}
        </li>;
      })}
    </ul>
  </section>;
}
