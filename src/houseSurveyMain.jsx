import { getLanguage, LanguageSwitch, ui } from './workbenchLanguage.jsx';
import { localizeServiceMessage } from '../server/survey-messages.js';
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
const PHASES = {
  partition: ui('自动分户', 'Automatic house outlines'),
  capture: ui('逐户首拍', 'First photos'),
  read: ui('读门牌与补拍', 'Read house numbers and take follow-up photos'),
  report: ui('整理证据', 'Organize evidence'),
  complete: ui('调查完成', 'Survey complete'),
};
const ROUND_TITLES = {
  1: ui('第一轮 · 识别院门门牌', 'Round 1 · Read numbers at the gate'),
  2: ui('第二轮 · 查入口和屋门', 'Round 2 · Check entrances and front doors'),
  3: ui('第三轮 · 推测门牌', 'Round 3 · Estimate house numbers'),
};
const CHECK_STATES = {
  published: ui('已写入正式地址库', 'Published to the address registry'),
  already_verified: ui('正式地址库已有这个入口', 'This entrance is already in the address registry'),
  outside_registry: ui('已保存调查复核，地址在现有业务试点范围外', 'Review saved. The address is outside the pilot area.'),
  unknown_street: ui('已保存调查复核，正式库未登记这个街名', 'Review saved. This street is missing from the registry.'),
  unsupported_number: ui('已保存门牌原文，现有业务库不能解析这号', 'Original number saved. The registry cannot parse this format.'),
  conflict: ui('已保存调查复核，正式库的记录需要另外核对', 'Review saved. The registry record needs a separate check.'),
  registry_unavailable: ui('已保存调查复核，正式地址库暂时不可用', 'Review saved. The address registry is temporarily unavailable.'),
  missing_evidence: ui('缺少原始照片，正式地址未发布', 'An original photo is required to publish the address.'),
};
const DRAW_GUIDE = {
  road: ui('沿本户面前的道路中心线点两次，覆盖整段临街面', 'Mark two points along the road centerline to span the full frontage.'),
  split: ui('在分界线两端各点一次，让线穿过户框', 'Mark both ends of a dividing line that crosses the house outline.'),
  pin: ui('在地图上点选本户的到达点', 'Select this home\'s arrival point on the map.'),
  merge: ui('选择要合入的相邻户框', 'Select the adjacent outline to merge into.'),
};
const START_BLOCKS = {
  authorization_pending: [ui('实时调查开关未开启', 'Live surveys are disabled'), ui('本机后台尚未允许自动取图和留存照片，调查在取景前停止。', 'The local service has not enabled automatic capture and photo storage. The survey stopped before capture.')],
  missing_provider_configuration: [ui('调查服务配置未就绪', 'Survey service configuration incomplete'), ui('后台需要连接 Google 卫星图、Street View 和视觉服务。', 'The service needs access to Google satellite imagery, Street View, and the vision service.')],
  google_paused: [ui('Google 调用已暂停', 'Google requests are paused'), ui('恢复 Google 调用后，可以从这块选区开始调查。', 'Resume Google requests to start a survey in this area.')],
};
const REPLAY_STATES = {
  confirmed: ui('历史记录已确认', 'Confirmed in a previous survey'),
  unassigned: ui('门牌归属待核', 'House number ownership needs review'),
  unreadable: ui('门牌未读清', 'House number unreadable'),
  entrance_unseen: ui('原取景未看清入口', 'Entrance unclear in the original photos'),
  no_record: ui('暂无历史取景', 'No previous photos'),
};
const RECHECK_STATES = {
  matched: ui('AI 复查与线索一致', 'AI check matches the clue'),
  found: ui('AI 复查读到门牌', 'AI check found a house number'),
  different: ui('AI 读数与线索不同', 'AI reading differs from the clue'),
  unreadable: ui('AI 复查未能读清', 'AI could not read the number'),
  wrong_house: ui('AI 无法确认门牌归属', 'AI could not match the number to this home'),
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
    throw new Error(timeout.aborted ? ui('调查服务响应超时，请重试。', 'The survey service timed out. Try again.') : ui('无法连接调查服务。', 'Could not connect to the survey service.'));
  }
  let data;
  try { data = await response.json(); } catch { throw new Error(ui('无法连接调查服务。', 'Could not connect to the survey service.')); }
  if (!response.ok) throw Object.assign(new Error(localizeServiceMessage(data?.error?.message) || ui('调查服务暂时不可用。', 'The survey service is temporarily unavailable.')),
    { code: data?.error?.code, status: response.status });
  return data;
}

function localizePoint(point) {
  return point ? `${point.lat.toFixed(7)}, ${point.lng.toFixed(7)}` : ui('待定位', 'Location pending');
}

function finished(run) {
  return run?.state === 'completed';
}

function PreviewStart({ run, starting, onStart }) {
  return run.previewRequestId && run.houses.length > 0 && <button type="button" className="primary" disabled={starting || GOOGLE_PAUSED}
      onClick={() => onStart({ requestId: run.previewRequestId, selection: run.selection, start: run.start })}>
      {starting ? ui('正在启动…', 'Starting…') : ui('开始逐户查门牌', 'Check house numbers')}</button>;
}

