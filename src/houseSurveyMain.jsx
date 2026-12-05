import { createRoot } from 'react-dom/client';
import { useEffect, useMemo, useRef, useState } from 'react';
import HouseSurveyMap from './HouseSurveyMap.jsx';
import RecordedAlamats, { useRecordedAlamats } from './RecordedAlamats.jsx';
import SurveyPhotoPreview, { SurveyPhotoViewer } from './SurveyPhotoViewer.jsx';
import HouseSurveyResults, { BoundaryEvidence, SurveyContext, SurveyHistory } from './HouseSurveyResults.jsx';
import HouseholdTimeline from './HouseholdTimeline.jsx';
import SurveyTimeline from './SurveyTimeline.jsx';
import { defaultUnreadableReason, houseOutcome, unreadableReviewReasons } from './surveyHouseOutcomes.js';
import { cameraActionNames, cameraEventText, evidencePair, photoGatePosts, savedHousePhotos } from './surveyHouseEvidence.js';
import { areaFeature, MAX_POLYGON_POINTS, polygonArea } from './area.js';
import { GOOGLE_PAUSED, getGoogleKey, loadGoogleMaps, needsGoogleReload, saveGoogleKey } from './googleMaps.js';
import { watchSurveyRead } from './surveyRefresh.js';
import { mergeBoundaryLayers, savedForSelection, selectionConfirmations } from './surveyBoundaryLayers.js';
import { checkingPredictions, predictionCheckText, predictionEvidence } from './surveyPredictionVerification.js';
import './houseSurvey.css';
import './householdTimeline.css';

const API = '/api/surveys';
const EMPTY_RECORDS = [];
const DRAFT_KEY = 'alamat.survey-draft.v1';
const PHASES = { partition: '自动分户', capture: '逐户首拍', read: '读门牌与补拍', report: '整理证据', complete: '调查完成' };
const ROUND_TITLES = { 1: '第一轮 · 识别院门门牌', 2: '第二轮 · 查入口和屋门', 3: '第三轮 · 推测门牌' };
const CHECK_STATES = { published: '已写入正式地址库', already_verified: '正式地址库已有这个入口',
  outside_registry: '已保存调查复核，地址在现有业务试点范围外', unknown_street: '已保存调查复核，正式库未登记这个街名',
  unsupported_number: '已保存门牌原文，现有业务库不能解析这号', conflict: '已保存调查复核，正式库的记录需要另外核对',
  registry_unavailable: '已保存调查复核，正式地址库暂时不可用', missing_evidence: '缺少原始照片，正式地址未发布' };
const DRAW_GUIDE = { road: '沿本户面前的道路中心线点两次，覆盖整段临街面',
  split: '在分界线两端各点一次，让线穿过户框', pin: '在地图上点选本户的到达点', merge: '选择要合入的相邻户框' };
const START_BLOCKS = {
  authorization_pending: ['实时调查开关未开启', '本机后台尚未允许自动取图和留存照片，调查在取景前停止。'],
  missing_provider_configuration: ['调查服务配置未就绪', '后台需要连接 Google 卫星图、Street View 和视觉服务。'],
  google_paused: ['Google 调用已暂停', '恢复 Google 调用后，可以从这块选区开始调查。'],
};
const REPLAY_STATES = {
  confirmed: '历史记录已确认', unassigned: '门牌归属待核', unreadable: '门牌未读清',
  entrance_unseen: '原取景未看清入口', no_record: '暂无历史取景',
};
const RECHECK_STATES = {
  matched: 'AI 复查与线索一致', found: 'AI 复查读到门牌', different: 'AI 读数与线索不同',
  unreadable: 'AI 复查未能读清', wrong_house: 'AI 无法确认门牌归属',
};

function selectionFromVertices(vertices) {
  const coordinates = vertices.map(({ lng, lat }) => [lng, lat]);
  return areaFeature(polygonArea(coordinates, { preservePrecision: true })).geometry;
}

function restoredSelection() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(DRAFT_KEY));
    const ring = saved?.selection?.coordinates?.[0];
    if (saved?.selection?.type === 'Polygon' && Array.isArray(ring) && ring.length >= 4
      && ring.every(point => Array.isArray(point) && point.length === 2 && point.every(Number.isFinite))
      && typeof saved.requestId === 'string' && Number.isFinite(saved.start?.lat) && Number.isFinite(saved.start?.lng)) return saved;
  } catch { /* Storage may be unavailable. */ }
  return null;
}

function requestedRun() {
  const id = new URLSearchParams(window.location.search).get('survey');
  return /^hs-[0-9a-f]{32}$/.test(id || '') ? id : null;
}

async function request(path = '', body, signal, timeoutMs = 12_000) {
  const timeout = AbortSignal.timeout(timeoutMs);
  const cancel = signal ? AbortSignal.any([signal, timeout]) : timeout;
  let response;
  try {
    response = await fetch(API + path, body === undefined ? { signal: cancel } : {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal: cancel,
    });
  } catch (error) {
    if (signal?.aborted) throw error;
    throw new Error(timeout.aborted ? '调查服务响应超时，请重试。' : '无法连接调查服务。');
  }
  let data;
  try { data = await response.json(); } catch { throw new Error('无法连接调查服务。'); }
  if (!response.ok) throw Object.assign(new Error(data?.error?.message || '调查服务暂时不可用。'),
    { code: data?.error?.code, status: response.status });
  return data;
}

function localizePoint(point) {
  return point ? `${point.lat.toFixed(7)}, ${point.lng.toFixed(7)}` : '待定位';
}

function finished(run) {
  return run?.state === 'completed';
}

function PreviewStart({ run, starting, onStart }) {
  return run.previewRequestId && run.houses.length > 0 && <button type="button" className="primary" disabled={starting || GOOGLE_PAUSED}
      onClick={() => onStart({ requestId: run.previewRequestId, selection: run.selection, start: run.start })}>
      {starting ? '正在启动…' : '开始逐户查门牌'}</button>;
}

function SavedBoundaryResult({ run, selected, onSelect, onStart, starting }) {
  return <section className="draft-summary" aria-label="已保存的分户结果">
    {!run.roofSummary && <p><strong>{run.houses.length} 个户框</strong>{run.gaps.length > 0 && ` · ${run.gaps.length} 个区段待核`}</p>}
    {selected ? <>
      <h2>{selected.order ? `第 ${selected.order} 户` : '待核区段'}</h2>
      {selected.issue ? <p>{selected.reason || '影像中未能核实这段分界。'}</p> : <BoundaryEvidence item={selected} />}
      <button type="button" className="subtle" onClick={() => onSelect(null)}>返回户框</button>
    </> : <p>点户框查看对应的大门和街景原图。虚线表示影像中看不清的分界。</p>}
    <PreviewStart run={run} starting={starting} onStart={onStart} />
  </section>;
}

function effectiveHouse(house) {
  const review = house.reviews?.at(-1);
  return { ...house.effective, review };
}

function applyConfirmedPlates(preview, requestId, plates) {
  if (preview?.input?.requestId !== requestId) return preview;
  const update = outlines => {
    if (!outlines?.houses.some(house => plates.has(house.id) && plates.get(house.id) !== house.confirmedPlate)) return outlines;
    return { ...outlines, houses: outlines.houses.map(house => plates.has(house.id)
      ? { ...house, confirmedPlate: plates.get(house.id) } : house) };
  };
  const saved = update(preview.saved);
  const demo = update(preview.demo);
  return saved === preview.saved && demo === preview.demo ? preview : { ...preview, saved, demo };
}

function googleLink(query) {
  return `https://www.google.com/maps/search/?api=1&query=${encodeURIComponent(query)}`;
}

const VERIFICATION_REASONS = {
  no_verified_plate: '现有画面未读清本户的固定门牌。',
  independent_view_unavailable: '旧记录仅一个机位读清，可用已保存的原图和特写核实归属。',
  conflicting_reads: '不同照片读出了不同号码。',
  duplicate_number: '这个读数也出现在其他户位，归属待核。',
};

function plateBoxStyle([left, top, right, bottom]) {
  return { left: `${left / 10}%`, top: `${top / 10}%`, width: `${(right - left) / 10}%`, height: `${(bottom - top) / 10}%` };
}

function HouseVerification({ item, labels }) {
  const check = item.predictionVerification;
  const reason = VERIFICATION_REASONS[check.reason] || labels[check.reason];
  const proofs = predictionEvidence(item);
  const explanation = check.observation && check.reason === 'unreadable' && reason
    ? `${reason}。${check.observation}` : check.observation || reason;
  return <section className="verification-house" aria-label="本户推测核实结果">
    <h4>{predictionCheckText(check)}</h4>
    {explanation && !['matched', 'corrected'].includes(check.status) && <p>{explanation}</p>}
    {proofs.map(({ attempt, original, crop, literal, box }, index) =>
      <div key={`${attempt}-${index}`} className="verification-proof">
        <a href={original} target="_blank" rel="noreferrer"><span className="shot-frame"><img src={original} loading="lazy" alt={`核实依据，第 ${attempt} 张原图`} />
          {box && <span className="plate-mark" aria-label="门牌位置" style={plateBoxStyle(box)} />}</span>
          {attempt === check.bestAttempt && !crop ? '现场原图' : '原图'} · 第 {attempt} 张 ↗</a>
        {crop && <a href={crop} target="_blank" rel="noreferrer"><img src={crop} loading="lazy" alt="核实用门牌特写" />
          门牌特写{literal && ` · ${literal}`} ↗</a>}
      </div>)}
    {check.status === 'unverified' && !proofs.length && <p>没有可供核对的现场原图。</p>}
  </section>;
}

function CameraReflection({ item }) {
  const reflection = item.cameraReflection;
  if (!reflection?.technique) return null;
  const success = item.shots.find(shot => shot.attempt === reflection.evidenceAttempt && shot.sha256 === reflection.evidenceDigest);
  if (!success?.photoUrl) return null;
  const earlier = item.shots.find(shot => shot.attempt === reflection.contrastAttempt && shot.sha256 === reflection.contrastDigest);
  return <details className="camera-reflection">
    <summary>这户的取景经验</summary>
    <p>{reflection.cue}</p><p>{reflection.technique}</p>
    {reflection.obstruction && <p>{reflection.obstruction}</p>}
    <a href={success.reading?.zoom?.detailUrl || success.photoUrl} target="_blank" rel="noreferrer">读清门牌的原图 ↗</a>
    {earlier?.photoUrl && <a href={earlier.photoUrl} target="_blank" rel="noreferrer">对照第 {earlier.attempt} 张原图 ↗</a>}
  </details>;
}

function AppliedCameraLessons({ item }) {
  const uses = (item.cameraLessonUses || []).filter(use => use.active && use.technique &&
    (!use.batchId || use.batchId === item.predictionVerification?.batchId));
  if (!uses.length) return null;
  const sources = new Map(uses.map(use => [use.id, use]));
  return <details className="camera-reflection">
    <summary>这户取景时参考的经验</summary>
    {[...sources.values()].map(use => <p key={use.id}>
      {use.technique}{' '}
      <a href={`/survey-evidence/${encodeURIComponent(use.sourceRun)}/houses/${encodeURIComponent(use.sourceHouse)}.html`}
        target="_blank" rel="noreferrer">来源调查第 {use.sourceOrder} 户 · 第 {use.evidenceAttempt} 张 ↗</a>
    </p>)}
  </details>;
}

function KeyForm({ onSave }) {
  const [value, setValue] = useState('');
  return <form className="map-key-form" onSubmit={event => { event.preventDefault(); if (value.trim()) onSave(value.trim()); }}>
    <h2>连接 Google Maps</h2>
    <label htmlFor="maps-key">Maps JavaScript API 浏览器密钥</label>
    <div className="inline">
      <input id="maps-key" type="password" autoComplete="off" value={value} onChange={e => setValue(e.target.value)} />
      <button className="primary" disabled={!value.trim()}>连接</button>
    </div>
    <a href={googleLink('Taman Desa Temiang, Seremban, Malaysia')} target="_blank" rel="noreferrer">在 Google Maps 打开 ↗</a>
  </form>;
}

function Photo({ shot, label, reason, trigger, zoomReason, onOpen, onZoom, zooming, busy, gate, gateProof, checkWholeFrame }) {
  const zoom = shot.reading?.zoom;
  const verifiedGate = gateProof && shot.attempt === gateProof.attempt;
  const neighborPhoto = gateProof && !verifiedGate && shot.reading?.reason === 'wrong_house' && zoom?.reason !== 'confirmed';
  const marks = neighborPhoto ? [] : [['屋门', shot.openings?.door], ['Gate', verifiedGate ? gate.gateBox : shot.openings?.gate], ['门牌', shot.reading?.box]];
  const heading = verifiedGate ? '已核对的本户 gate' : neighborPhoto ? (shot.attempt === 1 ? '首拍对准邻户' : '取景疑似邻户') : label;
  const checkLabel = checkWholeFrame ? 'AI 整图复查' : 'AI 复查';
  return <article className="survey-shot" data-gate-proof={Boolean(verifiedGate)}>
    <h4>{gateProof && `第 ${shot.attempt} 张 · `}{heading}</h4>
    {verifiedGate && <p className="gate-cue">{gate.cue}</p>}
    {shot.search?.captureSource === 'native' && <small>Google 原生街景</small>}
    {shot.photoUrl && <SurveyPhotoPreview src={shot.photoUrl} label={`放大第 ${shot.attempt} 张`} onOpen={onOpen} square>
      {marks.filter(([, box]) => box).map(([name, box]) => <span key={name} className={'plate-mark' + (name === '门牌' ? '' : ' opening')}
        title={name} style={plateBoxStyle(box)} />)}
    </SurveyPhotoPreview>}
    {zoom?.reason !== 'confirmed' && (neighborPhoto
      ? <p>本户 gate 见第 {gateProof.attempt} 张。</p>
      : <p>{gateProof && shot.reading && '当时的门牌识读 · '}{reason}{shot.reading?.literal ? ` · ${shot.reading.literal}` : ''}</p>)}
    {shot.attempt > 1 && trigger && zoom?.reason !== 'confirmed' && <small>上一次取景 · {trigger}</small>}
    {zoom && <div className="shot-zoom">
      {zoom.photoUrl && <SurveyPhotoPreview src={zoom.photoUrl} label={`放大第 ${shot.attempt} 张门牌特写`} onOpen={onOpen} />}
      {zoom.detailUrl && <a href={zoom.detailUrl} target="_blank" rel="noreferrer">
        {zoom.detail?.purpose === 'obstruction_check' ? '换角度原图 ↗' : '街景特写原图 ↗'}</a>}
      <p role="status">{zoom.reason === 'confirmed' ? <><strong>已复读门牌 {zoom.literal}</strong>
        {zoom.streetMarking && <> · {zoom.streetMarking}</>}</> : <>
        {zoom.visiblePrefix && <><strong>读清 {zoom.visiblePrefix}…</strong> · </>}
        {zoom.candidate && <><strong>读到 {zoom.candidate}</strong> · </>}{zoomReason}
      </>}</p>
    </div>}
    {onZoom && zoom?.reason !== 'confirmed' && <button type="button" className="shot-zoom-button"
      aria-label={`${checkLabel}第 ${shot.attempt} 张`} disabled={busy || zooming}
      onClick={onZoom}>{zooming ? '正在复查…' : checkLabel}</button>}
  </article>;
}

function readReplayPhoto(file) {
  if (!['image/jpeg', 'image/png', 'image/webp'].includes(file.type) || file.size > 2 * 1024 * 1024) {
    throw new Error('请选择 2 MB 以内的 JPG、PNG 或 WebP 照片。');
  }
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(new Error('无法读取这张照片。'));
    reader.readAsDataURL(file);
  });
}

function ReplayReviewForm({ house, status, canRecheckStreet, onSave, onRecheck, onCancel }) {
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const issue = status === 'issue';
  const rechecking = status === 'recheck';
  const saved = house.review;
  const suggestedPlate = house.recheck?.literal ?? house.literal ?? house.additionalCandidate?.literal ?? '';
  const defaultLiteral = rechecking ? saved?.literal ?? house.recheck?.hint ?? '' : saved?.literal ?? suggestedPlate;
  const defaultNote = rechecking ? saved?.note || house.recheck?.hintNote || '' : saved?.status === status ? saved.note ?? '' : '';
  const [literal, setLiteral] = useState(defaultLiteral);
  const [note, setNote] = useState(defaultNote);
  const submitLabel = rechecking ? '验证并保存' : '保存复核';
  const busyLabel = rechecking ? 'AI 正在复查' : '正在保存';
  return <form className="review-form" aria-label={`第 ${house.order} 户${rechecking ? 'AI 复查' : issue ? '问题记录' : '门牌确认'}`} onSubmit={async event => {
    event.preventDefault();
    if (saving) return;
    const fields = new FormData(event.currentTarget);
    setSaving(true);
    setError('');
    try {
      const feedback = { literal, note };
      if (rechecking) {
        const photo = fields.get('photo');
        const image = photo?.size ? await readReplayPhoto(photo) : undefined;
        await onSave(house.id, 'recheck', { ...feedback, image });
      } else {
        await onSave(house.id, 'review', { ...feedback, status });
      }
      onCancel();
    } catch (err) {
      setError(err.message);
      setSaving(false);
    }
  }}>
    <label>{issue || rechecking ? '你看到的门牌（可选）' : '核对后的门牌（可选）'}
      <input name="literal" value={literal} onChange={event => setLiteral(event.target.value)} maxLength={35} disabled={saving} />
    </label>
    <label>{rechecking ? '位置线索（可选）' : issue ? '问题说明' : '备注（可选）'}
      <textarea name="note" rows={2} required={issue} maxLength={500} disabled={saving}
        value={note} onChange={event => setNote(event.target.value)} />
    </label>
    {rechecking && <label>自摄或有权处理的门牌照片{canRecheckStreet && '（可选）'}
      <input type="file" name="photo" accept="image/jpeg,image/png,image/webp" required={!canRecheckStreet} disabled={saving} />
      <small>{canRecheckStreet ? '未上传时，AI 会检查已存街景机位。' : '现有 Google 街景供人工查看。AI 复查需要上传照片。'}</small>
    </label>}
    {error && <p className="service-message error" role="alert">{error}</p>}
    <div className="inline wrap">
      <button className="primary" disabled={saving}>{saving ? busyLabel : submitLabel}</button>
      {issue && <button type="button" disabled={saving} onClick={() => { setError(''); onRecheck(); }}>用这些线索重新检查</button>}
      <button type="button" className="subtle" disabled={saving} onClick={onCancel}>取消</button>
    </div>
  </form>;
}

function ReplayHouse({ house, selected, selectedRow, canRecheckStreet, onSelect, onSave }) {
  const [editing, setEditing] = useState('');
  const review = house.review;
  const recheck = house.recheck;
  const captureReview = house.captureReview;
  const confirmedPlate = house.confirmedPlate;
  return <li className="replay-house" data-selected={selected} ref={selected ? selectedRow : null}>
    <div className="replay-house-header">
      <h2><button type="button" aria-pressed={selected} onClick={() => onSelect(house.id)}>第 {house.order} 户</button></h2>
      <span className="muted">{captureReview ? (captureReview.literal ? '大门门柱已读号' : '新取景仍待核对')
        : <>{confirmedPlate && review ? '旧记录 · ' : ''}{REPLAY_STATES[house.state]}</>}</span>
    </div>
    {confirmedPlate && <div className="replay-confirmed-plate" role="status">
      <span>{review ? '人工已确认门牌' : '旧记录已确认门牌'}</span><strong>{confirmedPlate}</strong>
    </div>}
    {house.literal && house.literal !== confirmedPlate && <p className="replay-literal">{house.state === 'confirmed' ? '旧记录门牌' : '旧记录候选'} <strong>{house.literal}</strong></p>}
    {house.additionalCandidate && house.additionalCandidate.literal !== confirmedPlate && <p className="replay-literal">
      旧街景候选 <strong>{house.additionalCandidate.literal}</strong>{!review && ' · 待核对'}
    </p>}
    {captureReview?.literal && captureReview.literal !== confirmedPlate && <p className="replay-literal">
      大门门柱读到 <strong>{captureReview.literal}</strong>
    </p>}
    {house.note && <p className="replay-note">{house.note}</p>}
    {captureReview && <details className="replay-disclosure">
      <summary>重新取景（{captureReview.views.length}）</summary>
      <p className="replay-note">{captureReview.note}</p>
      <ul className="replay-views">
        {captureReview.views.map(view => <li key={view.url}>
          <a href={view.url} target="_blank" rel="noreferrer">{view.label} ↗</a>
          <small>{view.date}</small>
        </li>)}
      </ul>
    </details>}
    {house.views.length > 0 && <details className="replay-disclosure">
      <summary>{captureReview ? '旧街景机位' : '街景机位'}（{house.views.length}）</summary>
      <ul className="replay-views">
        {house.views.map(view => <li key={view.url}>
          <a href={view.url} target="_blank" rel="noreferrer">{view.label} · 打开街景 ↗</a>
          {view.date && <small>{view.date}</small>}
        </li>)}
      </ul>
    </details>}
    {review && (!confirmedPlate || review.note) && <div className="replay-review-result" data-issue={review.status === 'issue'} role="status">
      {!confirmedPlate && <p><strong>{review.status === 'confirmed' ? '人工已确认' : '已记录问题'}</strong>
        {review.literal && ` · 看到的门牌 ${review.literal}`}</p>}
      {review.note && <p className="replay-note">{review.note}</p>}
    </div>}
    {recheck && <div className="replay-recheck-result" role="status">
      <p><strong>{RECHECK_STATES[recheck.state]}</strong>{recheck.literal && <> · <b>{recheck.literal}</b></>}</p>
      <p className="muted">{recheck.source === 'streetview' ? '已存街景机位' : '上传照片'}{recheck.hint && ` · 人工线索 ${recheck.hint}`}</p>
      {recheck.hintNote && <p className="replay-note">位置线索 · {recheck.hintNote}</p>}
      {recheck.evidence && <p className="replay-note">{recheck.evidence}</p>}
    </div>}
    {house.reviewable && (editing
      ? <ReplayReviewForm house={house} status={editing} canRecheckStreet={canRecheckStreet && house.views.length > 0 && !captureReview}
        onSave={onSave} onRecheck={() => setEditing('recheck')} onCancel={() => setEditing('')} />
      : <div className="inline wrap replay-actions">
        <button type="button" onClick={() => setEditing('confirmed')}>确认无误</button>
        <button type="button" onClick={() => setEditing('issue')}>记录问题</button>
        <button type="button" onClick={() => setEditing('recheck')}>重新检查</button>
      </div>)}
  </li>;
}