function SavedBoundaryResult({ run, selected, onSelect, onStart, starting }) {
  return <section className="draft-summary" aria-label={ui('已保存的分户结果', 'Saved house outlines')}>
    {!run.roofSummary && <p><strong>{run.houses.length}{ui(' 个户框', ' house outlines')}</strong>{run.gaps.length > 0 && ui(` · ${run.gaps.length} 个区段待核`, ` · ${run.gaps.length} sections to review`)}</p>}
    {selected ? <>
      <h2>{selected.order ? ui(`第 ${selected.order} 户`, `House ${selected.order}`) : ui('待核区段', 'Section to review')}</h2>
      {selected.issue ? <p>{localizeServiceMessage(selected.reason) || ui('影像中未能核实这段分界。', 'The imagery does not establish this boundary.')}</p> : <BoundaryEvidence item={selected} />}
      <button type="button" className="subtle" onClick={() => onSelect(null)}>{ui('返回户框', 'Back to outlines')}</button>
    </> : <p>{ui('点户框查看对应的大门和街景原图。虚线表示影像中看不清的分界。', 'Select an outline to see the gate and original Street View photo. Dashed lines mark unclear boundaries.')}</p>}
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

function surveyLink(path) {
  const url = new URL(path, window.location.href);
  url.searchParams.set('lang', getLanguage());
  return url.href;
}

const VERIFICATION_REASONS = {
  no_verified_plate: ui('现有画面未读清本户的固定门牌。', 'The available photos do not show a legible number fixed to this home.'),
  independent_view_unavailable: ui('旧记录仅一个机位读清，可用已保存的原图和特写核实归属。', 'Only one previous viewpoint showed the number clearly. Check the original photo and close-up to verify the home.'),
  conflicting_reads: ui('不同照片读出了不同号码。', 'The photos show different numbers.'),
  duplicate_number: ui('这个读数也出现在其他户位，归属待核。', 'This number also appears at another home. Check which home it belongs to.'),
};

function plateBoxStyle([left, top, right, bottom]) {
  return { left: `${left / 10}%`, top: `${top / 10}%`, width: `${(right - left) / 10}%`, height: `${(bottom - top) / 10}%` };
}

function HouseVerification({ item, labels }) {
  const check = item.predictionVerification;
  const reason = VERIFICATION_REASONS[check.reason] || labels[check.reason];
  const proofs = predictionEvidence(item);
  const explanation = check.observation && check.reason === 'unreadable' && reason
    ? reason + ui('。', ' ') + check.observation : check.observation || reason;
  return <section className="verification-house" aria-label={ui('本户推测核实结果', 'House number verification')}>
    <h4>{predictionCheckText(check)}</h4>
    {explanation && !['matched', 'corrected'].includes(check.status) && <p>{explanation}</p>}
    {proofs.map(({ attempt, original, crop, literal, box }, index) =>
      <div key={`${attempt}-${index}`} className="verification-proof">
        <a href={original} target="_blank" rel="noreferrer"><span className="shot-frame"><img src={original} loading="lazy" alt={ui(`核实依据，第 ${attempt} 张原图`, `Verification evidence, original photo ${attempt}`)} />
          {box && <span className="plate-mark" aria-label={ui('门牌位置', 'House number location')} style={plateBoxStyle(box)} />}</span>
          {attempt === check.bestAttempt && !crop ? ui('现场原图', 'Field photo') : ui('原图', 'Original photo')}{ui(` · 第 ${attempt} 张 ↗`, ` · Photo ${attempt} ↗`)}</a>
        {crop && <a href={crop} target="_blank" rel="noreferrer"><img src={crop} loading="lazy" alt={ui('核实用门牌特写', 'House number close-up used for verification')} />
          {ui('门牌特写', 'House number close-up')}{literal && ` · ${literal}`} ↗</a>}
      </div>)}
    {check.status === 'unverified' && !proofs.length && <p>{ui('没有可供核对的现场原图。', 'No original field photo is available to check.')}</p>}
  </section>;
}

function CameraReflection({ item }) {
  const reflection = item.cameraReflection;
  if (!reflection?.technique) return null;
  const success = item.shots.find(shot => shot.attempt === reflection.evidenceAttempt && shot.sha256 === reflection.evidenceDigest);
  if (!success?.photoUrl) return null;
  const earlier = item.shots.find(shot => shot.attempt === reflection.contrastAttempt && shot.sha256 === reflection.contrastDigest);
  return <details className="camera-reflection">
    <summary>{ui('这户的取景经验', 'Capture notes for this home')}</summary>
    <p>{reflection.cue}</p><p>{reflection.technique}</p>
    {reflection.obstruction && <p>{reflection.obstruction}</p>}
    <a href={success.reading?.zoom?.detailUrl || success.photoUrl} target="_blank" rel="noreferrer">{ui('读清门牌的原图 ↗', 'Original photo showing the house number ↗')}</a>
    {earlier?.photoUrl && <a href={earlier.photoUrl} target="_blank" rel="noreferrer">{ui(`对照第 ${earlier.attempt} 张原图 ↗`, `Compare photo ${earlier.attempt} ↗`)}</a>}
  </details>;
}

function AppliedCameraLessons({ item }) {
  const uses = (item.cameraLessonUses || []).filter(use => use.active && use.technique &&
    (!use.batchId || use.batchId === item.predictionVerification?.batchId));
  if (!uses.length) return null;
  const sources = new Map(uses.map(use => [use.id, use]));
  return <details className="camera-reflection">
    <summary>{ui('这户取景时参考的经验', 'Capture notes used for this home')}</summary>
    {[...sources.values()].map(use => <p key={use.id}>
      {use.technique}{' '}
      <a href={surveyLink(`/survey-evidence/${encodeURIComponent(use.sourceRun)}/houses/${encodeURIComponent(use.sourceHouse)}.html`)}
        target="_blank" rel="noreferrer">{ui(`来源调查第 ${use.sourceOrder} 户 · 第 ${use.evidenceAttempt} 张 ↗`, `Source survey, house ${use.sourceOrder} · photo ${use.evidenceAttempt} ↗`)}</a>
    </p>)}
  </details>;
}

function KeyForm({ onSave }) {
  const [value, setValue] = useState('');
  return <form className="map-key-form" onSubmit={event => { event.preventDefault(); if (value.trim()) onSave(value.trim()); }}>
    <h2>{ui('连接 Google Maps', 'Connect Google Maps')}</h2>
    <label htmlFor="maps-key">{ui('Maps JavaScript API 浏览器密钥', 'Maps JavaScript API browser key')}</label>
    <div className="inline">
      <input id="maps-key" type="password" autoComplete="off" value={value} onChange={e => setValue(e.target.value)} />
      <button className="primary" disabled={!value.trim()}>{ui('连接', 'Connect')}</button>
    </div>
    <a href={googleLink('Taman Desa Temiang, Seremban, Malaysia')} target="_blank" rel="noreferrer">{ui('在 Google Maps 打开 ↗', 'Open in Google Maps ↗')}</a>
  </form>;
}

function Photo({ shot, label, reason, trigger, zoomReason, onOpen, onZoom, zooming, busy, gate, gateProof, checkWholeFrame }) {
  const zoom = shot.reading?.zoom;
  const verifiedGate = gateProof && shot.attempt === gateProof.attempt;
  const neighborPhoto = gateProof && !verifiedGate && shot.reading?.reason === 'wrong_house' && zoom?.reason !== 'confirmed';
  const marks = neighborPhoto ? [] : [[ui('屋门', 'Front door'), shot.openings?.door], ['Gate', verifiedGate ? gate.gateBox : shot.openings?.gate], [ui('门牌', 'House number'), shot.reading?.box]];
  const heading = verifiedGate ? ui('已核对的本户 gate', 'Verified gate for this home') : neighborPhoto ? (shot.attempt === 1 ? ui('首拍对准邻户', 'First photo shows the neighboring home') : ui('取景疑似邻户', 'Photo may show a neighboring home')) : label;
  const checkLabel = checkWholeFrame ? ui('AI 整图复查', 'AI full-frame check') : ui('AI 复查', 'AI recheck');
  return <article className="survey-shot" data-gate-proof={Boolean(verifiedGate)}>
    <h4>{gateProof && ui(`第 ${shot.attempt} 张 · `, `Photo ${shot.attempt} · `)}{heading}</h4>
    {verifiedGate && <p className="gate-cue">{gate.cue}</p>}
    {shot.search?.captureSource === 'native' && <small>{ui('Google 原生街景', 'Google Street View')}</small>}
    {shot.photoUrl && <SurveyPhotoPreview src={shot.photoUrl} label={ui(`放大第 ${shot.attempt} 张`, `Enlarge photo ${shot.attempt}`)} onOpen={onOpen} square>
      {marks.filter(([, box]) => box).map(([name, box]) => <span key={name} className={'plate-mark' + (name === ui('门牌', 'House number') ? '' : ' opening')}
        title={name} style={plateBoxStyle(box)} />)}
    </SurveyPhotoPreview>}
    {zoom?.reason !== 'confirmed' && (neighborPhoto
      ? <p>{ui(`本户 gate 见第 ${gateProof.attempt} 张。`, `This home's gate is in photo ${gateProof.attempt}.`)}</p>
      : <p>{gateProof && shot.reading && ui('当时的门牌识读 · ', 'Original number reading · ')}{reason}{shot.reading?.literal ? ` · ${shot.reading.literal}` : ''}</p>)}
    {shot.attempt > 1 && trigger && zoom?.reason !== 'confirmed' && <small>{ui('上一次取景 · ', 'Previous capture · ')}{trigger}</small>}
    {zoom && <div className="shot-zoom">
      {zoom.photoUrl && <SurveyPhotoPreview src={zoom.photoUrl} label={ui(`放大第 ${shot.attempt} 张门牌特写`, `Enlarge house number close-up from photo ${shot.attempt}`)} onOpen={onOpen} />}
      {zoom.detailUrl && <a href={zoom.detailUrl} target="_blank" rel="noreferrer">
        {zoom.detail?.purpose === 'obstruction_check' ? ui('换角度原图 ↗', 'Original photo from another angle ↗') : ui('街景特写原图 ↗', 'Original Street View close-up ↗')}</a>}
      <p role="status">{zoom.reason === 'confirmed' ? <><strong>{ui('已复读门牌 ', 'Confirmed on rereading ')}{zoom.literal}</strong>
        {zoom.streetMarking && <> · {zoom.streetMarking}</>}</> : <>
        {zoom.visiblePrefix && <><strong>{ui('读清 ', 'Clear prefix ')}{zoom.visiblePrefix}…</strong> · </>}
        {zoom.candidate && <><strong>{ui('读到 ', 'Read ')}{zoom.candidate}</strong> · </>}{zoomReason}
      </>}</p>
    </div>}
    {onZoom && zoom?.reason !== 'confirmed' && <button type="button" className="shot-zoom-button"
      aria-label={ui(`${checkLabel}第 ${shot.attempt} 张`, `${checkLabel} on photo ${shot.attempt}`)} disabled={busy || zooming}
      onClick={onZoom}>{zooming ? ui('正在复查…', 'Checking…') : checkLabel}</button>}
  </article>;
}

function readReplayPhoto(file) {
  if (!['image/jpeg', 'image/png', 'image/webp'].includes(file.type) || file.size > 2 * 1024 * 1024) {
    throw new Error(ui('请选择 2 MB 以内的 JPG、PNG 或 WebP 照片。', 'Choose a JPG, PNG or WebP photo up to 2 MB.'));
  }
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(new Error(ui('无法读取这张照片。', 'Could not read this photo.')));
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
  const submitLabel = rechecking ? ui('验证并保存', 'Verify and save') : ui('保存复核', 'Save review');
  const busyLabel = rechecking ? ui('AI 正在复查', 'AI is checking…') : ui('正在保存', 'Saving…');
  return <form className="review-form" aria-label={ui(`第 ${house.order} 户${rechecking ? 'AI 复查' : issue ? '问题记录' : '门牌确认'}`, `House ${house.order} · ${rechecking ? 'AI recheck' : issue ? 'Issue report' : 'House number confirmation'}`)} onSubmit={async event => {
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
    <label>{issue || rechecking ? ui('你看到的门牌（可选）', 'House number you saw (optional)') : ui('核对后的门牌（可选）', 'Verified house number (optional)')}
      <input name="literal" value={literal} onChange={event => setLiteral(event.target.value)} maxLength={35} disabled={saving} />
    </label>
    <label>{rechecking ? ui('位置线索（可选）', 'Location clue (optional)') : issue ? ui('问题说明', 'Describe the issue') : ui('备注（可选）', 'Notes (optional)')}
      <textarea name="note" rows={2} required={issue} maxLength={500} disabled={saving}
        value={note} onChange={event => setNote(event.target.value)} />
    </label>
    {rechecking && <label>{ui('自摄或有权处理的门牌照片', 'House number photo you took or have permission to use')}{canRecheckStreet && ui('（可选）', ' (optional)')}
      <input type="file" name="photo" accept="image/jpeg,image/png,image/webp" required={!canRecheckStreet} disabled={saving} />
      <small>{canRecheckStreet ? ui('未上传时，AI 会检查已存街景机位。', 'Without an upload, AI checks the saved Street View viewpoints.') : ui('现有 Google 街景供人工查看。AI 复查需要上传照片。', 'Saved Google Street View imagery is available for manual review. Upload a photo for an AI check.')}</small>
    </label>}
    {error && <p className="service-message error" role="alert">{error}</p>}
    <div className="inline wrap">
      <button className="primary" disabled={saving}>{saving ? busyLabel : submitLabel}</button>
      {issue && <button type="button" disabled={saving} onClick={() => { setError(''); onRecheck(); }}>{ui('用这些线索重新检查', 'Recheck using these clues')}</button>}
      <button type="button" className="subtle" disabled={saving} onClick={onCancel}>{ui('取消', 'Cancel')}</button>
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
      <h2><button type="button" aria-pressed={selected} onClick={() => onSelect(house.id)}>{ui(`第 ${house.order} 户`, `House ${house.order}`)}</button></h2>
      <span className="muted">{captureReview ? (captureReview.literal ? ui('大门门柱已读号', 'Number read from the gatepost') : ui('新取景仍待核对', 'New photos need review'))
        : <>{confirmedPlate && review ? ui('旧记录 · ', 'Previous record · ') : ''}{REPLAY_STATES[house.state]}</>}</span>
    </div>
    {confirmedPlate && <div className="replay-confirmed-plate" role="status">
      <span>{review ? ui('人工已确认门牌', 'Manually confirmed house number') : ui('旧记录已确认门牌', 'Previously confirmed house number')}</span><strong>{confirmedPlate}</strong>
    </div>}
    {house.literal && house.literal !== confirmedPlate && <p className="replay-literal">{house.state === 'confirmed' ? ui('旧记录门牌', 'Previously recorded number') : ui('旧记录候选', 'Previous candidate')} <strong>{house.literal}</strong></p>}
    {house.additionalCandidate && house.additionalCandidate.literal !== confirmedPlate && <p className="replay-literal">
      {ui('旧街景候选 ', 'Candidate from earlier Street View ')}<strong>{house.additionalCandidate.literal}</strong>{!review && ui(' · 待核对', ' · Needs review')}
    </p>}
    {captureReview?.literal && captureReview.literal !== confirmedPlate && <p className="replay-literal">
      {ui('大门门柱读到 ', 'Gatepost reading ')}<strong>{captureReview.literal}</strong>
    </p>}
    {house.note && <p className="replay-note">{house.note}</p>}
    {captureReview && <details className="replay-disclosure">
      <summary>{ui(`重新取景（${captureReview.views.length}）`, `Follow-up photos (${captureReview.views.length})`)}</summary>
      <p className="replay-note">{captureReview.note}</p>
      <ul className="replay-views">
        {captureReview.views.map(view => <li key={view.url}>
          <a href={view.url} target="_blank" rel="noreferrer">{view.label} ↗</a>
          <small>{view.date}</small>
        </li>)}
      </ul>
    </details>}
    {house.views.length > 0 && <details className="replay-disclosure">
      <summary>{captureReview ? ui('旧街景机位', 'Previous Street View viewpoints') : ui('街景机位', 'Street View viewpoints')}{ui(`（${house.views.length}）`, ` (${house.views.length})`)}</summary>
      <ul className="replay-views">
        {house.views.map(view => <li key={view.url}>
          <a href={view.url} target="_blank" rel="noreferrer">{view.label}{ui(' · 打开街景 ↗', ' · Open Street View ↗')}</a>
          {view.date && <small>{view.date}</small>}
        </li>)}
      </ul>
    </details>}
    {review && (!confirmedPlate || review.note) && <div className="replay-review-result" data-issue={review.status === 'issue'} role="status">
      {!confirmedPlate && <p><strong>{review.status === 'confirmed' ? ui('人工已确认', 'Manually confirmed') : ui('已记录问题', 'Issue recorded')}</strong>
        {review.literal && ui(` · 看到的门牌 ${review.literal}`, ` · Observed number ${review.literal}`)}</p>}
      {review.note && <p className="replay-note">{review.note}</p>}
    </div>}
    {recheck && <div className="replay-recheck-result" role="status">
      <p><strong>{RECHECK_STATES[recheck.state]}</strong>{recheck.literal && <> · <b>{recheck.literal}</b></>}</p>
      <p className="muted">{recheck.source === 'streetview' ? ui('已存街景机位', 'Saved Street View viewpoint') : ui('上传照片', 'Uploaded photo')}{recheck.hint && ui(` · 人工线索 ${recheck.hint}`, ` · User clue ${recheck.hint}`)}</p>
      {recheck.hintNote && <p className="replay-note">{ui('位置线索 · ', 'Location clue · ')}{recheck.hintNote}</p>}
      {recheck.evidence && <p className="replay-note">{recheck.evidence}</p>}
    </div>}
    {house.reviewable && (editing
      ? <ReplayReviewForm house={house} status={editing} canRecheckStreet={canRecheckStreet && house.views.length > 0 && !captureReview}
        onSave={onSave} onRecheck={() => setEditing('recheck')} onCancel={() => setEditing('')} />
      : <div className="inline wrap replay-actions">
        <button type="button" onClick={() => setEditing('confirmed')}>{ui('确认无误', 'Confirm')}</button>
        <button type="button" onClick={() => setEditing('issue')}>{ui('记录问题', 'Report an issue')}</button>
        <button type="button" onClick={() => setEditing('recheck')}>{ui('重新检查', 'Recheck')}</button>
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
  return <section className="street-replay" aria-label={ui('街景和门牌回看', 'Street View and house number history')}>
    <div className="inspection-title">
      <p className="muted">{houses.length}{ui(' 户 · ', ' homes · ')}{withViews}{ui(' 户有街景 · ', ' with Street View · ')}{reviewed}{ui(' 户已复核', ' reviewed')}</p>
      <button type="button" className="subtle" onClick={onClose}>{ui('返回户框', 'Back to outlines')}</button>
    </div>
    {surveyAction}
    {houses.length > 0 ? <ol className="replay-houses" aria-label={ui('全部回看户位', 'All homes in the review')}>
      {houses.map(house => <ReplayHouse key={house.id} house={house} selected={house.id === selected}
        selectedRow={selectedRow} canRecheckStreet={canRecheckStreet} onSelect={onSelect} onSave={onSave} />)}
    </ol> : <p>{ui('这个选区暂无历史街景和门牌记录。', 'No previous Street View or house number records in this area.')}</p>}
  </section>;
}

const cameraFeedback = {
  outside_frame: ui('目标超出画面', 'Target is outside the frame'),
  outside_house: ui('区域未能对准本户', 'The view misses this home'),
  missing_region: ui('缺少要拍的位置', 'No target area specified'),
  same_view: ui('已有同样的照片', 'An identical photo already exists'),
  visited_station: ui('这个机位已查看', 'Viewpoint already checked'),
  unknown_station: ui('当前机位不可用', 'Viewpoint unavailable'),
  unknown_action: ui('相机无法执行这个动作', 'The camera cannot perform this action'),
  no_image: ui('Google 没返回照片', 'Google returned no photo'),
  reframe_limit: ui('同一机位已多次调整', 'This viewpoint has already been adjusted several times'),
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
    <summary>{ui('AI 取景过程', 'AI photo capture log')}</summary>
    <ol aria-label={ui('AI 取景步骤', 'AI capture steps')}>
      {first && <li><b>{ui('整户首拍', 'Initial exterior photo')}</b><button type="button" className="subtle" onClick={() => openPhoto(first.photoUrl)}>{ui('查看第 1 张', 'View photo 1')}</button></li>}
      {steps.map(step => {
        const result = step.result;
        const photo = result.photo;
        const requested = cameraActionNames[step.requested.kind] || ui('请求取景', 'Request a photo');
        const angle = Number.isFinite(step.requested.fov) ? ' · ' + step.requested.fov + '°' : '';
        let feedback = cameraFeedback[result.reason];
        if (result.minimumFov != null) feedback += ui('，同一机位可调至 ', '. This viewpoint supports a field of view of ') + result.minimumFov + '°';
        if (result.status === 'ready') {
          feedback = photo?.state === 'no_image' ? cameraFeedback.no_image : photo?.url
            ? (photo.source === 'static_fallback' ? ui('改用 Google 静态街景', 'Switched to Google static Street View') : ui('已取景', 'Photo captured')) + ' · ' + photo.fov + '°'
            : ui('等待取景', 'Awaiting capture');
        }
        return <li key={step.id}>
          <div><b>{step.repair ? ui('调整后 · ', 'After adjustment · ') : ''}{requested}{angle}</b>{feedback && <small>{feedback}</small>}</div>
          {photo?.url && <button type="button" className="subtle" onClick={() => openPhoto(photo.url)}>
            {result.status === 'reused' ? ui('复用', 'Reuse') : ui('查看', 'View')}{ui(`第 ${photo.attempt} 张`, ` photo ${photo.attempt}`)}
          </button>}
        </li>;
      })}
      {confirmed && <li>
        <div><b>{ui('门牌 ', 'House number ')}{item.result.plate}</b><small>{ui('原图与特写读数一致，牌面属于本户。', 'The original and close-up readings match, and the number belongs to this home.')}</small></div>
        {proof?.reading?.zoom?.photoUrl && <button type="button" className="subtle"
          onClick={() => openPhoto(proof.reading.zoom.photoUrl)}>{ui('看特写', 'View close-up')}</button>}
      </li>}
    </ol>
    {events.length > 0 && <details className="sdk-events"><summary>{ui('模型工具记录 · ', 'Model tool log · ')}{events.length}{ui(' 条', ' entries')}</summary>
      <ol>{events.map(event => <li key={event.id}><div><b>{cameraEventText(event)}</b>
        <small>{event.model} · {event.kind === 'tool_called' ? ui('调用', 'Call') : ui('返回', 'Result')} · {event.tool}</small></div></li>)}</ol>
    </details>}
    {totals && <small className="camera-step-usage">{totals.requests}{ui(' 次模型请求 · ', ' model requests · ')}{(totals.inputTokens + totals.outputTokens).toLocaleString(getLanguage())} tokens</small>}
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
    <div className="inspection-title"><h2 tabIndex={-1} ref={heading}>{labels[item.issue]}</h2><button type="button" onClick={onClear} className="subtle">{ui('返回户列表', 'Back to house list')}</button></div>
    <p className="muted">{localizeServiceMessage(item.reason) || (item.issue === 'satellite_gap' ? ui('Google 卫星图未覆盖这个范围。', 'Google satellite imagery does not cover this area.') : ui('画出分界或重画户框后，系统会按新边界调查。', 'Draw a dividing line or redraw the outline to survey the new boundaries.'))}</p>
    {!item.road && item.issue !== 'satellite_gap' && <button type="button" disabled={!editable} onClick={() => onTool('road')}>
      {road ? ui('重新标临街道路', 'Redraw the frontage road') : ui('标出临街道路', 'Mark the frontage road')}</button>}
    {(item.road || road) && <div className="inline wrap">
      <button type="button" disabled={!editable} onClick={() => onTool('split')}>{ui('画分界线', 'Draw a dividing line')}</button>
      <button type="button" disabled={!editable} onClick={() => onTool('merge')}>{ui('合并', 'Merge')}</button>
      <button type="button" disabled={!editable} onClick={() => onTool('replace')}>{ui('重画户框', 'Redraw outline')}</button>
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
    title: ui(`第 ${item.order} 户 · 第 ${shot.attempt} 张`, `House ${item.order} · photo ${shot.attempt}`),
  }));
  const pair = evidencePair(item.savedConfirmation ? { ...item, savedConfirmation: null } : item);
  for (const { src, title: name, original } of savedHousePhotos(item.savedConfirmation ? { ...item, savedConfirmation: null } : item)) {
    if (src && !gallery.some(photo => photo.src === src || photo.crop === src)) {
      gallery.push({ src, original, title: ui(`第 ${item.order} 户 · ${name}`, `House ${item.order} · ${name}`) });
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

  return <section className="inspection house-investigation" aria-label={ui('第 ', 'House ') + item.order + ui(' 户调查详情', ' survey details')}>
    <HouseholdTimeline house={item} run={run} labels={labels} disconnected={disconnected} mapReady={mapReady} mapPeek={mapPeek}
      onMap={onMap} onSelect={onSelect} onClear={onClear} onReturnToStory={onReturnToStory} onPhoto={openPhoto} pair={pair} heading={heading} />
    <div className="story-footer">
    <details className="story-records"><summary>{ui('原图与详细记录', 'Original photos and detailed records')}</summary>
    {item.previousOrders?.length > 1 && <p className="muted">{ui(`原第 ${item.previousOrders.join('、')} 户共用一个大门。`, `Former house entries ${item.previousOrders.join(', ')} shared a gate.`)}</p>}
    {plate && plate === item.result?.plate && item.result.streetMarking && <p className="muted">{ui('街道标记 ', 'Street marking ')}{item.result.streetMarking}</p>}
    <details className="house-source-details"><summary>{ui('户框与读号依据', 'Outline and house number evidence')}</summary>
    <BoundaryEvidence item={item} />
    {item.predictionVerification && <HouseVerification item={item} labels={labels} />}
    {gate?.status === 'distinct' && <p className="muted">{ui(`已从街景区分第 ${gate.pairOrders.join('、')} 户的两个 gate。`, `Street View distinguishes the gates for houses ${gate.pairOrders.join(', ')}. `)}
      {gateProof?.photoUrl && <a href={gateProof.photoUrl} target="_blank" rel="noreferrer">{ui('查看原图 ↗', 'View original ↗')}</a>}</p>}
    {item.result?.sharedGateWith && gate?.status !== 'distinct' && <p className="muted">{ui(`首拍和第 ${item.result.sharedGateWith} 户取到了同一个 gate，户框归属待核。`, `The first photo shows the same gate as house ${item.result.sharedGateWith}. Check which outline it belongs to.`)}</p>}
    {hint && <p className="muted">{hint.status === 'matched' ? ui(`独立复读与线索 ${hint.expected} 一致`, `An independent reading matches the clue ${hint.expected}.`) :
      hint.status === 'different' ? ui(`独立读到 ${hint.observed}，与你看到的 ${hint.expected} 不同`, `An independent reading found ${hint.observed}. The reported number was ${hint.expected}.`) :
        ui(`复查后仍无法核实门牌 ${hint.expected}`, `The recheck could not verify house number ${hint.expected}.`)}</p>}
    <details className="entrance-record"><summary>{ui('入口位置与取景记录', 'Entrance locations and capture history')}</summary>
    <dl className="entrance-points">
      <div><dt>{ui('临街院门', 'Street-facing gate')}</dt><dd>{localizePoint(item.effective?.surface === 'gate' ? primary : item.entrance?.gate)}</dd></div>
      <div><dt>{ui('入户门', 'Front door')}</dt><dd>{localizePoint(item.effective?.surface === 'door' ? primary : item.entrance?.door)}</dd></div>
      <div><dt>{ui('到达点', 'Arrival point')}</dt><dd>{item.effective?.entranceStatus === 'verified' ? ui('已核实', 'Verified') : primary ? ui('估算', 'Estimated') : ui('待定位', 'Location pending')}</dd></div>
    </dl>
    <CameraReflection item={item} />
    <AppliedCameraLessons item={item} />
    </details>
    </details>
    {evidenceShots.length > 0 && <details className="shot-archive"><summary>{ui('全部取景 ', 'All photos ')}<span>{photos.length}{ui(' 张原图', ' original photos')}</span></summary>
    <div className="shot-list">{evidenceShots.map(shot => {
      const hasRegion = shot.reading?.box &&
        (shot.reading.belongs || shot.reading.reason === 'wrong_house' || shot.reading.gatepostCheck);
      const checkWholeFrame = !hasRegion && gateProof?.pose?.pano && shot.pose?.pano === gateProof.pose.pano;
      const canCheck = finished(run) && config.google === 'ready' && shot.photoUrl && (hasRegion || checkWholeFrame);
      return <Photo key={shot.attempt} shot={shot} gate={gate} gateProof={gateProof} checkWholeFrame={checkWholeFrame}
        onOpen={openPhoto}
        label={shot.role === 'exterior' && shot.attempt > 1 ? ui('补拍 · 整户外观', 'Follow-up · full exterior') : config.roles[shot.role]}
        trigger={labels[shot.trigger]} reason={labels[shot.reading?.reason] || labels[shot.state] || (shot.photoUrl ? ui('照片已保存', 'Photo saved') : ui('等待拍摄', 'Awaiting capture'))}
        zoomReason={labels[shot.reading?.zoom?.reason]} busy={busy} zooming={zooming === shot.attempt}
        onZoom={canCheck ? async () => {
          setZooming(shot.attempt);
          try { await onZoom(shot.attempt); } finally { setZooming(null); }
        } : undefined} />;
    })}</div></details>}
    <CameraSteps item={item} openPhoto={openPhoto} />
    {item.evidenceUrl && <a className="evidence-text" href={surveyLink(item.evidenceUrl)} target="_blank" rel="noreferrer">{ui('这户的证据页 ↗', 'View this home\'s evidence ↗')}</a>}
    </details>
    {(editable || action) && <details className="story-manage"><summary>{canReview || action ? ui('复核与修正', 'Review and correct') : ui('调整户框', 'Edit house outline')}</summary>
    {editable && <section className="story-outline-tools"><h3>{ui('户框', 'House outline')}</h3><div className="inline wrap outline-edits">
      <button type="button" disabled={!editable} onClick={() => onTool('split')}>{ui('拆分', 'Split')}</button>
      <button type="button" disabled={!editable} onClick={() => onTool('merge')}>{ui('合并', 'Merge')}</button>
      <button type="button" disabled={!editable} onClick={() => onTool('replace')}>{ui('重画户框', 'Redraw outline')}</button>
    </div></section>}
    {(canReview || action) && <section className="story-tools"><h3>{ui('门牌复核', 'House number review')}</h3>
    {!action && <div className="review-actions inline wrap" aria-label={ui('人工复核', 'Manual review')}>
      {!item.result?.plate && config.google === 'ready' && <button type="button" onClick={() => {
        setLiteral(item.result?.hintCheck?.expected || ''); setAction('recheck');
      }}>{ui('让 AI 复查', 'Request AI recheck')}</button>}
      {plate && <button type="button" onClick={() => begin('correct')}>{ui('确认当前号码', 'Confirm current number')}</button>}
      {photos.length > 0 && <button type="button" onClick={() => begin('corrected')}>{item.result?.plate ? ui('读错', 'Correct the reading') : ui('人工读号', 'Enter a manual reading')}</button>}
      {photos.length > 0 && <button type="button" onClick={() => begin('located')}>{ui('校正入口', 'Correct entrance')}</button>}
      <button type="button" onClick={() => begin('unreadable')}>{ui('无法确认号码', 'Cannot confirm number')}</button>
      <button type="button" onClick={() => begin('rejected')}>{ui('错户', 'Wrong house')}</button>
    </div>}
    {action === 'recheck' && <form className="review-form" onSubmit={async event => {
      event.preventDefault();
      if (await onRecheck(literal)) setAction('');
    }}>
      <label>{ui('你看到的门牌（可选）', 'House number you saw (optional)')}<input maxLength="35" value={literal} onChange={e => setLiteral(e.target.value)} /></label>
      <div className="inline"><button disabled={busy} className="primary">{ui('开始复查', 'Start recheck')}</button>
        <button type="button" className="subtle" disabled={busy} onClick={() => setAction('')}>{ui('取消', 'Cancel')}</button></div>
    </form>}
    {action && action !== 'recheck' && <form className="review-form" onSubmit={async event => {
      event.preventDefault();
      const ok = await onReview({ action, literal, attempt: Number(attempt), note, point: action === 'rejected' ? null : pin,
        surface, street, postcode, gateFreeConfirmed: gateFree, reason: negativeReason, reviewId: review?.id ?? null });
      if (ok) setAction('');
    }}>
      {action === 'unreadable' && <label>{ui('原因', 'Reason')}<select aria-label={ui('原因', 'Reason')} value={negativeReason} onChange={e => setNegativeReason(e.target.value)}>
        {unreadableReviewReasons.filter(key => labels[key]).map(key =>
          <option key={key} value={key}>{labels[key]}</option>)}
      </select></label>}
      {(action === 'corrected' || action === 'located') && <div className="inline wrap">
        {action === 'corrected' && <label>{ui('门牌原文', 'Number as shown')}<input required maxLength="35" value={literal} onChange={e => setLiteral(e.target.value)} /></label>}
        <label>{ui('对应照片', 'Evidence photo')}<select required value={attempt} onChange={e => setAttempt(e.target.value)}>
          {photos.map(shot => <option key={shot.attempt} value={shot.attempt}>{ui(`第 ${shot.attempt} 张`, `Photo ${shot.attempt}`)}</option>)}
        </select></label>
      </div>}
      {['correct', 'corrected', 'located'].includes(action) && <>
        <div className="inline wrap">
          <button type="button" disabled={busy} aria-pressed={editing === 'pin'} onClick={() => onTool('pin')}>{ui('在地图标注到达点', 'Mark arrival point on map')}</button>
          <label className="sr-only" htmlFor="arrival-kind">{ui('入口类型', 'Entrance type')}</label>
          <select id="arrival-kind" value={surface} onChange={e => setSurface(e.target.value)}>
            <option value="gate">{ui('临街 gate', 'Street-facing gate')}</option><option value="door">{ui('无院门的入户门', 'Front door without a gate')}</option>
          </select>
        </div>
        {pin && <p className="muted">{localizePoint(pin)}</p>}
        {pin && surface === 'door' && <label><input type="checkbox" checked={gateFree} onChange={e => setGateFree(e.target.checked)} />{ui('已确认本户没有临街 gate', 'I confirmed this home has no street-facing gate')}</label>}
        {pin && run.source === 'google' && <div className="inline wrap">
          <label>{ui('街名', 'Street name')}<input value={street} maxLength="120" onChange={e => setStreet(e.target.value)} /></label>
          <label>{ui('邮编', 'Postcode')}<input value={postcode} inputMode="numeric" maxLength="5" onChange={e => setPostcode(e.target.value)} /></label>
        </div>}
      </>}
      <label>{ui('备注', 'Notes')}<textarea value={note} maxLength="1000" onChange={e => setNote(e.target.value)} rows="2" /></label>
      <div className="inline"><button disabled={busy || (action === 'located' && !pin) || (pin && surface === 'door' && !gateFree)} className="primary">{ui('保存复核', 'Save review')}</button>
        <button type="button" disabled={busy} className="subtle" onClick={() => { setAction(''); onTool(null); }}>{ui('取消', 'Cancel')}</button></div>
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
  const previewIssue = localizeServiceMessage(analysis?.problem?.message ?? preview?.error);
  const boundaryControl = previewCancelled ? null : outlinePending ? 'pause' : analysis?.state === 'paused' ? 'resume' : null;
  const closedDraft = draft && !runId && !drawingRange && !editingDividers;
  const canReplay = demoMode && !analysis && outlines?.houses.length > 0;
  const hasOldOutlines = preview?.saved?.houses.length > 0 || preview?.saved?.gaps.length > 0;
  const draftSurveyAction = closedDraft && !previewCancelled && <button type="button" className={boundaryControl ? undefined : 'primary'} disabled={busy || GOOGLE_PAUSED}
    onClick={() => startSurvey(draft)}>{starting ? ui('正在启动…', 'Starting…') : hasOldOutlines || canReplay ? ui('重新调查', 'Run survey again') : ui('开始调查', 'Start survey')}</button>;

  function historyRefresh(signal) {
    request('', undefined, signal).then(data => setHistory(data.surveys)).catch(() => {});
  }

  useEffect(() => {
    let interrupted = false;
    return watchSurveyRead(async signal => {
      const [settings, catalog] = await Promise.all([request('/config?lang=' + getLanguage(), undefined, signal), request('', undefined, signal)]);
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
    }, err => setLoadError(err.status >= 400 && err.status < 500 ? err.message : ui('暂时无法获取调查进度，正在重连。', 'Survey progress is unavailable. Reconnecting…')));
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
      const settings = await request('/config?lang=' + getLanguage());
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
      setInfo(CHECK_STATES[change.registry?.status] || ui('复核已保存。', 'Review saved.'));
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
        setDrawError(ui(`已达到 ${MAX_POLYGON_POINTS} 个角。请点起点闭合，或撤销末点。`, `You've reached ${MAX_POLYGON_POINTS} corners. Select the starting point to close the outline, or undo the last point.`));
        return;
      }
      const corner = points.at(-1);
      if (corner && points.slice(0, -1).some(point => point.lng === corner.lng && point.lat === corner.lat)) {
        setDrawError(ui('这个角已经点过了。请点下一个角。', 'This point is already on the outline. Select the next corner.'));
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
        setInfo(match.status === 'resolved' ? ui('已找到正式地址库中的核实入口。', 'Found a verified entrance in the address registry.') : ui('本地地址库未找到已核实入口。', 'The local registry has no verified entrance for this address.'));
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
      setError(err.message || ui('暂时无法在地图定位，请用 Google Maps 打开该地址。', 'Could not locate the address. Open it in Google Maps.'));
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
  let status = ui('选择范围', 'Select an area');
  if (run) status = verifying ? ui('核实推测门牌', 'Verify estimated house numbers') : { outlined: ui('分户完成', 'Outlines ready'), paused: ui('已暂停', 'Paused'), queued: ui('调查已排队', 'Survey queued'), failed: ui('调查失败', 'Survey failed'), cancelled: ui('分户已取消', 'Outlining canceled') }[run.state] ||
    ((run.phase === 'read' || run.phase === 'report') && ROUND_TITLES[run.readRound]) || PHASES[run.phase];
  else if (runId) status = ui('读取调查', 'Loading survey');
  else if (starting) status = ui('正在启动调查', 'Starting survey');
  else if (drawingRange) status = ui('正在画范围', 'Drawing area');
  else if (draftReplay?.data && !editingDividers) status = ui('街景和门牌回看', 'Street View and house number history');
  else if (previewCancelled) status = ui('分户已取消', 'Outlining canceled');
  else if (outlineReady) status = ui('分户完成', 'Outlines ready');
  else if (analysis?.state === 'paused') status = ui('分户已暂停', 'Outlining paused');
  else if (outlinePending) status = ui('自动分户', 'Automatic house outlines');
  else if (draft) status = ui('范围已选定', 'Area selected');

  const draftTimeline = !run && !runId && !draftReplay?.data && !drawingRange && !editingDividers && (scanning || (outlineReady && analysis));
  const showTimeline = Boolean(draftTimeline || (run && (run.state !== 'completed' || verifying)));
  const timelineDisconnected = Boolean(run ? loadError : preview?.disconnected);
  const cancelLabel = tool ? ui('取消绘制', 'Cancel drawing') : runId ? ui('关闭当前调查', 'Close current survey') : outlineReady ? ui('关闭分户结果', 'Close outlines') : ui('取消选区', 'Cancel selection');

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
  function markReviewEdit(event) {
    const form = event.target.closest('.review-form, .map-key-form');
    if (form) form.dataset.unsaved = 'true';
  }
  function hasPendingEdits() {
    return Boolean(vertices.length || pin || road || document.querySelector('form[data-unsaved="true"]'));
  }
  return <div className="survey-app" onChangeCapture={markReviewEdit}>
    <header className="app-header">
      <div className="brand"><span className="brand-icon" aria-hidden="true"><i /><i /><i /></span><b>alamat</b><span className="brand-caption">{ui('逐户调查', 'House survey')}{demoMode && ui(' · 演示', ' · Demo')}</span></div>
      <form className="address-search" onSubmit={search}>
        <label className="sr-only" htmlFor="address-query">{ui('搜索马来西亚地址', 'Search Malaysian addresses')}</label>
        <input id="address-query" placeholder={ui('输入马来西亚地址或街名', 'Enter a Malaysian address or street name')} value={query} maxLength="500" onChange={e => setQuery(e.target.value)} />
        <button disabled={busy || !query.trim() || active} title={ui('搜索地址', 'Search for an address')}>{ui('查找', 'Search')}</button>
      </form>
      <span className="brand-caption">Google Maps · Street View</span>
      <LanguageSwitch hasPendingEdits={hasPendingEdits} />
    </header>
    <main className={'workspace' + (run ? ' survey-workbench' : '')}>
      <section className="map-card" aria-label={ui('调查地图与画框', 'Survey map and drawing tools')}>
        <div className={'map-toolbar' + (showRecorded ? ' recorded-toolbar' : '')}>
          <div className="inline">
            <button type="button" className="primary" disabled={!canDraw} aria-pressed={!showRecorded && drawingRange}
              onClick={() => { if (showRecorded) showAlamatMap(false); if (!drawingRange) resetEdit('frame'); }}>{ui('画框', 'Draw area')}</button>
            <button type="button" aria-pressed={showRecorded} aria-controls="saved-alamats" title={ui('查看已记录的户框和门牌', 'View recorded house outlines and house numbers')}
              onClick={() => showAlamatMap(!showRecorded)}>Alamat</button>
          </div>
          {showRecorded && <div className="recorded-map-controls">
            <label><input type="checkbox" checked={showRecordNumbers} onChange={event => setShowRecordNumbers(event.target.checked)} />{ui('显示门牌', 'Show house numbers')}</label>
            <button type="button" disabled={!mapReady || !recordedItems?.length} onClick={fitAllRecords}>{ui('显示全部户框', 'Fit all outlines')}</button>
          </div>}
          <button type="button" disabled={!mapReady} onClick={() => setBasemap(value => value === 'hybrid' ? 'roadmap' : 'hybrid')}>
            {basemap === 'hybrid' ? ui('街道图', 'Street map') : ui('卫星图', 'Satellite map')}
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
          {showRecorded ? <button type="button" className="map-cancel" aria-label={ui('关闭 Alamat 地图', 'Close Alamat map')} onClick={() => showAlamatMap(false)}>×</button> : <>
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
          {scanning && <div className="draw-controls frame-guide" aria-label={ui('地图分户进度', 'House outlining progress')}><p className="draw-hint">
            {scanning.state === 'paused' ? ui('分户已暂停', 'Outlining paused') : scanning.state === 'failed' ? ui('分户已中断', 'Outlining interrupted') : scanning.state === 'queued' ? ui('等待分户', 'Awaiting outlines') : ui('正在分户', 'Drawing house outlines')}
            {Number.isInteger(scanning.partition?.roofReviews) ? ui(' · 正在核对屋顶与大门', ' · Checking roofs against gates') : scanning.partition?.segments ? ui(` · 临街清点 ${scanning.partition.segments.done} / ${scanning.partition.segments.total} 段`, ` · Frontage sections ${scanning.partition.segments.done} / ${scanning.partition.segments.total}`)
              : ui(` · 卫星图 ${scanning.progress.tiles} / ${scanning.partition?.total ?? '…'} 张`, ` · Satellite images ${scanning.progress.tiles} / ${scanning.partition?.total ?? '…'}`)}
          </p></div>}
          {drawingRange && <div className="draw-controls frame-guide">
            <p className="draw-hint" role="status">{ui('已点 ', 'Selected ')}{vertices.length}{ui(' 个角 · ', ' corners · ')}{vertices.length < 3 ? ui('沿边界点选，至少 3 个角', 'Mark at least three corners along the boundary') : ui('点回起点闭合', 'Select the first point to close')}</p>
            {outlines?.houses.length > 0 && <p className="draw-hint">{outlines.houses.length}{ui(' 个旧户框', ' previous outlines')}</p>}
            {drawError && <>
              <p className="draw-error" role="alert">{drawError}</p>
              {vertices.length > 0 && <div className="draw-actions"><button type="button" onClick={() => addVertices(vertices.slice(0, -1))}>{ui('撤销末点', 'Undo last point')}</button></div>}
            </>}
          </div>}
          {editingDividers && <div className="draw-controls" aria-label={ui('手动画分界', 'Draw boundaries manually')}>
            <p className="draw-hint" role="status">{busy ? ui('正在核对分界线', 'Checking the dividing line')
              : vertices.length ? ui('点分界线的另一端', 'Select the other end of the dividing line') : ui('在分界线的两端各点一次', 'Select each end of the dividing line')}</p>
            {drawError && <p className="draw-error" role="alert">{drawError}</p>}
            <div className="draw-actions">
              {draft?.dividers?.length > 0 && <button type="button" disabled={busy}
                onClick={() => saveDividers(draft.dividers.slice(0, -1))}>{ui('撤销上条分界', 'Undo last dividing line')}</button>}
              <button type="button" disabled={busy} className="primary" onClick={() => resetEdit(null)}>{ui('完成分界', 'Finish boundaries')}</button>
            </div>
          </div>}
          {tool && !drawingRange && !editingDividers && <div className="draw-controls" aria-label={ui('画框操作', 'Outline drawing controls')}>
            <p className="draw-hint" role="status">{navigating ? ui('可以平移或缩放地图，画好的点会保留。', 'Pan or zoom the map. Your points will stay in place.') : editingOutline
              ? ui(`${vertices.length} 个顶点 · ${vertices.length < 3 ? '沿边界点选，至少 3 点' : '点起点闭合，或拖动顶点调整'}`, `${vertices.length} vertices · ${vertices.length < 3 ? 'Mark at least three boundary points' : 'Select the first point to close, or drag a point to adjust'}`)
              : DRAW_GUIDE[tool]}</p>
            {drawError && <p className="draw-error" role="alert">{drawError}</p>}
            <div className="draw-actions">
              {editingOutline && <>
                <button type="button" disabled={!vertices.length || busy} onClick={() => addVertices(vertices.slice(0, -1))}>{ui('撤销末点', 'Undo last point')}</button>
                <button type="button" className="primary" disabled={vertices.length < 3 || busy}
                  aria-keyshortcuts="Enter" onClick={() => finishArea(vertices)}>{ui('完成范围', 'Finish area')}</button>
              </>}
              {tool !== 'merge' && <button type="button" aria-pressed={navigating} onClick={() => setNavigating(value => !value)}>
                {navigating ? ui('继续绘制', 'Resume drawing') : ui('移动地图', 'Pan map')}
              </button>}
            </div>
          </div>}
          </>}
        </HouseSurveyMap>
        <div className="map-footer">
          {showRecorded ? <span>{ui('点户框查看记录。虚线表示仍待核实的分界。', 'Select an outline to view its record. Dashed lines mark boundaries that need review.')}</span> : <>
          <span>{GOOGLE_PAUSED ? ui('Google 调用已暂停，可查阅已保存的调查', 'Google requests are paused. Saved surveys are available.')
            : (run?.roofSummary || analysis?.roofSummary) ? ui('绿点标大门 · 绿框已配对 · 黄虚线为候选屋顶', 'Green dots mark gates, green outlines are matched, and dashed yellow lines mark candidate roofs.')
            : scanning ? ui('绿线圈定选区。绿点标出街景已拍到的大门。', 'The green line marks the survey area. Green dots mark gates photographed in Street View.')
            : features.some(item => item.savedOutlineRun) ? ui('户框沿用与本次大门逐一匹配的已存边界', 'These saved outlines match the gates found in this survey.')
            : run ? ui('绿线圈定选区 · 户框用于逐户取景', 'Green marks the survey area. Outlines guide photography for each home.')
            : demoMode ? (demoPreview && draft && !drawingRange
              ? ui('绿线圈定选区 · 橙框标记需复核的区段', 'Green marks the survey area. Orange outlines need review.')
              : ui('演示 · 闭合选区后查看户框和待核范围', 'Demo · Close the selection to see house outlines and areas for review.'))
            : config?.google === 'authorization_pending' ? ui('Google 地图可查看 · 自动分户和拍照暂未启用', 'Google Maps is available. Automatic outlining and photo capture are disabled.') : ui('圈选你要调查的临街房屋。', 'Draw around the street-facing homes you want to survey.')}</span>
          {savedHouseCount > 0 && <span className="map-plate-key saved-boundary-key"><i aria-hidden="true" />{ui(`已有记录 ${savedHouseCount} 户`, `Recorded homes · ${savedHouseCount}`)}</span>}
          {scanning && features.some(item => item.provisional && !item.issue) && <span className="map-plate-key satellite-boundary-key"><i aria-hidden="true" />{ui('卫星候选', 'Satellite candidate')}</span>}
          {features.some(item => item.confirmedPlate) && <span className="map-plate-key"><i aria-hidden="true" />{ui('已确认门牌', 'Confirmed house number')}</span>}
          {features.some(item => item.visiblePrefix) && <span className="map-plate-key partial"><b aria-hidden="true">…</b>{ui('部分读清', 'Partial reading')}</span>}
          {features.some(item => item.predictedPlate) && <span className="map-plate-key"><b aria-hidden="true">≈</b>{ui('推测门牌', 'Estimated house number')}</span>}
          {run?.parentId && <button type="button" className="subtle" disabled={busy} onClick={() => openSurvey(run.parentId)}>{ui('查看修正前调查', 'View survey before correction')}</button>}
          {run?.revisions?.map((id, index) => <button type="button" className="subtle" key={id} disabled={busy} onClick={() => openSurvey(id)}>{ui('修正调查 ', 'Survey revision ')}{index + 1}</button>)}
          {lookup && <a href={googleLink(lookup.address)} target="_blank" rel="noreferrer">{lookup.verified ? ui('已核实入口', 'Verified entrance') : ui('在 Google Maps 查看', 'View in Google Maps')} ↗</a>}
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
      <aside hidden={showRecorded} className={run ? 'survey-panel run-panel' : 'survey-panel'} data-inspecting={Boolean(selectedItem && config && !tool)} data-story={inspectingHouse} data-live={showTimeline} data-map-peek={Boolean(inspectingHouse && focus?.fromStory)} aria-label={ui('逐户调查结果', 'House survey results')}>
        {!inspectingHouse && <div className="panel-heading"><div>
          {!run && !showTimeline && <p className="eyebrow">{demoMode && !runId ? ui('演示', 'Demo') : ui('调查结果', 'Survey results')}</p>}
          <h1>{showTimeline ? ui('AI 调查进度', 'AI survey progress') : run ? ui('门牌调查结果', 'House number survey results') : status}</h1></div>
          {historyPicker}
        </div>}
        {run && !inspectingHouse && !showTimeline && <SurveyContext run={run} status={status} />}
        {selectedRecord && <p className="progress-line" role="status">{selectedRecord.confirmedPlate ? ui(`已存门牌 ${selectedRecord.confirmedPlate}`, `Saved house number ${selectedRecord.confirmedPlate}`) : ui('已有户框记录', 'Existing outline record')}
          {selectedRecord.recordRun && <a href={surveyLink(`/survey-evidence/${selectedRecord.recordRun}/houses/${selectedRecord.houseId}.html`)} target="_blank" rel="noreferrer">{ui(' 查看原调查证据 ↗', ' View original survey evidence ↗')}</a>}</p>}
        {runId && sessionDraft && !inspectingHouse && <button type="button" className="subtle" disabled={busy} onClick={returnToDraft}>
          {ui('返回分户选区', 'Back to survey area')}
        </button>}
        {error && <p className="service-message error" role="alert">{error}</p>}
        {(loadError || serviceError) && !(showTimeline && timelineDisconnected) && <p className="service-message error" role="alert">{loadError || serviceError}</p>}
        {info && <p className="service-message" role="status">{info}</p>}
        {run?.problem && <p className="service-message error" role="alert">{localizeServiceMessage(run.problem.message)}</p>}
        {starting ? <div className="start-message" role="status"><strong>{ui('正在联系调查服务', 'Contacting survey service')}</strong></div>
          : blocked && (closedDraft || ((finished(run) || savedBoundaryView) && startBlocked)) ? <div className="start-message blocked" role="status">
            <strong>{startBlocked ? ui('调查未启动', 'Survey did not start') : blocked[0]}</strong><p>{blocked[1]}</p>
          </div> : null}
        {inspectingHouse && inspector}
        {savedBoundaryView && !inspectingHouse ? <>
          <SurveyTimeline run={run} disconnected={timelineDisconnected} />
          <SavedBoundaryResult run={run} selected={selectedItem} onSelect={select} onStart={startSurvey} starting={starting} />
        </>
          : run ? <HouseSurveyResults key={run.id} run={displayRun} model={config?.model} selected={selectedItem?.id} selectedBoundary={selectedBoundary} merging={tool === 'merge'}
          active={active} verifying={verifying} busy={busy} starting={starting} googleReady={config?.google === 'ready'}
          storyContext={inspectingHouse && <>{historyPicker}
            {sessionDraft && <button type="button" className="subtle" disabled={busy} onClick={returnToDraft}>{ui('返回分户选区', 'Back to survey area')}</button>}
            {savedBoundaryView && <PreviewStart run={run} starting={starting} onStart={startSurvey} />}</>}
          googlePaused={GOOGLE_PAUSED} labels={labels} disconnected={timelineDisconnected} showTimeline={showTimeline} onControl={control}
          onVerify={verifyPredictions} onRerun={() => startSurvey(run)} onSelect={select} /> : runId ? (!loadError && <p className="progress-line" role="status">{ui('正在读取调查进度。', 'Loading survey progress…')}</p>) : drawingRange ? null
          : draftReplay?.data && !editingDividers ? <StreetReplay houses={draftReplay.data.houses} selected={selected}
            canRecheckStreet={config?.google === 'ready'} surveyAction={draftSurveyAction} onSelect={select} onSave={saveReplayHouse}
            onClose={() => { setReplay(null); setSelected(null); }} />
          : draft ? <section className="draft-summary" aria-label={ui('已保存的调查选区', 'Saved survey area')}>
          {draftTimeline && <SurveyTimeline run={draftTimeline} disconnected={timelineDisconnected} />}
          <div className={draftTimeline ? 'timeline-controls' : 'draft-tools'}>
            {!editingDividers && <div className="inline wrap draft-actions">
              {boundaryControl && !blocked && <button type="button" className="primary"
                disabled={busy} onClick={() => controlBoundary(boundaryControl)}>{boundaryControl === 'pause' ? ui('暂停分户', 'Pause outlining') : ui('继续分户', 'Resume outlining')}</button>}
              {outlineReady && analysis.houses.length > 0 ? <button type="button" className="primary" disabled={busy || GOOGLE_PAUSED}
                onClick={() => startSurvey(draft)}>{starting ? ui('正在启动…', 'Starting…') : ui('开始逐户查门牌', 'Check house numbers')}</button> : draftSurveyAction}
              {canReplay && <button type="button" disabled={busy || draftReplay?.loading}
                onClick={openStreetReplay}>{draftReplay?.loading ? ui('正在读取历史记录', 'Loading previous records') : ui('查看街景和门牌', 'View Street View and house numbers')}</button>}
              {canDivide && <button type="button" disabled={!canDraw}
                onClick={() => resetEdit('dividers')}>{manualPreview ? ui('继续画分界', 'Continue drawing boundaries') : ui('手动画分界', 'Draw boundaries manually')}</button>}
              {previewIssue && !boundaryControl && !blocked && !previewCancelled && <button type="button" disabled={busy}
                onClick={() => setPreviewRetry(count => count + 1)}>{ui('重试分户', 'Retry outlining')}</button>}
            </div>}
            <details className="run-process draft-area-details">
              <summary>{ui('选区详情', 'Area details')}</summary>
              <dl className="draft-details">
                <div><dt>{ui('选区顶点', 'Area vertices')}</dt><dd>{draft.selection.coordinates[0].length - 1}</dd></div>
                <div><dt>{ui('起笔点', 'Starting point')}</dt><dd>{localizePoint(draft.start)}</dd></div>
              </dl>
            </details>
          </div>
          <div className="outline-summary" role="status">
            {demoPreview ? <strong>{ui('逐户边界尚未补齐', 'House boundaries are incomplete')}</strong>
              : manualPreview ? <strong>{ui('手动分界 · ', 'Manual boundaries · ')}{outlines.houses.length}{ui(' 个区段', ' sections')}</strong>
              : outlines?.houses.length > 0
              ? outlineReady ? null : <strong>{ui('旧调查边界 · ', 'Previous survey boundaries · ')}{outlines.houses.length}{ui(' 个候选', ' candidates')}</strong>
              : outlineReady ? null
              : reviewRequired ? <strong>{ui('这排的分界有误，实际户数待确认', 'The boundaries for this row need correction. Confirm the house count.')}</strong>
              : !scanning && preview?.saved && !outlinePending ? <p>{ui('这个范围内暂无旧调查边界。', 'There are no previous survey boundaries in this area.')}</p> : null}
            {!demoPreview && !outlines?.roofSummary && outlines?.gaps.length > 0 && (!reviewRequired || outlines.gaps.length > 1) && <p>{outlines.gaps.length}{ui(' 个橙色区段待确认', ' orange sections need review')}</p>}
            {demoPreview && <>
              <p>{outlines.archiveCount > 0 ? ui(`找到 ${outlines.archiveCount} 个旧户框。`, `Found ${outlines.archiveCount} previous house outlines.`) : ui('暂无旧户框。', 'No previous house outlines.')}{ui(' 绿线内的空白处也可能有房屋。', ' There may also be homes in the blank areas inside the green line.')}</p>
              {outlines.gaps.length > 0 && <p>{ui('橙框标出 ', 'Orange outlines mark ')}{outlines.gaps.length}{ui(' 处需复核的轮廓。', ' areas for review.')}</p>}
              {outlines.roofCount > 0 && <label className="roof-reference-toggle">
                <input type="checkbox" checked={showRoofReferences} onChange={event => setShowRoofReferences(event.target.checked)} />
                {ui(`显示屋顶参考（${outlines.roofCount} 个）`, `Show reference roofs (${outlines.roofCount})`)}
              </label>}
              {outlines.coverage === 'partial' && <p>{ui('选区有一部分超出演示数据覆盖范围。', 'Part of the selection is outside the demo coverage area.')}</p>}
              {hasRoofGuides && <p>{ui('屋顶参考用于定位建筑。', 'Reference roofs help locate buildings.')}<a href="https://developers.google.com/earth-engine/datasets/catalog/GOOGLE_Research_open-buildings_v3_polygons" target="_blank" rel="noreferrer">{outlines.attribution}</a></p>}
            </>}
            {demoMode && !draft.census && preview?.saved && !preview.demo && !preview.analysis && <p>{ui('演示建筑数据覆盖 Taman Desa Temiang。', 'The demo building data covers Taman Desa Temiang.')}</p>}
            {archivedPreview && outlines.houses.length > 0 && <p>{ui('这里显示的是已保存的部分边界。空白处目前没有可用的逐户框。', 'This map shows the available saved boundaries. Blank areas have no recorded house outlines.')}</p>}
            {archivedPreview && outlines.streets?.length > 0 && <details className="outline-coverage">
              <summary>{outlines.streets.length}{ui(' 条路有旧户框记录', ' streets have previous house outlines')}</summary>
              <p>{outlines.streets.toSorted((a, b) => a.localeCompare(b, getLanguage(), { numeric: true })).join(ui('、', ', '))}</p>
            </details>}
            {selectedGap && <p role="status">{localizeServiceMessage(selectedGap.reason) || ui('这个区段的街景证据还不足以划出独立户框。', 'The Street View evidence is insufficient to outline an individual house in this section.')}</p>}
            {selectedOutline ? <p><strong>{selectedOutline.manual ? ui('已选区段', 'Selected section') : ui('已选户序', 'Selected house')} {selectedOutline.order}
              {selectedOutline.confirmedPlate && ui(` · 门牌 ${selectedOutline.confirmedPlate}`, ` · House number ${selectedOutline.confirmedPlate}`)}</strong></p>
              : !selectedGap && outlines?.houses.length > 0 && !editingDividers && <p>{ui(`放大地图或点单个框查看${manualPreview ? '区段编号' : '户序'}。`, `Zoom in or select an outline to see its ${manualPreview ? 'section number' : 'position in the survey'}.`)}</p>}
            <BoundaryEvidence item={selectedOutline} />
            {outlineReady && <a className="subtle" href={surveyLink('?survey=' + analysis.id)}>{ui('打开已保存的分户结果 ↗', 'Open saved house outlines ↗')}</a>}
            {frontageReview.length > 0 && <p className="frontage-review">{ui(`第 ${frontageReview.map(house => house.order).join('、')} 户已补齐临街边界，待复核。`, `Updated frontage boundaries need review for house entries ${frontageReview.map(house => house.order).join(', ')}.`)}</p>}
            <BoundaryEvidence item={selectedBoundary} />
            {selectedBoundary?.issue && <p>{localizeServiceMessage(selectedBoundary.reason) || labels[selectedBoundary.issue]}</p>}
            {!scanning && !preview && <p>{ui('正在读取逐户边界。', 'Loading house boundaries…')}</p>}
          </div>
          {previewIssue && !timelineDisconnected && <p className="service-message error" role="alert">{previewIssue}</p>}
          {draftReplay?.error && <p className="service-message error" role="alert">{draftReplay.error}</p>}
        </section> : <div className="getting-started">
          <h2>{ui('点「画框」，沿边点选，点回起点闭合', 'Select Draw area, mark the boundary, then select your first point to close it')}</h2>
          <p>{config?.google === 'ready' ? ui('闭合后沿街清点大门，逐段显示户框。点一户可看分界依据。', 'Once closed, the survey counts gates along the street and shows each house outline. Select a home to see its boundary evidence.') : ui('闭合后显示选区内已有的户框和待核范围。', 'After you close the area, the map shows existing outlines and sections that need review.')}</p>
          {lookup && <p>{lookup.verified ? ui('已找到正式地址库中的核实入口。', 'Found a verified entrance in the address registry.') : ui('查看搜索位置，在地图上圈选附近的房屋。', 'Locate the search result, then draw around nearby homes.')}</p>}
        </div>}
        {!inspectingHouse && inspector}
      </aside>
    </main>
  </div>;
}

createRoot(document.getElementById('root')).render(<Alamat />);