function StreetReplay({ houses, selected, canRecheckStreet, surveyAction, onSelect, onSave, onClose }) {
  const selectedRow = useRef(null);
  const previousSelection = useRef(selected);
  useEffect(() => {
    if (previousSelection.current !== selected) selectedRow.current?.scrollIntoView({ block: 'nearest' });
    previousSelection.current = selected;
  }, [selected]);
  const withViews = houses.filter(item => item.views.length).length;
  const reviewed = houses.filter(item => item.review).length;
  return <section className="street-replay" aria-label="街景和门牌回看">
    <div className="inspection-title">
      <p className="muted">{houses.length} 户 · {withViews} 户有街景 · {reviewed} 户已复核</p>
      <button type="button" className="subtle" onClick={onClose}>返回户框</button>
    </div>
    {surveyAction}
    {houses.length > 0 ? <ol className="replay-houses" aria-label="全部回看户位">
      {houses.map(house => <ReplayHouse key={house.id} house={house} selected={house.id === selected}
        selectedRow={selectedRow} canRecheckStreet={canRecheckStreet} onSelect={onSelect} onSave={onSave} />)}
    </ol> : <p>这个选区暂无历史街景和门牌记录。</p>}
  </section>;
}

const cameraFeedback = {
  outside_frame: '目标超出画面', outside_house: '区域未能对准本户',
  missing_region: '缺少要拍的位置', same_view: '已有同样的照片',
  visited_station: '这个机位已查看', unknown_station: '当前机位不可用',
  unknown_action: '相机无法执行这个动作', no_image: 'Google 没返回照片',
  reframe_limit: '同一机位已多次调整',
};

function CameraSteps({ item, openPhoto }) {
  const steps = item.cameraSteps || [];
  const events = item.cameraEvents || [];
  if (!steps.length && !events.length && !item.cameraUsage) return null;
  const first = item.shots.find(shot => shot.attempt === 1 && shot.photoUrl);
  const proof = item.shots.find(shot => shot.attempt === item.result?.attempt);
  const confirmed = item.effective?.plate === item.result?.plate && item.result?.plate &&
    item.result?.readsAgreed && item.result?.ownershipVerified;
  const totals = item.cameraUsage;
  return <details className="camera-steps">
    <summary>AI 取景过程</summary>
    <ol aria-label="AI 取景步骤">
      {first && <li><b>整户首拍</b><button type="button" className="subtle" onClick={() => openPhoto(first.photoUrl)}>查看第 1 张</button></li>}
      {steps.map(step => {
        const result = step.result;
        const photo = result.photo;
        const requested = cameraActionNames[step.requested.kind] || '请求取景';
        const angle = Number.isFinite(step.requested.fov) ? ' · ' + step.requested.fov + '°' : '';
        let feedback = cameraFeedback[result.reason];
        if (result.minimumFov != null) feedback += '，同一机位可调至 ' + result.minimumFov + '°';
        if (result.status === 'ready') {
          feedback = photo?.state === 'no_image' ? cameraFeedback.no_image : photo?.url
            ? (photo.source === 'static_fallback' ? '改用 Google 静态街景' : '已取景') + ' · ' + photo.fov + '°'
            : '等待取景';
        }
        return <li key={step.id}>
          <div><b>{step.repair ? '调整后 · ' : ''}{requested}{angle}</b>{feedback && <small>{feedback}</small>}</div>
          {photo?.url && <button type="button" className="subtle" onClick={() => openPhoto(photo.url)}>
            {result.status === 'reused' ? '复用' : '查看'}第 {photo.attempt} 张
          </button>}
        </li>;
      })}
      {confirmed && <li>
        <div><b>门牌 {item.result.plate}</b><small>原图与特写读数一致，牌面属于本户。</small></div>
        {proof?.reading?.zoom?.photoUrl && <button type="button" className="subtle"
          onClick={() => openPhoto(proof.reading.zoom.photoUrl)}>看特写</button>}
      </li>}
    </ol>
    {events.length > 0 && <details className="sdk-events"><summary>模型工具记录 · {events.length} 条</summary>
      <ol>{events.map(event => <li key={event.id}><div><b>{cameraEventText(event)}</b>
        <small>{event.model} · {event.kind === 'tool_called' ? '调用' : '返回'} · {event.tool}</small></div></li>)}</ol>
    </details>}
    {totals && <small className="camera-step-usage">{totals.requests} 次模型请求 · {(totals.inputTokens + totals.outputTokens).toLocaleString()} tokens</small>}
  </details>;
}

function Inspector({ item, run, config, busy, editing, pin, road, disconnected, mapReady, mapPeek, onMap, onSelect, onReturnToStory, onTool, onReview, onZoom, onRecheck, onClear }) {
  const [action, setAction] = useState('');
  const [literal, setLiteral] = useState('');
  const [attempt, setAttempt] = useState('');
  const [note, setNote] = useState('');
  const [surface, setSurface] = useState('gate');
  const [gateFree, setGateFree] = useState(false);
  const [negativeReason, setNegativeReason] = useState('not_visible');
  const [zooming, setZooming] = useState(null);
  const [viewer, setViewer] = useState(null);
  const [street, setStreet] = useState('');
  const [postcode, setPostcode] = useState('');
  const heading = useRef(null);
  useEffect(() => {
    const title = heading.current;
    if (!title) return;
    title.focus({ preventScroll: true });
  }, [item.id]);
  const labels = config.reasons;
  const editable = !run.previewOnly && run.phase !== 'partition' && !busy && !checkingPredictions(run.predictionVerification, run.state);
  if (item.issue) return <section className="inspection">
    <div className="inspection-title"><h2 tabIndex={-1} ref={heading}>{labels[item.issue]}</h2><button type="button" onClick={onClear} className="subtle">返回户列表</button></div>
    <p className="muted">{item.reason || (item.issue === 'satellite_gap' ? 'Google 卫星图未覆盖这个范围。' : '画出分界或重画户框后，系统会按新边界调查。')}</p>
    {!item.road && item.issue !== 'satellite_gap' && <button type="button" disabled={!editable} onClick={() => onTool('road')}>
      {road ? '重新标临街道路' : '标出临街道路'}</button>}
    {(item.road || road) && <div className="inline wrap">
      <button type="button" disabled={!editable} onClick={() => onTool('split')}>画分界线</button>
      <button type="button" disabled={!editable} onClick={() => onTool('merge')}>合并</button>
      <button type="button" disabled={!editable} onClick={() => onTool('replace')}>重画户框</button>
    </div>}
  </section>;

  const { primary, review } = effectiveHouse(item);
  const { kind, plate: number, reason } = houseOutcome(item);
  const plate = kind === 'confirmed' && reason !== 'saved_confirmation' ? number : null;
  const shots = item.shots || [];
  const photos = shots.filter(shot => shot.photoUrl);
  const canReview = finished(run) && editable && item.readDone;
  const hint = item.result?.hintCheck;
  const gate = item.gateResult?.gateResolution;
  const gateProof = gate?.status === 'distinct' && gate.sourceDigest
    ? photos.find(shot => shot.attempt === gate.attempt && shot.sha256 === gate.sourceDigest) : null;
  const evidenceShots = gateProof ? [gateProof, ...shots.filter(shot => shot !== gateProof)] : shots;
  const gallery = evidenceShots.filter(shot => shot.photoUrl || shot.reading?.zoom?.photoUrl).map(shot => ({
    src: shot.photoUrl || shot.reading.zoom.photoUrl,
    crop: shot.photoUrl ? shot.reading?.zoom?.photoUrl : null,
    title: `第 ${item.order} 户 · 第 ${shot.attempt} 张`,
  }));
  const pair = evidencePair(item.savedConfirmation ? { ...item, savedConfirmation: null } : item);
  for (const { src, title: name, original } of savedHousePhotos(item.savedConfirmation ? { ...item, savedConfirmation: null } : item)) {
    if (src && !gallery.some(photo => photo.src === src || photo.crop === src)) {
      gallery.push({ src, original, title: `第 ${item.order} 户 · ${name}` });
    }
  }
  for (const photo of gallery) photo.posts = photoGatePosts(item, photo.src);
  function openPhoto(src) {
    if (gallery.some(photo => photo.src === src || photo.crop === src)) setViewer({ photos: gallery, src });
  }
  const photoIndex = viewer?.photos.findIndex(photo => photo.src === viewer.src || photo.crop === viewer.src) ?? -1;

  function begin(next) {
    setLiteral(plate || item.result?.candidate || '');
    setAttempt(String(item.result?.attempt && photos.some(photo => photo.attempt === item.result.attempt) ? item.result.attempt : photos[0]?.attempt || ''));
    setStreet(review?.street || item.street || '');
    setPostcode(review?.postcode || '');
    setSurface(item.entrance?.gateFree ? 'door' : 'gate');
    setGateFree(Boolean(item.entrance?.gateFree));
    setNegativeReason(defaultUnreadableReason(reason));
    setAction(next);
  }

  return <section className="inspection house-investigation" aria-label={'第 ' + item.order + ' 户调查详情'}>
    <HouseholdTimeline house={item} run={run} labels={labels} disconnected={disconnected} mapReady={mapReady} mapPeek={mapPeek}
      onMap={onMap} onSelect={onSelect} onClear={onClear} onReturnToStory={onReturnToStory} onPhoto={openPhoto} pair={pair} heading={heading} />
    <div className="story-footer">
    <details className="story-records"><summary>原图与详细记录</summary>
    {item.previousOrders?.length > 1 && <p className="muted">原第 {item.previousOrders.join('、')} 户共用一个大门。</p>}
    {plate && plate === item.result?.plate && item.result.streetMarking && <p className="muted">街道标记 {item.result.streetMarking}</p>}
    <details className="house-source-details"><summary>户框与读号依据</summary>
    <BoundaryEvidence item={item} />
    {item.predictionVerification && <HouseVerification item={item} labels={labels} />}
    {gate?.status === 'distinct' && <p className="muted">已从街景区分第 {gate.pairOrders.join('、')} 户的两个 gate。
      {gateProof?.photoUrl && <a href={gateProof.photoUrl} target="_blank" rel="noreferrer">查看原图 ↗</a>}</p>}
    {item.result?.sharedGateWith && gate?.status !== 'distinct' && <p className="muted">首拍和第 {item.result.sharedGateWith} 户取到了同一个 gate，户框归属待核。</p>}
    {hint && <p className="muted">{hint.status === 'matched' ? `独立复读与线索 ${hint.expected} 一致` :
      hint.status === 'different' ? `独立读到 ${hint.observed}，与你看到的 ${hint.expected} 不同` :
        `复查后仍无法核实门牌 ${hint.expected}`}</p>}
    <details className="entrance-record"><summary>入口位置与取景记录</summary>
    <dl className="entrance-points">
      <div><dt>临街院门</dt><dd>{localizePoint(item.effective?.surface === 'gate' ? primary : item.entrance?.gate)}</dd></div>
      <div><dt>入户门</dt><dd>{localizePoint(item.effective?.surface === 'door' ? primary : item.entrance?.door)}</dd></div>
      <div><dt>到达点</dt><dd>{item.effective?.entranceStatus === 'verified' ? '已核实' : primary ? '估算' : '待定位'}</dd></div>
    </dl>
    <CameraReflection item={item} />
    <AppliedCameraLessons item={item} />
    </details>
    </details>
    {evidenceShots.length > 0 && <details className="shot-archive"><summary>全部取景 <span>{photos.length} 张原图</span></summary>
    <div className="shot-list">{evidenceShots.map(shot => {
      const hasRegion = shot.reading?.box &&
        (shot.reading.belongs || shot.reading.reason === 'wrong_house' || shot.reading.gatepostCheck);
      const checkWholeFrame = !hasRegion && gateProof?.pose?.pano && shot.pose?.pano === gateProof.pose.pano;
      const canCheck = finished(run) && config.google === 'ready' && shot.photoUrl && (hasRegion || checkWholeFrame);
      return <Photo key={shot.attempt} shot={shot} gate={gate} gateProof={gateProof} checkWholeFrame={checkWholeFrame}
        onOpen={openPhoto}
        label={shot.role === 'exterior' && shot.attempt > 1 ? '补拍 · 整户外观' : config.roles[shot.role]}
        trigger={labels[shot.trigger]} reason={labels[shot.reading?.reason] || labels[shot.state] || (shot.photoUrl ? '照片已保存' : '等待拍摄')}
        zoomReason={labels[shot.reading?.zoom?.reason]} busy={busy} zooming={zooming === shot.attempt}
        onZoom={canCheck ? async () => {
          setZooming(shot.attempt);
          try { await onZoom(shot.attempt); } finally { setZooming(null); }
        } : undefined} />;
    })}</div></details>}
    <CameraSteps item={item} openPhoto={openPhoto} />
    {item.evidenceUrl && <a className="evidence-text" href={item.evidenceUrl} target="_blank" rel="noreferrer">这户的证据页 ↗</a>}
    </details>
    {(editable || action) && <details className="story-manage"><summary>{canReview || action ? '复核与修正' : '调整户框'}</summary>
    {editable && <section className="story-outline-tools"><h3>户框</h3><div className="inline wrap outline-edits">
      <button type="button" disabled={!editable} onClick={() => onTool('split')}>拆分</button>
      <button type="button" disabled={!editable} onClick={() => onTool('merge')}>合并</button>
      <button type="button" disabled={!editable} onClick={() => onTool('replace')}>重画户框</button>
    </div></section>}
    {(canReview || action) && <section className="story-tools"><h3>门牌复核</h3>
    {!action && <div className="review-actions inline wrap" aria-label="人工复核">
      {!item.result?.plate && config.google === 'ready' && <button type="button" onClick={() => {
        setLiteral(item.result?.hintCheck?.expected || ''); setAction('recheck');
      }}>让 AI 复查</button>}
      {plate && <button type="button" onClick={() => begin('correct')}>确认当前号码</button>}
      {photos.length > 0 && <button type="button" onClick={() => begin('corrected')}>{item.result?.plate ? '读错' : '人工读号'}</button>}
      {photos.length > 0 && <button type="button" onClick={() => begin('located')}>校正入口</button>}
      <button type="button" onClick={() => begin('unreadable')}>无法确认号码</button>
      <button type="button" onClick={() => begin('rejected')}>错户</button>
    </div>}
    {action === 'recheck' && <form className="review-form" onSubmit={async event => {
      event.preventDefault();
      if (await onRecheck(literal)) setAction('');
    }}>
      <label>你看到的门牌（可选）<input maxLength="35" value={literal} onChange={e => setLiteral(e.target.value)} /></label>
      <div className="inline"><button disabled={busy} className="primary">开始复查</button>
        <button type="button" className="subtle" disabled={busy} onClick={() => setAction('')}>取消</button></div>
    </form>}
    {action && action !== 'recheck' && <form className="review-form" onSubmit={async event => {
      event.preventDefault();
      const ok = await onReview({ action, literal, attempt: Number(attempt), note, point: action === 'rejected' ? null : pin,
        surface, street, postcode, gateFreeConfirmed: gateFree, reason: negativeReason, reviewId: review?.id ?? null });
      if (ok) setAction('');
    }}>
      {action === 'unreadable' && <label>原因<select aria-label="原因" value={negativeReason} onChange={e => setNegativeReason(e.target.value)}>
        {unreadableReviewReasons.filter(key => labels[key]).map(key =>
          <option key={key} value={key}>{labels[key]}</option>)}
      </select></label>}
      {(action === 'corrected' || action === 'located') && <div className="inline wrap">
        {action === 'corrected' && <label>门牌原文<input required maxLength="35" value={literal} onChange={e => setLiteral(e.target.value)} /></label>}
        <label>对应照片<select required value={attempt} onChange={e => setAttempt(e.target.value)}>
          {photos.map(shot => <option key={shot.attempt} value={shot.attempt}>第 {shot.attempt} 张</option>)}
        </select></label>
      </div>}
      {['correct', 'corrected', 'located'].includes(action) && <>
        <div className="inline wrap">
          <button type="button" disabled={busy} aria-pressed={editing === 'pin'} onClick={() => onTool('pin')}>在地图标注到达点</button>
          <label className="sr-only" htmlFor="arrival-kind">入口类型</label>
          <select id="arrival-kind" value={surface} onChange={e => setSurface(e.target.value)}>
            <option value="gate">临街 gate</option><option value="door">无院门的入户门</option>
          </select>
        </div>
        {pin && <p className="muted">{localizePoint(pin)}</p>}
        {pin && surface === 'door' && <label><input type="checkbox" checked={gateFree} onChange={e => setGateFree(e.target.checked)} />已确认本户没有临街 gate</label>}
        {pin && run.source === 'google' && <div className="inline wrap">
          <label>街名<input value={street} maxLength="120" onChange={e => setStreet(e.target.value)} /></label>
          <label>邮编<input value={postcode} inputMode="numeric" maxLength="5" onChange={e => setPostcode(e.target.value)} /></label>
        </div>}
      </>}
      <label>备注<textarea value={note} maxLength="1000" onChange={e => setNote(e.target.value)} rows="2" /></label>
      <div className="inline"><button disabled={busy || (action === 'located' && !pin) || (pin && surface === 'door' && !gateFree)} className="primary">保存复核</button>
        <button type="button" disabled={busy} className="subtle" onClick={() => { setAction(''); onTool(null); }}>取消</button></div>
    </form>}
    </section>}
    </details>}
    </div>
    {photoIndex >= 0 && <SurveyPhotoViewer photos={viewer.photos} index={photoIndex} src={viewer.src}
      onSelect={src => setViewer(previous => previous && { ...previous, src })} onClose={() => setViewer(null)} />}
  </section>;
}

function Alamat() {
  const [initialId] = useState(requestedRun);
  const [restoredDraft] = useState(restoredSelection);
  const [mapKey, setMapKey] = useState(getGoogleKey);
  const [basemap, setBasemap] = useState('hybrid');
  const [showRecorded, setShowRecorded] = useState(() => new URLSearchParams(location.search).get('view') === 'alamat');
  const [recordId, setRecordId] = useState(null);
  const [recordFit, setRecordFit] = useState(0);
  const [showRecordNumbers, setShowRecordNumbers] = useState(true);
  const [mapReady, setMapReady] = useState(false);
  const [config, setConfig] = useState(null);
  const [serviceError, setServiceError] = useState('');
  const [reconnected, setReconnected] = useState(0);
  const [history, setHistory] = useState([]);
  const [run, setRun] = useState(null);
  const [runId, setRunId] = useState(initialId);
  const [tool, setTool] = useState(null);
  const [navigating, setNavigating] = useState(false);
  const [vertices, setVertices] = useState([]);
  const [drawError, setDrawError] = useState('');
  const [sessionDraft, setDraft] = useState(restoredDraft);
  const [fitDraft, setFitDraft] = useState(Boolean(restoredDraft));
  const draft = runId ? null : sessionDraft;
  const [outlinePreview, setOutlinePreview] = useState(null);
  const [restoredReferences, setRestoredReferences] = useState(null);
  const [showRoofReferences, setShowRoofReferences] = useState(false);
  const [replay, setReplay] = useState(null);
  const [previewRetry, setPreviewRetry] = useState(0);
  const previewWatch = useRef(null);
  const [selected, setSelected] = useState(() => initialId ? new URLSearchParams(location.search).get('house') : null);
  const mapReturnScroll = useRef(null);
  const [pin, setPin] = useState(null);
  const [road, setRoad] = useState(null);
  const [working, setBusy] = useState(false);
  const [starting, setStarting] = useState(false);
  const [startBlocked, setStartBlocked] = useState(false);
  const startInFlight = useRef(false);
  const verificationRequest = useRef(null);
  const rerunRequest = useRef(null);
  const dividerRequest = useRef(null);
  const [error, setError] = useState('');
  const [info, setInfo] = useState('');
  const [loadError, setLoadError] = useState('');
  const [query, setQuery] = useState('');
  const [lookup, setLookup] = useState(null);
  const [focus, setFocus] = useState(null);
  const busy = working || starting;
  const batch = run?.predictionVerification;
  const verifying = checkingPredictions(batch, run?.state);
  const active = run && (run.state === 'queued' || run.state === 'running' || verifying);
  const selectedItem = run && [...run.houses, ...run.gaps].find(item => item.id === selected);
  const canDraw = mapReady && !busy && !active;
  const drawingRange = tool === 'frame';
  const editingOutline = tool === 'replace';
  const editingDividers = tool === 'dividers';
  const demoMode = config?.demo === true;
  const draftReplay = demoMode && replay?.requestId === draft?.requestId ? replay : null;
  const blocked = START_BLOCKS[GOOGLE_PAUSED ? 'google_paused' : config?.google];
  const labels = config?.reasons ?? {};
  // Every poll replaces the run object. Its original selection is fixed for this run ID.
  const runReferenceInput = useMemo(() => run ? { selection: run.selection, start: run.start, census: true } : null, [run?.id]);
  const previewInput = useMemo(() => {
    if (!drawingRange) return draft || runReferenceInput;
    if (vertices.length < 3) return null;
    try {
      return { selection: selectionFromVertices(vertices), start: vertices[0], census: true };
    } catch {
      return null;
    }
  }, [drawingRange, draft, vertices, runReferenceInput]);
  const recordScope = showRecorded ? 'alamat' : previewInput ? (runId || 'selection') : null;
  const recorded = useRecordedAlamats(recordScope, request);
  const knownPlates = useMemo(() => selectionConfirmations(recorded.records, previewInput?.selection, runId),
    [recorded.records, previewInput?.selection, runId]);
  const saved = savedForSelection(outlinePreview, previewInput) ?? savedForSelection(restoredReferences, previewInput);
  const preview = outlinePreview?.input === previewInput ? outlinePreview : null;
  const analysis = preview?.analysis;
  const boundaryRun = run || analysis;
  const savedBoundaryView = run?.previewOnly && run.state === 'outlined';
  const previewCancelled = analysis?.state === 'cancelled' || preview?.code === 'preview_cancelled';
  const scanning = !drawingRange && !editingDividers && !previewCancelled && boundaryRun?.phase === 'partition' && boundaryRun.state !== 'cancelled' ? boundaryRun : null;
  const selectedBoundary = scanning?.partition?.outlines.find(item => item.id === selected);
  const outlineReady = !previewCancelled && analysis?.state === 'outlined';
  const outlinePending = analysis?.state === 'queued' || analysis?.state === 'running';
  const referenceOutlines = preview?.analysis ? null : preview?.demo ?? saved;
  const outlines = outlineReady && !editingDividers ? analysis : preview?.manual ?? referenceOutlines;
  const manualPreview = Boolean(preview?.manual && outlines === preview.manual);
  const demoPreview = Boolean(preview?.demo && outlines === preview.demo);
  const hasRoofGuides = demoPreview && (outlines.roofCount > 0 || outlines.gaps.some(gap => gap.source === 'open_buildings'));
  const archivedPreview = Boolean(preview?.saved && outlines === preview.saved);
  const selectedOutline = draft && !drawingRange ? outlines?.houses.find(house => house.id === selected) : null;
  const selectedGap = draft && !drawingRange ? outlines?.gaps.find(gap => gap.id === selected) : null;
  const reviewRequired = !outlineReady && Boolean(referenceOutlines?.gaps.some(gap => gap.reviewRequired));
  const canDivide = reviewRequired && referenceOutlines.houses.length === 0 && referenceOutlines.gaps.length === 1;
  const frontageReview = outlines?.houses.filter(house => house.frontageReview) ?? [];
  const previewIssue = analysis?.problem?.message ?? preview?.error;
  const boundaryControl = previewCancelled ? null : outlinePending ? 'pause' : analysis?.state === 'paused' ? 'resume' : null;
  const closedDraft = draft && !runId && !drawingRange && !editingDividers;
  const canReplay = demoMode && !analysis && outlines?.houses.length > 0;
  const hasOldOutlines = preview?.saved?.houses.length > 0 || preview?.saved?.gaps.length > 0;
  const draftSurveyAction = closedDraft && !previewCancelled && <button type="button" className={boundaryControl ? undefined : 'primary'} disabled={busy || GOOGLE_PAUSED}
    onClick={() => startSurvey(draft)}>{starting ? '正在启动…' : hasOldOutlines || canReplay ? '重新调查' : '开始调查'}</button>;

  function historyRefresh(signal) {
    request('', undefined, signal).then(data => setHistory(data.surveys)).catch(() => {});
  }

  useEffect(() => {
    let interrupted = false;
    return watchSurveyRead(async signal => {
      const [settings, catalog] = await Promise.all([request('/config', undefined, signal), request('', undefined, signal)]);
      if (signal.aborted) return;
      setConfig(settings);
      setHistory(catalog.surveys);
      setServiceError('');
      if (interrupted) setReconnected(value => value + 1);
      interrupted = false;
    }, err => {
      interrupted = true;
      setServiceError(err.message);
    });
  }, []);

  useEffect(() => {
    if (!runId || busy) return undefined;
    let wasActive = false;
    return watchSurveyRead(async signal => {
      const data = await request(`/${runId}`, undefined, signal);
      if (signal.aborted) return;
      setLoadError('');
      setRun(data);
      const checking = checkingPredictions(data.predictionVerification, data.state);
      if (data.state === 'running' || data.state === 'queued' || checking) {
        wasActive = true;
        return checking ? 1500 : 470;
      }
      if (wasActive) historyRefresh(signal);
      wasActive = false;
      if (data.houses.some(house => ['pending', 'running', 'retry'].includes(house.cameraReflectionStatus))) return 5000;
    }, err => setLoadError(err.status >= 400 && err.status < 500 ? err.message : '暂时无法获取调查进度，正在重连。'));
  }, [runId, busy, reconnected]);

  useEffect(() => {
    // A restored draft may have no in-memory outlines. Read its archive even if the
    // live service is slow or unavailable. Without a requestId this never starts a scan.
    if (!previewInput?.requestId || saved || showRecorded) return undefined;
    return watchSurveyRead(async signal => {
      const { selection, start } = previewInput;
      const result = await request('/outline-preview', { selection, start, census: true }, signal);
      if (!signal.aborted) setRestoredReferences({ input: previewInput, saved: result.saved });
    }, () => {});
  }, [previewInput, saved, showRecorded]);

  useEffect(() => {
    if (!previewInput || busy || showRecorded) return undefined;
    const controller = new AbortController();
    let stopFollowing;
    let timer;
    const cancel = () => {
      controller.abort();
      clearTimeout(timer);
      stopFollowing?.();
    };

    function update(next) {
      if (next.previewOnly === false) {
        openSurvey(next.id, next);
        return;
      }
      setOutlinePreview(old => old?.input === previewInput ? { ...old, analysis: next, code: '', error: '', disconnected: false } : old);
    }

    function follow(id) {
      stopFollowing = watchSurveyRead(async signal => {
        const next = await request(`/${id}`, undefined, signal);
        if (signal.aborted) return;
        update(next);
        if (next.state === 'queued' || next.state === 'running') return 500;
      }, err => setOutlinePreview(old => old?.input === previewInput ? { ...old, error: err.message, disconnected: true } : old));
    }

    async function load() {
      const signal = controller.signal;
      try {
        const result = await request('/outline-preview', previewInput, signal);
        if (signal.aborted) return;
        if (result.analysis?.previewOnly === false) {
          openSurvey(result.analysis.id, result.analysis);
          return;
        }
        setOutlinePreview({ input: previewInput, ...result });
        if (result.analysis) follow(result.analysis.id);
      } catch (err) {
        if (!signal.aborted) setOutlinePreview(old => ({
          ...(old?.input === previewInput ? old : {}), saved: savedForSelection(old, previewInput), input: previewInput, code: err.code, error: err.message,
        }));
      }
    }

    // Open drafts preview saved outlines. New image analysis waits until the boundary is closed.
    timer = setTimeout(load, previewInput.requestId ? 0 : 140);
    previewWatch.current = cancel;
    return () => {
      cancel();
      if (previewWatch.current === cancel) previewWatch.current = null;
    };
  }, [previewInput, config?.google, demoMode, previewRetry, busy, reconnected, showRecorded]);

  function urlFor(id, house = null) {
    const url = new URL(location.href);
    if (url.searchParams.get('survey') !== id || url.searchParams.get('house') !== house || !house) url.searchParams.delete('step');
    house ? url.searchParams.set('house', house) : url.searchParams.delete('house');
    id ? url.searchParams.set('survey', id) : url.searchParams.delete('survey');
    if (url.searchParams.get('view') !== 'alamat') url.searchParams.delete('view');
    window.history.replaceState(null, '', url);
  }

  function showAlamatMap(open) {
    setShowRecorded(open);
    setRecordId(null);
    const url = new URL(location.href);
    if (open) url.searchParams.set('view', 'alamat');
    else url.searchParams.delete('view');
    window.history.replaceState(null, '', url);
  }

  function fitAllRecords() {
    setRecordId(null);
    setRecordFit(value => value + 1);
  }

  function resetEdit(next) {
    dividerRequest.current?.abort();
    setTool(next);
    setNavigating(false);
    setVertices([]);
    setDrawError('');
    if (next !== 'pin') setPin(null);
  }

  function rememberDraft(next) {
    if (sessionDraft?.requestId !== next?.requestId) {
      previewWatch.current?.();
      setReplay(null);
      setShowRoofReferences(false);
      setFitDraft(false);
    }
    setDraft(next);
    try {
      if (next) sessionStorage.setItem(DRAFT_KEY, JSON.stringify(next));
      else sessionStorage.removeItem(DRAFT_KEY);
    } catch { /* The current page can still use the draft. */ }
  }

  function resetSurvey(next = null) {
    resetEdit(null);
    setRun(null); setRunId(null); setSelected(null); setLookup(null); setFocus(null); setRoad(null);
    rememberDraft(next);
    setError(''); setInfo(''); setLoadError(''); setStartBlocked(false);
    urlFor(null);
  }

  async function replaceDraft(next = null) {
    if (!sessionDraft || analysis?.state === 'outlined' || previewCancelled) {
      resetSurvey(next);
      return;
    }
    previewWatch.current?.();
    setBusy(true); setError('');
    try {
      await request('/outline-preview/cancel', { requestId: sessionDraft.requestId, census: sessionDraft.census });
      resetSurvey(next);
    } catch (err) {
      setError(err.message);
    } finally { setBusy(false); }
  }

  function returnToDraft() {
    resetSurvey(sessionDraft);
    setFitDraft(Boolean(sessionDraft));
  }

  function openSurvey(id, data = null, keepDraft = Boolean(runId)) {
    previewWatch.current?.();
    setRun(data); setRunId(id); setSelected(null); setLookup(null);
    setInfo(''); setError(''); setLoadError(''); setStartBlocked(false); setRoad(null); setFocus(null);
    if (!keepDraft) rememberDraft(null);
    resetEdit(null);
    urlFor(id);
  }

  async function openStreetReplay() {
    if (!demoMode || !draft || draftReplay?.loading) return;
    const { requestId, selection, start, dividers } = draft;
    setReplay({ requestId, loading: true });
    try {
      const data = await request('/outline-preview/replay', { selection, start, dividers });
      setReplay(current => current?.requestId === requestId ? { requestId, data } : current);
      const plates = new Map(data.houses.map(house => [house.id, house.confirmedPlate]));
      setOutlinePreview(current => applyConfirmedPlates(current, requestId, plates));
    } catch (err) {
      setReplay(current => current?.requestId === requestId ? { requestId, error: err.message } : current);
    }
  }

  async function saveReplayHouse(houseId, kind, payload) {
    const { requestId, selection, start, dividers } = draft;
    const result = await request(`/outline-preview/replay/${kind}`, { selection, start, dividers, houseId, ...payload },
      undefined, kind === 'recheck' ? 90_000 : undefined);
    if (kind === 'review') {
      setOutlinePreview(current => applyConfirmedPlates(current, requestId, new Map([[houseId, result.confirmedPlate]])));
    }
    setReplay(current => current?.requestId === requestId && current.data ? {
      ...current,
      data: { ...current.data, houses: current.data.houses.map(house => house.id === houseId ? { ...house, ...result } : house) },
    } : current);
  }

  async function startSurvey(target) {
    if (GOOGLE_PAUSED || working || startInFlight.current) return;
    previewWatch.current?.();
    startInFlight.current = true;
    setStarting(true);
    setStartBlocked(false);
    setError('');
    try {
      const settings = await request('/config');
      setConfig(settings);
      if (settings.google !== 'ready') {
        setStartBlocked(true);
        return;
      }
      let { requestId } = target;
      if (!requestId) {
        if (rerunRequest.current?.runId !== target.id) {
          rerunRequest.current = { runId: target.id, requestId: crypto.randomUUID() };
        }
        requestId = rerunRequest.current.requestId;
      }
      const data = target.id
        ? await request(`/${target.id}/rerun`, { requestId })
        : await request('', { requestId, selection: target.selection, start: target.start });
      rerunRequest.current = null;
      openSurvey(data.id, data, Boolean(runId && requestId !== sessionDraft?.requestId));
    } catch (err) {
      if (START_BLOCKS[err.code]) {
        setConfig(current => ({ ...current, google: err.code }));
        setStartBlocked(true);
      } else setError(err.message);
    } finally {
      startInFlight.current = false;
      setStarting(false);
    }
  }

  async function controlBoundary(action) {
    if (!analysis || busy) return;
    previewWatch.current?.();
    setBusy(true); setError('');
    try {
      const next = await request(`/${analysis.id}/control`, { action });
      setOutlinePreview(old => old?.input === previewInput ? { ...old, analysis: next, code: '', error: '', disconnected: false } : old);
    } catch (err) { setError(err.message); }
    finally { setBusy(false); }
  }

  async function control(action) {
    if (!run || busy) return;
    setBusy(true); setError('');
    try { setRun(await request(`/${run.id}/control`, { action })); }
    catch (err) { setError(err.message); }
    finally { setBusy(false); }
  }

  async function verifyPredictions() {
    if (!run || busy || verifying || verificationRequest.current?.sending) return;
    const key = `alamat.verify-predictions.${run.id}`;
    const base = batch?.id || '';
    let previous = verificationRequest.current;
    if (previous?.key !== key || previous?.base !== base) {
      try { previous = JSON.parse(sessionStorage.getItem(key)); } catch { previous = null; }
    }
    const requestId = previous?.key === key && previous.base === base ? previous.requestId : crypto.randomUUID();
    const pending = { key, base, requestId };
    verificationRequest.current = { ...pending, sending: true };
    try { sessionStorage.setItem(key, JSON.stringify(pending)); } catch { /* Keep the same request for retries in this tab. */ }
    setBusy(true); setError(''); setInfo('');
    try {
      const data = await request(`/${run.id}/verify-predictions`, { requestId });
      setRun(current => current?.id === data.id ? data : current);
      verificationRequest.current = null;
      try { sessionStorage.removeItem(key); } catch { /* The new batch id also expires the request. */ }
    } catch (err) {
      verificationRequest.current = pending;
      setError(err.message);
    } finally { setBusy(false); }
  }

  async function revise(mode, houseIds, extra) {
    if (busy || !run) return;
    setBusy(true); setError('');
    try {
      const data = await request(`/${run.id}/revisions`, { requestId: crypto.randomUUID(), mode, houseIds, outlineEpoch: run.outlineEpoch,
        ...(road ? { road } : {}), ...extra });
      openSurvey(data.id, data);
    } catch (err) { setError(err.message); }
    finally { setBusy(false); }
  }

  async function review(payload) {
    if (busy || !selectedItem) return false;
    setBusy(true); setError('');
    try {
      const change = await request(`/${run.id}/houses/${selectedItem.id}/reviews`, payload);
      setRun(change.run);
      setInfo(CHECK_STATES[change.registry?.status] || '复核已保存。');
      resetEdit(null);
      return true;
    } catch (err) { setError(err.message); return false; }
    finally { setBusy(false); }
  }

  async function zoomShot(attempt) {
    if (busy || !selectedItem) return;
    setBusy(true);
    setError('');
    try {
      const data = await request(`/${run.id}/houses/${selectedItem.id}/shots/${attempt}/zoom`, {}, undefined, 175_000);
      setRun(current => current?.id === data.id ? data : current);
    } catch (err) { setError(err.message); }
    finally { setBusy(false); }
  }

  async function recheckHouse(number) {
    if (busy || !selectedItem) return false;
    setBusy(true);
    setError('');
    try {
      const data = await request(`/${run.id}/houses/${selectedItem.id}/recheck`, { number: number.trim() });
      setRun(current => current?.id === data.id ? data : current);
      return true;
    } catch (err) { setError(err.message); return false; }
    finally { setBusy(false); }
  }

  function select(id) {
    if (tool === 'merge') {
      if (id !== selected) revise('merge', [selected, id], {});
      return;
    }
    if (run && !selected && window.matchMedia('(max-width: 690px)').matches) {
      mapReturnScroll.current = window.scrollY;
      const map = document.querySelector('.map-card');
      if (map && map.getBoundingClientRect().top < -40) map.scrollIntoView({ block: 'start' });
    }
    if (run) urlFor(run.id, run.houses.some(house => house.id === id) ? id : null);
    setFocus(null);
    setSelected(id);
    setRoad(null);
    resetEdit(null);
  }

  async function saveDividers(dividers) {
    if (!draft || dividerRequest.current) return;
    const controller = new AbortController();
    const signal = controller.signal;
    dividerRequest.current = controller;
    setBusy(true);
    setVertices([]);
    setDrawError('');
    try {
      const next = { ...draft, dividers };
      const manual = dividers.length ? await request('/outline-preview/divide', next, signal) : null;
      if (!signal.aborted) {
        setOutlinePreview({ ...preview, input: next, manual });
        rememberDraft(next);
      }
    } catch (err) {
      if (!signal.aborted) setDrawError(err.message);
    } finally {
      dividerRequest.current = null;
      setBusy(false);
    }
  }

  function addVertices(points) {
    setDrawError('');
    if (editingDividers) {
      if (busy || !draft) return;
      if (points.length === 2) {
        saveDividers([...(draft.dividers ?? []), points.map(p => [p.lng, p.lat])]);
      } else setVertices(points);
      return;
    }
    if (drawingRange) {
      if (points.length > MAX_POLYGON_POINTS) {
        setDrawError(`已达到 ${MAX_POLYGON_POINTS} 个角。请点起点闭合，或撤销末点。`);
        return;
      }
      const corner = points.at(-1);
      if (corner && points.slice(0, -1).some(point => point.lng === corner.lng && point.lat === corner.lat)) {
        setDrawError('这个角已经点过了。请点下一个角。');
        return;
      }
    }
    setVertices(points);
    if (tool === 'road' && points.length === 2) {
      setRoad(points.map(p => [p.lng, p.lat]));
      resetEdit(null);
    }
    if (tool === 'split' && points.length === 2) {
      revise('split', [selected], { line: points.map(p => [p.lng, p.lat]) });
      resetEdit(null);
    }
  }

  function finishArea(points) {
    if (busy || points.length < 3) return;
    let selection;
    try {
      selection = selectionFromVertices(points);
    } catch (err) {
      setDrawError(err.message);
      return;
    }
    if (tool === 'replace') {
      revise('replace', [selected], { geometry: selection });
      resetEdit(null);
    } else {
      replaceDraft({ requestId: crypto.randomUUID(), selection, start: points[0], census: true });
    }
  }

  useEffect(() => {
    if (!tool || showRecorded) return undefined;
    function onKey(event) {
      if (event.defaultPrevented || event.isComposing || event.target.closest?.('input, select, textarea, [contenteditable="true"]')) return;
      if (event.key === 'Escape' && (!busy || editingDividers)) resetEdit(null);
      else if (!(drawingRange || editingOutline) || busy) return;
      else if (event.key === 'Enter' && !event.target.closest?.('button, a')) finishArea(vertices);
      else if (event.key === 'Backspace' || ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'z')) {
        addVertices(vertices.slice(0, -1));
      } else return;
      event.preventDefault();
    }
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [tool, vertices, busy, config, selected, showRecorded]);

  async function search(event) {
    event.preventDefault();
    const address = query.trim();
    if (!address || busy) return;
    if (showRecorded) showAlamatMap(false);
    setBusy(true); setError(''); setInfo('');
    try {
      const match = await request('/address', { address, countryCode: 'MY' });
      if (GOOGLE_PAUSED) {
        setLookup({ address, point: match.entrance, verified: match.status === 'resolved' });
        setInfo(match.status === 'resolved' ? '已找到正式地址库中的核实入口。' : '本地地址库未找到已核实入口。');
        return;
      }
      if (sessionDraft && analysis?.state !== 'outlined' && !previewCancelled) {
        previewWatch.current?.();
        await request('/outline-preview/cancel', { requestId: sessionDraft.requestId, census: sessionDraft.census });
      }
      resetSurvey();
      if (match.status === 'resolved') {
        setLookup({ address, point: match.entrance, verified: true });
        setFocus({ point: match.entrance });
      } else if (mapKey && match.reason !== 'unsupported_country') {
        const maps = await loadGoogleMaps(mapKey);
        const { results } = await new maps.Geocoder().geocode({ address, componentRestrictions: { country: 'MY' }, region: 'my' });
        const where = results?.[0]?.geometry?.location?.toJSON();
        setLookup({ address, point: where, verified: false });
        if (where) setFocus({ point: where });
      } else setLookup({ address });
    } catch (err) {
      setLookup({ address });
      setError(err.message || '暂时无法在地图定位，请用 Google Maps 打开该地址。');
    }
    finally { setBusy(false); }
  }

  const surveyFeatures = useMemo(() => {
    const partition = scanning?.partition;
    const visible = item => ({
      geometry: Object.hasOwn(item, 'mapGeometry') ? item.mapGeometry : item.geometry,
      boundaryStatus: item.boundaryStatus,
    });
    if (partition) return (partition.outlines || []).map(item => ({
      id: item.id, ...visible(item), order: item.order, anchor: item.gateBoundary?.mapPoint || item.anchor, issue: item.issue, provisional: !item.gateBoundary,
      ...(item.gateBoundary && !item.boundaryStatus ? { geometry: null, boundaryStatus: 'gate_only' } : {}),
      uncertainEdges: item.gateBoundary?.uncertainEdges, primary: item.gateBoundary?.mapPoint, gatePoint: item.gateBoundary?.point,
    }));
    if (drawingRange || draft) {
      if (!outlines) return EMPTY_RECORDS;
      const roofReferences = demoPreview && showRoofReferences && !drawingRange
        ? (outlines.roofReferences ?? []).map(item => ({ id: item.id, geometry: item.geometry, preview: true, roofReference: true })) : [];
      const houseOutlines = [...outlines.gaps, ...outlines.houses].map(item => ({
        id: item.id, ...visible(item), anchor: item.anchor, issue: item.issue, order: item.order,
        confirmedPlate: item.confirmedPlate, preview: true, historical: !outlineReady, frontageReview: item.frontageReview,
        uncertainEdges: item.gateBoundary?.uncertainEdges, provisional: item.boundaryStatus === 'satellite_only',
        manual: item.manual, primary: item.gateBoundary?.mapPoint, gatePoint: item.gateBoundary?.point,
      }));
      return [...roofReferences, ...houseOutlines];
    }
    return run ? [...run.gaps, ...run.houses].map(item => {
      const { kind, plate } = houseOutcome(item);
      return { id: item.id, ...visible(item), anchor: item.anchor, issue: item.issue, order: item.order,
        confirmedPlate: kind === 'confirmed' ? plate : null, predictedPlate: kind === 'predicted' ? plate : null,
        visiblePrefix: kind === 'partial' ? plate : null, street: item.street, gatePoint: item.gateBoundary?.point,
        editedOutline: item.outlineVersion > 1 || Boolean(item.previousOrders?.length),
        blockStoredPlate: ['rejected', 'unreadable'].includes(item.reviews?.findLast(review => review.action !== 'located')?.action),
        uncertainEdges: item.gateBoundary?.uncertainEdges, provisional: item.boundaryStatus === 'satellite_only',
        primary: effectiveHouse(item).primary ||
          (!item.reviews?.some(review => review.action === 'rejected') && (item.gateBoundary?.mapPoint || item.gateBoundary?.point)) };
    }) : [];
  }, [drawingRange, draft, outlines, outlineReady, demoPreview, showRoofReferences, run, scanning]);
  const useReferences = !drawingRange && !editingDividers && !previewCancelled &&
    (scanning || outlineReady || (run && run.state !== 'cancelled'));
  // Camera shots and polling timestamps do not change the geometry to clip.
  const layerData = JSON.stringify(surveyFeatures);
  const references = useReferences ? saved : null;
  const partitioning = Boolean(scanning);
  const settled = !partitioning && Boolean((run?.houses.length || outlineReady) && !drawingRange && !editingDividers);
  const layers = useMemo(() => mergeBoundaryLayers(references, JSON.parse(layerData), partitioning, { settled,
    confirmations: editingDividers ? EMPTY_RECORDS : knownPlates, layouts: recorded.layouts || EMPTY_RECORDS, selection: previewInput?.selection }),
    [references, layerData, partitioning, settled, editingDividers, knownPlates, recorded.layouts, previewInput?.selection]);
  const houseRecords = useMemo(() => new Map(layers.filter(item => item.savedConfirmation)
    .map(item => [item.id, item.savedConfirmation])), [layers]);
  const displayRun = useMemo(() => run && houseRecords.size
    ? { ...run, houses: run.houses.map(house => houseRecords.has(house.id) ? { ...house, savedConfirmation: houseRecords.get(house.id) } : house) }
    : run, [run, houseRecords]);
  const inspected = selectedItem && (displayRun?.houses.find(house => house.id === selectedItem.id) || selectedItem);
  const features = useMemo(() => layers.map(item => ({ ...item, selected: item.id === selected })), [layers, selected]);
  const savedHouseCount = drawingRange ? 0 : layers.filter(item => item.historical && item.order && !item.manual).length;
  const selectedRecord = layers.find(item => item.historical && item.id === selected);
  const recordedItems = showRecorded ? recorded.records || EMPTY_RECORDS : null;
  const mapFeatures = useMemo(() => recordedItems ? recordedItems.map(item => ({ ...item,
    selected: item.id === recordId, confirmedPlate: ['confirmed', 'registered'].includes(item.kind) ? item.plate : null,
    predictedPlate: item.kind === 'predicted' ? item.plate : null, visiblePrefix: item.kind === 'partial' ? item.plate : null,
  })) : features, [recordedItems, recordId, features]);
  let status = '选择范围';
  if (run) status = verifying ? '核实推测门牌' : { outlined: '分户完成', paused: '已暂停', queued: '调查已排队', failed: '调查失败', cancelled: '分户已取消' }[run.state] ||
    ((run.phase === 'read' || run.phase === 'report') && ROUND_TITLES[run.readRound]) || PHASES[run.phase];
  else if (runId) status = '读取调查';
  else if (starting) status = '正在启动调查';
  else if (drawingRange) status = '正在画范围';
  else if (draftReplay?.data && !editingDividers) status = '街景和门牌回看';
  else if (previewCancelled) status = '分户已取消';
  else if (outlineReady) status = '分户完成';
  else if (analysis?.state === 'paused') status = '分户已暂停';
  else if (outlinePending) status = '自动分户';
  else if (draft) status = '范围已选定';

  const draftTimeline = !run && !runId && !draftReplay?.data && !drawingRange && !editingDividers && (scanning || (outlineReady && analysis));
  const showTimeline = Boolean(draftTimeline || (run && (run.state !== 'completed' || verifying)));
  const timelineDisconnected = Boolean(run ? loadError : preview?.disconnected);
  const cancelLabel = tool ? '取消绘制' : runId ? '关闭当前调查' : outlineReady ? '关闭分户结果' : '取消选区';

  const inspectingHouse = Boolean(inspected && !inspected.issue && config);
  const historyPicker = (!demoMode || history.length > 0 || runId) && <SurveyHistory histories={history} current={runId}
    starting={busy} onChange={id => openSurvey(id, null, true)} />;
  const inspector = selectedItem && config && (!savedBoundaryView || inspectingHouse) && <Inspector key={`${run.id}:${selectedItem.id}`} item={inspected} run={displayRun}
          disconnected={timelineDisconnected} mapReady={mapReady} mapPeek={Boolean(focus?.fromStory)} onMap={(point, gate) => setFocus({ point, gate, fromStory: true })} onReturnToStory={() => setFocus(null)} onSelect={select} config={config} busy={busy}
          editing={tool} pin={pin} road={road} onTool={resetEdit} onReview={review} onZoom={zoomShot} onRecheck={recheckHouse}
          onClear={() => {
            urlFor(run.id);
            setSelected(null); setFocus(null); setRoad(null); resetEdit(null);
            const top = mapReturnScroll.current;
            mapReturnScroll.current = null;
            if (top != null && window.matchMedia('(max-width: 690px)').matches) requestAnimationFrame(() => window.scrollTo({ top, behavior: 'instant' }));
          }} />;
  return <div className="survey-app">
    <header className="app-header">
      <div className="brand"><span className="brand-icon" aria-hidden="true"><i /><i /><i /></span><b>alamat</b><span className="brand-caption">逐户调查{demoMode && ' · 演示'}</span></div>
      <form className="address-search" onSubmit={search}>
        <label className="sr-only" htmlFor="address-query">搜索马来西亚地址</label>
        <input id="address-query" placeholder="输入马来西亚地址或街名" value={query} maxLength="500" onChange={e => setQuery(e.target.value)} />
        <button disabled={busy || !query.trim() || active} title="搜索地址">查找</button>
      </form>
      <span className="brand-caption">Google Maps · Street View</span>
    </header>
    <main className={'workspace' + (run ? ' survey-workbench' : '')}>
      <section className="map-card" aria-label="调查地图与画框">
        <div className={'map-toolbar' + (showRecorded ? ' recorded-toolbar' : '')}>
          <div className="inline">
            <button type="button" className="primary" disabled={!canDraw} aria-pressed={!showRecorded && drawingRange}
              onClick={() => { if (showRecorded) showAlamatMap(false); if (!drawingRange) resetEdit('frame'); }}>画框</button>
            <button type="button" aria-pressed={showRecorded} aria-controls="saved-alamats" title="查看已记录的户框和门牌"
              onClick={() => showAlamatMap(!showRecorded)}>Alamat</button>
          </div>
          {showRecorded && <div className="recorded-map-controls">
            <label><input type="checkbox" checked={showRecordNumbers} onChange={event => setShowRecordNumbers(event.target.checked)} />显示门牌</label>
            <button type="button" disabled={!mapReady || !recordedItems?.length} onClick={fitAllRecords}>显示全部户框</button>
          </div>}
          <button type="button" disabled={!mapReady} onClick={() => setBasemap(value => value === 'hybrid' ? 'roadmap' : 'hybrid')}>
            {basemap === 'hybrid' ? '街道图' : '卫星图'}
          </button>
        </div>
        <HouseSurveyMap mapKey={mapKey} basemap={basemap}
          activeArea={draft?.selection || run?.selection} fitId={run?.id || (fitDraft ? draft?.requestId : null)} focus={focus}
          features={mapFeatures} recordedItems={recordedItems} recordedFit={recordFit} showRecordNumbers={showRecordNumbers}
          selectedPin={showRecorded ? null : pin || lookup?.point}
          tool={showRecorded || tool === 'merge' ? null : tool} navigating={navigating} vertices={showRecorded ? EMPTY_RECORDS : vertices} onReady={setMapReady}
          onVertices={addVertices} onPoint={where => { setPin(where); setTool(null); }} onSelect={showRecorded ? setRecordId : select}
          onFinish={() => finishArea(vertices)}>
          {!mapKey && !GOOGLE_PAUSED && <KeyForm onSave={key => { saveGoogleKey(key); needsGoogleReload(key) ? location.reload() : setMapKey(key); }} />}
          {showRecorded ? <button type="button" className="map-cancel" aria-label="关闭 Alamat 地图" onClick={() => showAlamatMap(false)}>×</button> : <>
          {(tool || ((draft || runId) && !starting)) && <button type="button" className="map-cancel" disabled={busy && !editingDividers}
            aria-label={cancelLabel} title={cancelLabel} onClick={() => {
              if (tool) {
                resetEdit(null);
                return;
              }
              if (runId) {
                returnToDraft();
                historyRefresh();
              } else replaceDraft();
            }}>
            <span aria-hidden="true">×</span>
          </button>}
          {scanning && <div className="draw-controls frame-guide" aria-label="地图分户进度"><p className="draw-hint">
            {scanning.state === 'paused' ? '分户已暂停' : scanning.state === 'failed' ? '分户已中断' : scanning.state === 'queued' ? '等待分户' : '正在分户'}
            {Number.isInteger(scanning.partition?.roofReviews) ? ' · 正在核对屋顶与大门' : scanning.partition?.segments ? ` · 临街清点 ${scanning.partition.segments.done} / ${scanning.partition.segments.total} 段`
              : ` · 卫星图 ${scanning.progress.tiles} / ${scanning.partition?.total ?? '…'} 张`}
          </p></div>}
          {drawingRange && <div className="draw-controls frame-guide">
            <p className="draw-hint" role="status">已点 {vertices.length} 个角 · {vertices.length < 3 ? '沿边界点选，至少 3 个角' : '点回起点闭合'}</p>
            {outlines?.houses.length > 0 && <p className="draw-hint">{outlines.houses.length} 个旧户框</p>}
            {drawError && <>
              <p className="draw-error" role="alert">{drawError}</p>
              {vertices.length > 0 && <div className="draw-actions"><button type="button" onClick={() => addVertices(vertices.slice(0, -1))}>撤销末点</button></div>}
            </>}
          </div>}
          {editingDividers && <div className="draw-controls" aria-label="手动画分界">
            <p className="draw-hint" role="status">{busy ? '正在核对分界线'
              : vertices.length ? '点分界线的另一端' : '在分界线的两端各点一次'}</p>
            {drawError && <p className="draw-error" role="alert">{drawError}</p>}
            <div className="draw-actions">
              {draft?.dividers?.length > 0 && <button type="button" disabled={busy}
                onClick={() => saveDividers(draft.dividers.slice(0, -1))}>撤销上条分界</button>}
              <button type="button" disabled={busy} className="primary" onClick={() => resetEdit(null)}>完成分界</button>
            </div>
          </div>}
          {tool && !drawingRange && !editingDividers && <div className="draw-controls" aria-label="画框操作">
            <p className="draw-hint" role="status">{navigating ? '可以平移或缩放地图，画好的点会保留。' : editingOutline
              ? `${vertices.length} 个顶点 · ${vertices.length < 3 ? '沿边界点选，至少 3 点' : '点起点闭合，或拖动顶点调整'}`
              : DRAW_GUIDE[tool]}</p>
            {drawError && <p className="draw-error" role="alert">{drawError}</p>}
            <div className="draw-actions">
              {editingOutline && <>
                <button type="button" disabled={!vertices.length || busy} onClick={() => addVertices(vertices.slice(0, -1))}>撤销末点</button>
                <button type="button" className="primary" disabled={vertices.length < 3 || busy}
                  aria-keyshortcuts="Enter" onClick={() => finishArea(vertices)}>完成范围</button>
              </>}
              {tool !== 'merge' && <button type="button" aria-pressed={navigating} onClick={() => setNavigating(value => !value)}>
                {navigating ? '继续绘制' : '移动地图'}
              </button>}
            </div>
          </div>}
          </>}
        </HouseSurveyMap>
        <div className="map-footer">
          {showRecorded ? <span>点户框查看记录。虚线表示仍待核实的分界。</span> : <>
          <span>{GOOGLE_PAUSED ? 'Google 调用已暂停，可查阅已保存的调查'
            : (run?.roofSummary || analysis?.roofSummary) ? '绿点标大门 · 绿框已配对 · 黄虚线为候选屋顶'
            : scanning ? '绿线圈定选区。绿点标出街景已拍到的大门。'
            : features.some(item => item.savedOutlineRun) ? '户框沿用与本次大门逐一匹配的已存边界'
            : run ? '绿线圈定选区 · 户框用于逐户取景'
            : demoMode ? (demoPreview && draft && !drawingRange
              ? '绿线圈定选区 · 橙框标记需复核的区段'
              : '演示 · 闭合选区后查看户框和待核范围')
            : config?.google === 'authorization_pending' ? 'Google 地图可查看 · 自动分户和拍照暂未启用' : '圈选你要调查的临街房屋。'}</span>
          {savedHouseCount > 0 && <span className="map-plate-key saved-boundary-key"><i aria-hidden="true" />已有记录 {savedHouseCount} 户</span>}
          {scanning && features.some(item => item.provisional && !item.issue) && <span className="map-plate-key satellite-boundary-key"><i aria-hidden="true" />卫星候选</span>}
          {features.some(item => item.confirmedPlate) && <span className="map-plate-key"><i aria-hidden="true" />已确认门牌</span>}
          {features.some(item => item.visiblePrefix) && <span className="map-plate-key partial"><b aria-hidden="true">…</b>部分读清</span>}
          {features.some(item => item.predictedPlate) && <span className="map-plate-key"><b aria-hidden="true">≈</b>推测门牌</span>}
          {run?.parentId && <button type="button" className="subtle" disabled={busy} onClick={() => openSurvey(run.parentId)}>查看修正前调查</button>}
          {run?.revisions?.map((id, index) => <button type="button" className="subtle" key={id} disabled={busy} onClick={() => openSurvey(id)}>修正调查 {index + 1}</button>)}
          {lookup && <a href={googleLink(lookup.address)} target="_blank" rel="noreferrer">{lookup.verified ? '已核实入口' : '在 Google Maps 查看'} ↗</a>}
          </>}
        </div>
      </section>

      {showRecorded && <RecordedAlamats {...recorded} request={request} selectedId={recordId} onSelect={setRecordId} onFitAll={fitAllRecords}
        onClose={() => showAlamatMap(false)} onOpenHouse={item => {
          showAlamatMap(false);
          if (item.runId !== runId) openSurvey(item.runId);
          resetEdit(null);
          setRoad(null);
          setSelected(item.houseId);
          setFocus(null);
          urlFor(item.runId, item.houseId);
        }} />}
      <aside hidden={showRecorded} className={run ? 'survey-panel run-panel' : 'survey-panel'} data-inspecting={Boolean(selectedItem && config && !tool)} data-story={inspectingHouse} data-live={showTimeline} data-map-peek={Boolean(inspectingHouse && focus?.fromStory)} aria-label="逐户调查结果">
        {!inspectingHouse && <div className="panel-heading"><div>
          {!run && !showTimeline && <p className="eyebrow">{demoMode && !runId ? '演示' : '调查结果'}</p>}
          <h1>{showTimeline ? 'AI 调查进度' : run ? '门牌调查结果' : status}</h1></div>
          {historyPicker}
        </div>}
        {run && !inspectingHouse && !showTimeline && <SurveyContext run={run} status={status} />}
        {selectedRecord && <p className="progress-line" role="status">{selectedRecord.confirmedPlate ? `已存门牌 ${selectedRecord.confirmedPlate}` : '已有户框记录'}
          {selectedRecord.recordRun && <a href={`/survey-evidence/${selectedRecord.recordRun}/houses/${selectedRecord.houseId}.html`} target="_blank" rel="noreferrer"> 查看原调查证据 ↗</a>}</p>}
        {runId && sessionDraft && !inspectingHouse && <button type="button" className="subtle" disabled={busy} onClick={returnToDraft}>
          返回分户选区
        </button>}
        {error && <p className="service-message error" role="alert">{error}</p>}
        {(loadError || serviceError) && !(showTimeline && timelineDisconnected) && <p className="service-message error" role="alert">{loadError || serviceError}</p>}
        {info && <p className="service-message" role="status">{info}</p>}
        {run?.problem && <p className="service-message error" role="alert">{run.problem.message}</p>}
        {starting ? <div className="start-message" role="status"><strong>正在联系调查服务</strong></div>
          : blocked && (closedDraft || ((finished(run) || savedBoundaryView) && startBlocked)) ? <div className="start-message blocked" role="status">
            <strong>{startBlocked ? '调查未启动' : blocked[0]}</strong><p>{blocked[1]}</p>
          </div> : null}
        {inspectingHouse && inspector}
        {savedBoundaryView && !inspectingHouse ? <>
          <SurveyTimeline run={run} disconnected={timelineDisconnected} />
          <SavedBoundaryResult run={run} selected={selectedItem} onSelect={select} onStart={startSurvey} starting={starting} />
        </>
          : run ? <HouseSurveyResults key={run.id} run={displayRun} model={config?.model} selected={selectedItem?.id} selectedBoundary={selectedBoundary} merging={tool === 'merge'}
          active={active} verifying={verifying} busy={busy} starting={starting} googleReady={config?.google === 'ready'}
          storyContext={inspectingHouse && <>{historyPicker}
            {sessionDraft && <button type="button" className="subtle" disabled={busy} onClick={returnToDraft}>返回分户选区</button>}
            {savedBoundaryView && <PreviewStart run={run} starting={starting} onStart={startSurvey} />}</>}
          googlePaused={GOOGLE_PAUSED} labels={labels} disconnected={timelineDisconnected} showTimeline={showTimeline} onControl={control}
          onVerify={verifyPredictions} onRerun={() => startSurvey(run)} onSelect={select} /> : runId ? (!loadError && <p className="progress-line" role="status">正在读取调查进度。</p>) : drawingRange ? null
          : draftReplay?.data && !editingDividers ? <StreetReplay houses={draftReplay.data.houses} selected={selected}
            canRecheckStreet={config?.google === 'ready'} surveyAction={draftSurveyAction} onSelect={select} onSave={saveReplayHouse}
            onClose={() => { setReplay(null); setSelected(null); }} />
          : draft ? <section className="draft-summary" aria-label="已保存的调查选区">
          {draftTimeline && <SurveyTimeline run={draftTimeline} disconnected={timelineDisconnected} />}
          <div className={draftTimeline ? 'timeline-controls' : 'draft-tools'}>
            {!editingDividers && <div className="inline wrap draft-actions">
              {boundaryControl && !blocked && <button type="button" className="primary"
                disabled={busy} onClick={() => controlBoundary(boundaryControl)}>{boundaryControl === 'pause' ? '暂停分户' : '继续分户'}</button>}
              {outlineReady && analysis.houses.length > 0 ? <button type="button" className="primary" disabled={busy || GOOGLE_PAUSED}
                onClick={() => startSurvey(draft)}>{starting ? '正在启动…' : '开始逐户查门牌'}</button> : draftSurveyAction}
              {canReplay && <button type="button" disabled={busy || draftReplay?.loading}
                onClick={openStreetReplay}>{draftReplay?.loading ? '正在读取历史记录' : '查看街景和门牌'}</button>}
              {canDivide && <button type="button" disabled={!canDraw}
                onClick={() => resetEdit('dividers')}>{manualPreview ? '继续画分界' : '手动画分界'}</button>}
              {previewIssue && !boundaryControl && !blocked && !previewCancelled && <button type="button" disabled={busy}
                onClick={() => setPreviewRetry(count => count + 1)}>重试分户</button>}
            </div>}
            <details className="run-process draft-area-details">
              <summary>选区详情</summary>
              <dl className="draft-details">
                <div><dt>选区顶点</dt><dd>{draft.selection.coordinates[0].length - 1}</dd></div>
                <div><dt>起笔点</dt><dd>{localizePoint(draft.start)}</dd></div>
              </dl>
            </details>
          </div>
          <div className="outline-summary" role="status">
            {demoPreview ? <strong>逐户边界尚未补齐</strong>
              : manualPreview ? <strong>手动分界 · {outlines.houses.length} 个区段</strong>
              : outlines?.houses.length > 0
              ? outlineReady ? null : <strong>旧调查边界 · {outlines.houses.length} 个候选</strong>
              : outlineReady ? null
              : reviewRequired ? <strong>这排的分界有误，实际户数待确认</strong>
              : !scanning && preview?.saved && !outlinePending ? <p>这个范围内暂无旧调查边界。</p> : null}
            {!demoPreview && !outlines?.roofSummary && outlines?.gaps.length > 0 && (!reviewRequired || outlines.gaps.length > 1) && <p>{outlines.gaps.length} 个橙色区段待确认</p>}
            {demoPreview && <>
              <p>{outlines.archiveCount > 0 ? `找到 ${outlines.archiveCount} 个旧户框。` : '暂无旧户框。'} 绿线内的空白处也可能有房屋。</p>
              {outlines.gaps.length > 0 && <p>橙框标出 {outlines.gaps.length} 处需复核的轮廓。</p>}
              {outlines.roofCount > 0 && <label className="roof-reference-toggle">
                <input type="checkbox" checked={showRoofReferences} onChange={event => setShowRoofReferences(event.target.checked)} />
                显示屋顶参考（{outlines.roofCount} 个）
              </label>}
              {outlines.coverage === 'partial' && <p>选区有一部分超出演示数据覆盖范围。</p>}
              {hasRoofGuides && <p>屋顶参考用于定位建筑。<a href="https://developers.google.com/earth-engine/datasets/catalog/GOOGLE_Research_open-buildings_v3_polygons" target="_blank" rel="noreferrer">{outlines.attribution}</a></p>}
            </>}
            {demoMode && !draft.census && preview?.saved && !preview.demo && !preview.analysis && <p>演示建筑数据覆盖 Taman Desa Temiang。</p>}
            {archivedPreview && outlines.houses.length > 0 && <p>这里显示的是已保存的部分边界。空白处目前没有可用的逐户框。</p>}
            {archivedPreview && outlines.streets?.length > 0 && <details className="outline-coverage">
              <summary>{outlines.streets.length} 条路有旧户框记录</summary>
              <p>{outlines.streets.toSorted((a, b) => a.localeCompare(b, 'zh-CN', { numeric: true })).join('、')}</p>
            </details>}
            {selectedGap && <p role="status">{selectedGap.reason || '这个区段的街景证据还不足以划出独立户框。'}</p>}
            {selectedOutline ? <p><strong>{selectedOutline.manual ? '已选区段' : '已选户序'} {selectedOutline.order}
              {selectedOutline.confirmedPlate && ` · 门牌 ${selectedOutline.confirmedPlate}`}</strong></p>
              : !selectedGap && outlines?.houses.length > 0 && !editingDividers && <p>放大地图或点单个框查看{manualPreview ? '区段编号' : '户序'}。</p>}
            <BoundaryEvidence item={selectedOutline} />
            {outlineReady && <a className="subtle" href={'?survey=' + analysis.id}>打开已保存的分户结果 ↗</a>}
            {frontageReview.length > 0 && <p className="frontage-review">第 {frontageReview.map(house => house.order).join('、')} 户已补齐临街边界，待复核。</p>}
            <BoundaryEvidence item={selectedBoundary} />
            {selectedBoundary?.issue && <p>{selectedBoundary.reason || labels[selectedBoundary.issue]}</p>}
            {!scanning && !preview && <p>正在读取逐户边界。</p>}
          </div>
          {previewIssue && !timelineDisconnected && <p className="service-message error" role="alert">{previewIssue}</p>}
          {draftReplay?.error && <p className="service-message error" role="alert">{draftReplay.error}</p>}
        </section> : <div className="getting-started">
          <h2>点「画框」，沿边点选，点回起点闭合</h2>
          <p>{config?.google === 'ready' ? '闭合后沿街清点大门，逐段显示户框。点一户可看分界依据。' : '闭合后显示选区内已有的户框和待核范围。'}</p>
          {lookup && <p>{lookup.verified ? '已找到正式地址库中的核实入口。' : '查看搜索位置，在地图上圈选附近的房屋。'}</p>}
        </div>}
        {!inspectingHouse && inspector}
      </aside>
    </main>
  </div>;
}

createRoot(document.getElementById('root')).render(<Alamat />);
